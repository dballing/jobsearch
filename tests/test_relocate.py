"""Moving the two startup-pinned paths: the database file and the attachments folder.

Every test here asserts the FILES, not the status code. These are the only settings whose
change is an irreversible filesystem operation, and the two ways to get it wrong are both
silent: strand every attachment record, or serve an empty database that looks exactly like a
working one with no jobs yet.
"""
import os
import pathlib
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tomllib

import pytest

from fixtures.home import set_home

from fixtures.tomlpath import toml_path

import app
import config
import ingest
import relocate
import runlock
from conftest import TEST_SEARCH_ID


def _db_with(tmp_path, attachments=(), *, name="jobs.db"):
    """A real database (full schema) holding `(job_id, attachment_id, stored_name)` rows."""
    path = tmp_path / name
    conn = ingest.open_db(str(path))
    for job_id, aid, stored in attachments:
        conn.execute("INSERT OR IGNORE INTO jobs (job_id, title, company, first_seen, raw) "
                     "VALUES (?, 'T', 'C', '2026-12-01', '{}')", (job_id,))
        conn.execute("INSERT INTO job_attachments (job_id, attachment_id, stored_name, "
                     "original_name, content_type, size, uploaded_at) "
                     "VALUES (?, ?, ?, 'cv.pdf', 'application/pdf', 3, '2026-12-01')",
                     (job_id, aid, stored))
    conn.commit()
    conn.close()
    return path


# ── ensure_schema: the first-run bootstrap ────────────────────────────────────────────

def test_the_app_can_bootstrap_an_empty_database(tmp_path, monkeypatch):
    """`_migrate` only ALTERs tables it assumes exist, so a fresh install that opened the UI
    before its first ./ingest.sh died on `no such table: jobs`. PRAGMA table_info on a missing
    table returns an empty list rather than raising, so the column guards protected nothing."""
    fresh = tmp_path / "brand-new.db"
    conn = sqlite3.connect(fresh)
    conn.row_factory = sqlite3.Row
    ingest.ensure_schema(conn)
    app._migrate(conn)                       # the combination that used to raise
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"jobs", "job_search_state", "spend_ledger"} <= tables
    conn.close()


def test_a_relocated_fresh_database_gets_the_app_migrations_too(tmp_path):
    """create_database is the BASE schema only. A dozen later columns and whole tables
    (company_hotlist among them) come from app._migrate, and stopping at the base produced a
    database the app opened happily and then 500d on the first job list."""
    target = tmp_path / "fresh.db"
    assert relocate.create_database(target) is None
    base = {r[0] for r in sqlite3.connect(target).execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert "jobs" in base and "company_hotlist" not in base   # the premise
    conn = sqlite3.connect(target)
    conn.row_factory = sqlite3.Row
    app._migrate(conn)
    after = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "company_hotlist" in after
    conn.close()


# ── The writer lock ───────────────────────────────────────────────────────────────────

def test_the_lock_probe_returns_none_rather_than_exiting(tmp_path, monkeypatch):
    """acquire_run_lock exits(0) by design, which is right for cron and impossible in a
    request handler."""
    set_home(monkeypatch, tmp_path)
    db = str(tmp_path / "jobs.db")
    first = runlock.try_acquire_run_lock(db)
    assert first is not None
    # Same process, second handle: flock is per-fd, so this is a genuine second holder.
    assert runlock.try_acquire_run_lock(db) is None
    first.close()
    second = runlock.try_acquire_run_lock(db)
    assert second is not None
    second.close()


# ── destination_problem ───────────────────────────────────────────────────────────────

def test_an_existing_destination_is_refused(tmp_path):
    (tmp_path / "taken.db").write_text("x")
    assert "already exists" in relocate.destination_problem(tmp_path / "taken.db")


def test_a_destination_whose_folder_is_missing_is_refused(tmp_path):
    assert "doesn't exist" in relocate.destination_problem(tmp_path / "nope" / "jobs.db")


def test_a_destination_inside_a_file_is_refused(tmp_path):
    (tmp_path / "afile").write_text("x")
    assert "isn't a folder" in relocate.destination_problem(tmp_path / "afile" / "jobs.db")


@pytest.mark.skipif(os.name == "nt", reason="Windows ignores a folder's read-only bit; its "
                    "permissions are ACLs, which chmod doesn't touch")
def test_an_unwritable_destination_is_refused(tmp_path):
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        assert "isn't writable" in relocate.destination_problem(ro / "jobs.db")
    finally:
        ro.chmod(stat.S_IRWXU)


def test_a_clean_destination_has_no_problem(tmp_path):
    assert relocate.destination_problem(tmp_path / "fine.db") is None


# ── move_database ─────────────────────────────────────────────────────────────────────

def test_moving_a_database_takes_its_data_and_leaves_no_sidecars(tmp_path):
    src = _db_with(tmp_path, [("j1", "a1", "x.pdf")])
    dest = tmp_path / "moved" / "jobs.db"
    (tmp_path / "moved").mkdir()
    assert relocate.move_database(src, dest) is None
    assert not src.exists() and dest.exists()
    assert relocate.sidecar_paths(src) == [] and relocate.sidecar_paths(dest) == []
    assert sqlite3.connect(dest).execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1


def test_committed_rows_living_only_in_the_wal_survive_the_move(tmp_path):
    """The hazard the checkpoint exists for, demonstrated rather than asserted about.

    Three files cannot be moved atomically, and the worst of the possible outcomes — the main
    file moved, the `-wal` left behind — is silent loss of the last committed transactions.

    The state under test is a `-wal` that OUTLIVED its process: closing the last connection
    checkpoints and deletes it, so a test that tidies up first proves nothing (an earlier
    version of this did exactly that, and survived deleting the checkpoint call). A crashed
    ingest, or any reader still attached, leaves one — the live database has had both.
    Staged by copying the pair out from under an open connection, which is the same bytes on
    disk a crash leaves.
    """
    src = _db_with(tmp_path)
    live = sqlite3.connect(src)
    live.execute("INSERT INTO jobs (job_id, title, company, first_seen, raw) "
                 "VALUES ('wal1', 'T', 'C', '2026-12-01', '{}')")
    live.commit()
    wal = src.with_name(src.name + "-wal")
    assert wal.exists(), "premise: WAL mode kept the commit out of the main file"
    staged = tmp_path / "staged"
    staged.mkdir()
    shutil.copyfile(src, staged / "jobs.db")
    shutil.copyfile(wal, staged / "jobs.db-wal")
    live.close()

    # The main file ALONE does not have the row — which is what a move of `jobs.db` on its own
    # would hand you, with nothing to indicate anything was lost.
    alone = tmp_path / "alone.db"
    shutil.copyfile(staged / "jobs.db", alone)
    assert sqlite3.connect(alone).execute(
        "SELECT COUNT(*) FROM jobs WHERE job_id='wal1'").fetchone()[0] == 0

    dest = tmp_path / "proper.db"
    assert relocate.move_database(staged / "jobs.db", dest) is None
    assert relocate.sidecar_paths(staged / "jobs.db") == []   # nothing stranded behind
    assert sqlite3.connect(dest).execute(
        "SELECT COUNT(*) FROM jobs WHERE job_id='wal1'").fetchone()[0] == 1


def test_moving_onto_an_existing_file_leaves_both_alone(tmp_path):
    src = _db_with(tmp_path)
    dest = tmp_path / "taken.db"
    dest.write_text("do not clobber")
    assert "already exists" in relocate.move_database(src, dest)
    assert src.exists() and dest.read_text() == "do not clobber"


def test_moving_a_database_that_is_not_there_is_refused(tmp_path):
    assert "nothing to move" in relocate.move_database(tmp_path / "ghost.db",
                                                       tmp_path / "x.db")


@pytest.mark.skipif(os.name == "nt", reason="Windows ignores a folder's read-only bit; its "
                    "permissions are ACLs, which chmod doesn't touch")
def test_a_failed_move_leaves_the_database_where_it_was(tmp_path):
    src = _db_with(tmp_path, [("j1", "a1", "x.pdf")])
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        assert relocate.move_database(src, ro / "jobs.db") is not None
        assert src.exists()
        assert sqlite3.connect(src).execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    finally:
        ro.chmod(stat.S_IRWXU)


# ── Attachments ───────────────────────────────────────────────────────────────────────

def test_records_and_files_are_counted_separately(tmp_path):
    """An attachment fans out to every member of a fuzzy-match group, so one file routinely
    has several rows. Quoting only the row count would overstate what there is to move."""
    db = _db_with(tmp_path, [("j1", "a1", "same.pdf"), ("j2", "a1", "same.pdf"),
                             ("j3", "a2", "other.pdf")])
    rows, names = relocate.attachment_inventory(sqlite3.connect(db))
    assert rows == 3 and names == ["other.pdf", "same.pdf"]


def test_a_database_with_no_attachment_table_counts_zero(tmp_path):
    bare = tmp_path / "bare.db"
    sqlite3.connect(bare).execute("CREATE TABLE t (x)")
    assert relocate.attachment_inventory(sqlite3.connect(bare)) == (0, [])


def test_only_the_files_the_database_names_are_moved(tmp_path):
    """Not the whole directory: uploads/ can hold a file left behind by a deleted attachment,
    and sweeping those along would quietly include things nothing is tracking. (The live
    folder had exactly one such stray when this was built.)"""
    db = _db_with(tmp_path, [("j1", "a1", "kept.pdf")])
    old, new = tmp_path / "uploads", tmp_path / "elsewhere"
    old.mkdir()
    (old / "kept.pdf").write_bytes(b"yes")
    (old / "stray.pdf").write_bytes(b"orphan")
    moved, err = relocate.move_uploads(sqlite3.connect(db), old, new)
    assert (moved, err) == (1, None)
    assert (new / "kept.pdf").exists() and not (new / "stray.pdf").exists()
    assert (old / "stray.pdf").read_bytes() == b"orphan"


def test_a_name_collision_moves_nothing_at_all(tmp_path):
    # Checked for every file BEFORE any of them moves: a half-moved attachment set is
    # indistinguishable from a partly-corrupt one, since the DB says they're all in one place.
    db = _db_with(tmp_path, [("j1", "a1", "a.pdf"), ("j2", "a2", "dup.pdf")])
    old, new = tmp_path / "uploads", tmp_path / "elsewhere"
    old.mkdir(), new.mkdir()
    (old / "a.pdf").write_bytes(b"src-a")
    (old / "dup.pdf").write_bytes(b"src-dup")
    (new / "dup.pdf").write_bytes(b"already here")
    moved, err = relocate.move_uploads(sqlite3.connect(db), old, new)
    assert moved == 0 and "already in" in err
    assert (old / "a.pdf").exists() and (old / "dup.pdf").exists()
    assert (new / "dup.pdf").read_bytes() == b"already here"
    assert not (new / "a.pdf").exists()


def test_a_failure_part_way_through_puts_back_what_moved(tmp_path, monkeypatch):
    db = _db_with(tmp_path, [("j1", "a1", "one.pdf"), ("j2", "a2", "two.pdf")])
    old, new = tmp_path / "uploads", tmp_path / "elsewhere"
    old.mkdir()
    for n in ("one.pdf", "two.pdf"):
        (old / n).write_bytes(n.encode())
    real_move, calls = shutil.move, []

    def flaky(src, dst):
        calls.append(src)
        if len(calls) == 2:
            raise OSError("disk went away")
        return real_move(src, dst)

    monkeypatch.setattr(relocate.osdeps, "move", flaky)      # the one move seam
    moved, err = relocate.move_uploads(sqlite3.connect(db), old, new)
    assert moved == 0 and "Nothing was moved" in err
    assert sorted(p.name for p in old.glob("*.pdf")) == ["one.pdf", "two.pdf"]


def test_records_pointing_at_absent_files_are_reported(tmp_path):
    # Needed both before a start-fresh ("this many will point at nothing") and after a move,
    # where the natural reading of a stranded file is "the move lost it".
    db = _db_with(tmp_path, [("j1", "a1", "here.pdf"), ("j2", "a2", "gone.pdf")])
    up = tmp_path / "uploads"
    up.mkdir()
    (up / "here.pdf").write_bytes(b"x")
    assert relocate.missing_attachment_files(sqlite3.connect(db), up) == ["gone.pdf"]


# ── The routes ────────────────────────────────────────────────────────────────────────

@pytest.fixture
def client():
    app.app.config.update(TESTING=True)
    return app.app.test_client()


@pytest.fixture
def relocatable(config_file, tmp_path, monkeypatch):
    """App pointed at a throwaway DB and uploads dir, with both pinned globals restorable.

    `_PINNED_STARTUP` is set per key rather than wholesale so a test that relocates can't
    leak a tmp path into the rest of the suite — `_repoint_pinned` mutates it in place.
    """
    db = _db_with(tmp_path, [("j1", "a1", "cv.pdf")])
    uploads = tmp_path / "uploads"
    uploads.mkdir(exist_ok=True)
    (uploads / "cv.pdf").write_bytes(b"pdf")
    canonical = config_file(
        f'[basics]\ndb_path     = {toml_path(db)}\nuploads_dir = {toml_path(uploads)}\n',
        lens='[viability]\nenabled = false\n')
    monkeypatch.setattr(app, "_active_config", app.load_config(canonical))
    monkeypatch.setattr(app, "_active_mtime", 0.0)
    monkeypatch.setattr(app, "DB_PATH", str(db))
    monkeypatch.setattr(app, "UPLOADS_DIR", str(uploads))
    monkeypatch.setitem(app._PINNED_STARTUP, "db_path", (str(db), False))
    monkeypatch.setitem(app._PINNED_STARTUP, "uploads_dir", (str(uploads), False))
    set_home(monkeypatch, tmp_path)      # keep the lock file out of the real cache
    return canonical, db, uploads


def _move(client, **body):
    resp = client.post("/settings/relocate", json=body)
    return resp.status_code, resp.get_json()


def test_the_preview_reports_this_installs_own_numbers(relocatable, client, tmp_path):
    _canonical, _db, _uploads = relocatable
    data = client.get("/settings/relocate?field=basics.uploads_dir"
                      f"&to={tmp_path / 'new'}").get_json()
    assert data["attachment_rows"] == 1 and data["attachment_files"] == 1
    assert data["already_missing"] == 0 and data["exists"] is False


def test_relocating_an_uncatalogued_field_is_a_404(relocatable, client, tmp_path):
    assert client.get("/settings/relocate?field=ai.model&to=/tmp/x").status_code == 404


def test_a_relocation_needs_an_explicit_choice(relocatable, client, tmp_path):
    """No default for move-vs-fresh. A wrong guess either strands every attachment record or
    silently serves an empty database, and neither announces itself."""
    _canonical, db, _uploads = relocatable
    status, _ = _move(client, field="basics.db_path", to=str(tmp_path / "x.db"))
    assert status == 400 and db.exists()


def test_relocating_to_where_it_already_is_is_refused(relocatable, client):
    _canonical, db, _uploads = relocatable
    status, _ = _move(client, field="basics.db_path", to=str(db), mode="move")
    assert status == 400 and db.exists()


def test_a_concurrent_ingest_blocks_a_database_move(relocatable, client, tmp_path):
    """The lock is HELD for the move, not probed. "Was it free a moment ago" is not a question
    worth asking when an hourly cron ingest can start in that moment."""
    _canonical, db, _uploads = relocatable
    held = runlock.try_acquire_run_lock(str(db))
    try:
        status, data = _move(client, field="basics.db_path",
                             to=str(tmp_path / "x.db"), mode="move")
        assert status == 409 and data["error"] == "busy"
        assert db.exists() and not (tmp_path / "x.db").exists()
    finally:
        held.close()


def test_an_env_override_refuses_rather_than_moving_data_nothing_will_read(
        relocatable, client, tmp_path, monkeypatch):
    # JOBSEARCH_DB makes the file value permanently inert, so the move would succeed and the
    # process would keep using the old path — the one case the restart banner can't even be
    # right about.
    _canonical, db, _uploads = relocatable
    monkeypatch.setitem(app._PINNED_STARTUP, "db_path", (str(db), True))
    status, data = _move(client, field="basics.db_path",
                         to=str(tmp_path / "x.db"), mode="move")
    assert status == 409 and "environment variable" in data["message"]
    assert db.exists()


def test_moving_the_database_writes_the_path_and_repoints_the_process(
        relocatable, client, tmp_path):
    """A process still pointing at the old path would 500 on every request until restart, so
    the banner would be telling the truth about a broken app. Re-pointing is safe because the
    web process holds nothing long-lived: connections are per-request."""
    canonical, db, _uploads = relocatable
    dest = tmp_path / "moved.db"
    status, _ = _move(client, field="basics.db_path", to=str(dest), mode="move")
    assert status == 200
    assert dest.exists() and not db.exists()
    assert f'db_path     = {toml_path(dest)}' in canonical.read_text()
    assert app.DB_PATH == str(dest)
    assert app.config_drift() == []          # nothing is stale — the data really did move
    assert client.get("/").status_code == 200


def test_starting_fresh_leaves_the_old_database_alone(relocatable, client, tmp_path):
    canonical, db, _uploads = relocatable
    dest = tmp_path / "blank.db"
    status, data = _move(client, field="basics.db_path", to=str(dest), mode="fresh")
    assert status == 200 and "untouched" in data["message"]
    assert sqlite3.connect(db).execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    assert sqlite3.connect(dest).execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    assert client.get("/").status_code == 200   # the migration gap this caught


def test_moving_the_attachments_folder_moves_the_files(relocatable, client, tmp_path):
    canonical, _db, uploads = relocatable
    dest = tmp_path / "attachments"
    status, data = _move(client, field="basics.uploads_dir", to=str(dest), mode="move")
    assert status == 200 and "1 attachment file(s) moved" in data["message"]
    assert (dest / "cv.pdf").exists() and not (uploads / "cv.pdf").exists()
    assert app.UPLOADS_DIR == str(dest) and app.config_drift() == []


def test_an_attachment_still_serves_after_the_folder_moves(relocatable, client, tmp_path):
    canonical, _db, _uploads = relocatable
    assert client.get("/job/j1/attachment/a1").status_code == 200
    _move(client, field="basics.uploads_dir", to=str(tmp_path / "attachments"), mode="move")
    assert client.get("/job/j1/attachment/a1").status_code == 200


def test_starting_fresh_with_attachments_says_how_many_are_stranded(relocatable, client,
                                                                    tmp_path):
    canonical, _db, uploads = relocatable
    status, data = _move(client, field="basics.uploads_dir",
                         to=str(tmp_path / "empty"), mode="fresh")
    assert status == 200
    assert "1 attachment record(s)" in data["message"] and "no longer there" in data["message"]
    assert (uploads / "cv.pdf").exists()     # left behind on purpose, and said so


def test_the_save_route_still_refuses_these_two_fields(relocatable, client, tmp_path):
    """They are catalogued and rendered, so the ordinary save path must keep sending people
    to the flow that moves the data."""
    canonical, db, _uploads = relocatable
    before = canonical.read_text()
    resp = client.post("/settings/save", json={
        "search_id": None, "mtime": canonical.stat().st_mtime,
        "changes": {"basics.db_path": str(tmp_path / "x.db")}, "confirm": {}})
    assert resp.status_code == 400 and resp.get_json()["error"] == "uneditable"
    assert "Move button" in resp.get_json()["message"]
    assert canonical.read_text() == before and db.exists()


# ── The dialog's contract with the route ─────────────────────────────────────────────────
# The modal reads the preview's figures by name (`info.attachment_files`, …). Nothing else
# checks those names agree: rename one on the server and the dialog renders "undefined
# attachment file(s)" into a sentence the user is about to make an irreversible decision on.
# Same class of invisible seam as the truncated onclick — a contract between two files that
# only a browser exercises. So the test scrapes the names out of the template rather than
# restating them, which is what stops THIS list from being the thing that goes stale.

def _keys_the_dialog_reads() -> set[str]:
    tpl = pathlib.Path(app.__file__).parent / "templates" / "settings.html"
    return {m.group(1) for m in re.finditer(r"\binfo\.([a-z_]+)", tpl.read_text())}


def test_the_dialog_reads_only_figures_the_route_actually_returns(relocatable, client,
                                                                  tmp_path):
    _canonical, _db, _uploads = relocatable
    wanted = _keys_the_dialog_reads()
    assert wanted, "no `info.<key>` reads found — the dialog was rewritten"

    served = set()
    for field in ("basics.db_path", "basics.uploads_dir"):
        data = client.get(f"/settings/relocate?field={field}"
                          f"&to={tmp_path / 'somewhere'}").get_json()
        served |= set(data)
    # `message` is the error channel, present only on a refusal, so it is not in a success
    # payload by design.
    assert (wanted - {"message"}) <= served


def test_the_refusal_the_dialog_shows_carries_a_message(relocatable, client):
    """The other half: `info.message` is what the dialog renders when a path is rejected, so
    a refusal with no message would show an empty red line and look like nothing happened."""
    _canonical, _db, _uploads = relocatable
    resp = client.get("/settings/relocate?field=basics.db_path&to=")
    assert resp.status_code == 400 and resp.get_json()["message"]


# ── Going back to the shipped default ────────────────────────────────────────────────────
# Clearing one of these is NOT the ordinary "delete the key" every other field gets, because
# it is only sometimes a no-op and the difference does not show on the page. If the shipped
# default names the same file, deleting the key re-spells the path and nothing moves. If it
# names a different one, deleting the key is a relocation with no data move — the app lands on
# a path that probably doesn't exist, `ensure_schema` creates an empty database there, and it
# looks exactly like a working one with no jobs yet.

def test_resetting_a_pinned_path_that_means_a_different_file_is_refused(named_db, client):
    """`named_db`'s database is `myjobs.db`, so the shipped `jobs.db` resolves to a DIFFERENT
    file beside it — the dangerous case, and it must refuse rather than point the app at a
    path with no data in it."""
    canonical, db, _uploads = named_db
    before = canonical.read_text()
    status, data = _move(client, field="basics.db_path", mode="default")
    assert status == 409
    assert "leave your data behind" in data["message"]
    assert canonical.read_text() == before          # not a byte written
    assert db.exists()                              # not a byte moved
    assert app.DB_PATH == str(db)                   # still pointing at the real one


def test_resetting_a_pinned_path_to_the_same_file_rewrites_it_the_short_way(
        relocatable, client, tmp_path):
    """The case this exists for: `<tmp>/jobs.db` spelled out and the shipped `jobs.db` are the
    same bytes once the anchor is the config's own directory, so this is a pure re-spelling.
    Nothing moves, the VALUE is written rather than the key removed, and crucially the restart
    banner must NOT fire — `config_drift` compares strings, so the re-point is what keeps it
    honest."""
    canonical, db, _uploads = relocatable
    assert config.resolve_pinned_path("jobs.db", tmp_path) == str(db)

    status, data = _move(client, field="basics.db_path", mode="default")
    assert status == 200, data
    assert "same file" in data["message"]
    assert db.exists() and db.stat().st_size > 0    # untouched
    # WRITTEN, not deleted: an absent key would follow config.toml.DEFAULT forever after.
    assert tomllib.loads(canonical.read_text())["basics"]["db_path"] == "jobs.db"
    # The FILE says the short spelling; the loader resolves it against the config's directory,
    # which is the same bytes it had before — hence no drift and no restart banner.
    assert app.current_config().db_path == str(db)
    assert app.config_drift() == []


def test_the_preview_says_whether_resetting_would_be_a_no_op(named_db, client, tmp_path):
    """`default_same_file` is the whole basis for enabling or disabling the button, so it is
    pinned in both directions — here against a database the default does NOT name."""
    base = "/settings/relocate?field=basics.db_path&to=" + str(tmp_path / "elsewhere.db")
    off = client.get(base).get_json()
    assert off["declared"] is True and off["default_to"] == "jobs.db"
    assert off["default_same_file"] is False


def test_the_preview_reports_a_no_op_reset_when_the_default_is_the_same_file(relocatable,
                                                                            client, tmp_path):
    on = client.get("/settings/relocate?field=basics.db_path"
                    f"&to={tmp_path / 'elsewhere.db'}").get_json()
    assert on["default_same_file"] is True


def test_a_path_the_file_never_declared_is_not_offered_a_reset(config_file, client, tmp_path,
                                                               monkeypatch):
    """With nothing in the file, "go back to the default" is already where you are — the row
    would be a button that does nothing, so the preview reports it as undeclared."""
    db = _db_with(tmp_path, name="only.db")
    canonical = config_file(f'[basics]\ndb_path = {toml_path(db)}\n',
                            lens='[viability]\nenabled = false\n')
    monkeypatch.setattr(app, "_active_config", app.load_config(canonical))
    monkeypatch.setattr(app, "_active_mtime", 0.0)
    monkeypatch.setattr(app, "UPLOADS_DIR", str(tmp_path / "uploads"))
    monkeypatch.setitem(app._PINNED_STARTUP, "uploads_dir", (str(tmp_path / "uploads"), False))
    info = client.get("/settings/relocate?field=basics.uploads_dir"
                      f"&to={tmp_path / 'u2'}").get_json()
    assert info["declared"] is False


def test_resetting_still_refuses_an_env_pinned_path(relocatable, client, monkeypatch):
    """Same reason the move does: the file value is permanently inert, so the key would be
    deleted and the process would carry on reading the environment's path regardless."""
    canonical, _db, _uploads = relocatable
    before = canonical.read_text()
    monkeypatch.setitem(app._PINNED_STARTUP, "db_path", (app.DB_PATH, True))
    status, _ = _move(client, field="basics.db_path", mode="default")
    assert status == 409 and canonical.read_text() == before


# ── Landing on the default still RECORDS the path ────────────────────────────────────────
# The tempting tidy-up is to delete the key when the destination is the shipped default, so
# the field reads "default" again. That is the hazard, not the fix: absence means "follow
# config.toml.DEFAULT", so an upstream change to that file would re-point the install onto a
# path that probably doesn't exist, where the schema helper creates an empty database — every
# page still serving, no jobs shown, and no banner possible because nothing was edited here.
# These two keys name where the DATA is, so they are recorded, never inferred.

@pytest.fixture
def named_db(config_file, tmp_path, monkeypatch):
    """A config declaring a NON-default filename, with cwd set so the shipped `jobs.db`
    resolves alongside it — the shape of "I called it something else and want the default"."""
    db = _db_with(tmp_path, [("j1", "a1", "cv.pdf")], name="myjobs.db")
    uploads = tmp_path / "myuploads"
    uploads.mkdir()
    (uploads / "cv.pdf").write_bytes(b"pdf")
    canonical = config_file(
        f'[basics]\ndb_path     = {toml_path(db)}\nuploads_dir = {toml_path(uploads)}\n',
        lens='[viability]\nenabled = false\n')
    monkeypatch.setattr(app, "_active_config", app.load_config(canonical))
    monkeypatch.setattr(app, "_active_mtime", 0.0)
    monkeypatch.setattr(app, "DB_PATH", str(db))
    monkeypatch.setattr(app, "UPLOADS_DIR", str(uploads))
    monkeypatch.setitem(app._PINNED_STARTUP, "db_path", (str(db), False))
    monkeypatch.setitem(app._PINNED_STARTUP, "uploads_dir", (str(uploads), False))
    set_home(monkeypatch, tmp_path)
    # No chdir: the anchor for a relative path is the CONFIG's directory, which is tmp_path
    # here, so the shipped `jobs.db` lands beside `myjobs.db` whatever the cwd happens to be.
    return canonical, db, uploads


def test_moving_onto_the_default_writes_the_key_rather_than_deleting_it(named_db, client):
    canonical, db, _uploads = named_db
    status, data = _move(client, field="basics.db_path", to="jobs.db", mode="move")
    assert status == 200, data
    assert tomllib.loads(canonical.read_text())["basics"]["db_path"] == "jobs.db"
    assert (db.parent / "jobs.db").exists() and not db.exists()
    assert app.config_drift() == []


def test_starting_fresh_on_the_default_also_writes_the_key(named_db, client):
    """The other way to the same place: a new empty database under the default name, with the
    old one left where it is — and the path recorded either way."""
    canonical, db, _uploads = named_db
    status, data = _move(client, field="basics.db_path", to="jobs.db", mode="fresh")
    assert status == 200, data
    assert tomllib.loads(canonical.read_text())["basics"]["db_path"] == "jobs.db"
    assert db.exists()                                     # the old one is untouched
    assert sqlite3.connect(db).execute("SELECT count(*) FROM jobs").fetchone()[0] == 1
    assert sqlite3.connect(db.parent / "jobs.db").execute(
        "SELECT count(*) FROM jobs").fetchone()[0] == 0


def test_moving_the_uploads_folder_onto_its_default_writes_the_key(named_db, client):
    canonical, _db, uploads = named_db
    status, data = _move(client, field="basics.uploads_dir", to="uploads", mode="move")
    assert status == 200, data
    assert tomllib.loads(canonical.read_text())["basics"]["uploads_dir"] == "uploads"
    assert (uploads.parent / "uploads" / "cv.pdf").exists()


def test_no_relocation_ever_leaves_a_pinned_path_undeclared(named_db, client, tmp_path):
    """The invariant behind all three: whatever route you take and wherever you land, the key
    is in the file afterwards. An undeclared pinned path is the thing we never create."""
    canonical, _db, _uploads = named_db
    for to, mode in (("jobs.db", "move"), (str(tmp_path / "e1.db"), "move"),
                     (str(tmp_path / "e2.db"), "fresh")):
        assert _move(client, field="basics.db_path", to=to, mode=mode)[0] == 200
        assert config.undeclared_pinned_paths(canonical) == ()


# ── Writing the paths down ───────────────────────────────────────────────────────────────
# These two ship with defaults like every other key, and unlike every other key the default
# must not be *inherited*: absence means "follow config.toml.DEFAULT", so an upstream change
# to that file re-points the install with nobody choosing anything. So the batch runs write
# the current effective value into the user's own file, and the web app reports it with a
# button rather than mutating config.toml inside a page load.

def test_an_undeclared_path_is_reported(config_file, tmp_path):
    canonical = config_file(f'[basics]\nuploads_dir = {toml_path(tmp_path)}\n',
                            lens='[viability]\nenabled = false\n')
    assert config.undeclared_pinned_paths(canonical) == ("db_path",)


def test_a_bare_top_level_key_counts_as_declared(config_file, tmp_path):
    """Pre-[basics] configs keep these at the top level and `_flatten_basics` lifts them at
    load, so treating a bare key as undeclared would make --fixbasics look like a regression."""
    canonical = config_file(f'db_path = {toml_path(tmp_path / "j.db")}\nuploads_dir = {toml_path(tmp_path)}\n',
                            lens='[viability]\nenabled = false\n')
    assert config.undeclared_pinned_paths(canonical) == ()


def test_materializing_writes_the_effective_value_and_changes_nothing_else(config_file,
                                                                           tmp_path):
    canonical = config_file('[basics]\nusername = "u"\n',
                            lens='[viability]\nenabled = false\n')
    before = config.load_config(canonical)
    written, err = config.materialize_pinned_paths(canonical)
    assert err is None and set(written) == {"db_path", "uploads_dir"}
    after = config.load_config(canonical)
    # The whole point: more explicit, identically behaved.
    assert (after.db_path, after.uploads_dir) == (before.db_path, before.uploads_dir)
    assert config.effective_snapshot(after) == config.effective_snapshot(before)
    assert config.undeclared_pinned_paths(canonical) == ()


def test_materializing_twice_is_a_no_op(config_file, tmp_path):
    canonical = config_file('[basics]\nusername = "u"\n',
                            lens='[viability]\nenabled = false\n')
    config.materialize_pinned_paths(canonical)
    text = canonical.read_text()
    assert config.materialize_pinned_paths(canonical) == ((), None)
    assert canonical.read_text() == text


def test_materializing_leaves_a_declared_path_alone(config_file, tmp_path):
    """Only the MISSING ones are written. A user who set an absolute path keeps it."""
    mine = str(tmp_path / "mine.db")
    canonical = config_file(f'[basics]\ndb_path = {toml_path(mine)}\n',
                            lens='[viability]\nenabled = false\n')
    written, err = config.materialize_pinned_paths(canonical)
    assert err is None and written == ("uploads_dir",)
    assert tomllib.loads(canonical.read_text())["basics"]["db_path"] == mine


def test_the_route_writes_them_down(relocatable, client, config_file, tmp_path, monkeypatch):
    canonical = config_file('[basics]\nusername = "u"\n',
                            lens='[viability]\nenabled = false\n')
    monkeypatch.setattr(app, "_active_config", app.load_config(canonical))
    monkeypatch.setattr(app, "_active_mtime", 0.0)
    resp = client.post("/settings/pin-paths")
    assert resp.status_code == 200 and resp.get_json()["changed"] == 2
    assert config.undeclared_pinned_paths(canonical) == ()
    # Idempotent, and says so rather than reporting a phantom change.
    again = client.post("/settings/pin-paths")
    assert again.status_code == 200 and again.get_json()["changed"] == 0


def test_the_notice_skips_a_path_the_environment_owns(config_file, tmp_path, monkeypatch):
    """JOBSEARCH_DB makes the file value permanently inert, so writing it down would fix
    nothing — advertising a button that cannot work is worse than staying quiet."""
    canonical = config_file('[basics]\nusername = "u"\n',
                            lens='[viability]\nenabled = false\n')
    monkeypatch.setattr(app, "_config_path", canonical)
    monkeypatch.setattr(app, "_active_config", app.load_config(canonical))
    monkeypatch.setattr(app, "_active_mtime", 0.0)
    monkeypatch.setitem(app._PINNED_STARTUP, "db_path", (app.DB_PATH, True))
    monkeypatch.setitem(app._PINNED_STARTUP, "uploads_dir", (app.UPLOADS_DIR, False))
    assert app._unpinned_paths() == ["the attachments folder"]


# ── The anchor is the CONFIG, not the code ───────────────────────────────────────────────
# The tempting anchor for a relative data path is the application root, derived from
# __file__. It is the wrong one, and dangerously so: the suite runs real entry points
# against throwaway configs, so a tmp config saying `db_path = "jobs.db"` would resolve onto
# the REPO's database — a developer's actual 45,000 jobs — and `ensure_schema`/`_migrate`
# would then write to it. Anchoring to the config file's own directory makes that impossible
# and matches what every other relative path here already does (`search_config_file` off the
# canonical's directory, `resume_file` off the lens file's, `aggregators.toml` off the
# config's). These two keys were the only cwd-relative ones in the codebase.

_REPO_ROOT = pathlib.Path(app.__file__).resolve().parent.parent


def test_a_relative_data_path_ignores_the_working_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    here = config.resolve_pinned_path("jobs.db", "/somewhere/else")
    monkeypatch.chdir("/")
    assert config.resolve_pinned_path("jobs.db", "/somewhere/else") == here
    assert here == os.path.abspath(os.path.join("/somewhere/else", "jobs.db"))   # C:\ on Windows


def test_an_absolute_data_path_is_left_alone(tmp_path):
    assert config.resolve_pinned_path(str(tmp_path / "x.db"), "/anchor") == str(tmp_path / "x.db")


def test_a_throwaway_config_can_never_resolve_onto_the_repos_own_database(config_file,
                                                                         tmp_path):
    """The question this whole anchor choice answers. A tmp config with the SHIPPED relative
    defaults must land in the tmp directory, never in the checkout."""
    canonical = config_file('[basics]\nusername = "u"\n',
                            lens='[viability]\nenabled = false\n')
    cfg = config.load_config(canonical)
    assert pathlib.Path(cfg.db_path).parent == tmp_path
    assert pathlib.Path(cfg.uploads_dir).parent == tmp_path
    # Said explicitly, because this is the sentence that matters.
    assert os.path.realpath(cfg.db_path) != os.path.realpath(_REPO_ROOT / "jobs.db")
    assert os.path.realpath(cfg.uploads_dir) != os.path.realpath(_REPO_ROOT / "uploads")


def test_a_real_entry_point_run_from_a_foreign_cwd_stays_in_its_own_config_dir(
        config_file, tmp_path):
    """The same guarantee through a SUBPROCESS, which is the shape that would actually bite:
    the module is loaded the way an entry point loads it, from a cwd that is neither the repo
    nor the config's directory."""
    canonical = config_file('[basics]\nusername = "u"\n',
                            lens='[viability]\nenabled = false\n')
    out = subprocess.run(
        [sys.executable, "-c",
         "import sys, config; c = config.load_config(sys.argv[1]); print(c.db_path)",
         str(canonical)],
        cwd="/", capture_output=True, text=True,
        env={**os.environ, "PYTHONPATH": str(_REPO_ROOT / "lib")})
    assert out.returncode == 0, out.stderr
    resolved = out.stdout.strip()
    assert pathlib.Path(resolved).parent == tmp_path, resolved
    assert os.path.realpath(resolved) != os.path.realpath(_REPO_ROOT / "jobs.db")

"""Removing a search: two files, one verification, and nothing touched in the database.

The mirror of `test_create_search.py`, and the write ORDER is the mirror too — the manifest
entry goes first here, the lens file second, because an entry naming a file that isn't there
is a config that will not load.

What these tests mostly pin is the decision NOT to delete anything stored. Every
`job_search_state` row, every `spend_ledger` row and every ingest bookmark keeps the removed
search's id, which is what makes an irreversible-looking button reversible: putting the entry
back restores the search exactly. "Forget the jobs as well" is a different question with a
different answer (what becomes of a job no other search tracks, of its attachment FILES, of a
fuzzy group whose root would go) and this flow does not pretend to answer it — it says what
stays, which is the half a dialog can honestly promise.
"""
import os
import pathlib
import re
import sqlite3
import tomllib

import pytest

import app
import config
import ingest
import spend


_SYSTEM = '[basics]\napi_token = "apify_api_NOT-A-REAL-TOKEN"\nusername = "someone"\n'
_PROMPT = "Twenty years of platform engineering; after staff+ IC roles, not management."


@pytest.fixture
def client():
    app.app.config.update(TESTING=True)
    return app.app.test_client()


@pytest.fixture
def two_searches(tmp_path, monkeypatch):
    """A loadable config with two searches, `keep` and `goner`. Returns the canonical path.

    Two because the interesting operation needs a survivor: `load_config` refuses an empty
    `[[searches]]` manifest, so removing the only search is a refusal, not a removal.
    """
    searches = tmp_path / "searches"
    searches.mkdir(exist_ok=True)
    (searches / "keep.toml").write_text(
        f'[viability]\nenabled = true\nprompt = "{_PROMPT}"\n', encoding="utf-8")
    (searches / "goner.toml").write_text(
        '[viability]\nenabled = false\n\n[[tasks]]\nname = "a-task"\nactor = "linkedin"\n'
        '\n[labels]\nnyc = "New York"\n', encoding="utf-8")
    canonical = tmp_path / "config.toml"
    canonical.write_text(_SYSTEM + (
        '\n[[searches]]\nsearch_id = "keep"\nsearch_name = "Keeper"\n'
        'search_config_file = "searches/keep.toml"\n'
        '\n[[searches]]\nsearch_id = "goner"\nsearch_name = "On The Way Out"\n'
        'search_config_file = "searches/goner.toml"\n'), encoding="utf-8")
    monkeypatch.setattr(app, "_config_path", canonical)
    monkeypatch.setattr(app, "_active_config", config.load_config(canonical))
    monkeypatch.setattr(app, "_active_mtime", 0.0)
    return canonical


@pytest.fixture
def owned_rows():
    """Give `goner` some stored rows, and take them away again. Returns an insert helper."""
    path = os.environ["JOBSEARCH_DB"]

    def _add(search_id: str, n: int, *, applied: int = 0, also: str | None = None):
        con = sqlite3.connect(path)
        for i in range(n):
            job = f"job-{search_id}-{i}"
            con.execute("INSERT OR IGNORE INTO jobs (job_id, title, company) VALUES (?,?,?)",
                        (job, f"Role {i}", "SomeCo"))
            con.execute("INSERT OR REPLACE INTO job_search_state "
                        "(job_id, search_id, status, applied_at) VALUES (?,?,?,?)",
                        (job, search_id, "new",
                         "2026-12-01T00:00:00" if i < applied else None))
            if also:
                con.execute("INSERT OR REPLACE INTO job_search_state "
                            "(job_id, search_id, status) VALUES (?,?,?)", (job, also, "new"))
        con.commit()
        con.close()

    yield _add
    con = sqlite3.connect(path, timeout=5)
    for table in ("jobs", "job_search_state", "ingest_state", "spend_ledger"):
        con.execute(f"DELETE FROM {table}")
    con.commit()
    con.close()


def _remove(client, search_id="goner", **body):
    resp = client.post("/settings/search/remove", json={"search_id": search_id, **body})
    return resp.status_code, resp.get_json()


def _ids(canonical):
    return [e["search_id"] for e in
            tomllib.loads(canonical.read_text(encoding="utf-8"))["searches"]]


# ── The pure writer ───────────────────────────────────────────────────────────────────────

_THREE = (
    '[basics]\nusername = "me"\n'
    '\n[[searches]]\nsearch_id = "one"\nsearch_name = "One"\n'
    'search_config_file = "searches/one.toml"\n'
    '\n# A note about the second one.\n'
    '[[searches]]\nsearch_id = "two"\nsearch_name = "Two"\n'
    'search_config_file = "searches/two.toml"\n'
    '\n[[searches]]\nsearch_id = "three"\nsearch_name = "Three"\n'
    'search_config_file = "searches/three.toml"\n')


@pytest.mark.parametrize("victim, left", [
    ("one", ["two", "three"]),
    ("two", ["one", "three"]),
    ("three", ["one", "two"]),
])
def test_one_entry_goes_and_the_others_are_untouched(victim, left):
    out, err = config.delete_search_entry(_THREE, victim)
    assert err is None
    assert [e["search_id"] for e in tomllib.loads(out)["searches"]] == left
    # Not just "parses to the right ids": every line that survived is byte-identical, which is
    # what makes this writer safe on a file whose comments are the documentation.
    gone = set(_THREE.splitlines()) - set(out.splitlines())
    assert all(victim in line or "search_name" in line or "search_config_file" in line
               or line.strip() in ("", "[[searches]]") for line in gone)


def test_an_id_that_is_not_there_is_refused_rather_than_guessed():
    out, err = config.delete_search_entry(_THREE, "four")
    assert out == _THREE
    assert err and "four" in err and "Reload" in err


def test_the_entry_is_addressed_by_id_not_by_the_position_the_page_saw():
    """By id, where `[[tasks]]` is addressed by index — the id is unique by construction here
    (a duplicate `search_id` is a hard ConfigError), and it is the only address the page has.

    Pinned by moving the entry: a caller holding "it was second" would now remove someone
    else's search, which is exactly the failure `expect_name` guards for feeds.
    """
    head, *entries = _THREE.split("[[searches]]\n")
    reordered = head + "".join("[[searches]]\n" + entries[i] for i in (2, 0, 1))
    assert _ids_of(reordered) == ["three", "one", "two"]
    out, err = config.delete_search_entry(reordered, "two")
    assert err is None and _ids_of(out) == ["three", "one"]


def _ids_of(text):
    return [e["search_id"] for e in tomllib.loads(text).get("searches", [])]


def test_creating_and_removing_enumerate_the_same_keys():
    """One function behind both, so a removal cannot refuse itself: `verify_candidate` is told
    which snapshot keys may move, and if the two sides disagreed about what a search
    contributes, one of them would always be wrong."""
    lens = '[viability]\nenabled = true\nprompt = "x"\n\n[labels]\nnyc = "New York"\n'
    assert (config.expected_new_search_keys("eu", lens)
            == config.search_snapshot_keys("eu", tomllib.loads(lens))
            == {"searches", "eu.viability.enabled", "eu.viability.prompt", "eu.labels.nyc"})


# ── The empty case: the one the user actually had ─────────────────────────────────────────

def test_a_search_holding_nothing_is_removed_with_no_further_questions(two_searches, client):
    """A search added and never used owns no rows, so there is nothing to confirm and nothing
    to warn about — it should go in one click, and say that it changed nothing else."""
    status, data = _remove(client)
    assert status == 200, data
    assert _ids(two_searches) == ["keep"]
    assert "no jobs" in data["message"] and "nothing else changed" in data["message"]


def test_the_surviving_search_is_byte_for_byte_what_it_was(two_searches, client):
    before = (two_searches.parent / "searches" / "keep.toml").read_bytes()
    assert _remove(client)[0] == 200
    after = config.load_config(two_searches)
    assert [s.id for s in after.searches] == ["keep"]
    assert (two_searches.parent / "searches" / "keep.toml").read_bytes() == before
    assert after.searches[0].own["viability"]["prompt"] == _PROMPT


# ── What happens to the lens file ─────────────────────────────────────────────────────────

def test_the_file_is_kept_by_default_so_putting_the_search_back_restores_it(two_searches,
                                                                           client):
    status, data = _remove(client, keep_file=True)
    assert status == 200
    lens = two_searches.parent / "searches" / "goner.toml"
    assert lens.exists() and "[[tasks]]" in lens.read_text(encoding="utf-8")
    assert "kept" in data["message"] and "restores this search" in data["message"]


def test_a_bare_post_that_forgot_the_flag_keeps_the_file(two_searches, client):
    """The dialog's box is pre-ticked, so the API's default must be the same half of the
    choice: a caller that omits it should land on the reversible one."""
    assert _remove(client)[0] == 200
    assert (two_searches.parent / "searches" / "goner.toml").exists()


def test_moving_the_file_aside_frees_the_id_and_keeps_the_content(two_searches, client):
    status, data = _remove(client, keep_file=False)
    assert status == 200, data
    searches = two_searches.parent / "searches"
    assert not (searches / "goner.toml").exists()
    aside = searches / "goner.toml.backup"
    assert aside.exists() and "[[tasks]]" in aside.read_text(encoding="utf-8")
    assert "goner.toml.backup" in data["message"]


def test_the_freed_id_can_then_be_created_again(two_searches, client):
    """The practical difference between the two halves: `settings_create_search` refuses to
    overwrite an existing lens file, so the id stays taken until the file moves."""
    assert _remove(client, keep_file=False)[0] == 200
    resp = client.post("/settings/search", json={
        "search_id": "goner", "name": "Second Attempt",
        "settings": {"viability.prompt": _PROMPT}})
    assert resp.status_code == 200, resp.get_json()


def test_the_kept_id_is_refused_for_a_new_search(two_searches, client):
    assert _remove(client, keep_file=True)[0] == 200
    resp = client.post("/settings/search", json={
        "search_id": "goner", "name": "Second Attempt",
        "settings": {"viability.prompt": _PROMPT}})
    assert resp.status_code == 409
    assert "already exists" in resp.get_json()["message"]


# ── The refusals ──────────────────────────────────────────────────────────────────────────

def test_the_last_search_cannot_be_removed(config_file, monkeypatch, client):
    """`load_config` refuses an empty manifest, so `verify_candidate` would catch this anyway
    — with a message about `--splitlenses` that is true and useless here."""
    canonical = config_file(_SYSTEM, lens='[viability]\nenabled = false\n', search_id="only")
    monkeypatch.setattr(app, "_active_config", config.load_config(canonical))
    monkeypatch.setattr(app, "_active_mtime", 0.0)
    before = canonical.read_bytes()
    status, data = _remove(client, "only")
    assert status == 409
    assert "only search" in data["message"]
    assert canonical.read_bytes() == before


def test_a_search_that_is_not_configured_is_a_404_not_a_write(two_searches, client):
    before = two_searches.read_bytes()
    status, data = _remove(client, "never-existed")
    assert status == 404 and "Reload" in data["message"]
    assert two_searches.read_bytes() == before


def test_tracked_jobs_need_an_explicit_confirmation(two_searches, client, owned_rows):
    """The count travels back WITH the refusal rather than being taken on trust from the page:
    ingest runs on cron, so "it tracks nothing" is a point-in-time claim."""
    owned_rows("goner", 3, applied=1)
    before = two_searches.read_bytes()
    status, data = _remove(client)
    assert status == 409 and data["error"] == "confirm"
    assert data["jobs"] == 3 and data["applied"] == 1 and data["only_here"] == 3
    assert "3 job(s)" in data["message"]
    assert two_searches.read_bytes() == before
    assert _ids(two_searches) == ["keep", "goner"]


def test_confirmed_removal_leaves_every_stored_row_exactly_where_it_was(two_searches, client,
                                                                       owned_rows):
    owned_rows("goner", 3, applied=1)
    con = sqlite3.connect(os.environ["JOBSEARCH_DB"])
    con.execute("INSERT INTO spend_ledger (ts, search_id, feature, model, input_tokens, "
                "output_tokens, cache_write_tokens, cache_read_tokens, cost_usd) "
                "VALUES ('2026-12-01T00:00:00','goner','viability','m',1,1,0,0,0.25)")
    con.execute("INSERT INTO ingest_state (task_name, last_run_id, last_run_at) "
                "VALUES ('goner:a-task','r1','2026-12-01T00:00:00Z')")
    con.commit()
    con.close()

    status, data = _remove(client, confirm={"jobs": True})
    assert status == 200, data
    assert _ids(two_searches) == ["keep"]
    con = sqlite3.connect(os.environ["JOBSEARCH_DB"])
    assert con.execute("SELECT COUNT(*) FROM job_search_state WHERE search_id='goner'"
                       ).fetchone()[0] == 3
    assert spend.search_spend(con, "goner") == (1, 0.25)
    assert con.execute("SELECT COUNT(*) FROM ingest_state WHERE task_name LIKE 'goner:%'"
                       ).fetchone()[0] == 1
    con.close()
    # And the message has to SAY so — the rows surviving silently would read as a bug.
    assert "stay in the database" in data["message"]
    assert "$0.25" in data["message"] and "cost-per-application" in data["message"]


def test_jobs_another_search_also_tracks_are_not_counted_as_stranded(two_searches, client,
                                                                     owned_rows):
    """`only_here` is the figure nobody guesses, and the one the dialog leads with: a job that
    `keep` also tracks loses nothing when `goner` goes — so the warning must not fire about
    rows that stay on screen in the other lens."""
    owned_rows("goner", 2, also="keep")
    status, data = _remove(client)
    assert status == 409 and data["jobs"] == 2 and data["only_here"] == 0
    assert "tracked by another search too" in data["message"]
    assert "nothing will show them" not in data["message"]


def test_the_legacy_adopter_cannot_be_removed_while_legacy_rows_remain(tmp_path, monkeypatch,
                                                                       client, owned_rows,
                                                                       lens_config):
    """Removing the adopter would leave pre-split rows tagged '__default__', which no search
    can show — `ingest.adopt_legacy` warns about exactly that state."""
    searches = tmp_path / "searches"
    searches.mkdir(exist_ok=True)
    for sid in ("keep", "goner"):
        (searches / f"{sid}.toml").write_text('[viability]\nenabled = false\n', encoding="utf-8")
    canonical = tmp_path / "config.toml"
    canonical.write_text(_SYSTEM + (
        '\n[[searches]]\nsearch_id = "keep"\nsearch_name = "Keeper"\n'
        'search_config_file = "searches/keep.toml"\n'
        '\n[[searches]]\nsearch_id = "goner"\nsearch_name = "Adopter"\n'
        'search_config_file = "searches/goner.toml"\nadopts_legacy = true\n'), encoding="utf-8")
    monkeypatch.setattr(app, "_config_path", canonical)
    monkeypatch.setattr(app, "_active_config", config.load_config(canonical))
    monkeypatch.setattr(app, "_active_mtime", 0.0)
    owned_rows("__default__", 4)
    before = canonical.read_bytes()

    status, data = _remove(client, confirm={"jobs": True})
    assert status == 409
    assert "adopts_legacy" in data["message"] and "__default__" in data["message"]
    assert canonical.read_bytes() == before


def test_the_adopter_may_go_once_adoption_has_actually_happened(tmp_path, monkeypatch, client):
    """The flag outlives the migration it describes — it is inert once there are no
    `__default__` rows left, so gating on the FLAG rather than on the rows would strand a
    search nobody can remove."""
    searches = tmp_path / "searches"
    searches.mkdir(exist_ok=True)
    for sid in ("keep", "goner"):
        (searches / f"{sid}.toml").write_text('[viability]\nenabled = false\n', encoding="utf-8")
    canonical = tmp_path / "config.toml"
    canonical.write_text(_SYSTEM + (
        '\n[[searches]]\nsearch_id = "keep"\nsearch_name = "Keeper"\n'
        'search_config_file = "searches/keep.toml"\n'
        '\n[[searches]]\nsearch_id = "goner"\nsearch_name = "Adopter"\n'
        'search_config_file = "searches/goner.toml"\nadopts_legacy = true\n'), encoding="utf-8")
    monkeypatch.setattr(app, "_config_path", canonical)
    monkeypatch.setattr(app, "_active_config", config.load_config(canonical))
    monkeypatch.setattr(app, "_active_mtime", 0.0)
    assert _remove(client)[0] == 200
    assert _ids(canonical) == ["keep"]


def test_a_failed_config_write_leaves_the_lens_file_where_it_was(two_searches, client,
                                                                monkeypatch):
    """The write ORDER, which is the create's rule run backwards: the manifest entry goes
    first, so a failure at that step must leave a search that is still whole. Moving the file
    first would leave a `[[searches]]` entry naming a file that isn't there — a config that
    will not load, which on a cron box stops ingest until someone looks."""
    monkeypatch.setattr(app, "write_config_atomically", lambda *_a, **_k: "disk full")
    before = two_searches.read_bytes()
    status, data = _remove(client, keep_file=False)
    assert status == 500 and "disk full" in data["message"]
    assert two_searches.read_bytes() == before
    assert (two_searches.parent / "searches" / "goner.toml").exists()
    assert not (two_searches.parent / "searches" / "goner.toml.backup").exists()


def test_a_file_that_cannot_be_moved_is_reported_without_claiming_the_removal_failed(
        two_searches, client):
    """The config write has already succeeded by then, so the search IS gone. Reporting an
    error for the half that didn't happen would be wrong about the half that did — the same
    stance `_seed_new_feed` takes.

    The obstruction is a real one rather than a patched `os.replace`: patching that name hits
    `write_config_atomically` first (it is the same module object), which would test the
    previous case over again.
    """
    blocked = two_searches.parent / "searches" / "goner.toml.backup"
    blocked.mkdir()
    (blocked / "occupied").write_text("in the way", encoding="utf-8")
    status, data = _remove(client, keep_file=False)
    assert status == 200
    assert _ids(two_searches) == ["keep"]
    assert "could not be moved aside" in data["message"] and "harmless" in data["message"]


# ── The dialog's figures ──────────────────────────────────────────────────────────────────

def test_the_preview_reports_what_the_search_holds(two_searches, client, owned_rows):
    owned_rows("goner", 5, applied=2)
    data = client.get("/settings/search/remove?search=goner").get_json()
    assert data["jobs"] == 5 and data["applied"] == 2 and data["only_here"] == 5
    assert data["feeds"] == 1 and data["file"] == "searches/goner.toml"
    assert data["name"] == "On The Way Out" and data["last"] is False


def test_the_preview_404s_for_a_search_that_is_not_configured(two_searches, client):
    assert client.get("/settings/search/remove?search=nope").status_code == 404


def _keys_the_dialog_reads() -> set[str]:
    """Every `removeInfo.<key>` the modal's JS reads, scraped from the template.

    The same guard `test_relocate.py` puts on its dialog, and the deliberate exception to "no
    markup assertions" for the same reason: renaming a key on the server would otherwise
    render "undefined job(s)" into the sentence someone is about to decide on.
    """
    src = (pathlib.Path(app.__file__).parent / "templates" / "settings.html").read_text()
    return set(re.findall(r"removeInfo\.([a-z_]+)", src))


def test_the_dialog_reads_only_figures_the_route_actually_returns(two_searches, client):
    wanted = _keys_the_dialog_reads()
    assert wanted, "no `removeInfo.<key>` reads found — the dialog was rewritten"
    served = set(client.get("/settings/search/remove?search=goner").get_json())
    assert wanted <= served


# ── The page ──────────────────────────────────────────────────────────────────────────────

def test_a_lone_search_is_not_offered_a_remove_button(config_file, monkeypatch, client):
    """It could do nothing but explain why it can't: the manifest cannot be empty."""
    canonical = config_file(_SYSTEM, lens='[viability]\nenabled = false\n', search_id="only")
    monkeypatch.setattr(app, "_active_config", config.load_config(canonical))
    monkeypatch.setattr(app, "_active_mtime", 0.0)
    page = client.get("/settings").get_data(as_text=True)
    # The handler itself is always in the page's script block; what must be absent is any
    # button wired to it.
    assert "removeSearchOpen(this)" not in page


def test_each_search_gets_its_own_remove_button(two_searches, client):
    page = client.get("/settings").get_data(as_text=True)
    assert page.count("removeSearchOpen(this)") == 2


def test_the_removed_lens_stops_being_a_valid_target_without_breaking_the_page(two_searches,
                                                                              client):
    """The sticky `search` cookie may still name the search that just went.
    `_current_search_id` validates against the configured ids, so it falls back rather than
    inlining a dead id into every listing query."""
    client.set_cookie("search", "goner")
    assert _remove(client)[0] == 200
    assert client.get("/").status_code == 200


# ── What the inventory counts ─────────────────────────────────────────────────────────────

def test_the_bookmark_count_does_not_match_a_similarly_named_search(jobs_db):
    """An id may legally contain `_`, which LIKE reads as "any one character" — so
    `midatl_tpm:%` would also match a `midatlXtpm:` bookmark belonging to nobody."""
    jobs_db.executemany("INSERT INTO ingest_state (task_name, last_run_id, last_run_at) "
                        "VALUES (?, 'r', 'now')",
                        [("midatl_tpm:a",), ("midatlXtpm:a",), ("midatl_tpm:b",)])
    assert ingest.search_inventory(jobs_db, "midatl_tpm")["bookmarks"] == 2


def test_an_inventory_of_a_search_with_nothing_is_all_zeros(jobs_db):
    inv = ingest.search_inventory(jobs_db, "nobody")
    assert set(inv.values()) == {0} or inv == {**inv, "spend_usd": 0.0}
    assert inv["jobs"] == inv["only_here"] == inv["spend_rows"] == 0

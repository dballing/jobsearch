"""No writer may hold SQLite's write lock across a network call.

SQLite has ONE write lock per database, and Python's sqlite3 opens a transaction at the first
INSERT/UPDATE/DELETE and keeps it, lock and all, until commit. The writers commit per item, but
three places wrote something and THEN made an AI call before committing: the batch scorer's
location ledger row ahead of the scoring call, the app's single-job rescore doing the same, and
ingest's orphan-root merge ahead of the description reformat. A reasoning call outlasts the web
app's 5s busy_timeout, so changing a job's status during a run answered 503 "Database busy".

Each test here drives the REAL code path with a fake AI call that asserts, at the moment it is
called, that the connection has nothing pending. That is the property, stated where it matters:
a future write placed in front of an AI call fails here instead of surfacing months later as an
intermittent 503 nobody can reproduce.
"""
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from fixtures.home import set_home

from fixtures.tomlpath import toml_path

import ingest as ing
import runlock


def _usage():
    return SimpleNamespace(input_tokens=100, output_tokens=20,
                           cache_creation_input_tokens=0, cache_read_input_tokens=0)


# ── the helper ────────────────────────────────────────────────────────────────────────────
def test_release_commits_a_pending_write(jobs_db):
    jobs_db.execute("INSERT INTO jobs (job_id, title, company, raw, labels) "
                    "VALUES ('j1', 't', 'c', '{}', '[]')")
    assert jobs_db.in_transaction
    runlock.release_write_lock(jobs_db)
    assert not jobs_db.in_transaction


def test_release_is_a_no_op_with_nothing_pending(jobs_db):
    jobs_db.execute("SELECT 1").fetchall()          # a read never opens a transaction
    runlock.release_write_lock(jobs_db)
    assert not jobs_db.in_transaction


def test_a_released_write_is_visible_to_another_connection(tmp_path):
    """The point of releasing is that ANOTHER connection can write meanwhile, not just that a
    flag flips: with busy_timeout 0, the second writer fails at once if the lock is still held."""
    path = tmp_path / "x.db"
    a = sqlite3.connect(path)
    a.execute("PRAGMA journal_mode=WAL")
    a.execute("CREATE TABLE t (x)")
    a.commit()
    b = sqlite3.connect(path)
    b.execute("PRAGMA busy_timeout=0")
    a.execute("INSERT INTO t VALUES (1)")
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        b.execute("INSERT INTO t VALUES (2)")           # the premise: a pending write blocks
    runlock.release_write_lock(a)
    b.execute("INSERT INTO t VALUES (2)")               # and releasing it is what unblocks
    b.commit()


# ── ingest: the orphan-root merge before the reformat call ─────────────────────────────────
_DESC = ("We are hiring a senior platform engineer to own our build and release tooling. "
         "You will design CI pipelines, mentor engineers, and improve developer velocity "
         "across a fleet of services written in Go and Python. ") * 3


def _item(n):
    return {"id": str(n), "title": "Senior Platform Engineer", "organization": "Acme",
            "url": f"http://x/{n}", "description_text": _DESC}


def test_ingest_releases_the_lock_before_reformatting(jobs_db, monkeypatch, capsys):
    # Two separate roots for the same posting (fuzzy dedup off), then a third copy with dedup
    # on: it matches BOTH, so the join path merges the second root into the first — an UPDATE —
    # before reformatting the new item's description.
    ing.ingest(jobs_db, [_item(1)], "l", "careersite", fuzzy_dedup=False, search_id="default")
    ing.ingest(jobs_db, [_item(2)], "l", "careersite", fuzzy_dedup=False, search_id="default")

    calls = []

    def fake_reformat(client, description, model, effort):
        calls.append(jobs_db.in_transaction)
        return None, _usage()

    monkeypatch.setattr(ing, "reformat_description", fake_reformat)
    fmt = ing.DescriptionFormatter(client=object())
    ing.ingest(jobs_db, [_item(3)], "l", "careersite", fuzzy_dedup=True,
               formatter=fmt, search_id="default")

    # Not vacuous: the merge really happened, and the reformat really ran after it.
    assert "also linking orphan" in capsys.readouterr().out
    assert calls == [False]


# ── the batch scorer: the location ledger row before the scoring call ─────────────────────
def _scoring_install(lens_config, tmp_path):
    db = tmp_path / "jobs.db"
    cfg = lens_config(
        system=f'[basics]\ndb_path = {toml_path(db)}\nuploads_dir = {toml_path(tmp_path / "up")}\n'
               '[ai]\napi_key = "sk-ant-test"\n',
        lens='[viability]\nenabled = true\nprompt = "candidate"\n'
             'location_prompt = "anywhere in the US"\n')
    conn = ing.open_db(str(db))
    conn.execute("INSERT INTO jobs (job_id, title, company, location, raw, labels) "
                 "VALUES ('j1', 'Engineer', 'Acme', 'Austin, TX', '{}', '[]')")
    conn.execute("INSERT INTO job_search_state (job_id, search_id, status) "
                 "VALUES ('j1', 'default', 'new')")
    conn.commit()
    conn.close()
    return cfg, db


def test_rescore_releases_the_lock_before_the_scoring_call(lens_config, tmp_path, monkeypatch):
    import rescore_viability as rv
    cfg, db = _scoring_install(lens_config, tmp_path)
    set_home(monkeypatch, tmp_path)            # keep the run lock out of the real home

    opened = []
    real_open = rv.open_db
    monkeypatch.setattr(rv, "open_db", lambda p: opened.append(real_open(p)) or opened[-1])
    monkeypatch.setattr(rv.anthropic, "Anthropic", lambda **kw: object())
    monkeypatch.setattr(rv, "fetch_available_models", lambda client: [])
    monkeypatch.setattr(rv, "check_model_currency", lambda *a, **k: None)

    seen = {}

    def fake_geo(client, prompt, job, **kw):
        seen["geo"] = opened[0].in_transaction
        return "ACCEPTABLE", "Austin", _usage()

    def fake_score(client, prompt, job, **kw):
        seen["score"] = opened[0].in_transaction
        return "high", "fits", None, _usage()

    monkeypatch.setattr(rv, "assess_location_fit", fake_geo)
    monkeypatch.setattr(rv, "score_job", fake_score)
    monkeypatch.setattr(sys, "argv", ["rescore", "--config", str(cfg)])
    rv.main()

    # Both calls were made, neither with a write pending — and the geo row really was written
    # (that row is what used to hold the lock through the scoring call).
    assert seen == {"geo": False, "score": False}
    check = sqlite3.connect(db)
    features = sorted(r[0] for r in check.execute("SELECT feature FROM spend_ledger"))
    assert features == ["location", "viability"]
    assert check.execute("SELECT viability FROM job_search_state").fetchone()[0] == "high"


# ── the app's single-job Rescore: the same shape, inside a request ────────────────────────
def test_app_rescore_releases_the_lock_before_the_scoring_call(jobs_db, config_file, monkeypatch):
    import app
    config_file('[ai]\napi_key = "sk-ant-test"\n', lens=(
        '[viability]\nenabled = true\nprompt = "candidate"\n'
        'location_prompt = "anywhere in the US"\n'))
    jobs_db.execute("INSERT INTO jobs (job_id, title, company, location, raw) "
                    "VALUES ('j1', 'Engineer', 'Acme', 'Austin, TX', '{}')")
    jobs_db.execute("INSERT INTO job_search_state (job_id, search_id, status) "
                    "VALUES ('j1', 'default', 'new')")
    jobs_db.commit()

    seen = {}

    def fake_geo(client, prompt, job, **kw):
        seen["geo"] = jobs_db.in_transaction
        return "ACCEPTABLE", "Austin", _usage()

    def fake_score(client, prompt, job, **kw):
        seen["score"] = jobs_db.in_transaction
        return "high", "fits", None, _usage()

    monkeypatch.setattr(app, "assess_location_fit", fake_geo)
    monkeypatch.setattr(app, "score_job", fake_score)
    ok, msg = app._score_one_job(jobs_db, "j1")
    assert ok, msg
    assert seen == {"geo": False, "score": False}


# ── the page's retry is safe only because these routes commit ONCE, at the end ─────────────
# postRetryingBusy() re-sends a status or notes POST that came back 503. That cannot apply
# anything twice only if a 503 from these routes means NOTHING was saved, i.e. every write in
# the request sits in one transaction the failed commit discards. Holding the write lock from
# outside and posting proves it for each route the page retries; a route that grew a second
# commit (status saved, then its history write fails) would leave a trace here.
@pytest.mark.parametrize("path, form", [
    ("/job/ln_new_hot/status", {"status": "reviewing"}),
    ("/jobs/status", {"status": "skipped", "job_ids": "ln_new_hot"}),
    ("/job/ln_new_hot/notes", {"notes": "call them"}),
])
def test_a_busy_refusal_from_a_retried_route_saved_nothing(sample_app_db, monkeypatch, path, form):
    import os
    import app
    monkeypatch.setattr(app, "BUSY_TIMEOUT_MS", 0)
    db_path = os.environ["JOBSEARCH_DB"]

    def snapshot():
        c = sqlite3.connect(db_path)
        try:
            return (c.execute("SELECT status, history FROM job_search_state "
                              "WHERE job_id = 'ln_new_hot'").fetchall(),
                    c.execute("SELECT notes FROM jobs WHERE job_id = 'ln_new_hot'").fetchall())
        finally:
            c.close()

    before = snapshot()
    holder = sqlite3.connect(db_path)
    holder.execute("BEGIN IMMEDIATE")              # what a mid-item ingest looks like from here
    try:
        resp = app.app.test_client().post(path, data=form)
    finally:
        holder.rollback()
        holder.close()
    assert resp.status_code == 503
    assert snapshot() == before

    # And the retry the page makes once the lock is free does land, exactly once.
    assert app.app.test_client().post(path, data=form).status_code in (200, 204)
    assert snapshot() != before

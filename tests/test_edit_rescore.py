"""An edit that makes a job's score stale re-scores it straight away.

Three layers, each tested where it lives:
  * the batch scorer's --job-id narrowing (`build_selection`), which is what lets the app reuse
    the scorer's own rules (auto-skip, un-skip, promotion, reject-lists) instead of a copy;
  * the scheduler's queue (`Scheduler.rescore_edited` / `flush_edited`): the cap, the one-slot
    waiting, pause, and dropping work that no longer needs doing;
  * the app's after-request hook: which responses launch anything, and the header the page reads.

Processes are faked at the Runner's spawn seam, as in test_scheduler_runner.py.
"""
import sqlite3
import sys
from types import SimpleNamespace

import pytest

import app
import rescore_viability as rv
import runlock
import scheduler
from scheduler import EDIT_RESCORE_CAP, Scheduler, Watchlist
from test_scheduler_runner import Spawner, cmd, env, rows, wait_idle  # noqa: F401 (fixture)


# ── the scorer's --job-id narrowing ──────────────────────────────────────────────────────────
HASH = "h"


def _db_with(jobs):
    """An in-memory selection target: (job_id, search_id, status, needs_rescored, company)."""
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE jobs (job_id TEXT, company TEXT, job_url TEXT, apply_url TEXT, "
              "first_seen TEXT)")
    c.execute("CREATE TABLE job_search_state (job_id TEXT, search_id TEXT, status TEXT, "
              "viability TEXT, viability_prompt_hash TEXT, needs_rescored INTEGER)")
    for jid, sid, status, stale, company in jobs:
        c.execute("INSERT INTO jobs VALUES (?, ?, '', '', '2026-12-20')", (jid, company))
        c.execute("INSERT INTO job_search_state VALUES (?, ?, ?, 'medium', ?, ?)",
                  (jid, sid, status, HASH, stale))
    return c


def _selected(c, **opts):
    where, params = rv.build_selection(current_hash=HASH, **opts)
    return sorted(r[0] for r in c.execute(
        f"SELECT jobs.job_id FROM jobs JOIN job_search_state jss ON jss.job_id = jobs.job_id "
        f"{where}", params))


def test_job_ids_narrow_the_default_selection_to_those_jobs():
    c = _db_with([("a", "s", "new", 1, "X"), ("b", "s", "new", 1, "X"),
                  ("c", "s", "new", 0, "X")])
    assert _selected(c) == ["a", "b"]
    assert _selected(c, job_ids=("a",)) == ["a"]
    # Still only the STALE ones: naming a job doesn't pay to re-score a current score.
    assert _selected(c, job_ids=("a", "c")) == ["a"]


def test_job_ids_also_bound_the_reject_list_or():
    """The reject-list term is OR'd onto the default selection to reach already-scored jobs of
    a listed employer. Around an explicit job list it must not reach past it."""
    c = _db_with([("a", "s", "new", 1, "X"), ("listed", "s", "new", 0, "acme")])
    assert _selected(c, reject_companies=frozenset({"acme"})) == ["a", "listed"]
    assert _selected(c, job_ids=("a",), reject_companies=frozenset({"acme"})) == ["a"]


def test_a_multi_search_run_hands_the_job_ids_to_each_search():
    args = rv.argparse.Namespace(
        config="c.toml", dry_run=False, force=False, all=False, early_stage=False,
        autoskipped=False, status=None, current_viability=None, since=None,
        previous_days=None, reconcile_autoskipped=False, verbose=False, job_id=["a", "b"])
    out = rv._passthrough_argv(args)
    assert out[-4:] == ["--job-id", "a", "--job-id", "b"]


# ── the scheduler's queue ────────────────────────────────────────────────────────────────────
def _search(sid, enabled=True):
    return SimpleNamespace(id=sid, config={"viability": {"enabled": enabled}})


def _sched(env, searches=("s1",), sp=None, disabled=()):
    cfg = SimpleNamespace(shared={"scheduler": env.settings},
                          searches=[_search(s) for s in searches]
                          + [_search(s, enabled=False) for s in disabled])
    sp = sp or Spawner(codes=(0,) * 20)
    s = Scheduler(env.db, env.cfg, config=lambda: cfg, watch=lambda c: Watchlist([]), spawn=sp)
    return s, sp


def _stale(env, *pairs, stale=1):
    c = sqlite3.connect(env.db)
    for jid, sid in pairs:
        c.execute("INSERT INTO job_search_state (job_id, search_id, needs_rescored) "
                  "VALUES (?, ?, ?)", (jid, sid, stale))
    c.commit()
    c.close()


def _flags(sp, i=0):
    argv = cmd(sp.calls[i][0])
    return argv[argv.index("--config") + 2:]


def test_an_edit_launches_the_scorer_for_just_that_job(env):
    _stale(env, ("j1", "s1"), ("other", "s1"))
    s, sp = _sched(env)
    assert s.rescore_edited(["j1"]) == "queued"
    wait_idle(s.runner)
    assert cmd(sp.calls[0][0])[1] == scheduler.SCRIPTS["rescore"]
    # One search holds it, so name that search: no child per search finding nothing.
    assert _flags(sp) == ["--search", "s1", "--job-id", "j1"]
    run = rows(env.db)[0]
    assert (run["kind"], run["trigger"]) == ("rescore", "edit")


def test_a_job_stale_in_several_searches_is_scored_in_each(env):
    _stale(env, ("j1", "s1"), ("j1", "s2"))
    s, sp = _sched(env, searches=("s1", "s2"))
    s.rescore_edited(["j1"])
    wait_idle(s.runner)
    assert _flags(sp) == ["--job-id", "j1"]          # no --search: the scorer fans out


def test_a_search_with_scoring_off_is_not_launched_for(env):
    _stale(env, ("j1", "off"))
    s, sp = _sched(env, searches=("s1",), disabled=("off",))
    s.rescore_edited(["j1"])
    assert sp.calls == [] and rows(env.db) == []


def test_more_than_the_cap_is_left_for_the_scheduled_run(env):
    ids = [f"j{i}" for i in range(EDIT_RESCORE_CAP + 1)]
    _stale(env, *[(j, "s1") for j in ids])
    s, sp = _sched(env)
    assert s.rescore_edited(ids) == "deferred"
    assert sp.calls == []
    assert s.rescore_edited(ids[:EDIT_RESCORE_CAP]) == "queued"     # the cap itself is fine
    wait_idle(s.runner)
    assert len(sp.calls) == 1


def test_paused_scheduling_starts_nothing(env):
    _stale(env, ("j1", "s1"))
    c = sqlite3.connect(env.db)
    scheduler.set_paused(c, True)
    c.close()
    s, sp = _sched(env)
    assert s.rescore_edited(["j1"]) == ""
    assert sp.calls == []


def test_edits_during_a_run_wait_for_it_and_then_go_together(env):
    _stale(env, ("j1", "s1"), ("j2", "s1"), ("j3", "s1"))
    sp = Spawner(codes=(0,) * 5, hold=True)
    s, _ = _sched(env, sp=sp)
    s.runner.launch("ingest", "manual")             # the slot is taken
    assert s.rescore_edited(["j1"]) == "queued"
    assert s.rescore_edited(["j2", "j3"]) == "queued"
    assert len(sp.calls) == 1                       # nothing yet: it waits, it isn't refused
    sp.procs[0].done.set()                          # the fetch ends ...
    wait_until(lambda: len(sp.calls) == 2)
    assert _flags(sp, 1) == ["--search", "s1", "--job-id", "j1", "--job-id", "j2",
                             "--job-id", "j3"]      # ... and ONE run takes all three
    sp.procs[1].done.set()
    wait_idle(s.runner)


def test_jobs_a_scheduled_run_already_scored_are_dropped(env):
    _stale(env, ("j1", "s1"), stale=0)              # scored meanwhile: nothing left to do
    s, sp = _sched(env)
    s.rescore_edited(["j1"])
    assert sp.calls == [] and rows(env.db) == []
    assert s.flush_edited() is None                 # and it doesn't linger in the queue


def test_a_held_writer_lock_waits_without_recording_a_skip_every_tick(env):
    _stale(env, ("j1", "s1"))
    # Cron does the fetching here ([scheduler] enabled = false), which is exactly when another
    # process holding the lock is likely — and the tick must still give the edit its turn.
    env.settings["enabled"] = False
    s, sp = _sched(env)
    held = runlock.try_acquire_run_lock(env.db)
    try:
        s.rescore_edited(["j1"])
        s.tick()
        s.tick()
    finally:
        held.close()
    assert sp.calls == [] and rows(env.db) == []    # a cron run has the database
    s.tick()                                        # it finished: the next tick goes
    wait_idle(s.runner)
    assert _flags(sp) == ["--search", "s1", "--job-id", "j1"]


def wait_until(cond, timeout=5):
    import time
    end = time.time() + timeout
    while not cond() and time.time() < end:
        time.sleep(0.01)
    assert cond()


# ── the app's after-request hook ─────────────────────────────────────────────────────────────
class FakeScheduler:
    def __init__(self, outcome="queued"):
        self.calls = []
        self.outcome = outcome

    def rescore_edited(self, job_ids):
        self.calls.append(set(job_ids))
        return self.outcome


@pytest.fixture
def fake_sched(monkeypatch):
    f = FakeScheduler()
    monkeypatch.setattr(app, "_scheduler", f)
    return f


def test_an_edit_route_hands_its_stale_job_to_the_scheduler(sample_app_db, fake_sched):
    resp = app.app.test_client().post("/job/cs_review/title_actual",
                                      data={"title_actual": "Real Title"})
    assert resp.status_code == 204
    assert fake_sched.calls == [{"cs_review"}]
    assert resp.headers["X-Rescore"] == "queued"


def test_a_failed_edit_launches_nothing(sample_app_db, fake_sched):
    resp = app.app.test_client().post("/job/nope/title_actual", data={"title_actual": "X"})
    assert resp.status_code == 404
    assert fake_sched.calls == []
    assert "X-Rescore" not in resp.headers


def test_an_edit_that_changes_nothing_launches_nothing(sample_app_db, fake_sched):
    client = app.app.test_client()
    client.post("/job/cs_review/title_actual", data={"title_actual": "Same"})
    fake_sched.calls.clear()
    client.post("/job/cs_review/title_actual", data={"title_actual": "Same"})
    assert fake_sched.calls == []


def test_a_page_that_edits_nothing_launches_nothing(sample_app_db, fake_sched):
    assert app.app.test_client().get("/").status_code == 200
    assert fake_sched.calls == []


def test_a_deferred_edit_says_how_many_jobs(sample_app_db, fake_sched):
    fake_sched.outcome = "deferred"
    resp = app.app.test_client().post("/job/cs_review/title_actual",
                                      data={"title_actual": "Real Title"})
    assert resp.headers["X-Rescore"] == "deferred"
    assert resp.headers["X-Rescore-Count"] == "1"


def test_a_scheduler_failure_never_fails_the_saved_edit(sample_app_db, fake_sched):
    def boom(_):
        raise RuntimeError("no")
    fake_sched.rescore_edited = boom
    resp = app.app.test_client().post("/job/cs_review/title_actual",
                                      data={"title_actual": "Real Title"})
    assert resp.status_code == 204
    con = sqlite3.connect(app.DB_PATH)
    stale = con.execute("SELECT needs_rescored FROM job_search_state WHERE job_id = ?",
                        ("cs_review",)).fetchone()[0]
    con.close()
    assert stale == 1               # still marked: the scheduled run picks it up as before


def test_without_a_scheduler_an_edit_just_marks_the_job(sample_app_db, monkeypatch):
    monkeypatch.setattr(app, "_scheduler", None)
    resp = app.app.test_client().post("/job/cs_review/title_actual",
                                      data={"title_actual": "Real Title"})
    assert resp.status_code == 204 and "X-Rescore" not in resp.headers


def test_an_edit_run_is_labelled_as_one():
    assert app._run_label("rescore", False, None, "edit") == "Re-scoring the jobs you edited"
    assert app._run_label("rescore", False, None, "manual") == "Scoring jobs"


def test_a_request_that_marked_jobs_and_then_failed_launches_nothing(fake_sched):
    """No route today marks a job and then answers with an error, so drive the hook directly:
    a 4xx/5xx may mean the change was never committed, and a billed run must not follow it."""
    with app.app.test_request_context("/"):
        app._note_stale(["j1"])
        resp = app._rescore_edited(app.make_response(("boom", 500)))
    assert fake_sched.calls == [] and "X-Rescore" not in resp.headers
    with app.app.test_request_context("/"):
        app._note_stale(["j1"])
        resp = app._rescore_edited(app.make_response(("", 204)))
    assert fake_sched.calls == [{"j1"}]


def test_marking_a_job_outside_a_request_is_harmless(sample_app_db):
    con = sqlite3.connect(app.DB_PATH)
    app._mark_stale(con, ["cs_review"])         # e.g. a helper driven by a test or a tool
    assert con.execute("SELECT needs_rescored FROM job_search_state WHERE job_id = ?",
                       ("cs_review",)).fetchone()[0] == 1
    con.close()

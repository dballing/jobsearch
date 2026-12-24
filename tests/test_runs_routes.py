"""The Runs page, its JSON routes, the butter bar's status, and the rescore options.

A real `scheduler.Scheduler` is installed with processes faked at its spawn seam, so the
routes go through the real one-slot launch path; HOME is pointed at a tmp dir so the writer and
leader locks are throwaway. Markup isn't asserted on, except that the notices appear at all.
"""
import os
import re
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from fixtures.home import set_home

import app
import config
import rescore_viability as rv
import runlock
import scheduler


class FakeProc:
    def __init__(self, pid, hold):
        self.pid = pid
        self.done = threading.Event()
        if not hold:
            self.done.set()

    def wait(self):
        self.done.wait(5)
        return 0


class Spawner:
    def __init__(self, hold=False):
        self.calls, self.procs, self.hold = [], [], hold

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        p = FakeProc(80000 + len(self.calls), self.hold)
        self.procs.append(p)
        return p


@pytest.fixture
def db_rows():
    def clear():
        c = sqlite3.connect(app.DB_PATH)
        c.execute("DELETE FROM scheduler_runs")
        c.execute("DELETE FROM scheduler_state")
        c.commit()
        c.close()
    clear()
    yield
    clear()


@pytest.fixture
def sched(tmp_path, monkeypatch, db_rows):
    set_home(monkeypatch, tmp_path / "home")
    sp = Spawner()
    s = scheduler.Scheduler(app.DB_PATH, str(tmp_path / "config.toml"),
                            config=app._scheduler_config, watch=lambda c: None, spawn=sp)
    s.runner._settings = lambda: {"ingest_log": str(tmp_path / "i.log"),
                                  "viability_log": str(tmp_path / "v.log")}
    monkeypatch.setattr(app, "_scheduler", s)
    monkeypatch.setattr(app, "_scheduler_blocker", lambda: None)
    s.spawner = sp
    return s


@pytest.fixture
def client():
    return app.app.test_client()


def wait_idle(s):
    end = time.time() + 5
    while s.runner.busy() and time.time() < end:
        time.sleep(0.01)


def insert_run(**kw):
    row = {"kind": "ingest", "trigger": "scheduled", "started_at": "2026-12-19T10:00:00Z"}
    row.update(kw)
    c = sqlite3.connect(app.DB_PATH)
    cur = c.execute(f"INSERT INTO scheduler_runs ({','.join(row)}) VALUES "
                    f"({','.join('?' * len(row))})", list(row.values()))
    c.commit()
    c.close()
    return cur.lastrowid


# ── the page and the status ───────────────────────────────────────────────────────────────
def test_the_page_renders_without_a_scheduler(client, db_rows):
    assert client.get("/runs").status_code == 200


def test_the_page_renders_with_runs_and_a_live_one(client, sched):
    insert_run(ended_at="2026-12-19T10:01:00Z", outcome="ok")
    sched.spawner.hold = True
    client.post("/runs/ingest")
    assert client.get("/runs").status_code == 200
    assert client.get("/").status_code == 200              # the bar renders mid-run
    sched.spawner.hold = False                              # the chained scoring run
    sched.spawner.procs[0].done.set()
    wait_idle(sched)


def test_status_idle(client, db_rows):
    s = client.get("/runs/status").get_json()
    assert s["state"] == "idle" and s["run"] is None and s["controls"] is False


def test_status_shows_a_run_another_instance_is_doing(client, db_rows):
    rid = insert_run()
    s = client.get("/runs/status").get_json()
    assert s["state"] == "running" and s["run"]["id"] == rid and not s["controls"]


def test_status_paused(client, db_rows):
    client.post("/runs/pause")
    assert client.get("/runs/status").get_json()["state"] == "paused"
    client.post("/runs/resume")
    assert client.get("/runs/status").get_json()["state"] == "idle"


def test_the_outcome_counts_the_new_jobs_and_reports_a_chain_as_one(client, db_rows):
    c = sqlite3.connect(app.DB_PATH)
    c.execute("DELETE FROM jobs")
    c.execute("DELETE FROM job_search_state")
    for jid, ts in [("n0", "2026-12-19 10:00:30"), ("n1", "2026-12-19 10:00:30"),
                    ("n2", "2026-12-19 10:00:30"), ("old", "2026-12-18 10:00:30")]:
        c.execute("INSERT INTO jobs (job_id, title, company, raw, labels, first_seen) "
                  "VALUES (?, 't', 'c', '{}', '[]', ?)", (jid, ts))
        # The count is of rows on a search's LIST, so a posting no search holds is none.
        c.execute("INSERT INTO job_search_state (job_id, search_id, first_seen) "
                  "VALUES (?, ?, ?)", (jid, app.current_config().searches[0].id, ts))
    c.commit()
    c.close()
    try:
        ing = insert_run(ended_at="2026-12-19T10:01:00Z", outcome="ok")
        last = client.get("/runs/status").get_json()["last"]
        assert (last["kind"], last["new_jobs"]) == ("ingest", 3)
        insert_run(kind="rescore", started_at="2026-12-19T10:01:00Z",
                   ended_at="2026-12-19T10:03:00Z", outcome="ok", chain_id=ing)
        last = client.get("/runs/status").get_json()["last"]
        assert (last["kind"], last["new_jobs"]) == ("chain", 3)
    finally:
        c = sqlite3.connect(app.DB_PATH)
        c.execute("DELETE FROM jobs")
        c.execute("DELETE FROM job_search_state")
        c.commit()
        c.close()


@pytest.mark.parametrize("runs", [[], [dict(ended_at="x", outcome="ok")], [dict()],
                                  [dict(ended_at="x", outcome="ok"), dict()]],
                         ids=["never-run", "idle", "running", "running-after-one"])
def test_the_page_and_its_poller_agree_on_the_current_state(client, db_rows, runs):
    """The page reloads when what it was rendered with differs from what the poll reports. If
    the two spelled one state differently it would reload for ever."""
    for r in runs:
        insert_run(**r)
    seen = re.search(r'data-seen="([^"]*)"', client.get("/runs").get_data(as_text=True)).group(1)
    s = client.get("/runs/status").get_json()
    # The same three fields, spelled the way runs.html's listener spells them.
    assert seen == "/".join([s["state"], str((s["run"] or {}).get("id", "")),
                             str((s["last"] or {}).get("id", ""))])


def test_a_skipped_run_is_not_reported_as_the_last_outcome(client, db_rows):
    insert_run(ended_at="2026-12-19T10:01:00Z", outcome="ok")
    insert_run(started_at="2026-12-19T11:00:00Z", ended_at="2026-12-19T11:00:00Z",
               outcome="skipped")
    assert client.get("/runs/status").get_json()["last"]["outcome"] == "ok"


# ── the log ───────────────────────────────────────────────────────────────────────────────
def test_the_log_is_read_from_the_offset(client, db_rows, tmp_path):
    log = tmp_path / "x.log"
    log.write_bytes(b"before|this run's output|after")
    rid = insert_run(ended_at="2026-12-19T10:01:00Z", outcome="ok", log_path=str(log),
                     log_inode=os.stat(log).st_ino, log_start=7, log_end=24)
    d = client.get(f"/runs/{rid}/log").get_json()
    assert d["text"] == "this run's output" and d["done"]
    d = client.get(f"/runs/{rid}/log?from=5").get_json()
    assert d["text"] == "run's output"


def test_a_rotated_away_log_says_so(client, db_rows, tmp_path):
    rid = insert_run(ended_at="2026-12-19T10:01:00Z", outcome="ok",
                     log_path=str(tmp_path / "gone.log"), log_inode=1, log_start=0, log_end=5)
    d = client.get(f"/runs/{rid}/log").get_json()
    assert d["gone"] and "rotated" in d["note"]


def test_an_unknown_run_is_404(client, db_rows):
    assert client.get("/runs/99999/log").status_code == 404


# ── launching from the page ───────────────────────────────────────────────────────────────
def test_nothing_launches_without_this_process_owning_the_slot(client, db_rows):
    for path in ("/runs/ingest", "/runs/rescore", "/runs/1/abort"):
        assert client.post(path, json={}).status_code == 409


def test_run_full_ingestion_now_is_the_chain_through_the_one_slot(client, sched):
    r = client.post("/runs/ingest")
    assert r.status_code == 200
    end = time.time() + 5
    while len(sched.spawner.calls) < 2 and time.time() < end:
        time.sleep(0.01)
    wait_idle(sched)
    assert [c[c.index(scheduler.WRAPPER_MARK) + 2] for c in sched.spawner.calls] == [
        scheduler.SCRIPTS["ingest"],
                                                   scheduler.SCRIPTS["rescore"]]


def test_a_second_click_while_busy_is_refused(client, sched):
    sched.spawner.hold = True
    client.post("/runs/ingest")
    r = client.post("/runs/rescore", json={"options": {}, "plain": True})
    assert r.status_code == 409 and "already going" in r.get_json()["error"]
    sched.spawner.hold = False                              # the chained scoring run
    sched.spawner.procs[0].done.set()
    wait_idle(sched)


def test_a_held_writer_lock_is_reported_as_skipped(client, sched):
    held = runlock.try_acquire_run_lock(app.DB_PATH)
    try:
        r = client.post("/runs/ingest")
    finally:
        held.close()
    assert r.status_code == 409 and "skipped" in r.get_json()["error"]
    assert sched.spawner.calls == []


def test_plain_rescore_is_the_scheduled_run_launched_at_once(client, sched):
    r = client.post("/runs/rescore", json={"options": {}, "plain": True})
    wait_idle(sched)
    assert r.status_code == 200
    assert sched.spawner.calls[0][-2] == "--config"        # nothing after --config <path>


def test_the_options_dialog_always_plans_first_even_unchanged(client, sched):
    r = client.post("/runs/rescore", json={"options": {}})
    assert "plan" in r.get_json() and sched.spawner.calls == []


def test_a_bad_option_is_refused(client, sched):
    r = client.post("/runs/rescore", json={"options": {"scope": "status", "status": "nope"}})
    assert r.status_code == 400 and "nope" in r.get_json()["error"]
    r = client.post("/runs/rescore", json={"options": {"since": "2026-12-01",
                                                       "previous_days": "3"}})
    assert r.status_code == 400 and sched.spawner.calls == []


def test_confirm_launches_with_the_whitelisted_flags(client, sched):
    opts = {"scope": "all", "force": True, "previous_days": "3"}
    r = client.post("/runs/rescore", json={"options": opts, "confirm": True})
    wait_idle(sched)
    assert r.status_code == 200
    argv = sched.spawner.calls[0]
    assert argv[argv.index("--config") + 2:] == ["--all", "--previous-days", "3", "--force"]


# ── the plan ──────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def scoring_config(lens_config, monkeypatch):
    p = lens_config(lens='[viability]\nenabled = true\nprompt = "about me"\n')
    cfg = config.load_config(p)
    monkeypatch.setattr(app, "current_config", lambda: cfg)
    return cfg


def test_the_plan_counts_with_the_runs_own_selection(client, sched, sample_app_db,
                                                     scoring_config):
    opts = {"scope": "all", "force": True}
    plan = client.post("/runs/rescore", json={"options": opts}).get_json()["plan"]
    s = scoring_config.searches[0]
    c = sqlite3.connect(app.DB_PATH)
    want = rv.count_selection(c, s.config, s.id, all_statuses=True, force=True)
    c.close()
    assert plan["total"] == want > 0
    assert plan["cost"] is None                             # no ledger, so no rate: no figure
    assert any("bills each one again" in w for w in plan["warnings"])
    assert any("nobody is going to read" in w for w in plan["warnings"])
    assert sched.spawner.calls == []


def test_a_search_with_scoring_off_says_so(client, sched, sample_app_db, lens_config,
                                           monkeypatch):
    cfg = config.load_config(lens_config(lens=""))
    monkeypatch.setattr(app, "current_config", lambda: cfg)
    plan = client.post("/runs/rescore", json={"options": {}}).get_json()["plan"]
    assert plan["searches"][0]["note"] == "scoring is off" and plan["total"] == 0


def test_a_big_selection_names_its_size_on_the_button(client, sched, sample_app_db,
                                                      scoring_config, monkeypatch):
    monkeypatch.setattr(scheduler, "BIG_RESCORE_JOBS", 0)
    monkeypatch.setattr(app.spend, "viability_cost_per_job", lambda db, sid: 0.01)
    plan = client.post("/runs/rescore", json={"options": {"scope": "all", "force": True}}
                       ).get_json()["plan"]
    assert plan["big"] and plan["button"].startswith(f"Score {plan['total']:,} jobs, about $")


# ── abort and pause ───────────────────────────────────────────────────────────────────────
def test_abort_refuses_a_run_that_is_not_live(client, sched):
    r = client.post("/runs/12345/abort")
    assert r.status_code == 409 and "isn't the one" in r.get_json()["error"]


def test_pause_works_without_owning_the_slot(client, db_rows):
    """Pausing BEFORE a restart is exactly when someone wants it."""
    assert client.post("/runs/pause").status_code == 200
    c = sqlite3.connect(app.DB_PATH)
    assert scheduler.is_paused(c)
    c.close()


# ── the cron notice ───────────────────────────────────────────────────────────────────────
def test_a_cron_line_running_ingest_is_noticed(client, db_rows, monkeypatch):
    monkeypatch.setattr(app, "_read_crontab", lambda: (
        "# 0 * * * * /old/ingest.sh\n"
        "0 1,5 * * * /x/ingest.sh >> /x/ingest.log 2>&1 && /x/rescore_viability.sh\n"
        "*/5 * * * * /usr/bin/something-else\n"))
    assert app.cron_ingest_lines() == [
        "0 1,5 * * * /x/ingest.sh >> /x/ingest.log 2>&1 && /x/rescore_viability.sh"]
    assert b"Your crontab still runs ingest" in client.get("/").data
    assert b"/x/ingest.sh" in client.get("/runs").data


def test_no_cron_notice_when_the_scheduler_is_off(client, db_rows, monkeypatch, lens_config):
    cfg = config.load_config(lens_config(system="[scheduler]\nenabled = false\n"))
    monkeypatch.setattr(app, "current_config", lambda: cfg)
    monkeypatch.setattr(app, "_read_crontab", lambda: "0 * * * * /x/ingest.sh\n")
    assert b"Your crontab still runs ingest" not in client.get("/").data


# ── rescore_argv, pure ────────────────────────────────────────────────────────────────────
def test_an_empty_form_is_the_scheduled_run():
    assert scheduler.rescore_argv({}, ["a"]) == ([], {}, [])


def test_every_field_maps_to_its_flag_and_nothing_else():
    flags, sel, warn = scheduler.rescore_argv(
        {"search": "a", "scope": "status", "status": "skipped", "current_viability": "LOW",
         "since": "2026-12-01", "force": "on", "smuggled": "--all"}, ["a"])
    assert flags == ["--search", "a", "--status", "skipped", "--current-viability", "low",
                     "--since", "2026-12-01", "--force"]
    assert sel == {"status": "skipped", "current_viability": "low", "since": "2026-12-01",
                   "force": True}
    assert len(warn) == 2


@pytest.mark.parametrize("form, why", [
    ({"search": "zzz"}, "no search"),
    ({"scope": "everything"}, "Unknown scope"),
    ({"scope": "status", "status": "bogus"}, "bogus"),
    ({"current_viability": "great"}, "great"),
    ({"since": "yesterday"}, "yesterday"),
    ({"previous_days": "0"}, ">= 1"),
    ({"since": "2026-12-01", "previous_days": "2"}, "not both"),
])
def test_bad_forms_are_refused_in_the_clis_own_words(form, why):
    out = scheduler.rescore_argv(form, ["a"])
    assert isinstance(out, str) and why in out


@pytest.mark.parametrize("scope, key", [("early_stage", "early_stage"),
                                        ("autoskipped", "autoskipped"),
                                        ("all", "all_statuses")])
def test_each_scope_selects_what_the_cli_would(scope, key):
    flags, sel, _ = scheduler.rescore_argv({"scope": scope}, [])
    assert sel == {key: True} and len(flags) == 1


def test_removing_the_cron_line_clears_the_notice_without_a_restart(client, db_rows,
                                                                    monkeypatch):
    """Following the notice's own advice must be enough: the Runs page re-reads at once,
    and other pages within CRON_RECHECK_SECONDS — not only after the app restarts."""
    tab = {"text": "0 * * * * /x/ingest.sh\n"}
    monkeypatch.setattr(app, "_read_crontab", lambda: tab["text"])
    assert b"Your crontab still runs ingest" in client.get("/").data
    tab["text"] = "# 0 * * * * /x/ingest.sh\n"                # commented out: not active
    assert b"/x/ingest.sh" not in client.get("/runs").data   # the Runs page reads fresh
    assert b"Your crontab still runs ingest" not in client.get("/").data

    tab["text"] = "0 * * * * /x/ingest.sh\n"
    monkeypatch.setitem(app._cron_memo, "read_at", 0.0)       # the recheck interval has passed
    assert b"Your crontab still runs ingest" in client.get("/").data


def test_ordinary_pages_reuse_a_recent_reading(client, db_rows, monkeypatch):
    reads = []
    monkeypatch.setattr(app, "_read_crontab", lambda: reads.append(1) or "")
    for _ in range(3):
        client.get("/runs/status")
        client.get("/")
    assert len(reads) == 1

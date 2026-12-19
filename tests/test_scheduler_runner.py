"""The scheduler's acting half: the one slot, launching, chaining, aborting, pausing, leading.

Processes are faked at `Runner`'s single `spawn` seam, except abort, which has to signal a real
process group (a `sleep`, started the way the Runner starts things). HOME is pointed at a tmp
dir so the writer and leader locks never touch the real ~/.cache/jobsearch.
"""
import os
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from fixtures.home import set_home

import ingest
import osdeps
import runlock
import scheduler
from scheduler import Runner, Scheduler, Watched, Watchlist

UTC = timezone.utc


@pytest.fixture
def env(tmp_path, monkeypatch):
    set_home(monkeypatch, tmp_path / "home")
    db = str(tmp_path / "jobs.db")
    c = sqlite3.connect(db)
    c.executescript(ingest.SCHEMA)
    c.close()
    cfg = tmp_path / "config.toml"
    cfg.write_text("")
    settings = {"enabled": True, "settle_minutes": 10, "fallback_minutes": 60,
                "ingest_log": str(tmp_path / "ingest.log"),
                "viability_log": str(tmp_path / "viability.log"), "log_max_mb": 10}
    return SimpleNamespace(db=db, cfg=str(cfg), tmp=tmp_path, settings=settings)


class FakeProc:
    _next_pid = 90000

    def __init__(self, code=0):
        FakeProc._next_pid += 1
        self.pid = FakeProc._next_pid
        self.code = code
        self.done = threading.Event()

    def wait(self):
        self.done.wait(5)
        return self.code


class Spawner:
    """Records each spawn; `codes` gives each process's exit code in order; `write` is copied
    into the child's stdout as if the child had printed it."""

    def __init__(self, codes=(0, 0, 0), write=b"", hold=False):
        self.calls = []
        self.procs = []
        self.codes = list(codes)
        self.write = write
        self.hold = hold
        self.during = None

    def __call__(self, argv, **kw):
        if self.write:
            kw["stdout"].write(self.write)
            kw["stdout"].flush()
        self.calls.append((argv, kw))
        if self.during:
            self.during(argv)
        p = FakeProc(self.codes.pop(0) if self.codes else 0)
        if not self.hold:
            p.done.set()
        self.procs.append(p)
        return p


def cmd(argv):
    """The real command inside the exit-code wrapper (`python runwrap.py <command>`)."""
    return argv[argv.index(scheduler.WRAPPER_MARK) + 1:]


def wait_idle(runner, timeout=5):
    end = time.time() + timeout
    while runner.busy() and time.time() < end:
        time.sleep(0.01)
    assert not runner.busy()


def rows(db):
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in c.execute("SELECT * FROM scheduler_runs ORDER BY id")]
    finally:
        c.close()


def runner(env, spawn, **kw):
    return Runner(env.db, env.cfg, settings=lambda: env.settings, spawn=spawn, **kw)


# ── launching ─────────────────────────────────────────────────────────────────────────────
def test_launch_runs_the_script_against_the_apps_own_config(env):
    sp = Spawner()
    r = runner(env, sp)
    res = r.launch("ingest", "manual")
    wait_idle(r)
    argv, kw = sp.calls[0]
    assert cmd(argv)[1:] == [scheduler.SCRIPTS["ingest"], "--config", os.path.abspath(env.cfg)]
    assert kw["cwd"] == scheduler.REPO_ROOT
    for k, v in osdeps.detached_spawn_kwargs().items():     # survives a reloader restart
        assert kw[k] == v
    assert kw["env"]["PYTHONUNBUFFERED"] == "1"
    row = rows(env.db)[0]
    assert (row["id"], row["kind"], row["trigger"], row["outcome"]) == (res.run_id, "ingest",
                                                                         "manual", "ok")
    assert row["pid"] == sp.procs[0].pid and row["ended_at"]


def test_flags_follow_the_config(env):
    sp = Spawner()
    r = runner(env, sp)
    r.launch("rescore", "manual", flags=["--search", "x", "--force"])
    wait_idle(r)
    assert sp.calls[0][0][-5:] == ["--config", os.path.abspath(env.cfg), "--search", "x", "--force"]


def test_the_runs_output_is_exactly_its_byte_range(env):
    (env.tmp / "ingest.log").write_bytes(b"older output from some earlier run\n")
    sp = Spawner(write=b"fetched 3 runs\n")
    r = runner(env, sp)
    r.launch("ingest", "manual")
    wait_idle(r)
    row = rows(env.db)[0]
    data, _, done = scheduler.read_log_slice(row["log_path"], row["log_inode"],
                                             row["log_start"], row["log_end"])
    assert done
    assert b"fetched 3 runs" in data and b"older output" not in data


def test_a_big_log_rotates_and_an_old_runs_slice_follows_it(env):
    env.settings["log_max_mb"] = 0.00001                    # ~10 bytes
    sp = Spawner(write=b"first run output\n")
    r = runner(env, sp)
    r.launch("ingest", "manual")
    wait_idle(r)
    first = rows(env.db)[0]
    sp.write = b"second run output\n"
    r.launch("ingest", "manual")
    wait_idle(r)
    assert os.path.exists(first["log_path"] + ".1")
    data, _, _ = scheduler.read_log_slice(first["log_path"], first["log_inode"],
                                          first["log_start"], first["log_end"])
    assert b"first run output" in data and b"second" not in data


def test_a_slice_whose_file_is_gone_says_so(env):
    assert scheduler.read_log_slice(str(env.tmp / "nope.log"), 123, 0, 10) is None


# ── the one slot ──────────────────────────────────────────────────────────────────────────
def test_a_launch_while_the_slot_is_busy_is_refused(env):
    sp = Spawner(hold=True)
    r = runner(env, sp)
    r.launch("ingest", "manual")
    res = r.launch("rescore", "manual")
    assert res.refused and "ingest" in res.refused
    assert len(sp.calls) == 1
    sp.procs[0].done.set()
    wait_idle(r)


def test_a_held_writer_lock_is_recorded_as_skipped_without_starting_anything(env):
    held = runlock.try_acquire_run_lock(env.db)
    try:
        sp = Spawner()
        advanced = []
        r = runner(env, sp, on_ingest_launch=advanced.append)
        res = r.launch("ingest", "scheduled")
    finally:
        held.close()
    assert res.skipped and sp.calls == []
    assert rows(env.db)[0]["outcome"] == "skipped"
    assert len(advanced) == 1          # the other run covers this due time: no skip per tick


# ── chaining ──────────────────────────────────────────────────────────────────────────────
def test_a_successful_fetch_chains_scoring(env):
    sp = Spawner(codes=(0, 0))
    r = runner(env, sp)
    first = r.launch("ingest", "scheduled", chain=True)
    end = time.time() + 5
    while len(rows(env.db)) < 2 and time.time() < end:
        time.sleep(0.01)
    wait_idle(r)
    ing, res = rows(env.db)
    assert res["kind"] == "rescore" and res["chain_id"] == first.run_id
    assert sp.calls[1][0][-2:] == ["--config", os.path.abspath(env.cfg)]   # the default run


def test_a_failed_fetch_does_not_chain(env):
    sp = Spawner(codes=(1,))
    r = runner(env, sp)
    r.launch("ingest", "scheduled", chain=True)
    wait_idle(r)
    time.sleep(0.05)
    assert [x["kind"] for x in rows(env.db)] == ["ingest"]
    assert rows(env.db)[0]["outcome"] == "failed"


def test_nothing_can_slip_in_between_a_fetch_and_its_scoring(env):
    """The slot is never free between the two: a click landing at that moment is refused."""
    results = []
    sp = Spawner(codes=(0, 0))
    r = runner(env, sp)

    def during(argv):
        if cmd(argv)[1] == scheduler.SCRIPTS["rescore"]:
            t = threading.Thread(target=lambda: results.append(r.launch("ingest", "manual")))
            t.start()
            sp.racer = t

    sp.during = during
    r.launch("ingest", "scheduled", chain=True)
    end = time.time() + 5
    while not hasattr(sp, "racer") and time.time() < end:
        time.sleep(0.01)
    sp.racer.join(5)
    wait_idle(r)
    assert results and results[0].refused


# ── abort ─────────────────────────────────────────────────────────────────────────────────
def real_spawn(argv, **kw):
    """Start something that runs until killed, the way the Runner starts things."""
    # Python, not `sleep`: Windows has no such binary.
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                            stdout=kw["stdout"], stderr=kw["stderr"], start_new_session=True)


def test_abort_signals_the_process_group(env):
    r = runner(env, real_spawn)
    res = r.launch("ingest", "manual", chain=True)
    held = runlock.try_acquire_run_lock(env.db)            # the child would hold this
    try:
        assert r.abort(res.run_id) is None
        wait_idle(r)
    finally:
        held.close()
    row = rows(env.db)[0]
    assert row["outcome"] == "aborted"
    assert len(rows(env.db)) == 1                          # and no scoring chained after it
    # Cleared on the row too: a restart before the run ends must not revive the chain.
    assert row["chain"] == 0


def test_abort_refuses_a_run_that_is_not_the_live_one(env):
    r = runner(env, Spawner())
    assert "isn't the one" in r.abort(12345)


def test_abort_refuses_when_nobody_holds_the_writer_lock(env):
    """A live pid with no lock held may be a recycled pid: never signal it."""
    r = runner(env, real_spawn)
    res = r.launch("ingest", "manual")
    try:
        assert "isn't holding the database" in r.abort(res.run_id)
    finally:
        osdeps.stop_tree(r.current["pid"])
        wait_idle(r)


def test_abort_refuses_a_dead_pid(env):
    sp = Spawner(hold=True)
    r = runner(env, sp)
    res = r.launch("ingest", "manual")
    assert "already ended" in r.abort(res.run_id)          # the fake pid isn't a real process
    sp.procs[0].done.set()
    wait_idle(r)


# ── restarts ──────────────────────────────────────────────────────────────────────────────
def test_a_run_left_unfinished_by_a_previous_instance_reads_as_unknown(env):
    c = sqlite3.connect(env.db)
    c.execute("INSERT INTO scheduler_runs (kind, trigger, pid, started_at) "
              "VALUES ('ingest', 'scheduled', 999999, '2026-12-19T10:00:00Z')")
    c.commit()
    c.close()
    r = runner(env, Spawner())
    r.adopt_orphans()
    assert rows(env.db)[0]["outcome"] == "unknown"
    assert not r.busy()


# ── the scheduler: ticks, cursor, pause, leadership ───────────────────────────────────────
class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def make(env, clock, watch=None, sp=None):
    cfg = SimpleNamespace(shared={"scheduler": env.settings})
    wl = watch or Watchlist([Watched("s", "6,36 * * * *", "UTC")])
    return Scheduler(env.db, env.cfg, config=lambda: cfg, watch=lambda c: wl,
                     spawn=sp or Spawner(codes=(0,) * 20), now=clock)


def set_last_sync(env, ts):
    c = sqlite3.connect(env.db)
    c.execute("INSERT INTO ingest_state (task_name, last_run_id, last_run_at, last_synced_at) "
              "VALUES ('t', 'r', ?, ?)", (ts, ts))
    c.commit()
    c.close()


def at(h, m=0):
    return datetime(2026, 12, 19, h, m, tzinfo=UTC)


def test_starting_behind_runs_ONE_catch_up_labelled_startup(env):
    set_last_sync(env, "2026-12-19T01:00:00+00:00")         # slept since 1am
    clock = Clock(at(9, 0))
    s = make(env, clock)
    s.tick()
    wait_idle(s.runner)
    s.tick()                                                 # nothing more: the cursor moved
    wait_idle(s.runner)
    kinds = [(r["kind"], r["trigger"]) for r in rows(env.db)]
    assert kinds == [("ingest", "startup"), ("rescore", "startup")]


def test_starting_just_after_a_fetch_does_nothing(env):
    set_last_sync(env, "2026-12-19T08:50:00+00:00")
    s = make(env, Clock(at(8, 55)))
    assert s.tick() is None and rows(env.db) == []


def test_a_cron_run_counts_as_the_last_fetch(env):
    """The cursor starts from ingest_state, which cron's runs stamp too — not from the app's
    own history, or the first start after switching from cron would refetch for nothing."""
    set_last_sync(env, "2026-12-19T08:50:00+00:00")
    s = make(env, Clock(at(8, 55)))
    s.tick()
    assert s.cursor == at(8, 50)


def test_the_schedule_fires_at_its_due_time_and_not_before(env):
    set_last_sync(env, "2026-12-19T08:50:00+00:00")
    clock = Clock(at(9, 15))
    s = make(env, clock)
    assert s.tick() is None                                  # due 09:16
    clock.t = at(9, 16)
    assert s.tick().run_id
    wait_idle(s.runner)
    assert rows(env.db)[0]["trigger"] == "scheduled"
    assert "after s" in rows(env.db)[0]["reason"]


def test_paused_survives_a_new_scheduler_and_resume_does_not_stampede(env):
    set_last_sync(env, "2026-12-19T01:00:00+00:00")
    c = sqlite3.connect(env.db)
    scheduler.set_paused(c, True)
    c.close()
    clock = Clock(at(9, 0))
    assert make(env, clock).tick() is None                   # a fresh instance: still paused
    s = make(env, clock)
    assert s.tick() is None
    c = sqlite3.connect(env.db)
    scheduler.set_paused(c, False)
    c.close()
    s.tick()
    wait_idle(s.runner)
    s.tick()
    wait_idle(s.runner)
    assert [r["kind"] for r in rows(env.db)] == ["ingest", "rescore"]   # one catch-up, total


def test_disabled_in_config_launches_nothing(env):
    env.settings["enabled"] = False
    assert make(env, Clock(at(9))).tick() is None


def test_a_due_time_during_a_busy_slot_runs_once_afterwards(env):
    set_last_sync(env, "2026-12-19T09:00:00+00:00")
    sp = Spawner(codes=(0,) * 10, hold=True)
    clock = Clock(at(9, 5))
    s = make(env, clock, sp=sp)
    s.runner.launch("rescore", "manual")                     # a long manual scoring run
    clock.t = at(9, 20)                                      # 09:16 falls due meanwhile
    assert s.tick() is None                                  # busy: deferred
    sp.procs[0].done.set()
    wait_idle(s.runner)
    assert s.tick().run_id                                   # …and runs once it's free
    sp.procs[1].done.set()
    end = time.time() + 5
    while len(sp.procs) < 3 and time.time() < end:
        time.sleep(0.01)
    sp.procs[2].done.set()
    wait_idle(s.runner)
    assert s.tick() is None                                  # once


def test_a_manual_fetch_covers_the_due_times_up_to_its_own_start(env):
    """A fetch collects every run finished by the time it starts, so it covers each due time
    at or before that — and NOT one after it. A manual fetch at 09:10, four minutes after
    the 09:06 fire, may have run before that Apify run finished: fetching again at 09:16 is
    the settle delay doing its job, and cheap."""
    set_last_sync(env, "2026-12-19T09:00:00+00:00")
    clock = Clock(at(9, 20))
    s = make(env, clock, sp=Spawner(codes=(0,) * 10))
    s.cursor = at(9, 0)
    s.runner.launch("ingest", "manual")                      # 09:20: after the 09:16 due time
    wait_idle(s.runner)
    assert s.tick() is None                                  # …so it is covered

    clock.t = at(9, 10)
    s.cursor = at(9, 0)
    s.runner.launch("ingest", "manual")                      # 09:10: before 09:16
    wait_idle(s.runner)
    clock.t = at(9, 17)
    assert s.tick().run_id                                   # still runs at 09:16
    wait_idle(s.runner)


def test_only_one_scheduler_per_database(env):
    a = make(env, Clock(at(9)))
    b = make(env, Clock(at(9)))
    assert a.take_leadership() is True
    assert b.take_leadership() is False


def test_no_config_means_no_scheduling(env):
    s = Scheduler(env.db, env.cfg, config=lambda: None, watch=lambda c: None,
                  spawn=Spawner(), now=Clock(at(9)))
    assert s.tick() is None


def test_a_precheck_refusal_launches_nothing(env):
    sp = Spawner()
    r = runner(env, sp, precheck=lambda: "the scripts would write another database")
    res = r.launch("ingest", "manual")
    assert res.refused == "the scripts would write another database"
    assert sp.calls == [] and rows(env.db) == []


@pytest.mark.skipif(os.name == "nt", reason="a SIGTERM handler is a POSIX notion: Windows' "
                    "Stop is TerminateProcess, which nothing can catch and exit 0 from")
def test_an_aborted_fetch_that_exits_cleanly_still_does_not_chain_scoring(env):
    """A script that handles SIGTERM and exits 0 must not have its chained scoring started
    behind it: "stop" means stop, whatever exit code the stopping produced."""
    def graceful(argv, **kw):
        return subprocess.Popen(["sh", "-c", "trap 'exit 0' TERM; sleep 30 & wait"],
                                stdout=kw["stdout"], stderr=kw["stderr"],
                                start_new_session=True)
    r = runner(env, graceful)
    res = r.launch("ingest", "manual", chain=True)
    time.sleep(0.2)                                        # let the trap be installed
    held = runlock.try_acquire_run_lock(env.db)
    try:
        assert r.abort(res.run_id) is None
        wait_idle(r)
        time.sleep(0.1)
    finally:
        held.close()
    assert [x["kind"] for x in rows(env.db)] == ["ingest"]
    assert rows(env.db)[0]["exit_code"] == 0
    assert rows(env.db)[0]["outcome"] == "aborted"


# ── runs that outlive the process that started them (every reloader restart) ─────────────
def wrapped_spawn(command):
    """Run the Runner's real wrapper around `command` instead of the real script."""
    def spawn(argv, **kw):
        i = argv.index(scheduler.WRAPPER_MARK)
        return subprocess.Popen(argv[:i + 1] + command, stdout=kw["stdout"],
                                stderr=kw["stderr"], env=kw["env"], start_new_session=True)
    return spawn


def test_a_run_records_its_own_exit_code(env):
    r = runner(env, wrapped_spawn(exits(3)))
    res = r.launch("ingest", "manual")
    wait_idle(r)
    assert rows(env.db)[0]["exit_code"] == 3 and rows(env.db)[0]["outcome"] == "failed"
    # The parent collected it, so the file is tidied away.
    assert not os.path.exists(scheduler.exit_path_for(env.db, res.run_id))


def open_row(env, pid, kind="ingest", started="2026-12-19T10:00:00Z", chain=0):
    """A run the database still thinks is going — what a restarted app finds."""
    c = sqlite3.connect(env.db)
    cur = c.execute("INSERT INTO scheduler_runs (kind, trigger, pid, started_at, chain) "
                    "VALUES (?, 'scheduled', ?, ?, ?)", (kind, pid, started, chain))
    c.commit()
    c.close()
    os.makedirs(os.path.dirname(scheduler.exit_path_for(env.db, 0)), exist_ok=True)
    return cur.lastrowid


def exits(n):
    """A command that exits with `n`, on any OS (no `sh`)."""
    return [sys.executable, "-c", f"import sys; sys.exit({n})"]


def test_the_wrapper_writes_the_commands_exit_code(env, monkeypatch):
    """The file is written by the run itself, which is the whole point: it outlives the app."""
    path = scheduler.exit_path_for(env.db, 7)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    done = subprocess.run([sys.executable, scheduler.WRAPPER, *exits(5)],
                          env={**os.environ, "JOBSEARCH_EXIT_FILE": path})
    assert done.returncode == 5                          # and passes the code through
    assert scheduler.read_exit(env.db, 7) == 5
    assert not os.path.exists(path)                      # consumed
    assert scheduler.read_exit(env.db, 7) is None


def test_the_wrapper_records_nothing_without_somewhere_to_record_it(env):
    env_ = {k: v for k, v in os.environ.items() if k != "JOBSEARCH_EXIT_FILE"}
    assert subprocess.run([sys.executable, scheduler.WRAPPER, *exits(0)],
                          env=env_).returncode == 0


@pytest.mark.skipif(os.name == "nt", reason="death by signal is a POSIX notion")
def test_a_command_killed_by_a_signal_is_recorded_as_such(env):
    """Recorded negative (so `_outcome` says aborted), exited positive (a process can't exit
    negative): the shell convention, 128 + signal."""
    path = scheduler.exit_path_for(env.db, 8)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    killed = [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"]
    done = subprocess.run([sys.executable, scheduler.WRAPPER, *killed],
                          env={**os.environ, "JOBSEARCH_EXIT_FILE": path})
    assert done.returncode == 128 + 15
    assert scheduler.read_exit(env.db, 8) == -15


def test_a_run_that_ended_unseen_reports_its_real_outcome(env):
    """The reloader restarted the app mid-fetch; the fetch finished before the new process
    looked. Its own exit-code file is the truth — not 'unknown', which the bar reports as a
    failure for a fetch that finished fine."""
    rid = open_row(env, 999999)
    with open(scheduler.exit_path_for(env.db, rid), "w") as fh:
        fh.write("0")
    runner(env, Spawner()).adopt_orphans()
    assert rows(env.db)[0]["outcome"] == "ok" and rows(env.db)[0]["exit_code"] == 0


def test_an_adopted_run_that_ends_later_reports_its_real_outcome(env):
    """The other half: still running at the restart, ends while the new process watches."""
    rid = open_row(env, 999999)
    with open(scheduler.exit_path_for(env.db, rid), "w") as fh:
        fh.write("2")
    r = runner(env, Spawner())
    r._watch_orphan(rid, 999999)                         # pid already gone: returns at once
    assert rows(env.db)[0]["outcome"] == "failed" and rows(env.db)[0]["exit_code"] == 2


def adopt_then_end(env, monkeypatch, *, chain, code):
    """A fetch launched (chain or not) by the process before a restart, adopted while still
    running, then ending with `code` while the new process watches. Returns the new spawner."""
    rid = open_row(env, os.getpid(), chain=chain)            # "alive" at adoption
    watch = scheduler.Runner._watch_orphan
    monkeypatch.setattr(scheduler.Runner, "_watch_orphan", lambda self, rid, pid: None)
    monkeypatch.setattr(scheduler, "_writer_lock_held", lambda db: True)
    sp = Spawner()
    r = runner(env, sp)
    r.adopt_orphans()
    assert r.busy()
    with open(scheduler.exit_path_for(env.db, rid), "w") as fh:
        fh.write(str(code))
    monkeypatch.setattr(scheduler, "_writer_lock_held", lambda db: False)   # the fetch let go
    monkeypatch.setattr(scheduler, "_pid_alive", lambda pid, created=None: False)
    watch(r, rid, os.getpid())
    wait_idle(r)
    return sp


def test_an_adopted_fetch_still_chains_its_scoring(env, monkeypatch):
    """The bug as reported: a fetch straddled a reloader restart, ended fine, and the scoring
    it was supposed to start never ran — the new process had the chain as False."""
    sp = adopt_then_end(env, monkeypatch, chain=1, code=0)
    assert [cmd(c[0])[1] for c in sp.calls] == [scheduler.SCRIPTS["rescore"]]
    first, second = rows(env.db)
    assert first["outcome"] == "ok"
    assert second["kind"] == "rescore" and second["chain_id"] == first["id"]
    assert second["trigger"] == "scheduled"                  # inherits the fetch's trigger


def test_an_adopted_fetch_that_failed_or_was_stopped_does_not_chain(env, monkeypatch):
    assert adopt_then_end(env, monkeypatch, chain=1, code=1).calls == []


def test_an_adopted_fetch_launched_without_a_chain_stays_without_one(env, monkeypatch):
    assert adopt_then_end(env, monkeypatch, chain=0, code=0).calls == []


def ended_unseen(env, *, code=0, **kw):
    """A run that finished (writing `code`, or nothing for None) while no app was open."""
    rid = open_row(env, 999999, **kw)
    if code is not None:
        with open(scheduler.exit_path_for(env.db, rid), "w") as fh:
            fh.write(str(code))
    return rid


def reopen(env):
    """Start the app again; returns the scripts it launched by itself."""
    sp = Spawner()
    r = runner(env, sp)
    r.adopt_orphans()
    wait_idle(r)
    return [cmd(c[0])[1] for c in sp.calls]


def test_a_fetch_that_finished_while_the_app_was_closed_still_gets_its_scoring(env):
    """Closing the app window quits the app but not the fetch. Reopened after it ended, the app
    recorded "ok" and dropped the scoring that was meant to follow."""
    rid = ended_unseen(env, chain=1)
    assert reopen(env) == [scheduler.SCRIPTS["rescore"]]
    first, second = rows(env.db)
    assert first["outcome"] == "ok"
    assert second["chain_id"] == rid and second["trigger"] == "scheduled"
    assert reopen(env) == []                                  # once, not at every start


@pytest.mark.parametrize("kw", [dict(chain=0), dict(chain=1, code=1), dict(chain=1, code=-15),
                                dict(chain=1, code=None), dict(chain=1, kind="rescore")],
                         ids=["no-chain", "failed", "stopped", "unknown", "not-a-fetch"])
def test_no_scoring_is_owed_after_a_run_ended_unseen(env, kw):
    ended_unseen(env, **kw)
    assert reopen(env) == []


def test_several_fetches_ended_unseen_owe_one_scoring_run(env):
    ended_unseen(env, chain=1)
    newest = ended_unseen(env, chain=1)
    assert reopen(env) == [scheduler.SCRIPTS["rescore"]]
    assert rows(env.db)[-1]["chain_id"] == newest


def test_only_the_newest_fetch_decides_whether_scoring_is_owed(env):
    ended_unseen(env, chain=1)
    ended_unseen(env, chain=0)
    assert reopen(env) == []


def test_scoring_started_since_the_fetch_is_not_repeated(env):
    ended_unseen(env, chain=1)
    ended_unseen(env, kind="rescore")
    assert reopen(env) == []


def test_a_skipped_run_neither_is_the_newest_fetch_nor_counts_as_scoring(env):
    ended_unseen(env, chain=1)
    c = sqlite3.connect(env.db)
    for kind in ("ingest", "rescore"):
        c.execute("INSERT INTO scheduler_runs (kind, trigger, started_at, ended_at, outcome) "
                  "VALUES (?, 'scheduled', 'x', 'x', 'skipped')", (kind,))
    c.commit()
    c.close()
    assert reopen(env) == [scheduler.SCRIPTS["rescore"]]


def test_owed_scoring_does_not_start_beside_a_run_still_going(env, monkeypatch):
    open_row(env, os.getpid(), kind="rescore")                # alive: adopted, holds the slot
    ended_unseen(env, chain=1)
    monkeypatch.setattr(scheduler, "_pid_alive", lambda pid, created=None: pid == os.getpid())
    monkeypatch.setattr(scheduler, "_writer_lock_held", lambda db: True)
    monkeypatch.setattr(scheduler.Runner, "_watch_orphan", lambda self, rid, pid: None)
    sp = Spawner()
    runner(env, sp).adopt_orphans()
    assert sp.calls == [] and len(rows(env.db)) == 2          # not even a "skipped" row


def test_a_failure_while_picking_up_old_runs_does_not_end_scheduling(env, monkeypatch):
    s = make(env, Clock(at(9, 22)))
    looped = threading.Event()
    monkeypatch.setattr(s, "_loop", looped.set)

    def broken():
        raise OSError("log not writable")
    monkeypatch.setattr(s.runner, "adopt_orphans", broken)
    assert s.start() is True
    assert looped.wait(5) and "log not writable" in s.last_problem


def test_without_an_exit_file_it_is_honestly_unknown(env):
    open_row(env, 999999)
    runner(env, Spawner()).adopt_orphans()
    assert rows(env.db)[0]["outcome"] == "unknown"


def test_an_adopted_fetch_covers_the_schedule_so_it_is_not_fetched_twice(env, monkeypatch):
    """Restart mid-fetch: the new process must count the running fetch as covering the due
    times up to its start, or it fetches again the moment that one ends (it did: 10s later)."""
    set_last_sync(env, "2026-12-19T09:00:00+00:00")          # last FINISHED fetch
    c = sqlite3.connect(env.db)
    c.execute("INSERT INTO scheduler_runs (kind, trigger, pid, started_at) "
              "VALUES ('ingest', 'scheduled', ?, '2026-12-19T09:20:00Z')", (os.getpid(),))
    c.commit()
    c.close()
    monkeypatch.setattr(scheduler, "_writer_lock_held", lambda db: True)
    monkeypatch.setattr(scheduler.Runner, "_watch_orphan", lambda self, rid, pid: None)
    s = make(env, Clock(at(9, 22)))
    s.runner.adopt_orphans()
    assert s.runner.busy()
    s.tick()
    assert s.cursor == at(9, 20)                              # not 09:00
    s.runner.current = None                                   # the adopted fetch ends
    assert s.tick() is None                                   # 09:16 was covered by it


def test_a_launch_records_its_chain_on_the_row(env):
    """What a restarted process reads to know the fetch it adopted should be followed by
    scoring (see test_an_adopted_fetch_still_chains_its_scoring)."""
    sp = Spawner(hold=True)
    r = runner(env, sp)
    r.launch("ingest", "manual", chain=True)
    assert rows(env.db)[0]["chain"] == 1
    sp.hold = False
    sp.procs[0].done.set()
    wait_idle(r)
    r.launch("ingest", "manual")
    wait_idle(r)
    assert rows(env.db)[-1]["chain"] == 0


def test_a_run_writes_its_log_in_utf_8_on_every_os(env):
    """Its output goes to a file, and Windows would otherwise encode it in the console code
    page — where the first job title with an emoji raises UnicodeEncodeError mid-fetch."""
    sp = Spawner()
    r = runner(env, sp)
    r.launch("ingest", "manual")
    wait_idle(r)
    assert sp.calls[0][1]["env"]["PYTHONUTF8"] == "1"


def test_a_title_the_console_code_page_cannot_encode_survives_the_log(env):
    """What the batch scripts do first (`osdeps.batch_stdio`), under the worst case Windows
    can produce: stdout redirected to a file and its encoding forced to cp1252, with UTF-8
    mode on — PYTHONIOENCODING outranks it. Before the fix this printed nothing past the
    title and exited 1: the first emoji in a job title ended the fetch."""
    log = os.path.join(os.path.dirname(env.db), "out.log")
    script = ("import osdeps; osdeps.batch_stdio(); "
              "print('Staff Engineer \\U0001F680 Zürich'); print('next line')")
    with open(log, "wb") as fh:
        done = subprocess.run([sys.executable, "-c", script], stdout=fh,
                              stderr=subprocess.STDOUT, cwd=scheduler.REPO_ROOT,
                              env={**os.environ, "PYTHONIOENCODING": "cp1252",
                                   "PYTHONPATH": os.path.join(scheduler.REPO_ROOT, "lib")})
    with open(log, encoding="utf-8") as fh:
        out = fh.read()
    assert done.returncode == 0, out
    assert out.splitlines() == ["Staff Engineer \U0001F680 Zürich", "next line"]


@pytest.mark.skipif(os.name == "nt", reason="death by signal is a POSIX notion")
def test_a_run_whose_command_was_killed_reads_as_aborted_not_failed(env):
    """The wrapper outlives a command killed by a signal and exits 128+N, which alone reads as
    an ordinary failure. The code the command recorded (-N) is the truth, and says aborted."""
    killed = [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"]
    r = runner(env, wrapped_spawn(killed))
    r.launch("ingest", "manual", chain=True)
    wait_idle(r)
    row = rows(env.db)[0]
    assert row["exit_code"] == -15 and row["outcome"] == "aborted"
    assert len(rows(env.db)) == 1                         # and nothing chained after it

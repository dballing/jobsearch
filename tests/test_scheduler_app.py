"""The scheduler's glue in app.py: when the thread starts, and when a run must be refused.

The thread itself is tested in test_scheduler_runner.py. Here: it starts only where
`run_app.sh` asks (never in the suite, a tool or a `flask shell`), never without a config, and
no run starts while the scripts would write a different database than the app reads.
"""
import os

import pytest

import app
import config
import scheduler
import viability


@pytest.fixture(autouse=True)
def _no_real_scheduler(monkeypatch):
    monkeypatch.setattr(app, "_scheduler", None)
    monkeypatch.setattr(app, "_scheduler_note", None)
    monkeypatch.setattr(app, "_scheduler_retry_at", 0.0)
    started = []
    monkeypatch.setattr(scheduler.Scheduler, "start", lambda self: started.append(self) or True)
    return started


def test_no_scheduler_unless_run_app_asks_for_one(monkeypatch, _no_real_scheduler):
    monkeypatch.delenv("JOBSEARCH_SCHEDULER", raising=False)
    app.app.test_client().get("/")
    assert app._scheduler is None and _no_real_scheduler == []


def test_run_app_starts_one_on_the_first_request(monkeypatch, _no_real_scheduler):
    monkeypatch.setenv("JOBSEARCH_SCHEDULER", "1")
    client = app.app.test_client()
    client.get("/")
    client.get("/")
    assert len(_no_real_scheduler) == 1 and app._scheduler is _no_real_scheduler[0]


def test_never_in_setup_mode(monkeypatch, _no_real_scheduler):
    monkeypatch.setenv("JOBSEARCH_SCHEDULER", "1")
    monkeypatch.setattr(app, "in_setup_mode", lambda: True)
    monkeypatch.setattr(app, "complete_setup", lambda: False)
    app.app.test_client().get("/initial-setup")
    assert _no_real_scheduler == []


def test_a_second_instance_says_who_schedules_and_retries_later(monkeypatch):
    monkeypatch.setenv("JOBSEARCH_SCHEDULER", "1")
    monkeypatch.setattr(scheduler.Scheduler, "start", lambda self: False)
    app.app.test_client().get("/")
    assert app._scheduler is None
    assert "Another copy of this app" in app._scheduler_note
    assert app._scheduler_retry_at > 0


def test_no_run_while_the_scripts_would_write_another_database(monkeypatch):
    cfg = app.current_config()
    monkeypatch.setattr(app, "DB_PATH", "/somewhere/else/jobs.db")
    msg = app._scheduler_blocker()
    assert msg and cfg.db_path in msg and "/somewhere/else/jobs.db" in msg


def test_runs_are_allowed_when_they_agree(monkeypatch):
    monkeypatch.setattr(app, "DB_PATH", app.current_config().db_path)
    assert app._scheduler_blocker() is None


def test_the_watchlist_is_none_when_the_account_cannot_be_read(monkeypatch):
    # The suite's autouse fixture makes the catalog None: the fallback interval then applies.
    assert app._scheduler_watch(app.current_config()) is None


def test_the_watchlist_survives_an_apify_failure(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("apify down")
    monkeypatch.setattr(app.apify_catalog, "load_details", boom)
    assert app._scheduler_watch(app.current_config()) is None


# ── config ────────────────────────────────────────────────────────────────────────────────
def test_log_paths_are_anchored_to_the_config_files_folder(lens_config, tmp_path):
    p = lens_config(system='[scheduler]\ningest_log = "logs/fetch.log"\n')
    sched = config.load_config(p).shared["scheduler"]
    assert sched["ingest_log"] == os.path.join(str(tmp_path), "logs", "fetch.log")
    assert sched["viability_log"] == os.path.join(str(tmp_path), "viability.log")   # shipped


def test_the_scheduler_settings_cannot_move_a_scoring_hash(lens_config):
    """Shipping [scheduler] puts it in every search's effective config; the hash must not
    read it, or shipping it would mark every score stale."""
    p = lens_config(lens='[viability]\nenabled = true\nprompt = "about me"\n')
    cfg = config.load_config(p).searches[0].config
    without = {k: v for k, v in cfg.items() if k != "scheduler"}
    assert "scheduler" in cfg
    assert viability.scoring_hash_for_config(cfg) == viability.scoring_hash_for_config(without)


def test_an_older_runs_table_gains_the_chain_column(tmp_path):
    """The table shipped a commit before `chain` did, so a live database has the old shape and
    `CREATE TABLE IF NOT EXISTS` won't touch it: `_migrate` must add the column."""
    import sqlite3
    import ingest
    db = str(tmp_path / "old.db")
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE scheduler_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT "
              "NOT NULL, trigger TEXT NOT NULL, reason TEXT, argv TEXT NOT NULL DEFAULT '[]', "
              "pid INTEGER, started_at TEXT NOT NULL, ended_at TEXT, exit_code INTEGER, "
              "outcome TEXT, log_path TEXT, log_inode INTEGER, log_start INTEGER, "
              "log_end INTEGER, chain_id INTEGER)")
    c.execute("INSERT INTO scheduler_runs (kind, trigger, started_at) "
              "VALUES ('ingest', 'manual', '2026-12-19T10:00:00Z')")
    c.commit()
    c.row_factory = sqlite3.Row
    ingest.ensure_schema(c)
    app._migrate(c)
    c.commit()
    row = c.execute("SELECT * FROM scheduler_runs").fetchone()
    assert row["chain"] == 0                       # an old row: no chain recorded, none run
    assert row["pid_created"] is None              # unknown start time: liveness by pid alone
    c.close()

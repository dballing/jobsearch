"""Shared test setup.

The app module runs `_init_db()` at import (migrations) and reads config.toml, both
keyed off env-overridable paths. We point those at a throwaway temp dir *before* any test
imports `app`, so the real jobs.db / config.toml are never touched by the suite.
"""
import os
import pathlib
import sqlite3
import tempfile

import pytest

# Must happen at conftest import — before test modules do `import app`.
_TMP = pathlib.Path(tempfile.mkdtemp(prefix="jobsearch-tests-"))
(_TMP / "config.toml").write_text(
    f'[basics]\ndb_path = "{_TMP / "jobs.db"}"\nuploads_dir = "{_TMP / "uploads"}"\n'
)
os.environ["JOBSEARCH_CONFIG"] = str(_TMP / "config.toml")
os.environ["JOBSEARCH_DB"] = str(_TMP / "jobs.db")

# app._init_db() only runs ALTER-based migrations at import; it assumes ingest already
# created the base `jobs` table. Seed the throwaway DB with the schema first (ingest
# imports with no side effects) so that import succeeds against the temp DB.
import ingest  # noqa: E402
_seed = sqlite3.connect(_TMP / "jobs.db")
_seed.executescript(ingest.SCHEMA)
_seed.close()


@pytest.fixture(autouse=True)
def _no_fx_network(monkeypatch):
    """Keep the suite hermetic. The index/preview routes call app.get_fx_rates(), which on a cold
    cache would fetch live FX rates over the network — so force it to None (⇒ salaries render with
    no USD tooltip, exactly as when rates are unavailable). Tests that exercise the conversion
    itself call fx_rates.* / app.format_salary_usd directly with explicit rates, bypassing this."""
    import app
    monkeypatch.setattr(app, "get_fx_rates", lambda: None)


@pytest.fixture
def eastern_tz():
    """Pin the process to America/New_York so local-time bucketing is deterministic.

    The weekly report buckets contacts into Sun-Sat weeks in the *local* zone, so any
    test asserting which week a UTC timestamp falls in has to fix the zone or it passes
    only on the developer's machine."""
    import time
    if not hasattr(time, "tzset"):
        pytest.skip("tzset() unavailable on this platform")
    prev = os.environ.get("TZ")
    os.environ["TZ"] = "America/New_York"
    time.tzset()
    yield
    if prev is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = prev
    time.tzset()


@pytest.fixture
def jobs_db():
    """In-memory SQLite with the real jobs schema and Row access, for exercising the
    DB-level helpers (e.g. find_canonical) without any file I/O."""
    import ingest
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(ingest.SCHEMA)
    yield conn
    conn.close()


@pytest.fixture
def sample_db(jobs_db):
    """In-memory DB populated with the deterministic sample dataset (see fixtures/sample_data).
    For DB-level tests that want a realistic, varied set of rows without hand-building them."""
    from fixtures.sample_data import build_sample_db
    build_sample_db(jobs_db)
    return jobs_db


@pytest.fixture
def sample_app_db():
    """Populate the *app's* configured DB with the sample dataset for one test, then clear it.

    Lets a test render the real app (via app.test_client) against known, varied data. Resets
    jobs / ingest_state / company_hotlist at setup and teardown so it stays isolated from the
    rest of the suite (which assumes an empty app DB)."""
    import sqlite3
    from fixtures.sample_data import build_sample_db

    path = os.environ["JOBSEARCH_DB"]

    def _clear():
        con = sqlite3.connect(path)
        for t in ("jobs", "job_search_state", "ingest_state", "company_hotlist", "spend_ledger"):
            try:
                con.execute(f"DELETE FROM {t}")
            except sqlite3.OperationalError:
                pass
        con.commit(); con.close()

    _clear()
    con = sqlite3.connect(path)
    build_sample_db(con)
    con.close()
    yield
    _clear()


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    """Return a helper that writes a throwaway config.toml and points app at it.

    Usage: `path = config_file('[ai]\\napi_key = "x"\\n')` → subsequent app config
    reads/writes (e.g. add_company_alias) operate on that file, never the real one.
    """
    import app

    def _make(contents: str) -> pathlib.Path:
        p = tmp_path / "config.toml"
        p.write_text(contents, encoding="utf-8")
        monkeypatch.setattr(app, "_config_path", p)
        return p

    return _make

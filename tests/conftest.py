"""Shared test setup.

The app module runs `_init_db()` at import (migrations) and reads config.toml, both
keyed off env-overridable paths. We point those at a throwaway temp dir *before* any test
imports `app`, so the real jobs.db / config.toml are never touched by the suite.
"""
import contextlib
import os
import pathlib
import shutil
import sqlite3
import tempfile

import pytest

from fixtures.tomlpath import toml_path

# Must happen at conftest import — before test modules do `import app`.
_TMP = pathlib.Path(tempfile.mkdtemp(prefix="jobsearch-tests-"))
_REPO = pathlib.Path(__file__).resolve().parent.parent
# The shipped defaults are REQUIRED files beside the config (config.load_shipped_defaults /
# load_lens_defaults raise without them), so every throwaway config dir needs a copy of both.
# The real ones, not stubs: a test config should see the values the app actually ships, the
# same way it sees the real model_pricing.json.
_SHIPPED_DEFAULTS = ("config.toml.DEFAULT", "search.toml.DEFAULT")
for _name in _SHIPPED_DEFAULTS:
    shutil.copy(_REPO / _name, _TMP / _name)
# Two [[aggregators]]: Haystack carries extraction patterns (so the unmask path has a real
# rule to exercise), Ladders is name-only (the badge/filter work without any). Both appear in
# the sample dataset — one still masked, one already overridden — so the "badge disappears
# once the employer is known" behavior is covered by the snapshot rather than asserted on
# markup.
# Raw: this is TOML holding REGEXES, so backslash escapes (\s, \|) must reach the parser
# literally rather than being interpreted as Python string escapes (which is also a
# SyntaxWarning on first compile — invisible afterwards, since the .pyc is cached).
# The ambient search id for the whole suite. A real id, not config.DEFAULT_SEARCH_ID:
# "default" is reserved for pre-split rows awaiting adoption and is rejected in a
# [[searches]] manifest, so a test fixture must not claim it. Tests that exercise legacy
# adoption use the real constant deliberately.
TEST_SEARCH_ID = "default"

# The suite's aggregator list, written to `aggregators.toml` beside the throwaway config
# (see below). A RAW string: it is TOML holding regexes, so `\s` must reach the TOML parser
# literally — as a normal string it is also a SyntaxWarning that fires only on the first
# compile and is then hidden by the cached .pyc.
_AGGREGATORS = r"""
[[aggregators]]
name = "Haystack"

  [[aggregators.extract]]
  host = "haystackapp.io"
  company_actual = [
    '<a href="/companies/[^"]*"[^>]*>(?P<value>[^<]+)</a>',
  ]
  title_actual = [
    '<h1[^>]*>(?P<value>[^<]+)</h1>',
  ]

[[aggregators]]
name = "Dice"

  [[aggregators.extract]]
  host = "dice.com"
  company_actual = [
    'data-wa-click="djv-job-company-profile-click"[^>]*>\s*(?P<value>[^<]+?)\s*</a>',
  ]
  title_actual = [
    '<h1[^>]*>(?P<value>[^<]+)</h1>',
  ]

[[aggregators]]
name = "Ladders"

# Name-only, as config.toml.example ships it. Present so tests can exercise the board
# that respelled itself in the live feed ("RemoteHunter" -> "Remote Hunter").
[[aggregators]]
name = "RemoteHunter"
"""

# Every search lives in its own file now, single-search installs included, so the suite's
# throwaway config is the two-file shape: system settings here, the search's own stanzas in
# searches/default.toml. The suite's ambient search id is TEST_SEARCH_ID (below), which is
# what app._current_search_id() resolves to and what every job_search_state row carries.
(_TMP / "searches").mkdir(exist_ok=True)
# A token and one feed, so the suite's ambient install is a COMPLETE one. Not decoration:
# `inert.install_notes` puts an app-wide "nothing will arrive yet" notice on every page of an
# install that has no credentials or no feed, and the suite is overwhelmingly about a working
# app — including the whole-page screenshot golden, where that notice would be both wrong and
# the first thing a reader of the README saw.
(_TMP / "searches" / "default.toml").write_text(
    '[viability]\nenabled = false\n\n[[tasks]]\nname = "sample-task"\n')
(_TMP / "aggregators.toml").write_text(_AGGREGATORS)
(_TMP / "config.toml").write_text(
    f'[basics]\ndb_path = {toml_path(_TMP / "jobs.db")}\nuploads_dir = {toml_path(_TMP / "uploads")}\n'
    + 'api_token = "apify_api_NOT-A-REAL-TOKEN"\nusername = "sampleuser"\n'
    + f'\n[[searches]]\nsearch_id = "{TEST_SEARCH_ID}"\n'
      f'search_name = "default"\nsearch_config_file = "searches/default.toml"\n'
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
def _shipped_defaults_beside_every_tmp_config(tmp_path):
    """Put both *.toml.DEFAULT files in every test's tmp_path.

    Autouse rather than a call in each of the dozen helpers that write a config there
    (config_file, test_settings._path_b, test_config's many inline ones, …): they are
    required by the loader, so forgetting one in a new helper fails with a missing-file error
    that says nothing about the test's actual subject. Tests that WANT one absent delete it.
    """
    for name in _SHIPPED_DEFAULTS:
        shutil.copy(_REPO / name, tmp_path / name)


@pytest.fixture(autouse=True)
def _no_apify_network(monkeypatch):
    """Keep the suite hermetic. `/settings` calls `app.get_apify_catalog()` to populate the
    feeds editor's dropdowns, which on a cold cache would list the real Apify account over the
    network — and with the retry layer that is several seconds per page render, not just a
    privacy problem. None is the module's own "no token / no network" answer, so this pins the
    degraded path (free-text boxes, no cross-check) as the suite's default; a test about the
    catalog stubs in a `Catalog` of its own, and the parse/cache logic is tested directly."""
    import app
    monkeypatch.setattr(app, "get_apify_catalog", lambda: None)


@pytest.fixture(autouse=True)
def _no_real_crontab(monkeypatch):
    """Never read the real user's crontab. The app reads it to warn when a cron line still runs
    ingest.sh alongside the in-app scheduler; in the suite that would leak a private file into
    rendered pages (and the screenshot golden). A test about the notice supplies its own."""
    import app
    monkeypatch.setattr(app, "_read_crontab", lambda: "")
    monkeypatch.setitem(app._cron_memo, "lines", None)
    monkeypatch.setitem(app._cron_memo, "read_at", 0.0)


@pytest.fixture(autouse=True)
def _no_anthropic_key_check(monkeypatch):
    """Never send a key to Anthropic. Saving one (wizard or settings) checks it with a free
    models request; here every key is accepted, and a test about the check supplies its own
    failure at the same seam."""
    import app
    monkeypatch.setattr(app, "_anthropic_models_probe", lambda key: None)
    # Same for a new Apify token saved from the settings page: it asks Apify whose it is.
    # Here every token belongs to "testuser"; a test about the check supplies its own answer.
    # (The wizard's tests run in child processes and stub `ingest.apify_get` themselves.)
    monkeypatch.setattr(app, "_apify_username", lambda token: ("testuser", None))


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


@contextlib.contextmanager
def _seeded_app_db(omit=frozenset()):
    """Fill the app's configured DB with the sample dataset, then clear it again."""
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
    build_sample_db(con, omit=omit)
    con.close()
    try:
        yield
    finally:
        _clear()


@pytest.fixture
def sample_app_db():
    """Populate the *app's* configured DB with the sample dataset for one test, then clear it.

    Lets a test render the real app (via app.test_client) against known, varied data. Resets
    jobs / ingest_state / company_hotlist at setup and teardown so it stays isolated from the
    rest of the suite (which assumes an empty app DB)."""
    with _seeded_app_db():
        yield


@pytest.fixture
def screenshot_app_db():
    """The sample dataset minus the rows kept out of the README screenshot.

    Only tests/test_snapshots.py's whole-page mock uses this. See
    fixtures.sample_data.SCREENSHOT_OMIT for what is dropped and why — everything else,
    including the table-region snapshots that cover the masked-employer badge, uses the full
    dataset via sample_app_db."""
    from fixtures.sample_data import SCREENSHOT_OMIT
    with _seeded_app_db(omit=SCREENSHOT_OMIT):
        yield


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    """Return a helper that writes a throwaway config.toml and points app at it.

    Usage: `path = config_file('[ai]\\napi_key = "x"\\n')` → subsequent app config
    reads/writes (e.g. add_company_alias) operate on that file, never the real one.

    Pass `lens=` for per-search stanzas ([viability]/[[tasks]]/[labels]): those no longer
    load from the canonical file, so they're written to searches/<id>.toml and a [[searches]]
    entry pointing at it is appended here. Callers that only need system settings (aliases,
    [ai]) pass `contents` alone and get a manifest-less file, which is what the writer tests
    want — they rewrite the file by hand and never load it.
    """
    import app

    def _make(contents: str, lens: str | None = None,
              *, search_id: str = TEST_SEARCH_ID) -> pathlib.Path:
        p = tmp_path / "config.toml"
        if lens is not None:
            (tmp_path / "searches").mkdir(exist_ok=True)
            (tmp_path / "searches" / f"{search_id}.toml").write_text(lens, encoding="utf-8")
            contents += (f'\n[[searches]]\nsearch_id = "{search_id}"\n'
                         f'search_name = "{search_id}"\n'
                         f'search_config_file = "searches/{search_id}.toml"\n')
        p.write_text(contents, encoding="utf-8")
        monkeypatch.setattr(app, "_config_path", p)
        return p

    return _make


@pytest.fixture
def lens_config(tmp_path):
    """Write a two-file config (system file + one search file) and return the canonical path.

    Every search lives in its own file now, so a test that needs a loadable config needs two
    of them. This keeps that shape in one place: `lens_config(system="...", lens="...")`.
    Both halves default to the minimum that loads, so a test asserting on one half doesn't
    have to spell out the other.
    """
    def _make(system: str = "", lens: str = "", *, search_id: str = TEST_SEARCH_ID,
              lens_name: str | None = None, adopts_legacy: bool = False,
              manifest: bool = True) -> pathlib.Path:
        (tmp_path / "searches").mkdir(exist_ok=True)
        (tmp_path / "searches" / f"{search_id}.toml").write_text(lens, encoding="utf-8")
        text = system
        if manifest:
            text += (f'\n[[searches]]\nsearch_id = "{search_id}"\n'
                     f'search_name = "{lens_name or search_id}"\n'
                     f'search_config_file = "searches/{search_id}.toml"\n'
                     + ("adopts_legacy = true\n" if adopts_legacy else ""))
        path = tmp_path / "config.toml"
        path.write_text(text, encoding="utf-8")
        return path
    return _make

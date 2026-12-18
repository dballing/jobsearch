"""Setup mode: what the app IS while there is no loadable config.

Before this, `app.py` loaded the config at import and `sys.exit()`d on failure, so a fresh
clone got a dead terminal rather than a page — there was no app to redirect anyone *from*.
Setup mode is the state that makes a first-run wizard possible at all: the module imports, the
two pinned paths fall back to the shipped defaults, the database is NOT created yet, and every
ordinary route redirects to `/initial-setup`.

**These tests run the app in a SUBPROCESS, and they have to.** Whether the app is in setup mode
is decided once, at import, from `JOBSEARCH_CONFIG` — and `conftest.py` has already imported it
against a working throwaway config for the whole session. A monkeypatched module global would
prove something about a half-built state that no real process is ever in. Same reasoning as
`test_runlock.py::test_second_holder_in_a_differently_TMPDIRd_process_is_refused`, which drives
real processes for the same reason.

The scratch directory is a COMPLETE install, which is a deliberate property rather than a
convenience: every shipped file is sought beside the config (`config.defaults_path_for`), so a
config in a tmp dir "gets exactly the defaults it declares instead of quietly inheriting the
repo's". That is what keeps these tests — and the manual first-run check — from touching the
real install.
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
_SHIPPED = ("config.toml.DEFAULT", "search.toml.DEFAULT", "aggregators.toml.DEFAULT",
            "model_pricing.json")


def _fresh_install(tmp_path: Path) -> Path:
    """A directory holding exactly what a fresh clone has: the shipped files, no config."""
    for name in _SHIPPED:
        shutil.copy(_REPO / name, tmp_path / name)
    return tmp_path / "config.toml"


def _probe(config_path: Path, body: str, *, env_extra: dict | None = None) -> dict:
    """Import `app` in a child process pointed at `config_path`, run `body`, return its JSON.

    `body` prints one JSON object on the last line. Anything the app itself prints (a NOTE, a
    deprecation warning) arrives on stdout too, so the probe returns it alongside — one test
    asserts on exactly that.
    """
    script = (
        "import json, os, sys\n"
        "out = {}\n"
        "try:\n"
        "    import app\n"
        "    out['imported'] = True\n"
        + "".join(f"    {line}\n" for line in body.strip().splitlines()) +
        "except SystemExit as e:\n"
        "    out = {'imported': False, 'systemexit': str(e)}\n"
        "print('@@@' + json.dumps(out))\n"
    )
    env = dict(os.environ, JOBSEARCH_CONFIG=str(config_path),
               PYTHONPATH=str(_REPO / "lib"))
    env.pop("JOBSEARCH_DB", None)          # the fresh install must choose its own
    env.update(env_extra or {})
    proc = subprocess.run([sys.executable, "-c", script], env=env, cwd=str(_REPO),
                          capture_output=True, text=True, timeout=120)
    marker = [l for l in proc.stdout.splitlines() if l.startswith("@@@")]
    assert marker, f"probe produced no result.\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    result = json.loads(marker[-1][3:])
    result["_stdout"] = "\n".join(l for l in proc.stdout.splitlines()
                                  if not l.startswith("@@@"))
    result["_stderr"] = proc.stderr
    return result


# ── The app comes up at all ───────────────────────────────────────────────────────────────

def test_the_app_starts_with_no_config_at_all(tmp_path):
    """The whole premise. Today this is `SystemExit: Cannot start: Config file not found`,
    which is a dead terminal rather than a page — and leaves nothing for a wizard to be
    reachable from."""
    config_path = _fresh_install(tmp_path)
    out = _probe(config_path, "out['setup'] = app.in_setup_mode()")
    assert out["imported"], f"app would not import: {out.get('systemexit')}"
    assert out["setup"] is True


def test_a_config_that_merely_fails_to_LOAD_also_lands_in_setup_mode(tmp_path):
    """Not just an absent file. A half-written config — the state the wizard itself leaves
    between steps — must be the same state, or resuming would be a second code path."""
    config_path = _fresh_install(tmp_path)
    config_path.write_text('[basics]\napi_token = "apify_api_NOT-A-REAL-TOKEN"\n',
                           encoding="utf-8")
    out = _probe(config_path, "out['setup'] = app.in_setup_mode()\n"
                              "out['why'] = app.setup_reason()")
    assert out["setup"] is True
    # The reason is the message the wizard shows, so it has to say what is missing.
    assert "[[searches]]" in out["why"]


def test_a_working_config_is_not_in_setup_mode(tmp_path):
    """The other direction, in the same subprocess harness, so the two answers come from one
    mechanism rather than from a test asserting its own setup."""
    config_path = _fresh_install(tmp_path)
    (tmp_path / "searches").mkdir()
    (tmp_path / "searches" / "one.toml").write_text(
        '[viability]\nprompt = "Judge roles."\n', encoding="utf-8")
    config_path.write_text(
        '[basics]\napi_token = "apify_api_NOT-A-REAL-TOKEN"\nusername = "someone"\n'
        '\n[[searches]]\nsearch_id = "one"\nsearch_name = "One"\n'
        'search_config_file = "searches/one.toml"\n', encoding="utf-8")
    out = _probe(config_path, "out['setup'] = app.in_setup_mode()\n"
                              "out['why'] = app.setup_reason()")
    assert out["setup"] is False and out["why"] is None


def test_a_config_broken_in_a_way_the_wizard_CANNOT_fix_still_refuses_to_start(tmp_path):
    """The boundary, and the reason `UnconfiguredError` is a separate exception type.

    Setup mode is for "nothing is configured yet" — an absent file, or one declaring no
    `[[searches]]`. A pre-split single-file install fails to load too, but it points at a real
    database full of jobs and its error already names `--splitlenses`; sending it to a page
    headed "there is no usable configuration yet" would replace a correct instruction with a
    wrong one. So that one keeps exiting with the single line it always did
    (`test_split_lenses.py::test_the_app_refuses_to_start_with_one_line_not_a_traceback` is the
    other half of this, from the migration's side).
    """
    config_path = _fresh_install(tmp_path)
    # The pre-split shape: a `[viability]` stanza in the canonical file.
    config_path.write_text('[basics]\nusername = "someone"\n\n[viability]\nprompt = "x"\n',
                           encoding="utf-8")
    out = _probe(config_path, "out['setup'] = app.in_setup_mode()")
    assert out["imported"] is False, "a pre-split config must not be treated as a first run"
    assert "--splitlenses" in out["systemexit"]


def test_unparseable_toml_does_not_get_a_wizard_either(tmp_path):
    """Same boundary, the other common way in. The wizard writes atomically
    (`write_config_atomically`), so it never LEAVES a file in this state — which means a file in
    it was hand-edited, and the fix is in an editor, not in a four-step form.

    Driven as a raw subprocess rather than through `_probe`, because a `TOMLDecodeError` is not
    a `ConfigError` at all: it escapes `load_config` and kills the import outright, so there is
    no result object to inspect. That is pre-existing behaviour (a traceback rather than one
    line) and is not what this commit changes; what is asserted here is only that it does not
    come up and serve a wizard."""
    config_path = _fresh_install(tmp_path)
    config_path.write_text('[basics\napi_token = "x"\n', encoding="utf-8")
    env = dict(os.environ, JOBSEARCH_CONFIG=str(config_path),
               PYTHONPATH=str(_REPO / "lib"))
    env.pop("JOBSEARCH_DB", None)
    proc = subprocess.run([sys.executable, "-c", "import app"], env=env, cwd=str(_REPO),
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode != 0


# ── What setup mode does and does not touch on disk ───────────────────────────────────────

def test_the_database_is_not_created_in_setup_mode(tmp_path):
    """`_init_db` is deferred, not skipped: it runs when the wizard completes, which is the
    same thing `relocate_pinned` already does when a pinned path genuinely moves. Creating it
    now would put a database beside a config that does not exist, which is the state the
    relocation flow calls out as indistinguishable from a working install with no jobs."""
    config_path = _fresh_install(tmp_path)
    out = _probe(config_path, "out['setup'] = app.in_setup_mode()")
    assert out["setup"] is True
    assert not (tmp_path / "jobs.db").exists()


def test_the_uploads_directory_IS_created_in_setup_mode(tmp_path):
    """The complement, and the easy thing to get wrong while deferring `_init_db`: the
    attachments directory is only ever a join prefix, so creating it early is harmless, and
    deferring it with the database would leave a folder that silently never appears."""
    config_path = _fresh_install(tmp_path)
    _probe(config_path, "out['uploads'] = app.UPLOADS_DIR")
    assert (tmp_path / "uploads").is_dir()


def test_the_pinned_paths_fall_back_to_the_shipped_defaults(tmp_path):
    """With no user config there is nothing to read them from, and they must still be anchored
    to the CONFIG's directory rather than the process cwd — otherwise a first run from the repo
    root would create its database on top of the developer's own."""
    config_path = _fresh_install(tmp_path)
    out = _probe(config_path, "out['db'] = app.DB_PATH\nout['up'] = app.UPLOADS_DIR")
    assert out["db"] == str(tmp_path / "jobs.db")
    assert out["up"] == str(tmp_path / "uploads")


def test_setup_mode_writes_nothing_into_the_config_directory(tmp_path):
    """Importing the app must not start writing someone's config for them. The only thing it
    may create is the uploads folder (above)."""
    config_path = _fresh_install(tmp_path)
    _probe(config_path, "out['setup'] = app.in_setup_mode()")
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(_SHIPPED + ("uploads",))


@pytest.mark.parametrize("initial", [None, "[basics]\n"])
def test_no_deprecation_notice_on_a_fresh_install(tmp_path, initial):
    """`_flatten_basics` falls back to bare top-level keys when there is no `[basics]` table and
    PRINTS a deprecation telling you to run `--fixbasics`. On a fresh install that is advice to
    migrate a file you have never written, on your first screen. It is `print`ed rather than
    raised, so nothing else in the suite would ever notice it coming back.

    Both states, because the no-file case cannot reach `_flatten_basics` at all (the loader
    raises first) and so proves nothing on its own. The second is the one that bites: a lone
    `[basics]` header is what the wizard's own skeleton writes, and it is what SILENCES the
    notice — an empty file does not. Checked here rather than with the skeleton because this is
    the property the skeleton exists to have."""
    config_path = _fresh_install(tmp_path)
    if initial is not None:
        config_path.write_text(initial, encoding="utf-8")
    out = _probe(config_path, "out['setup'] = app.in_setup_mode()")
    assert out["setup"] is True
    assert "DEPRECATION" not in out["_stdout"] + out["_stderr"]


# ── The guard ─────────────────────────────────────────────────────────────────────────────

def test_every_ordinary_route_redirects_to_the_wizard(tmp_path):
    """Walked from `app.url_map` rather than listed, so a route added later is covered without
    being told about any of this — the same stance as the catalog/template drift locks. One
    `before_request` guard rather than a check in each of ~80 routes, and it fails in the safe
    direction: forgetting to exempt a wizard route is a visible redirect loop, where forgetting
    to guard an ordinary one is a 500 on a config that isn't there."""
    config_path = _fresh_install(tmp_path)
    out = _probe(config_path, """
app.app.config['TESTING'] = True
client = app.app.test_client()
bad = []
for rule in app.app.url_map.iter_rules():
    if rule.rule.startswith(('/initial-setup', '/static')) or '<' in rule.rule:
        continue
    method = 'GET' if 'GET' in rule.methods else 'POST'
    resp = client.open(rule.rule, method=method)
    if resp.status_code != 302 or '/initial-setup' not in (resp.headers.get('Location') or ''):
        bad.append((rule.rule, method, resp.status_code))
out['bad'] = bad
out['checked'] = len([r for r in app.app.url_map.iter_rules()
                      if not r.rule.startswith(('/initial-setup', '/static'))
                      and '<' not in r.rule])
""")
    assert out["imported"], out.get("systemexit")
    assert out["bad"] == [], f"these did not redirect: {out['bad']}"
    assert out["checked"] > 10, "the walk found almost nothing — is the url_map empty?"


def test_the_wizard_itself_is_reachable_in_setup_mode(tmp_path):
    """The exemption half. Without it the guard is a redirect loop."""
    config_path = _fresh_install(tmp_path)
    out = _probe(config_path, """
app.app.config['TESTING'] = True
resp = app.app.test_client().get('/initial-setup')
out['status'] = resp.status_code
""")
    assert out["status"] == 200


def test_a_config_arriving_while_the_server_RUNS_takes_effect_with_a_usable_database(tmp_path):
    """Leaving setup mode mid-process, which is the transition the wizard's last step performs
    and the one nothing was re-asking.

    Found by running the app rather than by a test: setup mode is derived state, so something
    has to re-check it, and the `before_request` guard did not. A config written while the
    server was up left the guard redirecting until some later request reached `current_config()`
    — which cleared setup mode from inside a handler, with `_init_db()` never having run. What
    you got was a 500 and a brand-new `jobs.db` holding no schema at all. Hence both halves are
    asserted: the pages work, AND the database is complete enough to query, which is the part a
    status code alone would not have caught (an empty file opens fine).
    """
    config_path = _fresh_install(tmp_path)
    out = _probe(config_path, """
app.app.config['TESTING'] = True
client = app.app.test_client()
out['before'] = client.get('/').status_code
out['db_before'] = __import__('os').path.exists(app.DB_PATH)

# The config arrives — the same write the wizard's final step makes, from outside the process.
import pathlib
(pathlib.Path(app.DB_PATH).parent / 'searches').mkdir(exist_ok=True)
(pathlib.Path(app.DB_PATH).parent / 'searches' / 'first.toml').write_text(
    '[viability]\\nprompt = "Judge roles."\\n', encoding='utf-8')
pathlib.Path(app._config_path).write_text(
    '[basics]\\napi_token = "apify_api_NOT-A-REAL-TOKEN"\\nusername = "someone"\\n'
    '\\n[[searches]]\\nsearch_id = "first"\\nsearch_name = "First"\\n'
    'search_config_file = "searches/first.toml"\\n', encoding='utf-8')

out['index'] = client.get('/').status_code
out['settings'] = client.get('/settings').status_code
out['setup'] = app.in_setup_mode()
# A database the app merely CREATED is not a database the app can serve: `_migrate` owns a
# dozen later columns and whole tables, so query one that only it adds.
import sqlite3
conn = sqlite3.connect(app.DB_PATH)
out['hotlist'] = conn.execute(
    "SELECT COUNT(*) FROM company_hotlist").fetchone()[0]
conn.close()
""")
    assert out["imported"], out.get("systemexit")
    assert out["before"] == 302, "it should have been redirecting before the config arrived"
    assert out["db_before"] is False
    assert out["setup"] is False, "the guard never re-asked whether a config had arrived"
    assert out["index"] == 200 and out["settings"] == 200
    assert out["hotlist"] == 0, "the database was created without _migrate's tables"


def test_leaving_setup_mode_does_not_override_JOBSEARCH_DB(tmp_path):
    """The env override must survive the transition. Leaving setup mode re-points the pinned
    paths — right, because until then they were a guess — but an env-sourced path was never a
    guess: `JOBSEARCH_DB` makes the file value permanently inert, which is why the relocation
    route refuses to move one at all. Re-pointing it would quietly switch the process onto the
    config's database with no banner (`_compute_drift` skips env-sourced fields) and no symptom
    beyond an empty jobs list.

    Every other test here pops `JOBSEARCH_DB` so a fresh install chooses its own path, which is
    exactly why this one has to set it back.
    """
    config_path = _fresh_install(tmp_path)
    elsewhere = tmp_path / "elsewhere.db"
    out = _probe(config_path, """
import os, pathlib
app.app.config['TESTING'] = True
client = app.app.test_client()
out['before'] = app.DB_PATH
(pathlib.Path(app._config_path).parent / 'searches').mkdir(exist_ok=True)
(pathlib.Path(app._config_path).parent / 'searches' / 'first.toml').write_text(
    '[viability]\\nprompt = "Judge roles."\\n', encoding='utf-8')
pathlib.Path(app._config_path).write_text(
    '[basics]\\nusername = "someone"\\ndb_path = "from_the_config.db"\\n'
    '\\n[[searches]]\\nsearch_id = "first"\\nsearch_name = "First"\\n'
    'search_config_file = "searches/first.toml"\\n', encoding='utf-8')
out['status'] = client.get('/').status_code
out['after'] = app.DB_PATH
out['setup'] = app.in_setup_mode()
""", env_extra={"JOBSEARCH_DB": str(elsewhere)})
    assert out["imported"], out.get("systemexit")
    assert out["before"] == str(elsewhere)
    assert out["setup"] is False and out["status"] == 200
    assert out["after"] == str(elsewhere), "the config's db_path overrode the env override"
    assert not (tmp_path / "from_the_config.db").exists()


def test_a_working_config_is_not_redirected_anywhere(tmp_path):
    """The guard must be inert on every existing install — this is the regression that would
    take the whole app down rather than merely failing to help a new user."""
    config_path = _fresh_install(tmp_path)
    (tmp_path / "searches").mkdir()
    (tmp_path / "searches" / "one.toml").write_text(
        '[viability]\nprompt = "Judge roles."\n', encoding="utf-8")
    config_path.write_text(
        '[basics]\napi_token = "apify_api_NOT-A-REAL-TOKEN"\nusername = "someone"\n'
        '\n[[searches]]\nsearch_id = "one"\nsearch_name = "One"\n'
        'search_config_file = "searches/one.toml"\n', encoding="utf-8")
    out = _probe(config_path, """
app.app.config['TESTING'] = True
client = app.app.test_client()
out['index'] = client.get('/').status_code
out['settings'] = client.get('/settings').status_code
out['wizard'] = client.get('/initial-setup').status_code
out['wizard_to'] = client.get('/initial-setup').headers.get('Location') or ''
""")
    assert out["index"] == 200 and out["settings"] == 200
    # And the wizard hands a finished install straight back to the settings page.
    assert out["wizard"] == 302 and "/settings" in out["wizard_to"]

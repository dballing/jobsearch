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
import tomllib
import sys
from pathlib import Path

import pytest

import config
import settings_schema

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


# ── The wizard, end to end ────────────────────────────────────────────────────────────────
# Driven in a child process for this module's reason (setup mode is decided at import), with
# Apify stubbed: `_apify_username` is the only network call the wizard makes, and the point of
# the test is the branch it chooses, not that requests works.

_STUB_APIFY = """
import requests, apify_catalog
class _R:
    def __init__(self, code, payload=None): self.status_code, self._p = code, payload
    def json(self): return self._p
def _fake_get(url, token, **kw):
    if token == 'apify_api_GOOD': return _R(200, {'data': {'username': 'testuser'}})
    if token == 'apify_api_GONE': raise app.ingest.ApifyUnavailable('connection refused')
    e = requests.HTTPError('401'); e.response = _R(401); raise e
app.ingest.apify_get = _fake_get
apify_catalog.load_catalog = lambda *a, **k: apify_catalog.Catalog(
    tasks=(apify_catalog.Task(name='linkedin-uk', id='u~linkedin-uk', act_id='x',
                              title='LinkedIn UK'),),
    schedules=(), fetched_at=0)
app._apify_memo.update(catalog=None, loaded_at=0)
app._anthropic_models_probe = lambda key: None     # a probe is a child process: no conftest
app.app.config['TESTING'] = True
client = app.app.test_client()
"""


def test_the_whole_wizard_writes_a_config_that_loads(tmp_path):
    """The central claim, as a sequence rather than an argument: credentials → config STILL
    does not load → a search → it loads → `/initial-setup` hands you to /settings.

    This is the "loads ⇔ finished" equivalence the whole design rests on. Every intermediate
    assertion matters: if step one's write made the config loadable, the wizard would end after
    one screen with no search; if step three's did not, nothing would ever leave setup mode.
    """
    config_path = _fresh_install(tmp_path)
    out = _probe(config_path, _STUB_APIFY + """
out['step1'] = client.post('/initial-setup', data={'api_token': 'apify_api_GOOD'}
                           ).headers.get('Location')
out['setup_after_1'] = app.in_setup_mode()
out['step2'] = client.post('/initial-setup/ai',
                           data={'api_key': 'sk-ant-api03-NOT-A-REAL-KEY-0000'}
                           ).headers.get('Location')
out['setup_after_2'] = app.in_setup_mode()
r = client.post('/initial-setup/search', json={
    'search_id': 'uk_sre', 'name': 'UK SRE',
    'settings': {'viability.enabled': True, 'viability.prompt': 'Fifteen years of SRE work.'},
    'feed': {'name': 'linkedin-uk', 'label': 'LinkedIn UK', 'actor': 'linkedin',
             'seed': False}})
out['step3'] = r.status_code
out['next'] = (r.get_json() or {}).get('next')
out['setup_after_3'] = app.in_setup_mode()
out['done'] = client.get('/initial-setup/done').status_code
out['index'] = client.get('/').status_code
out['front_door'] = client.get('/initial-setup').headers.get('Location')
""")
    assert out["imported"], out.get("systemexit")
    assert out["step1"].endswith("/initial-setup/ai")
    assert out["setup_after_1"] is True, "credentials alone must NOT make the config load"
    assert out["step2"].endswith("/initial-setup/search")
    assert out["setup_after_2"] is True
    assert out["step3"] == 200 and out["next"].endswith("/initial-setup/done")
    assert out["setup_after_3"] is False, "the search is what makes it load"
    assert out["done"] == 200 and out["index"] == 200
    assert out["front_door"].endswith("/settings")

    # And what it wrote is a real config, not merely one that parses.
    cfg = config.load_config(config_path)
    assert cfg.api_token == "apify_api_GOOD" and cfg.username == "testuser"
    assert [s.id for s in cfg.searches] == ["uk_sre"]
    search = cfg.searches[0]
    assert search.own["viability"]["prompt"] == "Fifteen years of SRE work."
    assert [t["name"] for t in search.tasks] == ["linkedin-uk"]
    # The lens banner records WHO wrote it — "from the settings page" would be a lie here, and
    # months later the banner is the only place that fact is kept.
    assert "first-run setup" in search.path.read_text(encoding="utf-8")


def test_a_rejected_token_is_distinguished_from_an_unreachable_apify(tmp_path):
    """`apify_get` retries only what a retry could fix, so the two arrive as different
    exceptions — and collapsing them into "could not verify" would have someone re-pasting a
    token that was fine. Neither writes anything."""
    config_path = _fresh_install(tmp_path)
    out = _probe(config_path, _STUB_APIFY + """
bad = client.post('/initial-setup', data={'api_token': 'apify_api_BAD'})
out['bad'] = [bad.status_code, bad.get_data(as_text=True)]
gone = client.post('/initial-setup', data={'api_token': 'apify_api_GONE'})
out['gone'] = [gone.status_code, gone.get_data(as_text=True)]
""")
    assert out["bad"][0] == 400 and "rejected that token" in out["bad"][1]
    assert out["gone"][0] == 400 and "Could not reach Apify" in out["gone"][1]
    assert not config_path.exists(), "a token that was never accepted must write nothing"


def test_resuming_step_one_cannot_destroy_the_saved_token(tmp_path):
    """An empty box means UNCHANGED, not "delete" — the rule `settings_write.UNCHANGED` encodes
    for every other secret, and the normal path rather than the edge case. The saved value is
    also never rendered into the page: posting a mask back is what destroys a key, so the only
    safe box is an empty one."""
    config_path = _fresh_install(tmp_path)
    out = _probe(config_path, _STUB_APIFY + """
client.post('/initial-setup', data={'api_token': 'apify_api_GOOD'})
before = open(app._config_path).read()
out['resume'] = client.get('/initial-setup').get_data(as_text=True)
out['empty_post'] = client.post('/initial-setup', data={'api_token': ''}
                                ).headers.get('Location')
out['unchanged'] = open(app._config_path).read() == before
# The stub ACCEPTS this one, so the only thing standing between a mask and the file is the
# guard — without which the test would pass anyway, via the rejected-token path, while the
# key was being destroyed. (The mutant survived exactly that way.)
app.ingest.apify_get = lambda url, token, **kw: _R(200, {'data': {'username': 'masked'}})
mask = client.post('/initial-setup', data={'api_token': 'apify_api' + chr(0x2022)*8 + 'GOOD'})
out['mask'] = [mask.status_code, open(app._config_path).read() == before,
               'masked display value' in mask.get_data(as_text=True)]
""")
    assert "already saved" in out["resume"] and "testuser" in out["resume"]
    assert "apify_api_GOOD" not in out["resume"], "the token was rendered into the page"
    assert out["empty_post"].endswith("/initial-setup/ai")
    assert out["unchanged"] is True, "an empty box rewrote the file"
    assert out["mask"] == [400, True, True], (
        "a posted-back mask must be refused BY THE MASK GUARD, writing nothing")


def test_both_credential_steps_may_be_skipped_entirely(tmp_path):
    """Neither is required for the config to LOAD, and the app is honestly usable without
    either — postings added by hand, nothing rated. A wizard that insisted would be a trap for
    someone who has not opened an Apify account yet, and it would contradict this codebase's
    standing "AI is optional and fail-soft" rule."""
    config_path = _fresh_install(tmp_path)
    out = _probe(config_path, _STUB_APIFY + """
out['skip1'] = client.post('/initial-setup', data={'skip': '1'}).headers.get('Location')
out['skip2'] = client.post('/initial-setup/ai', data={'skip': '1'}).headers.get('Location')
out['existed'] = __import__('os').path.exists(app._config_path)
r = client.post('/initial-setup/search', json={
    'search_id': 'only', 'name': 'Only',
    'settings': {'viability.enabled': False}})
out['create'] = r.status_code
out['setup'] = app.in_setup_mode()
""")
    assert out["skip1"].endswith("/initial-setup/ai")
    assert out["skip2"].endswith("/initial-setup/search")
    assert out["existed"] is False, "skipping both steps should write nothing at all"
    assert out["create"] == 200, out
    assert out["setup"] is False
    # Scoring off is a legitimate search, so no prompt is required for one.
    cfg = config.load_config(config_path)
    assert cfg.api_token in (None, "") and len(cfg.searches) == 1


def test_the_wizard_writes_the_data_paths_down_from_its_first_write(tmp_path):
    """No new install should ever see the "Write it down" notice: the wizard writes the file,
    so it writes the two paths that name where the data lives, rather than leaving them to the
    notice (or to the next cron run) to fix. Checked after step ONE — "from the get-go", not
    merely by the end — and then through the context processor that drives the notice, since
    that is the thing a user would actually see."""
    config_path = _fresh_install(tmp_path)
    out = _probe(config_path, _STUB_APIFY + """
client.post('/initial-setup', data={'api_token': 'apify_api_GOOD'})
out['after_step1'] = list(app.undeclared_pinned_paths(app._config_path))
client.post('/initial-setup/ai', data={'skip': '1'})
r = client.post('/initial-setup/search', json={
    'search_id': 'uk_sre', 'name': 'UK SRE', 'settings': {'viability.enabled': False}})
out['create'] = r.status_code
with app.app.test_request_context('/'):
    out['notice'] = app._unpinned_paths()
""")
    assert out["create"] == 200, out
    assert out["after_step1"] == [], "step one wrote a config without the data paths in it"
    assert out["notice"] == [], "a brand-new install was asked to write its paths down"
    shipped = config.load_shipped_defaults(tmp_path)["basics"]
    basics = tomllib.loads(config_path.read_text(encoding="utf-8"))["basics"]
    for key in config.PINNED_PATH_KEYS:
        assert basics[key] == shipped[key], "the shipped value is written verbatim, unresolved"


def test_a_config_that_predates_the_wizard_gets_its_paths_written_too(tmp_path):
    """The one way round the skeleton: a `config.toml` that already existed (hand-started and
    abandoned) is EDITED by the wizard, not replaced, so the skeleton's paths never arrive.
    The final step's `materialize_pinned_paths` call is what covers it — and it must be a
    no-op on where the data actually lives."""
    config_path = _fresh_install(tmp_path)
    config_path.write_text('[basics]\nusername = "hand-started"\n', encoding="utf-8")
    out = _probe(config_path, _STUB_APIFY + """
r = client.post('/initial-setup/search', json={
    'search_id': 'only', 'name': 'Only', 'settings': {'viability.enabled': False}})
out['create'] = r.status_code
out['undeclared'] = list(app.undeclared_pinned_paths(app._config_path))
out['db'] = app.DB_PATH
""")
    assert out["create"] == 200, out
    assert out["undeclared"] == []
    basics = tomllib.loads(config_path.read_text(encoding="utf-8"))["basics"]
    assert basics["username"] == "hand-started", "the existing file was replaced, not edited"
    assert config.load_config(config_path).db_path == out["db"], "writing it down moved it"


_CAPTURE_STEP3 = """
_seen = {}
_orig_render = app.render_template
app.render_template = lambda name, **kw: (_seen.update({name: kw}), _orig_render(name, **kw))[1]
client.get('/initial-setup/search')
_offer = _seen['setup_search.html']['offer']
out['offer'] = _offer and _offer['model']
"""


def test_step_three_offers_the_recommended_scoring_model_and_writes_it_to_the_search(tmp_path):
    """The offer appears on a fresh install (whose [ai].model is the shipped Haiku), and the
    model it names lands in the NEW SEARCH'S file — overriding scoring only — while `[ai].model`
    is left alone, so description tidying keeps inheriting the cheap model. Writing it to
    `[ai]` instead would quietly bill every tidied posting at the scoring rate."""
    config_path = _fresh_install(tmp_path)
    out = _probe(config_path, _STUB_APIFY + _CAPTURE_STEP3 + """
r = client.post('/initial-setup/search', json={
    'search_id': 'uk_sre', 'name': 'UK SRE',
    'settings': {'viability.enabled': True, 'viability.prompt': 'Fifteen years of SRE.',
                 'viability.model': _offer['model']}})
out['create'] = r.status_code
""")
    assert out["create"] == 200, out
    assert out["offer"] == "claude-sonnet-5-6"
    cfg = config.load_config(config_path)
    search = cfg.searches[0]
    assert search.own["viability"]["model"] == "claude-sonnet-5-6"
    assert "model" not in (cfg.raw_canonical.get("ai") or {}), "the step-up leaked into [ai]"


def test_unticking_the_offer_leaves_the_search_inheriting(tmp_path):
    """Unticked sends nothing, so the search follows [ai].model rather than pinning today's
    value of it — the cascade the recommendation was deliberately kept out of the shipped
    defaults to protect."""
    config_path = _fresh_install(tmp_path)
    out = _probe(config_path, _STUB_APIFY + """
r = client.post('/initial-setup/search', json={
    'search_id': 'uk_sre', 'name': 'UK SRE',
    'settings': {'viability.enabled': True, 'viability.prompt': 'Fifteen years of SRE.'}})
out['create'] = r.status_code
""")
    assert out["create"] == 200, out
    assert "model" not in config.load_config(config_path).searches[0].own["viability"]


def test_no_offer_when_the_config_already_names_a_capable_model(tmp_path):
    """A config that predates the wizard may already set [ai].model to something strong; the
    page must not then offer a 'recommended' model that is a step DOWN."""
    config_path = _fresh_install(tmp_path)
    config_path.write_text('[basics]\n\n[ai]\nmodel = "claude-opus-5-5"\n', encoding="utf-8")
    out = _probe(config_path, _STUB_APIFY + _CAPTURE_STEP3)
    assert out["imported"], out.get("systemexit")
    assert out["offer"] is None


def test_step_three_knows_a_career_site_task_is_one_and_writes_it_so(tmp_path):
    """The dry-run that found this: a career-site task created through the wizard came out as
    `actor: linkedin`, because the form had no Kind and the file therefore no `actor`. The page
    now offers the box and fills it from the task's actor — with no sibling feed to copy from,
    which on a fresh install there never is — and the choice reaches the lens file."""
    config_path = _fresh_install(tmp_path)
    out = _probe(config_path, _STUB_APIFY + """
apify_catalog.load_catalog = lambda *a, **k: apify_catalog.Catalog(
    tasks=apify_catalog.parse_tasks([
        {'id': 'u~sites', 'name': 'uk-sites', 'actId': 'act-cs',
         'actUsername': 'fantastic-jobs', 'actName': 'career-site-job-listing-api'}]),
    schedules=(), fetched_at=0)
app._apify_memo.update(catalog=None, loaded_at=0)
_seen = {}
_orig_render = app.render_template
app.render_template = lambda name, **kw: (_seen.update({name: kw}), _orig_render(name, **kw))[1]
client.get('/initial-setup/search')
out['kinds'] = _seen['setup_search.html']['feed_kinds']
r = client.post('/initial-setup/search', json={
    'search_id': 'uk', 'name': 'UK', 'settings': {'viability.enabled': False},
    'feed': {'name': 'uk-sites', 'label': 'sites', 'actor': out['kinds']['uk-sites'],
             'seed': False}})
out['create'] = r.status_code
""")
    assert out["kinds"] == {"uk-sites": "careersite"}
    assert out["create"] == 200, out
    assert config.load_config(config_path).searches[0].tasks[0]["actor"] == "careersite"


def test_step_three_refuses_a_feed_whose_kind_nobody_chose(tmp_path):
    """The task's scraper is unknown (or Apify could not be listed), so the Kind box is empty —
    and the server refuses rather than writing the LinkedIn default, leaving neither file."""
    config_path = _fresh_install(tmp_path)
    out = _probe(config_path, _STUB_APIFY + """
r = client.post('/initial-setup/search', json={
    'search_id': 'uk', 'name': 'UK', 'settings': {'viability.enabled': False},
    'feed': {'name': 'job-fetch', 'label': 'x', 'actor': '', 'seed': False}})
out['status'] = r.status_code
out['message'] = (r.get_json() or {}).get('message', '')
out['setup'] = app.in_setup_mode()
""")
    assert out["status"] == 400 and "Choose what kind of feed" in out["message"]
    assert out["setup"] is True
    assert not (tmp_path / "searches").exists(), "a refusal left a lens file behind"


def test_step_three_refuses_a_search_with_no_criteria_and_leaves_nothing_behind(tmp_path):
    """`test_create_search.py`'s guarantees, re-run through the wizard, which is what makes the
    delegation to `_create_search` proven rather than asserted in a docstring: the `required`
    field comes from the catalog, and a refusal writes neither file."""
    config_path = _fresh_install(tmp_path)
    out = _probe(config_path, _STUB_APIFY + """
client.post('/initial-setup', data={'skip': '1'})
r = client.post('/initial-setup/search', json={
    'search_id': 'uk_sre', 'name': 'UK SRE',
    'settings': {'viability.enabled': True, 'viability.prompt': ''}})
out['status'] = r.status_code
out['body'] = r.get_json()
out['setup'] = app.in_setup_mode()
""")
    assert out["status"] == 400
    assert out["body"]["fields"] == ["viability.prompt"]
    assert out["setup"] is True, "a refused create must not leave setup mode"
    assert not (tmp_path / "searches").exists(), "a refusal left a lens file behind"
    # The skeleton may exist (step three writes it before composing, since both credential
    # steps may have been skipped) — what must not exist is a manifest entry. Asserted on the
    # PARSE, not on a substring: the skeleton's own comments mention `[[searches]]`.
    declared = tomllib.loads(config_path.read_text(encoding="utf-8")) if config_path.exists() else {}
    assert not declared.get("searches")


def test_an_unknown_task_name_is_a_confirm_not_a_refusal(tmp_path):
    """Same gate, same reason as the settings page: a feed naming a task the account does not
    have fetches nothing for ever with no symptom, and the listing is up to 24h old — so it
    asks. The wizard must not have its own, softer idea of this."""
    config_path = _fresh_install(tmp_path)
    out = _probe(config_path, _STUB_APIFY + """
client.post('/initial-setup', data={'api_token': 'apify_api_GOOD'})
body = {'search_id': 'uk_sre', 'name': 'UK SRE',
        'settings': {'viability.enabled': False},
        'feed': {'name': 'typo-task', 'label': 'Oops', 'actor': 'linkedin'}}
r = client.post('/initial-setup/search', json=body)
out['first'] = [r.status_code, (r.get_json() or {}).get('error')]
body['confirm'] = {'unknown_task': True}
r2 = client.post('/initial-setup/search', json=body)
out['confirmed'] = r2.status_code
""")
    assert out["first"] == [409, "unknown_task"]
    assert out["confirmed"] == 200


def test_the_wizard_steps_hand_a_finished_install_back_to_settings(tmp_path):
    """All of them but the done page, which is the one state it is ever seen in."""
    config_path = _fresh_install(tmp_path)
    (tmp_path / "searches").mkdir()
    (tmp_path / "searches" / "one.toml").write_text(
        '[viability]\nprompt = "Judge roles."\n', encoding="utf-8")
    config_path.write_text(
        '[basics]\nusername = "someone"\n\n[[searches]]\nsearch_id = "one"\n'
        'search_name = "One"\nsearch_config_file = "searches/one.toml"\n', encoding="utf-8")
    out = _probe(config_path, """
app.app.config['TESTING'] = True
client = app.app.test_client()
out['steps'] = {p: client.get(p).status_code for p in
                ('/initial-setup', '/initial-setup/ai', '/initial-setup/search')}
out['done'] = client.get('/initial-setup/done').status_code
""")
    assert set(out["steps"].values()) == {302}, out["steps"]
    assert out["done"] == 200


def test_the_first_run_form_offers_every_field_the_catalog_calls_required(tmp_path):
    """Walked from the catalog, not listed — `Field.required` means "a NEWLY CREATED search
    must supply this", so a second required field must appear on this page without anyone
    remembering it has to. The settings page's draft tab has the same drift-lock for the same
    reason: a hand-written copy silently stops offering a new field, and the symptom is a
    create that refuses with no box to fix it in.

    The one markup assertion here, deliberately — like the handler-integrity check, it asserts
    nothing about presentation, only that a control the server will demand reached the page.
    """
    config_path = _fresh_install(tmp_path)
    out = _probe(config_path, _STUB_APIFY + """
out['html'] = client.get('/initial-setup/search').get_data(as_text=True)
""")
    required = [f.dotted for sec in settings_schema.SECTIONS
                if sec.scope == settings_schema.LENS
                for f in sec.fields() if f.required]
    assert required, "the catalog marks nothing required — this test has gone vacuous"
    for dotted in required:
        assert f'data-setting="{dotted}"' in out["html"], f"{dotted} is not on the page"
    # And the switch that gates them, rendered apart from what it gates.
    assert 'data-setting="viability.enabled"' in out["html"]


def test_every_wizard_click_handler_survives_attribute_parsing(tmp_path):
    """`test_settings_lists.py`'s check, over the wizard's own templates.

    The deliberate exception to "no markup assertions", for its reason: it asserts nothing
    about presentation, only that a handler reaches the browser WHOLE. `onclick="fn(this,
    {{ x | tojson }})"` is broken — `tojson` emits a literal `"`, which ends a double-quoted
    attribute — and three such buttons shipped at once on the settings page because every
    hand-check counted occurrences in the HTML instead of parsing it. These pages have an
    inline handler on the control that creates the search, which is the one button on the
    whole wizard that cannot be allowed to silently do nothing.
    """
    import html.parser

    class _Inline(html.parser.HTMLParser):
        def __init__(self):
            super().__init__()
            self.found: list[str] = []

        def handle_starttag(self, tag, attrs):
            for name, value in attrs:
                if name.startswith("on") and value:
                    self.found.append(value)

    config_path = _fresh_install(tmp_path)
    out = _probe(config_path, _STUB_APIFY + """
out['pages'] = {p: client.get(p).get_data(as_text=True)
                for p in ('/initial-setup', '/initial-setup/ai', '/initial-setup/search')}
""")
    seen = 0
    for path, doc in out["pages"].items():
        parser = _Inline()
        parser.feed(doc)
        for handler in parser.found:
            seen += 1
            assert handler.count("(") == handler.count(")"), f"{path}: {handler!r}"
            assert handler.rstrip().endswith((")", ";")), f"{path}: {handler!r}"
    assert seen, "no inline handlers rendered at all — did the pages change shape?"


def test_a_refused_verification_writes_neither_file(tmp_path):
    """That the route actually RUNS `verify_bootstrap`, rather than merely importing it.

    Everything the wizard composes loads by construction — it is `set_keys` over a skeleton —
    so no realistic input makes the check fail, and a mutant that replaced it with
    `return True, ""` survived the whole suite. The check is a guard against a WRITER bug, the
    same thing `verify_candidate` is on every other path, so it is tested the way a writer bug
    would present: forced to refuse, and then nothing may appear on disk.
    """
    config_path = _fresh_install(tmp_path)
    out = _probe(config_path, _STUB_APIFY + """
client.post('/initial-setup', data={'skip': '1'})
app.verify_bootstrap = lambda *a, **k: (False, 'refused: pretend it would not load')
r = client.post('/initial-setup/search', json={
    'search_id': 'uk_sre', 'name': 'UK SRE',
    'settings': {'viability.enabled': False}})
out['status'] = r.status_code
out['message'] = (r.get_json() or {}).get('message', '')
out['setup'] = app.in_setup_mode()
""")
    assert out["status"] == 400, out
    assert "pretend it would not load" in out["message"]
    assert out["setup"] is True
    assert not (tmp_path / "searches").exists(), "the lens file was written past a refusal"
    declared = tomllib.loads(config_path.read_text(encoding="utf-8"))
    assert not declared.get("searches"), "the manifest entry was written past a refusal"


@pytest.mark.skipif(os.name == "nt", reason="cron and /bin/sh: there is no cron line on Windows")
def test_the_done_pages_cron_line_survives_a_path_with_spaces_in_it(tmp_path):
    """It is copy-paste text whose entire value is that it works unedited.

    cron hands the line to /bin/sh, so an unquoted path containing a space runs something
    else — and this repo really does live under a folder with spaces in it, which is how the
    unquoted first version was caught (by reading the rendered page, not by a test). Checked by
    actually running the quoted command through `sh -n`.
    """
    import re
    import shlex
    import subprocess as sp

    config_path = _fresh_install(tmp_path)
    (tmp_path / "searches").mkdir()
    (tmp_path / "searches" / "one.toml").write_text(
        '[viability]\nprompt = "Judge roles."\n', encoding="utf-8")
    config_path.write_text(
        '[basics]\nusername = "someone"\n\n[[searches]]\nsearch_id = "one"\n'
        'search_name = "One"\nsearch_config_file = "searches/one.toml"\n', encoding="utf-8")
    out = _probe(config_path, """
app.app.config['TESTING'] = True
out['html'] = app.app.test_client().get('/initial-setup/done').get_data(as_text=True)
""", env_extra={"JOBSEARCH_SCHEDULER": "0"})     # the cron line is the no-scheduler page
    line = next((l for l in out["html"].splitlines() if "1,5,9,13,17,21" in l), "")
    assert line, "the cron line is not on the done page any more"
    command = re.sub(r"</?(pre|code)[^>]*>", "", line).strip()
    command = command.replace("&amp;", "&").split("* * * ", 1)[1]
    # The two things that matter: it parses as shell, and every path reaches ONE word.
    assert sp.run(["/bin/sh", "-n", "-c", command], capture_output=True).returncode == 0, command
    words = shlex.split(command)
    assert str(_REPO / "ingest.sh") in words, words
    assert str(_REPO / "rescore_viability.sh") in words, words


def test_the_done_page_drops_the_cron_line_only_when_this_app_will_fetch_by_itself(tmp_path):
    """With the scheduler running, "add this cron line" would be advice to run every fetch
    twice. But the page may only say "nothing to do" when it is TRUE of this process: started
    without `run_app.sh`'s request, or with `[scheduler] enabled = false`, the commands are
    still the instructions."""
    config_path = _fresh_install(tmp_path)
    (tmp_path / "searches").mkdir()
    (tmp_path / "searches" / "one.toml").write_text(
        '[viability]\nprompt = "Judge roles."\n', encoding="utf-8")
    body = '[basics]\nusername = "someone"\n\n[[searches]]\nsearch_id = "one"\n' \
           'search_name = "One"\nsearch_config_file = "searches/one.toml"\n'
    # A non-None scheduler makes `_ensure_scheduler` return at once: the page is what's under
    # test, and a real one would start a fetch.
    # POSIX pinned: this is about auto vs manual. Windows has no cron line either way, which
    # test_on_windows_the_done_page_names_the_cmd_launchers_… covers.
    probe = """
app.app.config['TESTING'] = True
app._scheduler = object()
app.osdeps.WINDOWS = False
out['html'] = app.app.test_client().get('/initial-setup/done').get_data(as_text=True)
"""
    cron = "1,5,9,13,17,21"
    config_path.write_text(body, encoding="utf-8")
    auto = _probe(config_path, probe, env_extra={"JOBSEARCH_SCHEDULER": "1"})["html"]
    assert cron not in auto and "automatic while the app runs" in auto
    assert 'href="/runs"' in auto
    manual = _probe(config_path, probe, env_extra={"JOBSEARCH_SCHEDULER": "0"})["html"]
    assert cron in manual
    config_path.write_text(body + "\n[scheduler]\nenabled = false\n", encoding="utf-8")
    off = _probe(config_path, probe, env_extra={"JOBSEARCH_SCHEDULER": "1"})["html"]
    assert cron in off


def test_on_windows_the_done_page_names_the_cmd_launchers_and_offers_no_cron_line(tmp_path):
    """There is no cron on Windows, and `./ingest.sh` is a command it can't run. The page
    names the .cmd twins, and running the app is the unattended option. Driven through
    `osdeps.WINDOWS`, the one flag the rest of the app reads, so CI on Windows renders the
    same page this asserts."""
    config_path = _fresh_install(tmp_path)
    (tmp_path / "searches").mkdir()
    (tmp_path / "searches" / "one.toml").write_text(
        '[viability]\nprompt = "Judge roles."\n', encoding="utf-8")
    config_path.write_text(
        '[basics]\nusername = "someone"\n\n[[searches]]\nsearch_id = "one"\n'
        'search_name = "One"\nsearch_config_file = "searches/one.toml"\n', encoding="utf-8")
    probe = """
app.app.config['TESTING'] = True
app.osdeps.WINDOWS = {win}
out['html'] = app.app.test_client().get('/initial-setup/done').get_data(as_text=True)
"""
    win = _probe(config_path, probe.format(win=True),
                 env_extra={"JOBSEARCH_SCHEDULER": "0"})["html"]
    assert "ingest.cmd" in win and "run_app.cmd" in win      # (no AI key: no rating step)
    assert ".sh" not in win and "1,5,9,13,17,21" not in win
    posix = _probe(config_path, probe.format(win=False),
                   env_extra={"JOBSEARCH_SCHEDULER": "0"})["html"]
    assert "./ingest.sh" in posix and "1,5,9,13,17,21" in posix and ".cmd" not in posix


# ── The install that loads but can never ingest ───────────────────────────────────────────

def test_an_install_that_can_never_ingest_says_so_on_every_page(tmp_path):
    """The state the wizard cannot catch, because the config is VALID.

    No Apify token and no feed: the loader is happy, `/initial-setup` hands you to /settings,
    and the jobs list serves an empty table for ever with nothing saying why. Asserted on the
    shell rather than on one route, since that is the claim — it rides the same context
    processor as the two pinned-path advisories, so it appears wherever they would.
    """
    config_path = _fresh_install(tmp_path)
    (tmp_path / "searches").mkdir()
    (tmp_path / "searches" / "one.toml").write_text(
        '[viability]\nprompt = "Judge roles."\n', encoding="utf-8")
    config_path.write_text(
        '[basics]\nusername = "someone"\n\n[[searches]]\nsearch_id = "one"\n'
        'search_name = "One"\nsearch_config_file = "searches/one.toml"\n', encoding="utf-8")
    out = _probe(config_path, """
app.app.config['TESTING'] = True
client = app.app.test_client()
out['notes'] = [n.why for n in app._inert_install()]
out['index'] = client.get('/').get_data(as_text=True)
out['wizard'] = client.get('/initial-setup').status_code
""")
    assert out["imported"], out.get("systemexit")
    assert len(out["notes"]) == 2, out["notes"]
    assert "Nothing will arrive yet" in out["index"]
    assert "nothing can be fetched" in out["index"]
    # And it is NOT the wizard's business: this config loads.
    assert out["wizard"] == 302


def test_a_token_but_no_feed_sends_you_to_the_apify_tab(tmp_path):
    """With a token, the fix for "no search has a feed" is on the Apify tab — it creates a task
    and its feed, and lists the tasks you already have — so the notice's button goes there, and
    so does the done page's sentence. The other direction is in the test above: with no token
    that tab can show nothing, so the button stays on the page in general.

    A link target is asserted, not presentation: the button is the point of the notice."""
    config_path = _fresh_install(tmp_path)
    (tmp_path / "searches").mkdir()
    (tmp_path / "searches" / "one.toml").write_text(
        '[viability]\nprompt = "Judge roles."\n', encoding="utf-8")
    config_path.write_text(
        '[basics]\nusername = "someone"\napi_token = "apify_api_NOT-A-REAL-TOKEN"\n'
        '\n[[searches]]\nsearch_id = "one"\nsearch_name = "One"\n'
        'search_config_file = "searches/one.toml"\n', encoding="utf-8")
    out = _probe(config_path, """
app.app.config['TESTING'] = True
client = app.app.test_client()
out['targets'] = [n.target for n in app._inert_install()]
out['index'] = client.get('/').get_data(as_text=True)
out['done'] = client.get('/initial-setup/done').get_data(as_text=True)
""")
    assert out["targets"] == ["apify"]
    assert 'href="/settings#apify"' in out["index"]
    assert "Open the Apify tab" in out["index"]
    assert 'href="/settings#apify"' in out["done"]


def test_without_a_token_the_notice_does_not_point_at_the_apify_tab(tmp_path):
    config_path = _fresh_install(tmp_path)
    (tmp_path / "searches").mkdir()
    (tmp_path / "searches" / "one.toml").write_text(
        '[viability]\nprompt = "Judge roles."\n', encoding="utf-8")
    config_path.write_text(
        '[basics]\nusername = "someone"\n\n[[searches]]\nsearch_id = "one"\n'
        'search_name = "One"\nsearch_config_file = "searches/one.toml"\n', encoding="utf-8")
    out = _probe(config_path, """
app.app.config['TESTING'] = True
out['index'] = app.app.test_client().get('/').get_data(as_text=True)
""")
    assert "Nothing will arrive yet" in out["index"]
    assert "#apify" not in out["index"]


def test_a_complete_install_gets_no_notice_at_all(tmp_path):
    """The false-positive direction, which matters more: this is on every page of the app, so
    a wrong note is a permanent banner on a working install.

    That an un-fired notice leaves no whitespace behind is pinned by
    `test_snapshots.py::test_snapshot_screenshot_mock` — a whole-page golden driving a
    committed PNG — not here; a blank-line count over the whole document would be measuring
    every other block on the page as well. The suite's own ambient config was completed (a
    token and one feed) so that golden keeps rendering a working install.
    """
    config_path = _fresh_install(tmp_path)
    (tmp_path / "searches").mkdir()
    (tmp_path / "searches" / "one.toml").write_text(
        '[viability]\nprompt = "Judge roles."\n\n[[tasks]]\nname = "some-task"\n',
        encoding="utf-8")
    config_path.write_text(
        '[basics]\nusername = "someone"\napi_token = "apify_api_NOT-A-REAL-TOKEN"\n'
        '\n[[searches]]\nsearch_id = "one"\nsearch_name = "One"\n'
        'search_config_file = "searches/one.toml"\n', encoding="utf-8")
    out = _probe(config_path, """
app.app.config['TESTING'] = True
out['notes'] = [n.why for n in app._inert_install()]
out['index'] = app.app.test_client().get('/').get_data(as_text=True)
""")
    assert out["notes"] == []
    assert "Nothing will arrive yet" not in out["index"]


def test_the_wizard_refuses_a_key_anthropic_rejects(tmp_path):
    """Step two used to accept anything, on the grounds that AI is fail-soft — which is
    exactly why a mistyped key went unnoticed: postings arrived unrated and the reason sat in
    a log. Now the page that took the key says so, and nothing is written."""
    config_path = _fresh_install(tmp_path)
    out = _probe(config_path, _STUB_APIFY + """
import anthropic
def _reject(key):
    # __new__, not the constructor: see test_settings_write._anthropic_error.
    e = anthropic.AuthenticationError.__new__(anthropic.AuthenticationError)
    e.status_code = 401
    raise e
app._anthropic_models_probe = _reject
r = client.post('/initial-setup/ai', data={'api_key': 'sk-ant-api03-MISTYPED'})
out['status'] = r.status_code
out['html'] = r.get_data(as_text=True)
""")
    assert out["status"] == 400 and "rejected that key" in out["html"]
    assert "MISTYPED" not in config_path.read_text(encoding="utf-8") if config_path.exists() else True

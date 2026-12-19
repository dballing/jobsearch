"""Writing the FIRST config.toml: the two pure helpers the first-run wizard composes with.

The wizard's whole design rests on one ordering fact, checked against the real loader rather
than assumed: an otherwise-empty `config.toml` beside the shipped `.DEFAULT` files fails on
**exactly one** thing — no `[[searches]]`. Credentials are never required (`api_token` is read
as `shared.get(...)` and nothing validates it), the pinned paths come from `config.toml.DEFAULT`,
and the board list comes from `aggregators.toml.DEFAULT`. So if the wizard writes credentials
first and the search last, then **the config loads if and only if the wizard finished** — with
nothing recorded anywhere, because the write order guarantees it. That is what makes "come back
later and resume, pre-populated" fall out for free, and it is why there is no `[setup]
completed = …` marker to disagree with reality.

Everything here is pure: no Flask, no app import. The routes arrive in their own commit.
"""
import io
import os
import tomllib
from contextlib import redirect_stderr

import pytest

import config


_LENS = '[viability]\nprompt = "Judge platform engineering roles."\n'


def _manifest(rel: str = "searches/first.toml") -> str:
    return ('\n[[searches]]\nsearch_id = "first"\nsearch_name = "First"\n'
            f'search_config_file = "{rel}"\n')


# ── The ordering fact the whole design rests on ───────────────────────────────────────────

def test_an_otherwise_empty_config_fails_on_the_manifest_and_nothing_else(tmp_path):
    """Pinned rather than argued, because every other claim in the wizard follows from it: if
    anything ELSE were also required, "the config loads" would stop meaning "the wizard
    finished" and the file could no longer be the progress record."""
    canonical = tmp_path / "config.toml"
    canonical.write_text("[basics]\n", encoding="utf-8")
    with pytest.raises(config.UnconfiguredError) as exc:
        config.load_config(canonical)
    assert "[[searches]]" in str(exc.value)

    # ...and adding only a search makes it load. No credentials, no AI key, no paths.
    (tmp_path / "searches").mkdir()
    (tmp_path / "searches" / "first.toml").write_text(_LENS, encoding="utf-8")
    canonical.write_text("[basics]\n" + _manifest(), encoding="utf-8")
    cfg = config.load_config(canonical)
    assert [s.id for s in cfg.searches] == ["first"]
    assert cfg.shared.get("api_token") in (None, "")


# ── verify_bootstrap ──────────────────────────────────────────────────────────────────────

def test_verify_bootstrap_accepts_a_candidate_that_loads(tmp_path):
    canonical = tmp_path / "config.toml"
    canonical.write_text("[basics]\n", encoding="utf-8")
    lens = tmp_path / "searches" / "first.toml"
    ok, msg = config.verify_bootstrap(canonical, {
        canonical: "[basics]\n" + _manifest(),
        lens: _LENS,
    })
    assert ok and msg == ""
    # ...and wrote nothing: the lens file does not exist, candidate or not.
    assert not lens.exists()
    assert canonical.read_text(encoding="utf-8") == "[basics]\n"


def test_verify_bootstrap_refuses_a_candidate_that_does_not_load(tmp_path):
    """The message has to name the loader's own complaint — it is what the wizard shows."""
    canonical = tmp_path / "config.toml"
    canonical.write_text("[basics]\n", encoding="utf-8")
    # A manifest naming a file that no candidate supplies.
    ok, msg = config.verify_bootstrap(canonical, {canonical: "[basics]\n" + _manifest()})
    assert not ok
    assert "would not load" in msg and os.path.join("searches", "first.toml") in msg


def test_verify_bootstrap_accepts_where_verify_candidate_REFUSES(tmp_path):
    """The case the function exists for, and the reason it is a sibling rather than a flag.

    `verify_candidate`'s first act is to load the CURRENT config, so that it can prove the edit
    changed only what was asked. During the wizard there is no current config — that is the
    whole situation — so it refuses every step, correctly and uselessly. Weakening it with a
    `skip_the_comparison=True` would put that flag within reach of the ordinary editing paths,
    where the comparison is the entire point.
    """
    canonical = tmp_path / "config.toml"
    canonical.write_text("[basics]\n", encoding="utf-8")          # does not load: no searches
    candidates = {canonical: "[basics]\n" + _manifest(),
                  tmp_path / "searches" / "first.toml": _LENS}

    strict_ok, strict_msg = config.verify_candidate(canonical, candidates, expect_changed=None)
    assert not strict_ok and "does not currently load" in strict_msg

    boot_ok, _ = config.verify_bootstrap(canonical, candidates)
    assert boot_ok, "the first-run check must answer the one question it can"


def test_verify_bootstrap_still_catches_a_semantic_error_not_just_bad_syntax(tmp_path):
    """It is the real loader, not `tomllib` — so a reserved search id, a stanza in the wrong
    tier or a duplicate id is refused here too. Parsing is the cheap half."""
    canonical = tmp_path / "config.toml"
    canonical.write_text("[basics]\n", encoding="utf-8")
    bad = ('[basics]\n\n[[searches]]\nsearch_id = "__default__"\nsearch_name = "No"\n'
           'search_config_file = "searches/first.toml"\n')
    ok, msg = config.verify_bootstrap(canonical, {canonical: bad,
                                                  tmp_path / "searches" / "first.toml": _LENS})
    assert not ok and "__default__" in msg


# ── new_canonical_text ────────────────────────────────────────────────────────────────────

def _shipped_paths(tmp_path) -> dict:
    basics = config.load_shipped_defaults(tmp_path)["basics"]
    return {k: basics[k] for k in config.PINNED_PATH_KEYS}


def test_the_skeleton_declares_the_data_paths_and_nothing_else(tmp_path):
    """A skeleton that declared an ordinary value would report it `set` on the settings page,
    offer it to `--trimdefaults`, and freeze the install against every later change to that
    default — the rule `new_lens_text` already follows.

    The two pinned paths are the deliberate exception, and asserted as exactly the SHIPPED
    values: they name where the data is, so leaving them undeclared is the hazard
    (`undeclared_pinned_paths`), and a brand-new install used to be greeted on its first page
    by the "Write it down" notice asking it to fix a file the wizard had just written."""
    parsed = tomllib.loads(config.new_canonical_text(tmp_path))
    assert parsed == {"basics": _shipped_paths(tmp_path)}


def test_declaring_the_data_paths_moves_neither_of_them(tmp_path):
    """Writing the shipped value verbatim (not the resolved absolute path) is what makes this
    free: the config resolves to exactly the files it would have inherited, so nothing about
    where the data goes changes — `materialize_pinned_paths`' own argument."""
    canonical = tmp_path / "config.toml"
    (tmp_path / "searches").mkdir()
    (tmp_path / "searches" / "first.toml").write_text(_LENS, encoding="utf-8")
    canonical.write_text("[basics]\n" + _manifest(), encoding="utf-8")
    inherited = config.load_config(canonical)
    canonical.write_text(config.new_canonical_text(tmp_path) + _manifest(), encoding="utf-8")
    declared = config.load_config(canonical)
    assert config.undeclared_pinned_paths(canonical) == ()
    for key in config.PINNED_PATH_KEYS:
        assert getattr(declared, key) == getattr(inherited, key)


def test_the_skeleton_ends_with_basics_so_set_keys_writes_under_it(tmp_path):
    """`set_keys` inserts a key it cannot find after the stanza's last assignment and, failing
    that, directly under the header. With the banner last, the wizard's values would be spliced
    into the middle of the prose explaining the file. So `[basics]` and its two paths close the
    file, and nothing but those assignments may follow the header."""
    text = config.new_canonical_text(tmp_path)
    tail = text.rstrip().split("[basics]")[-1].strip().splitlines()
    assert [line.split("=")[0].strip() for line in tail] == list(config.PINNED_PATH_KEYS)
    written = config.set_keys(text, {("basics", "username"): '"someone"'})
    assert tomllib.loads(written)["basics"] == {**_shipped_paths(tmp_path),
                                                "username": "someone"}
    # The banner survives intact, and the value is below it rather than inside it.
    assert written.index("[basics]") < written.index("username")
    assert written.splitlines()[0].startswith("# ───")


def test_a_stanza_the_skeleton_omits_is_appended_whole(tmp_path):
    """Which is why only `[basics]` needs to be in the skeleton: the scoring step writes
    `[ai].api_key` into a file that has no `[ai]` table, and `set_keys` appends one."""
    written = config.set_keys(config.new_canonical_text(tmp_path),
                              {("ai", "api_key"): '"sk-ant-api03-NOT-A-REAL-KEY-0000"'})
    parsed = tomllib.loads(written)
    assert parsed["ai"] == {"api_key": "sk-ant-api03-NOT-A-REAL-KEY-0000"}
    assert parsed["basics"] == _shipped_paths(tmp_path)


def test_the_bare_basics_header_silences_the_fixbasics_deprecation(tmp_path):
    """The one thing in the skeleton that is behaviour rather than prose.

    With no `[basics]` table `_flatten_basics` takes its bare-key fallback and PRINTS advice to
    run `ingest.py --fixbasics` — on a brand-new install, that is being told to migrate a file
    you have never written, on your first screen. An empty file does NOT silence it; this line
    does. Both directions are asserted, because the notice is printed rather than raised and
    nothing else in the suite would notice it coming back.
    """
    canonical = tmp_path / "config.toml"
    (tmp_path / "searches").mkdir()
    (tmp_path / "searches" / "first.toml").write_text(_LENS, encoding="utf-8")

    def _load(text: str) -> str:
        # STDERR: the notice is a `print(..., file=sys.stderr)`, which is also why a test
        # watching the wrong stream would report it silenced when it is not.
        canonical.write_text(text, encoding="utf-8")
        buf = io.StringIO()
        with redirect_stderr(buf):
            config.load_config(canonical)
        return buf.getvalue()

    # The skeleton: silent.
    assert "DEPRECATION" not in _load(config.new_canonical_text(tmp_path) + _manifest())
    # Bare top-level keys, i.e. no [basics] table: the notice fires. If this ever stops being
    # true the test above is passing for the wrong reason.
    noisy = _load('username = "someone"\n' + _manifest())
    assert "DEPRECATION" in noisy and "--fixbasics" in noisy


def test_the_skeleton_says_where_the_shipped_defaults_are(tmp_path):
    """The comments are the deliverable — someone opening this months later has to know that a
    key's absence means "follow config.toml.DEFAULT", or they will copy values in to be safe.
    Asserted on the two filenames rather than on wording, which is free to improve."""
    text = config.new_canonical_text(tmp_path)
    assert "config.toml.DEFAULT" in text
    assert "docs/configuration.md" in text

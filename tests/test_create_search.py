"""Creating a search from the settings page: two files, one verification.

The last thing on that page that needed a text editor, and the one that gates the rest —
every other part of a search became editable first, but only once the search exists.

The ordering rule comes from `split_lenses` and is the thing most worth pinning: the lens file
is written BEFORE the manifest entry, because an orphan lens file is harmless (nothing reads a
file no `[[searches]]` points at) while a manifest naming a file that isn't there is a config
that will not load — which on a cron box stops ingest until someone notices.
"""
import tomllib

import pytest

import app
import config
from conftest import TEST_SEARCH_ID


_SYSTEM = '[basics]\napi_token = "apify_api_NOT-A-REAL-TOKEN"\nusername = "someone"\n'
_LENS = '[viability]\nenabled = false\n'


@pytest.fixture
def client():
    app.app.config.update(TESTING=True)
    return app.app.test_client()


@pytest.fixture
def installed(config_file, tmp_path, monkeypatch):
    """A loadable config with one search. Returns (canonical, searches dir)."""
    canonical = config_file(_SYSTEM, lens=_LENS)
    monkeypatch.setattr(app, "_active_config", config.load_config(canonical))
    monkeypatch.setattr(app, "_active_mtime", 0.0)
    return canonical, tmp_path / "searches"


def _post(client, **body):
    resp = client.post("/settings/search", json=body)
    return resp.status_code, resp.get_json()


# ── The pure parts ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("bad, because", [
    ("", "required"),
    ("   ", "required"),
    ("my search", "letters, digits"),
    ("eu/tpm", "letters, digits"),
    ("__default__", "reserved"),
    (TEST_SEARCH_ID, "already have"),
])
def test_an_id_that_cannot_work_is_refused_with_the_reason(bad, because):
    """The charset is the loader's own `SEARCH_ID_RE`, not a looser one: a search_id names a
    file, rides in a URL query string, and becomes an HTML element id."""
    why = config.validate_new_search_id(bad, {TEST_SEARCH_ID})
    assert why and because in why


def test_a_usable_id_is_accepted():
    assert config.validate_new_search_id("eu-tpm_2", {TEST_SEARCH_ID}) is None


def test_the_starter_file_declares_nothing():
    """Writing `enabled = false` into it would restate a shipped default — the one thing the
    whole two-tier design works to avoid. The page would report it `set` rather than
    `default`, `--trimdefaults` would offer to remove it, and the search would be frozen
    against every later improvement to that default."""
    parsed = tomllib.loads(config.new_lens_text("Europe TPM"))
    assert parsed == {"viability": {}}


def test_the_starter_file_says_what_is_missing():
    """A search with no prompt scores nothing whatever `enabled` says, so the file has to make
    that findable rather than leaving someone to wonder why nothing is rated."""
    text = config.new_lens_text("Europe TPM")
    assert "Europe TPM" in text and "prompt" in text
    assert "SCORES NOTHING" in text
    assert "search.toml.example" in text


def test_the_manifest_entry_round_trips():
    entry = config.manifest_entry_text("eu-tpm", 'A "quoted" name', "searches/eu-tpm.toml")
    (parsed,) = tomllib.loads(entry)["searches"]
    assert parsed == {"search_id": "eu-tpm", "search_name": 'A "quoted" name',
                      "search_config_file": "searches/eu-tpm.toml"}


def test_the_expected_keys_are_enumerated_not_waived():
    """`verify_candidate(expect_changed=None)` would skip the "nothing else moved" guard. We
    generated the lens file, so we know what it declares and can keep the guard."""
    keys = config.expected_new_search_keys("eu", config.new_lens_text("x"))
    assert keys == {"searches"}
    keys = config.expected_new_search_keys("eu", '[viability]\nenabled = true\n')
    assert keys == {"searches", "eu.viability.enabled"}


# ── The route ─────────────────────────────────────────────────────────────────────────

def test_a_search_is_created_as_two_files(installed, client):
    canonical, searches = installed
    status, data = _post(client, search_id="eu-tpm", name="Europe TPM")
    assert status == 200 and data["search_id"] == "eu-tpm"
    assert (searches / "eu-tpm.toml").exists()
    entries = tomllib.loads(canonical.read_text())["searches"]
    assert entries[-1] == {"search_id": "eu-tpm", "search_name": "Europe TPM",
                           "search_config_file": "searches/eu-tpm.toml"}


def test_the_new_search_loads_and_leaves_the_existing_one_alone(installed, client):
    canonical, _searches = installed
    before = config.effective_snapshot(config.load_config(canonical))
    _post(client, search_id="eu-tpm", name="Europe TPM")
    after = config.effective_snapshot(config.load_config(canonical))
    assert [s.id for s in config.load_config(canonical).searches] == [TEST_SEARCH_ID, "eu-tpm"]
    # Exactly the manifest moved; every key of the existing search is byte-for-byte as it was.
    assert {k for k in set(before) | set(after) if before.get(k) != after.get(k)} == {"searches"}


def test_the_name_defaults_to_the_id(installed, client):
    canonical, _searches = installed
    _post(client, search_id="eu-tpm")
    assert tomllib.loads(canonical.read_text())["searches"][-1]["search_name"] == "eu-tpm"


def test_a_bad_id_writes_neither_file(installed, client):
    canonical, searches = installed
    before = canonical.read_text()
    status, data = _post(client, search_id="eu tpm", name="Europe")
    assert status == 400 and "letters, digits" in data["message"]
    assert canonical.read_text() == before
    assert not list(searches.glob("eu*.toml"))


def test_a_duplicate_id_is_refused(installed, client):
    canonical, _searches = installed
    before = canonical.read_text()
    status, data = _post(client, search_id=TEST_SEARCH_ID)
    assert status == 400 and "already have" in data["message"]
    assert canonical.read_text() == before


def test_an_existing_lens_file_is_never_overwritten(installed, client):
    """A file already there is a search someone took out of the manifest but kept, and its
    prompt is work. Nothing on this page may silently replace it."""
    canonical, searches = installed
    kept = searches / "eu-tpm.toml"
    kept.write_text('[viability]\nprompt = "years of work"\n')
    before = canonical.read_text()
    status, data = _post(client, search_id="eu-tpm")
    assert status == 409 and "already exists" in data["message"]
    assert kept.read_text() == '[viability]\nprompt = "years of work"\n'
    assert canonical.read_text() == before


def test_the_lens_file_exists_before_the_manifest_is_written(installed, client, monkeypatch):
    """The ordering rule, pinned directly. The reverse order leaves a window in which a cron
    ingest reads a manifest pointing at a file that isn't there yet — a config that will not
    load at all, rather than one search that doesn't work."""
    canonical, searches = installed
    seen = {}
    real = app.write_config_atomically

    def _spy(path, text):
        seen["lens_on_disk"] = (searches / "eu-tpm.toml").exists()
        return real(path, text)

    monkeypatch.setattr(app, "write_config_atomically", _spy)
    assert _post(client, search_id="eu-tpm")[0] == 200
    assert seen["lens_on_disk"] is True


def test_a_failed_manifest_write_takes_the_orphan_back_out(installed, client, monkeypatch):
    """Keeping it would guarantee nothing (the ordering already did that) and would make a
    retry hit the already-exists refusal with no way to tell a leftover from a real search."""
    canonical, searches = installed
    before = canonical.read_text()
    monkeypatch.setattr(app, "write_config_atomically", lambda p, t: "disk is full")
    status, data = _post(client, search_id="eu-tpm")
    assert status == 500 and "disk is full" in data["message"]
    assert not (searches / "eu-tpm.toml").exists()
    assert canonical.read_text() == before


def test_the_settings_page_shows_the_new_search(installed, client):
    canonical, _searches = installed
    _post(client, search_id="eu-tpm", name="Europe TPM")
    app._active_config = config.load_config(canonical)
    html = client.get("/settings").get_data(as_text=True)
    assert client.get("/settings").status_code == 200
    assert "Europe TPM" in html and "tab-eu-tpm" in html


def test_a_created_search_can_immediately_take_a_feed(installed, client):
    """The point of the whole sequence: creation is the only step that needed a text editor,
    and once it's done every other part is editable here."""
    canonical, searches = installed
    _post(client, search_id="eu-tpm", name="Europe TPM")
    app._active_config = config.load_config(canonical)
    resp = client.post("/settings/feeds", json={"action": "add", "search_id": "eu-tpm",
                                                "name": "europe-task", "label": "eu"})
    assert resp.status_code == 200
    parsed = tomllib.loads((searches / "eu-tpm.toml").read_text())
    assert parsed["tasks"] == [{"name": "europe-task", "label": "eu"}]
    # The skeleton's comments survive a write through it.
    assert "search.toml.example" in (searches / "eu-tpm.toml").read_text()


def test_the_guard_refuses_a_create_that_also_moves_an_existing_search(installed):
    """Why the keys are enumerated instead of `expect_changed=None`.

    With the guard waived, a create is verified only for "does it still load" — so an edit
    that added the search AND quietly changed a setting on a search already running would
    pass. That is the whole class `verify_candidate` exists to catch, and a create is no more
    entitled to an exemption from it than a save is.
    """
    canonical, _searches = installed
    lens_text = config.new_lens_text("Europe TPM")
    new_lens = canonical.parent / "searches" / "eu-tpm.toml"
    honest = (canonical.read_text()
              + config.manifest_entry_text("eu-tpm", "Europe TPM", "searches/eu-tpm.toml"))
    expect = config.expected_new_search_keys("eu-tpm", lens_text)

    ok, _why = config.verify_candidate(canonical, {canonical: honest, new_lens: lens_text},
                                       expect)
    assert ok

    # The same create, plus one unrelated global nobody asked to change.
    sneaky = honest.replace("[basics]\n", '[basics]\nauto_ghost_days = 7\n', 1)
    ok, why = config.verify_candidate(canonical, {canonical: sneaky, new_lens: lens_text},
                                      expect)
    assert not ok and "auto_ghost_days" in why
    assert not new_lens.exists()


def test_the_route_passes_those_keys_rather_than_waiving_the_check(installed, client,
                                                                   monkeypatch):
    """The test above proves the guard works; this proves the route actually uses it.

    A writer bug is the realistic way an extra key moves, and a route that passed
    `expect_changed=None` would look identical in every other test — so the bug is simulated
    at the one seam that can produce it, the text generator.
    """
    canonical, searches = installed
    before = canonical.read_text()
    real = config.manifest_entry_text
    monkeypatch.setattr(app, "manifest_entry_text",
                        # A stanza the fixture doesn't declare, so the result is VALID TOML
                        # that loads cleanly and merely means something different. Two nearer
                        # misses were tried and both passed for the wrong reason: a bare key
                        # appended lands inside the manifest table above it (an ignored
                        # stray), and re-opening [basics] is a TOML error that any verify
                        # would reject, guard or no guard.
                        lambda *a, **k: '\n[ai]\nmodel = "mutant"\n' + real(*a, **k))
    status, data = _post(client, search_id="eu-tpm", name="Europe TPM")
    assert status == 400 and "shared.ai" in data["message"]
    assert canonical.read_text() == before
    assert not (searches / "eu-tpm.toml").exists()


def test_the_tab_bar_button_points_at_something_that_exists(installed, client):
    """The form lives on the shared tab (because `[[searches]]` is a config.toml stanza) but
    is reached from the tab bar, where searches are represented — it was shipped reachable
    only by scrolling past every advanced card, which is to say not reachable, and was
    reported as missing.

    Two halves, and the second is why this is worth a test rather than a look: the button has
    to be in the bar, and the ids it scrolls to and focuses have to be the ids the card
    actually has. Renaming either would leave a button that silently does nothing — the same
    failure class as the truncated `onclick` handlers, and just as invisible to a hand-check.
    """
    import re

    html = client.get("/settings").get_data(as_text=True)
    start = html.index('id="settingsTabs"')
    bar = html[start:html.index("</ul>", start)]
    assert "jumpToNewSearch()" in bar

    body = re.search(r"function jumpToNewSearch\(\) \{(.*?)\n\}", html, re.S).group(1)
    for target in re.findall(r"getElementById\('([^']+)'\)", body):
        assert f'id="{target}"' in html, target
    for sel in re.findall(r"querySelector\('\[([^\]]+)\]'\)", body):
        assert f"{sel}" in html, sel

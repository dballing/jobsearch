"""Creating a search from the settings page: two files, one verification.

A search is created FURNISHED. The first version of this took an id and a name, wrote a lens
file that declared nothing, and left the user to find three more editors — criteria, feeds, the
scoring switch — before it did anything; the redesign is a tab that renders the lens you are
about to get and writes all of it at once. You cannot put any of that in `config.toml` before
the search exists, which is why it cannot be a second step.

The ordering rule comes from `split_lenses` and is still the thing most worth pinning: the lens
file is written BEFORE the manifest entry, because an orphan lens file is harmless (nothing
reads a file no `[[searches]]` points at) while a manifest naming a file that isn't there is a
config that will not load — which on a cron box stops ingest until someone notices.
"""
import dataclasses
import html as H
import tomllib
from unittest import mock

import pytest

import app
import config
import settings_schema
import settings_write
from conftest import TEST_SEARCH_ID


_SYSTEM = '[basics]\napi_token = "apify_api_NOT-A-REAL-TOKEN"\nusername = "someone"\n'
_LENS = '[viability]\nenabled = false\n'
_PROMPT = "Twenty years of platform engineering; after staff+ IC roles, not management."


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


def _post(client, *, search_id="eu-tpm", name="Europe TPM", prompt=_PROMPT, **body):
    """One create. The prompt is a keyword because nearly every test wants a valid one and the
    interesting cases are the ones that override it."""
    settings = dict(body.pop("settings", None) or {})
    if prompt is not None:
        settings.setdefault("viability.prompt", prompt)
    resp = client.post("/settings/search",
                       json={"search_id": search_id, "name": name,
                             "settings": settings, **body})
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


def test_the_skeleton_declares_nothing_by_itself():
    """It is comments and a bare `[viability]`; the route composes the values onto it with
    `set_keys`. Writing a value in here would be writing it twice."""
    parsed = tomllib.loads(config.new_lens_text("Europe TPM"))
    assert parsed == {"viability": {}}


def test_the_skeleton_ends_with_its_stanza_so_values_land_below_the_banner():
    """`set_keys` inserts a key it can't find after the stanza's last assignment and, failing
    that, directly under the header. With a trailing comment block the form's values would be
    spliced into the middle of the prose explaining the file."""
    text = config.new_lens_text("Europe TPM")
    assert text.rstrip().endswith("[viability]")
    assert "Europe TPM" in text and "search.toml.example" in text

    written = config.set_keys(text, {("viability", "prompt"): '"hello"'})
    assert written.rstrip().endswith('prompt = "hello"')
    assert "search.toml.example" in written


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
    keys = config.expected_new_search_keys("eu", '[viability]\n[[tasks]]\nname = "t"\n')
    assert keys == {"searches", "eu.tasks"}


# ── What a brand-new file should declare ──────────────────────────────────────────────

def test_the_draft_carries_scoring_switched_on():
    """The point of the redesign. A search created with scoring off is one that looks finished
    and does nothing, which is what the old flow shipped."""
    assert settings_write.DRAFT_LENS_OWN == {"viability": {"enabled": True}}


def test_a_value_equal_to_the_shipped_default_is_not_written():
    """The case this actually catches is someone switching the draft's pre-set `enabled` back
    OFF: that lands on the shipped `false`, so the right file holds no line at all. Writing
    `enabled = false` would report `set` on the page, be offered up by `--trimdefaults`, and
    freeze the search against every later change to that default."""
    shipped = {"viability": {"enabled": False, "auto_skip": False}}
    keys = settings_write.new_lens_keys({("viability", "enabled"): False},
                                        settings_write.DRAFT_LENS_OWN, shipped)
    assert ("viability", "enabled") not in keys

    # And the other direction: the pre-set True differs from the shipped False, so it stays.
    keys = settings_write.new_lens_keys({}, settings_write.DRAFT_LENS_OWN, shipped)
    assert keys == {("viability", "enabled"): True}


def test_a_reset_field_writes_no_line():
    """`null` on a draft means "take the default", and a file with no line is exactly that —
    there is nothing to delete."""
    keys = settings_write.new_lens_keys({("viability", "model"): None},
                                        settings_write.DRAFT_LENS_OWN, {})
    assert ("viability", "model") not in keys


def test_the_short_settings_come_before_the_long_ones():
    """Cosmetic, and worth the lines: `set_keys` emits a batch of inserted keys in the order it
    is handed them, so a 5,000-character prompt placed first pushes `model` and `effort` below
    a wall of prose — the same complaint that made `set_keys` insert after the last SINGLE-LINE
    assignment rather than the last one."""
    keys = settings_write.new_lens_keys(
        {("viability", "prompt"): "p", ("viability", "model"): "m",
         ("viability", "reject_companies"): ["x"], ("viability", "effort"): "low"},
        settings_write.DRAFT_LENS_OWN, {})
    order = [k for _s, k in keys]
    assert order.index("model") < order.index("prompt")
    assert order.index("effort") < order.index("reject_companies")


# ── The route ─────────────────────────────────────────────────────────────────────────

def test_a_search_is_created_as_two_files(installed, client):
    canonical, searches = installed
    status, data = _post(client)
    assert status == 200 and data["search_id"] == "eu-tpm"
    assert (searches / "eu-tpm.toml").exists()
    entries = tomllib.loads(canonical.read_text())["searches"]
    assert entries[-1] == {"search_id": "eu-tpm", "search_name": "Europe TPM",
                           "search_config_file": "searches/eu-tpm.toml"}


def test_the_lens_file_holds_what_the_form_collected(installed, client):
    canonical, searches = installed
    status, _data = _post(client, settings={"viability.effort": "high",
                                            "viability.reject_companies": "Acme\nInitech"})
    assert status == 200
    parsed = tomllib.loads((searches / "eu-tpm.toml").read_text())
    assert parsed["viability"] == {
        "enabled": True, "prompt": _PROMPT, "effort": "high",
        "reject_companies": ["Acme", "Initech"],
    }


def test_the_new_search_loads_and_leaves_the_existing_one_alone(installed, client):
    canonical, _searches = installed
    before = config.effective_snapshot(config.load_config(canonical))
    _post(client)
    after = config.effective_snapshot(config.load_config(canonical))
    assert [s.id for s in config.load_config(canonical).searches] == [TEST_SEARCH_ID, "eu-tpm"]
    # The manifest and the new search's own keys, and nothing else: every key of the search
    # that was already running is byte-for-byte as it was.
    moved = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
    assert moved == {"searches", "eu-tpm.viability.enabled", "eu-tpm.viability.prompt"}


def test_a_scoring_search_with_no_criteria_is_refused(installed, client):
    """A search with scoring on and no prompt rates nothing, costs nothing and shows no symptom
    — the old flow's exact failure, and the reason this guard exists. The message names the
    field by its own label, and the response names it by path so the page could highlight it."""
    canonical, searches = installed
    before = canonical.read_text()
    status, data = _post(client, prompt="   ")
    assert status == 400 and "nothing to judge a job against" in data["message"]
    assert "About you, and what you want" in data["message"]
    assert data["fields"] == ["viability.prompt"]
    assert canonical.read_text() == before
    assert not list(searches.glob("eu*.toml"))


def test_the_required_set_comes_from_the_catalog_not_the_route(installed, client):
    """`Field.required` is the list, so a second required field needs no route change. Pinned
    by marking one temporarily — the realistic future edit — and watching the refusal grow."""
    import settings_schema
    canonical, _searches = installed
    model = settings_schema.field_for("viability.model")
    patched = dataclasses.replace(model, required=True)
    # `Section.fields()` reads the module-level FIELDS on every call, which is what makes this
    # patchable at all — and is why a future cache there would need a hook here.
    with mock.patch.object(settings_schema, "FIELDS",
                           tuple(patched if f is model else f for f in settings_schema.FIELDS)):
        status, data = _post(client)
    assert status == 400
    assert data["fields"] == ["viability.model"]
    assert "Model used for scoring" in data["message"]


def test_whitespace_is_not_an_answer_to_a_required_field():
    """A textarea holding three spaces coerces to a value, and a prompt of three spaces is
    precisely the failure the check exists to prevent."""
    for blank in ("", "   ", "\n \t"):
        missing = settings_write.missing_required(
            {("viability", "enabled"): True, ("viability", "prompt"): blank}, {})
        assert [f.dotted for f in missing] == ["viability.prompt"], repr(blank)
    assert settings_write.missing_required(
        {("viability", "enabled"): True, ("viability", "prompt"): "me"}, {}) == []


def test_a_shipped_gate_decides_when_the_new_file_is_silent_about_it():
    """The gate's value is the one the CREATED search will resolve, not the one the form sent:
    a file that writes no `enabled` line inherits whatever `search.toml.DEFAULT` ships."""
    assert settings_write.missing_required({}, {"viability": {"enabled": False}}) == []
    assert [f.dotted for f in settings_write.missing_required(
        {}, {"viability": {"enabled": True}})] == ["viability.prompt"]


def test_a_search_with_scoring_off_needs_no_criteria(installed, client):
    """The complement, and not an inconsistency: AI is optional and fail-soft throughout this
    app, so a search that only collects and groups postings is a supported thing to want. The
    refusal above is about a search that claims to rate jobs and can't."""
    canonical, searches = installed
    status, data = _post(client, prompt="   ", settings={"viability.enabled": False})
    assert status == 200, data["message"]
    parsed = tomllib.loads((searches / "eu-tpm.toml").read_text())
    # And `enabled = false` is not WRITTEN — it lands on the shipped default, so the right
    # file says nothing about it at all.
    assert parsed["viability"] == {}


def test_a_name_is_required(installed, client):
    """It used to fall back to the id. `search_id` is a filename — "eu-tpm" sitting in the lens
    picker is the kind of thing nobody comes back to fix."""
    canonical, _searches = installed
    before = canonical.read_text()
    status, data = _post(client, name="  ")
    assert status == 400 and "name is needed" in data["message"]
    assert canonical.read_text() == before


def test_a_bad_id_writes_neither_file(installed, client):
    canonical, searches = installed
    before = canonical.read_text()
    status, data = _post(client, search_id="eu tpm")
    assert status == 400 and "letters, digits" in data["message"]
    assert canonical.read_text() == before
    assert not list(searches.glob("eu*.toml"))


def test_a_duplicate_id_is_refused(installed, client):
    canonical, _searches = installed
    before = canonical.read_text()
    status, data = _post(client, search_id=TEST_SEARCH_ID)
    assert status == 400 and "already have" in data["message"]
    assert canonical.read_text() == before


def test_an_unknown_setting_is_refused(installed, client):
    """The same coercion the per-tab save uses, so a global posted into a lens file — the
    mistake a hand-built client would make — is caught before anything is written."""
    canonical, searches = installed
    before = canonical.read_text()
    status, data = _post(client, settings={"ai.model": "claude-x"})
    assert status == 400 and "belongs in the" in data["message"]
    assert canonical.read_text() == before
    assert not list(searches.glob("eu*.toml"))


def test_an_existing_lens_file_is_never_overwritten(installed, client):
    """A file already there is a search someone took out of the manifest but kept, and its
    prompt is work. Nothing on this page may silently replace it."""
    canonical, searches = installed
    kept = searches / "eu-tpm.toml"
    kept.write_text('[viability]\nprompt = "years of work"\n')
    before = canonical.read_text()
    status, data = _post(client)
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
    assert _post(client)[0] == 200
    assert seen["lens_on_disk"] is True


def test_a_failed_manifest_write_takes_the_orphan_back_out(installed, client, monkeypatch):
    """Keeping it would guarantee nothing (the ordering already did that) and would make a
    retry hit the already-exists refusal with no way to tell a leftover from a real search."""
    canonical, searches = installed
    before = canonical.read_text()
    monkeypatch.setattr(app, "write_config_atomically", lambda p, t: "disk is full")
    status, data = _post(client)
    assert status == 500 and "disk is full" in data["message"]
    assert not (searches / "eu-tpm.toml").exists()
    assert canonical.read_text() == before


# ── The optional first feed ───────────────────────────────────────────────────────────

def test_a_feed_can_be_created_with_the_search(installed, client, monkeypatch):
    """One feed, in the same two writes. One rather than many because a search with its first
    feed is a search that works, and the per-entry editor on its own tab is better at the
    second than a form that has to invent rows."""
    canonical, searches = installed
    monkeypatch.setattr(app, "_seed_new_feed", lambda *a: "seeded.")
    status, data = _post(client, feed={"name": "europe-task", "label": "eu",
                                       "actor": "careersite", "seed": True})
    assert status == 200 and "europe-task" in data["message"]
    parsed = tomllib.loads((searches / "eu-tpm.toml").read_text())
    assert parsed["tasks"] == [{"name": "europe-task", "actor": "careersite", "label": "eu"}]
    assert parsed["viability"]["prompt"] == _PROMPT


def test_the_created_search_with_its_feed_loads(installed, client, monkeypatch):
    canonical, _searches = installed
    monkeypatch.setattr(app, "_seed_new_feed", lambda *a: None)
    assert _post(client, feed={"actor": "linkedin", "name": "europe-task", "label": "eu"})[0] == 200
    cfg = config.load_config(canonical)
    created = cfg.get_search("eu-tpm")
    assert [t["name"] for t in created.tasks] == ["europe-task"]
    assert created.config["viability"]["prompt"] == _PROMPT


def test_a_search_with_no_feed_at_all_is_created(installed, client):
    """A supported outcome, not a half-finished one — the Apify task may not exist yet, and the
    criteria are worth writing down either way. The page sends no `feed` when the block was
    left alone."""
    canonical, searches = installed
    status, data = _post(client)
    assert status == 200 and "no feeds yet" in data["message"]
    assert "tasks" not in tomllib.loads((searches / "eu-tpm.toml").read_text())


def test_a_feed_with_no_task_name_is_refused_rather_than_dropped(installed, client):
    """The complement of the test above, and the reason the page decides "no feed" from
    whether the block was TOUCHED rather than from whether the name is blank: someone who
    typed a label and forgot the task name gets told, with their draft intact, instead of a
    search with no feeds and no explanation."""
    canonical, searches = installed
    before = canonical.read_text()
    status, data = _post(client, feed={"actor": "linkedin", "name": "  ", "label": "eu"})
    assert status == 400 and "task name is required" in data["message"]
    assert canonical.read_text() == before and not list(searches.glob("eu*.toml"))


def test_a_feed_naming_a_task_the_account_lacks_asks_first(installed, client, monkeypatch):
    """Same gate, same wording, same reason as `/settings/feeds`: a mistyped task name is this
    app's quietest failure and the account lists for free. A confirm rather than a refusal
    because the listing is up to 24h old."""
    import apify_catalog
    canonical, searches = installed
    before = canonical.read_text()
    catalog = apify_catalog.Catalog(
        tasks=(apify_catalog.Task(id="t1", name="real-task", title="", act_id="a"),),
        schedules=(), fetched_at=0.0, stale=False)
    monkeypatch.setattr(app, "get_apify_catalog", lambda: catalog)
    status, data = _post(client, feed={"actor": "linkedin", "name": "typo-task"})
    assert status == 409 and data["error"] == "unknown_task"
    assert "real-task" in data["message"]
    assert canonical.read_text() == before and not list(searches.glob("eu*.toml"))

    monkeypatch.setattr(app, "_seed_new_feed", lambda *a: None)
    status, _data = _post(client, feed={"actor": "linkedin", "name": "typo-task"},
                          confirm={"unknown_task": True})
    assert status == 200


def test_seeding_is_offered_with_the_feed_and_not_without_one(installed, client, monkeypatch):
    """`seed_search` on a search created this second would seed nothing — it has no tasks. The
    checkbox therefore lives on the feed, which is the only thing that has a backlog."""
    canonical, _searches = installed
    calls = []
    monkeypatch.setattr(app, "_seed_new_feed",
                        lambda cfg, sid, task: calls.append((sid, task)) or "seeded.")
    _post(client, search_id="eu-a", feed={"actor": "linkedin", "name": "t", "seed": True})
    _post(client, search_id="eu-b", feed={"actor": "linkedin", "name": "t", "seed": False})
    _post(client, search_id="eu-c")
    assert calls == [("eu-a", "t")]


# ── The guards, and that the route uses them ──────────────────────────────────────────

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
    status, data = _post(client)
    assert status == 400 and "shared.ai" in data["message"]
    assert canonical.read_text() == before
    assert not (searches / "eu-tpm.toml").exists()


# ── The page ──────────────────────────────────────────────────────────────────────────

def test_the_settings_page_shows_the_new_search(installed, client):
    canonical, _searches = installed
    _post(client)
    app._active_config = config.load_config(canonical)
    html = client.get("/settings").get_data(as_text=True)
    assert client.get("/settings").status_code == 200
    assert "Europe TPM" in html and "tab-eu-tpm" in html


def test_a_created_search_can_immediately_take_another_feed(installed, client):
    """Creation is the only step that ever needed a text editor; once it's done every other
    part is editable here."""
    canonical, searches = installed
    _post(client)
    app._active_config = config.load_config(canonical)
    resp = client.post("/settings/feeds", json={"action": "add", "actor": "linkedin", "search_id": "eu-tpm",
                                                "name": "europe-task", "label": "eu"})
    assert resp.status_code == 200
    parsed = tomllib.loads((searches / "eu-tpm.toml").read_text())
    assert parsed["tasks"] == [{"name": "europe-task", "label": "eu"}]
    # The skeleton's comments survive a write through it.
    assert "search.toml.example" in (searches / "eu-tpm.toml").read_text()


def test_the_new_search_tab_is_a_real_tab_pointing_at_a_real_pane(installed, client):
    """It first shipped as a jump from the tab bar to a card two-thirds of the way down the
    shared tab, which is to say not reachable, and was reported as missing twice — once for not
    being in the bar and once for being a jump. A button whose `data-bs-target` names nothing
    is the same invisible failure as a truncated `onclick`: it silently does nothing, and
    counting the button in the rendered HTML finds a broken one just as happily."""
    html = client.get("/settings").get_data(as_text=True)
    start = html.index('id="settingsTabs"')
    bar = html[start:html.index("</ul>", start)]
    assert 'data-bs-target="#tab-new-search"' in bar
    assert 'id="tab-new-search"' in html
    assert "jumpToNewSearch" not in html          # the jump it replaced


def test_the_draft_tab_renders_every_lens_setting_from_the_catalog(installed, client):
    """The create form is the lens form with nothing in it. A hand-written copy of the fields
    would fall behind the catalog the first time a setting was added — and silently, since the
    form would simply stop offering the new one."""
    html = client.get("/settings").get_data(as_text=True)
    start = html.index('id="tab-new-search"')
    pane = html[start:html.index('id="relocate-modal"', start)]
    for sec in settings_schema.SECTIONS:
        if sec.scope != settings_schema.LENS:
            continue
        for f in sec.fields():
            assert f'data-setting="{f.dotted}"' in pane, f.dotted


def test_the_drafts_feed_block_has_no_save_button(installed, client):
    """It is the same macro as the live editor, with `buttons=False`. A Save button there would
    post to `/settings/feeds` for a search that does not exist — a 404 on a form that looks
    exactly like the one three inches further up the page that works."""
    html = client.get("/settings").get_data(as_text=True)
    start = html.index('id="tab-new-search"')
    pane = html[start:html.index('id="relocate-modal"', start)]
    assert "data-feed-name" in pane                  # the fields are there
    assert "saveFeed(" not in pane and "cancelFeed(" not in pane


def _draft_pane(client, unescape=False):
    html = client.get("/settings").get_data(as_text=True)
    start = html.index('id="tab-new-search"')
    pane = html[start:html.index('id="relocate-modal"', start)]
    # Jinja escapes the apostrophe in "What you're looking for" to `&#39;`, so a test looking
    # for a card's own title has to read the page the way a browser does.
    return H.unescape(pane) if unescape else pane


def test_the_draft_tab_asks_its_questions_in_setup_order(installed, client):
    """Name it, point it at a feed, then say how to judge what arrives. The criteria used to
    come second, which put four screens of prompt-writing between naming the search and giving
    it anything to judge — reported as laid out unnaturally, and the order is the whole point
    of the tab."""
    pane = _draft_pane(client, unescape=True)
    order = [pane.index(h) for h in
             ("What to call it", "Where jobs come from", "Scoring", "What you're looking for")]
    assert order == sorted(order), "the draft tab's cards are out of order"


def test_the_scoring_switch_is_rendered_apart_from_what_it_gates(installed, client):
    """The reveal, and that it is driven from the catalog rather than from a hard-coded
    `viability.enabled` in the template — which would be the one piece of per-field markup on a
    page whose entire design is not having any."""
    pane = _draft_pane(client)
    gate = next(s for s in settings_schema.SECTIONS if s.key == "viability").gate
    assert gate == "viability.enabled"
    assert f'data-gated-by="{gate}"' in pane
    # The switch itself is OUTSIDE the box it reveals, or switching it off would hide it.
    assert pane.index(f'data-setting="{gate}"') < pane.index(f'data-gated-by="{gate}"')
    # ...and the box it reveals holds the criteria, not the switch again.
    box = pane[pane.index(f'data-gated-by="{gate}"'):]
    assert 'data-setting="viability.prompt"' in box
    assert f'data-setting="{gate}"' not in box


def test_a_required_field_says_so_before_create_is_pressed(installed, client):
    """A markup assertion, and a deliberate exception to the rule against them (like the
    handler-integrity check): this badge is the ONLY warning before the click, so losing it
    means the first anyone hears of a required field is a refusal. Presence only — nothing
    here asserts how it looks."""
    canonical, _searches = installed
    pane = _draft_pane(client)
    head = pane[:pane.index('data-setting="viability.prompt"')]
    assert "required</span>" in head[-3000:]

    # And it is gone once the field holds something — shown against a search created WITH a
    # prompt, because the badge is a fact about the value, not about which tab it is on.
    _post(client)
    app._active_config = config.load_config(canonical)
    html = client.get("/settings").get_data(as_text=True)
    start = html.index('id="tab-eu-tpm"')
    lens = html[start:html.index('id="tab-new-search"', start)]
    assert 'data-setting="viability.prompt"' in lens
    assert "required</span>" not in lens


def test_the_draft_tab_has_no_save_scope_of_its_own(installed, client):
    """Nothing there is saved — it is created — so there is no file to write a key into and no
    mtime to guard. `scopeOf()` returning null for its controls is what keeps the per-tab save
    machinery from offering a save bar that posts to a file path of None."""
    html = client.get("/settings").get_data(as_text=True)
    start = html.index('id="tab-new-search"')
    pane = html[start:html.index('id="relocate-modal"', start)]
    assert "data-save-scope" not in pane
    assert "data-save-bar" not in pane
    # And the one control the draft pre-sets is rendered switched on, so the search it creates
    # actually scores: a create that left scoring off is the thing this redesign replaced.
    row = pane[pane.index('data-setting="viability.enabled"'):]
    assert "checked" in row[:row.index(">")]

"""The settings page's two per-lens collection editors: `[[tasks]]` and `[labels]`.

Both write to a SEARCH's own file, a row at a time, outside the per-tab save — the same stance
as the alias and board editors, with one thing of their own: a feed is addressed by POSITION,
because an array of tables repeats its keys and a lens file may legally already hold two feeds
with the same name.

Every refusal is asserted against the BYTES on disk, not the status code. A route that returns
409 and writes anyway is the failure worth catching.
"""
import tomllib

import pytest

import app
import apify_catalog
import config
from conftest import TEST_SEARCH_ID


_SYSTEM = ('[basics]\napi_token = "apify_api_NOT-A-REAL-TOKEN"\n'
           'username = "someone"\n')

_LENS = '''[viability]
enabled = false

[[tasks]]
name  = "tpm-linkedin"
label = "dc"

[[tasks]]
name  = "tpm-career-sites"
label = "dc"
actor = "careersite"

[labels]
dc = "Washington DC"
'''

_TASKS = [
    {"id": "t1", "name": "tpm-linkedin", "actId": "act-li"},
    {"id": "t2", "name": "tpm-career-sites", "actId": "act-cs"},
    {"id": "t3", "name": "europe-tpm", "actId": "act-li"},
]
_SCHEDULES = [
    {"id": "s1", "name": "usa", "isEnabled": True,
     "actions": [{"type": "RUN_ACTOR_TASK", "actorTaskId": "t1"}]},
]


@pytest.fixture
def client():
    app.app.config.update(TESTING=True)
    return app.app.test_client()


@pytest.fixture
def lens(config_file, tmp_path, monkeypatch):
    """A loadable two-file config whose lens declares two feeds and one label.

    Returns the lens file — the one every assertion here reads, since both editors write to
    the search's own file and never to the canonical.
    """
    canonical = config_file(_SYSTEM, lens=_LENS)
    monkeypatch.setattr(app, "_active_config", config.load_config(canonical))
    monkeypatch.setattr(app, "_active_mtime", 0.0)
    return tmp_path / "searches" / f"{TEST_SEARCH_ID}.toml"


@pytest.fixture
def with_catalog(monkeypatch):
    """Point the route at a stubbed Apify account. The autouse conftest fixture pins None
    (the no-token path), so a test that wants the cross-check opts in here."""
    def _make(tasks=_TASKS, schedules=_SCHEDULES, **kw):
        cat = apify_catalog.Catalog(tasks=apify_catalog.parse_tasks(tasks),
                                    schedules=apify_catalog.parse_schedules(schedules),
                                    fetched_at=1.0, **kw)
        monkeypatch.setattr(app, "get_apify_catalog", lambda: cat)
        return cat
    return _make


def _post(client, url, **body):
    resp = client.post(url, json=body)
    return resp.status_code, resp.get_json()


def _feeds(path):
    return tomllib.loads(path.read_text())["tasks"]


# ── Adding a feed ─────────────────────────────────────────────────────────────────────

def test_a_feed_is_added_with_only_the_keys_that_were_set(lens, client):
    status, data = _post(client, "/settings/feeds", action="add",
                         search_id=TEST_SEARCH_ID, name="europe-tpm",
                         actor="careersite", label="eu", schedule_name=[])
    assert status == 200 and data["changed"] == 1
    added = _feeds(lens)[-1]
    assert added == {"name": "europe-tpm", "actor": "careersite", "label": "eu"}


def test_the_default_kind_is_not_written_back_into_the_file(lens, client):
    """`actor = "linkedin"` is what the loader assumes anyway, and a config that states its
    own defaults back to itself is what `--trimdefaults` exists to undo."""
    _post(client, "/settings/feeds", action="add", search_id=TEST_SEARCH_ID,
          name="europe-tpm", actor="linkedin")
    assert "actor" not in _feeds(lens)[-1]


def test_one_schedule_writes_a_bare_string_and_two_write_a_list(lens, client):
    """Both forms are load-bearing: `schedule_names()` normalizes them, and churning a single
    value into a one-element list would be a diff nobody asked for. The list form is how one
    search spreads across sibling schedules."""
    _post(client, "/settings/feeds", action="add", actor="linkedin", search_id=TEST_SEARCH_ID,
          name="europe-tpm", schedule_name=["usa"])
    assert _feeds(lens)[-1]["schedule_name"] == "usa"
    _post(client, "/settings/feeds", action="update", search_id=TEST_SEARCH_ID,
          index=2, expect_name="europe-tpm", name="europe-tpm",
          schedule_name=["usa", "eu"])
    assert _feeds(lens)[-1]["schedule_name"] == ["usa", "eu"]


def test_a_new_feed_lands_above_the_label_map(lens, client):
    _post(client, "/settings/feeds", action="add", actor="linkedin", search_id=TEST_SEARCH_ID,
          name="europe-tpm")
    text = lens.read_text()
    assert text.index('"europe-tpm"') < text.index("[labels]")
    assert tomllib.loads(text)["labels"] == {"dc": "Washington DC"}


def test_the_entry_carries_a_dated_provenance_comment(lens, client):
    """Months later, "why is this feed here?" is answered by when it was added and by which
    route, and by nothing else."""
    _post(client, "/settings/feeds", action="add", actor="linkedin", search_id=TEST_SEARCH_ID,
          name="europe-tpm")
    assert "via the settings page." in lens.read_text()


def test_a_feed_with_no_name_is_refused_and_writes_nothing(lens, client):
    before = lens.read_text()
    status, data = _post(client, "/settings/feeds", action="add", actor="linkedin",
                         search_id=TEST_SEARCH_ID, name="  ")
    assert status == 400 and "task name is required" in data["message"]
    assert lens.read_text() == before


def test_an_unknown_kind_is_refused(lens, client):
    before = lens.read_text()
    status, data = _post(client, "/settings/feeds", action="add",
                         search_id=TEST_SEARCH_ID, name="europe-tpm", actor="indeed")
    assert status == 400 and "isn't a kind of feed" in data["message"]
    assert lens.read_text() == before


def test_a_new_feed_with_no_kind_chosen_is_refused_and_writes_nothing(lens, client):
    """The form leaves Kind EMPTY when it cannot tell the task's scraper, so an absent kind
    on an ADD means nobody chose. Writing the LinkedIn default anyway is the guess that read a
    career-site task with the wrong extractor, which fails with no error anywhere."""
    before = lens.read_text()
    for actor in (None, ""):
        body = dict(action="add", search_id=TEST_SEARCH_ID, name="job-fetch")
        if actor is not None:
            body["actor"] = actor
        status, data = _post(client, "/settings/feeds", **body)
        assert status == 400 and "Choose what kind of feed" in data["message"]
    assert lens.read_text() == before


def test_editing_a_feed_without_a_kind_still_means_the_default(lens, client):
    """Only a NEW feed must choose. A feed already in a file with no `actor` genuinely runs as
    LinkedIn today, so an edit that sends no kind keeps it that way — refusing would make every
    existing feed unsaveable until someone answered a question about it."""
    status, _data = _post(client, "/settings/feeds", action="update",
                          search_id=TEST_SEARCH_ID, index=0,
                          expect_name="tpm-linkedin", name="tpm-linkedin", label="md")
    assert status == 200 and "actor" not in _feeds(lens)[0]


def test_an_unknown_search_is_a_404_not_a_write_to_the_wrong_file(lens, client):
    before = lens.read_text()
    status, _data = _post(client, "/settings/feeds", action="add", actor="linkedin",
                          search_id="no-such-lens", name="x")
    assert status == 404 and lens.read_text() == before


# ── The duplicate-name refusal ────────────────────────────────────────────────────────

def test_a_second_entry_for_the_same_task_is_refused_with_the_reason(lens, client):
    """Surfaces in the UI a trap only a test knew about. Two entries naming one task share
    one ingest history, so whichever runs first marks the other's runs seen and the other
    never sees a job again — silently, every cycle. The message has to say that, and has to
    say what to do instead, because nothing about the symptom would ever suggest it."""
    before = lens.read_text()
    status, data = _post(client, "/settings/feeds", action="add", actor="linkedin",
                         search_id=TEST_SEARCH_ID, name="tpm-linkedin", label="x")
    assert status == 409
    assert "starve" in data["message"] and "runs as seen" in data["message"]
    assert "Only from schedule" in data["message"]
    assert lens.read_text() == before


def test_renaming_a_feed_onto_a_siblings_name_is_refused_too(lens, client):
    before = lens.read_text()
    status, _data = _post(client, "/settings/feeds", action="update",
                          search_id=TEST_SEARCH_ID, index=0,
                          expect_name="tpm-linkedin", name="tpm-career-sites")
    assert status == 409 and lens.read_text() == before


def test_a_feed_may_keep_its_own_name_when_edited(lens, client):
    """The duplicate check must exclude the entry being edited, or no feed could ever be
    saved without being renamed."""
    status, _data = _post(client, "/settings/feeds", action="update",
                          search_id=TEST_SEARCH_ID, index=0,
                          expect_name="tpm-linkedin", name="tpm-linkedin", label="md")
    assert status == 200 and _feeds(lens)[0]["label"] == "md"


# ── The account cross-check ───────────────────────────────────────────────────────────

def test_a_task_the_account_lacks_asks_before_writing(lens, client, with_catalog):
    """A mistyped task name is this app's quietest failure: ingest asks for something that
    isn't there and the search receives nothing, for ever, with no symptom but missing jobs.
    The account can be listed for free, so it is caught at entry rather than diagnosed."""
    with_catalog()
    before = lens.read_text()
    status, data = _post(client, "/settings/feeds", action="add", actor="linkedin",
                         search_id=TEST_SEARCH_ID, name="tpm-linkdin")
    assert status == 409 and data["error"] == "unknown_task"
    assert "fetches nothing" in data["message"] and "europe-tpm" in data["message"]
    assert lens.read_text() == before


def test_confirming_writes_it_anyway(lens, client, with_catalog):
    """A confirm rather than a hard refusal, because the listing is up to 24h old and someone
    may have created the task five minutes ago."""
    with_catalog()
    status, _data = _post(client, "/settings/feeds", action="add", actor="linkedin",
                          search_id=TEST_SEARCH_ID, name="tpm-linkdin",
                          confirm={"unknown_task": True})
    assert status == 200 and _feeds(lens)[-1]["name"] == "tpm-linkdin"


def test_a_known_task_needs_no_confirmation(lens, client, with_catalog):
    with_catalog()
    status, _data = _post(client, "/settings/feeds", action="add", actor="linkedin",
                          search_id=TEST_SEARCH_ID, name="europe-tpm")
    assert status == 200


def test_an_unknown_schedule_is_deliberately_not_gated(lens, client, with_catalog):
    """The asymmetry is the decision. An unresolvable `schedule_name` already makes ingest
    warn and list what the account does have, so it is diagnosable; a bad task name is not.
    Gating both would mean a confirm dialog on a mistake that already announces itself."""
    with_catalog()
    status, _data = _post(client, "/settings/feeds", action="add", actor="linkedin",
                          search_id=TEST_SEARCH_ID, name="europe-tpm",
                          schedule_name=["no-such-schedule"])
    assert status == 200
    assert _feeds(lens)[-1]["schedule_name"] == "no-such-schedule"


def test_with_no_catalog_a_name_is_taken_at_face_value(lens, client):
    """The autouse fixture pins None — the no-token, no-network path. The editor must still
    work there; the listing is help, not the gate."""
    status, _data = _post(client, "/settings/feeds", action="add", actor="linkedin",
                          search_id=TEST_SEARCH_ID, name="anything-at-all")
    assert status == 200 and _feeds(lens)[-1]["name"] == "anything-at-all"


# ── Editing and removing ──────────────────────────────────────────────────────────────

def test_an_edit_touches_only_the_entry_it_names(lens, client):
    status, _data = _post(client, "/settings/feeds", action="update",
                          search_id=TEST_SEARCH_ID, index=1,
                          expect_name="tpm-career-sites", name="tpm-career-sites",
                          actor="careersite", label="md", fuzzy_dedup=False)
    assert status == 200
    first, second = _feeds(lens)
    assert first == {"name": "tpm-linkedin", "label": "dc"}
    assert second["label"] == "md" and second["fuzzy_dedup"] is False


def test_clearing_a_boolean_deletes_the_line_rather_than_writing_false(lens, client):
    """"Not set" is not a synonym for off: `reset_on_change` and `fuzzy_dedup` OVERRIDE a
    global, so writing false where the user meant "leave it to the global" pins the feed
    against a global they may later change, in the direction they didn't choose."""
    _post(client, "/settings/feeds", action="update", search_id=TEST_SEARCH_ID, index=0,
          expect_name="tpm-linkedin", name="tpm-linkedin", label="dc", fuzzy_dedup=False)
    assert _feeds(lens)[0]["fuzzy_dedup"] is False
    _post(client, "/settings/feeds", action="update", search_id=TEST_SEARCH_ID, index=0,
          expect_name="tpm-linkedin", name="tpm-linkedin", label="dc", fuzzy_dedup=None)
    assert "fuzzy_dedup" not in _feeds(lens)[0]


def test_an_emptied_label_is_deleted_not_written_as_an_empty_string(lens, client):
    """`label = ""` is a label, and a job carrying it lands in a filter-bar group with no
    name."""
    _post(client, "/settings/feeds", action="update", search_id=TEST_SEARCH_ID, index=0,
          expect_name="tpm-linkedin", name="tpm-linkedin", label="")
    assert "label" not in _feeds(lens)[0]


def test_a_feed_is_removed_and_the_message_says_what_survives(lens, client):
    status, data = _post(client, "/settings/feeds", action="remove",
                         search_id=TEST_SEARCH_ID, index=0, expect_name="tpm-linkedin")
    assert status == 200
    assert [t["name"] for t in _feeds(lens)] == ["tpm-career-sites"]
    # The surprising half: this removes the SOURCE, not the jobs, and the ingest bookmark
    # survives too — which is why re-adding resumes rather than re-importing.
    assert "stay exactly as they are" in data["message"]
    assert "--seed" in data["message"]


def test_removing_the_last_feed_leaves_the_label_map_alone(lens, client):
    for _ in range(2):
        _post(client, "/settings/feeds", action="remove", search_id=TEST_SEARCH_ID,
              index=0, expect_name=_feeds(lens)[0]["name"])
    parsed = tomllib.loads(lens.read_text())
    assert "tasks" not in parsed
    assert parsed["labels"] == {"dc": "Washington DC"}


def test_a_stale_index_refuses_rather_than_hitting_the_wrong_feed(lens, client):
    """The page sends the position it rendered and the name it saw there. A file edited in
    between fails loudly; without the name, the write lands on whichever feed now occupies
    that slot."""
    before = lens.read_text()
    status, data = _post(client, "/settings/feeds", action="remove",
                         search_id=TEST_SEARCH_ID, index=1, expect_name="tpm-linkedin")
    assert status == 409 and "reload" in data["message"].lower()
    assert lens.read_text() == before


def test_an_index_past_the_end_is_refused(lens, client):
    before = lens.read_text()
    status, _data = _post(client, "/settings/feeds", action="remove",
                          search_id=TEST_SEARCH_ID, index=9, expect_name="x")
    assert status == 409 and lens.read_text() == before


def test_a_missing_index_is_refused_rather_than_defaulting_to_the_first(lens, client):
    before = lens.read_text()
    for action in ("remove", "update"):
        status, _data = _post(client, "/settings/feeds", action=action,
                              search_id=TEST_SEARCH_ID, name="x")
        assert status == 400 and lens.read_text() == before


def test_every_feed_write_leaves_a_backup(lens, client):
    _post(client, "/settings/feeds", action="add", actor="linkedin", search_id=TEST_SEARCH_ID,
          name="europe-tpm")
    backup = lens.with_name(lens.name + ".backup")
    assert backup.exists() and "europe-tpm" not in backup.read_text()


# ── Labels ────────────────────────────────────────────────────────────────────────────

def test_a_label_name_is_set_and_updated(lens, client):
    status, data = _post(client, "/settings/labels", action="set",
                         search_id=TEST_SEARCH_ID, key="nyc", name="New York")
    assert status == 200 and data["changed"] == 1
    assert tomllib.loads(lens.read_text())["labels"]["nyc"] == "New York"
    _post(client, "/settings/labels", action="set", search_id=TEST_SEARCH_ID,
          key="dc", name="DC Metro")
    assert tomllib.loads(lens.read_text())["labels"]["dc"] == "DC Metro"


def test_a_label_code_needing_quotes_round_trips(lens, client):
    """`set_keys` learned this the hard way on `[company_aliases]`: a key with a space was
    invisible to the writer, which then INSERTED a second line for a key already there and
    emitted a file tomllib refused to parse — silently, since nothing re-read the result."""
    status, _data = _post(client, "/settings/labels", action="set",
                          search_id=TEST_SEARCH_ID, key="us east", name="US East")
    assert status == 200
    assert tomllib.loads(lens.read_text())["labels"]["us east"] == "US East"


def test_setting_a_label_to_what_it_already_says_writes_nothing(lens, client):
    before = lens.read_text()
    status, data = _post(client, "/settings/labels", action="set",
                         search_id=TEST_SEARCH_ID, key="dc", name="Washington DC")
    assert status == 200 and data["changed"] == 0
    assert lens.read_text() == before


def test_a_label_name_is_removed_and_the_job_keeps_its_code(lens, client):
    status, data = _post(client, "/settings/labels", action="remove",
                         search_id=TEST_SEARCH_ID, key="dc")
    assert status == 200 and data["changed"] == 1
    assert "labels" not in tomllib.loads(lens.read_text())
    assert "raw code" in data["message"]


def test_removing_an_absent_label_is_a_no_op(lens, client):
    before = lens.read_text()
    status, data = _post(client, "/settings/labels", action="remove",
                         search_id=TEST_SEARCH_ID, key="nowhere")
    assert status == 200 and data["changed"] == 0 and lens.read_text() == before


def test_a_label_with_no_code_or_no_name_is_refused(lens, client):
    before = lens.read_text()
    for body in ({"key": "", "name": "X"}, {"key": "x", "name": " "}):
        status, _data = _post(client, "/settings/labels", action="set",
                              search_id=TEST_SEARCH_ID, **body)
        assert status == 400 and lens.read_text() == before


def test_a_label_edit_never_touches_the_feeds(lens, client):
    """Both editors write the same file, so the guard that each only moves its own snapshot
    key is what keeps one from re-emitting the other."""
    _post(client, "/settings/labels", action="set", search_id=TEST_SEARCH_ID,
          key="nyc", name="New York")
    assert _feeds(lens) == [{"name": "tpm-linkedin", "label": "dc"},
                            {"name": "tpm-career-sites", "label": "dc",
                             "actor": "careersite"}]


def test_the_settings_page_still_renders_with_both_editors(lens, client, with_catalog):
    """Smoke only, per the project's no-markup-assertions rule — except that the page must
    come back at all with a catalog present, since the datalists render from it."""
    with_catalog()
    assert client.get("/settings").status_code == 200


def test_every_click_handler_on_a_page_with_feeds_survives_attribute_parsing(
        lens, client, with_catalog):
    """The deliberate exception to "no markup assertions", extended to the new editors.

    `onclick="fn(this, {{ x | tojson }})"` is broken: `tojson` emits a literal double quote,
    which ENDS the attribute, so the browser receives `fn(this,` — a syntax error — and the
    button silently does nothing. Three shipped that way at once on this page and every
    hand-check missed them, because counting a handler's name in the rendered HTML finds a
    truncated one just as happily as a whole one. The feeds and labels rows are the newest
    place that mistake could be made, and they render only when a lens HAS feeds — which the
    board/alias version of this test does not arrange.
    """
    from test_settings_lists import _handlers

    with_catalog()
    found = _handlers(client)
    assert any(h.startswith("saveFeed") for h in found)
    assert any(h.startswith("removeFeed") for h in found)
    assert any(h.startswith("cancelFeed") for h in found)
    assert any(h.startswith("setLabel") for h in found)
    assert any(h.startswith("removeLabel") for h in found)
    for handler in found:
        assert handler.count("(") == handler.count(")"), handler
        assert handler.endswith(")"), handler


# ── "Only jobs posted from now on" ────────────────────────────────────────────────────
# Offered on the feed editor rather than at search-creation time, which is where the plan
# first put it: a search created this second has no tasks, so seeding it would seed nothing
# and the checkbox would be a promise about a backlog that does not exist yet. The question
# only becomes real when a feed is pointed at a task that already has runs.

@pytest.fixture
def seeded(monkeypatch):
    """Record what `seed_task` was asked to do, without Apify or a real lock."""
    calls = []

    def _fake(conn, search_id, task_name, username, api_token):
        calls.append((search_id, task_name, username, api_token))
        return 42

    monkeypatch.setattr(app, "seed_task", _fake)
    return calls


def test_seeding_marks_the_tasks_existing_runs_as_seen(lens, client, seeded):
    status, data = _post(client, "/settings/feeds", action="add", actor="linkedin",
                         search_id=TEST_SEARCH_ID, name="europe-tpm", seed=True)
    assert status == 200
    assert seeded == [(TEST_SEARCH_ID, "europe-tpm", "someone",
                       "apify_api_NOT-A-REAL-TOKEN")]
    assert "42 existing run(s)" in data["message"]
    assert "from now on" in data["message"]


def test_not_seeding_names_the_command_instead(lens, client, seeded):
    status, data = _post(client, "/settings/feeds", action="add", actor="linkedin",
                         search_id=TEST_SEARCH_ID, name="europe-tpm")
    assert status == 200 and seeded == []
    assert f"--seed {TEST_SEARCH_ID}" in data["message"]


def test_an_edit_never_seeds(lens, client, seeded):
    """There is no question to ask on an edit: the feed has been running, and "skip the
    backlog" would mean skipping jobs it already brought in."""
    _post(client, "/settings/feeds", action="update", search_id=TEST_SEARCH_ID, index=0,
          expect_name="tpm-linkedin", name="tpm-linkedin", label="md", seed=True)
    assert seeded == []


def test_a_seeding_failure_still_leaves_the_feed_added(lens, client, monkeypatch):
    """Fail-soft by design, not by omission. The config write has already succeeded, so the
    feed EXISTS — reporting an error for an operation that half-happened would be wrong about
    the half that matters. Every failure degrades to the same sentence: the command to run."""
    def _boom(*_a, **_k):
        raise RuntimeError("Apify is down")

    monkeypatch.setattr(app, "seed_task", _boom)
    status, data = _post(client, "/settings/feeds", action="add", actor="linkedin",
                         search_id=TEST_SEARCH_ID, name="europe-tpm", seed=True)
    assert status == 200 and _feeds(lens)[-1]["name"] == "europe-tpm"
    assert f"--seed {TEST_SEARCH_ID}" in data["message"]


def test_a_busy_writer_lock_says_so_and_still_adds_the_feed(lens, client, monkeypatch):
    """The lock is HELD for the seeding, not probed: `mark_run_seen` writes the same ingest
    bookmarks a cron ingest is writing."""
    monkeypatch.setattr(app, "try_acquire_run_lock", lambda _p: None)
    status, data = _post(client, "/settings/feeds", action="add", actor="linkedin",
                         search_id=TEST_SEARCH_ID, name="europe-tpm", seed=True)
    assert status == 200 and _feeds(lens)[-1]["name"] == "europe-tpm"
    assert "ingest or re-score is running" in data["message"]
    assert f"--seed {TEST_SEARCH_ID}" in data["message"]


def test_a_task_with_no_runs_says_there_was_no_backlog(lens, client, monkeypatch):
    monkeypatch.setattr(app, "seed_task", lambda *a, **k: 0)
    _status, data = _post(client, "/settings/feeds", action="add", actor="linkedin",
                          search_id=TEST_SEARCH_ID, name="europe-tpm", seed=True)
    assert "no backlog to skip" in data["message"]

"""The Apify account listing: parsing, the 24h cache, and the cross-check it feeds.

Everything here runs offline. The module's only contact with the world is `_list_all`, and
every test either injects a `fetch` or works on parsed data, which is the split the module was
written for — a page that must render cannot depend on a third party being up.
"""
import json

import pytest

import apify_catalog
from inert import Inert


_TASKS = [
    {"id": "t1", "name": "tpm-linkedin", "title": "TPM (LinkedIn)", "actId": "act-li"},
    {"id": "t2", "name": "tpm-career-sites", "title": "TPM (sites)", "actId": "act-cs"},
    {"id": "t3", "name": "europe-tpm", "title": "", "actId": "act-li"},
]
_SCHEDULES = [
    {"id": "s1", "name": "tpm-usa", "isEnabled": True,
     "actions": [{"type": "RUN_ACTOR_TASK", "actorTaskId": "t1"}]},
    {"id": "s2", "name": "tpm-usa-old", "isEnabled": False,
     "actions": [{"type": "RUN_ACTOR_TASK", "actorTaskId": "t1"}]},
    {"id": "s3", "name": "runs-an-actor", "isEnabled": True,
     "actions": [{"type": "RUN_ACTOR", "actorId": "a9"}]},
]


def _catalog(tasks=None, schedules=None, **kw):
    return apify_catalog.Catalog(
        tasks=apify_catalog.parse_tasks(_TASKS if tasks is None else tasks),
        schedules=apify_catalog.parse_schedules(_SCHEDULES if schedules is None
                                                else schedules),
        fetched_at=1000.0, **kw)


# ── Parsing ───────────────────────────────────────────────────────────────────────────

def test_tasks_parse_and_sort_by_name():
    assert [t.name for t in apify_catalog.parse_tasks(_TASKS)] == [
        "europe-tpm", "tpm-career-sites", "tpm-linkedin"]


@pytest.mark.parametrize("payload", [None, {}, "nope", [None, 3, {}, {"name": "  "}]])
def test_a_shape_we_do_not_recognise_yields_nothing_rather_than_raising(payload):
    """Tolerance is the point: an entry missing the one field that matters is dropped and an
    unexpected envelope is empty. Raising here would take the settings page down over a
    cosmetic change to someone else's API."""
    assert apify_catalog.parse_tasks(payload) == ()
    assert apify_catalog.parse_schedules(payload) == ()


def test_a_schedule_with_no_isEnabled_reads_as_enabled():
    """Not truthiness: a payload that omits the field must not report every schedule as
    switched off, or the real one is buried among false alarms — the exact failure this
    cross-check exists to avoid."""
    (sched,) = apify_catalog.parse_schedules([{"name": "x", "actions": []}])
    assert sched.enabled is True


def test_a_schedule_running_a_bare_actor_is_not_claimed_to_run_tasks():
    """`runs_tasks_only` is what licenses the "that schedule doesn't run this task" note. A
    schedule whose action is an ACTOR has no task id to compare, so silence is the only honest
    answer."""
    by_name = {s.name: s for s in apify_catalog.parse_schedules(_SCHEDULES)}
    assert by_name["runs-an-actor"].runs_tasks_only is False
    assert by_name["tpm-usa"].runs_tasks_only is True


def test_a_task_is_matched_exactly_not_normalized():
    """The opposite rule to board names, deliberately. An Apify task name is half a URL path
    (`username~task-name`), so `tpm_linkedin` and `tpm-linkedin` are two different tasks —
    folding them together would hide the typo this module exists to catch."""
    cat = _catalog()
    assert cat.task("tpm-linkedin") is not None
    assert cat.task("TPM Linkedin") is None and cat.task("tpm_linkedin") is None


def test_a_schedule_is_found_by_name_or_by_opaque_id():
    """`ingest.resolve_schedule_id` accepts both, so a config using an id must not read here
    as a typo."""
    cat = _catalog()
    assert cat.schedule("tpm-usa").id == "s1"
    assert cat.schedule("s1").name == "tpm-usa"


# ── Cache and failure ─────────────────────────────────────────────────────────────────

def test_no_token_means_no_lookup():
    """Not an error state — plenty of installs have no Apify token at all, and the feeds
    editor degrades to text boxes rather than refusing to render."""
    assert apify_catalog.load_catalog("") is None
    assert apify_catalog.load_catalog(None) is None


def test_the_cache_is_keyed_by_a_hash_of_the_token_and_never_holds_it(tmp_path):
    a = apify_catalog.cache_path_for("token-one", str(tmp_path))
    b = apify_catalog.cache_path_for("token-two", str(tmp_path))
    assert a != b
    assert "token-one" not in a and "token-two" not in b


def test_a_fresh_cache_is_served_without_fetching(tmp_path):
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"fetched_at": 900, "tasks": _TASKS,
                                "schedules": _SCHEDULES}))

    def _boom(_endpoint):
        raise AssertionError("fetched despite a fresh cache")

    cat = apify_catalog.load_catalog("tok", cache_path=str(path), now=1000, fetch=_boom)
    assert [t.name for t in cat.tasks] == ["europe-tpm", "tpm-career-sites", "tpm-linkedin"]
    assert cat.stale is False


def test_a_stale_cache_is_refreshed_and_rewritten(tmp_path):
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"fetched_at": 0, "tasks": [], "schedules": []}))
    calls = []

    def _fetch(endpoint):
        calls.append(endpoint)
        return _TASKS if endpoint == "actor-tasks" else _SCHEDULES

    cat = apify_catalog.load_catalog("tok", cache_path=str(path), now=1e9, fetch=_fetch)
    assert calls == ["actor-tasks", "schedules"]
    assert len(cat.tasks) == 3 and cat.stale is False
    assert json.loads(path.read_text())["fetched_at"] == 1e9


def test_a_failed_fetch_falls_back_to_a_stale_cache_and_says_so(tmp_path):
    """A week-old list is a better answer than none — but "your account has no task called X"
    is a very different claim when the list is a week old, so the page is told."""
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"fetched_at": 0, "tasks": _TASKS, "schedules": _SCHEDULES}))

    def _fetch(_endpoint):
        raise OSError("network is down")

    cat = apify_catalog.load_catalog("tok", cache_path=str(path), now=1e9, fetch=_fetch)
    assert cat is not None and cat.stale is True and len(cat.tasks) == 3


def test_a_failed_fetch_with_nothing_cached_is_simply_none(tmp_path):
    def _fetch(_endpoint):
        raise OSError("network is down")

    assert apify_catalog.load_catalog("tok", cache_path=str(tmp_path / "nope.json"),
                                      fetch=_fetch) is None


def test_an_empty_answer_does_not_overwrite_a_good_one(tmp_path):
    """An empty account and a changed response shape are indistinguishable, and both mean
    "don't claim anything about what exists"."""
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"fetched_at": 0, "tasks": _TASKS, "schedules": _SCHEDULES}))
    cat = apify_catalog.load_catalog("tok", cache_path=str(path), now=1e9,
                                     fetch=lambda _e: [])
    assert cat.stale is True and len(cat.tasks) == 3
    assert json.loads(path.read_text())["tasks"] == _TASKS


def test_an_unwritable_cache_still_returns_the_answer(tmp_path):
    cat = apify_catalog.load_catalog(
        "tok", cache_path=str(tmp_path / "no-such-dir" / "c.json"), now=1,
        fetch=lambda e: _TASKS if e == "actor-tasks" else _SCHEDULES)
    assert cat is not None and len(cat.tasks) == 3


def test_a_corrupt_cache_file_is_ignored_not_fatal(tmp_path):
    path = tmp_path / "c.json"
    path.write_text("{ this is not json")
    cat = apify_catalog.load_catalog(
        "tok", cache_path=str(path), now=1,
        fetch=lambda e: _TASKS if e == "actor-tasks" else _SCHEDULES)
    assert cat is not None and len(cat.tasks) == 3


# ── The cross-check ───────────────────────────────────────────────────────────────────

def test_a_feed_naming_a_task_the_account_lacks_is_reported():
    notes = apify_catalog.feed_notes({"name": "tpm-linkdin"}, _catalog())
    assert isinstance(notes["name"], Inert)
    assert "no task called 'tpm-linkdin'" in notes["name"].why
    assert "brings in nothing" in notes["name"].why


def test_a_disabled_schedule_is_reported():
    """The live case this check was written for: two feeds scoped to schedules that had been
    switched off in Apify months earlier, with the config still naming them and nothing
    anywhere saying so."""
    notes = apify_catalog.feed_notes(
        {"name": "tpm-linkedin", "schedule_name": "tpm-usa-old"}, _catalog())
    assert "switched off" in notes["schedule_name"].why


def test_a_schedule_that_does_not_run_this_task_is_reported():
    notes = apify_catalog.feed_notes(
        {"name": "tpm-career-sites", "schedule_name": "tpm-usa"}, _catalog())
    assert "doesn't run 'tpm-career-sites'" in notes["schedule_name"].why


def test_a_schedule_running_a_bare_actor_draws_no_conclusion():
    notes = apify_catalog.feed_notes(
        {"name": "tpm-career-sites", "schedule_name": "runs-an-actor"}, _catalog())
    assert "schedule_name" not in notes


def test_an_unknown_schedule_is_reported_and_the_list_form_is_checked_too():
    notes = apify_catalog.feed_notes(
        {"name": "tpm-linkedin", "schedule_name": ["tpm-usa", "tpm-eu"]}, _catalog())
    assert "no schedule called 'tpm-eu'" in notes["schedule_name"].why


def test_a_healthy_feed_draws_no_notes():
    assert apify_catalog.feed_notes(
        {"name": "tpm-linkedin", "schedule_name": "tpm-usa"}, _catalog()) == {}


def test_without_a_catalog_nothing_is_claimed():
    """With nothing to compare against, "no such task" is a statement about our own
    connectivity, not about the config."""
    assert apify_catalog.feed_notes({"name": "whatever"}, None) == {}
    assert apify_catalog.unreferenced_tasks({"a"}, None) == ()


def test_a_stale_catalog_hedges_every_note_it_makes():
    notes = apify_catalog.feed_notes({"name": "nope"}, _catalog(stale=True))
    assert "could not be refreshed" in notes["name"].why


def test_unreferenced_tasks_are_listed_only_from_a_fresh_list():
    """Stated as information, never as a warning — an unreferenced task is as likely to be a
    retired region as a mistake. And never at all from a stale list, where the answer would
    be about what we last saw rather than what is there."""
    assert apify_catalog.unreferenced_tasks({"tpm-linkedin"}, _catalog()) == (
        "europe-tpm", "tpm-career-sites")
    assert apify_catalog.unreferenced_tasks({"tpm-linkedin"}, _catalog(stale=True)) == ()


# ── Guessing a new feed's kind ────────────────────────────────────────────────────────

def test_a_new_feed_inherits_the_kind_of_a_sibling_running_the_same_actor():
    """Inferred from the ACTOR, not the name. Guessing from a `*-career-sites` suffix would be
    a naming convention this app invented and the account has never heard of."""
    configured = {"tpm-linkedin": "linkedin", "tpm-career-sites": "careersite"}
    assert apify_catalog.actor_kind_for("europe-tpm", _catalog(), configured) == "linkedin"


def test_an_unknown_or_unmatched_task_gets_no_guess():
    assert apify_catalog.actor_kind_for("europe-tpm", _catalog(), {}) is None
    assert apify_catalog.actor_kind_for("nope", _catalog(), {"a": "linkedin"}) is None
    assert apify_catalog.actor_kind_for("europe-tpm", None, {"a": "linkedin"}) is None


def test_a_dead_schedule_beside_a_live_one_says_the_feed_is_still_fed():
    """The live case, and the reason every listed schedule is judged rather than the first
    bad one. The list form exists so a feed can span sibling schedules — reporting the dead
    one and stopping reads as "this feed is broken" when a sibling is quietly keeping it fed,
    and an over-alarming true note is one that gets learned-around and then ignored."""
    notes = apify_catalog.feed_notes(
        {"name": "tpm-linkedin", "schedule_name": ["tpm-usa-old", "tpm-usa"]}, _catalog())
    why = notes["schedule_name"].why
    assert "'tpm-usa-old' is switched off" in why
    assert "still gets its runs from 'tpm-usa'" in why
    assert "leftover to tidy up" in why


def test_the_last_working_schedule_going_dark_says_so_plainly():
    notes = apify_catalog.feed_notes(
        {"name": "tpm-linkedin", "schedule_name": ["tpm-usa-old"]}, _catalog())
    assert "never receives a run at all" in notes["schedule_name"].why


def test_two_dead_schedules_are_both_named():
    """Reporting one and stopping would mean fixing it only to be told about the next."""
    notes = apify_catalog.feed_notes(
        {"name": "tpm-linkedin", "schedule_name": ["tpm-usa-old", "ghost"]}, _catalog())
    why = notes["schedule_name"].why
    assert "'tpm-usa-old' is switched off" in why and "no schedule called 'ghost'" in why
    assert "never receives a run at all" in why


# ── Knowing the actors the extractors were written for ────────────────────────────────

_KNOWN = [
    {"id": "k1", "name": "uk-sites", "actId": "act-cs",
     "actUsername": "fantastic-jobs", "actName": "career-site-job-listing-api"},
    {"id": "k2", "name": "uk-linkedin", "actId": "act-li",
     "actUsername": "fantastic-jobs", "actName": "advanced-linkedin-job-search-api"},
    {"id": "k3", "name": "homegrown", "actId": "act-mine",
     "actUsername": "someone", "actName": "my-own-scraper"},
]


def test_a_task_records_which_actor_it_runs_and_an_old_cache_entry_still_parses():
    """`actUsername/actName` is what Apify's listing says; an entry cached before this field
    was read lacks both, and must still parse — to an empty actor, not an error."""
    tasks = {t.name: t for t in apify_catalog.parse_tasks(_KNOWN + _TASKS)}
    assert tasks["uk-sites"].actor == "fantastic-jobs/career-site-job-listing-api"
    assert tasks["tpm-linkedin"].actor == ""


def test_a_known_actor_needs_no_sibling_which_is_the_fresh_install_case():
    """The case that bit: a first-run wizard has no feeds to copy a kind from, so a career-site
    task got no `actor` and ingest would have read it with the LinkedIn extractor."""
    cat = _catalog(tasks=_KNOWN)
    assert apify_catalog.actor_kind_for("uk-sites", cat, {}) == "careersite"
    assert apify_catalog.actor_kind_for("uk-linkedin", cat, {}) == "linkedin"
    assert apify_catalog.actor_kind_for("homegrown", cat, {}) is None


def test_a_known_actor_beats_a_mislabelled_sibling():
    """A sibling is only a precedent, and feeds written before this existed defaulted to
    `linkedin` whatever they ran — copying that would propagate the very mistake this fixes."""
    cat = _catalog(tasks=_KNOWN + [{"id": "k4", "name": "us-sites", "actId": "act-cs",
                                    "actUsername": "fantastic-jobs",
                                    "actName": "career-site-job-listing-api"}])
    assert apify_catalog.actor_kind_for("uk-sites", cat, {"us-sites": "linkedin"}) == "careersite"


def test_an_unknown_actor_still_follows_a_sibling_running_it():
    cat = _catalog(tasks=_KNOWN + [{"id": "k5", "name": "homegrown-2", "actId": "act-mine",
                                    "actUsername": "someone", "actName": "my-own-scraper"}])
    assert apify_catalog.actor_kind_for("homegrown", cat, {"homegrown-2": "careersite"}) \
        == "careersite"


def test_the_guess_map_covers_exactly_the_tasks_it_can_tell():
    """Absent means "leave the Kind box alone" to the page, so a task we cannot tell must not
    appear — mapping it to the default would snap an unknown scraper to LinkedIn."""
    assert apify_catalog.feed_kind_guesses(_catalog(tasks=_KNOWN)) == {
        "uk-sites": "careersite", "uk-linkedin": "linkedin"}
    assert apify_catalog.feed_kind_guesses(None) == {}


def test_every_known_actor_maps_to_a_kind_whose_extractor_names_it():
    """An entry in the table is a claim that an extractor understands that actor's output, so
    it is held against the extractors' own comments ("Field names from <actor>.") — a table
    naming an actor no extractor was written for would hand out a confident wrong answer."""
    import inspect
    import ingest
    source = inspect.getsource(ingest)
    for actor, kind in apify_catalog.KNOWN_ACTOR_KINDS.items():
        assert kind in apify_catalog.ACTOR_KINDS
        assert f"Field names from {actor}." in source, actor

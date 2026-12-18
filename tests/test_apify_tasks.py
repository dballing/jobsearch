"""The Apify scheme: creating a task + schedule, and recognising one that already exists.

Pure throughout. The recognition tests run against `fixtures/apify_account.json` — a real
account's tasks and schedules, captured read-only and de-identified — because "does the app
recognise the arrangement people actually built by hand?" is only answerable against one.
"""
import json
from datetime import date
from pathlib import Path

import pytest

import apify_catalog
import apify_tasks as at

_FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "apify_account.json").read_text())
_TODAY = date(2026, 12, 18)


def _by_name(items, name):
    return next(i for i in items if i["name"] == name)


# ── The two actors ────────────────────────────────────────────────────────────────────────

def test_the_actor_ids_are_exactly_the_actors_the_app_can_read():
    """Two tables name the same two actors — one by Apify id (to create), one by readable name
    (to recognise). Pinned against each other and against the real account, whose tasks carry
    these ids, so neither can drift to an actor the extractors were not written for."""
    assert set(at.ACTOR_IDS) == set(apify_catalog.KNOWN_ACTOR_KINDS.values())
    real = {t["actId"] for t in _FIXTURE["tasks"]}
    assert real == set(at.ACTOR_IDS.values())


# ── Cadences ──────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("cadence", at.CADENCES, ids=lambda c: c.key)
def test_every_preset_survives_a_missed_run(cadence):
    """The rule the presets exist for: the window spans two intervals, so one missed run loses
    nothing. And the multiplier the page quotes is window ÷ interval, i.e. what overlap costs."""
    assert at.covers_a_missed_run(cadence.time_range, cadence.interval_hours)
    assert cadence.multiplier == at.TIME_RANGE_HOURS[cadence.time_range] / cadence.interval_hours
    assert at.cadence_of(cadence.cron) is cadence


def test_the_backfill_window_is_never_offered():
    """`6m` is a backfill: the LinkedIn actor refuses description search with it."""
    assert "6m" not in at.TIME_RANGE_HOURS
    assert all(c.time_range != "6m" for c in at.CADENCES)


@pytest.mark.parametrize("cron,key", [
    ("6,36 */1 * * *", "30m"),     # how the real schedules are written
    ("0,30 * * * *", "30m"),       # any minute offset
    ("15 3,15 * * *", "12h"),
    ("6 */6 * * *", "6h"),
    ("6 0,6,12,18 * * *", "6h"),
    ("45 7 * * *", "24h"),
])
def test_a_cadence_is_recognised_by_shape_not_by_string(cron, key):
    assert at.cadence_of(cron).key == key


@pytest.mark.parametrize("cron", ["6 * * * *", "6,20 * * * *", "6 9 * * 1-5", "6 1-5 * * *",
                                  "6 2,9 * * *", "bogus", "", "61 * * * *"])
def test_anything_else_is_not_a_preset(cron):
    """Hourly, weekdays-only, an uneven hour list: reported, never guessed at."""
    assert at.cadence_of(cron) is None


def test_every_real_schedule_is_the_thirty_minute_preset():
    for s in _FIXTURE["schedules"]:
        assert at.cadence_of(s["cronExpression"]).key == "30m", s["name"]


# ── Creating a task ───────────────────────────────────────────────────────────────────────

def test_a_linkedin_task_asks_for_text_descriptions_and_the_new_employment_field():
    """Without descriptionType the LinkedIn actor returns no description at all, and both
    extractors read description_text. And EmploymentTypeFilter is removed on 2027-02-22."""
    inp, _opts, errors = at.coerce_task_form("linkedin", {"titleSearch": "TPM\nProgram manage:*"})
    assert errors == []
    assert inp["descriptionType"] == "text"
    assert inp["aiEmploymentTypeFilter"] == ["FULL_TIME"]
    assert "EmploymentTypeFilter" not in inp
    assert inp["titleSearch"] == ["TPM", "Program manage:*"]
    assert inp["timeRange"] == at.NEUTRAL_TASK_TIME_RANGE
    assert inp["limit"] == at.DEFAULT_LIMIT


def test_linkedin_only_fields_never_reach_a_career_site_task():
    inp, _o, errors = at.coerce_task_form("careersite", {
        "titleSearch": "Linux:*", "seniorityFilter": ["Director"], "excludeATSDuplicate": True})
    assert errors == []
    assert "seniorityFilter" not in inp and "excludeATSDuplicate" not in inp


def test_list_boxes_drop_blank_lines_and_repeats():
    inp, _o, _e = at.coerce_task_form("careersite", {
        "titleSearch": "  Linux:*\n\nUNIX:*\nLinux:*\n  "})
    assert inp["titleSearch"] == ["Linux:*", "UNIX:*"]


@pytest.mark.parametrize("form,needle", [
    ({}, "needs at least one entry"),
    ({"titleSearch": "x", "limit": "9"}, "between 10 and 5000"),
    ({"titleSearch": "x", "limit": "lots"}, "whole number"),
    ({"titleSearch": "x", "aiEmploymentTypeFilter": ["FULLTIME"]}, "isn't an option"),
    ({"titleSearch": "x", "maxTotalChargeUsd": "-2"}, "spend cap"),
])
def test_a_bad_form_is_refused_with_a_reason(form, needle):
    _i, _o, errors = at.coerce_task_form("linkedin", form)
    assert any(needle in e for e in errors), errors


def test_the_spend_cap_becomes_a_run_option():
    _i, opts, errors = at.coerce_task_form("linkedin", {"titleSearch": "x",
                                                        "maxTotalChargeUsd": "5"})
    assert errors == [] and opts == {"maxTotalChargeUsd": 5.0}
    assert at.task_payload("linkedin", "t", {}, opts)["options"] == opts
    assert "options" not in at.task_payload("linkedin", "t", {}, {})


# ── Regions and the schedule ──────────────────────────────────────────────────────────────

def test_each_region_becomes_one_action_carrying_the_cadences_window_and_its_label():
    """The scheme's central placement: timeRange on the ACTION, beside the cadence."""
    regions, errors = at.coerce_regions([
        {"label": "dc", "locations": "Virginia, United States",
         "exclusions": "West Virginia, United States"},
        {"label": "remote", "locations": "United States",
         "arrangements": ["Remote OK", "Remote Solely"]},
    ])
    assert errors == []
    daily = at.CADENCE_BY_KEY["24h"]
    payload = at.schedule_payload("s", daily, "task-1", regions)
    assert payload["cronExpression"] == daily.cron and payload["isExclusive"] is True
    assert [a["input"] for a in payload["actions"]] == [
        {"timeRange": "7d", "locationSearch": ["Virginia, United States"],
         "locationExclusionSearch": ["West Virginia, United States"], "_jobsearch_label": "dc"},
        {"timeRange": "7d", "locationSearch": ["United States"],
         "aiWorkArrangementFilter": ["Remote OK", "Remote Solely"],
         "_jobsearch_label": "remote"},
    ]
    assert all(a["type"] == "RUN_ACTOR_TASK" and a["actorTaskId"] == "task-1"
               for a in payload["actions"])


@pytest.mark.parametrize("rows,needle", [
    ([], "at least one region"),
    ([{"label": "", "locations": "Ohio, United States"}], "needs a short label"),
    ([{"label": "dc", "locations": "a"}, {"label": "DC", "locations": "b"}], "labelled"),
    ([{"label": "a"}, {"label": "b"}], "same jobs"),
    ([{"label": "a", "arrangements": ["Remote"]}], "isn't a work arrangement"),
])
def test_bad_regions_are_refused(rows, needle):
    _r, errors = at.coerce_regions(rows)
    assert any(needle in e for e in errors), errors


def test_one_region_with_no_location_means_everywhere():
    regions, errors = at.coerce_regions([{"label": "all"}])
    assert errors == []
    assert at.action_input(at.CADENCES[0], regions[0]) == {"timeRange": "1h",
                                                           "_jobsearch_label": "all"}


def test_the_ceiling_is_a_job_count():
    assert at.daily_ceiling(500, at.CADENCE_BY_KEY["30m"], 3) == 500 * 48 * 3


@pytest.mark.parametrize("name,ok", [("tpm-usa", True), ("TPM", False), ("a", False),
                                     ("-x", False), ("has space", False), ("x" * 64, False)])
def test_names_are_conservative(name, ok):
    assert (at.validate_name(name, [], "task") is None) == ok


def test_a_taken_name_is_refused_whatever_its_case():
    assert "already has" in at.validate_name("tpm", ["TPM"], "task")


# ── Recognising the real account ──────────────────────────────────────────────────────────

def _tasks_by_id():
    return {t["id"]: t for t in _FIXTURE["tasks"]}


def _runs(task_id):
    return [s for s in _FIXTURE["schedules"]
            if any(a.get("actorTaskId") == task_id for a in s["actions"])]


def test_the_real_linkedin_tasks_report_the_deprecated_field_with_its_date():
    for task in _FIXTURE["tasks"]:
        if at.kind_of_task(task) != "linkedin":
            continue
        found = {f.code: f for f in at.assess_task(task, _runs(task["id"]), today=_TODAY).findings}
        dep = found["deprecated:EmploymentTypeFilter"]
        assert dep.fixable and dep.changes_behaviour
        assert "22 February 2027" in dep.sentence and "9 weeks" in dep.sentence
        assert dep.patch == {"EmploymentTypeFilter": at.REMOVE,
                             "aiEmploymentTypeFilter": task["input"]["EmploymentTypeFilter"]}


def test_the_real_career_site_tasks_report_their_aliases_as_harmless_renames():
    for task in _FIXTURE["tasks"]:
        if at.kind_of_task(task) != "careersite":
            continue
        found = {f.code: f for f in at.assess_task(task, _runs(task["id"]), today=_TODAY).findings}
        for old in ("includeLinkedIn", "aiHasSalary"):
            if old in task["input"]:
                assert found[f"deprecated:{old}"].fixable
                assert not found[f"deprecated:{old}"].changes_behaviour


def test_a_rename_never_overwrites_a_value_the_new_field_already_has():
    """Both present: the old one is simply dropped. Copying it over would replace a deliberate
    newer setting with a stale one."""
    task = {"actId": at.ACTOR_IDS["careersite"],
            "input": {"aiHasSalary": True, "hasSalary": False}}
    patch = at.assess_task(task, [{}], today=_TODAY).findings[0].patch
    assert patch == {"aiHasSalary": at.REMOVE}


def test_every_real_schedule_gets_the_window_fix_and_it_changes_nothing_they_fetch():
    """The author's schedules take `1h` from the task. The scheme moves it onto each region —
    from the cadence, which on a 30-minute schedule is the same `1h`, so it is a pure
    re-placement and says so."""
    tasks = _tasks_by_id()
    for s in _FIXTURE["schedules"]:
        found = {f.code: f for f in at.assess_schedule(s, tasks, []).findings}
        window = found["window"]
        assert not window.changes_behaviour, s["name"]
        assert "nothing fetched changes" in window.sentence
        assert set(window.patch) == {a["id"] for a in s["actions"]
                                     if "timeRange" not in (a.get("input") or {})}
        assert all(v == {"timeRange": "1h"} for v in window.patch.values())


def test_a_region_window_wider_than_the_cadence_needs_is_its_own_finding():
    """Found on the real account: GA and TX carry `24h` on a 30-minute schedule, so each job
    can be billed ~48x. Reported with the multiplier, and kept OUT of the placement fix, which
    must stay behaviour-neutral — narrowing is a change to what is fetched."""
    tasks = _tasks_by_id()
    s = _by_name(_FIXTURE["schedules"], "job-search-schedule-linux-usa-cs")
    found = {f.code: f for f in at.assess_schedule(s, tasks, []).findings}
    wide = found["wide-window"]
    assert wide.changes_behaviour and "~48× per job" in wide.sentence
    assert wide.patch == {"sched-linux-usa-cs-a4": {"timeRange": "1h"},
                          "sched-linux-usa-cs-a5": {"timeRange": "1h"}}
    assert not set(wide.patch) & set(found["window"].patch)


def test_the_window_fix_comes_from_the_cadence_never_from_the_task():
    """A task's 1h on a DAILY schedule is the gap the fix exists to close; copying the task's
    value would 'fix' it into the same gap."""
    task = {"id": "t", "actId": at.ACTOR_IDS["linkedin"], "input": {"timeRange": "1h"}}
    sched = {"name": "s", "cronExpression": "6 6 * * *",
             "actions": [{"id": "a", "type": "RUN_ACTOR_TASK", "actorTaskId": "t",
                          "input": {"_jobsearch_label": "dc"}}]}
    window = next(f for f in at.assess_schedule(sched, {"t": task}, []).findings
                  if f.code == "window")
    assert window.patch == {"a": {"timeRange": "7d"}}
    assert window.changes_behaviour and "dc (1h → 7d)" in window.sentence


def test_a_region_already_on_the_cadences_window_is_left_alone():
    sched = {"name": "s", "cronExpression": "6,36 * * * *",
             "actions": [{"id": "a", "type": "RUN_ACTOR_TASK", "actorTaskId": "t",
                          "input": {"timeRange": "1h", "_jobsearch_label": "x"}}]}
    codes = {f.code for f in at.assess_schedule(sched, {"t": {"input": {}}}, []).findings}
    assert not codes & {"window", "wide-window"}


def test_the_real_disabled_schedules_are_information_not_problems():
    tasks = _tasks_by_id()
    for name in ("job-search-schedule-tpm-usa", "job-search-schedule-linux-usa"):
        found = {f.code: f for f in at.assess_schedule(_by_name(_FIXTURE["schedules"], name),
                                                       tasks, []).findings}
        assert found["disabled"].level == "info" and not found["disabled"].fixable


def test_an_unrecognised_cadence_is_reported_and_never_fixed():
    sched = {"name": "s", "cronExpression": "6 9 * * 1-5", "actions": []}
    found = {f.code: f for f in at.assess_schedule(sched, {}, []).findings}
    assert found["cadence"].level == "warn" and not found["cadence"].fixable


def test_an_unknown_actor_is_outside_the_scheme_with_nothing_to_fix():
    a = at.assess_task({"actId": "someone-else", "input": {"EmploymentTypeFilter": []}}, [],
                       today=_TODAY)
    assert [f.code for f in a.findings] == ["unknown-actor"] and not a.fixable


def test_a_missing_label_matters_only_when_a_feed_reads_it():
    sched = {"name": "s", "cronExpression": "6,36 * * * *",
             "actions": [{"id": "a", "type": "RUN_ACTOR_TASK", "actorTaskId": "t",
                          "input": {"timeRange": "1h"}}]}
    tasks = {"t": {"input": {}}}
    reads = [{"name": "x", "schedule_name": ["s"], "label_from_input": "_jobsearch_label"}]
    plain = [{"name": "x", "schedule_name": "s", "label": "fixed"}]
    assert "no-label" in {f.code for f in at.assess_schedule(sched, tasks, reads).findings}
    assert "no-label" not in {f.code for f in at.assess_schedule(sched, tasks, plain).findings}
    assert "unread" in {f.code for f in at.assess_schedule(sched, tasks, []).findings}


def test_an_action_running_a_deleted_task_is_reported():
    sched = {"name": "s", "cronExpression": "6,36 * * * *",
             "actions": [{"id": "a", "type": "RUN_ACTOR_TASK", "actorTaskId": "gone"}]}
    assert "missing-task" in {f.code for f in at.assess_schedule(sched, {}, []).findings}


# ── Applying a fix ────────────────────────────────────────────────────────────────────────

def test_a_task_patch_touches_only_its_own_keys():
    inp = {"EmploymentTypeFilter": ["FULL_TIME"], "titleSearch": ["TPM"], "unknownKey": 1}
    out = at.patched_task_input(inp, {"EmploymentTypeFilter": at.REMOVE,
                                      "aiEmploymentTypeFilter": ["FULL_TIME"]})
    assert out == {"titleSearch": ["TPM"], "unknownKey": 1,
                   "aiEmploymentTypeFilter": ["FULL_TIME"]}
    assert inp["EmploymentTypeFilter"] == ["FULL_TIME"], "the original was mutated"


def test_a_schedule_patch_keeps_every_action_and_every_key_it_does_not_know():
    """The write REPLACES the actions array, so an action dropped here is a region deleted on
    the account. Ids, runOptions and unknown input keys all survive."""
    sched = _by_name(_FIXTURE["schedules"], "job-search-schedule-tpm-europe")
    actions = [dict(a, runOptions={"memoryMbytes": 256}) for a in sched["actions"]]
    window = next(f for f in at.assess_schedule(sched, _tasks_by_id(), []).findings
                  if f.code == "window")
    out = at.patched_actions(actions, window.patch)
    assert [a["id"] for a in out] == [a["id"] for a in actions]
    for before, after in zip(actions, out):
        assert after["runOptions"] == {"memoryMbytes": 256}
        assert after["input"] == {**before["input"], "timeRange": "1h"}
    assert "timeRange" not in actions[0]["input"], "the original was mutated"

"""The scheduler's pure half: which schedules matter, and when the next ingest is due.

Runs against `fixtures/apify_account.json` (a real account, de-identified): four tasks, seven
schedules, two of them disabled, all on the every-30-minutes cron `6,36 */1 * * *` in UTC.
"""
import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import apify_catalog
import scheduler
from scheduler import Due, Watched, Watchlist, next_due, watched_schedules

UTC = timezone.utc
_ACCOUNT = json.loads((Path(__file__).parent / "fixtures" / "apify_account.json").read_text())
SETTLE = timedelta(minutes=10)
FALLBACK = timedelta(minutes=60)


def details(mutate=None):
    acct = copy.deepcopy(_ACCOUNT)
    if mutate:
        mutate(acct)
    return apify_catalog.Details(tasks={t["id"]: t for t in acct["tasks"]},
                                 schedules={s["id"]: s for s in acct["schedules"]},
                                 fetched_at=0.0)


def at(h, m=0, day=19):
    return datetime(2026, 12, day, h, m, tzinfo=UTC)


# ── which schedules matter ────────────────────────────────────────────────────────────────
def test_only_enabled_schedules_that_a_feed_reads():
    feeds = [{"name": "linkedin-tpm"}]          # task03: run by tpm-europe, tpm-usa-li (+ disabled tpm-usa)
    w = watched_schedules(details(), feeds)
    assert [s.name for s in w.schedules] == ["job-search-schedule-tpm-europe",
                                             "job-search-schedule-tpm-usa-li"]
    assert w.unreadable == []


def test_a_feeds_schedule_scope_narrows_what_it_watches():
    feeds = [{"name": "linkedin-tpm", "schedule_name": ["job-search-schedule-tpm-usa-li"]}]
    assert [s.name for s in watched_schedules(details(), feeds).schedules] == [
        "job-search-schedule-tpm-usa-li"]


def test_a_username_prefixed_feed_name_matches_the_bare_task():
    feeds = [{"name": "someone~linkedin-tpm", "schedule_name": "job-search-schedule-tpm-usa-li"}]
    assert len(watched_schedules(details(), feeds).schedules) == 1


def test_no_feeds_means_nothing_is_watched():
    assert watched_schedules(details(), []).schedules == []


def test_an_unreadable_cron_is_reported_not_guessed():
    def odd(acct):
        acct["schedules"][2]["cronExpression"] = "0 9 * * MON"     # linux-usa-li
    w = watched_schedules(details(odd), [{"name": "linkedin-linux-sysadmin"}])
    assert w.unreadable == ["job-search-schedule-linux-usa-li"]
    assert w.schedules == []


# ── when is the next ingest due ───────────────────────────────────────────────────────────
def test_due_is_the_fire_time_plus_settle():
    w = Watchlist([Watched("a", "6,36 * * * *", "UTC")])
    assert next_due(w, at(10, 20), settle=SETTLE, fallback=FALLBACK) == Due(at(10, 46), ("a",))


def test_a_fire_whose_settle_has_not_elapsed_is_still_due():
    # Cursor 10:10: the 10:06 run fired before it, but its due time (10:16) is after it.
    w = Watchlist([Watched("a", "6,36 * * * *", "UTC")])
    assert next_due(w, at(10, 10), settle=SETTLE, fallback=FALLBACK).at == at(10, 16)


def test_identical_schedules_share_one_ingest():
    w = watched_schedules(details(), [{"name": "linkedin-tpm"}, {"name": "career-site-tpm"}])
    d = next_due(w, at(10, 20), settle=SETTLE, fallback=FALLBACK)
    assert d.at == at(10, 46)
    assert d.schedules == ("job-search-schedule-tpm-europe", "job-search-schedule-tpm-usa-cs",
                           "job-search-schedule-tpm-usa-li")


def test_nearby_schedules_coalesce_onto_the_later_time():
    w = Watchlist([Watched("a", "6 * * * *", "UTC"), Watched("b", "9 * * * *", "UTC"),
                   Watched("c", "40 * * * *", "UTC")])
    d = next_due(w, at(10, 0), settle=SETTLE, fallback=FALLBACK)
    assert d == Due(at(10, 19), ("a", "b"))       # 10:16 and 10:19 together; 10:50 apart


def test_no_watchlist_falls_back_to_the_interval():
    assert next_due(None, at(10), settle=SETTLE, fallback=FALLBACK) == Due(at(11), fallback=True)


def test_an_empty_watchlist_falls_back_too():
    assert next_due(Watchlist(), at(10), settle=SETTLE, fallback=FALLBACK).fallback


def test_an_unreadable_schedule_is_covered_by_the_fallback_when_that_comes_first():
    w = Watchlist([Watched("daily", "0 6 * * *", "UTC")], unreadable=["odd"])
    d = next_due(w, at(10), settle=SETTLE, fallback=FALLBACK)
    assert d == Due(at(11), fallback=True)
    # …and doesn't delay a schedule that comes sooner.
    w = Watchlist([Watched("soon", "30 10 * * *", "UTC")], unreadable=["odd"])
    assert next_due(w, at(10), settle=SETTLE, fallback=FALLBACK).at == at(10, 40)


# ── the cursor rule: catch-up, no stampede ────────────────────────────────────────────────
def test_a_cursor_long_in_the_past_yields_ONE_due_time_in_the_past():
    """Overnight sleep: the first due time after the cursor is hours ago, so the scheduler runs
    one ingest now and moves the cursor to now — the eighteen missed half-hours are one run."""
    w = Watchlist([Watched("a", "6,36 * * * *", "UTC")])
    now = at(9, 0)
    d = next_due(w, at(0, 0), settle=SETTLE, fallback=FALLBACK)
    assert d.at <= now
    assert next_due(w, now, settle=SETTLE, fallback=FALLBACK).at > now


def test_a_cursor_just_after_an_ingest_has_nothing_due():
    """A code-save restart five minutes after an ingest finds nothing to catch up."""
    w = Watchlist([Watched("a", "6,36 * * * *", "UTC")])
    assert next_due(w, at(10, 20), settle=SETTLE, fallback=FALLBACK).at > at(10, 25)


def test_the_reason_names_the_schedules_or_the_fallback():
    assert Due(at(1), ("a", "b")).reason() == "after a, b"
    assert "fallback" in Due(at(1), fallback=True).reason()

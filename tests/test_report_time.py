"""Tests for the weekly report's pure helpers: the UTC-vs-local week bucketing that's
easy to get subtly wrong, the default-week anchor, the range label, and the filter param.
The view-level behavior those feed lives in test_report_weekly_view.py."""
from datetime import datetime, timedelta, timezone

import pytest

import app


def test_parse_utc_handles_both_stored_formats():
    # CURRENT_TIMESTAMP / first_seen form (space, no zone) is treated as UTC...
    a = app._parse_utc("2026-06-26 03:13:19")
    assert a == datetime(2026, 6, 26, 3, 13, 19, tzinfo=timezone.utc)
    # ...and the ISO 'Z' history form.
    b = app._parse_utc("2026-06-22T12:16:20Z")
    assert b == datetime(2026, 6, 22, 12, 16, 20, tzinfo=timezone.utc)


def test_parse_utc_bad_input():
    assert app._parse_utc("") is None
    assert app._parse_utc(None) is None
    assert app._parse_utc("not a date") is None


@pytest.mark.parametrize("anchor,exp_start,exp_end", [
    (datetime(2026, 6, 24), datetime(2026, 6, 21), datetime(2026, 6, 28)),  # Wed
    (datetime(2026, 6, 21), datetime(2026, 6, 21), datetime(2026, 6, 28)),  # the Sunday itself
    (datetime(2026, 6, 27), datetime(2026, 6, 21), datetime(2026, 6, 28)),  # the Saturday
])
def test_week_bounds_sun_to_sat(anchor, exp_start, exp_end):
    start, end = app._week_bounds(anchor)
    assert start == exp_start and end == exp_end


def test_local_bucketing_across_utc_midnight(eastern_tz):
    # A rejection stamped 2026-06-24T03:16:59Z is 11:16 PM EDT on the 23rd — it must
    # bucket into the Jun 21–27 (local) week, not the following one.
    dt = app._parse_utc("2026-06-24T03:16:59Z")
    local = app._local_naive(dt)
    assert local == datetime(2026, 6, 23, 23, 16, 59)
    start, end = app._week_bounds(datetime(2026, 6, 24))
    assert start <= local < end


# --- The report's default week: the PRIOR complete week -------------------------------

@pytest.mark.parametrize("today", [
    datetime(2026, 11, 29),   # Sunday — the current week's own first day
    datetime(2026, 11, 30),   # Monday
    datetime(2026, 12,  2),   # Wednesday
    datetime(2026, 12,  5),   # Saturday — the current week's last day
])
def test_default_anchor_lands_in_the_prior_complete_week(today):
    """Whatever day it is, opening the report must land on the last *finished* week.

    The failure this guards against is off-by-one at the week edges: on Sunday the
    current week is one day old, and an anchor that drifted into it would show a
    one-day report; on Saturday it must still be the week before, not the nearly
    complete current one."""
    this_start, this_end = app._week_bounds(today)
    start, end = app._week_bounds(app._default_report_anchor(today))
    assert end == this_start                  # immediately precedes the current week
    assert (end - start).days == 7            # and is a whole week
    assert not (start <= today < end)         # today is never inside it


def test_default_anchor_is_a_complete_week_for_every_weekday():
    """Sweep a whole week so no single weekday can be the one that slips."""
    for offset in range(7):
        today = datetime(2026, 11, 29) + timedelta(days=offset)
        start, end = app._week_bounds(app._default_report_anchor(today))
        assert end == app._week_bounds(today)[0], f"failed for {today:%a %Y-%m-%d}"


# --- The week shown as an explicit range ----------------------------------------------

def test_week_range_is_numeric_and_inclusive_of_the_last_day():
    """A bare start date couldn't say which end of the week it was; the picker now
    shows both. The end bound is EXCLUSIVE, so the label must name end-1 — printing
    the raw `end` would advertise a Sunday the report doesn't cover."""
    start, end = app._week_bounds(datetime(2026, 11, 25))
    assert app._week_range_numeric(start, end) == "11/22/2026 – 11/28/2026"


def test_week_range_has_no_zero_padding():
    start, end = app._week_bounds(datetime(2026, 1, 7))
    assert app._week_range_numeric(start, end) == "1/4/2026 – 1/10/2026"


# --- The activity filter --------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("1", True), ("true", True), ("on", True), ("yes", True), ("ON", True), (" 1 ", True),
    (None, False), ("", False), ("0", False), ("no", False), ("off", False),
])
def test_wants_all_activity(raw, expected):
    """A GET checkbox omits its param when unchecked, so absence must mean
    applications-only — the default. The other spellings are for hand-typed URLs."""
    assert app._wants_all_activity(raw) is expected

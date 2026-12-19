"""cronexpr: when does an Apify schedule next fire? Pure, so every rule is pinned directly."""
from datetime import datetime, timedelta, timezone

import pytest

import apify_tasks
import cronexpr
from cronexpr import CronError, next_fire

UTC = timezone.utc


def at(*a, tz=UTC):
    return datetime(*a, tzinfo=tz)


# ── the presets the Apify tab creates, and the author's own cron ───────────────────────────
@pytest.mark.parametrize("cadence", apify_tasks.CADENCES, ids=lambda c: c.key)
def test_every_preset_parses_and_fires_within_a_day(cadence):
    t = next_fire(cadence.cron, "UTC", at(2026, 12, 19, 12, 0))
    assert at(2026, 12, 19, 12, 0) < t <= at(2026, 12, 20, 12, 0)


def test_the_every_30_minutes_shape_fires_on_its_two_minutes():
    # `*/1` in the hour field is the same thing as `*` — the author's schedules spell it so.
    for expr in ("6,36 */1 * * *", "6,36 * * * *"):
        assert next_fire(expr, "UTC", at(2026, 12, 19, 10, 6)) == at(2026, 12, 19, 10, 36)
        assert next_fire(expr, "UTC", at(2026, 12, 19, 10, 36)) == at(2026, 12, 19, 11, 6)


def test_strictly_after():
    """A time exactly on a fire is not 'next' — or the scheduler re-fires the one it just ran."""
    assert next_fire("0 * * * *", "UTC", at(2026, 1, 1, 5, 0)) == at(2026, 1, 1, 6, 0)


# ── grammar ───────────────────────────────────────────────────────────────────────────────
def test_steps_ranges_and_lists():
    c = cronexpr.parse("*/15 9-17/4 1,15 * *")
    assert c.minutes == {0, 15, 30, 45}
    assert c.hours == {9, 13, 17}
    assert c.days == {1, 15}


def test_a_start_with_a_step_runs_to_the_end_of_the_range():
    assert cronexpr.parse("5/20 * * * *").minutes == {5, 25, 45}


def test_sunday_is_both_0_and_7():
    assert cronexpr.parse("0 0 * * 7").weekdays == {0}
    # 2026-12-20 is a Sunday.
    assert next_fire("0 9 * * 7", "UTC", at(2026, 12, 19)) == at(2026, 12, 20, 9, 0)


def test_macros():
    assert next_fire("@daily", "UTC", at(2026, 3, 1, 1)) == at(2026, 3, 2, 0, 0)
    assert next_fire("@hourly", "UTC", at(2026, 3, 1, 1, 30)) == at(2026, 3, 1, 2, 0)


@pytest.mark.parametrize("bad", [
    "", "* * * *", "* * * * * *", "60 * * * *", "* 24 * * *", "* * 0 * *",
    "* * * 13 *", "*/0 * * * *", "5-1 * * * *", "0 0 * JAN *", "0 0 * * MON",
    "0 0 L * *", "0 0 * * 1#2", ",5 * * * *",
])
def test_anything_outside_the_grammar_is_refused_not_guessed(bad):
    with pytest.raises(CronError):
        cronexpr.parse(bad)


def test_an_unknown_timezone_is_refused():
    with pytest.raises(CronError):
        next_fire("0 * * * *", "Mars/Olympus_Mons", at(2026, 1, 1))


def test_a_naive_instant_is_a_programming_error():
    with pytest.raises(ValueError):
        next_fire("0 * * * *", "UTC", datetime(2026, 1, 1))


# ── calendar edges ────────────────────────────────────────────────────────────────────────
def test_month_and_year_rollover():
    assert next_fire("0 0 1 * *", "UTC", at(2026, 12, 15)) == at(2027, 1, 1, 0, 0)


def test_the_31st_skips_short_months():
    assert next_fire("0 0 31 * *", "UTC", at(2027, 1, 31, 1)) == at(2027, 3, 31, 0, 0)


def test_feb_29_waits_for_a_leap_year():
    assert next_fire("0 0 29 2 *", "UTC", at(2026, 3, 1)) == at(2028, 2, 29, 0, 0)


def test_a_date_that_never_exists_raises():
    with pytest.raises(CronError, match="never fires"):
        next_fire("0 0 30 2 *", "UTC", at(2026, 1, 1))


def test_day_of_month_and_day_of_week_are_ORed_when_both_are_set():
    # The 1st OR any Monday. 2026-12-19 is a Saturday: Monday the 21st comes before Jan 1.
    assert next_fire("0 9 1 * 1", "UTC", at(2026, 12, 19)) == at(2026, 12, 21, 9, 0)
    # Only the restricted one counts when the other is `*`.
    assert next_fire("0 9 * * 1", "UTC", at(2026, 12, 19)) == at(2026, 12, 21, 9, 0)
    assert next_fire("0 9 1 * *", "UTC", at(2026, 12, 19)) == at(2027, 1, 1, 9, 0)


# ── timezones and DST ─────────────────────────────────────────────────────────────────────
def test_wall_clock_in_the_schedules_timezone():
    # 09:00 New York in December is 14:00 UTC.
    assert next_fire("0 9 * * *", "America/New_York", at(2026, 12, 19, 0)) == at(2026, 12, 19, 14, 0)


def test_a_time_skipped_by_spring_forward_does_not_fire_that_day():
    # 2027-03-14: New York jumps 02:00 → 03:00, so 02:30 does not exist that day.
    t = next_fire("30 2 * * *", "America/New_York", at(2027, 3, 14, 0, tz=UTC))
    assert t == at(2027, 3, 15, 6, 30)            # the 15th, 02:30 EDT


def test_a_time_repeated_by_fall_back_fires_once():
    # 2027-11-07: New York repeats 01:00-02:00. 01:30 fires at its FIRST occurrence (EDT,
    # 05:30 UTC) and not again an hour later (EST, 06:30 UTC).
    first = next_fire("30 1 * * *", "America/New_York", at(2027, 11, 7, 0, tz=UTC))
    assert first == at(2027, 11, 7, 5, 30)
    assert next_fire("30 1 * * *", "America/New_York", first) == at(2027, 11, 8, 6, 30)


def test_every_half_hour_across_fall_back_never_goes_backwards():
    t = at(2027, 11, 7, 4, 0)
    seen = []
    for _ in range(8):
        t = next_fire("6,36 * * * *", "America/New_York", t)
        seen.append(t)
    assert seen == sorted(seen) and len(set(seen)) == len(seen)
    # The repeated hour fires once (the rule above), so ONE gap is 90 minutes, never more:
    # a schedule in a DST zone ingests late once a year rather than twice in the same hour.
    gaps = [b - a for a, b in zip(seen, seen[1:])]
    assert gaps.count(timedelta(minutes=90)) == 1
    assert all(g == timedelta(minutes=30) for g in gaps if g != timedelta(minutes=90))

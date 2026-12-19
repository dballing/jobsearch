#!/usr/bin/env python3
# requires Python 3.11+
"""When does a cron expression next fire? Pure: no I/O, no clock of its own.

The in-app scheduler times each ingest from the Apify schedules that feed it, and Apify gives a
schedule as a five-field cron plus an IANA timezone. This answers the one question the
scheduler asks of one: the first fire time strictly after a given instant.

Written here rather than adding `croniter` because the grammar Apify accepts is the plain one
(`*`, numbers, `a-b`, `*/n`, `a-b/n`, comma lists, and the `@daily` family), it fits in a page,
and every rule can be pinned by a test. Anything outside that grammar RAISES `CronError` rather
than being approximated: a schedule we cannot read is reported on the Runs page and covered by
the fallback interval, which is honest, where a guessed fire time is a silent missed ingest.

Two cron rules that are easy to get wrong, both deliberate here:

* **Day-of-month and day-of-week are OR'd when BOTH are restricted** (`0 9 1 * 1` = the 1st of
  the month AND every Monday), and only the restricted one counts when the other is `*`. That
  is Vixie cron's behaviour, which is what everyone (Apify included) means by cron.
* **Times are wall-clock in the schedule's timezone.** A time skipped by a DST spring-forward
  does not fire that day; a time repeated by a fall-back fires once, at its first occurrence.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class CronError(ValueError):
    """An expression (or timezone) this module will not interpret."""


_MACROS = {
    "@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *", "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0", "@daily": "0 0 * * *", "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}
# (name, low, high) per field, in cron's order.
_FIELDS = (("minute", 0, 59), ("hour", 0, 23), ("day of month", 1, 31),
           ("month", 1, 12), ("day of week", 0, 7))
# How far ahead to look before concluding an expression never fires (`0 0 30 2 *`). Four
# years and a day covers every leap-year-only date.
_HORIZON_DAYS = 366 * 4 + 1


@dataclass(frozen=True)
class Cron:
    minutes: frozenset
    hours: frozenset
    days: frozenset
    months: frozenset
    weekdays: frozenset          # 0 = Sunday … 6 = Saturday (7 is folded onto 0)
    dom_restricted: bool
    dow_restricted: bool

    def day_matches(self, d: date) -> bool:
        if d.month not in self.months:
            return False
        dom = d.day in self.days
        dow = (d.isoweekday() % 7) in self.weekdays
        if self.dom_restricted and self.dow_restricted:
            return dom or dow
        if self.dom_restricted:
            return dom
        if self.dow_restricted:
            return dow
        return True


def _parse_field(text: str, name: str, low: int, high: int) -> tuple[frozenset, bool]:
    """One field → (the values it allows, whether it restricts anything)."""
    out: set[int] = set()
    for part in text.split(","):
        if not part:
            raise CronError(f"empty item in the {name} field")
        base, _, step_s = part.partition("/")
        step = 1
        if step_s:
            if not step_s.isdigit() or int(step_s) == 0:
                raise CronError(f"bad step {step_s!r} in the {name} field")
            step = int(step_s)
        if base == "*":
            a, b = low, high
        elif "-" in base:
            a_s, _, b_s = base.partition("-")
            if not (a_s.isdigit() and b_s.isdigit()):
                raise CronError(f"bad range {base!r} in the {name} field")
            a, b = int(a_s), int(b_s)
        elif base.isdigit():
            a = int(base)
            # `5/15` means "from 5, every 15, to the end", as in Vixie cron.
            b = high if step_s else a
        else:
            raise CronError(f"{base!r} is not something this reads in the {name} field "
                            f"(names like MON or JAN, and L/W/#, are not supported)")
        if not (low <= a <= high and low <= b <= high) or a > b:
            raise CronError(f"{base!r} is out of range for the {name} field ({low}-{high})")
        out.update(range(a, b + 1, step))
    restricted = text != "*"
    return frozenset(out), restricted


def parse(expr: str) -> Cron:
    """Parse a five-field expression (or an `@daily`-style macro). Raises CronError."""
    text = " ".join((expr or "").split())
    text = _MACROS.get(text.lower(), text)
    parts = text.split(" ")
    if len(parts) != 5:
        raise CronError(f"expected five fields, got {len(parts)}: {expr!r}")
    values = [_parse_field(p, *f) for p, f in zip(parts, _FIELDS)]
    weekdays = frozenset(0 if d == 7 else d for d in values[4][0])
    return Cron(minutes=values[0][0], hours=values[1][0], days=values[2][0],
                months=values[3][0], weekdays=weekdays,
                dom_restricted=values[2][1], dow_restricted=values[4][1])


def zone(tz: str | None):
    if not tz or tz.upper() == "UTC":
        return timezone.utc
    try:
        return ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise CronError(f"unknown timezone {tz!r}") from exc


def next_fire(expr: str, tz: str | None, after: datetime) -> datetime:
    """The first fire time strictly AFTER `after` (an aware datetime), returned in UTC.

    Walks day by day in the schedule's own timezone and, on a matching day, through the
    allowed hours and minutes in order, so the cost is per matching day, not per minute.
    """
    if after.tzinfo is None:
        raise ValueError("after must be timezone-aware")
    cron = parse(expr)
    tzinfo = zone(tz)
    local_after = after.astimezone(tzinfo)
    after_utc = after.astimezone(timezone.utc)
    day = local_after.date()
    for _ in range(_HORIZON_DAYS):
        if cron.day_matches(day):
            for h in sorted(cron.hours):
                for m in sorted(cron.minutes):
                    wall = datetime.combine(day, time(h, m), tzinfo=tzinfo)
                    # A wall time that does not exist (inside a spring-forward gap) comes back
                    # from a round-trip through UTC as a DIFFERENT wall time: skip it.
                    if wall.astimezone(timezone.utc).astimezone(tzinfo).replace(tzinfo=None) \
                            != wall.replace(tzinfo=None):
                        continue
                    # Compared in UTC, never wall-to-wall: two datetimes sharing one tzinfo
                    # compare by wall clock ALONE (Python ignores the offset), which is wrong
                    # inside the hour a fall-back repeats.
                    fire = wall.astimezone(timezone.utc)
                    if fire > after_utc:
                        return fire
        day += timedelta(days=1)
    raise CronError(f"{expr!r} never fires (checked four years ahead)")


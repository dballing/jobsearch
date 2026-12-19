#!/usr/bin/env python3
# requires Python 3.11+
"""The in-app scheduler: when to ingest, derived from the Apify schedules that feed it.

This module's top half is PURE (no I/O, no clock, no Flask) and answers one question: given
the account's schedules, the configured feeds and a CURSOR, when is the next ingest due, and
why? The thread that acts on the answer lives further down.

**The cursor is the whole state machine.** It is the instant up to which every due time counts
as handled:

* it starts at the last time an ingest finished (whoever ran it: this app, cron, a hand-run
  `./ingest.sh`), so a laptop that slept overnight finds due times before "now" and runs ONE
  catch-up ingest, while a code-save restart five minutes after an ingest finds none;
* every ingest that LAUNCHES moves it to its own start time, because an ingest fetches every
  run that has finished by then, so it covers every due time at or before its start;
* a due time that arrives while another run holds the slot is therefore NOT covered (it is
  after the cursor) and runs once the slot frees, exactly once;
* a pause is resumed with the cursor where it was, so everything missed while paused collapses
  into the same single catch-up, never a stampede.

One rule, so catch-up, coalescing, deferral and resume cannot disagree with each other.

**A due time is a schedule's fire time plus `settle`.** Ingest only takes runs Apify reports
SUCCEEDED, so an ingest that fires before a run has finished simply misses it and the next
cycle collects it. Settle only has to be long enough that it usually doesn't, which is why
it is a setting and not a poll of the run's status.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

import cronexpr


# Due times this close together share one ingest: two schedules on :06 and :08 would
# otherwise run two ingests two minutes apart, the second finding (almost) nothing.
COALESCE = timedelta(minutes=5)


@dataclass(frozen=True)
class Watched:
    """A schedule whose runs some configured feed reads."""
    name: str
    cron: str
    timezone: str | None


@dataclass(frozen=True)
class Due:
    """The next ingest: when, and which schedules (or the fallback interval) put it there."""
    at: datetime
    schedules: tuple[str, ...] = ()
    fallback: bool = False

    def reason(self) -> str:
        if self.schedules:
            return "after " + ", ".join(self.schedules)
        return "the fallback interval (the Apify schedules could not be read)"


@dataclass
class Watchlist:
    schedules: list[Watched] = field(default_factory=list)
    # Schedules that matter but whose cron this module refuses: shown on the Runs page and
    # covered by the fallback interval rather than guessed at.
    unreadable: list[str] = field(default_factory=list)


def _short(name: str) -> str:
    """A feed may name its task `username~task`; the account's records carry the bare name."""
    return name.split("~", 1)[-1]


def _scope(feed: dict) -> list[str]:
    raw = feed.get("schedule_name")
    if isinstance(raw, list):
        return [str(r) for r in raw if r]
    return [str(raw)] if raw else []


def watched_schedules(details, feeds: list[dict]) -> Watchlist:
    """Enabled schedules that run a task some feed reads, honouring each feed's schedule scope.

    `details` is `apify_catalog.Details` (records keyed by id, as Apify returns them); `feeds`
    is every search's `[[tasks]]` entries as plain dicts — `app._apify_feeds`, the join the
    Apify tab already draws. A schedule nothing reads is ignored: ingesting after it would
    fetch nothing, and a disabled one never fires.
    """
    task_names = {tid: str(t.get("name") or "") for tid, t in (details.tasks or {}).items()}
    by_task: dict[str, list[dict]] = {}
    for f in feeds:
        by_task.setdefault(_short(str(f.get("name") or "")), []).append(f)
    out = Watchlist()
    for sched in (details.schedules or {}).values():
        if not sched.get("isEnabled"):
            continue
        name = str(sched.get("name") or sched.get("id") or "")
        read = False
        for action in sched.get("actions") or []:
            for f in by_task.get(task_names.get(action.get("actorTaskId"), ""), []):
                scope = _scope(f)
                if not scope or name in scope:
                    read = True
        if not read:
            continue
        cron = str(sched.get("cronExpression") or "")
        tz = sched.get("timezone")
        try:
            cronexpr.parse(cron)
            if tz and tz.upper() != "UTC":
                cronexpr.zone(tz)
        except cronexpr.CronError:
            out.unreadable.append(name)
            continue
        out.schedules.append(Watched(name, cron, tz))
    out.schedules.sort(key=lambda w: w.name)
    return out


def next_due(watch: "Watchlist | None", cursor: datetime, *, settle: timedelta,
             fallback: timedelta) -> Due:
    """The first ingest due strictly after `cursor`.

    `watch` None means the schedules could not be read at all (no token, Apify down, nothing
    cached): the fallback interval is the whole answer. With a watchlist, the earliest
    schedule-derived time wins, and any others within COALESCE of it ride along — the launch
    is then the LAST of the group, so the one ingest is late enough for all of them. An
    unreadable schedule adds the fallback as a candidate, so it is covered without being
    guessed. A watchlist with nothing in it (no enabled schedule feeds anything) also falls
    back, because "never" is not an interval anyone chose.
    """
    if watch is None or not (watch.schedules or watch.unreadable):
        return Due(cursor + fallback, fallback=True)
    candidates: list[tuple[datetime, str]] = []
    for w in watch.schedules:
        # A fire F gives a due time F + settle > cursor, i.e. F > cursor - settle.
        fire = cronexpr.next_fire(w.cron, w.timezone, cursor - settle)
        candidates.append((fire + settle, w.name))
    candidates.sort()
    if watch.unreadable and (not candidates or cursor + fallback < candidates[0][0]):
        return Due(cursor + fallback, fallback=True)
    first = candidates[0][0]
    group = [(t, n) for t, n in candidates if t - first <= COALESCE]
    return Due(max(t for t, _ in group), tuple(sorted({n for _, n in group})))

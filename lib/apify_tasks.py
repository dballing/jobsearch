"""The standard way to configure an Apify task and schedule for this app — to CREATE one, and to
RECOGNISE (and adopt) one that already exists.

Pure: no network, no Flask, no config. `apify_write` does the requests and `app.py` the routes;
everything that decides anything is here, so it is tested offline against a real account's
de-identified JSON (`tests/fixtures/apify_account.json`).

**The scheme** is the arrangement the author's account already used by hand, written down:

* A TASK holds the search criteria every region shares — titles, exclusions, employment type,
  `limit` — and runs one of the two actors the extractors understand
  (`apify_catalog.KNOWN_ACTOR_KINDS`).
* A SCHEDULE holds the cadence, and ONE ACTION PER REGION: each runs the same task with its own
  `locationSearch` / `locationExclusionSearch` / `aiWorkArrangementFilter` and a
  `_jobsearch_label`, which the feed reads back with `label_from_input`.
* `timeRange` lives in each ACTION, beside the cadence that justifies it — not on the task. The
  window has to cover the gap between runs (twice, so one missed run loses nothing), and a task
  can be run by several schedules at different cadences, so the task is the one place a single
  value cannot be right. The task carries a neutral `24h` that only a manual run uses.

**Overlap is billed.** Both actors charge per job RETURNED, and this app de-duplicates only after
that, so a window of W run every I costs about W/I per job. That is why the presets stop at
"survives one missed run" and why there is no hourly preset: hourly pairs with `1h` (a missed run
loses an hour) or `24h` (~24x). `6m` is never offered — it is a backfill, and with it the LinkedIn
actor refuses description search and returns nothing.

Adoption is DERIVED, never stored: `assess` works out from the account as it is now how each task
and schedule differs from the scheme, so the verdict cannot disagree with the account. Each
`Finding` carries the exact patch that fixes it, or None where a fix would be a judgement call
(changing someone's cadence, inventing a label) rather than a correction.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

# ── The two actors ────────────────────────────────────────────────────────────────────────

# Apify's ids for the two public actors in `apify_catalog.KNOWN_ACTOR_KINDS`. Public actor ids
# are global — the same for every account — which is what lets a task be created against them
# from any install. Keyed by KIND because that is what the create form asks; the drift test
# holds both tables to the same two actors.
ACTOR_IDS = {
    "linkedin": "vIGxjRrHqDTPuE6M4",     # fantastic-jobs/advanced-linkedin-job-search-api
    "careersite": "s3dtSTZSZWFtAVLn5",   # fantastic-jobs/career-site-job-listing-api
}

LABEL_FIELD = "_jobsearch_label"

# ── Time windows and cadences ─────────────────────────────────────────────────────────────

# `6m` deliberately absent: see the module docstring.
TIME_RANGE_HOURS = {"1h": 1, "24h": 24, "7d": 168}
NEUTRAL_TASK_TIME_RANGE = "24h"


@dataclass(frozen=True)
class Cadence:
    key: str
    label: str
    cron: str
    interval_hours: float
    time_range: str

    @property
    def runs_per_day(self) -> float:
        return 24 / self.interval_hours

    @property
    def multiplier(self) -> float:
        """How many times each job is (at most) billed: window ÷ interval."""
        return TIME_RANGE_HOURS[self.time_range] / self.interval_hours


# Minute 6 rather than 0: the top of the hour is when everyone's schedules fire. UTC because a
# schedule that moves with daylight saving runs twice or not at all on the changeover day.
CADENCES = (
    Cadence("30m", "Every 30 minutes", "6,36 * * * *", 0.5, "1h"),
    Cadence("12h", "Twice a day", "6 6,18 * * *", 12, "24h"),
    Cadence("6h", "Every 6 hours", "6 */6 * * *", 6, "24h"),
    Cadence("24h", "Daily", "6 6 * * *", 24, "7d"),
)
CADENCE_BY_KEY = {c.key: c for c in CADENCES}


def covers_a_missed_run(time_range: str, interval_hours: float) -> bool:
    """Whether a window survives one missed run: it must span two intervals."""
    hours = TIME_RANGE_HOURS.get(time_range)
    return hours is not None and hours >= 2 * interval_hours


def _ints(field_: str) -> "list[int] | None":
    """A cron field as the values it names, for the plain forms this module recognises: `n`,
    `a,b,…`, `*/n`. None for `*` and for anything more exotic (ranges, names)."""
    if re.fullmatch(r"\d+", field_):
        return [int(field_)]
    if re.fullmatch(r"\d+(,\d+)+", field_):
        return [int(v) for v in field_.split(",")]
    return None


def _evenly(values: "list[int]", step: int, span: int) -> bool:
    values = sorted(values)
    return (len(values) * step == span and
            all(b - a == step for a, b in zip(values, values[1:])))


def cadence_of(cron: str) -> "Cadence | None":
    """The preset a cron expression IS, judged by shape rather than by string.

    `6,36 */1 * * *` (how the author's schedules are written) and `6,36 * * * *` (how this module
    writes them) are the same schedule, and so is `0,30 * * * *`; a string comparison would call
    every hand-made schedule non-standard. Anything that isn't one of the four shapes — ranges,
    weekdays, an irregular hour list — is None, and the caller reports it rather than guessing.
    """
    parts = (cron or "").split()
    if len(parts) != 5:
        return None
    minute, hour, dom, month, dow = ("*" if p == "*/1" else p for p in parts)
    if (dom, month, dow) != ("*", "*", "*"):
        return None
    minutes = _ints(minute)
    if not minutes or any(m > 59 for m in minutes):
        return None
    if hour == "*":
        if len(minutes) == 2 and _evenly(minutes, 30, 60):
            return CADENCE_BY_KEY["30m"]
        return None
    if len(minutes) != 1:
        return None
    if hour == "*/6":
        return CADENCE_BY_KEY["6h"]
    hours = _ints(hour)
    if not hours or any(h > 23 for h in hours):
        return None
    if len(hours) == 1:
        return CADENCE_BY_KEY["24h"]
    if len(hours) == 2 and _evenly(hours, 12, 24):
        return CADENCE_BY_KEY["12h"]
    if len(hours) == 4 and _evenly(hours, 6, 24):
        return CADENCE_BY_KEY["6h"]
    return None


# ── What a task asks for ──────────────────────────────────────────────────────────────────

EMPLOYMENT_TYPES = ("FULL_TIME", "PART_TIME", "CONTRACTOR", "TEMPORARY", "INTERN",
                    "VOLUNTEER", "PER_DIEM", "OTHER")
SENIORITY = ("Entry level", "Associate", "Mid-Senior level", "Director", "Executive",
             "Internship", "Not Applicable")
WORK_ARRANGEMENTS = ("On-site", "Hybrid", "Remote OK", "Remote Solely")
LIMIT_BOUNDS = (10, 5000)
DEFAULT_LIMIT = 500


@dataclass(frozen=True)
class TaskField:
    key: str                     # the actor's input field, verbatim
    label: str
    help: str
    kind: str                    # "lines" | "choices" | "bool" | "int"
    kinds: tuple = ("linkedin", "careersite")
    choices: tuple = ()
    default: object = None
    required: bool = False


TASK_FIELDS = (
    TaskField("titleSearch", "Job titles to look for",
              "One per line. End a word with :* to match its prefix — Program manage:* matches "
              "manager and management.", "lines", required=True),
    TaskField("titleExclusionSearch", "Titles to leave out", "One per line, same syntax.",
              "lines"),
    TaskField("descriptionExclusionSearch", "Words that rule a posting out",
              "Matched against the title and the description. One per line.", "lines"),
    TaskField("organizationExclusionSearch", "Employers to leave out",
              "Filtered at Apify, so you are not billed for them. One per line.", "lines"),
    TaskField("aiEmploymentTypeFilter", "Employment types",
              "Leave all unticked for any type.", "choices", choices=EMPLOYMENT_TYPES,
              default=("FULL_TIME",)),
    TaskField("seniorityFilter", "Seniority", "Leave all unticked for any level.", "choices",
              kinds=("linkedin",), choices=SENIORITY),
    TaskField("removeAgency", "Leave out recruitment agencies", "", "bool", default=False),
    TaskField("excludeATSDuplicate", "Skip LinkedIn copies of career-site postings",
              "Only exact matches; worth it when a search reads both kinds.", "bool",
              kinds=("linkedin",), default=False),
    TaskField("limit", "Most jobs per run",
              "A run stops here. A wider window needs a higher limit, or the jobs past it are "
              "simply not fetched.", "int", default=DEFAULT_LIMIT),
)


def fields_for(kind: str) -> tuple:
    return tuple(f for f in TASK_FIELDS if kind in f.kinds)


def _lines(raw) -> list[str]:
    """A textarea (or a list) as its non-blank, stripped lines, order kept, duplicates dropped."""
    items = raw if isinstance(raw, (list, tuple)) else str(raw or "").splitlines()
    out: list[str] = []
    for item in items:
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    return out


def coerce_task_form(kind: str, submitted: dict) -> "tuple[dict, dict, list[str]]":
    """One create form as ``(input, options, errors)``.

    Two values are written that the form never offers. `descriptionType = "text"`: the LinkedIn
    actor returns NO description when it is empty, and both extractors read `description_text`
    — a feed with no descriptions scores nothing and tidies nothing, with no error anywhere.
    And the neutral task `timeRange`, which the schedule's actions override.

    Employment type is written as `aiEmploymentTypeFilter`, never `EmploymentTypeFilter`: the
    LinkedIn actor's page says the latter is "Deprecated and removed on 22 February 2027".
    """
    errors: list[str] = []
    if kind not in ACTOR_IDS:
        return {}, {}, [f"{kind!r} isn't a kind of task this app can create."]
    inp: dict = {"timeRange": NEUTRAL_TASK_TIME_RANGE, "descriptionType": "text"}
    for f in fields_for(kind):
        raw = submitted.get(f.key)
        if f.kind == "lines":
            values = _lines(raw)
            if f.required and not values:
                errors.append(f"“{f.label}” needs at least one entry — without it the task "
                              f"fetches every job it can find, up to the limit, every run.")
            if values:
                inp[f.key] = values
        elif f.kind == "choices":
            # Absent → the field's default; present but empty → deliberately no filter.
            picked = list(f.default or ()) if raw is None else _lines(raw)
            bad = [v for v in picked if v not in f.choices]
            if bad:
                errors.append(f"“{f.label}”: {', '.join(bad)} isn't an option.")
            elif picked:
                inp[f.key] = picked
        elif f.kind == "bool":
            inp[f.key] = bool(raw) if raw not in (None, "") else bool(f.default)
        elif f.kind == "int":
            try:
                value = int(raw) if raw not in (None, "") else int(f.default)
            except (TypeError, ValueError):
                errors.append(f"“{f.label}” must be a whole number.")
                continue
            lo, hi = LIMIT_BOUNDS
            if not lo <= value <= hi:
                errors.append(f"“{f.label}” must be between {lo} and {hi}.")
            inp[f.key] = value

    options: dict = {}
    cap = submitted.get("maxTotalChargeUsd")
    if cap not in (None, ""):
        try:
            cap_value = float(cap)
        except (TypeError, ValueError):
            cap_value = -1
        if cap_value <= 0:
            errors.append("The spend cap per run must be a positive dollar amount, or blank.")
        else:
            # Apify stops a run that would bill past this — the one hard ceiling on spend.
            options["maxTotalChargeUsd"] = cap_value
    return inp, options, errors


# ── Regions ───────────────────────────────────────────────────────────────────────────────

_LABEL_RE = re.compile(r"^[A-Za-z0-9_-]{1,24}$")


def coerce_regions(rows) -> "tuple[list[dict], list[str]]":
    """The schedule's region rows as ``([{label, locations, exclusions, arrangements}], errors)``.

    The label is REQUIRED and unique: it is what each job is filed under in the filter bar, and
    two regions with one label are indistinguishable once ingested. A single row with no
    locations means "everywhere"; two such rows would fetch the same jobs twice and bill both.
    """
    regions: list[dict] = []
    errors: list[str] = []
    for i, row in enumerate(rows if isinstance(rows, list) else [], start=1):
        row = row if isinstance(row, dict) else {}
        label = str(row.get("label") or "").strip()
        region = {"label": label,
                  "locations": _lines(row.get("locations")),
                  "exclusions": _lines(row.get("exclusions")),
                  "arrangements": _lines(row.get("arrangements"))}
        if not region["label"] and not (region["locations"] or region["exclusions"]):
            continue                                       # an untouched blank row
        if not _LABEL_RE.match(label):
            errors.append(f"Region {i} needs a short label (letters, digits, _ or -) — it is "
                          f"what its jobs are filed under.")
        bad = [a for a in region["arrangements"] if a not in WORK_ARRANGEMENTS]
        if bad:
            errors.append(f"Region {i}: {', '.join(bad)} isn't a work arrangement.")
        regions.append(region)
    labels = [r["label"].lower() for r in regions]
    for dup in sorted({l for l in labels if l and labels.count(l) > 1}):
        errors.append(f"Two regions are labelled “{dup}”; once ingested they could not be told "
                      f"apart.")
    if sum(1 for r in regions if not r["locations"]) > 1:
        errors.append("More than one region has no location, so each would fetch the same "
                      "jobs and be billed for them.")
    if not regions:
        errors.append("Add at least one region — a label, and the places to search (leave "
                      "places blank to search everywhere).")
    return regions, errors


def action_input(cadence: Cadence, region: dict) -> dict:
    """One schedule action's input: the region, its label, and the cadence's window."""
    inp: dict = {"timeRange": cadence.time_range}
    if region["locations"]:
        inp["locationSearch"] = list(region["locations"])
    if region["exclusions"]:
        inp["locationExclusionSearch"] = list(region["exclusions"])
    if region["arrangements"]:
        inp["aiWorkArrangementFilter"] = list(region["arrangements"])
    inp[LABEL_FIELD] = region["label"]
    return inp


# ── Names and payloads ────────────────────────────────────────────────────────────────────

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")


def validate_name(name: str, taken, what: str) -> "str | None":
    """Why ``name`` can't be used for a new task/schedule, or None.

    Apify does not document its naming rules, so this is deliberately narrower than it may
    allow (lowercase, digits, hyphens) — a name refused here costs a retype, while one refused
    by Apify after the task was created costs a rollback. Apify's own 400 still passes through
    verbatim. Compared case-insensitively against what the account already holds, because
    Apify keeps a lowercased copy and treats them as one."""
    if not _NAME_RE.match(name or ""):
        return (f"The {what} name may use lowercase letters, digits and hyphens, starting with "
                f"a letter or digit (2–63 characters).")
    if name.lower() in {str(t).lower() for t in taken}:
        return f"Your Apify account already has a {what} called {name!r}."
    return None


def task_payload(kind: str, name: str, inp: dict, options: dict) -> dict:
    payload = {"actId": ACTOR_IDS[kind], "name": name, "input": inp}
    if options:
        payload["options"] = options
    return payload


def schedule_payload(name: str, cadence: Cadence, task_id: str, regions: list[dict], *,
                     enabled: bool = True) -> dict:
    """One RUN_ACTOR_TASK action per region. `isExclusive`: a slow run must not overlap the next,
    which would fetch the same window twice and bill both."""
    return {
        "name": name,
        "cronExpression": cadence.cron,
        "timezone": "UTC",
        "isEnabled": bool(enabled),
        "isExclusive": True,
        "actions": [{"type": "RUN_ACTOR_TASK", "actorTaskId": task_id,
                     "input": action_input(cadence, r)} for r in regions],
    }


def daily_ceiling(limit: int, cadence: Cadence, regions: int) -> int:
    """The most jobs a day this can return — a JOB count, deliberately not dollars: the actors'
    store pages disagree with themselves about price, and a guessed figure on the dialog where
    someone decides to spend reads exactly like a measured one."""
    return int(limit * cadence.runs_per_day * regions)


# ── Recognising what already exists ───────────────────────────────────────────────────────

# Verified on the actors' own pages (2026-12-18). `same_meaning` decides whether renaming is a
# no-op (an alias) or a behaviour change the confirmation must spell out.
@dataclass(frozen=True)
class Deprecation:
    old: str
    new: str
    removed_on: "date | None"
    same_meaning: bool
    note: str = ""


DEPRECATED_FIELDS = {
    "linkedin": (
        Deprecation("EmploymentTypeFilter", "aiEmploymentTypeFilter", date(2027, 2, 22), False,
                    "The old field filters on the employment type each source states (which "
                    "varies by country); the new one on a type derived from the description. "
                    "The same values, but a posting can land differently."),
        Deprecation("aiHasSalary", "hasSalary", None, True),
    ),
    "careersite": (
        Deprecation("aiHasSalary", "hasSalary", None, True),
        Deprecation("includeLinkedIn", "includeCompanyDetails", None, True),
    ),
}

REMOVE = object()           # a patch value meaning "take this key out of the input"


@dataclass
class Finding:
    code: str
    sentence: str
    level: str                       # "fix" (has a patch) | "warn" | "info"
    patch: "dict | None" = None      # task: {key: value|REMOVE}; schedule: {action_id: {key: v}}
    changes_behaviour: bool = False

    @property
    def fixable(self) -> bool:
        return self.patch is not None


@dataclass
class Assessment:
    findings: list = field(default_factory=list)

    @property
    def conforms(self) -> bool:
        return not any(f.level in ("fix", "warn") for f in self.findings)

    @property
    def fixable(self) -> list:
        return [f for f in self.findings if f.fixable]


def kind_of_task(task: dict) -> "str | None":
    """The kind of an Apify task object, from its actor id."""
    act = str(task.get("actId") or "")
    return next((k for k, aid in ACTOR_IDS.items() if aid == act), None)


def assess_task(task: dict, schedules: list[dict], *, today: date) -> Assessment:
    """How one task differs from the scheme. ``schedules`` are those that run it."""
    out = Assessment()
    kind = kind_of_task(task)
    inp = task.get("input") or {}
    if kind is None:
        out.findings.append(Finding(
            "unknown-actor", "Runs an actor this app can't read, so it is outside the scheme "
            "and shown as Apify reports it.", "info"))
        return out
    for dep in DEPRECATED_FIELDS.get(kind, ()):
        if dep.old not in inp:
            continue
        patch: dict = {dep.old: REMOVE}
        if dep.new not in inp:
            patch[dep.new] = inp[dep.old]
        when = ""
        if dep.removed_on:
            days = (dep.removed_on - today).days
            when = (f" Apify removes it on {dep.removed_on.day} {dep.removed_on:%B %Y}"
                    + (f" ({days // 7} weeks from now)." if days > 0 else " — already past."))
        out.findings.append(Finding(
            f"deprecated:{dep.old}",
            f"Uses {dep.old}, which the actor has deprecated in favour of {dep.new}.{when}"
            + (f" {dep.note}" if dep.note else ""),
            "fix", patch, changes_behaviour=not dep.same_meaning))
    if kind == "linkedin" and inp.get("descriptionType") != "text":
        out.findings.append(Finding(
            "description-type", "Doesn't ask for descriptions as text, so its jobs arrive "
            "without one — nothing to score or read.", "fix", {"descriptionType": "text"},
            changes_behaviour=True))
    if inp.get("timeRange") == "6m":
        out.findings.append(Finding(
            "backfill-window", "Its window is 6m, a backfill: description search is refused "
            "with it and each run re-bills months of jobs.", "warn"))
    if not schedules:
        out.findings.append(Finding("unscheduled", "No schedule runs it.", "info"))
    return out


def assess_schedule(schedule: dict, tasks_by_id: dict, feeds: list[dict]) -> Assessment:
    """How one schedule differs from the scheme.

    ``feeds`` are the configured `[[tasks]]` entries (any search) as plain dicts with
    `name`, `schedule_name`, `label_from_input`. The window fix always comes from the
    CADENCE, never from the task: a task's `1h` copied onto a daily schedule would be the
    very gap the fix exists to close.
    """
    out = Assessment()
    name = str(schedule.get("name") or "")
    if schedule.get("isEnabled") is False:
        out.findings.append(Finding("disabled", "Disabled — it doesn't run.", "info"))
    cadence = cadence_of(str(schedule.get("cronExpression") or ""))
    if cadence is None:
        out.findings.append(Finding(
            "cadence", f"Runs on {schedule.get('cronExpression')!r}, which isn't one of the "
            f"standard cadences, so the app can't judge its window.", "warn"))
    patch: dict = {}
    widened: list[str] = []
    wide_patch: dict = {}
    wide: list[str] = []
    no_label: list[str] = []
    gone = 0
    for action in schedule.get("actions") or []:
        if action.get("type") != "RUN_ACTOR_TASK":
            continue
        task = tasks_by_id.get(action.get("actorTaskId"))
        if task is None:
            gone += 1
            continue
        a_in = action.get("input") or {}
        label = str(a_in.get(LABEL_FIELD) or "")
        if not label:
            no_label.append(str(action.get("id")))
        if cadence is None:
            continue
        own = a_in.get("timeRange")
        effective = own or (task.get("input") or {}).get("timeRange")
        if own == cadence.time_range:
            continue
        if own is not None and covers_a_missed_run(own, cadence.interval_hours):
            # Wider than the cadence needs. Not a placement problem — the region does carry
            # its own window — so it is its OWN finding rather than part of the placement
            # fix, which is otherwise behaviour-neutral and must stay so: narrowing changes
            # what is fetched and what is billed, and is the user's call to make.
            wide_patch[str(action.get("id"))] = {"timeRange": cadence.time_range}
            times = TIME_RANGE_HOURS[own] / cadence.interval_hours
            wide.append(f"{label or action.get('id')} ({own}, ~{times:g}× per job)")
            continue
        if own is None or not covers_a_missed_run(own, cadence.interval_hours):
            patch[str(action.get("id"))] = {"timeRange": cadence.time_range}
            if effective != cadence.time_range:
                # Said per region and in both directions: a too-narrow window loses jobs when a
                # run is missed, a too-wide one re-bills the same jobs every run.
                widened.append(f"{label or action.get('id')} ({effective or 'none'} → "
                               f"{cadence.time_range})")
    if patch:
        changes = bool(widened)
        out.findings.append(Finding(
            "window", f"Its regions take their time window from the task instead of from the "
            f"schedule. The scheme puts {cadence.time_range} on each region, which suits "
            f"“{cadence.label.lower()}”"
            + (f" — and that changes the window for {', '.join(widened)}." if changes else
               " — the same window they use now, so nothing fetched changes."),
            "fix", patch, changes_behaviour=changes))
    if wide_patch:
        out.findings.append(Finding(
            "wide-window", f"Some regions use a wider window than “{cadence.label.lower()}” "
            f"needs, so every run re-fetches — and Apify re-bills — jobs it already returned: "
            f"{', '.join(wide)}. The fix narrows them to {cadence.time_range}, which still "
            f"survives a missed run. Leave it if the wide window is deliberate (a backfill).",
            "fix", wide_patch, changes_behaviour=True))
    if gone:
        out.findings.append(Finding(
            "missing-task", f"{gone} of its actions run a task that is no longer on the "
            f"account; Apify will fail those runs.", "warn"))
    readers = [f for f in feeds if name in _schedule_names(f)]
    if no_label and any(f.get("label_from_input") for f in readers):
        out.findings.append(Finding(
            "no-label", f"{len(no_label)} region(s) carry no {LABEL_FIELD}, but a feed reads "
            f"its label from there — those jobs fall back to the feed's default label.",
            "warn"))
    if not readers:
        out.findings.append(Finding("unread", "No search's feed reads it.", "info"))
    return out


def _schedule_names(feed: dict) -> list[str]:
    raw = feed.get("schedule_name")
    if isinstance(raw, list):
        return [str(r) for r in raw]
    return [str(raw)] if raw else []


# ── Applying a fix ────────────────────────────────────────────────────────────────────────

def patched_task_input(inp: dict, patch: dict) -> dict:
    """The task's input with a patch applied; REMOVE drops a key. Everything else is untouched."""
    out = dict(inp)
    for key, value in patch.items():
        if value is REMOVE:
            out.pop(key, None)
        else:
            out[key] = value
    return out


def patched_actions(actions: list[dict], patch: dict) -> list[dict]:
    """The schedule's actions with per-action input changes applied.

    Every action is returned — ids, types, task ids, `runOptions` and every input key this app
    doesn't know about are preserved — because the write replaces the array, and dropping an
    action here would delete a region on the account."""
    out = []
    for action in actions:
        action = dict(action)
        changes = patch.get(str(action.get("id")))
        if changes:
            action["input"] = {**(action.get("input") or {}), **changes}
        out.append(action)
    return out

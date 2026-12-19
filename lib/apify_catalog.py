"""What your Apify account actually contains — the tasks and schedules, cached for a day.

A mistyped Apify task name is the worst failure mode this app has: `./ingest.sh` asks for a
task that isn't there, the per-task handler logs it, and the search quietly receives no jobs
for as long as nobody reads the log. Nothing else in the config fails that silently, because
nothing else names a thing on someone else's server. But the account CAN be listed — both
endpoints are free reads — so this is preventable at the point of entry rather than
diagnosable afterwards, which is the whole reason the module exists.

Three deliberate properties, modelled on `fx_rates.py` and `pricing_check.py`:

* **Fail-soft, always.** No token, no network, a 401, a shape we don't recognise — every one
  of those returns None and the settings page falls back to a free-text box. The account
  listing is a convenience that catches typos; it must never be the thing standing between
  someone and editing their own config file.
* **Cached on disk for 24h**, so a page load is not an API call. The cache is keyed by a hash
  of the token (two accounts don't collide, and rotating a token doesn't serve the old
  account's tasks) and the token itself is never written into it.
* **The parse, the pick and the cross-check are pure.** Only `_list_all` and the cache touch
  the world, so everything that decides anything is tested offline.

The cache lives in the system temp directory, like the FX and pricing caches. That is
deliberately NOT the `~/.cache/jobsearch/` rule the writer lock follows: the lock's whole job
is for two processes to agree on one path, so a `TMPDIR` that differs between cron and a login
shell broke it in production. A cache that differs between them merely gets fetched twice.
"""

import hashlib
import json
import os
import tempfile
import time
from dataclasses import dataclass

from inert import Inert

# 24h, same as the FX and pricing caches. Tasks and schedules are things a person edits by
# hand in a console, so a day-old list is wrong only in the window right after they changed
# it — which is exactly the case `confirm.unknown_task` exists to let them through.
CACHE_TTL_SECONDS = 24 * 60 * 60

APIFY_BASE = "https://api.apify.com/v2"

# The two kinds of feed the ingest extractors understand. Anything else silently falls to the
# LinkedIn extractor, which is why the settings page offers a choice rather than a text box.
ACTOR_KINDS = ("linkedin", "careersite")

# The Apify actors the two extractors in `ingest.py` were WRITTEN AGAINST (each extractor's own
# comment names its actor), as Apify's listing names them: `actUsername/actName`. This is what
# lets a brand-new install pick the right kind with no sibling feed to copy from — the case
# that bit: a first-run wizard on a career-site task wrote no `actor`, so ingest would have
# read it with the LinkedIn extractor. It is code-coupled knowledge, not configuration: an
# entry here is a claim that the extractor understands that actor's output, which only a
# change to the extractor can make true.
KNOWN_ACTOR_KINDS = {
    "fantastic-jobs/advanced-linkedin-job-search-api": "linkedin",
    "fantastic-jobs/career-site-job-listing-api": "careersite",
}


@dataclass(frozen=True)
class Task:
    """One saved Apify task. `act_id` is which actor it runs, which is what lets a new feed
    guess its own `actor` kind from a sibling that already runs the same scraper; `actor` is
    that actor's readable `username/name`, which is what lets it guess with no sibling at all
    (see `KNOWN_ACTOR_KINDS`). Empty when Apify did not say — including in a cache written
    before this field was read, which is why it defaults."""
    id: str
    name: str
    title: str
    act_id: str
    actor: str = ""


@dataclass(frozen=True)
class Schedule:
    """One Apify schedule. `task_ids` are the tasks its actions run — opaque ids, because that
    is what the API gives and what `Task.id` can be matched against.

    `enabled` is the field worth having. A schedule switched off in the Apify console is
    invisible from this side: the config still names it, `resolve_schedule_id` still resolves
    it, and ingest simply never sees a run carrying it. That is "configured but does nothing"
    in its purest form, which is why it comes back as an `Inert` note."""
    id: str
    name: str
    title: str
    enabled: bool
    task_ids: tuple[str, ...]
    runs_tasks_only: bool


@dataclass(frozen=True)
class Catalog:
    """The account as last seen. `stale` means the fetch failed and this came off an expired
    cache — the page says so, because "your account has no task called X" is a very different
    claim when the list is a week old."""
    tasks: tuple[Task, ...]
    schedules: tuple[Schedule, ...]
    fetched_at: float
    stale: bool = False

    @property
    def task_names(self) -> tuple[str, ...]:
        return tuple(t.name for t in self.tasks)

    @property
    def schedule_names(self) -> tuple[str, ...]:
        return tuple(s.name for s in self.schedules)

    def task(self, name: str) -> "Task | None":
        """The task called `name`, matched EXACTLY — not `normalize_org`, which is right for
        board names and wrong here. An Apify task name is half of a URL path
        (`username~task-name`), so `my_feed` and `my-feed` are two different tasks and
        collapsing them would hide the typo this module exists to catch."""
        return next((t for t in self.tasks if t.name == name), None)

    def schedule(self, name: str) -> "Schedule | None":
        """The schedule called `name`, or the one whose opaque id is `name` — `ingest`'s
        `resolve_schedule_id` accepts both, so a config that uses an id must not read here as
        a typo."""
        return next((s for s in self.schedules if name in (s.name, s.id)), None)


# ── Parsing ───────────────────────────────────────────────────────────────────────────────

def parse_tasks(items: object) -> tuple[Task, ...]:
    """Apify's `actor-tasks` items as Tasks, skipping anything without a usable name.

    Tolerant by construction: a field we don't recognise is ignored and an entry missing the
    one field that matters is dropped, because the alternative — raising on an unexpected
    shape — would take the settings page down over a cosmetic API change.
    """
    out: list[Task] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        owner = str(item.get("actUsername") or "").strip()
        act = str(item.get("actName") or "").strip()
        out.append(Task(id=str(item.get("id") or ""), name=name,
                        title=str(item.get("title") or "").strip(),
                        act_id=str(item.get("actId") or ""),
                        actor=f"{owner}/{act}" if owner and act else ""))
    return tuple(sorted(out, key=lambda t: t.name))


def parse_schedules(items: object) -> tuple[Schedule, ...]:
    """Apify's `schedules` items as Schedules.

    `isEnabled` is read as "not explicitly false" rather than truthily: a payload that omits
    the field should read as enabled, since reporting every schedule as switched off would
    bury the real ones among false alarms — the failure mode this module is meant to avoid.
    """
    out: list[Schedule] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        actions = item.get("actions") if isinstance(item.get("actions"), list) else []
        task_ids = tuple(str(a.get("actorTaskId")) for a in actions
                         if isinstance(a, dict) and a.get("actorTaskId"))
        out.append(Schedule(
            id=str(item.get("id") or ""), name=name,
            title=str(item.get("title") or "").strip(),
            enabled=item.get("isEnabled") is not False,
            task_ids=task_ids,
            # Whether every action is a task run decides if "this schedule doesn't run that
            # task" is a claim we're entitled to make. A schedule that runs a bare ACTOR has
            # no task id to compare, so silence is the only honest answer there.
            runs_tasks_only=bool(actions) and len(task_ids) == len(actions)))
    return tuple(sorted(out, key=lambda s: s.name))


# ── Fetch + cache ─────────────────────────────────────────────────────────────────────────

def cache_path_for(api_token: str, directory: "str | None" = None) -> str:
    """Where this account's cache lives. Keyed by a hash of the token so two accounts can't
    read each other's list and a rotated token starts cold; the token is never in the name."""
    digest = hashlib.sha256((api_token or "").encode("utf-8")).hexdigest()[:16]
    return os.path.join(directory or tempfile.gettempdir(),
                        f"jobsearch_apify_catalog_{digest}.json")


def _list_all(endpoint: str, api_token: str) -> list:
    """Every item from a paginated Apify list endpoint.

    Uses `ingest.apify_get` rather than `requests` directly, so there is ONE idea in the repo
    of which Apify failures are worth retrying (429 and the 5xx family) and which are a
    statement about the request (a 401 says the same thing on the third attempt). Imported
    inside the function to keep this module importable — and therefore unit-testable —
    without pulling in the whole ingest stack.
    """
    from ingest import apify_get

    items: list = []
    offset, limit = 0, 1000
    while True:
        resp = apify_get(f"{APIFY_BASE}/{endpoint}", api_token,
                         params={"limit": limit, "offset": offset}, timeout=15)
        batch = ((resp.json() or {}).get("data") or {}).get("items") or []
        items.extend(batch)
        if len(batch) < limit:
            return items
        offset += limit


def load_catalog(api_token: "str | None", *, cache_path: "str | None" = None,
                 ttl: int = CACHE_TTL_SECONDS, now: "float | None" = None,
                 fetch=None) -> "Catalog | None":
    """The account's tasks and schedules, from cache when fresh, else fetched. None on failure.

    Every argument but the token is injectable so the cache and fallback logic are testable
    without a clock or a network. The failure ladder is the same one `fx_rates.load_rates`
    uses: a stale cache beats nothing, and nothing beats a wrong answer.
    """
    if not api_token:
        return None
    now = time.time() if now is None else now
    path = cache_path or cache_path_for(api_token)
    cached = None
    try:
        with open(path, encoding="utf-8") as fh:
            cached = json.load(fh)
    except (OSError, ValueError):
        cached = None
    if cached and (now - float(cached.get("fetched_at") or 0)) < ttl:
        return Catalog(tasks=parse_tasks(cached.get("tasks")),
                       schedules=parse_schedules(cached.get("schedules")),
                       fetched_at=float(cached.get("fetched_at") or 0))

    fetch = fetch or (lambda endpoint: _list_all(endpoint, api_token))
    try:
        raw_tasks = fetch("actor-tasks")
        raw_schedules = fetch("schedules")
    except Exception:
        # Deliberately broad: this is a convenience lookup on a page that must render, and the
        # ways a third-party API can disappoint (connection, timeout, HTTP error, a body that
        # isn't JSON) have no common base class worth enumerating. A stale cache is still a
        # better answer than none — it is marked stale so the page can hedge.
        if cached:
            return Catalog(tasks=parse_tasks(cached.get("tasks")),
                           schedules=parse_schedules(cached.get("schedules")),
                           fetched_at=float(cached.get("fetched_at") or 0), stale=True)
        return None

    tasks, schedules = parse_tasks(raw_tasks), parse_schedules(raw_schedules)
    if not tasks and not schedules:
        # An empty account is indistinguishable from a shape change, and both mean "don't
        # claim anything about what exists". A previous good answer wins.
        if cached:
            return Catalog(tasks=parse_tasks(cached.get("tasks")),
                           schedules=parse_schedules(cached.get("schedules")),
                           fetched_at=float(cached.get("fetched_at") or 0), stale=True)
        return None
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"fetched_at": now, "tasks": raw_tasks, "schedules": raw_schedules}, fh)
    except OSError:
        pass                                     # an uncacheable answer is still an answer
    return Catalog(tasks=tasks, schedules=schedules, fetched_at=now)


# ── Details: what each task and schedule actually SAYS ─────────────────────────────────────
# The list endpoints above carry neither a task's input nor a schedule action's input, and the
# Apify tab needs both — the regions, labels and windows live only on the detail records. That
# is one GET per object, so it is fetched ONLY when that tab renders (every other page keeps
# using the cheap list), cached beside the list for the same 24h, and dropped together with it
# by `invalidate_cache` after any write so the tab never shows the account as it was.


def details_path_for(api_token: str, directory: "str | None" = None) -> str:
    return cache_path_for(api_token, directory).replace(".json", "_details.json")


@dataclass(frozen=True)
class Details:
    """Detail records keyed by id, exactly as Apify returns them (they are shown and patched,
    so nothing is parsed away). `fetched_at` is what the page quotes as "as of"."""
    tasks: dict
    schedules: dict
    fetched_at: float


def load_details(api_token: "str | None", catalog: "Catalog | None", *,
                 cache_path: "str | None" = None, ttl: int = CACHE_TTL_SECONDS,
                 now: "float | None" = None, get=None) -> "Details | None":
    """Every task's and schedule's detail record, or None when there is no catalog to walk.

    An object that 404s is SKIPPED, not fatal: the list is up to a day old and a task deleted
    on apify.com in the meantime is the normal case (it happened on the author's account while
    this was being written). Any other failure falls back to the cache, then to None — the same
    ladder `load_catalog` uses, because the tab must render.
    """
    if not api_token or catalog is None:
        return None
    now = time.time() if now is None else now
    path = cache_path or details_path_for(api_token)
    try:
        with open(path, encoding="utf-8") as fh:
            cached = json.load(fh)
    except (OSError, ValueError):
        cached = None
    if cached and (now - float(cached.get("fetched_at") or 0)) < ttl:
        return Details(cached.get("tasks") or {}, cached.get("schedules") or {},
                       float(cached.get("fetched_at") or 0))
    get = get or _get_detail_factory(api_token)
    try:
        tasks = {t.id: d for t in catalog.tasks if t.id and (d := get(f"actor-tasks/{t.id}"))}
        schedules = {s.id: d for s in catalog.schedules
                     if s.id and (d := get(f"schedules/{s.id}"))}
    except Exception:
        # Deliberately broad, for `load_catalog`'s reason: a page that must render.
        if cached:
            return Details(cached.get("tasks") or {}, cached.get("schedules") or {},
                           float(cached.get("fetched_at") or 0))
        return None
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"fetched_at": now, "tasks": tasks, "schedules": schedules}, fh)
    except OSError:
        pass
    return Details(tasks, schedules, now)


def _get_detail_factory(api_token: str):
    """A `get(path) -> dict | None` over `ingest.apify_get`, with a 404 meaning None."""
    import requests
    from ingest import apify_get

    def get(path: str):
        try:
            return (apify_get(f"{APIFY_BASE}/{path}", api_token, timeout=15).json()
                    or {}).get("data")
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                return None
            raise
    return get


def invalidate_cache(api_token: "str | None", directory: "str | None" = None) -> None:
    """Drop the cached list AND details, so the next read sees the account as it now is.
    Called after every write; a stale list would offer a just-created task's name as taken by
    nobody, and a stale detail would show a fix as still needed."""
    if not api_token:
        return
    for path in (cache_path_for(api_token, directory), details_path_for(api_token, directory)):
        try:
            os.remove(path)
        except OSError:
            pass


# ── The cross-check ───────────────────────────────────────────────────────────────────────
# Reported in inert.py's vocabulary (same dataclass, same `inert_note` macro, same wording
# shape) but produced HERE, because `inert.py` is pure by contract and this needs the network.
# Importing `Inert` into this module is the right direction of that dependency: the rules stay
# I/O-free, and the audience gets one consistent "configured but does nothing" voice.


def feed_notes(task: dict, catalog: "Catalog | None") -> dict[str, Inert]:
    """Per-key `Inert` notes for one `[[tasks]]` entry, keyed like the feeds table's columns.

    Silent when there is no catalog: with nothing to compare against, "no such task" is a
    claim about our own connectivity, not about the config.
    """
    notes: dict[str, Inert] = {}
    if catalog is None:
        return notes
    name = str(task.get("name") or "")
    hedge = " (from a cached list that could not be refreshed)" if catalog.stale else ""
    found = catalog.task(name)
    if name and not found:
        notes["name"] = Inert(
            f"your Apify account has no task called {name!r}{hedge}, so this feed asks for "
            f"something that isn't there and brings in nothing")

    raw = task.get("schedule_name")
    wanted = [raw] if isinstance(raw, str) else list(raw or [])
    # EVERY listed schedule is judged, not just up to the first bad one, because the list form
    # exists precisely so that one of them can fail without the feed going dark — which is the
    # live case this check first caught. Reporting the dead one and stopping reads as "this
    # feed is broken" when a sibling schedule is quietly keeping it fed, and that over-alarm
    # is how a true note gets learned-around and then ignored.
    problems: list[str] = []
    healthy: list[str] = []
    for value in [str(v) for v in wanted if str(v or "").strip()]:
        sched = catalog.schedule(value)
        if sched is None:
            problems.append(f"your Apify account has no schedule called {value!r}")
        elif not sched.enabled:
            problems.append(f"the Apify schedule {value!r} is switched off")
        elif found and sched.runs_tasks_only and found.id and found.id not in sched.task_ids:
            problems.append(f"the Apify schedule {value!r} doesn't run {name!r}")
        else:
            healthy.append(value)
    if problems:
        survivors = ", ".join(repr(h) for h in healthy)
        notes["schedule_name"] = Inert(
            "; ".join(problems) + hedge
            + (f" — this feed still gets its runs from {survivors}, so it is a leftover to "
               f"tidy up rather than a feed that has stopped" if healthy
               else ", so this feed never receives a run at all"))
    return notes


def unreferenced_tasks(configured: "set[str] | frozenset[str]",
                       catalog: "Catalog | None") -> tuple[str, ...]:
    """Tasks the account has that no feed in any search pulls from.

    The mirror image of the other checks and a much weaker signal — an unreferenced task is
    just as likely to be deliberate (an experiment, a retired region) as a mistake — so it is
    stated as information and never as a warning, and only when the list is fresh.
    """
    if catalog is None or catalog.stale:
        return ()
    return tuple(name for name in catalog.task_names if name not in configured)


def actor_kind_for(task_name: str, catalog: "Catalog | None",
                   configured: "dict[str, str] | None" = None) -> "str | None":
    """Which extractor a newly-added feed should default to, or None for "can't tell".

    Inferred from the ACTOR, never the task's name: guessing from a `*-career-sites` suffix
    would be a naming convention this app invented and the account has never heard of.

    Two sources, in this order, and the order is the point:

    1. **A known actor** (`KNOWN_ACTOR_KINDS`) — the actors the extractors were written for.
       First, because it is the only source that works on a fresh install (no feeds yet), and
       because it is AUTHORITATIVE where the other is only a precedent: a sibling feed may
       itself be mislabelled — a feed written before this existed defaulted to `linkedin`
       whatever it ran — and copying its kind would propagate exactly that mistake.
    2. **A sibling feed running the same actor** — for an actor we don't know (a fork, a
       different scraper whose output happens to match), where the user's own earlier choice
       is the best evidence there is.
    """
    if catalog is None:
        return None
    task = catalog.task(task_name)
    if task is None:
        return None
    if task.actor in KNOWN_ACTOR_KINDS:
        return KNOWN_ACTOR_KINDS[task.actor]
    if not task.act_id:
        return None
    by_act = {t.name: t.act_id for t in catalog.tasks}
    for other, kind in (configured or {}).items():
        if other != task_name and by_act.get(other) == task.act_id and kind in ACTOR_KINDS:
            return kind
    return None


def feed_kind_guesses(catalog: "Catalog | None",
                      configured: "dict[str, str] | None" = None) -> dict[str, str]:
    """`{task name: kind}` for every task in the account whose kind `actor_kind_for` can tell.

    Computed server-side for the WHOLE listing and handed to the page as one map, so picking a
    task in any add-a-feed form can set its Kind with no request — and so the guess comes from
    the one function above rather than a second copy of its rules in JavaScript. Tasks it
    cannot tell are absent, which the page reads as "leave the Kind box alone".
    """
    if catalog is None:
        return {}
    out = {}
    for task in catalog.tasks:
        if kind := actor_kind_for(task.name, catalog, configured):
            out[task.name] = kind
    return out

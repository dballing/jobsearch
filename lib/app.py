#!/usr/bin/env python3
"""Flask web UI for browsing, filtering, and tracking ingested jobs.

Read-mostly companion to ingest.py. It serves the jobs table (filter / search / sort /
paginate), two grouping modes (matched-jobs via canonical_id, and by employer), the
per-job preview with status / notes / attachments, manual company & salary overrides,
manual fuzzy-link editing, and a stats dashboard. The SQLite DB is shared with ingest
and the rescore script via WAL: this process migrates once at startup (_init_db) and is
otherwise read-mostly, with a handful of small write endpoints for user actions.
"""

import contextlib
import json
import math
import os
import re
import shlex
import sqlite3
import sys
import time
import tomllib
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import (Flask, abort, g, has_request_context, jsonify, make_response,
                   redirect, render_template, render_template_string, request, send_file,
                   url_for)
from werkzeug.utils import secure_filename
import ai_config
import apify_catalog
import apify_tasks
import apify_write
import inert
import osdeps
import relocate
import settings_schema
import settings_write
import spend
import fx_rates
import unmask
from config import (AGGREGATORS_LOCAL, DEFAULTS_SHIPPED, SEARCH_STANZAS, AppConfig,
                    ConfigError, Search, add_aggregator_name, aggregator_pattern_count,
                    aggregator_sources, encode_toml_value, fork_aggregators, load_config,
                    load_shipped_defaults, materialize_pinned_paths, overlay_defaults,
                    remove_aggregator_name,
                    append_table_entry, delete_search_entry, delete_table_entry,
                    expected_new_search_keys,
                    manifest_entry_text, new_lens_text, resolve_pinned_path,
                    search_snapshot_keys,
                    set_table_entry, strip_empty_stanza, table_entry_spans,
                    toml_basic_string, UnconfiguredError, undeclared_pinned_paths,
                    bootstrap_config, new_canonical_text, verify_bootstrap,
                    validate_new_search_id,
                    verify_candidate, write_config_atomically)
# Aliased because `set_keys` reads like a local helper in a 4,000-line module and this one
# rewrites the user's config file; the import site should say where it comes from.
from config import set_keys as config_set_keys
# One tuple, not a second copy: the settings page must quote the same "N jobs will be
# re-scored" figure a default `./rescore_viability.sh` run would actually act on.
from rescore_viability import DEFAULT_RUN_EXCLUDED_STATUSES
from runlock import release_write_lock, try_acquire_run_lock
import resume_store
import scheduler
import threading
import requests
import ingest
from ingest import (adopt_legacy, append_history, backfill_description_truncated, seed_task,
                    ensure_schema, promote_to_canonical, search_inventory,
                    bootstrap_history, ensure_job_search_state, history_scope)
from viability import (
    _work_arrangement, FACTOR_DIMENSIONS, GEO_BAD_FEED_LOCATION, GEO_UNSUPPORTED_ARRANGEMENT,
    MANUAL_GEO_FIT_CHOICES,
    assess_location_fit, clamp_viability_for_geo, CURRENCY_SYMBOLS, currency_symbol,
    description_is_truncated, effective_description, geo_note, has_description_override,
    host_from_url, manual_geo_verdict, normalize_org, parse_factors, PLAUSIBILITY_DIMENSION,
    RESUME_COMPETITIVENESS_DIMENSION, score_job,
    scoring_hash_for_config,
)

# Currency codes offerable as a manual salary-currency override (drives the editor dropdown and
# validates the route). The keys of CURRENCY_SYMBOLS are the currencies we can render a glyph for.
CURRENCY_CHOICES = list(CURRENCY_SYMBOLS.keys())

app = Flask(__name__)
# The feeds table on the settings page lists any [[tasks]] key it has no column for, so a
# setting in the file can never be silently absent from the page. Exposed as a filter rather
# than precomputed per row, which would mean threading a parallel structure through the view
# just to answer "what else is in this table?".
app.jinja_env.filters["extra_task_keys"] = settings_schema.extra_task_keys
app.jinja_env.filters["field_label"] = settings_schema.label_for
PER_PAGE = 25                                  # default page size
PER_PAGE_OPTIONS = ["25", "50", "100", "200", "all"]  # user-selectable page sizes

# The config/DB paths can be overridden via env vars (JOBSEARCH_CONFIG / JOBSEARCH_DB) — used by
# the test suite to point at throwaway files so importing this module never migrates the real
# jobs.db.
_config_path = Path(os.environ.get("JOBSEARCH_CONFIG", "config.toml"))

# ── Live, hot-reloading config ────────────────────────────────────────────────────────────
# Most config is hot: edit config.toml (or a per-search file), save, and the change takes effect
# on the next request — no app restart. current_config() is the single read path; it reloads on
# an mtime change, keeps the last-good config if a (half-)saved file doesn't parse, and snapshots
# per request so one request never sees a torn read. The deliberate exceptions that do NOT
# hot-reload are _PINNED_CONFIG_FIELDS (below); config_drift() surfaces when one was edited.
try:
    _active_config: "AppConfig | None" = load_config(_config_path)
    _setup_reason: "str | None" = None
except UnconfiguredError as _e:
    # SETUP MODE. This used to `sys.exit(f"Cannot start: {_e}")` for every ConfigError, which is
    # why a fresh clone got a dead terminal instead of a page — and left nothing for a first-run
    # wizard to be reachable *from*. With nothing configured yet the app now comes up anyway and
    # redirects everything to `/initial-setup` (see `_require_setup`), which walks you through
    # writing a config.
    #
    # NOTE the exception type. `UnconfiguredError` means "nothing is configured yet" (no file, or
    # no `[[searches]]`) and nothing else; every other ConfigError still exits below, because a
    # config someone already WROTE is not a first run. The case that forced the split is a
    # pre-split single-file install: it points at a real database full of jobs and its error
    # already names `--splitlenses`, so serving it a page headed "there is no usable
    # configuration yet" would replace a correct instruction with a wrong one.
    #
    # `_setup_reason` is both the flag and the message the wizard shows, deliberately: a
    # separate boolean could disagree with the explanation, and "the app is in setup mode but
    # won't say what's missing" is the one state that helps nobody.
    _active_config, _setup_reason = None, str(_e)
except ConfigError as _e:
    sys.exit(f"Cannot start: {_e}")
_active_mtime: float = max((p.stat().st_mtime for p in _active_config.source_files),
                           default=0.0) if _active_config is not None else 0.0


def in_setup_mode() -> bool:
    """Whether there is no loadable config yet, so only the first-run wizard may serve.

    Not a stored boolean — derived from whether a config is loaded — so it cannot drift from
    `setup_reason()`. It flips to False mid-process exactly once, when the wizard's final step
    writes a config that loads (see `complete_setup`)."""
    return _active_config is None


def setup_reason() -> "str | None":
    """The loader's own words for why there is no usable config, or None. Shown by the wizard."""
    return _setup_reason


def current_config() -> AppConfig:
    """The live application config, reloaded from disk when any source file changes.

    FAIL-SOFT: a malformed/half-saved file keeps the last-good config and is retried on the next
    request, so an editor mid-save never 500s the app. PER-REQUEST SNAPSHOT: the result is cached
    in flask.g, so a single request always renders against one consistent config even if the file
    changes mid-request. Use this — never a frozen module global — for any config read that should
    reflect live edits; the startup-pinned fields (_PINNED_CONFIG_FIELDS) are the exception.

    RAISES in setup mode, rather than returning None. Every one of the ~80 callers assumes a
    config, so a None would surface as an `AttributeError` deep inside a template render —
    which is the worst possible place to discover there is no config, and exactly the sort of
    failure the `_require_setup` guard exists to make impossible. Raising means a route that
    somehow escapes the guard says so in one line instead of half-rendering."""
    if has_request_context():
        cached = g.get("_cfg_snapshot")
        if cached is not None:
            return cached
    _reload_if_stale()
    if _active_config is None:
        raise ConfigError(f"No usable config yet ({_setup_reason}). Visit /initial-setup.")
    if has_request_context():
        g._cfg_snapshot = _active_config
    return _active_config


def _reload_if_stale() -> None:
    """Reload _active_config if any source file's mtime changed, or a watched-for file appeared. If the new config won't load
    (malformed/partially-written TOML, or a semantic ConfigError) keep the last-good config WITHOUT
    advancing _active_mtime, so the next request re-attempts and the fix goes live the moment the
    file parses again (no extra edit needed). An un-stat-able source file is SKIPPED, not
    treated as "nothing to see" — see below."""
    global _active_config, _active_mtime, _setup_reason
    # SETUP MODE: there are no source files to stat yet, so there is no mtime to compare — just
    # retry the load. Cheap (it only happens while there is no config, i.e. during the wizard)
    # and it is what makes the transition out of setup mode automatic: the moment the wizard's
    # final step writes a `[[searches]]` entry, the next request loads it and the app is live.
    # `complete_setup` calls this explicitly rather than waiting for that next request, because
    # the database still has to be created before anything may serve.
    if _active_config is None:
        try:
            _active_config = load_config(_config_path)
        except (ConfigError, tomllib.TOMLDecodeError, OSError) as e:
            _setup_reason = str(e)
            return
        _setup_reason = None
        _active_mtime = max((p.stat().st_mtime for p in _active_config.source_files), default=0.0)
        return
    # A source file that has GONE must not stop the scan, and the difference is not academic:
    # removing a search moves its lens file aside, so every later request would stat a file
    # that will never exist again. Bailing out here (which is what a bare `except OSError:
    # return` did) left the process serving the removed search for ever — the config it was
    # asked to reload was precisely the one that said the file was still needed. Skipping it
    # instead means the canonical's own rewritten mtime is what decides, which is correct in
    # both directions: if the fresh config still references the missing file, `load_config`
    # raises and the last-good config is kept and retried, exactly as before.
    mtimes = []
    for p in _active_config.source_files:
        try:
            mtimes.append(p.stat().st_mtime)
        except OSError:
            continue
    mtime = max(mtimes, default=0.0)
    # A file APPEARING changes the config without changing any existing file's mtime — see
    # AppConfig.absent_watch. Creating aggregators.toml replaces the whole board list, so a
    # reload keyed only on timestamps would serve the shipped list indefinitely after a fork.
    appeared = any(p.exists() for p in _active_config.absent_watch)
    if mtime == _active_mtime and not appeared:
        return
    try:
        fresh = load_config(_config_path)
    except (ConfigError, tomllib.TOMLDecodeError, OSError):
        # Malformed/half-written TOML (TOMLDecodeError), a semantic config error (ConfigError), or a
        # file that vanished mid-save (OSError): keep last-good and DON'T advance _active_mtime, so
        # the next request re-attempts and the fix goes live the moment the file is whole again.
        return
    _active_config = fresh
    _active_mtime = mtime


# ── Startup-pinned config (the deliberate exceptions to hot-reload) ─────────────────────────
# These bind the running process to resources it cannot swap mid-flight: DB_PATH anchors the open
# SQLite connections, the WAL files, and the cross-process writer lock; UPLOADS_DIR is created on
# disk here at startup. Each is captured ONCE, recording whether its value came from config.toml
# or an env override — an env-sourced field can't "drift" (the file value is permanently inert),
# so only file-sourced ones arm the stale-config banner (see config_drift). Editing one of these
# needs a restart. Keep this list TINY: a field NOT listed here is live by default, which is the
# safe direction to be wrong in (a forgotten field reloads harmlessly rather than silently pinning).
_PINNED_CONFIG_FIELDS = ("db_path", "uploads_dir")


def _pinned_from_shipped(field: str) -> str:
    """One pinned path from `config.toml.DEFAULT` alone — setup mode's only source for them.

    There is no user config to read, and these two still have to point somewhere before the app
    can serve a single page. The shipped file already carries both (`jobs.db` / `uploads`), so
    this reads the same values `load_config` would have, through the same resolver — rather than
    hard-coding a second copy of them here, which is exactly what `config.toml.DEFAULT` exists
    to prevent.

    Anchored to the CONFIG's directory, never the process cwd: `run_app.sh` cds to the repo
    root, so a cwd-relative answer would put a brand-new install's database on top of the
    developer's own. A MISSING shipped file still raises — that is a broken checkout, not a
    first run, and `defaults_path_for`'s contract is that its absence is loud.
    """
    shipped = (load_shipped_defaults(_config_path.parent).get("basics") or {})
    return resolve_pinned_path(shipped[field], _config_path.parent)


# In setup mode the two come from the shipped defaults (above). `_active_config` is None there,
# and these must be resolved either way — every request handler joins paths against them.
DB_PATH: str = (os.environ.get("JOBSEARCH_DB")
                or (_active_config.db_path if _active_config is not None
                    else _pinned_from_shipped("db_path")))

# Where uploaded attachments live on disk (UUID filenames; real names in the DB).
# Created even in setup mode, deliberately — unlike `_init_db()`, which is deferred until the
# wizard finishes. The directory is only ever a `os.path.join` prefix, so making it early costs
# nothing, while deferring it alongside the database would leave an attachments folder that
# silently never appears.
UPLOADS_DIR: str = (_active_config.uploads_dir if _active_config is not None
                    else _pinned_from_shipped("uploads_dir"))
os.makedirs(UPLOADS_DIR, exist_ok=True)
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024  # 25 MB per upload

# Per pinned field: (value the process started with, whether it came from an env override). The
# drift check compares the live file value against the startup value, skipping env-sourced fields.
_PINNED_STARTUP: dict[str, tuple[str, bool]] = {
    "db_path":     (DB_PATH,     "JOBSEARCH_DB" in os.environ),
    "uploads_dir": (UPLOADS_DIR, False),  # no env override exists for uploads_dir
}


def _compute_drift(cfg: AppConfig, pinned_startup: dict[str, tuple[str, bool]]) -> list[str]:
    """Pinned fields whose live value differs from the startup value — i.e. edits needing a
    restart. Env-sourced fields are skipped (their file value never becomes live). Pure so it can
    be unit-tested without the import-time env capture."""
    drifted = []
    for field, (start_val, from_env) in pinned_startup.items():
        if from_env:
            continue
        if getattr(cfg, field) != start_val:
            drifted.append(field)
    return drifted


def _unpinned_paths() -> list[str]:
    """Pinned paths the user's own config never declares, as labels, for the app-wide notice.

    An ENV-sourced path is skipped, for the same reason the relocation refuses one: the file
    value is permanently inert there, so writing it down would change nothing and the notice
    would be advertising a fix that cannot work. (`JOBSEARCH_DB` is the only such override; the
    tuple is read rather than assumed so adding a second one can't quietly break this.)

    Fail-soft and never fatal: this is an advisory about a *future* hazard, not a problem with
    the config as it stands today, so a hiccup reading the file must not take the UI down.
    """
    try:
        return [UNEDITABLE_FIELDS[f"basics.{k}"]
                for k in undeclared_pinned_paths(_config_path)
                if not _PINNED_STARTUP.get(k, ("", False))[1]]
    except Exception:
        return []


def _inert_install() -> list:
    """Why this install cannot bring a job in, as `Inert` entries, for the app-wide notice.

    Fail-soft and never fatal, like `_unpinned_paths` next door and for the same reason: this
    is advice about a config that is perfectly valid, so a hiccup reading it must not take the
    UI down. Empty in setup mode — the wizard is already saying considerably more than this.
    """
    if in_setup_mode():
        return []
    try:
        cfg = current_config()
        return inert.install_notes(bool(cfg.api_token),
                                   tuple((s.id, len(s.tasks or [])) for s in cfg.searches))
    except Exception:
        return []


def config_drift() -> list[str]:
    """Pinned config fields (_PINNED_CONFIG_FIELDS) that have been edited in config.toml since
    startup and therefore need an app restart to take effect. Drives the sticky, app-wide
    stale-config banner; self-clears the moment the file matches the running value again.

    Empty in setup mode: there is no config to have drifted FROM, and `current_config()` raises
    there. This is reached on every page render through `inject_nav_timestamps`, so the guard
    belongs here rather than at each call site."""
    if in_setup_mode():
        return []
    return _compute_drift(current_config(), _PINNED_STARTUP)


def _viability_hashes() -> dict[str, str | None]:
    """Per-search viability prompt hash for the current config snapshot, cached per request so the
    row-by-row staleness check (process_job_row) doesn't rehash the prompt for every row. Tied to
    the request's config snapshot, so a live prompt edit shows up without an app restart."""
    if has_request_context():
        cached = g.get("_viab_hashes")
        if cached is not None:
            return cached
    hashes = {s.id: scoring_hash_for_config(s.config) for s in current_config().searches}
    if has_request_context():
        g._viab_hashes = hashes
    return hashes


def _current_viability_hash(search_id: str | None = None) -> str | None:
    """The viability prompt hash for a search ("lens"), from the live config. Defaults to the
    request's current lens. Kept per-search so the web-UI staleness check matches exactly the hash
    the batch/on-demand rescore stamps for that search. None when the search has no viability
    prompt configured."""
    sid = search_id or _current_search_id()
    return _viability_hashes().get(sid)


# Label → display-name mapping, unioned across searches by the loader (preferred source: each
# search's [labels] table; backward-compat fallback: per-task `display` key). Any label not
# covered defaults to the label uppercased at use-time. A function (not a frozen global) so it
# tracks live config edits.
def _label_names() -> dict[str, str]:
    return current_config().label_names


# Configured [[aggregators]] — job boards that repost under their own name and hide the real
# employer. Functions, not globals, for the same reason as _label_names: config is hot-reloaded.
# A GET checkbox simply omits its param when unchecked, so absence IS the default. The
# spellings are accepted so a hand-edited or bookmarked URL behaves the way it reads. Defined
# up here with the other constants because several checkbox filters below read it.
_TRUTHY_PARAMS = ("1", "true", "on", "yes")


def _is_truthy(raw: "str | None") -> bool:
    """Whether a GET checkbox param reads as checked."""
    return (raw or "").strip().lower() in _TRUTHY_PARAMS


def _aggregators() -> tuple:
    return current_config().aggregators


def _masked_company_keys() -> frozenset:
    """Aggregator names as comparison keys, for "is this posting's employer masked?" checks.

    Normalized (`normalize_org`) rather than merely lowercased, so the badge and
    the Masked filter recognize a board that respells itself — "Remote Hunter" is the same
    middleman as "RemoteHunter". The scorer already compared this way; an exact match here
    meant a rename silently un-badged every new posting from that board while the scoring
    side carried on working, which is the hardest kind of mismatch to notice."""
    return frozenset(k for a in _aggregators() if (k := normalize_org(a.name)))


# The columns aggregator_siblings may compare `holding` against. Named, not interpolated
# from a caller's string, because it goes into the SQL text.
_SIBLING_COLUMNS = ("company_actual", "posting_url", "application_url")


def aggregator_siblings(db: sqlite3.Connection, job_id: str, holding: "str | None" = None,
                        masked_names: "frozenset | None" = None,
                        column: str = "company_actual") -> list[str]:
    """Group members that are the SAME aggregator's listing of this job and still masked.

    One job routinely arrives several times through one aggregator (a re-list, a second feed
    carrying the same repost), and every copy hides the same employer behind the same name.
    So once the user has done the work of finding out who is really hiring, every sibling
    labelled with that same aggregator learns it too, instead of each one needing its own
    paste of its own URL.

    Three deliberate narrowings, because a fuzzy group is a guess and this writes an override:

    * **Same scraped company only.** A group may also hold the employer's own ATS posting, or
      a DIFFERENT aggregator's repost. Those are genuinely distinct postings that merely
      matched; copying across them would stake the fuzzy matcher's accuracy on a field the
      scorer reads. Two rows both labelled "Haystack" are near-certainly one Haystack listing.
    * **Aggregators only.** The scraped name has to be a configured aggregator — i.e. not a
      real employer at all. Fanning a correction out across same-employer rows would be a
      different (and much broader) feature.
    * **Un-overridden only** (``holding=None``, the default). An existing company_actual is
      somebody's deliberate answer and is never clobbered. Passing a value instead selects
      the siblings currently carrying exactly it — which is how clearing an override takes it
      back off the rows that got it from this fan-out, and only those.

    ``column`` is the override being fanned out. The employer is the original case; the two
    stored links (posting_url, application_url) use the same rule for the same reason — two
    copies of one aggregator's listing are one listing, so they lead to the same pages.
    """
    if column not in _SIBLING_COLUMNS:
        raise ValueError(f"not a fan-out column: {column}")
    keys = _masked_company_keys() if masked_names is None else masked_names
    row = db.execute("SELECT company FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    if not row:
        return []
    name = str(row["company"] or "").strip()
    if name.lower() not in keys:
        return []
    others = [j for j in group_member_ids(db, job_id) if j != job_id]
    if not others:
        return []
    holes = ",".join("?" * len(others))
    # `holding` is NULL for the set case (only un-overridden siblings are eligible) and the
    # outgoing value for the clear case (only siblings still carrying it are taken back).
    # `IS` rather than `=` so the NULL case compares the way SQL's NULL semantics don't.
    return [r["job_id"] for r in db.execute(
        f"SELECT job_id FROM jobs WHERE job_id IN ({holes}) "
        f"AND {column} IS ? AND lower(trim(company)) = ?",
        (*others, holding, name.lower()),
    ).fetchall()]

SORTABLE_COLS = {
    "title", "company", "location", "salary_min",
    "status", "applied_at", "posted_date", "first_seen",
}
DEFAULT_SORT          = "first_seen"
DEFAULT_DIR           = "desc"
DEFAULT_VIEW          = "grouped"
DEFAULT_STATUS_FILTER = "active"

STATUSES = [
    # 'bulkskipped' is the "Catch up" status: skipped EN MASSE, without being read. It's a third
    # skip flavour rather than a reuse of either neighbour because both would misbehave. 'skipped'
    # means "I read it and passed" — the Skipped filter exists to revisit those decisions, and
    # burying a few hundred unread postings there makes that useless. And an 'autoskipped' job
    # scoring above the auto-skip threshold is promoted straight back to 'new' by any rescore that
    # selects it (rescore_viability.should_unskip), so a caught-up pile would resurrect itself —
    # and `--autoskipped` would pay for a scoring call on every one of them to do it.
    "new", "skipped", "autoskipped", "bulkskipped", "reviewing", "deferred",
    "applied", "rejected", "ghosted", "interviewing", "offered",
    "withdrawn", "closed",
]

# Status buckets that drive applied_at when status changes, kept in one place so the per-job
# and bulk status routes (and the manual-add stamp) all agree. "Early" statuses mean no
# application has been submitted, so moving into one CLEARS applied_at. The "applied family"
# statuses all imply an application went out; moving into any of them STAMPS applied_at with
# now() — but only when it's still empty, so a real application date is never overwritten by a
# later toggle (e.g. applied→interviewing keeps the original date). This fills the gap where a
# job that reaches the family by a path that never stamped (e.g. new→interviewing directly, or
# an applied step after the date was cleared) would otherwise sit at applied_at=NULL forever.
_EARLY_STATUSES = ("new", "reviewing", "deferred", "skipped", "autoskipped", "bulkskipped")
_APPLIED_FAMILY = ("applied", "rejected", "ghosted", "interviewing", "offered", "withdrawn")


def _sql_str_list(values: "tuple[str, ...]") -> str:
    """Render our own status-bucket tuples as a SQL `('a', 'b')` literal list for an IN clause.
    Only ever called on the module constants above (never user input), so plain quoting is safe."""
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


# Shared applied_at recomputation for a status change, parameterized by the NEW status (the two
# `?` are both the new status). Order: clear for early statuses; else stamp now() when entering
# the applied family with no date yet; else keep the existing date. Both status routes embed it.
_APPLIED_AT_CASE_SQL = (
    "CASE "
    f"WHEN ? IN {_sql_str_list(_EARLY_STATUSES)} THEN NULL "
    f"WHEN applied_at IS NULL AND ? IN {_sql_str_list(_APPLIED_FAMILY)} THEN CURRENT_TIMESTAMP "
    "ELSE applied_at END"
)

# Manual work-arrangement override options (self-explanatory phrasings sent verbatim to
# the viability scorer — see viability._work_arrangement). The preview panel serves these
# to its dropdown via /job/<id>; the endpoint validates against this exact set.
# The last two are the odd ones out: neither is a work-style the scorer reasons about, both are
# deterministic "POOR geography" flags (see viability.manual_geo_poor_flag) — one for remote roles
# restricted to states the candidate can't be in, one for a posting the feed put in the wrong
# place entirely (the classic "Washington, United States" that means Seattle, not DC). They're
# kept in this list so they ride the same dropdown + validation path, and listed last so the real
# arrangements stay together at the top of the menu.
WORK_ARRANGEMENTS = ["On-site", "Hybrid", "Fully remote", "Remote (hybrid if near an office)",
                     GEO_UNSUPPORTED_ARRANGEMENT, GEO_BAD_FEED_LOCATION]

STATUS_COLORS = {
    # 'new' gets the brighter cyan (info) so "jobs I still need to look at" stand out most;
    # 'applied' takes the calmer blue (primary). Swapped deliberately — see below.
    "new":          "info",
    "reviewing":    "secondary",
    # "deferred" is parked-but-alive; a custom purple accent keeps it visually distinct
    # from the grey "reviewing"/"withdrawn"/"ghosted". status_color is only used for the
    # status-select left-border accent (see applySelectColor in jobs.html), never as a
    # Bootstrap text-bg-* badge, so a non-Bootstrap token is safe here.
    "deferred":     "deferred",
    "applied":      "primary",
    "interviewing": "warning",
    "offered":      "success",
    "rejected":     "danger",
    "withdrawn":    "secondary",
    "skipped":      "dark",
    "autoskipped":  "dark",
    "bulkskipped":  "dark",
    "ghosted":      "secondary",
    "closed":       "dark",
}

SOURCE_NAMES = {
    "linkedin":   "LinkedIn",
    "careersite": "Career Sites",
    "manual":     "Manual",
}

# Bootstrap badge classes for the Source column, one distinct color per source.
# Unknown sources fall back to the careersite style.
SOURCE_BADGE_CLASSES = {
    "linkedin":   "bg-primary",
    "careersite": "bg-info text-dark",
    # A distinct purple (custom .source-manual class in base.html): unused by the other source
    # or label badges, and legible in both themes — bg-dark blended into the dark page bg.
    "manual":     "source-manual",
}
SOURCE_BADGE_DEFAULT = "bg-info text-dark"

# Lens ("search") tag colors for the combined all-searches view's Search column. Deliberately
# NOT the semantic Bootstrap palette (primary/info/success/warning/danger) the status/viability/
# source badges already own — a lens is a category, not a rating, so these are neutral, distinct
# hues. All are dark enough to carry white text (≥ ~4.5:1), so the badge is theme-independent.
# Assigned by each search's position in the config manifest (stable → a lens keeps its color), and
# the list cycles if there are more searches than colors. See _lens_colors().
_LENS_PALETTE = (
    "#34568b",  # slate blue
    "#6b4c9a",  # muted purple
    "#94571a",  # burnt orange
    "#146b5e",  # deep teal
    "#9c3559",  # rose
    "#445a94",  # indigo slate
    "#7a6a00",  # dark olive
    "#3f6e33",  # forest green
)

GROUP_VARIED = "(varied)"  # Displayed whenever a grouped field differs across sub-rows.

VIABILITY_COLORS = {
    "high":   "success",
    "medium": "warning",
    "low":    "danger",
}

# Status predicates reference the per-lens jss.status (every listing query joins job_search_state).
STATUS_FILTERS = {
    "new":       ("New",       "jss.status = 'new'"),
    "reviewing": ("Reviewing", "jss.status = 'reviewing'"),
    # Parked-but-alive: on the radar to mention to recruiters, but not being acted on.
    # Deliberately NOT in the Active exclusion list below, so it also shows in Active.
    "deferred":  ("Deferred",  "jss.status = 'deferred'"),
    "active":    ("Active",    "jss.status NOT IN ('skipped', 'autoskipped', 'bulkskipped', "
                               "'rejected', 'withdrawn', 'ghosted', 'closed')"),
    "applied":   ("Applied",   "jss.status IN ('applied', 'interviewing', 'offered', 'ghosted')"),
    "interview": ("Interview Process", "jss.status IN ('interviewing', 'offered')"),
    # Ghosted counts as a presumptive rejection (applied, no response, auto-aged out), so
    # it's included here alongside explicit rejections. It also still shows under Applied.
    "rejected":  ("Rejected",  "jss.status IN ('rejected', 'ghosted')"),
    # Manually skipped only (NOT 'autoskipped', which is the low-viability auto-decision) —
    # the point is to revisit *my own* skip decisions, e.g. pair with the High viability
    # filter to reconsider a strong role I passed on. Autoskipped jobs are always low
    # viability, so folding them in would only add noise to that pairing.
    "skipped":   ("Skipped",   "jss.status = 'skipped'"),
    # The catch-up pile: postings buried by "Catch up" without being read. Kept out of Skipped
    # (above) so that filter keeps meaning "skips I decided on", and offered as a filter of its own
    # because a catch-up is a bankruptcy declaration, not a verdict — pair it with the High
    # viability filter to mine the pile for anything that deserved a second look.
    "bulkskipped": ("Caught up", "jss.status = 'bulkskipped'"),
    "all":       ("All",       None),
}

# ── Weekly job-hunt-contact report ───────────────────────────────────────────
# Status transitions that represent an actual *contact* between the candidate and an
# employer — me initiating (withdrawing), the employer advancing the process, or the
# employer actively ending it. The application itself is a contact too, sourced from
# applied_at (not history) so it also covers jobs migrated before history existed.
# 'ghosted' is deliberately excluded: it's auto-inferred silence (the *absence* of a
# response), not a contact event. Backs the report VA unemployment can request.
CONTACT_STATUSES = {"interviewing", "offered", "rejected", "withdrawn"}
# Status-history note prefixes marking a *propagated* transition — a matched-group
# duplicate adopting the group's already-decided status when it's linked or re-ingested,
# or a migration backfill — not a fresh contact. Excluded from the report so one
# withdrawal/rejection isn't recounted once per posting in the group (each propagation
# lands at its own later timestamp, so the (ts, status) de-dup alone won't catch them).
_PROPAGATED_STATUS_NOTES = ("inherited from canonical", "reconstructed from canonical")
CONTACT_LABELS = {
    "applied":      "Applied",
    "interviewing": "Interviewing",
    "offered":      "Offer",
    "rejected":     "Rejected",
    "withdrawn":    "Withdrew",
}
# The report buckets contacts into Sun→Sat calendar weeks in the server's *local*
# timezone (where the candidate lives), so evening activity isn't misfiled into the
# next day's UTC date.

# Effective salary range. When a manual override (salary_*_actual) is set, that pair
# IS the salary — a blank bound is open-ended (e.g. "$175k+"). Coalescing each bound
# independently with the feed would mix an overridden min with a stale feed max (e.g.
# "$175k – $120k"), so resolve the override as an all-or-nothing pair. The override is
# per-lens (jss.salary_*_actual); the feed bounds are shared (jobs.salary_*). Every query
# using these joins job_search_state as `jss` (see _jss_join).
_SAL_OVERRIDDEN = "(jss.salary_min_actual IS NOT NULL OR jss.salary_max_actual IS NOT NULL)"
EFF_SALARY_MIN = f"(CASE WHEN {_SAL_OVERRIDDEN} THEN jss.salary_min_actual ELSE salary_min END)"
EFF_SALARY_MAX = f"(CASE WHEN {_SAL_OVERRIDDEN} THEN jss.salary_max_actual ELSE salary_max END)"


def effective_salary(row: dict) -> tuple[int | None, int | None]:
    """(min, max) after applying any manual override (the Python counterpart of
    EFF_SALARY_MIN/MAX). The override pair wins whole when either bound is set."""
    if row.get("salary_min_actual") is not None or row.get("salary_max_actual") is not None:
        return row.get("salary_min_actual"), row.get("salary_max_actual")
    return row.get("salary_min"), row.get("salary_max")


def _root_pref(col: str, agg: str = "MIN") -> str:
    """SQL for a grouped-header column that should reflect the canonical *root's* value.

    The header row's identity columns (title, company, status, salary) are used to SORT the
    grouped view, and their display shows the root's value — so sorting must order by the
    canonical root too, not by an arbitrary member picked by MIN(). Within each
    COALESCE(canonical_id, jobs.job_id) group the root is the row with canonical_id IS NULL, so
    MAX(CASE WHEN canonical_id IS NULL THEN col END) isolates its value (NULL for members,
    which the aggregate skips). Falls back to the plain group aggregate when the root row is
    filtered out of the current view (e.g. a closed root under an active member), mirroring
    _root_sub_row's fallback so sort and display stay in step. Applies to salary too — the
    grouped cell shows the root's band (not a synthetic MIN-low/MAX-high envelope across the
    group), so its comp-search range and column sort track that same root band.

    NOT for the date columns: 'first seen'/'first posted' are semantically MIN (the group was
    first seen/posted on its earliest member's date), so those stay plain MIN() in both
    display and sort — see _group_earliest_date."""
    return f"COALESCE(MAX(CASE WHEN canonical_id IS NULL THEN {col} END), {agg}({col}))"


# ── Per-lens state join ──
# Every list/count/employer/stats query joins the current search's job_search_state row as
# `jss`, so status / viability / salary+geo overrides come from the lens rather than the dormant
# jobs.* columns of the same name. The search id is validated against the configured searches
# before it reaches here (see _current_search_id), so inlining it as a literal is injection-safe
# and leaves the existing {where}/params threading untouched.
# Display-only pseudo-lens: the combined "all searches" listing. It is a READ/VIEW mode only —
# never a write target (see _current_search_id / _current_view_id). Chosen to collide with no real
# search id (config ids can't contain the leading/trailing dunder shape a user would type).
ALL_SEARCHES = "__all__"


def _jss_join(search_id: str) -> str:
    # ALL_SEARCHES joins EVERY per-lens row unfiltered, so a job that belongs to N searches yields
    # N rows — the (job_id, search_id) tuple becomes the row identity. Callers using this mode must
    # render flat (grouping is global but membership is per-lens, so a canonical group can straddle
    # searches) and must never treat it as a write target. A concrete id keeps the single-lens
    # filter. search_id is validated to a configured id or the ALL_SEARCHES literal before it
    # reaches here (see _current_view_id), so inlining it is injection-safe.
    if search_id == ALL_SEARCHES:
        return "JOIN job_search_state jss ON jss.job_id = jobs.job_id"
    return (f"JOIN job_search_state jss ON jss.job_id = jobs.job_id "
            f"AND jss.search_id = '{search_id}'")


# Per-lens columns, aliased to their canonical names and placed FIRST in a SELECT so they
# shadow the dormant jobs.* columns of the same name (sqlite3.Row and dict(row) both take the
# first match). process_job_row/build_grouped_job then read status/viability/salary_*_actual/
# geo_fit exactly as before, now sourced from the lens.
_JSS_COLS = (
    "jss.status AS status, jss.applied_at AS applied_at, jss.viability AS viability, "
    "jss.viability_reason AS viability_reason, jss.viability_factors AS viability_factors, "
    "jss.viability_prompt_hash AS viability_prompt_hash, jss.needs_rescored AS needs_rescored, "
    "jss.salary_min_actual AS salary_min_actual, jss.salary_max_actual AS salary_max_actual, "
    "jss.salary_currency_actual AS salary_currency_actual, jss.geo_fit_actual AS geo_fit_actual, "
    # The owning lens of this row. In single-lens mode it's a constant (the joined search);
    # in the combined ALL_SEARCHES view it distinguishes the (job, search) tuples of one job.
    # Templates read it to label each row and to carry the correct write target for per-lens edits.
    "jss.search_id AS search_id"
)

# Functions (not frozen globals) so they track live config edits — a search added/renamed in
# config.toml is valid / re-colored on the next request without an app restart.
def _valid_search_ids() -> set[str]:
    return {s.id for s in current_config().searches}


# Stable lens→color assignment for the combined view's Search tags: each configured search keyed to
# a palette entry by its manifest position (cycling if there are more searches than colors).
def _lens_colors() -> dict[str, str]:
    return {s.id: _LENS_PALETTE[i % len(_LENS_PALETTE)]
            for i, s in enumerate(current_config().searches)}


# At or below this many configured searches the navbar shows them as a row of buttons; above it,
# the picker falls back to the dropdown. A row stops being scannable — and starts wrapping the
# navbar — well before the names run out of space, so this is a layout limit, not a data one.
LENS_BUTTON_MAX = 5
# Exposed as a Jinja global rather than passed per-render: base.html is the shared layout, so a
# page that renders the picker must not be able to forget it and silently get the wrong shape.
app.jinja_env.globals["lens_button_max"] = LENS_BUTTON_MAX


def new_counts_by_lens(db: sqlite3.Connection) -> "dict[str, int]":
    """Per-lens count of `new` (unreviewed) postings, keyed by search id and zero-filled for every
    configured search.

    Badges the lens buttons so the unreviewed work is visible without switching lens to go looking
    for it. One grouped query rather than one per lens, since this runs on every listing render.
    Restricted to configured searches on purpose: a renamed or removed lens can leave orphan
    job_search_state rows behind, and a count for a lens with no button to click is just noise.

    Counted in JOBS, not postings: a fuzzy-match group is one row of the list however many
    postings it holds, so five reposts of one role badge as 1 — the number of rows the New
    filter shows, which is the run bar's rule too (_new_rows_between). A group counts while
    any of its members is `new` in that lens, as the list shows it. Members are grouped by
    COALESCE(canonical_id, job_id), the list's own key, so the two can't disagree about what
    a group is.
    """
    counted = {r["search_id"]: r["n"] for r in db.execute(
        "SELECT jss.search_id, COUNT(DISTINCT COALESCE(j.canonical_id, j.job_id)) AS n "
        "FROM job_search_state jss JOIN jobs j ON j.job_id = jss.job_id "
        "WHERE jss.status = 'new' GROUP BY jss.search_id").fetchall()}
    return {s.id: counted.get(s.id, 0) for s in current_config().searches}


def _current_search_id() -> str:
    """The search ("lens") the current request operates on: a validated ``search`` param (query
    string, or form body so POST actions carry it), else the default/first search. The result is
    always a configured id, so it's safe to inline into _jss_join. Falls back to the default
    outside a request context (e.g. a unit test calling process_job_row directly)."""
    if has_request_context():
        # Precedence: an explicit ?search= / form field wins; else the sticky lens cookie the
        # index route sets when you switch lenses (so POST actions from the page — which don't
        # carry the param — still target the lens you're viewing). Always validated.
        sid = (request.args.get("search") or request.form.get("search")
               or request.cookies.get("search") or "")
        if sid in _valid_search_ids():
            return sid
    return current_config().default_search().id


def _current_view_id() -> str:
    """The lens the main LISTING renders — like _current_search_id, but also honours the
    ALL_SEARCHES sentinel (the combined, read-only all-searches view).

    Only the jobs list uses this, and only in a multi-search setup: a single-search config has
    nothing to combine, so it always collapses to the concrete lens. Deliberately NOT used to
    resolve any write target — writes always go through _current_search_id (which rejects the
    sentinel and falls back to a concrete lens), and per-row edits in the combined view carry
    their own explicit search id so they never depend on that fallback."""
    if current_config().is_multi_search and has_request_context():
        sid = (request.args.get("search") or request.form.get("search")
               or request.cookies.get("search") or "")
        if sid == ALL_SEARCHES:
            return ALL_SEARCHES
    return _current_search_id()


# Grouped header query — one row per canonical group.
# Jobs linked via canonical_id are grouped together; others are their own group.
GROUPED_HEADERS = f"""
    SELECT COALESCE(canonical_id, jobs.job_id) AS group_key,
           {_root_pref("COALESCE(title_actual, title)")} AS title,
           {_root_pref("COALESCE(company_actual, company)")} AS company_eff,
           COUNT(*)             AS location_count,
           MIN(jobs.first_seen) AS first_seen,
           MIN(posted_date)     AS posted_date,
           {_root_pref(EFF_SALARY_MIN)} AS salary_min,
           {_root_pref(EFF_SALARY_MAX, "MAX")} AS salary_max,
           MIN(salary_currency) AS salary_currency,
           {_root_pref("jss.status")}      AS status,
           MIN(source)          AS source,
           MAX(source)          AS source_max
    FROM jobs {{join}} {{where}}
    GROUP BY COALESCE(canonical_id, jobs.job_id)
    {{order}}
    LIMIT ? OFFSET ?
"""
GROUPED_COUNT = "SELECT COUNT(*) FROM (SELECT 1 FROM jobs {join} {where} GROUP BY COALESCE(canonical_id, jobs.job_id))"
FLAT_COUNT    = "SELECT COUNT(*) FROM jobs {join} {where}"
FLAT_SELECT   = f"SELECT {_JSS_COLS}, jobs.* FROM jobs {{join}} {{where}} {{order}} LIMIT ? OFFSET ?"

# ── Employer grouping ──
# Effective company name: the override (company_actual) wins over the scraped company.
EMPLOYER_EXPR = "COALESCE(company_actual, company)"

# Page of distinct employers, A–Z. Two variants keep the employer set consistent
# with how jobs get assigned to an employer below (see scoped fetches in index()):
#   - flat mode:    one employer per raw posting's effective company.
#   - grouped mode: each canonical group filed under its MIN(effective company),
#                   so a fuzzy group spanning two company names belongs to exactly one.
EMPLOYER_PAGE_FLAT = f"""
    SELECT {EMPLOYER_EXPR} AS employer
    FROM jobs {{join}} {{where}}
    GROUP BY {EMPLOYER_EXPR} COLLATE NOCASE
    ORDER BY employer COLLATE NOCASE {{dir}}
    LIMIT ? OFFSET ?
"""
EMPLOYER_COUNT_FLAT = f"""
    SELECT COUNT(*) FROM (
        SELECT 1 FROM jobs {{join}} {{where}}
        GROUP BY {EMPLOYER_EXPR} COLLATE NOCASE
    )
"""
EMPLOYER_PAGE_GROUPED = f"""
    SELECT employer FROM (
        SELECT MIN({EMPLOYER_EXPR}) AS employer
        FROM jobs {{join}} {{where}}
        GROUP BY COALESCE(canonical_id, jobs.job_id)
    )
    GROUP BY employer COLLATE NOCASE
    ORDER BY employer COLLATE NOCASE {{dir}}
    LIMIT ? OFFSET ?
"""
EMPLOYER_COUNT_GROUPED = f"""
    SELECT COUNT(*) FROM (
        SELECT 1 FROM (
            SELECT MIN({EMPLOYER_EXPR}) AS employer
            FROM jobs {{join}} {{where}}
            GROUP BY COALESCE(canonical_id, jobs.job_id)
        )
        GROUP BY employer COLLATE NOCASE
    )
"""

# Grouped-header fetch scoped to one employer. The employer predicate lives in
# HAVING (on the group's MIN effective company), NOT WHERE — so a fuzzy group
# spanning two companies appears whole under its assigned employer, never split.
GROUPED_HEADERS_EMP = GROUPED_HEADERS.replace(
    "GROUP BY COALESCE(canonical_id, jobs.job_id)\n    {order}",
    "GROUP BY COALESCE(canonical_id, jobs.job_id)\n    {having}\n    {order}",
)


def _migrate(conn: sqlite3.Connection) -> None:
    """Idempotent schema/data migrations. Run ONCE at startup (see _init_db), not
    per request, so that opening a connection never takes a write lock — readers
    stay lock-free in WAL even while ingestion/scoring holds the write lock.

    On an already-migrated DB this performs no writes: column guards short-circuit,
    CREATE … IF NOT EXISTS no-ops, and the data fix is gated behind a SELECT.
    """
    run_cols = [row[1] for row in conn.execute("PRAGMA table_info(scheduler_runs)").fetchall()]
    if run_cols and "chain" not in run_cols:
        # A fetch's "then score" intent, moved out of process memory (see ingest.SCHEMA).
        conn.execute("ALTER TABLE scheduler_runs ADD COLUMN chain INTEGER NOT NULL DEFAULT 0")
    if run_cols and "pid_created" not in run_cols:
        # The pid's start time, so a reused pid isn't taken for the run (see ingest.SCHEMA).
        conn.execute("ALTER TABLE scheduler_runs ADD COLUMN pid_created REAL")
    cols = [row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()]
    if "regions" in cols and "labels" not in cols:
        conn.execute("ALTER TABLE jobs RENAME COLUMN regions TO labels")
    if "linkedin_url" in cols and "job_url" not in cols:
        conn.execute("ALTER TABLE jobs RENAME COLUMN linkedin_url TO job_url")
    if "source" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN source TEXT NOT NULL DEFAULT 'linkedin'")
    state_cols = [row[1] for row in conn.execute("PRAGMA table_info(ingest_state)").fetchall()]
    if state_cols and "last_synced_at" not in state_cols:
        conn.execute("ALTER TABLE ingest_state ADD COLUMN last_synced_at TEXT")
    # One-time data fix: rename 'reviewed' → 'reviewing'. Gated on a read so it
    # doesn't take a write lock on every startup once the data is clean.
    if conn.execute("SELECT 1 FROM jobs WHERE status = 'reviewed' LIMIT 1").fetchone():
        conn.execute("UPDATE jobs SET status = 'reviewing' WHERE status = 'reviewed'")
    cols = [row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()]
    if "refreshed_at" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN refreshed_at TIMESTAMP")
    if "canonical_id" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN canonical_id TEXT")
    # Finding a group's members is `canonical_id = ?`, and the run bar asks it on every poll
    # (_new_rows_between). Here, after the ALTER, rather than in ingest.SCHEMA: on an old
    # database SCHEMA runs before the column exists. ingest.open_db does the same.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_canonical ON jobs(canonical_id)")
    cols = [row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()]
    if "viability" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN viability TEXT")
    if "viability_reason" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN viability_reason TEXT")
    if "viability_prompt_hash" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN viability_prompt_hash TEXT")
    # The scorer's self-reported factor breakdown (JSON array of {dimension, score, note}); NULL
    # for unscored jobs, older scores, and reject-list denials (no AI call). See viability.parse_factors.
    if "viability_factors" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN viability_factors TEXT")
    cols = [row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()]
    if "applied_at" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN applied_at TEXT")
        conn.execute(
            "UPDATE jobs SET applied_at = first_seen "
            "WHERE status IN ('applied','interviewing','offered','rejected','withdrawn','ghosted') "
            "AND applied_at IS NULL"
        )
    cols = [row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()]
    needs_history_bootstrap = "history" not in cols
    if needs_history_bootstrap:
        conn.execute("ALTER TABLE jobs ADD COLUMN history TEXT NOT NULL DEFAULT '[]'")
    cols = [row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()]
    if "company_actual" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN company_actual TEXT")
    if "title_actual" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN title_actual TEXT")
    if "salary_min_actual" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN salary_min_actual INTEGER")
    if "salary_max_actual" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN salary_max_actual INTEGER")
    if "needs_rescored" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN needs_rescored INTEGER NOT NULL DEFAULT 0")
    if "job_description_formatted" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN job_description_formatted TEXT")
    if "description_hash" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN description_hash TEXT")
    if "company_url" not in cols:
        # Employer's own site (from the feed's linkedin_org_url/domain_derived/
        # organization_url); populated at ingest by ingest.extract_company_url.
        conn.execute("ALTER TABLE jobs ADD COLUMN company_url TEXT")
    for col in ("posting_url", "application_url"):
        if col not in cols:
            # The two links a LinkedIn listing hides: the page its Apply button opens, and the
            # application itself. Entered by the user (or read off an aggregator page), never
            # by the feed, so ingest's refresh can't overwrite them the way it rewrites
            # apply_url. Deliberately NOT named *_actual: that suffix means "an override that
            # replaces the feed's value", read everywhere as COALESCE(x_actual, x), and these
            # replace nothing. The LinkedIn listing stays the listing.
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} TEXT")
    if "work_arrangement_actual" not in cols:
        # Manual override of the feed's ai_work_arrangement (e.g. recruiter says a role
        # is hybrid though the posting reads on-site); wins in viability scoring.
        conn.execute("ALTER TABLE jobs ADD COLUMN work_arrangement_actual TEXT")
    if "geo_fit_actual" not in cols:
        # Manual geographic-fit override (see viability.manual_geo_fit): the candidate
        # asserts the location is workable (ACCEPTABLE), skipping the billed location
        # sub-call and sparing the job the POOR→low clamp.
        conn.execute("ALTER TABLE jobs ADD COLUMN geo_fit_actual TEXT")
    if "description_actual" not in cols:
        # Manual paste-in full job description that supersedes a wrong/partial feed one
        # (see viability.effective_description). NULL = no override.
        conn.execute("ALTER TABLE jobs ADD COLUMN description_actual TEXT")
    if "description_truncated" not in cols:
        # Teaser-only careersite feed description (see ingest.feed_description_truncated).
        # Backfilled from stored raw JSON the one time it's added; whichever of app/ingest/
        # rescore migrates first both adds and populates it (needs a commit before the
        # backfill reads the new column).
        conn.execute("ALTER TABLE jobs ADD COLUMN description_truncated INTEGER NOT NULL DEFAULT 0")
        conn.commit()
        backfill_description_truncated(conn)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_description_hash ON jobs(description_hash)"
    )
    # File attachments: one physical file (attachment_id) linked to N jobs.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS job_attachments (
               job_id        TEXT NOT NULL,
               attachment_id TEXT NOT NULL,
               stored_name   TEXT NOT NULL,
               original_name TEXT NOT NULL,
               content_type  TEXT,
               size          INTEGER,
               uploaded_at   TEXT NOT NULL,
               PRIMARY KEY (job_id, attachment_id)
           )"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_attach_aid ON job_attachments(attachment_id)")
    # Company hotlist: employers the user is especially interested in. A new/reviewing job
    # from one is highlighted in the table. name_key is the lower-cased effective company
    # name (case-insensitive match); display_name keeps the casing it was starred under.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS company_hotlist (
               name_key     TEXT PRIMARY KEY,
               display_name TEXT NOT NULL,
               added_at     TEXT NOT NULL
           )"""
    )
    conn.commit()
    if needs_history_bootstrap:
        bootstrap_history(conn)
        conn.commit()
    # Per-lens state table (create + one-time backfill of the dormant per-lens jobs columns
    # into __default__ rows). Shared helper so app/ingest/rescore migrate it identically.
    ensure_job_search_state(conn)
    # Spend ledger (shared DDL in spend.py; app writes to it from the manual-add scorer and
    # reads it for the stats modal's All-lenses tab). Also renames the pre-Apify `ai_usage` table.
    spend.ensure_spend_ledger(conn)
    # One-time single→multi adoption (Path B only; no-op/warn-free for the single __default__
    # search). Writes at startup like the other migrations here — gated + idempotent.
    # A one-time, structural migration — reads the startup config (current_config() equals it at
    # import time, before any request); legacy adoption can't be reconfigured live anyway.
    cfg = current_config()
    # One-time pre-split→per-file transition: fold leftover __default__ state into
    # the search that declared adopts_legacy. Unconditional now — it used to be
    # gated on is_multi_search, which meant "this is the multi-FILE shape"; now that
    # every search lives in its own file, a SINGLE-lens install migrating from the
    # old shape has exactly the same legacy rows to re-tag. Gated + idempotent on a
    # read, so it is a no-op on an install that never had any.
    adopt_legacy(conn, cfg.adopter.id if cfg.adopter else None)


def _init_db() -> None:
    """Open a dedicated connection and run migrations once, at startup."""
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        # Before _migrate, which only ALTERs tables it assumes exist. A fresh install that
        # opens the UI before its first ./ingest.sh used to die here on `no such table: jobs`.
        ensure_schema(conn)
        _migrate(conn)
    finally:
        conn.close()


def register_sql_helpers(conn: sqlite3.Connection) -> sqlite3.Connection:
    """Expose `normalize_org` to SQL, so name matching is identical in Python and in a query.

    The masked-employer filter has to compare an employer against the configured aggregator
    names the SAME way `viability.is_job_board` does, and that comparison is deliberately
    loose (case, spacing and punctuation ignored). Reimplementing it as nested SQL `replace()`
    calls would drift the moment either side changed — and the drift is invisible, because
    both halves still "work", just on different inputs. A board that renames itself in the
    feed is exactly when that bites: RemoteHunter became "Remote Hunter" in November 2026 and
    the scorer kept recognizing it while an exact-match badge would silently stop.

    Any connection `build_where` output runs against needs this (tests included).
    """
    conn.create_function("normalize_org", 1, normalize_org, deterministic=True)
    return conn


# How long a request waits for SQLite's write lock before answering 503 "Database busy". A
# module constant, not a literal in get_db, so a test can hold the lock without waiting 5s for
# the refusal. The page's postRetryingBusy() retries a 503 from a commit-once route on top of it.
BUSY_TIMEOUT_MS = 5000


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        # WAL lets reads run concurrently with ingestion/scoring writes; busy_timeout
        # retries briefly on write-lock contention. Migrations run once at startup
        # (_init_db), so opening a connection here never takes a write lock.
        g.db.execute("PRAGMA journal_mode=WAL")
        g.db.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        register_sql_helpers(g.db)
    return g.db


# Run migrations once at import, before serving any request — EXCEPT in setup mode, where
# DB_PATH points beside a config that does not exist yet. Creating it there would leave a
# database next to no config at all, which the relocation flow already identifies as the
# dangerous state: an app that opens happily, serves every page and shows no jobs, with nothing
# saying why. `complete_setup` runs it the moment the wizard writes a loadable config — the same
# deferral `relocate_pinned` performs when a pinned path genuinely moves.
if not in_setup_mode():
    _init_db()


@app.errorhandler(sqlite3.OperationalError)
def handle_db_busy(e: sqlite3.OperationalError):
    """Turn the two *environmental* SQLite write failures into messages that name the cause.

    A locked DB means ingestion/scoring is mid-write. Reads stay lock-free in WAL, so this
    only affects writes; surface a clear, retryable message.

    A full disk gets its own answer because a bare 500 sends you hunting for an app bug. It's
    safe to be definite that nothing was saved: SQLITE_FULL aborts the entire transaction, not
    just the failing statement, so the request's writes are already rolled back — there is no
    half-applied state to reconcile. 507 Insufficient Storage is the honest status for it."""
    msg = str(e).lower()
    if "locked" in msg or "busy" in msg:
        return ("The database is busy — an ingestion or scoring run is in progress. "
                "Please try again in a moment.", 503)
    if "disk is full" in msg:
        return ("The database could not be written: the disk is full. Nothing from this "
                "request was saved — free some space and try again.", 507)
    raise e  # other operational errors fall through to the normal 500 handler


@app.teardown_appcontext
def close_db(e=None) -> None:
    """Close the per-request DB connection (opened lazily by get_db) at request end."""
    db = g.pop("db", None)
    if db is not None:
        db.close()


# ── Setup mode's guard ────────────────────────────────────────────────────────────────────
# One prefix, checked once per request, rather than a guard in each of ~80 route handlers. The
# asymmetry of the two failure modes is why: forgetting to EXEMPT a wizard route is a visible
# redirect loop you hit immediately, while forgetting to GUARD an ordinary one is a 500 against
# a config that isn't there — and the next route someone adds would inherit that silently. A
# test walks `url_map` and asserts the guard covers everything outside this prefix, so a new
# route is protected without anyone having to know this exists.
SETUP_PREFIX = "/initial-setup"


@app.before_request
def _require_setup():
    """In setup mode, bring a config live if one has arrived; otherwise send the request to the
    wizard. Inert on a working install (one `is None` test per request).

    `complete_setup()` is called HERE, rather than only from the wizard's final step, and that
    placement is the whole of a bug found by running the thing: setup mode is derived state, so
    something has to re-ask the question, and nothing did. A config written while the server was
    up — hand-edited, `--splitlenses` run in another terminal, the wizard's own last write — left
    the guard still redirecting, until some later request reached `current_config()`, whose
    `_reload_if_stale()` cleared setup mode deep inside a handler with `_init_db()` never having
    run. The result was a 500 and a brand-new `jobs.db` with no schema in it — the exact state
    `ensure_schema`-without-`_migrate` is called out for producing, only worse.

    So the transition happens at the earliest point of any request, before a handler can observe
    a config whose database does not exist yet. It is deliberately not inside `_reload_if_stale`:
    that is config machinery, reached from `current_config()` mid-render, and creating a database
    from there would be a surprise in a function whose job is to parse files.
    """
    if not in_setup_mode():
        return None
    if complete_setup():
        return None             # a config arrived; this request proceeds normally
    path = request.path
    if path.startswith(SETUP_PREFIX) or path.startswith("/static"):
        return None
    return redirect(url_for("initial_setup"))


def complete_setup() -> bool:
    """Bring a just-written config live, without a restart. Returns whether it worked.

    Called by the wizard's final step, once `config.toml` names a search. Two things have to
    happen in order and neither can wait for the next request: the config has to load (which
    clears setup mode and therefore the guard above), and the database has to be created —
    `_init_db` was deferred at import precisely so it would land here, on a path that now
    exists.

    This is `relocate_pinned`'s manoeuvre with the same justification (see `_repoint_pinned`):
    the web process holds nothing long-lived — connections are per-request on `flask.g`,
    `UPLOADS_DIR` is a join prefix, and the writer lock is taken by ingest and rescore, which
    are separate short-lived processes.

    The pinned paths are re-pointed for the same reason a relocation re-points them: until now
    they were a GUESS (the shipped defaults, since there was no config to read them from), and
    the config has now spoken. Via the wizard that is a no-op by construction — it writes the
    SHIPPED value of each key, verbatim, so the loaded value is the shipped default resolved
    against this same directory, exactly what was guessed. It is not a no-op for a config that arrived some other way, which
    is the case that needs it: without this the process would keep serving the guessed database
    while `config_drift()` raised a restart banner about a path nobody edited.

    An ENV-sourced path is skipped, for the same reason the relocation route refuses one
    outright: `JOBSEARCH_DB` makes the file value permanently inert, so re-pointing to it would
    silently move the process off the database it was told to use — and `_compute_drift` already
    skips env-sourced fields, so there is no banner to keep honest either.

    `_init_db` must run BEFORE anything serves: `ensure_schema` + `_migrate` is what makes a
    complete database, and the alternative discovered here was an empty file that the app opens
    happily and then 500s on.
    """
    _reload_if_stale()
    if in_setup_mode():
        return False
    for field in _PINNED_CONFIG_FIELDS:
        if _PINNED_STARTUP[field][1]:
            continue
        _repoint_pinned(field, getattr(_active_config, field))
    _init_db()
    return True


# ── The in-app scheduler ─────────────────────────────────────────────────────────────────
# The app fetches and scores on its own while it runs (scheduler.py); this is the glue. It is
# started from a request hook rather than at import so that the test suite, the tools and a
# bare `flask shell` never start a thread that spawns ingests: only `run_app.sh` sets
# JOBSEARCH_SCHEDULER=1. Under the debug reloader only the CHILD serves requests, so the
# reloader's parent never starts one either.
_scheduler: "scheduler.Scheduler | None" = None
_scheduler_guard = threading.Lock()
# Why this process isn't scheduling, when it isn't (another instance leads), and when it last
# tried — a second instance retries leadership once a minute, so closing the first hands over.
_scheduler_note: "str | None" = None
_scheduler_retry_at = 0.0


def _scheduler_config():
    """The config for the scheduler's thread, or None while there isn't one yet."""
    if in_setup_mode():
        return None
    try:
        return current_config()
    except ConfigError:
        return None


def _scheduler_watch(cfg) -> "scheduler.Watchlist | None":
    """The schedules worth fetching after, or None (→ the fallback interval) when the account
    can't be read. Fail-soft by construction: a scheduler that died on an Apify outage would
    stop fetching precisely when the fallback exists to keep it going."""
    try:
        details = apify_catalog.load_details(cfg.api_token, get_apify_catalog())
    except Exception:
        return None
    if details is None:
        return None
    return scheduler.watched_schedules(details, _apify_feeds(cfg))


def _scheduler_blocker() -> "str | None":
    """Why no run may start: the scripts would write a different database than the app reads.

    The scripts take the database from the config; the app from DB_PATH, which is pinned at
    startup and may come from JOBSEARCH_DB, which the scripts don't read. If those differ, the
    runs would be recorded in one database and fetch into another, and the writer lock (keyed
    on the database file) wouldn't serialise them against anything this app does.
    """
    cfg = _scheduler_config()
    if cfg is None:
        return "There's no usable configuration yet."
    if os.path.realpath(cfg.db_path) == os.path.realpath(DB_PATH):
        return None
    why = ("JOBSEARCH_DB points this app elsewhere, and the scripts don't read it"
           if "JOBSEARCH_DB" in os.environ else
           "db_path was changed in the config since the app started — restart it")
    return (f"Not starting a run: the scripts would write {cfg.db_path}, but this app is "
            f"reading {DB_PATH} ({why}).")


@app.before_request
def _ensure_scheduler():
    """Start this process's scheduler on its first request, when asked to and once there is a
    config. Registered AFTER `_require_setup`, so a config that has just arrived is live first."""
    global _scheduler, _scheduler_note, _scheduler_retry_at
    if (_scheduler is not None or os.environ.get("JOBSEARCH_SCHEDULER") != "1"
            or in_setup_mode() or time.time() < _scheduler_retry_at):
        return
    with _scheduler_guard:
        if _scheduler is not None:
            return
        s = scheduler.Scheduler(DB_PATH, str(_config_path), config=_scheduler_config,
                                watch=_scheduler_watch, precheck=_scheduler_blocker)
        if s.start():
            _scheduler, _scheduler_note = s, None
        else:
            _scheduler_note = ("Another copy of this app, using the same database, is running "
                               "the scheduler. Its Runs page has the controls.")
            _scheduler_retry_at = time.time() + 60


@app.after_request
def _rescore_edited(response):
    """Re-score, straight away, the jobs this request made stale (see `_note_stale`).

    After the request rather than inside each route, so no edit route can forget it and none
    can start a billed run for a change it then failed to commit: an error response launches
    nothing, and every route that marks a job stale commits before returning success. Fail-soft
    — a job that isn't re-scored now stays marked, which is exactly how every edit behaved
    before this, so nothing here may turn a saved edit into an error.

    The outcome goes back in an `X-Rescore` header ("queued" / "deferred"), which base.html's
    fetch hook reads: "queued" makes the run bar look sooner, "deferred" says why the score will
    wait for the scheduled run. A header rather than a body key because these routes answer in
    plain text, JSON and redirects alike.
    """
    stale = g.pop("stale_jobs", None) if has_request_context() else None
    if not stale or response.status_code >= 400:
        return response
    rescore = getattr(_scheduler, "rescore_edited", None)
    if rescore is None:
        return response
    try:
        outcome = rescore(stale)
    except Exception:
        return response
    if outcome:
        response.headers["X-Rescore"] = outcome
        if outcome == "deferred":
            response.headers["X-Rescore-Count"] = str(len(stale))
    return response


# ── The Runs page and the butter bar ─────────────────────────────────────────────────────

def _read_crontab() -> str:
    """`crontab -l`, or "" if there is none or it can't be read. Its own function so a test
    can supply one: the suite must never read the real user's crontab."""
    import subprocess
    try:
        out = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout if out.returncode == 0 else ""


_cron_memo: dict = {"lines": None, "read_at": 0.0}
# How long a crontab reading is reused on ordinary pages. Short enough that removing the line
# (the thing the notice asks for) clears the notice within minutes, with no restart; long
# enough that the butter bar's 30s poll and every page render don't each fork `crontab -l`.
CRON_RECHECK_SECONDS = 300


def cron_ingest_lines(*, fresh: bool = False) -> list[str]:
    """ACTIVE crontab lines that still run ingest.sh: a commented-out line runs nothing, so
    it doesn't count.

    With the scheduler on, such a line means two things do one job: harmless (whichever starts
    second finds the writer lock held and skips), but every skip is noise in a log, and the
    whole point of the scheduler is that there's no cron line to maintain. The app never edits
    the crontab — it's the user's file, and may hold lines for other things.

    Re-read every CRON_RECHECK_SECONDS, and always when `fresh` (the Runs page passes it, so
    going there to check after editing the crontab shows the truth at once). It used to be
    read once per process, so following the notice's own advice left it up until a restart.
    """
    if fresh or _cron_memo["lines"] is None or \
            time.time() - _cron_memo["read_at"] >= CRON_RECHECK_SECONDS:
        _cron_memo["lines"] = [ln.strip() for ln in _read_crontab().splitlines()
                               if "ingest.sh" in ln and not ln.lstrip().startswith("#")]
        _cron_memo["read_at"] = time.time()
    return _cron_memo["lines"]


def _scheduler_settings(cfg) -> dict:
    return dict((cfg.shared.get("scheduler") or {}) if cfg is not None else {})


def _run_label(kind: str, chain: bool, chain_id, trigger: "str | None" = None) -> str:
    if trigger == "edit":
        return "Re-scoring the jobs you edited"
    if kind == "ingest":
        return "Fetching new jobs, then scoring them" if chain else "Fetching new jobs"
    return "Scoring the jobs just fetched" if chain_id else "Scoring jobs"


# The rows a run added to the jobs LIST, per search — not the postings it stored. A posting
# is one row of the list only as part of its fuzzy-match group, so five reposts of one role
# are one new job, and a repost joining a group already on the list is none. And a row is new
# only while some member of it is still `new` in that search: one the scorer autoskipped was
# never something to look at. Membership is per search, so "first appeared" is the group's
# earliest `job_search_state.first_seen` in THAT search — a job already stored for one search
# and newly matched by another is new to the second. Only groups touched during the run are
# examined (`fresh`), which with idx_jobs_canonical keeps this cheap enough for the bar's
# 30-second poll. The CROSS JOINs are SQLite's way of fixing the join order, and they are
# what keeps it cheap: left to itself the planner prefers walking idx_jss_search, i.e. every
# row of the search once per fresh group. The root (job_id = g) and its members
# (canonical_id = g) are looked up separately so each gets its own index.
_NEW_ROWS_SQL = """
    WITH fresh AS (
        SELECT DISTINCT jss.search_id AS sid, COALESCE(j.canonical_id, j.job_id) AS g
        FROM job_search_state jss JOIN jobs j ON j.job_id = jss.job_id
        WHERE datetime(jss.first_seen) BETWEEN datetime(:start) AND datetime(:end)),
    members AS (
        SELECT f.sid, f.g, f.g AS job_id FROM fresh f
        UNION
        SELECT f.sid, f.g, m.job_id FROM fresh f CROSS JOIN jobs m ON m.canonical_id = f.g)
    SELECT sid, COUNT(*) AS n FROM (
        SELECT mb.sid
        FROM members mb
        CROSS JOIN job_search_state ms ON ms.job_id = mb.job_id AND ms.search_id = mb.sid
        GROUP BY mb.sid, mb.g
        HAVING MIN(datetime(ms.first_seen)) >= datetime(:start)
           AND MAX(ms.status = 'new' AND datetime(ms.first_seen) <= datetime(:end)))
    GROUP BY sid"""


def _new_rows_between(db, start: str, end: str) -> "dict[str, int]":
    """{search_id: new rows on its jobs list} for a run that ran from `start` to `end` (see
    _NEW_ROWS_SQL). Counted from the database at the moment of asking, so a fetch whose
    scoring is still to come reports what the list shows NOW, and the scoring that follows
    reports what it left. Not from parsing the log either: the log's wording is the scripts'
    to change, the table's columns are not."""
    return {r["sid"]: r["n"] for r in db.execute(_NEW_ROWS_SQL, {"start": start, "end": end})}


def _new_rows_report(db, start: str, end: str) -> "tuple[int, list]":
    """(total, [[search name, count], …]) for the bar. The breakdown is given only when more
    than one search is configured — each search is its own list, so "3 new" means nothing
    until it says WHERE — in manifest order, searches with nothing new left out. The total is
    the sum: a job two searches both match is a row to review on each."""
    counts = _new_rows_between(db, start, end)
    searches = current_config().searches
    per = [[s.name or s.id, counts[s.id]] for s in searches if counts.get(s.id)]
    # Restricted to configured searches, as the lens badges are: a removed search's rows are
    # on no list anyone can open.
    total = sum(n for _, n in per)
    return total, (per if len(searches) > 1 else [])


def run_status() -> dict:
    """What the butter bar and the Runs page say about runs right now. One function so the
    two can't disagree, and the bar's polling endpoint returns exactly this.

    `controls` is whether THIS process owns the slot (holds the scheduler's leader lock):
    another instance's run is shown, but its buttons are that instance's to press.
    """
    db = get_db()
    cfg = _scheduler_config()
    settings = _scheduler_settings(cfg)
    out = {"state": "idle", "run": None, "last": None, "controls": _scheduler is not None,
           "enabled": bool(settings.get("enabled", True)), "paused": False}
    try:
        out["paused"] = scheduler.is_paused(db)
        live = None
        if _scheduler is not None and _scheduler.runner.current:
            cur = _scheduler.runner.current
            live = db.execute("SELECT * FROM scheduler_runs WHERE id = ?", (cur["id"],)).fetchone()
            chain = bool(cur.get("chain"))
        else:
            live = db.execute("SELECT * FROM scheduler_runs WHERE ended_at IS NULL "
                              "ORDER BY id DESC LIMIT 1").fetchone()
            chain = False
        if live is not None:
            out["state"] = "running"
            out["run"] = {"id": live["id"], "kind": live["kind"], "trigger": live["trigger"],
                          "started_at": live["started_at"],
                          "label": _run_label(live["kind"], chain, live["chain_id"],
                                             live["trigger"])}
        elif out["paused"] and out["enabled"]:
            out["state"] = "paused"
        last = db.execute("SELECT * FROM scheduler_runs WHERE ended_at IS NOT NULL "
                          "AND outcome != 'skipped' ORDER BY id DESC LIMIT 1").fetchone()
        if last is not None:
            kind, counted = last["kind"], last
            # Scoring that a fetch chained is reported as ONE outcome with the fetch's count:
            # "fetched and scored, 37 new" is what someone watching wanted to know, and the
            # scoring run alone has no new jobs to report.
            if kind == "rescore" and last["chain_id"]:
                parent = db.execute("SELECT * FROM scheduler_runs WHERE id = ?",
                                    (last["chain_id"],)).fetchone()
                if parent is not None:
                    kind, counted = "chain", parent
            out["last"] = {"id": last["id"], "kind": kind, "outcome": last["outcome"],
                           "trigger": last["trigger"],
                           "ended_at": last["ended_at"],
                           "new_jobs": None, "new_by_search": []}
            if kind in ("ingest", "chain"):
                (out["last"]["new_jobs"],
                 out["last"]["new_by_search"]) = _new_rows_report(db, counted["started_at"],
                                                                  counted["ended_at"])
    except sqlite3.OperationalError:
        pass            # a database from before the scheduler tables: nothing to report
    return out


@app.context_processor
def inject_run_status() -> dict:
    """The butter bar's first paint, rendered server-side so it is there before any polling,
    plus the cron notice. Fail-soft: a status bar must never be why a page 500s."""
    if in_setup_mode():
        return {"run_bar": None, "cron_lines": []}
    try:
        status = run_status()
        cfg = _scheduler_config()
        cron = (cron_ingest_lines() if _scheduler_settings(cfg).get("enabled", True)
                else [])
        return {"run_bar": status, "cron_lines": cron}
    except Exception:
        return {"run_bar": None, "cron_lines": []}


def _no_slot():
    return jsonify({"error": _scheduler_note or (
        "This app isn't running the scheduler, so it can't start or stop runs. Start it with "
        "./run_app.sh.")}), 409


@app.get("/runs")
def runs_page():
    cfg = current_config()
    db = get_db()
    due = _scheduler.last_due if _scheduler is not None else None
    return render_template(
        "runs.html", status=run_status(), runs=scheduler.last_runs(db, 50),
        due=due, settings=_scheduler_settings(cfg), note=_scheduler_note,
        problem=_scheduler.last_problem if _scheduler is not None else None,
        cron_lines=cron_ingest_lines(fresh=True),
        searches=[{"id": s.id, "name": s.name} for s in cfg.searches],
        statuses=rescore_viability_statuses(), scopes=scheduler.RESCORE_SCOPES)


def rescore_viability_statuses() -> tuple:
    import rescore_viability
    return rescore_viability.VALID_STATUSES


@app.get("/runs/status")
def runs_status():
    return jsonify(run_status())


@app.get("/runs/<int:run_id>/log")
def runs_log(run_id: int):
    """One run's output from byte `from` on. Polled by the page while the run is live."""
    row = get_db().execute("SELECT * FROM scheduler_runs WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        abort(404)
    if not row["log_path"]:
        return jsonify({"text": "", "next": 0, "done": True, "gone": False,
                        "note": "This run didn't start, so it wrote nothing."})
    try:
        offset = max(0, int(request.args.get("from", 0)))
    except ValueError:
        offset = 0
    got = scheduler.read_log_slice(row["log_path"], row["log_inode"], row["log_start"] or 0,
                                   row["log_end"] if row["ended_at"] else None, offset)
    if got is None:
        return jsonify({"text": "", "next": offset, "done": True, "gone": True,
                        "note": "This run's log has since been rotated away."})
    data, nxt, done = got
    return jsonify({"text": data.decode("utf-8", "replace"), "next": nxt,
                    "done": done or bool(row["ended_at"]) and not data, "gone": False})


@app.post("/runs/ingest")
def runs_ingest():
    """Run full ingestion now: fetch, then score — the scheduled chain, on demand."""
    if _scheduler is None:
        return _no_slot()
    res = _scheduler.runner.launch("ingest", "manual", reason="started from the Runs page",
                                   chain=True)
    return _launch_reply(res)


def _launch_reply(res):
    if res.refused:
        return jsonify({"error": res.refused}), 409
    if res.skipped:
        return jsonify({"error": "Another run (cron, or a script started by hand) is already "
                                 "going, so this one was skipped.", "run_id": res.run_id}), 409
    return jsonify({"run_id": res.run_id})


@app.post("/runs/rescore")
def runs_rescore():
    """Run rescore now. Plain = exactly the scheduled run, launched at once. Via the options
    dialog (even with nothing changed),
    the first call returns the PLAN (per-search counts, the cost where a rate is known, and a
    warning per costly switch) and launches nothing; only `confirm: true` launches.

    The count is `rescore_viability.count_selection` — the run's own selection function —
    over the live database, and the rate is `spend.viability_cost_per_job`, which returns
    None rather than a guess: a made-up figure on a spend dialog reads like a measured one.
    """
    if _scheduler is None:
        return _no_slot()
    body = request.get_json(silent=True) or {}
    cfg = current_config()
    parsed = scheduler.rescore_argv(body.get("options") or {}, [s.id for s in cfg.searches])
    if isinstance(parsed, str):
        return jsonify({"error": parsed}), 400
    flags, selection, warnings = parsed
    # Only the plain button (`plain: true`) skips the plan. The options dialog always asks for
    # one first, even with nothing changed, so "How many jobs is that?" can never start a run.
    if body.get("plain") and not flags:
        return _launch_reply(_scheduler.runner.launch("rescore", "manual",
                                                      reason="started from the Runs page"))
    if not body.get("confirm"):
        return jsonify({"plan": _rescore_plan(cfg, body.get("options") or {}, selection,
                                              warnings)})
    return _launch_reply(_scheduler.runner.launch("rescore", "manual", flags=flags,
                                                  reason="started from the Runs page, with "
                                                         "options"))


def _rescore_plan(cfg, options: dict, selection: dict, warnings: list) -> dict:
    import rescore_viability
    db = get_db()
    target = options.get("search") or ""
    rows, total, cost, priced = [], 0, 0.0, True
    for s in cfg.searches:
        if target and s.id != target:
            continue
        if not (s.config.get("viability") or {}).get("enabled", False):
            rows.append({"id": s.id, "name": s.name, "count": 0, "note": "scoring is off"})
            continue
        n = rescore_viability.count_selection(db, s.config, s.id, **selection)
        rate = spend.viability_cost_per_job(db, s.id)
        if n and rate is None:
            priced = False
        rows.append({"id": s.id, "name": s.name, "count": n,
                     "cost": round(n * rate, 2) if rate is not None else None})
        total += n
        cost += n * (rate or 0)
    cost_out = round(cost, 2) if priced else None
    big = total > scheduler.BIG_RESCORE_JOBS or (cost_out or 0) > scheduler.BIG_RESCORE_USD
    if big:
        button = f"Score {total:,} jobs" + (f", about ${cost_out:,.2f}" if cost_out else "")
    else:
        button = "Score them" if total else "Nothing to score"
    return {"searches": rows, "total": total, "cost": cost_out, "warnings": warnings,
            "big": big, "button": button}


@app.post("/runs/<int:run_id>/abort")
def runs_abort(run_id: int):
    if _scheduler is None:
        return _no_slot()
    why = _scheduler.runner.abort(run_id)
    if why:
        return jsonify({"error": why}), 409
    return jsonify({"ok": True})


@app.post("/runs/pause")
def runs_pause():
    """Pause scheduled runs. Allowed from any instance: it's a database flag, and pausing
    BEFORE a restart is exactly when someone wants it."""
    scheduler.set_paused(get_db(), True)
    return jsonify({"ok": True})


@app.post("/runs/resume")
def runs_resume():
    scheduler.set_paused(get_db(), False)
    return jsonify({"ok": True})


# ── The first-run wizard ──────────────────────────────────────────────────────────────────
# Four steps, real URLs, real writes — not client-side panes, because the WRITE is the
# progress. There is no session, no marker key and no progress record: each step verifies and
# writes `config.toml`, and the step you land on is derived from what the file already says.
# That is what makes "come back later and resume, pre-populated" fall out for free, and it is
# the answer to the hard part — telling "the wizard never finished" from "this config is just
# thin" — because there is no second source of truth that could disagree with the file.
#
# It works because of an ordering fact, checked against the real loader rather than assumed
# (`tests/test_first_run.py`): an otherwise-empty config beside the shipped `.DEFAULT` files
# fails on EXACTLY ONE thing, no `[[searches]]`. So with credentials written first and the
# search last, the config loads if and only if the wizard finished.
#
# A `[setup] completed = true` marker was considered and rejected: every existing install
# lacks it (so it cannot be the gate), it is state that can disagree with reality, and the
# loader already answers the only question that matters.

_APIFY_ME = f"{apify_catalog.APIFY_BASE}/users/me"


def _canonical_text() -> str:
    """What `config.toml` says, or the skeleton it is about to be — never a missing file.

    Step one may legitimately write nothing (no Apify account yet), so a later step cannot
    assume a file exists. The skeleton is what would have been written anyway, which is also
    why its bare `[basics]` header matters here: see `config.new_canonical_text`.
    """
    try:
        return _config_path.read_text(encoding="utf-8")
    except OSError:
        return new_canonical_text(_config_path.parent)


def _write_setup_keys(changes: "dict[tuple[str, str], str | None]") -> "str | None":
    """Set these keys in `config.toml`, verifying what can be verified. Error message or None.

    Steps one and two deliberately leave a config that still does not load — that is the whole
    point of the write order — so neither `verify_candidate` (which needs a working baseline)
    nor `verify_bootstrap` (which asks "would this load?") can be used. What is checkable is
    checked: the candidate must re-parse as TOML, and every key must round-trip to the value
    we meant. That catches the writer bugs this file is capable of (a quoted key the assignment
    regex misses, a value encoded wrong) while not pretending to catch more.
    """
    original = _canonical_text()
    nl = "\r\n" if "\r\n" in original else "\n"
    try:
        candidate = config_set_keys(original, changes, nl)
    except ConfigError as e:
        return f"{e} Nothing was written."
    try:
        parsed = tomllib.loads(candidate)
    except tomllib.TOMLDecodeError as e:
        return f"that would not have parsed ({e}); nothing was written."
    for (stanza, key), encoded in changes.items():
        got = (parsed.get(stanza) or {}).get(key, _MISSING)
        if encoded is None:
            if got is not _MISSING:
                return f"{stanza}.{key} should have been removed and was not; nothing written."
        elif got is _MISSING or encode_toml_value(got) != encoded:
            return f"{stanza}.{key} did not round-trip; nothing was written."
    return write_config_atomically(_config_path, candidate)


_MISSING = object()


# The one `_apify_username` failure that is NOT a bad token: Apify said yes and just didn't
# name the account. The wizard stops on it (it has no username otherwise); the settings page
# saves the token and keeps the username it already has.
APIFY_NO_USERNAME = ("Apify accepted the token but did not say which account it belongs to. "
                     "You can continue without it and set `username` by hand later.")


def _apify_username(token: str) -> tuple["str | None", "str | None"]:
    """`(username, error)` for a pasted Apify token. One read; creates nothing on the account.

    `ingest.fetch_task_runs` addresses a task as `username~task_name`, so BOTH halves are
    genuinely required — and asking someone for their Apify username is asking them to go and
    look it up. `users/me` answers that from the token alone, which is also the only way to
    tell a bad token from an unreachable Apify: `apify_get` retries only what a retry could
    fix, so a 401 arrives as an HTTPError and a dead network as `ApifyUnavailable`. Collapsing
    the two into "could not verify" would have someone re-pasting a token that was fine.
    """
    try:
        resp = ingest.apify_get(_APIFY_ME, token, attempts=1)
    except requests.HTTPError as e:
        code = e.response.status_code if e.response is not None else None
        if code in (401, 403):
            return None, ("Apify rejected that token. Check you copied the whole thing from "
                          "apify.com → Settings → Integrations → Personal API tokens.")
        return None, f"Apify answered with HTTP {code}. The token may be fine; try again."
    except ingest.ApifyUnavailable as e:
        return None, (f"Could not reach Apify ({e}). That is a network problem, not a problem "
                      f"with the token — nothing has been saved, so just try again.")
    name = ((resp.json() or {}).get("data") or {}).get("username")
    if not name:
        return None, APIFY_NO_USERNAME
    return str(name), None


# The Anthropic secrets a person can paste. A key is checked when it's ENTERED, wizard or
# settings page alike, because the alternative — accept anything and let it fail later —
# fails somewhere nobody is looking: a 1am scoring run's log, or descriptions quietly falling
# back to the heuristic renderer. Fail-soft is the right behaviour for a key that STOPS
# working; it was never meant to be how you find out you mistyped one.
ANTHROPIC_KEY_PATHS = frozenset({("ai", "api_key"), ("viability", "api_key"),
                                 ("descriptions", "api_key")})


def _anthropic_models_probe(key: str) -> None:
    """The one network call, kept apart so the suite can stub it (conftest does, autouse).

    Listing models is free, needs nothing but a valid key, and is what rescore already asks
    (`fetch_available_models`). One retry, short timeout: this runs inside a form submission.
    """
    import anthropic
    anthropic.Anthropic(api_key=key, max_retries=1, timeout=15.0).models.list(limit=1)


def _anthropic_key_problem(key: str) -> "str | None":
    """None if Anthropic accepts `key`, else a sentence saying what's wrong.

    Kept to the distinctions someone can act on, as `_apify_username` does: a rejected key
    (re-copy it) is not an unreachable API (nothing wrong with the key — try again), and
    collapsing them would have someone replacing a key that was fine.

    What it can't tell you: whether the account has CREDIT. That only shows on a billed call,
    and spending money to validate a form isn't something a settings page should do quietly.
    """
    import anthropic
    try:
        _anthropic_models_probe(key)
    except anthropic.AuthenticationError:
        return ("Anthropic rejected that key. Check you copied the whole thing from "
                "console.anthropic.com → API keys (it starts sk-ant-). Nothing was saved.")
    except anthropic.PermissionDeniedError:
        return ("Anthropic recognised that key but won't let it be used (it may be disabled, "
                "or its organisation suspended). Nothing was saved.")
    except anthropic.APIConnectionError as e:
        return (f"Could not reach Anthropic ({type(e).__name__}). That is a network problem, "
                f"not a problem with the key — nothing was saved, so just try again.")
    except anthropic.APIStatusError as e:
        return (f"Anthropic answered with HTTP {e.status_code}. The key may be fine; nothing "
                f"was saved, so try again.")
    return None


def _setup_redirect_if_done():
    """Steps one to three are meaningless once a config loads — hand those back to /settings.

    The done page is deliberately NOT one of them: it is the page you see immediately AFTER
    finishing, by which time the config loads by definition.
    """
    return None if in_setup_mode() else redirect(url_for("settings"))


@app.get(SETUP_PREFIX)
def initial_setup():
    """Step 1 of 4: the Apify credentials. Also the wizard's front door.

    Always step one, pre-populated — not "the first unanswered question". That is what was
    asked for, and it is also the only honest option: step two is skippable, so a config with
    no AI key is indistinguishable from one whose owner has not been asked yet, and deriving a
    step from it would guess.

    A saved token is reported as SAVED and never rendered into a box. The box being empty
    means "leave it alone", the same sentinel rule `settings_write.UNCHANGED` encodes for
    every other secret on the settings page — every save of every tab posts an empty
    credential, so this is the normal path and not the edge case.
    """
    if done := _setup_redirect_if_done():
        return done
    cfg = bootstrap_config(_config_path)
    return render_template("setup_apify.html", step=1,
                           reason=setup_reason(),
                           token_saved=bool(cfg.api_token),
                           username=cfg.username or "")


@app.post(SETUP_PREFIX)
def initial_setup_apify():
    """Verify a pasted Apify token, and write it with the username it names."""
    if done := _setup_redirect_if_done():
        return done
    cfg = bootstrap_config(_config_path)
    token = (request.form.get("api_token") or "").strip()
    # A masked value posted back would DESTROY the key. Tested as a substring, as on the
    # settings page, so pasting one field's mask into another is caught too.
    if token and settings_write.MASK_CHAR in token:
        return _setup_error("setup_apify.html", 1,
                            "That looks like the masked display value, not a key. Paste the "
                            "real token, or leave the box empty to keep the saved one.")
    if not token:
        # Empty box: keep whatever is saved and move on. With nothing saved either, continuing
        # is still allowed — `api_token` is not required for the config to LOAD, and the app is
        # usable without it (jobs added by hand) — but only when asked for deliberately, so a
        # blank Return does not silently skip the step.
        if cfg.api_token or request.form.get("skip"):
            return redirect(url_for("initial_setup_ai_form"))
        return _setup_error("setup_apify.html", 1,
                            "Paste your Apify API token, or choose “I don’t have one yet”.")

    username, err = _apify_username(token)
    if err:
        return _setup_error("setup_apify.html", 1, err)
    if problem := _write_setup_keys({("basics", "api_token"): encode_toml_value(token),
                                     ("basics", "username"): encode_toml_value(username)}):
        return _setup_error("setup_apify.html", 1, f"Could not save: {problem}")
    return redirect(url_for("initial_setup_ai_form"))


@app.get(SETUP_PREFIX + "/ai")
def initial_setup_ai_form():
    """Step 2 of 4: the Anthropic key, offered and clearly skippable.

    "AI features are optional and fail-soft" is a standing rule of this codebase — no key
    means reformatting falls back to the heuristic renderer and viability scoring is simply
    skipped — and the wizard does not get to contradict it. So Skip states the consequence
    rather than hiding it: jobs arrive and are browsable, nothing is rated.
    """
    if done := _setup_redirect_if_done():
        return done
    cfg = bootstrap_config(_config_path)
    return render_template("setup_ai.html", step=2,
                           key_saved=bool((cfg.shared.get("ai") or {}).get("api_key")))


@app.post(SETUP_PREFIX + "/ai")
def initial_setup_ai():
    """Write the Anthropic key, or skip. The key is checked first (`_anthropic_key_problem`).

    It once wasn't, on the argument that AI is fail-soft so a bad key does no harm. True, and
    it's exactly the problem: it does no harm *visibly*. Postings arrive unrated, the reason is
    in a log, and a first-time user concludes the rating feature doesn't work. A free request
    here turns that into a sentence on the page where the key was pasted.
    """
    if done := _setup_redirect_if_done():
        return done
    key = (request.form.get("api_key") or "").strip()
    if request.form.get("skip") or not key:
        return redirect(url_for("initial_setup_search_form"))
    if settings_write.MASK_CHAR in key:
        return _setup_error("setup_ai.html", 2,
                            "That looks like the masked display value, not a key.")
    if problem := _anthropic_key_problem(key):
        return _setup_error("setup_ai.html", 2, problem)
    if problem := _write_setup_keys({("ai", "api_key"): encode_toml_value(key)}):
        return _setup_error("setup_ai.html", 2, f"Could not save: {problem}")
    return redirect(url_for("initial_setup_search_form"))


@app.get(SETUP_PREFIX + "/search")
def initial_setup_search_form():
    """Step 3 of 4: the first search. This is the step that makes the config load.

    The form is deliberately SMALLER than the settings page's "New search" tab: it offers the
    id, the name, the scoring switch, every field the catalog marks `required`, and one
    optional feed. Everything else has a shipped default and is editable the moment this
    finishes — and a first-run page that asks fourteen questions is a first-run page people
    abandon.

    Which fields those are comes from the catalog, never from a list here: `Field.required`
    means "a NEWLY CREATED search must supply this", so a second required field appears on this
    page without anyone remembering that it has to. That is the same drift-lock the settings
    tab has, for its reason — a hand-written copy would silently stop offering a new field.
    """
    if done := _setup_redirect_if_done():
        return done
    cfg = bootstrap_config(_config_path)
    draft = _draft_search(cfg)
    # `_lens_resolved` returns [(Section, [Resolved])] — the settings page renders per section;
    # this page renders a chosen few, so it is flattened.
    resolved = [r for _sec, rs in _lens_resolved(draft, cfg.raw_canonical, cfg.shipped_defaults,
                                                 cfg.lens_defaults) for r in rs]
    by_path = {r.field.dotted: r for r in resolved}
    # The gate comes from the catalog's Section, not from a literal here: the create tab
    # renders the switch apart from what it switches on for exactly this reason, and a
    # template (or a route) naming `viability.enabled` would be the one piece of per-field
    # knowledge on a page whose whole design is not having any.
    gate = next((sec.gate for sec in settings_schema.SECTIONS
                 if sec.scope == settings_schema.LENS and sec.gate), None)
    catalog = get_apify_catalog()
    return render_template(
        "setup_search.html", step=3,
        gate=by_path.get(gate), gate_path=gate,
        # The recommended scoring model, as a ticked box rather than a field: see
        # `ai_config.scoring_model_offer`. Resolved through the DRAFT's config so it inherits
        # `[ai].model` exactly as the search will — a config that already names a capable
        # model gets no offer at all.
        offer=ai_config.scoring_model_offer(draft.config or {}),
        fields=[r for r in resolved if r.field.required],
        tasks=list(catalog.task_names) if catalog else [],
        catalog_known=catalog is not None,
        # A first search has no sibling feeds, so this is the known-actor table alone — which
        # is the case it exists for: without it a career-site task picked here was written
        # with no `actor` and would have been read by the LinkedIn extractor.
        actor_kinds=apify_catalog.ACTOR_KINDS,
        feed_kinds=apify_catalog.feed_kind_guesses(catalog),
        has_token=bool(cfg.api_token))


@app.post(SETUP_PREFIX + "/search")
def initial_setup_search():
    """Create the first search, then bring the whole app live. JSON, like the settings create.

    `_create_search` is the settings tab's own body — see its docstring for why this is not a
    second implementation. Only two things differ, and they are the two keyword arguments:
    verification cannot compare against a working baseline (there isn't one; that is what
    `config.verify_bootstrap` is for), and there is no database yet to seed a feed against.

    On success `complete_setup()` loads the config and runs the deferred `_init_db()`, so the
    next request serves the real app rather than redirecting back here.
    """
    if not in_setup_mode():
        return jsonify(error="done", message="This install is already configured."), 409
    payload = request.get_json(silent=True) or {}
    # Steps one and two may both have been skipped, in which case there is no file yet and
    # `_create_search` would fail reading it. Write the skeleton first — it declares nothing,
    # so this is the same file the wizard would have left either way.
    if not _config_path.exists():
        if err := write_config_atomically(_config_path, new_canonical_text(_config_path.parent)):
            return jsonify(error="write", message=err), 500
    body, status = _create_search(bootstrap_config(_config_path), payload,
                                  verify=_verify_create_during_setup,
                                  can_seed=False, origin="first-run setup")
    if status != 200:
        return jsonify(**body), status
    if not complete_setup():
        # The two files were written and verified, so this should be unreachable; say what
        # happened rather than showing a done page for an app that is still not configured.
        return jsonify(error="unloadable", message=(
            f"The search was created, but the config still will not load: {setup_reason()}. "
            f"Nothing was rolled back — the files are there to look at.")), 500
    # The skeleton already declares both pinned paths, so this is normally a no-op. It is here
    # for the one route around the skeleton: a `config.toml` that existed before the wizard
    # ran (hand-started, then abandoned), which the steps edit rather than replace. Without
    # it that install's first page after setup is the "Write it down" notice — asking the
    # user to finish a job the wizard was supposed to do. Run only now because
    # `materialize_pinned_paths` verifies against a config that LOADS, which is first true
    # here. Fail-soft: setup has succeeded, and if this write is refused the notice (and the
    # next cron run) still close the gap, so failing the whole request would misreport it.
    _pinned, pinned_err = materialize_pinned_paths(_config_path)
    if pinned_err:
        app.logger.warning("first-run setup: could not write the data paths down: %s",
                           pinned_err)
    return jsonify(**body, next=url_for("initial_setup_done")), 200


def _verify_create_during_setup(canonical, candidates, search_id, lens_text):
    """First-run verification: would these two texts LOAD? See `config.verify_bootstrap`.

    The expected-keys comparison the settings tab gets is not available and is not merely
    skipped: it asks "did this edit change anything it was not asked to?", which needs a
    before-state, and the whole situation here is that there is no config to compare against.
    """
    return verify_bootstrap(canonical, candidates)


@app.get(SETUP_PREFIX + "/done")
def initial_setup_done():
    """Step 4 of 4: what happens next.

    Not a redirect to the jobs list, deliberately. Nothing appears there until a fetch runs,
    and an empty table with no explanation reads as a broken install — which is exactly the
    dead end deferring this work was supposed to avoid in the first place.

    `auto` is whether THIS process will fetch on its own (`run_app.sh` asked for a scheduler
    and the config hasn't turned it off). Only then may the page say "nothing to do"; started
    any other way, the commands and the cron line are still the instructions — except on
    Windows (`windows`), which has no cron: there the .cmd launchers are named instead, and
    running the app is the unattended option.

    Reachable with a config that loads, unlike every other step, because that is the only
    state it is ever seen in.
    """
    if in_setup_mode():
        return redirect(url_for("initial_setup"))
    cfg = current_config()
    return render_template("setup_done.html", step=4, searches=cfg.searches,
                           windows=osdeps.WINDOWS,
                           repo=str(Path(__file__).resolve().parent.parent),
                           has_token=bool(cfg.api_token),
                           has_ai=bool((cfg.shared.get("ai") or {}).get("api_key")),
                           feeds=sum(len(s.tasks or []) for s in cfg.searches),
                           auto=(os.environ.get("JOBSEARCH_SCHEDULER") == "1"
                                 and (cfg.shared.get("scheduler") or {}).get("enabled", True)))


def _setup_error(template: str, step: int, message: str):
    """Re-render one step with its own complaint, rather than redirecting and losing it."""
    cfg = bootstrap_config(_config_path)
    return render_template(template, step=step, error=message, reason=setup_reason(),
                           token_saved=bool(cfg.api_token), username=cfg.username or "",
                           key_saved=bool((cfg.shared.get("ai") or {}).get("api_key"))), 400


@app.context_processor
def inject_nav_timestamps() -> dict:
    """Expose the latest ingest data/sync timestamps to every template (the navbar
    shows when the data was last fetched vs. last reconciled with Apify)."""
    if in_setup_mode():
        # Reached on EVERY render, whichever base a template extends — so the wizard's own
        # pages come through here too, with no database and no config to describe.
        return {"last_data_at": None, "last_data_iso": None, "last_synced_at": None,
                "last_synced_iso": None, "config_drift": [], "unpinned_paths": [],
                "inert_install": []}
    try:
        row = get_db().execute(
            "SELECT MAX(last_run_at) AS data_at, MAX(last_synced_at) AS synced_at FROM ingest_state"
        ).fetchone()
        data_iso   = row["data_at"]   if row and row["data_at"]   else None
        synced_iso = row["synced_at"] if row and row["synced_at"] else None
        fmt = lambda ts: ts[:16].replace("T", " ") + " UTC" if ts else None
    except sqlite3.OperationalError:
        data_iso = synced_iso = None
        fmt = lambda ts: None
    return {
        "last_data_at":    fmt(data_iso),
        "last_data_iso":   data_iso,
        "last_synced_at":  fmt(synced_iso),
        "last_synced_iso": synced_iso,
        # Pinned config fields edited since startup (need a restart) → the sticky, app-wide
        # stale-config banner in base.html. Empty list ⇒ no banner.
        "config_drift":    config_drift(),
        # The other pinned-path banner, and a different problem: not "edited since startup" but
        # "never written down at all", so the path is inherited from the shipped file and an
        # upstream change to it would silently re-point this install. Reported rather than
        # fixed here on purpose — mutating config.toml inside an ordinary page load is a
        # surprise nobody asked for, and the cron batch run closes it within hours anyway.
        "unpinned_paths":  _unpinned_paths(),
        # The third advisory, and the only one about the config as a WHOLE: a config that loads
        # but can never bring a job in. The first-run wizard cannot catch this — it is for a
        # config that does not LOAD — and the symptom is an empty jobs table, which reads as
        # "nothing matched yet" rather than "nothing was ever going to arrive".
        "inert_install":   _inert_install(),
    }


@app.context_processor
def inject_stats_tabs() -> dict:
    """Expose the stats modal's tab set to every page that extends base.html (the jobs list AND
    the weekly report), not just the index route that passes `searches` for the lens picker.

    The modal is uniform regardless of where it's opened: one tab per configured lens plus
    "All lenses" (even in single-search mode — its content isn't a subset of the lens tab, so it
    stays a separate tab rather than being merged in). Only the initially-selected tab depends
    on the caller: the lens being viewed, or "All lenses" from the combined view."""
    try:
        cfg = current_config()
        return {
            "stats_lenses":  [{"id": s.id, "name": s.name} for s in cfg.searches],
            "stats_view_id": _current_view_id(),
            "stats_all_id":  ALL_SEARCHES,
        }
    except Exception:  # never let the modal's metadata break page rendering
        return {"stats_lenses": [], "stats_view_id": "", "stats_all_id": ALL_SEARCHES}


def search_token_where(q: str, columns: list[str]) -> tuple[str, list]:
    """Build a free-text search clause: split ``q`` into tokens (quoted phrases stay whole)
    and require every token to substring-match at least one of ``columns`` (AND across
    tokens, OR across columns). Returns ("", []) when the query is empty.

    Tokenizing makes the search whitespace-insensitive — a query built from a displayed,
    whitespace-normalized title still matches its raw stored original even when that has
    irregular spacing (e.g. a double space "AI  (Remote)"), which a single whole-string
    LIKE '%…%' silently fails to find. Shared by the jobs list and the link-picker
    autocomplete so both search identically.
    """
    try:
        tokens = shlex.split(q)      # quoted phrases ("senior tpm") count as one token
    except ValueError:
        tokens = q.split()           # unclosed quote → fall back to a plain split
    tokens = [t for t in tokens if t]
    if not tokens:
        return "", []
    per_token = "(" + " OR ".join(f"{c} LIKE ?" for c in columns) + ")"
    clause    = "(" + " AND ".join(per_token for _ in tokens) + ")"
    params    = [f"%{t}%" for t in tokens for _ in columns]
    return clause, params


def build_where(label: str, status_filter: str, q: str = "", source: str = "",
                viability: str = "", comp_active: bool = False,
                comp_min: int | None = None, comp_max: int | None = None,
                *, masked: bool = False,
                masked_names: "frozenset" = frozenset()) -> tuple[str, list]:
    """Build the shared ``WHERE`` clause + bound-params for the listing queries.

    Combines all active filters (label, status, free-text search, source, viability,
    exact comp-range) into one parameterized clause reused by the flat, grouped, and
    employer query variants so every view filters identically. Returns ("", []) when
    no filters are active.
    """
    conditions: list[str] = []
    params: list = []
    if comp_active:
        # Exact comp-range match (null-safe via IS) — a strong "missed duplicate"
        # signal: two postings with the identical salary band but slightly different
        # descriptions that fuzzy dedup didn't catch.
        conditions.append(f"{EFF_SALARY_MIN} IS ? AND {EFF_SALARY_MAX} IS ?")
        params.extend([comp_min, comp_max])
    if label:
        conditions.append("labels LIKE ?")
        params.append(f'%"{label}"%')
    sql_condition = STATUS_FILTERS.get(status_filter, (None, None))[1]
    if sql_condition:
        conditions.append(sql_condition)
    if source:
        conditions.append("source = ?")
        params.append(source)
    if viability == "unscored":
        conditions.append("jss.viability IS NULL")
    elif viability in VIABILITY_COLORS:
        conditions.append("jss.viability = ?")
        params.append(viability)
    if q:
        # Tokenized (whitespace-insensitive) so a search built from a displayed,
        # whitespace-normalized title still finds its raw stored original.
        q_clause, q_params = search_token_where(q, ["title", "title_actual", "company", "company_actual"])
        if q_clause:
            conditions.append(q_clause)
            params.extend(q_params)
    if masked:
        # Postings still showing an aggregator as the employer. company_actual lives on `jobs`
        # (the real employer is a shared fact, not a per-lens judgement), so this needs no lens
        # join. With no aggregators configured the filter must match NOTHING — an empty IN ()
        # is invalid SQL, and silently dropping the condition would show the whole table under
        # a filter the user believes is narrowing it.
        #
        # Tested against the EFFECTIVE employer, not the scraped one, because aggregators chain:
        # a Haystack posting whose apply link lands on Dice can end up overridden to "Dice",
        # which is still masked. Checking only `company_actual IS NULL` would drop that job out
        # of the one filter meant to surface it.
        if masked_names:
            holes = ",".join("?" * len(masked_names))
            conditions.append(f"normalize_org({EMPLOYER_EXPR}) IN ({holes})")
            params.extend(sorted(masked_names))
        else:
            conditions.append("1 = 0")
    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    return where, params


def parse_comp(comp: str) -> "tuple[str, int | None, int | None, bool]":
    """Parse the exact comp-range param ("min-max", either bound optional) into
    (comp, min, max, active), normalizing anything unparseable to ("", None, None, False) so a
    hand-edited URL degrades to "no comp filter" instead of erroring.

    Hoisted out of index() because the catch-up action has to scope to the SAME rows the listing
    counted: a filter parsed even slightly differently on the write side would bury postings the
    on-screen number never included.
    """
    comp_min = comp_max = None
    comp_active = False
    if comp and "-" in comp:
        lo, _, hi = comp.partition("-")
        try:
            comp_min = int(lo) if lo else None
            comp_max = int(hi) if hi else None
            comp_active = comp_min is not None or comp_max is not None
        except ValueError:
            comp_active = False
    if not comp_active:
        comp = ""
    return comp, comp_min, comp_max, comp_active


# The status "Catch up" moves postings out of, the one it moves them into, and the history note
# that marks the transition. Anchored to 'new' rather than the view's active status filter on
# purpose: catch-up means "bury the backlog I never looked at", so it must never touch a row whose
# status records a decision — and the default Active filter includes applied/interviewing rows that
# a filter-scoped bulk write would otherwise eat.
CATCHUP_FROM_STATUS   = "new"
CATCHUP_TO_STATUS     = "bulkskipped"
CATCHUP_HISTORY_NOTE  = "caught up"


def catchup_where(label: str, q: str = "", source: str = "", viability: str = "",
                  comp_active: bool = False, comp_min: "int | None" = None,
                  comp_max: "int | None" = None) -> "tuple[str, list]":
    """WHERE + params selecting the catch-up set: every CATCHUP_FROM_STATUS posting matching the
    caller's other filters. A thin wrapper over build_where with the status pinned, so the count
    rendered on the button and the UPDATE the button fires are the same set by construction."""
    return build_where(label, CATCHUP_FROM_STATUS, q, source, viability,
                       comp_active, comp_min, comp_max)


def effective_currency(row: dict) -> "str | None":
    """The currency code to display a row's salary in: a manual override (salary_currency_actual)
    wins over the feed's salary_currency. Independent of the min/max override — you can correct a
    mislabeled currency without touching the numbers (e.g. a feed that stamped a €-band as USD)."""
    return row.get("salary_currency_actual") or row.get("salary_currency")


def format_salary(row: dict) -> str:
    """Compact "€120k – €150k" / "£120k+" / "up to $150k" string for a row's effective salary
    (override-aware for both the band AND the currency), or "" when neither bound is known. The
    currency glyph comes from effective_currency; an unknown/absent currency renders as "$"
    (see currency_symbol). Rounds to whole k."""
    lo, hi = effective_salary(row)
    cur = currency_symbol(effective_currency(row))
    if lo and hi:
        return f"{cur}{lo // 1000}k – {cur}{hi // 1000}k"
    if lo:
        return f"{cur}{lo // 1000}k+"
    if hi:
        return f"up to {cur}{hi // 1000}k"
    return ""


# In-process FX-rate cache over fx_rates.load_rates (which itself caches to disk for 24h). The memo
# just avoids re-reading the disk cache / re-attempting the network on every request.
#
# Crucially it uses ASYMMETRIC TTLs: a good result is trusted for an hour, but a None (offline, or
# a transient failure before any disk cache existed) is held only briefly. Caching a None for the
# full hour was a real bug — a single network blip on the first request after startup silently
# disabled the tooltip process-wide for an hour even after the disk cache went healthy. With the
# short negative TTL the feature recovers within _FX_NEG_TTL once load_rates can succeed (which,
# with a warm disk cache, is immediately and network-free).
_FX_POS_TTL = 60 * 60        # trust a successful rate load for an hour
_FX_NEG_TTL = 60             # after a failure, allow a retry within a minute — don't stay dark
_fx_memo: "dict[str, object]" = {"rates": None, "loaded_at": 0.0}


# The Apify account listing, memoized the same way and for the same reason, with the same
# asymmetric TTLs: a good answer is cheap to hold (the module also caches it on disk for a day)
# and a None must not stick, or one blip leaves the feeds editor as plain text boxes for an
# hour after the network came back.
_APIFY_POS_TTL = 60 * 60
_APIFY_NEG_TTL = 60
_apify_memo: "dict[str, object]" = {"catalog": None, "loaded_at": 0.0}


def configured_api_token() -> "str | None":
    """The Apify token, during first-run setup as well as afterwards.

    `current_config()` raises in setup mode, which is right for the ~80 routes the guard keeps
    out — but the wizard's own steps genuinely need the token the user just pasted, to list the
    account's tasks for the feed they are about to configure. `bootstrap_config` re-reads the
    file each call; that is fine, because it only happens while there is no config at all.
    """
    cfg = bootstrap_config(_config_path) if in_setup_mode() else current_config()
    return cfg.api_token


def get_apify_catalog() -> "apify_catalog.Catalog | None":
    """The account's tasks and schedules, or None when they can't be had.

    Every caller must treat None as "say nothing": the catalog turns the feed editor's text
    boxes into dropdowns and lets a typo'd task name be caught at entry, and neither is worth
    making someone unable to edit their own config when Apify is down or the token is unset.
    """
    now = time.time()
    ttl = _APIFY_POS_TTL if _apify_memo["catalog"] is not None else _APIFY_NEG_TTL
    if _apify_memo["loaded_at"] and (now - float(_apify_memo["loaded_at"])) < ttl:
        return _apify_memo["catalog"]
    _apify_memo["catalog"] = apify_catalog.load_catalog(configured_api_token())
    _apify_memo["loaded_at"] = now
    return _apify_memo["catalog"]


def get_fx_rates() -> "dict[str, float] | None":
    """Current USD-based FX rates for salary conversion, memoized per process, or None when
    unavailable (offline with no cache). Fail-soft: callers omit the USD tooltip on None. A None
    outcome is re-attempted after only _FX_NEG_TTL (not the full positive TTL) so a transient
    startup failure can't disable the feature for an hour while the disk cache is healthy."""
    now = time.time()
    ttl = _FX_POS_TTL if _fx_memo["rates"] is not None else _FX_NEG_TTL
    if _fx_memo["loaded_at"] and (now - _fx_memo["loaded_at"]) < ttl:
        return _fx_memo["rates"]
    _fx_memo["rates"] = fx_rates.load_rates()
    _fx_memo["loaded_at"] = now
    return _fx_memo["rates"]


def format_salary_usd(row: dict, rates: "dict[str, float] | None") -> "str | None":
    """Approximate USD-equivalent string for a row's effective salary — e.g. "≈ $130k – $160k USD"
    — for the hover tooltip on a non-USD figure, or None when there's nothing to show: no rates, a
    USD/absent currency (already dollars), a currency we have no rate for, or no salary band. Mirrors
    format_salary's shape (range / open-ended) and rounds to whole k. Deliberately approximate (the
    "≈") — rates are a daily snapshot, not a booked conversion."""
    code = effective_currency(row)
    if not rates or not code or str(code).strip().upper() == "USD":
        return None
    lo, hi = effective_salary(row)
    lo_usd = fx_rates.to_usd(lo, code, rates)
    hi_usd = fx_rates.to_usd(hi, code, rates)
    if lo_usd and hi_usd:
        body = f"${round(lo_usd) // 1000}k – ${round(hi_usd) // 1000}k"
    elif lo_usd:
        body = f"${round(lo_usd) // 1000}k+"
    elif hi_usd:
        body = f"up to ${round(hi_usd) // 1000}k"
    else:
        return None
    return f"≈ {body} USD"


# Tags allowed in AI-formatted descriptions. Anything else (script, style, event
# attributes, etc.) is stripped — this is the XSS boundary, since the client injects
# the result via innerHTML.
_DESC_ALLOWED_TAGS = ["p", "br", "strong", "em", "ul", "ol", "li"]


def format_description_html(md: str | None) -> str | None:
    """Render stored AI Markdown to sanitized HTML, or None if unavailable.

    markdown/bleach are imported lazily so users who never enable AI description
    formatting aren't required to have them installed; any import or render error
    falls back to None (the caller then uses the heuristic renderer).
    """
    if not md:
        return None
    try:
        import bleach
        import markdown as md_lib
    except ImportError:
        return None
    try:
        html = md_lib.markdown(md)
        return bleach.clean(html, tags=_DESC_ALLOWED_TAGS, attributes={}, strip=True)
    except Exception:
        return None


def decode_labels(raw: str | None) -> list[str]:
    """Turn the stored labels JSON array (e.g. '["dc","nc"]') into display names via the live
    label map, falling back to the uppercased key for any label without a mapping."""
    names = _label_names()
    return [names.get(r, r.upper()) for r in json.loads(raw or "[]")]


# A job is "hot" only while it's actionable at a hotlisted employer — once it leaves
# these statuses it reverts to the normal visual state.
HOT_STATUSES = {"new", "reviewing"}


def _company_key(company_actual: object, company: object) -> str:
    """Lower-cased, trimmed *effective* employer name — the hotlist match key."""
    return str(company_actual or company or "").strip().lower()


def get_hotlist(db: sqlite3.Connection) -> set[str]:
    """Set of hotlisted company keys (lower-cased effective names)."""
    return {r["name_key"] for r in db.execute("SELECT name_key FROM company_hotlist")}


def _viability_factors(raw: object) -> "list[dict] | None":
    """Parse a stored ``viability_factors`` JSON string into an ordered list for the preview panel.

    Reuses viability.parse_factors for defensive normalization, then imposes a fully deterministic
    render order so the panel reads the same for every job regardless of the order the model happened
    to emit the factors in ("the bottom line is always the bottom line"): the six fixed
    FACTOR_DIMENSIONS first in their canonical order, then any other model-chosen extras
    alphabetically (a stable home rather than the model's whim), and finally the mandatory
    employer's-eye application_competitiveness axis pinned last as the bottom-line summary. The
    one exception sits ABOVE the fixed six: a posting_plausibility veto ("we think this listing is
    fabricated") invalidates every fit judgment below it, so it must be the first thing read, not
    buried alphabetically among the extras.
    Returns None when there's nothing to show (unscored, reject-listed, an older score, or malformed
    JSON) so the panel simply omits the breakdown section."""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    factors = parse_factors(data)
    if not factors:
        return None
    fixed = {dim: i for i, dim in enumerate(FACTOR_DIMENSIONS)}

    def order_key(f: dict) -> tuple:
        """Four ranked buckets, each fully deterministic: (-1) a posting_plausibility veto first;
        (0) fixed dims by canonical index; (1) unknown model-chosen extras alphabetically;
        (2) application_competitiveness last."""
        dim = f["dimension"]
        if dim == PLAUSIBILITY_DIMENSION:
            return (-1, 0, "")
        if dim in fixed:
            return (0, fixed[dim], "")
        if dim == RESUME_COMPETITIVENESS_DIMENSION:
            return (2, 0, "")
        return (1, 0, dim)

    return sorted(factors, key=order_key)


def process_job_row(row: sqlite3.Row | dict, hotlist: "set[str] | frozenset" = frozenset(),
                    fx: "dict[str, float] | None" = None,
                    masked_names: "frozenset" = frozenset()) -> dict:
    """Decorate a raw jobs row with everything the templates need for display.

    Adds decoded labels, effective + feed salary (with display strings and an override
    flag), status/source/viability colors, a "stale score" flag, a trimmed applied_at
    date, and the parsed locations list (for the "+N" tooltip). Used both for flat rows
    and as the per-sub-row builder inside grouped views.

    `fx` (USD-based rates from get_fx_rates) enables the USD-equivalent hover on a non-USD
    salary; None (the default, and when rates are unavailable) simply omits it.
    """
    j = dict(row)
    j["labels"]           = decode_labels(j.get("labels"))
    # Effective title: a manual override (title_actual) wins over the scraped title. Keep the
    # original under title_original so the UI can show "originally listed as", and expose it as
    # `title` directly so every display path (flat/grouped/preview) uses the effective value.
    j["title_original"]      = j.get("title")
    j["title_actual"]        = j.get("title_actual")
    j["has_title_override"]  = bool(j.get("title_actual"))
    j["title"]               = j.get("title_actual") or j.get("title")
    j["company_actual"]   = j.get("company_actual")
    j["company_display"]  = j.get("company_actual") or j.get("company") or ""
    # Masked employer: a configured aggregator is still the EFFECTIVE employer, because nobody
    # has looked up who is actually hiring. Drops away once a real employer is set — the badge
    # is a to-do marker, not a permanent label on the posting. It deliberately reads the
    # effective name rather than just "has no override": aggregators chain (a Haystack posting
    # can apply through Dice), and an override naming another aggregator is still masked.
    j["is_masked_employer"] = normalize_org(j["company_display"]) in masked_names
    # The links behind the listing, with their hosts for the row icons' tooltips.
    j["posting_url"]      = j.get("posting_url")
    j["application_url"]  = j.get("application_url")
    j["posting_host"]     = host_from_url(j["posting_url"])
    j["application_host"] = host_from_url(j["application_url"])
    j["status_color"]     = STATUS_COLORS.get(j.get("status", "new"), "secondary")
    # Hot = actionable (new/reviewing) job at a hotlisted employer → row tint.
    j["is_hot"] = (j.get("status") in HOT_STATUSES
                   and _company_key(j.get("company_actual"), j.get("company")) in hotlist)
    # Effective salary: manual override wins over the feed. Preserve the feed values
    # (salary_*_feed) so the UI can show "originally listed as" on an override.
    j["salary_min_feed"]  = j.get("salary_min")
    j["salary_max_feed"]  = j.get("salary_max")
    # Feed currency (shared, from jobs.salary_currency) vs. the per-lens override
    # (salary_currency_actual). The "*" marker means "some manual salary override", so a
    # currency-only correction also flags it. The feed display uses the FEED currency so the
    # override tooltip ("feed listed …") reports what the posting actually said.
    j["salary_currency_feed"] = j.get("salary_currency")
    j["has_currency_override"] = j.get("salary_currency_actual") is not None
    j["has_salary_override"] = (
        j.get("salary_min_actual") is not None
        or j.get("salary_max_actual") is not None
        or j.get("salary_currency_actual") is not None
    )
    j["salary_feed_display"] = format_salary({
        "salary_min": j.get("salary_min"), "salary_max": j.get("salary_max"),
        "salary_currency": j.get("salary_currency"),
    })
    j["salary_display"]   = format_salary(j)
    # Approximate USD equivalent for the hover tooltip; None for USD/absent currencies or when no
    # rates are available (the template only renders the tooltip when this is set).
    j["salary_usd_display"] = format_salary_usd(j, fx)
    j["salary_min"], j["salary_max"] = effective_salary(j)
    j["source_display"]   = SOURCE_NAMES.get(j.get("source", "linkedin"), j.get("source", ""))
    # Effective description: a manual paste-in override (description_actual) wins over the feed
    # text, and it clears the "partial feed" state for badge/auto-skip purposes (we now have the
    # full posting). Compute the effective-truncated flag BEFORE overwriting job_description —
    # description_is_truncated keys off the flag + the override, not the text itself.
    j["has_description_override"] = has_description_override(j)
    j["description_original"]     = j.get("job_description")
    j["description_truncated"]    = 1 if description_is_truncated(j) else 0
    j["job_description"]          = effective_description(j)
    j["applied_at"]       = (j.get("applied_at") or "")[:10] or None
    j["viability_color"]  = VIABILITY_COLORS.get(j.get("viability") or "", "")
    # Staleness compares against THIS row's lens's prompt hash — not the request's lens. It matters in
    # the combined all-searches view, where rows from different searches (each with its own viability
    # prompt) share one page; a row carries its owning search_id (jss.search_id in _JSS_COLS). Falls
    # back to the current lens when absent (e.g. unit tests passing a bare dict).
    _cur_hash = _current_viability_hash(j.get("search_id"))
    # A score is "stale" if the prompt changed under it (hash mismatch) OR a
    # viability-relevant field was edited since (needs_rescored). Either way the
    # badge is subdued until the next rescore catches it.
    j["viability_stale"]  = bool(
        j.get("viability") is not None
        and (
            bool(j.get("needs_rescored"))
            or (_cur_hash is not None and j.get("viability_prompt_hash") != _cur_hash)
        )
    )
    # Extract full locations list from raw JSON for tooltip display.
    try:
        raw_data = json.loads(j.get("raw") or "{}")
        locs = raw_data.get("locations_derived") or []
        locs = locs if isinstance(locs, list) else []
    except (json.JSONDecodeError, TypeError):
        locs = []
    j["locations_count"] = len(locs)
    j["locations_all"]   = "\n".join(locs) if len(locs) > 1 else ""
    j["refreshed_at"]    = j.get("refreshed_at")
    return j


def _norm_ws(val: object) -> object:
    """Collapse internal whitespace runs to a single space and strip ends.

    Used when comparing grouped fields (e.g. titles from different sources) so
    cosmetic whitespace differences — like a stray double space — don't make an
    otherwise-identical field render as '(varied)'. Non-string values pass through.
    """
    if not isinstance(val, str):
        return val
    return " ".join(val.split())


def _group_field(sub_rows: list[dict], key: str, fmt=None) -> object:
    """Return the uniform value across all sub-rows, or '(varied)' if they differ.

    An optional fmt callable is applied to each raw value before comparison
    (e.g. to truncate timestamps to date strings). Returns None if every value
    is falsy (template renders it as '—').
    """
    vals = [(fmt(s.get(key)) if fmt else s.get(key)) for s in sub_rows]
    if not vals:
        return None
    first = vals[0]
    return first if all(v == first for v in vals) else GROUP_VARIED


def _group_earliest_date(sub_rows: list[dict], key: str) -> "str | None":
    """Earliest date across the group for a 'first seen'/'first posted' column (as YYYY-MM-DD).

    Unlike other collapsed fields, dates have a meaningful group aggregate: the group was
    first seen / first posted on its EARLIEST member's date, so we show that MIN rather than
    an opaque '(varied)' when members differ. Dates are stored as ISO strings (date or
    timestamp), so a lexical MIN over the YYYY-MM-DD prefix is chronological. Ignores missing
    values; None (rendered '—') when the whole group lacks the date. Matches the SQL MIN() the
    grouped view sorts these columns by, so display and sort agree."""
    dates = [(s.get(key) or "")[:10] for s in sub_rows]
    dates = [d for d in dates if d]
    return min(dates) if dates else None


def _root_sub_row(sub_rows: list[dict], group_key) -> "dict | None":
    """The canonical root's processed sub-row (job_id == group_key), or the first sub-row
    when the root is filtered out of the current view.

    This is the posting a grouped header speaks for: its title/salary/etc. stand in for the
    whole group, so a fuzzy group whose members carry slightly different values ('- AI' vs
    '-Ai/ML' titles, or feed-noise salary differences) shows one real, identifiable value
    instead of an opaque '(varied)' — the template appends a small '(varies)' note when the
    members disagree (see the *_varies flags in build_grouped_job). Falling back to the first
    sub-row keeps it non-null when the root itself doesn't pass the active filter."""
    return next((s for s in sub_rows if s.get("job_id") == group_key),
                sub_rows[0] if sub_rows else None)


def group_member_ids(db: sqlite3.Connection, job_id: str) -> list[str]:
    """All job_ids in this job's current fuzzy-match group (canonical root + members).

    Used to fan out notes and attachments across the group: writes propagate to
    every current member so each keeps its own copy if the group is later split.
    Returns just [job_id] if the job doesn't exist.
    """
    row = db.execute("SELECT canonical_id FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    if not row:
        return [job_id]
    root = row["canonical_id"] or job_id
    rows = db.execute(
        "SELECT job_id FROM jobs WHERE canonical_id = ? OR (canonical_id IS NULL AND job_id = ?)",
        (root, root),
    ).fetchall()
    return [r["job_id"] for r in rows] or [job_id]


def fetch_sub_rows(db: sqlite3.Connection, group_key: str,
                   where: str, params: list,
                   hotlist: "set[str] | frozenset" = frozenset(),
                   fx: "dict[str, float] | None" = None,
                   masked_names: "frozenset" = frozenset()) -> list[dict]:
    """Fetch all jobs belonging to a canonical group.

    A group contains:
      - the canonical job itself (canonical_id IS NULL AND job_id = group_key)
      - all fuzzy duplicates that point at it (canonical_id = group_key)
    """
    and_clause = f"{where} AND " if where else "WHERE "
    join = _jss_join(_current_search_id())
    rows = db.execute(
        f"SELECT {_JSS_COLS}, jobs.* FROM jobs {join} {and_clause}"
        "(canonical_id = ? OR (canonical_id IS NULL AND jobs.job_id = ?)) ORDER BY location",
        params + [group_key, group_key],
    ).fetchall()
    return [process_job_row(r, hotlist, fx, masked_names) for r in rows]


def build_grouped_jobs(db: sqlite3.Connection, headers: list, where: str, params: list,
                       hotlist: "set[str] | frozenset" = frozenset(),
                       fx: "dict[str, float] | None" = None,
                       masked_names: "frozenset" = frozenset()) -> list[dict]:
    """Build one display row per grouped header, dropping any group left with no visible members.

    The headers and their sub-rows come from two separate queries with no transaction between
    them, so a writer (ingest's auto-ghost/close/reset, or a fuzzy relink that re-points
    canonical_id) can land in the gap: the header was counted under the old state, but by the
    time we fetch its members none still match the filter. That group has nothing to show, and
    rendering it anyway produced a row with no job_id, no title and no locations_count — which
    the template then blew up on ('dict object' has no attribute 'locations_count').

    Dropping it is right on the merits, not just defensive: the group genuinely has no rows in
    this view any more. The page's `total` (a separate COUNT) can be one high for that request;
    not worth a transaction to fix, since the next load recomputes both consistently.
    """
    jobs = []
    for h in headers:
        sub_rows = fetch_sub_rows(db, h["group_key"], where, params, hotlist, fx, masked_names)
        if not sub_rows:
            continue
        jobs.append(build_grouped_job(h, sub_rows))
    return jobs


_LINK_KEYS = ("posting_url", "posting_host", "application_url", "application_host")


def _first_links(rows: list[dict]) -> dict:
    """Each link (with its host) from the first row that has it."""
    out = {}
    for col in ("posting", "application"):
        hit = next((r for r in rows if r.get(f"{col}_url")), {})
        out[f"{col}_url"], out[f"{col}_host"] = hit.get(f"{col}_url"), hit.get(f"{col}_host")
    return out


def deepest_link(job_url: "str | None", posting_url: "str | None",
                 application_url: "str | None") -> "tuple[str, str] | None":
    """``(url, label)`` for the furthest step toward applying that we know, or None.

    The application, else the posting behind LinkedIn's Apply button, else the listing
    itself. Each fallback still gets there, just with more clicks; that order is the whole
    rule, and the preview panel's Apply link and the weekly report both use it so they can't
    disagree about where "where you applied" is. The label names the host because that is
    what we actually know: which site the link opens, not whose site it is."""
    if application_url:
        return application_url, f"Apply at {host_from_url(application_url) or 'the application'}"
    if posting_url:
        return posting_url, f"Apply from the posting at {host_from_url(posting_url) or 'its site'}"
    if job_url:
        return job_url, ("Apply on LinkedIn" if unmask.is_linkedin_url(job_url)
                         else f"Apply at {host_from_url(job_url) or 'the listing'}")
    return None


def build_grouped_job(header: sqlite3.Row, sub_rows: list[dict]) -> dict:
    """Assemble the display dict for one grouped (matched-jobs) header row.

    Combines the aggregate header with its processed sub-rows: a single title/company
    (or '(varied)' when sub-rows disagree), collapsed status/viability/salary/labels/
    applied/posted (each the shared value or '(varied)'), override flags, and the
    sub_rows for the expandable detail. A single-job "group" is flattened to behave like
    an ordinary flat row.
    """
    h             = dict(header)
    # is_fuzzy_group: more than one job in this canonical group (canonical + ≥1 duplicate)
    is_fuzzy_group = h["location_count"] > 1
    multi          = is_fuzzy_group
    # Title/salary may vary within a fuzzy group (different titles/salaries from different
    # sources). Rather than collapse a genuine variation to an unhelpful '(varied)' (which
    # hides *what* the group is / *what* it pays), show the canonical root's concrete value
    # and set a *_varies flag so the template appends a small '(varies)'. Compare
    # whitespace-normalized titles (and rounded salary_display strings) so cosmetic feed
    # noise doesn't count as a real variation. Company keeps the plain '(varied)' behaviour.
    root_row     = _root_sub_row(sub_rows, h["group_key"])
    title_norms  = {_norm_ws(s.get("title")) for s in sub_rows}
    title_varies = len(title_norms) > 1
    title        = root_row.get("title") if root_row else None
    salary_displays = {s.get("salary_display") for s in sub_rows}
    salary_varies   = len(salary_displays) > 1
    company = _group_field(sub_rows, "company_display", fmt=_norm_ws)
    sub_statuses      = [s.get("status", "new") for s in sub_rows]
    unique_statuses   = set(sub_statuses)
    unique_viabilities = {s.get("viability") for s in sub_rows}
    # All distinct reasons per level (in member order, deduped), so a level's badge tooltip
    # shows EVERY posting's reasoning at that level — not just one representative.
    _reasons_by_level: dict[str, list[str]] = {}
    for s in sub_rows:
        v, r = s.get("viability"), s.get("viability_reason")
        if v and r:
            lst = _reasons_by_level.setdefault(v, [])
            if r not in lst:
                lst.append(r)
    # Viability/labels/source are set-like "tags": a mixed group shows the UNION of the
    # distinct values (one badge each) rather than an opaque '(varied)'. Viability badges run
    # best→worst; each carries its colour, whether any posting at that level is stale (dimmed),
    # and every reason at that level (bulleted when more than one) as a tooltip.
    def _level_badge(lv: str) -> dict:
        stale   = any(s.get("viability_stale") for s in sub_rows if s.get("viability") == lv)
        reasons = _reasons_by_level.get(lv, [])
        if len(reasons) == 1:
            body = f"{lv}: {reasons[0]}"
        elif reasons:
            body = f"{lv}:\n" + "\n".join(f"• {r}" for r in reasons)
        else:
            body = ""
        title = ("Stale — re-run rescore_viability.sh\n\n" if stale else "") + body
        return {"level": lv, "color": VIABILITY_COLORS.get(lv, ""), "stale": stale, "title": title}
    group_viabilities = [_level_badge(lv) for lv in ("high", "medium", "low")
                         if lv in unique_viabilities]
    # Scalar hint for the status-select's data-viability: the level when the group agrees,
    # else '' (a mixed group has no single level to hint).
    group_viability = group_viabilities[0]["level"] if len(group_viabilities) == 1 else ""
    # Union of the distinct sources present, one badge each (display name + badge class).
    group_sources = [
        {"value": src, "display": SOURCE_NAMES.get(src, src),
         "badge": SOURCE_BADGE_CLASSES.get(src, SOURCE_BADGE_DEFAULT)}
        for src in sorted({s.get("source") for s in sub_rows if s.get("source")})
    ]

    job = {
        "title":            title,
        "title_varies":     title_varies,
        "salary_varies":    salary_varies,
        "company":          company,
        "company_display":  company,
        # Group-level employer site: first sub-row that has one (members of a real
        # employer group share it; a mixed fuzzy group just links whichever resolves).
        "company_url":      next((s.get("company_url") for s in sub_rows if s.get("company_url")), None),
        # The group's links: the first member that has each, like company_url. Reposts of one
        # aggregator listing share them by fan-out, and an extraction promotes the posting it
        # was applied to, so in practice this is usually the root's.
        **_first_links(sub_rows),
        # Group is hot if any member is a new/reviewing job at a hotlisted employer.
        "is_hot":           any(s.get("is_hot") for s in sub_rows),
        "location_count":   h["location_count"],
        # Group's comp band is the canonical root's (see _root_pref) — feeds the salary-cell
        # comp-search icon and the salary column sort, matching the displayed group_salary.
        "salary_min":       h.get("salary_min"),
        "salary_max":       h.get("salary_max"),
        "multi":            multi,
        "is_fuzzy_group":   is_fuzzy_group,
        "sub_rows":         sub_rows,
        "preview_job_id":   sub_rows[0]["job_id"] if sub_rows else None,
        "group_status":     next(iter(unique_statuses)) if len(unique_statuses) == 1 else None,
        "group_sources":    group_sources,
        "sub_job_ids":      [s["job_id"] for s in sub_rows if s.get("job_id")],
        "has_company_override":    any(s.get("company_actual") for s in sub_rows),
        # Masked if ANY member is still showing an aggregator as the employer — the badge
        # is a to-do marker, and a group with one un-unmasked member still has work left.
        "is_masked_employer":      any(s.get("is_masked_employer") for s in sub_rows),
        "has_title_override":      any(s.get("has_title_override") for s in sub_rows),
        "has_salary_override":     any(s.get("has_salary_override") for s in sub_rows),
        "group_viability":   group_viability,
        "group_viabilities": group_viabilities,
        "group_applied":    _group_field(sub_rows, "applied_at",
                                         fmt=lambda v: (v or "")[:10]),
        # Root's salary string (not '(varied)'): the canonical posting's band, with the
        # template flagging '(varies)' when members differ — see salary_varies.
        "group_salary":     root_row.get("salary_display") if root_row else None,
        # USD-equivalent hover for the group row, mirroring group_salary's source (the root's).
        "group_salary_usd": root_row.get("salary_usd_display") if root_row else None,
        # Union of every label across the group (sorted), rendered as one badge each.
        "group_labels":     sorted({lbl for s in sub_rows for lbl in (s.get("labels") or [])}),
        # Dates use the group's earliest member (MIN), the meaningful "first seen/posted"
        # value, rather than '(varied)' — matches the SQL MIN() these columns sort by.
        "group_posted":     _group_earliest_date(sub_rows, "posted_date"),
        "group_first_seen": _group_earliest_date(sub_rows, "first_seen"),
    }
    if not multi:
        # A single-posting group renders through the flat-row template, which reads these keys
        # unconditionally — so fill them even when sub_rows came back empty (see
        # build_grouped_jobs: a writer can empty a group between the two queries). Callers drop
        # such groups, but keeping this total means no caller can produce a dict that the
        # template explodes on.
        s = sub_rows[0] if sub_rows else {}
        job.update({
            "job_id":           s.get("job_id"),
            "job_url":          s.get("job_url"),
            # The scraped title, for the "originally: …" tooltip on the override "*". The
            # single-location row template reads job.title_original (same as a flat row);
            # without this it renders an empty "originally:" for an overridden single job.
            "title_original":   s.get("title_original"),
            "location_primary": s.get("location") or "—",
            "locations_all":    s.get("locations_all", ""),
            "locations_count":  s.get("locations_count", 1),
            "refreshed_at":     s.get("refreshed_at"),
            "salary_display":   s.get("salary_display", ""),
            # The USD-equivalent hover must ride along too — the single-row template renders
            # salary_text(job.salary_display, job.salary_usd_display) like a flat row, so without
            # this a non-USD single-posting group shows no tooltip (the grouped-header path uses
            # group_salary_usd instead).
            "salary_usd_display": s.get("salary_usd_display"),
            "salary_min":       s.get("salary_min"),
            "salary_max":       s.get("salary_max"),
            "labels":           s.get("labels", []),
            "source":           s.get("source", "linkedin"),
            "source_display":   s.get("source_display", ""),
            "status":           s.get("status", "new"),
            "status_color":     s.get("status_color", "secondary"),
            "applied_at":       s.get("applied_at"),
            "posted_date":      s.get("posted_date", ""),
            "first_seen":       s.get("first_seen", ""),
            "viability":        s.get("viability"),
            "viability_reason": s.get("viability_reason"),
            "viability_color":  s.get("viability_color", ""),
            "viability_stale":  s.get("viability_stale", False),
            "description_truncated": s.get("description_truncated", 0),
            "company":          s.get("company", ""),
            "company_actual":   s.get("company_actual"),
            "company_display":  s.get("company_display", ""),
            "company_url":      s.get("company_url"),
            # A single-posting group renders as a flat row, so it shows ITS OWN links.
            **{k: s.get(k) for k in _LINK_KEYS},
            "salary_min_feed":  s.get("salary_min_feed"),
            "salary_max_feed":  s.get("salary_max_feed"),
            "salary_feed_display": s.get("salary_feed_display", ""),
            "has_salary_override": s.get("has_salary_override", False),
        })
    return job


def employer_having(employer: str | None) -> tuple[str, list]:
    """HAVING clause + params filing a canonical group under one employer.

    A group is assigned to MIN(effective company), so a fuzzy group spanning two
    company names lands under exactly one employer (never split or double-counted).
    """
    if employer is None:
        return f"HAVING MIN({EMPLOYER_EXPR}) IS NULL", []
    return f"HAVING MIN({EMPLOYER_EXPR}) = ? COLLATE NOCASE", [employer]


def employer_where(where: str, params: list, employer: str | None) -> tuple[str, list]:
    """Append an effective-company predicate to a WHERE clause (flat fetch)."""
    clause = f"{where} AND " if where else "WHERE "
    if employer is None:
        return f"{clause}{EMPLOYER_EXPR} IS NULL", list(params)
    return f"{clause}{EMPLOYER_EXPR} = ? COLLATE NOCASE", list(params) + [employer]


def available_labels(db: sqlite3.Connection) -> list[dict]:
    rows = db.execute(
        "SELECT DISTINCT je.value FROM jobs, json_each(jobs.labels) je ORDER BY je.value"
    ).fetchall()
    names = _label_names()
    return [
        {"value": r["value"], "label": names.get(r["value"], r["value"].upper())}
        for r in rows
    ]


def has_viability_scores(db: sqlite3.Connection) -> bool:
    """Return True if any jobs have been scored for viability in the current lens."""
    return db.execute(
        f"SELECT COUNT(*) FROM jobs {_jss_join(_current_search_id())} WHERE jss.viability IS NOT NULL"
    ).fetchone()[0] > 0


def available_sources(db: sqlite3.Connection) -> list[dict]:
    rows = db.execute("SELECT DISTINCT source FROM jobs ORDER BY source").fetchall()
    return [
        {"value": r["source"], "label": SOURCE_NAMES.get(r["source"], r["source"])}
        for r in rows
    ]


def sort_url(col: str, current_sort: str, current_dir: str,
             label: str, group_match: bool, group_employer: bool,
             status_filter: str, q: str = "",
             source: str = "", viability: str = "", emp_dir: str = "asc",
             return_to: str = "", comp: str = "", per_page: str = "25") -> str:
    if current_sort != col:
        # Not currently sorted by this column — start ascending.
        new_sort, new_dir = col, "asc"
    elif current_dir == "asc":
        # First click already done — go descending.
        new_sort, new_dir = col, "desc"
    else:
        # Second click already done — clear back to default.
        new_sort, new_dir = DEFAULT_SORT, DEFAULT_DIR
    return url_for("index", sort=new_sort, dir=new_dir,
                   label=label or None,
                   group_match="1" if group_match else "0",
                   group_employer="1" if group_employer else "0",
                   emp_dir=emp_dir if emp_dir != "asc" else None,
                   source=source or None, viability=viability or None,
                   status_filter=status_filter, q=q or None,
                   return_to=return_to or None, comp=comp or None,
                   per_page=per_page if per_page != str(PER_PAGE) else None, page=1)


@app.route("/")
def index():
    """The main jobs table. Reads all view state from query params (filters, sort,
    paging, the two grouping axes, free-text/comp search, and the search-all return
    target), builds the shared WHERE + ORDER, then renders jobs.html via one of three
    paths: flat rows, matched-jobs grouping (per canonical group), or employer grouping
    (sections keyed on effective company, each containing flat or grouped rows). All
    branches reuse build_where/process_job_row/build_grouped_job so they stay consistent.
    """
    db = get_db()
    hotlist = get_hotlist(db)  # employer keys to highlight new/reviewing jobs for
    fx = get_fx_rates()        # USD-equivalent hover rates (None → no tooltip); loaded once per request

    label         = request.args.get("label", "")
    q             = request.args.get("q", "").strip()
    sort          = request.args.get("sort", DEFAULT_SORT)
    direction     = request.args.get("dir", DEFAULT_DIR)
    status_filter = request.args.get("status_filter", DEFAULT_STATUS_FILTER)
    source        = request.args.get("source", "")
    viability     = request.args.get("viability", "")
    page          = max(1, request.args.get("page", 1, type=int))

    # Two independent grouping axes (replacing the old single `view` toggle):
    #   group_match    — fuzzy/canonical "matched jobs" grouping (old view=grouped)
    #   group_employer — outer grouping by effective company name
    # Backward-compat: honour an old ?view=grouped|flat link when group_match is absent.
    legacy_view = request.args.get("view")
    match_default = "0" if legacy_view == "flat" else "1"
    group_match    = request.args.get("group_match", match_default) == "1"
    group_employer = request.args.get("group_employer", "0") == "1"
    # The combined all-searches view is intrinsically flat: grouping keys on the global canonical_id
    # while membership is per-lens, so a canonical group can straddle searches — collapsing it would
    # fuse two independently-scored lenses' rows. Force flat + no employer sections so the (job,
    # search) tuple stays the unit, one labelled row each. is_all also drives the Search column and
    # the per-row write-target threading.
    view_id = _current_view_id()
    is_all  = view_id == ALL_SEARCHES
    if is_all:
        group_match = group_employer = False
    # `view` still drives ~6 column-layout conditionals in the template.
    view = "grouped" if group_match else "flat"
    # Employer-section order direction (group-by-employer only). Independent of the
    # within-section column sort, so reversing employers doesn't reset the row sort.
    emp_dir = request.args.get("emp_dir", "asc")
    if emp_dir not in ("asc", "desc"):
        emp_dir = "asc"
    # "Search all" stashes the prior filtered view here so the search ✕ can restore
    # it. Only accept a local path (no open-redirect via //host or backslashes).
    return_to = request.args.get("return_to", "")
    if not return_to.startswith("/") or return_to.startswith("//") or "\\" in return_to:
        return_to = ""
    # Exact comp-range search (from the salary-cell icon): comp = "min-max", either
    # bound optional. Matches the full salary signature, including a null bound.
    comp, comp_min, comp_max, comp_active = parse_comp(request.args.get("comp", ""))
    comp_display = format_salary({"salary_min": comp_min, "salary_max": comp_max}) if comp_active else ""
    # Page size: 25/50/100/200, or "all" (single page, no LIMIT).
    per_page = request.args.get("per_page", str(PER_PAGE))
    if per_page not in PER_PAGE_OPTIONS:
        per_page = str(PER_PAGE)

    if sort not in SORTABLE_COLS:
        sort = DEFAULT_SORT
    if direction not in ("asc", "desc"):
        direction = DEFAULT_DIR
    if status_filter not in STATUS_FILTERS:
        status_filter = DEFAULT_STATUS_FILTER
    if source not in SOURCE_NAMES and source != "":
        source = ""
    if viability not in ("high", "medium", "low", "unscored", ""):
        viability = ""
    if view == "grouped" and sort == "location":
        sort = DEFAULT_SORT

    # "Masked employer" filter: postings whose employer of record is a configured aggregator
    # and that nobody has unmasked yet. Resolved once per request — config is hot-reloaded, so
    # reading it per row would be both wasteful and inconsistent within one page.
    masked_names = _masked_company_keys()
    masked_only = _is_truthy(request.args.get("masked"))
    where, params = build_where(label, status_filter, q, source, viability,
                                comp_active, comp_min, comp_max,
                                masked=masked_only, masked_names=masked_names)
    # Per-lens state join for this request's lens. ALL_SEARCHES unfilters the join → one row per
    # (job, search) tuple; a concrete id scopes to that single lens.
    join = _jss_join(view_id)
    # Catch-up backlog size for the toolbar button. Counted separately from `total` because total
    # counts the view's own unit (groups, or employer sections) under whatever status filter is
    # active, while catch-up always acts on individual `new` postings — the button has to name the
    # number it will really bury. Skipped entirely in the all-lenses view, where the action is
    # hidden anyway, so we don't pay for the query.
    if is_all:
        catchup_count = 0
    else:
        _cu_where, _cu_params = catchup_where(label, q, source, viability,
                                              comp_active, comp_min, comp_max)
        catchup_count = db.execute(
            FLAT_COUNT.format(join=join, where=_cu_where), _cu_params).fetchone()[0]
    _TEXT_COLS = {"title", "company", "location"}
    if sort == "status":
        # Grouped view sorts by the header's status aggregate (alias); flat by the joined
        # per-lens status. Bare `status` is ambiguous in flat (dormant jobs.status + jss alias).
        sort_expr = ("status COLLATE NOCASE" if view == "grouped" else "jss.status COLLATE NOCASE")
    elif sort == "company":
        # Sort by the *effective* (override-aware) company so the order matches what
        # the table shows. A company_actual override otherwise sorts by the hidden
        # original name. Grouped queries expose it as the company_eff aggregate;
        # flat rows compute it inline.
        sort_expr = ("company_eff COLLATE NOCASE" if view == "grouped"
                     else "COALESCE(company_actual, company) COLLATE NOCASE")
    elif sort == "title":
        # Effective (override-aware) title, matching what the table shows. Grouped exposes
        # it via the `title` aggregate (already COALESCE'd); flat rows compute it inline.
        sort_expr = ("title COLLATE NOCASE" if view == "grouped"
                     else "COALESCE(title_actual, title) COLLATE NOCASE")
    elif sort == "salary_min":
        # Sort by effective (override-aware) salary. The grouped query already
        # aliases salary_min to the effective aggregate; flat rows compute it inline.
        sort_expr = ("salary_min" if view == "grouped" else EFF_SALARY_MIN)
    elif sort == "first_seen":
        # first_seen is on both jobs and jss now — grouped exposes the MIN(jobs.first_seen)
        # alias; flat qualifies to the shared jobs column.
        sort_expr = ("first_seen" if view == "grouped" else "jobs.first_seen")
    elif sort == "applied_at":
        # Per-lens (jss). Qualified so it's unambiguous; in grouped it's a lenient pick.
        sort_expr = "jss.applied_at"
    elif sort in _TEXT_COLS:
        sort_expr = f"{sort} COLLATE NOCASE"
    else:
        sort_expr = sort
    # For applied_at, NULLs sort first when descending so unapplied jobs
    # bubble to the top — making it easy to find jobs still needing action.
    # All other columns keep NULLs last in both directions.
    _NULLS_FIRST_DESC = {"applied_at"}
    nulls = "NULLS FIRST" if (sort in _NULLS_FIRST_DESC and direction == "desc") else "NULLS LAST"
    order  = f"ORDER BY {sort_expr} {direction.upper()} {nulls}"
    # "all" → single page, no LIMIT (SQLite treats LIMIT -1 as unlimited).
    if per_page == "all":
        page, limit, offset = 1, -1, 0
    else:
        limit  = int(per_page)
        offset = (page - 1) * limit

    employer_groups = None
    jobs = None

    if group_employer:
        # Paginate per employer; each employer is shown whole. The Company column
        # header re-orders the employer sections (emp_dir, asc/desc) independently
        # of the within-section column sort, which orders jobs inside each employer.
        if group_match:
            page_sql, count_sql = EMPLOYER_PAGE_GROUPED, EMPLOYER_COUNT_GROUPED
        else:
            page_sql, count_sql = EMPLOYER_PAGE_FLAT, EMPLOYER_COUNT_FLAT
        total    = db.execute(count_sql.format(join=join, where=where), params).fetchone()[0]
        emp_rows = db.execute(page_sql.format(join=join, where=where, dir=emp_dir.upper()),
                              params + [limit, offset]).fetchall()
        employer_groups = []
        for er in emp_rows:
            employer = er["employer"]
            if group_match:
                having, hparams = employer_having(employer)
                headers = db.execute(
                    GROUPED_HEADERS_EMP.format(join=join, where=where, having=having, order=order),
                    params + hparams + [-1, 0]).fetchall()
                emp_jobs = build_grouped_jobs(db, headers, where, params, hotlist, fx, masked_names)
                job_count = sum(j["location_count"] for j in emp_jobs)
            else:
                ewhere, eparams = employer_where(where, params, employer)
                rows = db.execute(FLAT_SELECT.format(join=join, where=ewhere, order=order),
                                  eparams + [-1, 0]).fetchall()
                emp_jobs = [process_job_row(r, hotlist, fx, masked_names) for r in rows]
                job_count = len(emp_jobs)
            employer_groups.append({
                "employer_name": employer or "(no company)",
                "job_count":     job_count,
                "jobs":          emp_jobs,
            })
    elif group_match:
        total   = db.execute(GROUPED_COUNT.format(join=join, where=where), params).fetchone()[0]
        headers = db.execute(GROUPED_HEADERS.format(join=join, where=where, order=order),
                             params + [limit, offset]).fetchall()
        jobs = build_grouped_jobs(db, headers, where, params, hotlist, fx, masked_names)
    else:
        total = db.execute(FLAT_COUNT.format(join=join, where=where), params).fetchone()[0]
        rows  = db.execute(FLAT_SELECT.format(join=join, where=where, order=order),
                           params + [limit, offset]).fetchall()
        jobs  = [process_job_row(r, hotlist, fx, masked_names) for r in rows]

    total_pages          = 1 if per_page == "all" else max(1, math.ceil(total / limit))
    lens_new_counts      = new_counts_by_lens(db)
    labels               = available_labels(db)
    sources              = available_sources(db)
    show_viability_filter = has_viability_scores(db)
    col_urls             = {
        col: sort_url(col, sort, direction, label, group_match, group_employer,
                      status_filter, q, source, viability, emp_dir, return_to, comp, per_page)
        for col in SORTABLE_COLS
    }
    # Link on the Company header (employer mode only): flip the employer-section
    # order without disturbing the within-section column sort.
    emp_dir_url = url_for("index", sort=sort, dir=direction, label=label or None,
                          group_match="1" if group_match else "0",
                          group_employer="1" if group_employer else "0",
                          emp_dir="desc" if emp_dir == "asc" else "asc",
                          source=source or None, viability=viability or None,
                          status_filter=status_filter, q=q or None,
                          return_to=return_to or None, comp=comp or None,
                          per_page=per_page if per_page != str(PER_PAGE) else None, page=1)

    resp = make_response(render_template(
        "jobs.html",
        jobs=jobs,
        employer_groups=employer_groups,
        page=page,
        total_pages=total_pages,
        total=total,
        label=label,
        q=q,
        sort=sort,
        direction=direction,
        view=view,
        group_match=group_match,
        group_employer=group_employer,
        emp_dir=emp_dir,
        emp_dir_url=emp_dir_url,
        return_to=return_to,
        comp=comp,
        comp_display=comp_display,
        per_page=per_page,
        per_page_options=PER_PAGE_OPTIONS,
        status_filter=status_filter,
        catchup_count=catchup_count,
        status_filters=STATUS_FILTERS,
        statuses=STATUSES,
        status_colors=STATUS_COLORS,
        source_badges=SOURCE_BADGE_CLASSES,
        source_badge_default=SOURCE_BADGE_DEFAULT,
        labels=labels,
        # All configured labels (not just those already present in the data) for the
        # manual "Add job" form's label checkboxes.
        all_labels=[{"value": k, "label": v}
                    for k, v in sorted(_label_names().items(), key=lambda kv: kv[1].lower())],
        sources=sources,
        source=source,
        viability=viability,
        show_viability_filter=show_viability_filter,
        masked_only=masked_only,
        # Only offer the masked-employer filter when there are aggregators to filter by;
        # with none configured it would be a control that can only ever return nothing.
        has_aggregators=bool(masked_names),
        group_varied=GROUP_VARIED,
        col_urls=col_urls,
        # Multi-search lens selector: the configured searches and the active one. A single
        # (default) search means Path A — the selector is hidden in the template.
        searches=[{"id": s.id, "name": s.name} for s in current_config().searches],
        # The unreviewed badge on each lens button. The "All searches" total sums only the
        # configured lenses, so it always equals the buttons beside it. (The buttons-vs-dropdown
        # threshold is a Jinja global, not passed here.)
        lens_new_counts=lens_new_counts,
        lens_new_total=sum(lens_new_counts.values()),
        current_search=view_id,
        is_multi_search=current_config().is_multi_search,
        # Combined all-searches view: render the Search column + label, force flat, and have per-row
        # controls carry their own lens. all_searches_id lets the selector offer/select the option.
        is_all_view=is_all,
        all_searches_id=ALL_SEARCHES,
        search_names={s.id: s.name for s in current_config().searches},
        search_colors=_lens_colors(),
    ))
    # Sticky lens cookie so sort/filter/pagination links (which don't carry ?search=) keep the
    # viewed lens — including ALL_SEARCHES for the combined view. Concrete-lens writes still read it
    # back via _current_search_id; ALL_SEARCHES there safely falls to the default lens, and combined-
    # view per-row edits never rely on that (they pass an explicit valid search id).
    #
    # Not for the page's own idle refresh (jobs.html): nobody switched lens. A forgotten tab
    # reloading itself would otherwise re-point the cookie under a tab on another lens, and that
    # tab's next status change would be written to the wrong search.
    if request.args.get("refresh") != "idle":
        resp.set_cookie("search", view_id, samesite="Lax")
    return resp


def _parse_utc(ts: str | None) -> datetime | None:
    """Parse a stored UTC timestamp into a tz-aware UTC datetime, or None.

    The DB holds two shapes: 'YYYY-MM-DD HH:MM:SS' (SQLite CURRENT_TIMESTAMP and
    first_seen) and ISO 'YYYY-MM-DDTHH:MM:SSZ' (history event `ts`). Both are UTC;
    naive values are assumed UTC.
    """
    if not ts:
        return None
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    s = s.replace(" ", "T", 1)  # space form → ISO so fromisoformat accepts it
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


# Statuses that terminate an application, for the "interviewing → outcome" timing. An
# outcome is any of these reached after the interviewing stage began.
_OUTCOME_STATUSES = {"offered", "rejected", "withdrawn", "ghosted"}


def _status_timeline(history: list) -> list[tuple]:
    """(datetime, to_status) for each status-change event in a job's history, ascending in
    time. Events whose ts is missing or unparseable are dropped so they can't distort deltas."""
    tl = []
    for ev in history:
        if ev.get("event") != "status":
            continue
        dt = _parse_utc(ev.get("ts"))
        to = ev.get("to")
        if dt and to:
            tl.append((dt, to))
    tl.sort(key=lambda x: x[0])
    return tl


def _first_reach(timeline: list, statuses: set, after: datetime | None = None) -> datetime | None:
    """Earliest datetime the job entered any of `statuses`, at/after `after` when given."""
    for dt, to in timeline:
        if after is not None and dt < after:
            continue
        if to in statuses:
            return dt
    return None


def transition_time_stats(histories) -> dict:
    """Average elapsed days for key application transitions, from job status histories.

    For each job's status-event timeline, when both endpoints exist and are correctly
    ordered we add its elapsed days to the relevant bucket; each average carries its sample
    size `n` (small samples are common early in a search, so surfacing n matters). A job
    missing an endpoint simply doesn't contribute to that bucket. Pure/self-contained so
    the timing logic is unit-testable without the DB. Transitions:
      - applied → interviewing
      - interviewing → outcome (first offered/rejected/withdrawn/ghosted after it)
      - applied → rejected
    """
    buckets: dict[str, list] = {
        "applied_to_interviewing": [],
        "interviewing_to_outcome": [],
        "applied_to_rejected": [],
    }
    for history in histories:
        tl = _status_timeline(history)
        if not tl:
            continue
        applied      = _first_reach(tl, {"applied"})
        interviewing = _first_reach(tl, {"interviewing"})
        rejected     = _first_reach(tl, {"rejected"})
        if applied and interviewing and interviewing >= applied:
            buckets["applied_to_interviewing"].append((interviewing - applied).total_seconds() / 86400)
        if applied and rejected and rejected >= applied:
            buckets["applied_to_rejected"].append((rejected - applied).total_seconds() / 86400)
        if interviewing:
            outcome = _first_reach(tl, _OUTCOME_STATUSES, after=interviewing)
            if outcome:
                buckets["interviewing_to_outcome"].append((outcome - interviewing).total_seconds() / 86400)

    def _summary(vals: list) -> dict:
        return {"avg_days": round(sum(vals) / len(vals), 1) if vals else None, "n": len(vals)}

    return {k: _summary(v) for k, v in buckets.items()}


def _local_naive(dt: datetime) -> datetime:
    """Convert an aware UTC datetime to the server's local wall-clock time, naive.

    astimezone() with no argument applies the OS local zone with the correct DST
    offset for that specific instant, so per-instant bucketing stays accurate across
    spring/fall transitions; we drop tzinfo to compare against naive week bounds.
    """
    return dt.astimezone().replace(tzinfo=None)


def _week_bounds(anchor: datetime) -> tuple[datetime, datetime]:
    """Return [start, end) naive-local datetimes for the Sun→Sat week containing
    `anchor` (a naive-local datetime). End is the next Sunday 00:00 (exclusive)."""
    # weekday(): Mon=0..Sun=6 → days since the most recent Sunday.
    days_since_sun = (anchor.weekday() + 1) % 7
    start = datetime(anchor.year, anchor.month, anchor.day) - timedelta(days=days_since_sun)
    return start, start + timedelta(days=7)


def _default_report_anchor(now: datetime) -> datetime:
    """The week the report opens on: the PRIOR complete Sun->Sat week.

    "What did I do last week" is the dominant use — the report evidences a *completed*
    week of activity — and the current week is partial by definition, so opening on it
    invites printing a report missing days nobody will come back for. Seven days back
    lands in the previous week from any weekday, the Sunday included (where now-7d is
    the prior Sunday, that week's own first day)."""
    return now - timedelta(days=7)


def _week_range_numeric(start: datetime, end: datetime) -> str:
    """The week as an explicit numeric range, e.g. '11/22/2026 \u2013 11/28/2026'.

    The picker used to show the start date alone, which read as a bare '11/22/2026'
    with nothing to say whether it was the week's first or last day. `end` is the
    EXCLUSIVE bound (the next Sunday), so the last day displayed is end minus a day —
    naming `end` itself would advertise a date the report doesn't cover."""
    last = end - timedelta(days=1)
    # Not `%-m/%-d`: the unpadded directives are glibc/BSD extensions, and Windows' strftime
    # raises "Invalid format string" on them. Plain ints are unpadded on every OS.
    return (f"{start.month}/{start.day}/{start.year} \u2013 "
            f"{last.month}/{last.day}/{last.year}")


def _wants_all_activity(raw: str | None) -> bool:
    """Whether the report includes follow-up contacts, not just submitted applications."""
    return _is_truthy(raw)


@app.route("/report/weekly")
def report_weekly():
    """Printable weekly job-hunt-contact report (Sun→Sat, local time).

    Lists every role with a *contact* in the selected week — an application I
    submitted (applied_at) or a status change I/the employer made (CONTACT_STATUSES) —
    grouped by employer, with the application URL, applied date/time, and each in-week
    contact's date/time. Intended to evidence job-search activity for VA unemployment.

    `?week=YYYY-MM-DD` selects any day in the target week; the default is the prior
    complete week (see _default_report_anchor). `?all=1` includes follow-up contacts;
    without it the report lists only applications submitted during the week.
    """
    db = get_db()

    # Resolve the requested week from a date param (any day in the week); fall back to
    # the default week on absence or a malformed value.
    raw_week = request.args.get("week", "").strip()
    now = datetime.now()
    try:
        anchor = datetime.fromisoformat(raw_week) if raw_week else _default_report_anchor(now)
    except ValueError:
        anchor = _default_report_anchor(now)
    start, end = _week_bounds(anchor)
    show_all = _wants_all_activity(request.args.get("all"))

    # Narrow to jobs that could possibly contribute: anything applied-to, or with a
    # status change in its history. The week filter happens in Python (timestamps need
    # local-tz conversion). status/applied_at fan out across a matched group, so we
    # collapse to one entry per canonical group below.
    # Union per-lens state across ALL searches (the report is search-agnostic — you contacted
    # the employer regardless of which lens surfaced the job). One row per (job, search) with
    # activity; the (instant, status) de-dup below collapses a contact seen under two lenses.
    rows = db.execute(
        """SELECT jobs.job_id AS job_id, COALESCE(canonical_id, jobs.job_id) AS group_key,
                  canonical_id, title, title_actual, company, company_actual, company_url,
                  job_url, apply_url, posting_url, application_url,
                  jss.applied_at AS applied_at, jss.history AS history
           FROM jobs JOIN job_search_state jss ON jss.job_id = jobs.job_id
           WHERE jss.applied_at IS NOT NULL OR jss.history LIKE '%"event":"status"%'"""
    ).fetchall()

    groups: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        groups.setdefault(r["group_key"], []).append(r)

    employers: dict[str, list[dict]] = {}
    n_apps = n_responses = n_hidden_responses = 0
    for members in groups.values():
        # Representative posting for display: the canonical root if present (status and
        # applied_at fan out identically across members, so any member's timeline works).
        rep = next((m for m in members if m["canonical_id"] is None), members[0])

        # The application contact: applied_at is shared across the group; take any set one.
        applied_dt = next(
            (d for d in (_parse_utc(m["applied_at"]) for m in members) if d), None
        )

        # Union status-change contacts across members, de-duped by (instant, status) so a
        # real change fanned out to every member at one instant is counted once. Skip
        # *propagated* transitions (a duplicate adopting the group's already-decided status
        # on link/ingest, or a migration backfill): those carry their own later timestamp,
        # so they'd otherwise show as extra contacts the canonical's own log never recorded.
        contacts: dict[tuple[str, str], datetime] = {}
        for m in members:
            for ev in json.loads(m["history"] or "[]"):
                if ev.get("event") != "status" or ev.get("to") not in CONTACT_STATUSES:
                    continue
                if (ev.get("note") or "").startswith(_PROPAGATED_STATUS_NOTES):
                    continue
                dt = _parse_utc(ev.get("ts"))
                if dt:
                    contacts[(ev["ts"], ev["to"])] = dt

        # Keep only this week's contacts (local-time bucketed); the application counts as
        # a contact only if it, too, landed in the week.
        events: list[dict] = []
        applied_in_week = applied_dt is not None and start <= _local_naive(applied_dt) < end
        if applied_in_week:
            events.append({"dt": applied_dt, "label": CONTACT_LABELS["applied"], "kind": "applied"})
        for (_, to), dt in contacts.items():
            if start <= _local_naive(dt) < end:
                events.append({"dt": dt, "label": CONTACT_LABELS[to], "kind": to})
        if not events:
            continue

        events.sort(key=lambda e: e["dt"])

        follow_ups = sum(1 for e in events if e["kind"] != "applied")
        if show_all:
            n_responses += follow_ups
        else:
            # Applications-only is the default view: drop the follow-up contacts, and
            # with them any role whose *only* in-week activity was a follow-up. Tally
            # what's withheld rather than discarding it silently — this report is
            # unemployment evidence, so a default that omits real contacts has to be
            # able to say on screen that it did.
            n_hidden_responses += follow_ups
            events = [e for e in events if e["kind"] == "applied"]
            if not events:
                continue
        n_apps += 1 if applied_in_week else 0

        company = (rep["company_actual"] or rep["company"] or REPORT_PLACEHOLDER).strip()
        # Where you applied, which is what this report is evidence of: an application link
        # any member holds, else a posting link, else the feed's own apply link, else the
        # listing. The first two follow deepest_link's order (the preview's Apply link); the
        # feed's apply_url slots in before the listing because, where a feed has one, it is
        # the employer's own posting.
        def _member(col):
            return next((m[col] for m in members if (m[col] or "").strip()), None)
        url = (_member("application_url") or _member("posting_url") or _member("apply_url")
               or rep["job_url"])
        company_url = next((m["company_url"] for m in members if (m["company_url"] or "").strip()), None)
        employers.setdefault(company, []).append({
            "title": rep["title_actual"] or rep["title"] or REPORT_PLACEHOLDER,
            "job_id": rep["job_id"],  # representative posting, for the description preview panel
            "url": url,
            "company_url": company_url,
            "applied_at": _fmt_local(applied_dt),
            "applied_in_week": applied_in_week,
            "events": [{"when": _fmt_local(e["dt"]), "label": e["label"], "kind": e["kind"]}
                       for e in events],
            # Sort by the actual instant of the earliest in-week contact (events is already
            # chronological); the formatted "when" string wouldn't order by date.
            "_sort": events[0]["dt"],
        })

    # Alphabetical by employer; roles within an employer earliest-contact first. The
    # employer's site is the first role's that resolved one (roles share an employer).
    report = [
        {"company": c,
         "company_url": next((r["company_url"] for r in roles if r["company_url"]), None),
         "roles": sorted(roles, key=lambda r: r["_sort"])}
        for c, roles in sorted(employers.items(), key=lambda kv: kv[0].lower())
    ]

    return render_template(
        "report_weekly.html",
        report=report,
        week_label=(f"{start:%a %b} {start.day} – "      # .day, not %-d: see _week_range_numeric
                    f"{end - timedelta(days=1):%a %b} {(end - timedelta(days=1)).day}, "
                    f"{(end - timedelta(days=1)).year}"),
        week_range_numeric=_week_range_numeric(start, end),
        week_start_iso=f"{start:%Y-%m-%d}",
        prev_week=f"{(start - timedelta(days=1)):%Y-%m-%d}",
        next_week=f"{end:%Y-%m-%d}",
        # "This week" needs an explicit date now that the bare URL means last week.
        this_week=f"{now:%Y-%m-%d}",
        is_current_week=(start <= now < end),
        is_default_week=(start == _week_bounds(_default_report_anchor(now))[0]),
        show_all=show_all,
        n_apps=n_apps,
        n_responses=n_responses,
        n_hidden_responses=n_hidden_responses,
        n_employers=len(report),
        no_value=REPORT_PLACEHOLDER,
    )


# Shown in the weekly report where a posting has no company or title. Named rather than
# inlined because report_weekly.html compares against it (it hides the copy-to-clipboard
# icon on a placeholder — there is nothing there worth pasting into a form), and a second
# copy of the literal in the template would drift out of step without anything noticing.
REPORT_PLACEHOLDER = "—"


def _fmt_local(dt: datetime | None) -> str | None:
    """Format an aware UTC datetime as local wall time for the report, e.g.
    'Sun Jun 22, 2026 2:16 PM EDT'. Returns None for None."""
    if dt is None:
        return None
    local = dt.astimezone()
    hour = local.hour % 12 or 12                 # %-I, spelled portably (Windows lacks %-)
    return f"{local:%a %b} {local.day}, {local.year} {hour}:{local:%M %p %Z}"


@app.route("/stats")
def stats():
    """JSON for the stats modal: total jobs, counts by status, new-in-last-7-days,
    counts by label and by viability, and a stale-score count (active jobs only)."""
    db = get_db()
    # Stats are per-lens: every count scopes to the current search's members via the join.
    sid = _current_search_id()
    join = _jss_join(sid)
    total = db.execute(f"SELECT COUNT(*) FROM jobs {join}").fetchone()[0]
    by_status = {
        r["status"]: r["cnt"]
        for r in db.execute(
            f"SELECT jss.status AS status, COUNT(*) AS cnt FROM jobs {join} "
            "GROUP BY jss.status ORDER BY cnt DESC"
        ).fetchall()
    }
    new_7d = db.execute(
        f"SELECT COUNT(*) FROM jobs {join} WHERE jobs.first_seen >= datetime('now', '-7 days')"
    ).fetchone()[0]
    label_rows = db.execute(
        f"""SELECT je.value AS lbl, COUNT(*) AS cnt
           FROM jobs {join}, json_each(jobs.labels) je
           GROUP BY je.value ORDER BY cnt DESC"""
    ).fetchall()
    label_names = _label_names()
    by_label = [
        {"label": r["lbl"], "display": label_names.get(r["lbl"], r["lbl"].upper()), "count": r["cnt"]}
        for r in label_rows
    ]
    viability_rows = db.execute(
        f"SELECT COALESCE(jss.viability, 'unscored') AS level, COUNT(*) AS cnt "
        f"FROM jobs {join} GROUP BY level ORDER BY cnt DESC"
    ).fetchall()
    by_viability = {r["level"]: r["cnt"] for r in viability_rows}
    current_hash = _current_viability_hash()
    # Only flag stale scores on active jobs — old/closed/skipped jobs are
    # intentionally not rescored and would make this number misleadingly large.
    _, active_condition = STATUS_FILTERS["active"]
    viability_stale = db.execute(
        f"SELECT COUNT(*) FROM jobs {join} WHERE jss.viability IS NOT NULL "
        f"AND (jss.viability_prompt_hash != ? OR jss.needs_rescored = 1) AND {active_condition}",
        (current_hash,),
    ).fetchone()[0] if current_hash else 0
    # Application-pipeline timing, from status-event histories (per-lens). Narrow to jobs that
    # reached applied or interviewing (every measured transition starts at one of those) so we
    # don't parse history for the thousands of skipped/new postings that can't contribute.
    hist_rows = db.execute(
        f"SELECT jss.history AS history FROM jobs {join} "
        "WHERE jss.history LIKE '%\"to\":\"applied\"%' OR jss.history LIKE '%\"to\":\"interviewing\"%'"
    ).fetchall()
    transition_times = transition_time_stats(
        json.loads(r["history"] or "[]") for r in hist_rows
    )
    # Polite vs rude: of closed-out negative outcomes, how many employers said no (rejected)
    # vs went silent (ghosted). Withdrawn is your choice, not theirs, so it's excluded.
    rejected_n = by_status.get("rejected", 0)
    ghosted_n  = by_status.get("ghosted", 0)
    negatives  = rejected_n + ghosted_n
    outcome_split = {
        "rejected":   rejected_n,
        "ghosted":    ghosted_n,
        "polite_pct": round(rejected_n / negatives * 100, 1) if negatives else None,
    }
    return {
        # Which lens these numbers describe (the modal passes ?search= per tab; this echoes the
        # resolved id so a mismatch — e.g. an unknown id falling back to the default — is visible).
        "search_id": sid,
        "total": total,
        "by_status": by_status,
        "new_last_7_days": new_7d,
        "by_label": by_label,
        "by_viability": by_viability,
        "viability_stale": viability_stale,
        "transition_times": transition_times,
        "outcome_split": outcome_split,
    }


@app.route("/stats/history")
def stats_history():
    """JSON time series (last 7 days) of ingest_history inserted/updated/unchanged per
    day, for the activity chart. Scoped to the current lens (the ingest_history key carries
    the search_id prefix) so a freshly-created search doesn't show every search's activity.
    Returns empty arrays if the table doesn't exist yet."""
    db = get_db()
    scope_sql, scope_params = history_scope(_current_search_id())
    try:
        rows = db.execute(
            f"""
            SELECT DATE(run_at) AS day,
                   SUM(inserted)  AS inserted,
                   SUM(updated)   AS updated,
                   SUM(unchanged) AS unchanged
            FROM ingest_history
            WHERE {scope_sql} AND run_at >= datetime('now', '-7 days')
            GROUP BY DATE(run_at)
            ORDER BY day
            """,
            scope_params,
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    return {
        "days":      [r["day"]       for r in rows],
        "inserted":  [r["inserted"]  for r in rows],
        "updated":   [r["updated"]   for r in rows],
        "unchanged": [r["unchanged"] for r in rows],
    }


def viability_day_series(rows) -> dict:
    """Turn (day, viability, count) rows into aligned per-day high/medium/low arrays for the
    viability-over-time chart. A (day, level) combo absent from the rows becomes 0 so the
    three series stay the same length and index-align with `days`. Pure/testable."""
    by_day: dict[str, dict] = {}
    for day, viability, cnt in rows:
        bucket = by_day.setdefault(day, {"high": 0, "medium": 0, "low": 0})
        if viability in bucket:
            bucket[viability] = cnt
    days = sorted(by_day)
    return {
        "days":   days,
        "high":   [by_day[d]["high"]   for d in days],
        "medium": [by_day[d]["medium"] for d in days],
        "low":    [by_day[d]["low"]    for d in days],
    }


@app.route("/stats/viability_by_day")
def stats_viability_by_day():
    """Per-day counts of scored jobs by current viability (high/medium/low), bucketed by
    first_seen over the last 30 days — data for the viability-over-time stacked chart.
    Absolute counts only; the client derives the percentage view. Unscored jobs excluded.

    Optional ?label=<key> narrows to jobs carrying that label (e.g. 'nc', 'remote'), so the
    chart can show how one geography/tag is scoring. Filtered via the same labels-LIKE
    pattern the jobs list uses."""
    db = get_db()
    label = request.args.get("label", "").strip()
    params: list = []
    label_clause = ""
    if label:
        label_clause = "AND labels LIKE ?"
        params.append(f'%"{label}"%')
    rows = db.execute(
        f"""SELECT DATE(jobs.first_seen) AS day, jss.viability AS viability, COUNT(*) AS cnt
            FROM jobs {_jss_join(_current_search_id())}
            WHERE jss.viability IN ('high', 'medium', 'low')
              AND jobs.first_seen >= datetime('now', '-30 days')
              {label_clause}
            GROUP BY DATE(jobs.first_seen), jss.viability""",
        params,
    ).fetchall()
    return viability_day_series([(r["day"], r["viability"], r["cnt"]) for r in rows])


# Trailing windows offered by the stats modal's AI-cost toggle (None = all time). All are computed
# in one response so switching windows is instant client-side.
_COST_WINDOWS = {"all": None, "90": 90, "30": 30}


@app.route("/stats/cost")
def stats_cost():
    """JSON for the stats modal's "All lenses" tab: AI + Apify spend, from the spend ledger.

    Unlike the other stats routes this is deliberately NOT scoped to the current lens: comparing
    lenses side by side is the point (and so it reads the same under the "All searches" view).
    `current` is returned only so the UI can highlight the lens you're viewing. See spend_ledger for
    the accounting definitions (additive spend, tracked-job denominators, trailing windows)."""
    from ai_config import describe_pricing_overrides
    db = get_db()
    cfg = current_config()
    return {
        "daily":   spend.daily_spend_by_lens(db, days=30),
        "lenses":  {key: spend.lens_cost_summary(db, applied_statuses=_APPLIED_FAMILY,
                                                    window_days=days)
                    for key, days in _COST_WINDOWS.items()},
        "trend":   spend.trailing_cost_per_applied_series(db, applied_statuses=_APPLIED_FAMILY,
                                                             window_days=30, span_days=90),
        # Display names/colors for every configured lens; a ledger lens since removed from config
        # falls back to its raw id client-side.
        "names":   {s.id: s.name for s in cfg.searches},
        "colors":  _lens_colors(),
        "current": _current_view_id(),
        # Disclose local price overrides right where the money is displayed. Every figure in
        # this modal is derived from ledger rows priced at call time, so if some of those rows
        # were priced off the user's own file rather than the shipped table, that belongs next
        # to the numbers — not only in a log line they'd have to go looking for.
        "pricing_overrides": describe_pricing_overrides(),
    }


# ── Settings ──────────────────────────────────────────────────────────────────────────────
# A GUI onto the config files for someone who will not hand-edit TOML. The files remain the
# source of truth, and editing here is a file edit: everything is rendered from
# current_config() and written back as one verified replacement of one file, so a hand edit
# and a form save are the same operation and cannot diverge. A save is picked up by the next
# request's mtime check — no restart, except for the two pinned paths (see config_drift).
#
# The save path is deliberately paranoid in three places, each guarding a silent failure
# rather than a loud one: the mtime round-trip (cron and a hand edit both move the file under
# an open page), `verify_candidate` (the result must load AND differ in exactly the submitted
# keys), and the scoring-hash comparison (an edit to a prompt bills a re-score, so the number
# is shown before the click, not after).


def _config_file_view(path: "Path | None", secrets: "frozenset[str]") -> dict:
    """One config file as the settings page shows it: path, mtime, and its REDACTED text.

    Reads the file again rather than caching its text on AppConfig: the text is wanted by one
    page and would otherwise ride along in every mtime-reload for the whole process. Unreadable
    is reported, not raised — a settings page that 500s is useless precisely when something is
    wrong with the config."""
    view = {"path": str(path) if path else None, "name": path.name if path else None,
            "mtime": None, "mtime_raw": None, "text": None, "error": None}
    if path is None:
        return view
    try:
        # Two forms deliberately: `mtime` is for a human to read, `mtime_raw` is the
        # lost-update token the save round-trip compares. The displayed form is rounded to the
        # minute, so using it as the token would let a cron ingest's config rewrite and a
        # hand edit in the same minute pass as "unchanged".
        view["mtime_raw"] = path.stat().st_mtime
        view["mtime"] = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        view["text"] = settings_schema.redact_toml(path.read_text(encoding="utf-8"), secrets)
    except OSError as e:
        view["error"] = str(e)
    return view


def _inherited_labels(effective: dict, canonical_raw: dict, shipped: dict,
                      lens_raw: dict | None = None) -> dict:
    """ai_config.inherited_settings, with each parent turned into something a row can print.

    Two hops, not one. "not set" on [descriptions].model was already understating things —
    something IS in effect — but so is a bare "inherits [ai].model" when [ai].model is itself
    a value the user never chose. The chain commonly ends in config.toml.DEFAULT, and for a
    LENS field the parent sits on a different tab entirely, so "go look" is a poor answer.

    Which file a parent would live in is decided by its stanza: a per-search stanza is read
    from the lens's own file, anything else from the canonical. Kept here rather than in
    settings_schema because it is a question about FILES, which that module deliberately
    cannot see.
    """
    out = {}
    for dotted, (value, parent) in ai_config.inherited_settings(effective).items():
        stanza = parent.split(".")[0]
        owner = lens_raw if (lens_raw is not None and stanza in SEARCH_STANZAS) \
            else canonical_raw
        label = f"[{stanza}].{parent.split('.', 1)[1]}"
        if (settings_schema.value_in(owner or {}, tuple(parent.split("."))) is None
                and settings_schema.value_in(shipped or {}, tuple(parent.split("."))) is not None):
            label += f", itself from {DEFAULTS_SHIPPED}"
        out[dotted] = (value, label)
    return out


def _lens_advice(effective: dict) -> dict:
    """Per-field advice for one search, keyed by dotted path.

    Separate from `inert.py` because the first of these needs the pricing table and that
    module is deliberately pure. The dict shape is what keeps adding the next one from
    touching the template.
    """
    advice = {}
    if model := ai_config.scoring_model_advice(effective):
        advice["viability.model"] = model
    vcfg = effective.get("viability") or {}
    # Strongly recommended rather than REQUIRED, and the difference is a real case rather than
    # timidity: a search for fully-remote work anywhere on earth has nothing to say here, and
    # `inert.py` already reports the location_* trio as idle without it. What makes it worth
    # saying out loud anyway is that the omission is silent and total — with no location
    # criteria the geography sub-call never runs, so every job is rated as though where it is
    # didn't matter, and nothing on the job list hints that a whole dimension was skipped.
    # Only while scoring is on; advising about geography on a search that rates nothing is
    # noise about a feature that isn't running.
    if vcfg.get("enabled") and not str(vcfg.get("location_prompt") or "").strip():
        advice["viability.location_prompt"] = (
            "Strongly recommended: without it nothing checks a job's location against yours, "
            "so a role you could never take is rated the same as one down the road. Leave it "
            "empty only if location genuinely doesn't matter for this search.")
    return advice


def _global_resolved(cfg) -> list:
    """[(Section, [Resolved])] for the shared tab — the page's own resolution of every global.

    Extracted so `/settings/save` can ask the same question the renderer answered: "what value
    was in this box?". A field showing an inherited or shipped value posts that value back
    when the form is saved, and comparing it only against the DECLARED file would read that as
    a deliberate edit — so one save of an untouched tab would freeze every inherited and
    defaulted global into config.toml at today's values. Reconstructing the render server-side
    is what makes dropping those submissions a fact rather than a promise the page's JS makes.
    """
    return [(sec, settings_schema.resolve_section(
                sec, cfg.raw_canonical, cfg.shipped_defaults,
                _inherited_labels(cfg.shared, cfg.raw_canonical, cfg.shipped_defaults),
                inert.shared_settings(cfg.shared, cfg.raw_canonical)))
            for sec in settings_schema.SECTIONS if sec.scope == settings_schema.GLOBAL]


def _lens_resolved(search, canonical_raw: dict, shipped: dict, lens_defaults: dict) -> list:
    """[(Section, [Resolved])] for one lens. See `_global_resolved` for why it is separate."""
    own = search.own or {}
    inherited = _inherited_labels(search.config or {}, canonical_raw or {}, shipped or {}, own)
    return [(sec, settings_schema.resolve_section(
                sec, own, lens_defaults, inherited,
                inert.search_settings(search.config or {}, own),
                _lens_advice(search.config or {})))
            for sec in settings_schema.SECTIONS if sec.scope == settings_schema.LENS]


def _rendered_values(pairs: list) -> dict:
    """{dotted: the value the page put in that field} from either resolver's output."""
    return {r.field.dotted: r.raw for _sec, resolved in pairs for r in resolved}


def _draft_search(cfg) -> Search:
    """A search that does not exist yet, shaped like one that does.

    The "New search" tab renders through the SAME `_lens_resolved` path a live lens does,
    which is only possible because `Search` is a plain dataclass: a draft is one with
    `path=None` and an `own` of our choosing. The alternative — a second, hand-written copy
    of the fourteen `[viability]` fields in the template — drifts the first time a setting is
    added, and silently: the create form would simply stop offering the new one.

    `config` is built the way `load_config` builds a real search's (`{**shared,
    **overlay_defaults(lens_defaults, own)}`), because that is what `inert` and the scoring
    advice read — a draft inheriting `[ai].model` has to resolve it through the same cascade
    or the page would report a different model than the search will use. `_apply_resume` is
    deliberately not run: a draft has no resume_file, and that function REWRITES the prompt.
    """
    own = {stanza: dict(body) for stanza, body in settings_write.DRAFT_LENS_OWN.items()}
    return Search(id="", name="",
                  config={**cfg.shared, **overlay_defaults(cfg.lens_defaults, own)},
                  own=own, path=None)


def _lens_settings_view(search, secrets: "frozenset[str]", color: str = "",
                        canonical_raw: dict | None = None,
                        shipped: dict | None = None,
                        labels: dict | None = None,
                        lens_defaults: dict | None = None,
                        catalog: "apify_catalog.Catalog | None" = None) -> dict:
    """One search ("lens") as the settings page shows it.

    Reads `search.own` — the raw TOML of the lens's OWN file — not `search.config`. The latter
    is the effective config: it carries every inherited global (so the lens would appear to
    declare settings it doesn't), and `_apply_resume` has rewritten its viability prompt to
    include the whole resume. Neither is what the user wrote, and this page exists to show
    what they wrote."""
    own = search.own or {}
    vcfg = (search.config or {}).get("viability") or {}
    labels = labels or {}
    resume_text = vcfg.get("resume_text")
    return {
        "id": search.id,
        "name": search.name,
        # Same hue this search carries in the All-searches Search column and the stats tabs —
        # taken from _lens_colors() rather than recomputed, so one search is one colour
        # everywhere in the app.
        "color": color,
        "file": _config_file_view(search.path, secrets),
        "adopts_legacy": search.adopts_legacy,
        # `own` decides what this FILE says (see the Search.own/.config split); the inherited
        # map is built from `.config`, the effective merge, because a lens's per-feature
        # override falls back to [ai] in the shared file — which `own` cannot see.
        # Advice is keyed by dotted path like the inert rules, so a second one needs no new
        # plumbing. It reads the EFFECTIVE config (the model may be inherited), while the
        # fields themselves render from `own` — the same split everything else here observes.
        "sections": _lens_resolved(search, canonical_raw or {}, shipped or {},
                                   lens_defaults or {}),
        # Each feed paired with its index, because an array of tables is edited BY POSITION
        # (`config.set_table_entry`) — the page has to hand back the address it was looking at,
        # and `name` is not one: a file may already hold two feeds with the same name. The name
        # travels too, as the guard that refuses the write if the file moved underneath.
        "tasks": [{"index": i, "task": t,
                   # Two producers, one vocabulary. `inert` knows which settings this config
                   # gates off; `apify_catalog` knows what the ACCOUNT does and doesn't have.
                   # The account's verdict goes last — "there is no such task" outranks any
                   # observation about a key on a feed that was never going to run.
                   "inert": {**inert.task_settings(t, labels),
                             **apify_catalog.feed_notes(t, catalog)}}
                  for i, t in enumerate(own.get("tasks") or [])],
        "labels": dict(own.get("labels") or {}),
        # The loader already extracted the resume (and would have refused to load at all if it
        # couldn't), so its length is free here and is the one fact that says "the file you
        # pointed at is the one being read" — a silent typo'd path is impossible, but a resume
        # that extracted to garble is not.
        "resume_chars": len(resume_text) if isinstance(resume_text, str) else None,
    }


@app.route("/settings")
def settings():
    """Read-only view of every configuration file, rendered as (disabled) form fields."""
    cfg = current_config()
    secrets = settings_schema.secret_values(
        cfg.raw_canonical, *(s.own or {} for s in cfg.searches))
    colors = _lens_colors()
    # The union of every search's [labels], which is what _build_label_names consults before
    # falling back to a task's legacy `display` — so a label named in ANOTHER lens still wins.
    all_labels = {}
    for se in cfg.searches:
        all_labels.update(se.config.get("labels") or {})
    catalog = get_apify_catalog()
    # Every task name any search pulls from, so the page can say which of the account's tasks
    # nothing is reading. Across ALL searches deliberately: two lenses sharing one task is a
    # supported arrangement, so "unreferenced" is a question about the install, not a lens.
    configured_tasks = {str(t.get("name") or "")
                        for se in cfg.searches for t in (se.own or {}).get("tasks") or []}
    return render_template(
        "settings.html",
        canonical=_config_file_view(cfg.aliases_path, secrets),
        global_sections=_global_resolved(cfg),
        lenses=[_lens_settings_view(s, secrets, colors.get(s.id, ""),
                                    cfg.raw_canonical, cfg.shipped_defaults, all_labels,
                                    cfg.lens_defaults, catalog)
                for s in cfg.searches],
        # The "New search" tab, rendered from a synthetic Search so its fields come from the
        # same catalog and the same resolver as a live lens's. See `_draft_search`.
        draft_sections=_lens_resolved(_draft_search(cfg), cfg.raw_canonical,
                                      cfg.shipped_defaults, cfg.lens_defaults),
        # The account listing drives the two dropdowns and nothing else; None means the page
        # renders free-text boxes instead, which is a degraded editor rather than no editor.
        catalog=catalog,
        actor_kinds=apify_catalog.ACTOR_KINDS,
        # Task → kind, for every task whose kind can be told from its actor, so choosing a task
        # in an add-a-feed form sets Kind for you. The sibling precedent is what each feed is
        # set to NOW, with an absent `actor` read as the default it actually runs under.
        feed_kinds=apify_catalog.feed_kind_guesses(catalog, {
            str(t.get("name") or ""): str(t.get("actor") or apify_catalog.ACTOR_KINDS[0])
            for se in cfg.searches for t in (se.own or {}).get("tasks") or []}),
        unreferenced_tasks=apify_catalog.unreferenced_tasks(configured_tasks, catalog),
        aliases=dict(cfg.raw_canonical.get("company_aliases") or {}),
        # The resume library, which is cross-search state — hence the shared tab, and hence
        # one list serving every lens's pull-down. Each entry carries the path to write per
        # lens file, because `_apply_resume` resolves it against the declaring file's own
        # directory (see `_resume_entries`).
        resumes=_resume_entries(cfg, get_db()),
        aggregators=cfg.aggregators,
        extract_labels=settings_schema.EXTRACT_FIELD_LABELS,
        # Which file the board list came from, and whether it's the user's own copy.
        # "Forked" is a state you forget you are in, and being in it is the explanation for
        # "why doesn't my install know about that board?" — so the page says it out loud
        # rather than making someone deduce it from a filename.
        aggregators_file=(cfg.aggregators_path.name if cfg.aggregators_path else None),
        defaults_file=DEFAULTS_SHIPPED,
        # Passed in rather than mirrored in the template: a hand-written copy of this list
        # would let the page offer a box the route then refuses, which is the worst of both.
        uneditable=UNEDITABLE_FIELDS,
        aggregators_forked=(cfg.aggregators_path is not None
                            and cfg.aggregators_path.name == AGGREGATORS_LOCAL),
        drift=config_drift(),
    )


@app.route("/settings/secret/<path:dotted>")
def reveal_secret(dotted: str):
    """Plaintext of ONE credential, for the reveal button.

    Fetched on click rather than rendered into the page, so a credential is never in the HTML
    source, a saved page, or a snapshot golden. The catalog's secret list is the allowlist —
    anything not marked `kind="secret"` 404s — so this cannot be walked into a general
    config-dump endpoint by guessing paths.

    `?lens=<id>` reads a per-search file (the per-feature [viability].api_key override);
    without it the canonical config. Unknown lens → 404 rather than a silent fall back to the
    canonical, which would answer a question that wasn't asked."""
    if not settings_schema.is_secret(dotted):
        abort(404)
    cfg = current_config()
    lens_id = request.args.get("lens")
    if lens_id:
        search = cfg.get_search(lens_id)
        if search is None:
            abort(404)
        raw = search.own or {}
    else:
        raw = cfg.raw_canonical
    value = settings_schema.value_in(raw, dotted)
    return {"value": value if isinstance(value, str) else None,
            "set": isinstance(value, str) and bool(value)}


# Settings the save route refuses even though they are catalogued and writable in principle.
# Both BIND resources captured at startup (_PINNED_CONFIG_FIELDS): the open DB handle, its WAL
# files and the writer lock's identity; the attachments directory. Repointing one at a path
# that does not exist yet is not a config edit, it is a question — "move my data there" or
# "start fresh there" — and answering it wrongly either strands 46 attachment records or
# silently runs the app against an empty database. Until that flow exists, saying no here is
# the honest answer; the restart banner alone would not prevent the damage.
UNEDITABLE_FIELDS = {
    "basics.db_path": "the database file",
    "basics.uploads_dir": "the attachments folder",
}


def _save_target(cfg, search_id: "str | None") -> tuple:
    """(path, declared_dict, scope, label) for the file a save is aimed at, or (None, ...)."""
    if search_id:
        search = cfg.get_search(search_id)
        if search is None or search.path is None:
            return None, None, None, None
        return search.path, (search.own or {}), settings_schema.LENS, search.name
    return cfg.aliases_path, cfg.raw_canonical, settings_schema.GLOBAL, "shared settings"


def _scoring_hash_drift(before, after) -> dict[str, str]:
    """{search_id: new_hash} for every search whose scoring hash the edit would move.

    Computed by loading the CANDIDATE config and comparing real hashes, rather than from a
    list of hash-affecting keys. The list would be wrong: `viability.model` is not hashed, but
    it selects the model, and `effective_effort` folds effort in only when the model reasons —
    so whether an effort change moves the hash depends on another key's value. Asking the
    hash function is exact and stays correct when the inputs change.
    """
    old = {s.id: scoring_hash_for_config(s.config or {}) for s in before.searches}
    drift = {}
    for s in after.searches:
        new = scoring_hash_for_config(s.config or {})
        if new is not None and old.get(s.id) != new:
            drift[s.id] = new
    return drift


def _rescore_blast_radius(search_id: str, old_hash: "str | None") -> tuple[int, int]:
    """(jobs a scheduled run would re-score, auto-skipped jobs it would skip) for one lens.

    The first number uses `rescore_viability.DEFAULT_RUN_EXCLUDED_STATUSES` — the same tuple
    `build_selection` excludes — so the dialog cannot promise a figure the batch run then
    disagrees with. It counts rows holding the OLD hash, because a row that is already stale
    was going to be re-scored anyway and is not a cost of this edit.
    """
    db = get_db()
    marks = ",".join("?" * len(DEFAULT_RUN_EXCLUDED_STATUSES))
    due = db.execute(
        f"SELECT COUNT(*) FROM job_search_state WHERE search_id = ? "
        f"AND viability_prompt_hash IS ? AND status NOT IN ({marks})",
        (search_id, old_hash, *DEFAULT_RUN_EXCLUDED_STATUSES)).fetchone()[0]
    skipped = db.execute(
        "SELECT COUNT(*) FROM job_search_state WHERE search_id = ? AND status = 'autoskipped'",
        (search_id,)).fetchone()[0]
    return due, skipped


@app.post("/settings/save")
def save_settings():
    """Write the submitted settings into ONE config file, or refuse and write nothing.

    JSON in, JSON out, like the app's other 19 POST routes (there is no Flask `flash` here and
    no `secret_key` to support one). Body: `{search_id, mtime, changes: {dotted: value|null},
    confirm: {rescore: bool}}` — `null` means *delete the key*, which with the shipped
    defaults in a tracked file is exactly what "reset to default" means.

    The order of the guards is the point. Nothing is written until the candidate text has
    been built, re-parsed by the REAL loader, and compared key-for-key against the config
    that is live right now. A refusal at any step leaves the file byte-identical.
    """
    payload = request.get_json(silent=True) or {}
    submitted = payload.get("changes") or {}
    confirm = payload.get("confirm") or {}
    search_id = payload.get("search_id") or None
    if not isinstance(submitted, dict):
        return jsonify(error="bad request", message="changes must be an object"), 400

    cfg = current_config()
    path, declared, scope, label = _save_target(cfg, search_id)
    if path is None:
        return jsonify(error="unknown", message=f"No such search: {search_id}"), 404

    # Lost-update guard, same round-trip as /jobs/catchup's `expect`: the page rendered a
    # snapshot of this file, and cron, a migrator or a text editor can all have moved it
    # since. Overwriting blind would silently discard the other edit.
    try:
        live_mtime = path.stat().st_mtime
    except OSError as e:
        return jsonify(error="unreadable", message=f"Could not read {path.name}: {e}"), 500
    sent = payload.get("mtime")
    if sent is not None and abs(float(sent) - live_mtime) > 1e-6:
        return jsonify(error="stale", message=(
            f"{path.name} changed on disk since this page was loaded. Reload the page to see "
            f"the current values — nothing was written."), mtime=live_mtime), 409

    if scope == settings_schema.LENS:
        rendered = _rendered_values(_lens_resolved(
            cfg.get_search(search_id), cfg.raw_canonical, cfg.shipped_defaults,
            cfg.lens_defaults))
    else:
        rendered = _rendered_values(_global_resolved(cfg))
    plan, errors = settings_write.plan_changes(submitted, declared, scope, rendered)
    # Keyed on the PLAN, not on what was submitted: an untouched form posts every field it
    # rendered, these two included, so refusing on presence would make a no-op save of the
    # shared tab impossible. Only an actual change is refused.
    if refused := sorted(UNEDITABLE_FIELDS[f"{s}.{k}"] for s, k in plan
                         if f"{s}.{k}" in UNEDITABLE_FIELDS):
        return jsonify(error="uneditable", message=(
            f"Changing {' and '.join(refused)} isn't an ordinary setting change — your data "
            f"has to move with it, or be deliberately left behind. Use the Move button on "
            f"that field. Nothing was written.")), 400
    if errors:
        return jsonify(error="invalid", message=" ".join(errors), problems=errors), 400
    if not plan:
        return jsonify(ok=True, changed=0, mtime=live_mtime,
                       message="Nothing to save — those values are already what the file says.")
    # A NEW key only: deleting one (None) needs no check, and an untouched secret box never
    # reaches the plan (UNCHANGED). Checked before the file is read, so a refusal writes nothing.
    for (stanza, key), value in sorted(plan.items()):
        if (stanza, key) in ANTHROPIC_KEY_PATHS and isinstance(value, str):
            if problem := _anthropic_key_problem(value):
                return jsonify(error="key rejected", message=problem,
                               problems=[f"{stanza}.{key}: {problem}"]), 400
    # A new Apify token is checked the way the wizard checks it, and it brings its USERNAME
    # with it. The two are one fact — ingest addresses every task as `username~task` — so a
    # token for a different account with the old name left beside it fetches nothing, with
    # no error anywhere but a 404 in a log. Apify's answer wins over a username typed in the
    # same save: it is the account the token actually opens.
    account_note = ""
    new_token = plan.get(("basics", "api_token"))
    if isinstance(new_token, str):
        username, problem = _apify_username(new_token)
        if problem and problem != APIFY_NO_USERNAME:
            return jsonify(error="key rejected", message=problem.rstrip(".") +
                           (". Nothing was saved." if "nothing" not in problem else "."),
                           problems=[f"basics.api_token: {problem}"]), 400
        current = plan.get(("basics", "username"), cfg.username)
        if username and username != current:
            plan[("basics", "username")] = username
            account_note = (f" Apify says that token belongs to “{username}”, so the username "
                            f"was set to match.")
        elif not username:
            account_note = (" Apify accepted the token but didn't name its account, so the "
                            "username was left as it was.")

    try:
        original = path.read_text(encoding="utf-8")
    except OSError as e:
        return jsonify(error="unreadable", message=f"Could not read {path.name}: {e}"), 500
    nl = "\r\n" if "\r\n" in original else "\n"
    try:
        candidate = config_set_keys(original, settings_write.encoded_changes(plan), nl)
    except ConfigError as e:
        return jsonify(error="invalid", message=f"{e} Nothing was written."), 400

    candidates = {path: candidate}
    expect = settings_write.expected_snapshot_keys(plan, scope, search_id)
    ok, why = verify_candidate(cfg.aliases_path, candidates, expect)
    if not ok:
        return jsonify(error="refused", message=why), 400

    # The re-score gate goes AFTER verification (an edit that won't load has no blast radius
    # to report) and BEFORE the write. The count comes from the live DB and the rate from the
    # user's own ledger, so the dialog states a measured figure or no figure at all.
    after = load_config(cfg.aliases_path, candidates)
    if drift := _scoring_hash_drift(cfg, after):
        if not confirm.get("rescore"):
            notes = []
            for sid in sorted(drift):
                search = cfg.get_search(sid)
                old_hash = scoring_hash_for_config((search.config or {})) if search else None
                due, skipped = _rescore_blast_radius(sid, old_hash)
                notes.append(settings_write.rescore_message(
                    (search.name if search else sid), sid, due, skipped,
                    spend.viability_cost_per_job(get_db(), sid)))
            return jsonify(error="rescore", message=" ".join(notes),
                           searches=sorted(drift)), 409

    if err := write_config_atomically(path, candidate):
        return jsonify(error="write", message=err), 500
    if isinstance(new_token, str):
        # The page's task list was read with the OLD token; this process would keep serving it
        # for the memo's lifetime. (The disk cache is keyed by token, so it needs nothing.)
        _apify_memo.update(catalog=None, loaded_at=0.0)
    return jsonify(ok=True, changed=len(plan), mtime=path.stat().st_mtime,
                   rescored=sorted(drift),
                   message=_saved_message(len(plan), label, path.name) + account_note,
                   # Said separately too: the page reloads 600ms after a save, which is too
                   # quick to read "your username changed" in the status line.
                   notice=account_note.strip() or None)


def _repoint_pinned(field: str, value: str) -> None:
    """Tell the RUNNING process that a pinned path has moved. Call only after the move.

    This looks like it defeats the purpose of pinning, and it is the opposite. The pin exists
    to stop a config EDIT from silently swapping the resource under a live process — someone
    types a new db_path, the app keeps serving the old database, and the banner says so. A
    relocation is not that: the file has actually been moved, so the old path is gone, and a
    process still pointing at it would 500 on every request until a restart. The banner would
    be telling the truth about a broken app.

    Re-pointing is safe here specifically because the web process holds nothing long-lived:
    connections are per-request (`get_db` caches on `flask.g`), the attachments directory is
    only ever a `os.path.join` prefix, and the cross-process writer lock is taken by ingest
    and rescore, which are separate short-lived processes that load config fresh. Updating
    `_PINNED_STARTUP` too is what keeps `config_drift()` honest — after a relocation there IS
    no drift, and leaving a banner up would train people to ignore it.
    """
    global DB_PATH, UPLOADS_DIR
    if field == "db_path":
        DB_PATH = value
        # The scheduler records its runs, and probes the writer lock, against the database;
        # follow the move. (Its leader lock stays keyed on the old path until a restart, which
        # only matters if a second app instance is started against the new path meanwhile.)
        if _scheduler is not None:
            _scheduler.db_path = _scheduler.runner.db_path = value
    else:
        UPLOADS_DIR = value
    _PINNED_STARTUP[field] = (value, _PINNED_STARTUP[field][1])


def _pinned_attr(dotted: str) -> str:
    """`basics.db_path` -> `db_path`. The routes speak the catalog's dotted path (the same
    string the save route and the form field use); `_PINNED_STARTUP` is keyed by the
    AppConfig attribute."""
    return dotted.rsplit(".", 1)[-1]


@app.get("/settings/relocate")
def relocate_preview():
    """What moving a pinned path would involve. `?field=db_path|uploads_dir&to=<path>`.

    A GET because it answers a question and writes nothing: the dialog needs the counts
    BEFORE it can ask "move my data or start fresh", and inventing them client-side would
    mean a second, drifting idea of what is in the uploads folder.
    """
    field = request.args.get("field", "")
    if field not in UNEDITABLE_FIELDS:
        abort(404)
    target = (request.args.get("to") or "").strip()
    if not target:
        return jsonify(error="invalid", message="A path is required."), 400
    attr = _pinned_attr(field)
    current = DB_PATH if attr == "db_path" else UPLOADS_DIR
    # Resolved the same way `load_config` will resolve it — against the CONFIG's directory,
    # never the cwd of whatever process happens to be asking. Otherwise the dialog would
    # report on one path and the app would then open another.
    target = resolve_pinned_path(target, current_config().aliases_path.parent)
    # `default_*` is what the "go back to the default" row needs: the shipped spelling, and
    # whether clearing the key would land on the same file (a re-spelling) or somewhere else
    # (a relocation wearing a Reset button's clothes). The page must not work that out for
    # itself — it would need `config.toml.DEFAULT` and a realpath, neither of which a browser
    # has.
    shipped_default = shipped_pinned_default(current_config(), attr)
    info = {"field": field, "from": current, "to": target,
            "exists": Path(target).exists(),
            "env_pinned": _PINNED_STARTUP[attr][1],
            "declared": attr in (current_config().raw_canonical.get("basics") or {}),
            "default_to": shipped_default,
            "default_same_file": bool(shipped_default) and (
                os.path.realpath(resolve_pinned_path(
                    shipped_default, current_config().aliases_path.parent))
                == os.path.realpath(current))}
    if attr == "db_path":
        info["sidecars"] = [p.name for p in relocate.sidecar_paths(current)]
    else:
        rows, names = relocate.attachment_inventory(get_db())
        info["attachment_rows"] = rows
        info["attachment_files"] = len(names)
        info["already_missing"] = len(relocate.missing_attachment_files(get_db(), current))
    return jsonify(**info)


def shipped_pinned_default(cfg: AppConfig, attr: str) -> "str | None":
    """What `basics.<attr>` would resolve to with the key deleted — i.e. the shipped default.

    Read from `config.toml.DEFAULT` rather than restated here, for the reason the whole
    two-tier split exists: a second copy of a default is a second thing to keep in step.
    """
    return (load_shipped_defaults(cfg.aliases_path.parent).get("basics") or {}).get(attr)


def _reset_pinned_to_default(cfg: AppConfig, field: str, attr: str, current: str):
    """Set a pinned path to the shipped default's VALUE — written out, not left to inherit.

    "Reset to the default" means the standard location, not an empty line: these two keys name
    where the data is, and a config that merely omits them follows `config.toml.DEFAULT`
    forever after, so an upstream change to that file could move this install's data with
    nobody choosing anything. The value is therefore copied in rather than the key deleted,
    which is the one place this field's Reset differs from every other field's.

    Worth its own mode rather than a plain Reset button for a second reason: the default is
    only sometimes where the data already is, and the difference is invisible on the page. If
    it resolves to the SAME file this is a pure re-spelling (`/Users/me/src/jobsearch/jobs.db`
    → `jobs.db`) and nothing moves. If it resolves somewhere ELSE, writing it would re-point
    the app at a path that probably doesn't exist — where `ensure_schema` would cheerfully
    create an empty database that looks exactly like a working one with no jobs yet. That is
    the precise failure the pin exists to prevent, so this refuses and sends you to the
    move/start-fresh question instead.

    The comparison is `realpath`, resolved against the process's cwd — deliberately, because
    cwd-relative is exactly how SQLite will interpret the shipped `jobs.db`, so this asks the
    same question the app itself would. (Every `.sh` wrapper `cd`s to the repo root first,
    which is what makes that stable.)

    No writer lock: nothing on disk moves, and the lock key is `realpath(db_path)`, which by
    construction is unchanged — a running ingest is unaffected.
    """
    target = shipped_pinned_default(cfg, attr)
    if target is None:
        return jsonify(error="invalid", message=(
            f"{DEFAULTS_SHIPPED} ships no default for {attr}, so there is nothing to fall "
            f"back to.")), 400
    # The shipped value is a relative spelling; it is WRITTEN as-is (portable, and what the
    # file would have inherited) but COMPARED and re-pointed resolved, since that is what the
    # loader will hand the rest of the app.
    target_abs = resolve_pinned_path(target, cfg.aliases_path.parent)
    if os.path.realpath(target_abs) != os.path.realpath(current):
        return jsonify(error="refused", message=(
            f"The default is {target!r}, which is not where your data is — it resolves to "
            f"{target_abs}. Setting it would point the app there and leave your "
            f"data behind. Enter that path above instead and choose whether to move the data "
            f"or start fresh. Nothing was changed.")), 409

    canonical = cfg.aliases_path
    try:
        original = canonical.read_text(encoding="utf-8")
    except OSError as e:
        return jsonify(error="unreadable", message=f"Could not read {canonical.name}: {e}"), 500
    nl = "\r\n" if "\r\n" in original else "\n"
    candidate = config_set_keys(
        original, {("basics", attr): encode_toml_value(target)}, nl)
    ok, why = verify_candidate(canonical, {canonical: candidate}, {f"shared.{attr}"})
    if not ok:
        return jsonify(error="refused", message=why), 400
    if err := write_config_atomically(canonical, candidate):
        return jsonify(error="write",
                       message=f"Could not update {canonical.name}: {err}"), 500

    # Re-point even though no file moved: `config_drift` compares the config value against the
    # startup value as STRINGS, and the config value is the RESOLVED one — so re-pointing with
    # the shipped spelling instead would leave a banner up over a path that didn't change.
    _repoint_pinned(attr, target_abs)
    return jsonify(ok=True, changed=1, message=(
        f"{UNEDITABLE_FIELDS[field].capitalize()} is now set to {target}, the standard "
        f"location. Nothing moved — that is the same file, spelled the short way — and the "
        f"path is written into your config rather than inherited, so a future update can't "
        f"move it."))


@app.post("/settings/pin-paths")
def pin_paths():
    """Write the two data paths into config.toml at the value they already resolve to.

    The button behind the app-wide notice, and the web counterpart of what the batch runs do
    on their own. Deliberately a POST the user clicks rather than something a page render does
    for them: the hazard it closes is in the future (an upstream change to the shipped default
    moving this install's data), while silently rewriting someone's config during a page load
    is a surprise in the present.

    Nothing about the effective config changes — `materialize_pinned_paths` verifies exactly
    that — so there is no re-point, no lock and no restart. Only the file gets more explicit.
    """
    written, err = materialize_pinned_paths(_config_path)
    if err:
        return jsonify(error="refused", message=f"Nothing was written: {err}"), 400
    if not written:
        return jsonify(ok=True, changed=0, message=(
            "Both paths were already set in your config — nothing to do.")), 200
    names = ", ".join(UNEDITABLE_FIELDS[f"basics.{k}"] for k in written)
    return jsonify(ok=True, changed=len(written), message=(
        f"Wrote {names} into config.toml at the current value. Nothing moved and nothing "
        f"changed about how the app behaves — the path is just recorded now, so a future "
        f"update to the shipped defaults can't move your data."))


@app.post("/settings/relocate")
def relocate_pinned():
    """Move the database or the attachments folder, then write the new path. `{field, to, mode}`.

    `mode` is the answer to the question the pin exists to force: `move` takes the data with
    you, `fresh` leaves it behind. There is no default — a wrong guess here either strands
    every attachment record or silently serves an empty database, and both look fine until you
    go looking for something.

    The order is: lock (database only), check, MOVE THE DATA, write the config, re-point the
    process. Writing the path first and moving after would leave a window in which a cron
    ingest reads a config pointing at a database that isn't there yet.
    """
    payload = request.get_json(silent=True) or {}
    field = (payload.get("field") or "").strip()
    target = (payload.get("to") or "").strip()
    mode = (payload.get("mode") or "").strip()
    if field not in UNEDITABLE_FIELDS:
        return jsonify(error="invalid", message="That isn't a relocatable setting."), 400
    if mode not in ("move", "fresh", "default"):
        return jsonify(error="invalid", message=(
            "Say whether to move the existing data or start fresh.")), 400
    if not target and mode != "default":
        return jsonify(error="invalid", message="A path is required."), 400
    # An env override makes the file value permanently inert, so we would move the data and
    # the process would keep using the old path — the one case where the restart banner
    # cannot even be right. Refused rather than half-done.
    attr = _pinned_attr(field)
    if _PINNED_STARTUP[attr][1]:
        return jsonify(error="refused", message=(
            f"{attr} is being set by an environment variable, which overrides the config "
            f"file. Change it there instead. Nothing was moved.")), 409

    cfg = current_config()
    current = DB_PATH if attr == "db_path" else UPLOADS_DIR
    if mode == "default":
        return _reset_pinned_to_default(cfg, field, attr, current)
    # TWO forms, and the split is deliberate. `target` stays the string as typed and is what
    # gets WRITTEN — so entering `jobs.db` records `jobs.db`, portable and matching what the
    # materializer would have written, rather than a machine-specific absolute path nobody
    # asked for. `target_abs` is the path the LOADER will produce from it, and is what every
    # filesystem decision uses: the same-place refusal, the collision check, the move itself,
    # and the re-point. Mixing them up is how the dialog ends up reporting on one file while
    # the app opens another.
    target_abs = resolve_pinned_path(target, cfg.aliases_path.parent)
    if os.path.realpath(target_abs) == os.path.realpath(current):
        return jsonify(error="invalid", message="That is where it already is."), 400

    stanza_key = ("basics", attr)
    canonical = cfg.aliases_path
    try:
        original = canonical.read_text(encoding="utf-8")
    except OSError as e:
        return jsonify(error="unreadable", message=f"Could not read {canonical.name}: {e}"), 500
    nl = "\r\n" if "\r\n" in original else "\n"
    # ALWAYS written, even when the destination is the shipped default. Deleting the key
    # instead would be tidier to look at and is the bug: absence means "follow
    # config.toml.DEFAULT", so an upstream change to that file would re-point this install
    # onto a path that probably doesn't exist, where the schema helper creates an empty
    # database — every page still serving, no jobs shown, no banner possible because nothing
    # was edited here. These two keys name where the DATA is; they are recorded, never
    # inferred.
    candidate = config_set_keys(original, {stanza_key: encode_toml_value(target)}, nl)
    ok, why = verify_candidate(canonical, {canonical: candidate}, {f"shared.{stanza_key[1]}"})
    if not ok:
        return jsonify(error="refused", message=why), 400

    moved_note, lock = "", None
    try:
        if attr == "db_path":
            # Held for the whole operation, not probed: "was it free a moment ago" is not a
            # question worth asking when an hourly cron ingest can start in that moment.
            lock = try_acquire_run_lock(current)
            if lock is None:
                return jsonify(error="busy", message=(
                    "An ingest or re-score is running right now. Nothing was moved — try "
                    "again when it finishes.")), 409
            if mode == "move":
                if err := relocate.move_database(current, target_abs):
                    return jsonify(error="refused", message=f"Refused: {err}"), 400
                moved_note = "Your database and its history moved with it."
            else:
                if err := relocate.create_database(target_abs):
                    return jsonify(error="refused", message=f"Refused: {err}"), 400
                moved_note = (f"A new, empty database was created. The old one is untouched at "
                              f"{current} — point back at it if this was a mistake.")
        else:
            if mode == "move":
                n, err = relocate.move_uploads(get_db(), current, target_abs)
                if err:
                    return jsonify(error="refused", message=f"Refused: {err}"), 400
                stranded = len(relocate.missing_attachment_files(get_db(), target_abs))
                moved_note = f"{n} attachment file(s) moved."
                if stranded:
                    # Already missing before the move — worth saying, because the natural
                    # reading of a stranded file afterwards is "the move lost it".
                    moved_note += (f" {stranded} record(s) still point at files that were "
                                   f"already missing beforehand.")
            else:
                rows, names = relocate.attachment_inventory(get_db())
                if err := relocate.destination_problem(target_abs):
                    return jsonify(error="refused", message=f"Refused: {err}"), 400
                try:
                    Path(target_abs).mkdir(parents=True, exist_ok=True)
                except OSError as e:
                    return jsonify(error="refused",
                                   message=f"Refused: could not create {target_abs} ({e})."), 400
                moved_note = (f"{rows} attachment record(s) across {len(names)} file(s) now "
                              f"point at files that are no longer there; the files are still "
                              f"in {current}." if rows else "There were no attachments to move.")

        if err := write_config_atomically(canonical, candidate):
            # The data has already moved. Say exactly that, and what to do — a message that
            # only said "write failed" would leave someone with a database they can't find.
            return jsonify(error="write", message=(
                f"The data was moved, but {canonical.name} could not be updated ({err}) — so "
                f"the app is still configured for the old path. Set {stanza_key[1]} to "
                f"{target_abs} by hand.")), 500
    finally:
        if lock is not None:
            lock.close()

    _repoint_pinned(attr, target_abs)
    if attr == "db_path":
        # The same thing a restart would do, now that DB_PATH is the new file: ensure_schema
        # then _migrate. Required for `fresh` (ingest.SCHEMA is only the base — `_migrate`
        # owns a dozen later columns and whole tables, so stopping at the base gives you a
        # database the app opens happily and then 500s on the first job list) and harmless
        # for `move`, where the migrations are idempotent and already applied.
        _init_db()
    return jsonify(ok=True, changed=1, message=(
        f"{UNEDITABLE_FIELDS[field].capitalize()} is now {target_abs}. {moved_note}"))


@app.post("/settings/alias")
def settings_alias():
    """Add or remove one employer name correction. JSON `{action, variant, canonical}`.

    Separate from `/settings/save` rather than folded into it, because `[company_aliases]` is
    an open-ended MAP: its keys are the user's own data, not a fixed vocabulary, so there is no
    catalog entry to render a field from and no dirty-tracking to diff. It also has its own
    writer — `add_company_alias` re-emits the whole block grouped and column-aligned, which is
    the formatting a hand-maintained config has and which `set_keys` would flatten.
    """
    payload = request.get_json(silent=True) or {}
    action = (payload.get("action") or "add").strip()
    variant = (payload.get("variant") or "").strip()
    if not variant:
        return jsonify(error="invalid", message="The feed's spelling is required."), 400
    if action == "remove":
        removed, err = remove_company_alias(variant)
        if err:
            return jsonify(error="refused", message=err), 400
        return jsonify(ok=True, changed=int(removed), message=(
            f"Removed the correction for {variant!r}. Jobs already stored keep the corrected "
            f"name; new postings will arrive under the feed's own spelling again."
            if removed else f"{variant!r} wasn't in the list."))
    canonical = (payload.get("canonical") or "").strip()
    if not canonical:
        return jsonify(error="invalid", message="The name to store it under is required."), 400
    if normalize_org(variant) == normalize_org(canonical):
        # Not pedantry: an alias from a name to itself is a no-op the ingest path would apply
        # forever, and it is what a mis-click on a prefilled form produces.
        return jsonify(error="invalid", message=(
            "Those two names are already the same as far as the app is concerned.")), 400
    added, err = add_company_alias(variant, canonical, origin="the settings page")
    if err:
        return jsonify(error="refused", message=err), 409
    return jsonify(ok=True, changed=int(added), message=(
        f"Feed postings for {variant!r} will be stored as {canonical!r} from the next ingest. "
        f"Jobs already stored keep the name they have."
        if added else f"{variant!r} is already stored as {canonical!r}."))


# ── The resume library ─────────────────────────────────────────────────────────────────────
# `[viability].resume_file` is a PATH, and it stays one (see resume_store's docstring for why
# the loader must not grow a database dependency). These routes manage the store that path
# usually points into, so picking a resume is a pull-down rather than a path you work out
# yourself — which was the last thing on this page you could not do without a text editor and
# a file manager.
#
# Unlike the config-collection editors (`/settings/alias`, `/settings/aggregators`), these do
# NOT reload the page and do NOT refuse while a tab has unsaved edits. They write to the
# DATABASE, not to a config file, so there is nothing of the user's to discard — and uploading
# a resume *while* writing a search's criteria is the normal case, not an edge one. Choosing
# the new entry dirties the field like any other, so the tab's own save writes it, through the
# existing re-score gate.


def _resume_entries(cfg, conn) -> list[dict]:
    """The library as the page needs it: every entry, the searches using it, and the value to
    write into each lens file to point at it.

    The per-lens value is computed rather than assumed to be `resumes/<name>`, because
    `_apply_resume` resolves `resume_file` against the directory of the file that DECLARED it.
    The `""` key is the draft tab's: a search that does not exist yet has no file, so the
    conventional `searches/<id>.toml` is the only honest anchor for it.
    """
    config_dir = cfg.aliases_path.parent
    draft_anchor = config_dir / "searches" / "new.toml"
    out = []
    for e in resume_store.library(conn, config_dir):
        # NOT named `values`: the template indexes this per lens, and Jinja resolves an
        # attribute before a key — so `e.values[lens_id]` on a plain dict hands back the bound
        # `dict.values` method and then an Undefined, which renders as an empty option value.
        # Every picker shipped with `value=""` once already.
        paths = {s.id: resume_store.relative_to_lens(e.stored_name, config_dir, s.path)
                 for s in cfg.searches if s.path is not None}
        paths[""] = resume_store.relative_to_lens(e.stored_name, config_dir, draft_anchor)
        out.append({
            "stored_name": e.stored_name, "display_name": e.display_name,
            "original_name": e.original_name, "size": e.size, "chars": e.chars,
            "uploaded_at": e.uploaded_at, "exists": e.exists, "named": e.named,
            "usable": e.usable, "paths": paths,
            "used_by": [{"id": s.id, "name": s.name}
                        for s in resume_store.searches_using(e.stored_name, config_dir,
                                                             cfg.searches)],
        })
    return out


@app.get("/settings/resume/<stored_name>")
def download_resume(stored_name: str):
    """Serve a stored resume back, so "is this the one I think it is?" has an answer.

    Also what makes deletion honest: the file is really deleted (no `.backup` hoarding — a
    resume came from somewhere, unlike a lens file's hand-written prompt), and a download link
    next to the button is a better answer than a directory quietly filling with `.removed`
    files. `basename` guards the path the same way `download_attachment` does.
    """
    cfg = current_config()
    path = resume_store.store_dir(cfg.aliases_path.parent) / os.path.basename(stored_name)
    if not path.is_file():
        abort(404)
    # Absolute, because Flask resolves a relative path against lib/ (the app's root), not the
    # working directory the check above used. The config path is normally a bare "config.toml",
    # so this one IS relative: the file was found, then 500'd on every download.
    return send_file(os.path.abspath(path), as_attachment=True,
                     download_name=os.path.basename(stored_name))


@app.post("/settings/resume")
def upload_resume():
    """Store an uploaded resume under a name (multipart: `file`, `display_name`).

    The whole validation story is in `resume_store.add_resume`: the bytes are read by the real
    extractor BEFORE the row exists, so an image-only PDF or a mislabelled `.doc` is refused
    here, in `resume.py`'s own words, instead of becoming a `ConfigError` that stops the 1am
    cron the first time a search points at it.
    """
    file = request.files.get("file")
    if not file or not file.filename:
        return jsonify(error="invalid", message="Choose a file first."), 400
    cfg = current_config()
    db = get_db()
    entry, note = resume_store.add_resume(
        db, cfg.aliases_path.parent, (request.form.get("display_name") or "").strip(),
        file.filename[:255], file.read())
    if entry is None:
        return jsonify(error="refused", message=note), 400
    db.commit()
    return jsonify(ok=True, stored_name=entry.stored_name,
                   message=note or (f"Stored {entry.display_name!r} "
                                    f"({entry.chars:,} characters of text). Pick it on any "
                                    f"search's tab, then save that tab."),
                   resumes=_resume_entries(cfg, db)), 201


@app.post("/settings/resume/rename")
def rename_resume():
    """Rename one resume. Touches no file, no path and no hash — which is the point: a library
    that grows an entry per revision stays legible only if "Platform engineering (Jan 2027)" is
    something you can write after the fact."""
    payload = request.get_json(silent=True) or {}
    cfg, db = current_config(), get_db()
    if err := resume_store.rename_resume(db, (payload.get("stored_name") or ""),
                                         (payload.get("display_name") or "")):
        return jsonify(error="refused", message=err), 400
    db.commit()
    return jsonify(ok=True, message="Renamed.", resumes=_resume_entries(cfg, db))


@app.post("/settings/resume/delete")
def delete_resume():
    """Delete a resume — refused, by name, while any search points at it.

    A hard guard rather than a courtesy: `resume.py` raises on a configured-but-unreadable
    resume and `config.py` turns that into a `ConfigError`, so deleting one in use stops ingest
    and re-scoring at the next cron run while the web app carries on serving
    `current_config()`'s last-good copy — nothing visible changes while ingestion quietly stops.
    """
    payload = request.get_json(silent=True) or {}
    cfg, db = current_config(), get_db()
    ok, message = resume_store.delete_resume(db, cfg.aliases_path.parent,
                                             (payload.get("stored_name") or ""), cfg.searches)
    if not ok:
        return jsonify(error="refused", message=message), 409
    db.commit()
    return jsonify(ok=True, message=message, resumes=_resume_entries(cfg, db))


def _lens_target(cfg, search_id: str):
    """``(search, path, original_text, error_response)`` for a per-lens collection write.

    Shared by the feeds and labels editors because they ask the same four questions of the
    request before they differ at all, and because getting any of them wrong writes to the
    wrong file.
    """
    search = cfg.get_search(search_id) if search_id else None
    if search is None:
        return None, None, None, (jsonify(error="unknown",
                                          message=f"No such search: {search_id}"), 404)
    try:
        return search, search.path, search.path.read_text(encoding="utf-8"), None
    except OSError as e:
        return None, None, None, (jsonify(
            error="unreadable", message=f"Could not read {search.path.name}: {e}"), 500)


@app.post("/settings/feeds")
def settings_feeds():
    """Add, edit or remove ONE `[[tasks]]` entry in a search's own file.

    Separate from `/settings/save` for the same reason the alias and board editors are: a feed
    is a collection member, so there is no catalogued field to render, nothing to dirty-track,
    and the write is per-ENTRY rather than per-key. What is specific here is that the entry is
    addressed by INDEX (`config.set_table_entry`) with the name carried alongside as a guard —
    a file may legally already contain two feeds with the same name, so the name alone is not
    an address, and a page rendered before a hand-edit must refuse rather than edit whichever
    feed now sits in that slot.

    Two refusals earn their place:

    * **A duplicate task name within this search** — the starvation trap. See
      `settings_write.duplicate_feed_message`; the fix is a second schedule on the existing
      entry, which the message says, because nothing about the symptom would ever suggest it.
    * **A task the Apify account doesn't have**, behind `confirm.unknown_task`. A mistyped
      task name is this app's quietest failure — ingest asks for something that isn't there
      and the search simply receives no jobs — and the account can be listed for free, so it
      is caught at entry. It is a confirm rather than a hard refusal because the list is up to
      24h old and someone may have just created the task. Note the deliberate asymmetry with
      `schedule_name`, which is NOT gated: an unresolvable schedule already makes ingest warn
      and list the alternatives, so it is diagnosable, where a bad task name is not.
    """
    payload = request.get_json(silent=True) or {}
    action = (payload.get("action") or "add").strip()
    confirm = payload.get("confirm") or {}
    cfg = current_config()
    search, path, original, err = _lens_target(cfg, payload.get("search_id") or "")
    if err:
        return err
    existing = list((search.own or {}).get("tasks") or [])
    nl = "\r\n" if "\r\n" in original else "\n"
    expect = {f"{search.id}.tasks"}

    if action == "remove":
        index = payload.get("index")
        if not isinstance(index, int):
            return jsonify(error="invalid", message="Which feed? No index was sent."), 400
        # `expect_name` is what the PAGE thought was in that slot, sent by both the remove and
        # the update paths; `name` on an update is the new value. Keeping them separate is what
        # lets a feed be renamed and still be guarded against a stale index.
        candidate, why = delete_table_entry(original, "tasks", index,
                                            expect_name=payload.get("expect_name"))
        if why:
            return jsonify(error="refused", message=why), 409
        gone = str((existing[index] if 0 <= index < len(existing) else {}).get("name") or "")
        ok, why = verify_candidate(cfg.aliases_path, {path: candidate}, expect)
        if not ok:
            return jsonify(error="refused", message=why), 400
        if werr := write_config_atomically(path, candidate):
            return jsonify(error="write", message=werr), 500
        # Said rather than discovered: removing a feed removes the SOURCE, not its results.
        # Every job it already brought in keeps its label, its status and its scores, and the
        # ingest bookmark survives too — which is why re-adding it resumes instead of
        # re-importing, and why `--seed` exists for when you'd rather it didn't.
        return jsonify(ok=True, changed=1, message=(
            f"{search.name} no longer pulls from {gone!r}. Jobs it already brought in stay "
            f"exactly as they are — statuses, labels and scores included. If you add it back, "
            f"ingest resumes from where it left off rather than re-importing the backlog "
            f"(use ./ingest.sh --seed {search.id} if you want to skip it)."))

    values, errors = settings_write.coerce_feed(payload, apify_catalog.ACTOR_KINDS,
                                                new=action != "update")
    if errors:
        return jsonify(error="invalid", message=" ".join(errors), problems=errors), 400
    name = str(values["name"])

    index = payload.get("index") if action == "update" else None
    if action == "update" and not isinstance(index, int):
        return jsonify(error="invalid", message="Which feed? No index was sent."), 400
    if clash := [i for i, t in enumerate(existing)
                 if str(t.get("name") or "") == name and i != index]:
        return jsonify(error="refused", clash=clash[0],
                       message=settings_write.duplicate_feed_message(name)), 409

    catalog = get_apify_catalog()
    if (catalog is not None and not catalog.task(name)
            and not confirm.get("unknown_task")):
        known = ", ".join(catalog.task_names[:8]) or "none at all"
        return jsonify(error="unknown_task", task=name, message=(
            f"Your Apify account has no task called {name!r}"
            f"{' (going by a cached list that could not be refreshed)' if catalog.stale else ''}"
            f". A feed naming a task that isn't there fetches nothing, for ever, without "
            f"saying so. Tasks it does have: {known}. Add it anyway?")), 409

    if action == "update":
        candidate, why = set_table_entry(original, "tasks", index, values, nl,
                                         expect_name=payload.get("expect_name"))
        if why:
            return jsonify(error="refused", message=why), 409
        ok, why = verify_candidate(cfg.aliases_path, {path: candidate}, expect)
        if not ok:
            return jsonify(error="refused", message=why), 400
        if werr := write_config_atomically(path, candidate):
            return jsonify(error="write", message=werr), 500
        return jsonify(ok=True, changed=1, message=f"Saved the {name!r} feed.")

    status, why = _append_feed(cfg, search, path, original, values, "the settings page")
    if why:
        return jsonify(error="refused" if status != 500 else "write", message=why), status
    seeded = _seed_new_feed(cfg, search.id, name) if payload.get("seed") else None
    return jsonify(ok=True, changed=1, message=(
        f"{search.name} now pulls from {name!r}. " + (seeded or (
            f"Nothing is fetched until the next ingest run, and it starts from whatever that "
            f"task already has — run ./ingest.sh --seed {search.id} first if you'd rather "
            f"skip the backlog."))))


def _append_feed(cfg, search, path, original: str, values: dict,
                 origin: str) -> "tuple[int, str | None]":
    """Append ONE new `[[tasks]]` entry, verified, then written. ``(status, error-or-None)``.

    The add half of `settings_feeds`, pulled out so creating an Apify task can add its feed
    through the same three steps rather than a copy of them — `append_table_entry` (the entry,
    with a dated provenance comment naming ``origin``), `verify_candidate` (exactly this
    search's tasks changed) and the atomic write. The CALLER owns the refusals that come
    before (duplicates, an unknown task), because they differ: a task created a moment ago is
    known to exist.
    """
    nl = "\r\n" if "\r\n" in original else "\n"
    stamp = datetime.now().strftime("%Y-%m-%d")
    candidate = append_table_entry(original, "tasks", settings_write.feed_order(values), nl,
                                   comment=f"# Added {stamp} via {origin}.")
    ok, why = verify_candidate(cfg.aliases_path, {path: candidate}, {f"{search.id}.tasks"})
    if not ok:
        return 400, why
    if werr := write_config_atomically(path, candidate):
        return 500, werr
    return 200, None


def _seed_new_feed(cfg, search_id: str, task_name: str) -> "str | None":
    """Mark a just-added feed's existing runs as seen, or None to fall back to the hint.

    Fail-soft on every path, and that is the design rather than laziness: the config write has
    already succeeded, so the feed EXISTS. Turning a seeding problem into an error would
    report failure for an operation that half-happened, and the half that matters is the half
    that is done. Every failure therefore degrades to the same sentence the unseeded path
    prints — the command to run by hand.

    The writer lock is HELD, not probed, for the duration: `mark_run_seen` writes the same
    ingest bookmarks a cron ingest is writing, and `try_acquire_run_lock` is the non-exiting
    variant that exists because `acquire_run_lock` calls `exit(0)` by design — right for cron,
    impossible in a request handler.
    """
    if not (cfg.username and cfg.api_token):
        return None
    # DB_PATH, not cfg.db_path: `db_path` is a PINNED field, so a config edit since startup
    # has not taken effect here — `get_db()` is still connected to the old file, and a lock
    # keyed on the new name would serialise against nothing.
    lock = try_acquire_run_lock(DB_PATH)
    if lock is None:
        return ("An ingest or re-score is running, so its backlog wasn't skipped — run "
                f"./ingest.sh --seed {search_id} once that finishes if you want to.")
    try:
        conn = get_db()
        count = seed_task(conn, search_id, task_name, cfg.username, cfg.api_token)
        conn.commit()
    except Exception:
        # Deliberately broad: Apify being down, a token that no longer works, a task renamed
        # since the catalog was cached. None of them is a reason to report the feed as not
        # added, and all of them have the same remedy.
        return None
    finally:
        lock.close()
    return (f"Its {count} existing run(s) are marked as already seen, so you'll only get jobs "
            f"posted from now on."
            if count else "It had no previous runs, so there was no backlog to skip.")


@app.post("/settings/search")
def settings_create_search():
    """Create a search from the "New search" tab: a whole lens file plus its manifest entry.

    The body of this lives in `_create_search`, which the first-run wizard's third step calls
    too. Not a nicety: this tab shipped twice before it was right, and a parallel copy of it
    for a page a new user sees once would be the third. The two callers differ in exactly two
    things, which is what the keyword arguments are — how a candidate is verified (there is no
    working baseline to compare against during first-run) and whether a database exists to seed
    a feed against.

    Body: `{search_id, name, settings: {dotted: value}, feed: {...}|null, confirm}`.

    **A search is created FURNISHED, not empty**, and that is the redesign rather than a
    nicety. The first version of this route took an id and a name, wrote a lens file that
    declared nothing, and left the user to find three more editors — criteria, feeds, the
    scoring switch — to make it do anything. You cannot put any of that in `config.toml`
    before the search exists, so the fix is not a second step: it is to collect everything on
    one tab and write it all in the create. `settings`, the feed and the id therefore arrive
    together and leave as two files.

    What that costs is one guard: a prompt is REQUIRED. A search with no criteria cannot
    score, whatever `enabled` says, and shipping one is how the old flow produced a search
    that looked finished and did nothing.

    Everything else is `split_lenses`'s rules, kept:

    * **Both candidate texts go through ONE `verify_candidate`** before either is written, so
      a half-created search is not a state that exists. The expected-keys set is ENUMERATED
      from the generated lens text rather than waived with `expect_changed=None`, so a create
      that somehow perturbed a search already running is refused.
    * **The lens file is written FIRST.** An orphan lens file is harmless — nothing reads a
      file no manifest points at — while a manifest naming a file that isn't there is a
      config that will not load, which on a cron box stops ingest until someone looks.
    * **A shipped default is not written out.** See `settings_write.new_lens_keys`.
    """
    body, status = _create_search(current_config(), request.get_json(silent=True) or {},
                                  verify=_verify_create_against_running_config,
                                  can_seed=True, origin="the settings page")
    return jsonify(**body), status


def _verify_create_against_running_config(canonical, candidates, search_id, lens_text):
    """The ordinary create's verification: both texts, and ONLY the new search's keys may move.

    Enumerated rather than waived with `expect_changed=None`, which is available and is the
    easy answer for "adding a whole search": we generated the lens text, so we know what it
    declares, and keeping the guard means a create that also perturbed a search already
    running is refused instead of written."""
    return verify_candidate(canonical, candidates,
                            expected_new_search_keys(search_id, lens_text))


def _create_search(cfg: AppConfig, payload: dict, *, verify, can_seed: bool,
                   origin: str) -> tuple[dict, int]:
    """A create payload to two files on disk. Returns `(json body, status)`; writes or refuses.

    Shared by `POST /settings/search` and the first-run wizard. See that route's docstring for
    why the orchestration is here rather than duplicated, and `_verify_create_against_running_config`
    / `config.verify_bootstrap` for the one real difference between the callers.

    `origin` is passed rather than derived from `can_seed`, though the two happen to coincide
    today: one says whether there is a database to seed a feed against, the other is the
    provenance written into both files' comments, and a third caller would almost certainly
    want a different pair.
    """
    search_id = str(payload.get("search_id") or "").strip()
    confirm = payload.get("confirm") or {}
    if why := validate_new_search_id(search_id, {s.id for s in cfg.searches}):
        return dict(error="invalid", message=why), 400
    # Required, where it used to fall back to the id. It is what the lens picker, the tab bar
    # and every stats chart call this search, and `search_id` is a filename — "uk-sre" in the
    # toolbar is the kind of thing nobody comes back to fix.
    name = str(payload.get("name") or "").strip()
    if not name:
        return dict(error="invalid", message=(
            "A name is needed — it's what the lens picker and the tabs call this search.")), 400

    submitted = payload.get("settings") or {}
    if not isinstance(submitted, dict):
        return dict(error="bad request", message="settings must be an object"), 400
    draft = _draft_search(cfg)
    rendered = _rendered_values(_lens_resolved(draft, cfg.raw_canonical, cfg.shipped_defaults,
                                               cfg.lens_defaults))
    plan, errors = settings_write.plan_changes(submitted, draft.own,
                                               settings_schema.LENS, rendered)
    if errors:
        return dict(error="invalid", message=" ".join(errors), problems=errors), 400
    keys = settings_write.new_lens_keys(plan, draft.own, cfg.lens_defaults)
    # Asked of the composed key set rather than of `submitted`, so it is a statement about the
    # FILE about to be written: whatever route a value took to get here, the search ends up
    # with what it needs or the create is refused. Which fields those are comes from the
    # catalog (`Field.required`), so the route holds no list of its own.
    if missing := settings_write.missing_required(keys, cfg.lens_defaults):
        return dict(error="invalid", fields=[f.dotted for f in missing], message=(
            "Scoring is on, so this search needs "
            + " and ".join(f"a value for “{f.label}”" for f in missing)
            + ". Without it there is nothing to judge a job against, so it would rate "
              "nothing however it's configured — switch scoring off if you want it to "
              "collect jobs without rating them.")), 400

    feed, feed_values = payload.get("feed") or None, None
    if feed:
        feed_values, ferrors = settings_write.coerce_feed(feed, apify_catalog.ACTOR_KINDS,
                                                          new=True)
        if ferrors:
            return dict(error="invalid", message=" ".join(ferrors), problems=ferrors), 400
        task_name = str(feed_values["name"])
        # Same gate, same wording, same reason as `/settings/feeds`: a mistyped task name is
        # this app's quietest failure, and the account lists for free. A confirm rather than a
        # refusal because the listing is up to 24h old.
        catalog = get_apify_catalog()
        if (catalog is not None and not catalog.task(task_name)
                and not confirm.get("unknown_task")):
            known = ", ".join(catalog.task_names[:8]) or "none at all"
            return dict(error="unknown_task", task=task_name, message=(
                f"Your Apify account has no task called {task_name!r}"
                f"{' (going by a cached list that could not be refreshed)' if catalog.stale else ''}"
                f". A feed naming a task that isn't there fetches nothing, for ever, without "
                f"saying so. Tasks it does have: {known}. Create the search anyway?")), 409

    canonical = cfg.aliases_path
    rel = f"searches/{search_id}.toml"
    lens_path = canonical.parent / rel
    if lens_path.exists():
        # Not an overwrite, ever: a file already there is a search someone removed from the
        # manifest but kept, and its prompt is work.
        return dict(error="refused", message=(
            f"{rel} already exists. If that's an old search you want back, add it to "
            f"[[searches]] by hand rather than letting this overwrite it.")), 409
    try:
        original = canonical.read_text(encoding="utf-8")
    except OSError as e:
        return dict(error="unreadable", message=f"Could not read {canonical.name}: {e}"), 500
    nl = "\r\n" if "\r\n" in original else "\n"

    # Composed with the same two primitives the per-field and per-feed editors use, against a
    # skeleton that is nothing but comments and a bare `[viability]`. One encoder, so a
    # multi-line prompt is rendered as a `"""` block here exactly as it is on an edit.
    try:
        lens_text = config_set_keys(
            new_lens_text(name, nl, origin),
            settings_write.encoded_changes(dict(keys)), nl)
    except ConfigError as e:
        return dict(error="invalid", message=f"{e} Nothing was written."), 400
    if feed_values:
        stamp = datetime.now().strftime("%Y-%m-%d")
        lens_text = append_table_entry(lens_text, "tasks",
                                       settings_write.feed_order(feed_values), nl,
                                       comment=f"# Added {stamp} via {origin}.")

    pad = "" if not original or original.endswith(("\n", "\r")) else nl
    candidate = original + pad + manifest_entry_text(search_id, name, rel, nl)
    ok, why = verify(canonical, {canonical: candidate, lens_path: lens_text},
                     search_id, lens_text)
    if not ok:
        return dict(error="refused", message=why), 400

    try:
        lens_path.parent.mkdir(parents=True, exist_ok=True)
        lens_path.write_text(lens_text, encoding="utf-8")
    except OSError as e:
        return dict(error="write", message=(
            f"Could not create {rel} ({e}); nothing was changed.")), 500
    if err := write_config_atomically(canonical, candidate):
        # Take the orphan back out. Writing it first is what guarantees no reader ever sees a
        # manifest pointing at a missing file; keeping it afterwards would guarantee nothing
        # and would make a retry hit the already-exists refusal above with no way to tell a
        # leftover from a real search. Nothing of the user's is in it that they did not just
        # type into a form they still have open, which is why removing it is the kinder half.
        with contextlib.suppress(OSError):
            lens_path.unlink()
        return dict(error="write", message=err), 500

    # "with 0 settings" is accurate and reads like a bug report. A search that declares nothing
    # is a legitimate outcome (scoring off, everything else shipped), so say that instead.
    told = [f"Created {name!r} with {len(keys)} setting{'' if len(keys) == 1 else 's'}."
            if keys else
            f"Created {name!r}, taking every setting from the shipped defaults."]
    if feed_values:
        task_name = str(feed_values["name"])
        told.append(f"It pulls from {task_name!r}.")
        # Seeding comes AFTER both writes, for the reason `_seed_new_feed` is fail-soft: the
        # search exists either way, and a seeding problem must not be reported as a failure to
        # create it.
        # `can_seed` is False during first-run: there is no database yet (`_init_db` is
        # deferred until a loadable config exists), and `mark_run_seen` writes the same ingest
        # bookmarks a cron run writes. Rather than create one early, the ticked box becomes the
        # one-line command — which is the SAME fallback sentence a non-seeding create gets, so
        # nobody is left without an answer.
        told.append(_seed_new_feed(cfg, search_id, task_name)
                    if (feed.get("seed") and can_seed) else (
            f"Nothing is fetched until the next ingest run, and it starts from whatever that "
            f"task already has — run ./ingest.sh --seed {search_id} first if you'd rather "
            f"skip the backlog."))
    else:
        told.append("It has no feeds yet, so nothing arrives until you add one on its tab.")

    return dict(ok=True, changed=1, search_id=search_id,
                message=" ".join(t for t in told if t)), 200


# ── The Apify tab: see, adopt and create tasks and schedules ─────────────────────────────────
# The only routes that WRITE to Apify (through `apify_write`, the only module that does). Each
# write route is a two-call protocol: without `confirm` it returns the server-authored PLAN —
# exactly what would change — and only the second call writes. That is catch-up's `expect`
# round-trip applied to an outside service: the sentence the user approves is one the server
# wrote, not one the browser assembled.
#
# The scheme itself (what "standard" means, what each finding is, how a fix is applied) is in
# `apify_tasks`, pure. These routes do the reading, the guarding and the writing.

# Beside the run lock, under HOME, for that lock's reason: one path cron and a shell agree on.
APIFY_BACKUP_DIR = Path.home() / ".cache" / "jobsearch" / "apify-backups"


def _apify_feeds(cfg) -> list[dict]:
    """Every configured feed, tagged with its search — what "which searches read this" needs."""
    return [dict(t, search_id=s.id, search_name=s.name)
            for s in cfg.searches for t in (s.own or {}).get("tasks") or []]


def _forget_apify() -> None:
    """After any write: drop the cached list and details, and this process's memo, so every
    dropdown and the tab itself see the account as it now is."""
    apify_catalog.invalidate_cache(configured_api_token())
    _apify_memo.update(catalog=None, loaded_at=0.0)


def _region_rows(actions: list) -> list[dict]:
    return [{"label": (a.get("input") or {}).get(apify_tasks.LABEL_FIELD) or "",
             "locations": (a.get("input") or {}).get("locationSearch") or [],
             "exclusions": (a.get("input") or {}).get("locationExclusionSearch") or [],
             "arrangements": (a.get("input") or {}).get("aiWorkArrangementFilter") or [],
             "time_range": (a.get("input") or {}).get("timeRange")} for a in actions]


def _apify_tab_view(cfg) -> "dict | None":
    """The tab's view model: one entry per task, each with the schedules that run it.

    A schedule that runs two tasks (the author's Europe one does) appears under BOTH, showing
    under each only the regions that run that task — but its findings, and its Adopt button,
    are the schedule's, because the fix is one write to one schedule.
    """
    catalog = get_apify_catalog()
    details = apify_catalog.load_details(cfg.api_token, catalog)
    if details is None:
        return None
    today = datetime.now().date()
    feeds = _apify_feeds(cfg)
    tasks = details.tasks
    sched_views = {}
    for sid, sched in details.schedules.items():
        cadence = apify_tasks.cadence_of(str(sched.get("cronExpression") or ""))
        sched_views[sid] = {
            "obj": sched, "cadence": cadence,
            "assessment": apify_tasks.assess_schedule(sched, tasks, feeds),
            "readers": sorted({f["search_name"] for f in feeds
                               if sched.get("name") in apify_tasks._schedule_names(f)}),
        }
    out = []
    for tid, task in sorted(tasks.items(), key=lambda kv: kv[1].get("name") or ""):
        running = [s for s in details.schedules.values()
                   if any(a.get("actorTaskId") == tid for a in s.get("actions") or [])]
        out.append({
            "obj": task, "kind": apify_tasks.kind_of_task(task),
            "assessment": apify_tasks.assess_task(task, running, today=today),
            "readers": sorted({f["search_name"] for f in feeds if f.get("name") == task.get("name")}),
            "schedules": [dict(sched_views[s["id"]],
                               regions=_region_rows([a for a in s.get("actions") or []
                                                     if a.get("actorTaskId") == tid]))
                          for s in running],
        })
    orphans = [v for sid, v in sched_views.items()
               if not any(a.get("actorTaskId") in tasks for a in v["obj"].get("actions") or [])]
    return {"tasks": out, "orphans": orphans, "fetched_at": details.fetched_at,
            "stale": bool(catalog and catalog.stale)}


@app.get("/settings/apify")
def settings_apify():
    """The Apify tab's contents, fetched when the tab is first opened.

    Lazy because it costs one Apify read per task and schedule (cached a day), and the
    settings page renders every tab on every load — eager, it would bill those reads to
    someone editing a prompt. Returns the HTML fragment the pane inserts."""
    cfg = current_config()
    if not cfg.api_token:
        view = None
    else:
        # `?refresh=1`: the tab's "Re-read" button. The cache is a day long, and an edit made on
        # apify.com a minute ago is exactly what someone checking this tab wants to see.
        if request.args.get("refresh"):
            _forget_apify()
        view = _apify_tab_view(cfg)
    return render_template(
        "_apify_tab.html", view=view, has_token=bool(cfg.api_token),
        cadences=apify_tasks.CADENCES, kinds=apify_catalog.ACTOR_KINDS,
        fields=apify_tasks.TASK_FIELDS,
        arrangements=apify_tasks.WORK_ARRANGEMENTS,
        # The job list's own map, so a kind reads the same colour here as on its jobs.
        source_badges=SOURCE_BADGE_CLASSES,
        searches=[{"id": s.id, "name": s.name} for s in cfg.searches])


def _backup_apify(kind: str, obj: dict) -> Path:
    """Write the object as it is NOW, before a change: the `.backup` convention for a resource
    that has no file of its own, so an adoption can always be undone by hand."""
    APIFY_BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = APIFY_BACKUP_DIR / f"{kind}-{obj.get('name') or obj.get('id')}-{stamp}.json"
    path.write_text(json.dumps(obj, indent=1, sort_keys=True), encoding="utf-8")
    return path


@app.post("/settings/apify/adopt")
def settings_apify_adopt():
    """Bring ONE task or schedule into the scheme by applying its findings' fixes.

    Four guards, in order, each for something a page cannot know:

    1. **The object is re-read, and its `modifiedAt` must match what the page rendered** —
       the config editor's mtime round-trip, for its reason: someone may have edited it on
       apify.com since, and a fix computed against the old version would overwrite theirs.
    2. **The findings are re-derived from that fresh read**, never trusted from the page, so
       a fix is only ever applied to the problem as it now stands.
    3. **A backup of the current object is written before anything changes.**
    4. **The outcome is reported from a re-read**, not from the request's status: "the
       finding is gone" is a claim about the account, so the account is asked.
    """
    payload = request.get_json(silent=True) or {}
    cfg = current_config()
    token = cfg.api_token
    if not token:
        return jsonify(error="no_token", message="No Apify token is set."), 400
    what = payload.get("object")
    oid = str(payload.get("id") or "")
    codes = payload.get("codes")
    if what not in ("task", "schedule") or not oid:
        return jsonify(error="invalid", message="Adopt what? No task or schedule was named."), 400
    try:
        obj = (apify_write.get_task if what == "task" else apify_write.get_schedule)(oid, token)
    except apify_write.ApifyWriteError as e:
        return jsonify(error="unreachable", message=e.message), 502
    if obj is None:
        _forget_apify()
        return jsonify(error="gone", message=(
            f"That {what} is no longer on your Apify account. Reload the tab.")), 404
    if str(obj.get("modifiedAt") or "") != str(payload.get("modified_at") or ""):
        _forget_apify()
        return jsonify(error="stale", message=(
            f"{obj.get('name')!r} was changed on Apify since this page loaded, so these fixes "
            f"may no longer be right. Reload the tab to see it as it is now.")), 409

    today = datetime.now().date()
    feeds = _apify_feeds(cfg)
    if what == "task":
        catalog = get_apify_catalog()
        details = apify_catalog.load_details(token, catalog)
        running = [s for s in (details.schedules.values() if details else [])
                   if any(a.get("actorTaskId") == oid for a in s.get("actions") or [])]
        assessment = apify_tasks.assess_task(obj, running, today=today)
    else:
        # The tasks a schedule runs decide what its regions' windows are NOW, so they are read
        # fresh too — a window inherited from a task edited a minute ago is the case to get right.
        task_ids = {a.get("actorTaskId") for a in obj.get("actions") or []}
        tasks = {}
        for tid in task_ids:
            try:
                if t := apify_write.get_task(str(tid), token):
                    tasks[tid] = t
            except apify_write.ApifyWriteError as e:
                return jsonify(error="unreachable", message=e.message), 502
        assessment = apify_tasks.assess_schedule(obj, tasks, feeds)
    chosen = [f for f in assessment.fixable if codes in (None, "all") or f.code in (codes or [])]
    if not chosen:
        return jsonify(error="nothing", message=(
            f"Nothing left to fix on {obj.get('name')!r} — it may already have been done.")), 409

    plan = [f.sentence for f in chosen]
    if not payload.get("confirm"):
        return jsonify(ok=True, plan=plan, name=obj.get("name"),
                       changes_behaviour=any(f.changes_behaviour for f in chosen))

    backup = _backup_apify(what, obj)
    try:
        if what == "task":
            new_input = obj.get("input") or {}
            for f in chosen:
                new_input = apify_tasks.patched_task_input(new_input, f.patch)
            apify_write.replace_task_input(oid, new_input, token, obj.get("name") or "")
        else:
            merged: dict = {}
            for f in chosen:
                for action_id, changes in f.patch.items():
                    merged.setdefault(action_id, {}).update(changes)
            apify_write.replace_schedule_actions(
                oid, apify_tasks.patched_actions(obj.get("actions") or [], merged), token,
                obj.get("name") or "")
    except apify_write.ApifyWriteError as e:
        _forget_apify()
        return jsonify(error="write", ambiguous=e.ambiguous, backup=str(backup), message=(
            e.message + (" Reload the tab to see which way it went." if e.ambiguous else
                         " Nothing was changed.")
            + f" The {what} as it was is saved in {backup}.")), 502
    _forget_apify()

    # Report from the account, not from the request.
    try:
        after = (apify_write.get_task if what == "task" else apify_write.get_schedule)(oid, token)
    except apify_write.ApifyWriteError:
        after = None
    if after is None:
        return jsonify(ok=True, backup=str(backup), message=(
            f"Sent the fix for {obj.get('name')!r}, but couldn't read it back to confirm. The "
            f"{what} as it was is saved in {backup}."))
    if what == "task":
        left = apify_tasks.assess_task(after, [], today=today)
    else:
        left = apify_tasks.assess_schedule(after, tasks, feeds)
    remaining = [f.code for f in left.fixable if f.code in {c.code for c in chosen}]
    return jsonify(ok=not remaining, remaining=remaining, backup=str(backup), message=(
        (f"{obj.get('name')!r} now follows the scheme for what was fixed."
         if not remaining else
         f"Apify accepted the change but {obj.get('name')!r} still shows: "
         f"{', '.join(remaining)}.")
        + f" The previous version is saved in {backup}."))


@app.post("/settings/apify/create")
def settings_apify_create():
    """Create a task, its schedule, and (optionally) the feed that reads it.

    Cheapest-to-undo first, each step checked before it writes:

    1. Everything is coerced and the names checked against a FRESH list — someone may have
       just made one by that name on apify.com.
    2. The task. On failure nothing exists.
    3. The schedule. On failure the just-created task is deleted (best effort) — the
       create-search orphan rule: it holds nothing but what the user just typed into a form
       they still have open. If that delete fails too, the task is NAMED, never silently left.
    4. The feed, through `_append_feed`. Fail-soft to a sentence: the task and schedule exist
       and (unless created disabled) are running, so calling the whole thing a failure would be
       wrong about the parts that happened.
    """
    payload = request.get_json(silent=True) or {}
    cfg = current_config()
    token = cfg.api_token
    if not token:
        return jsonify(error="no_token", message="No Apify token is set."), 400
    kind = str(payload.get("kind") or "")
    task_name = str(payload.get("task_name") or "").strip()
    sched_name = str(payload.get("schedule_name") or "").strip() or f"{task_name}-schedule"
    cadence = apify_tasks.CADENCE_BY_KEY.get(str(payload.get("cadence") or ""))
    enabled = payload.get("enabled", True) is not False

    inp, options, errors = apify_tasks.coerce_task_form(kind, payload.get("task") or {})
    regions, rerrors = apify_tasks.coerce_regions(payload.get("regions"))
    errors += rerrors
    if cadence is None:
        errors.append("Choose how often it runs.")
    search_id = str(payload.get("search_id") or "")
    search = cfg.get_search(search_id) if search_id else None
    if search_id and search is None:
        errors.append(f"No such search: {search_id}")
    # The duplicate-feed refusal `settings_feeds` makes, made HERE, before anything exists on
    # Apify: `_append_feed` leaves it to its caller, and discovering it after the task and
    # schedule are created would leave them running with nothing reading them. A feed by this
    # name with no task behind it (the name is free on Apify, checked below) is a leftover the
    # user should look at, not one to silently grow a second entry beside — that is the
    # starvation trap `duplicate_feed_message` describes.
    if search and any(str(t.get("name") or "") == task_name
                      for t in (search.own or {}).get("tasks") or []):
        errors.append(f"“{search.name}” already has a feed called {task_name!r}. Pick another "
                      f"name, or remove that feed first.")
    fresh = apify_catalog.load_catalog(token, ttl=0)
    if fresh is None:
        return jsonify(error="unreachable", message=(
            "Couldn't list your Apify account to check the names are free, so nothing was "
            "created. Try again in a moment.")), 502
    for name, taken, what in ((task_name, fresh.task_names, "task"),
                              (sched_name, fresh.schedule_names, "schedule")):
        if why := apify_tasks.validate_name(name, taken, what):
            errors.append(why)
    if errors:
        return jsonify(error="invalid", message=" ".join(errors), problems=errors), 400

    ceiling = apify_tasks.daily_ceiling(inp["limit"], cadence, len(regions))
    plan = [
        f"A {'LinkedIn' if kind == 'linkedin' else 'career-site'} task called {task_name!r}.",
        f"A schedule called {sched_name!r}, {cadence.label.lower()} (UTC), searching the last "
        f"{cadence.time_range} each run — each job billed up to ~{cadence.multiplier:g}×, "
        f"which is what keeps a missed run from losing anything."
        + ("" if enabled else " Created DISABLED: it won't run until you enable it."),
        f"{len(regions)} region(s): {', '.join(r['label'] for r in regions)}.",
        f"At most {ceiling:,} jobs a day ({inp['limit']} per run × "
        f"{cadence.runs_per_day:g} runs × {len(regions)} region(s)); Apify bills per job "
        f"returned" + (f", and stops any run that would cost over "
                       f"${options['maxTotalChargeUsd']:g}." if options else "."),
    ]
    if search:
        plan.append(f"A feed in “{search.name}” reading it, filed under each region's label.")
    if not payload.get("confirm"):
        return jsonify(ok=True, plan=plan, ceiling=ceiling)

    try:
        task = apify_write.create_task(
            apify_tasks.task_payload(kind, task_name, inp, options), token)
    except apify_write.ApifyWriteError as e:
        _forget_apify()
        return jsonify(error="write", ambiguous=e.ambiguous, message=e.message + (
            " Reload the tab to see whether the task exists before trying again."
            if e.ambiguous else " Nothing was created.")), 502
    try:
        apify_write.create_schedule(
            apify_tasks.schedule_payload(sched_name, cadence, task["id"], regions,
                                         enabled=enabled), token)
    except apify_write.ApifyWriteError as e:
        try:
            apify_write.delete_task(task["id"], token)
            undone = f" The task {task_name!r} was removed again, so nothing was left behind."
        except apify_write.ApifyWriteError:
            undone = (f" The task {task_name!r} WAS created and could not be removed again — "
                      f"delete it on apify.com, or reuse its name once it's gone.")
        _forget_apify()
        return jsonify(error="write", message=e.message + undone), 502
    _forget_apify()

    told = [f"Created the task {task_name!r} and the schedule {sched_name!r}"
            + ("." if enabled else " (disabled).")]
    if search:
        values, ferrors = settings_write.coerce_feed(
            {"name": task_name, "actor": kind, "label": "unknown",
             "label_from_input": apify_tasks.LABEL_FIELD, "schedule_name": [sched_name]},
            apify_catalog.ACTOR_KINDS, new=True)
        try:
            original = search.path.read_text(encoding="utf-8")
        except OSError as e:
            ferrors.append(str(e))
        if not ferrors:
            _status, why = _append_feed(cfg, search, search.path, original, values,
                                        "the Apify tab")
            if why:
                ferrors.append(why)
        told.append(f"“{search.name}” now reads it." if not ferrors else
                    f"Adding the feed to “{search.name}” failed ({' '.join(ferrors)}); add "
                    f"{task_name!r} on that search's tab, with schedule {sched_name!r} and the "
                    f"label read from {apify_tasks.LABEL_FIELD}.")
    told.append("Its first jobs arrive with the next ingest after its first run.")
    return jsonify(ok=True, message=" ".join(told))


# ── Removing a search ──────────────────────────────────────────────────────────────────────
# The mirror of creating one, and almost all of it is the same machinery run backwards. What
# is NOT symmetric is the database: a create writes two files and nothing else, and a removal
# writes (deletes from) two files and nothing else EITHER. Every `job_search_state` row, every
# `spend_ledger` row and every ingest bookmark keeps the removed search's id.
#
# That is the decision, not an omission, and it is what makes an irreversible-looking button
# reversible: putting the manifest entry back restores the search exactly — statuses, scores,
# notes, and where each feed had got to. "Forget the jobs as well" is a genuinely different
# question (what becomes of a job no other search tracks, of its attachment FILES, and of a
# fuzzy group whose root would be deleted) and this does not pretend to answer it; it says
# plainly what stays, which is the half a dialog can honestly promise. See TODO.md.


def _removal_facts(cfg: AppConfig, search: Search) -> dict:
    """Everything both the dialog and the refusals need about removing one search."""
    inv = search_inventory(get_db(), search.id)
    # as_posix: the dialog quotes the path the way the manifest spells it, on every OS.
    rel = (Path(os.path.relpath(search.path, cfg.aliases_path.parent)).as_posix()
           if search.path else "")
    return {**inv, "search_id": search.id, "name": search.name, "file": rel,
            "feeds": len(search.tasks or []),
            # Both are refusal inputs the page cannot work out for itself: it has no count of
            # configured searches on the tab, and `__default__` rows are invisible everywhere.
            "last": len(cfg.searches) <= 1,
            "adopter": bool(search.adopts_legacy)}


@app.get("/settings/search/remove")
def remove_search_preview():
    """What removing this search would and would not do. `?search=<id>`.

    A GET, for `relocate_preview`'s reason: the dialog has to state the figures BEFORE it can
    ask, and a browser cannot count `job_search_state` rows. Writes nothing.
    """
    cfg = current_config()
    search = next((s for s in cfg.searches if s.id == request.args.get("search", "")), None)
    if search is None:
        abort(404)
    return jsonify(**_removal_facts(cfg, search))


@app.post("/settings/search/remove")
def remove_search():
    """Remove one search: its `[[searches]]` entry, and optionally its lens file.

    Body: `{search_id, keep_file: bool, confirm: {jobs: bool}}`.

    **The manifest entry goes first, the lens file second** — the exact inverse of the create,
    for the identical reason: an entry naming a file that isn't there is a config that will
    not load, so the entry has to be gone before the file may be moved. (A create writes the
    file first so that no reader ever sees a dangling entry; a removal deletes the entry first
    so that no reader ever sees one either.)

    **The file is MOVED ASIDE, never deleted**, and the choice between keeping and moving it
    is a real one rather than two words for the same thing:

    * kept — `searches/<id>.toml` stays where it is, so putting the entry back in
      `[[searches]]` restores this search exactly. The id is still taken, so a *new* search
      cannot be created under it (`settings_create_search` refuses to overwrite a lens file,
      because a prompt is work).
    * moved aside — renamed `<id>.toml.backup`, the same suffix and the same promise as every
      other config write in this repo. The id is free again, which has one consequence worth
      saying out loud: the stored rows still carry it, so a new search created under the same
      id later adopts all of them.

    Three refusals, each for something the page cannot see:

    * the LAST search — `load_config` requires a non-empty manifest, so `verify_candidate`
      would catch this anyway, with a message about `--splitlenses` that is true and useless
      here;
    * the legacy ADOPTER while pre-split `__default__` rows still exist — removing it strands
      them under a tag no lens can show (`ingest.adopt_legacy`);
    * a search that still tracks jobs, without explicit confirmation. The count travels back
      with the refusal rather than being taken on trust from the page, for `/jobs/catchup`'s
      reason: ingest runs on cron, so "it tracks 0 jobs" is a point-in-time claim the dialog
      made on the user's behalf and may no longer be true by the time they click.
    """
    payload = request.get_json(silent=True) or {}
    search_id = str(payload.get("search_id") or "")
    confirm = payload.get("confirm") or {}
    cfg = current_config()
    search = next((s for s in cfg.searches if s.id == search_id), None)
    if search is None:
        return jsonify(error="unknown", message=(
            f"There is no search called {search_id!r} any more. Reload the page.")), 404
    facts = _removal_facts(cfg, search)
    if facts["last"]:
        return jsonify(error="refused", message=(
            f"{search.name!r} is the only search configured, and the app needs at least one — "
            f"a [[searches]] manifest cannot be empty. Create the search that replaces it "
            f"first, then remove this one.")), 409
    if facts["adopter"] and facts["legacy"]:
        return jsonify(error="refused", message=(
            f"{search.name!r} is the search that adopts your pre-split jobs "
            f"(adopts_legacy = true), and {facts['legacy']:,} of them are still waiting to be "
            f"adopted. Removing it would leave them tagged '__default__', which no search can "
            f"show. Run ./ingest.sh once to complete the adoption first.")), 409
    if facts["jobs"] and not confirm.get("jobs"):
        # `only_here` is what the warning is actually about, so it decides whether there is a
        # warning: a job another lens also tracks loses nothing when this one goes, and saying
        # "nothing will show them" about a row that is still on screen elsewhere is just wrong.
        return jsonify(error="confirm", message=(
            f"{search.name!r} still tracks {facts['jobs']:,} job(s). Nothing about them is "
            f"deleted" + (
                f", but {facts['only_here']:,} belong to no other search, so nothing will show "
                f"them." if facts["only_here"] else
                " — every one of them is tracked by another search too, so all of them stay "
                "visible there.")
            + " Confirm to go ahead."), **facts), 409

    canonical = cfg.aliases_path
    try:
        original = canonical.read_text(encoding="utf-8")
    except OSError as e:
        return jsonify(error="unreadable", message=f"Could not read {canonical.name}: {e}"), 500
    candidate, err = delete_search_entry(original, search_id)
    if err:
        return jsonify(error="stale", message=err), 409
    # The same key set a create of this search would be allowed to move, from one function, so
    # the two cannot disagree about what a search contributes to the config.
    ok, why = verify_candidate(canonical, {canonical: candidate},
                               search_snapshot_keys(search_id, search.own))
    if not ok:
        return jsonify(error="refused", message=why), 400
    if werr := write_config_atomically(canonical, candidate):
        return jsonify(error="write", message=werr), 500

    told = [f"Removed {search.name!r}."]
    moved_to = None
    # Defaults to KEEPING it, matching the dialog's pre-ticked box: a bare POST that forgot
    # the flag should land on the reversible half of the choice, not the one that frees the id.
    if not payload.get("keep_file", True) and search.path and Path(search.path).exists():
        aside = Path(search.path).with_name(Path(search.path).name + ".backup")
        try:
            osdeps.replace(search.path, aside)
            moved_to = aside.name
        except OSError as e:
            # The search IS removed — the config write already succeeded — so this cannot be
            # reported as a failure. Same stance as `_seed_new_feed`: say what happened and
            # what is left to do by hand.
            told.append(f"Its file could not be moved aside ({e}); {facts['file']} is still "
                        f"there, which is harmless — nothing reads it.")
    if facts["jobs"]:
        told.append(
            f"Its {facts['jobs']:,} tracked job(s) stay in the database under "
            f"{search_id!r}" +
            (f", {facts['only_here']:,} of which belong to no other search, so nothing shows "
             f"them now." if facts["only_here"] else "."))
    if facts["applied"]:
        told.append(f"That includes {facts['applied']:,} you had applied to.")
    if facts["spend_rows"]:
        told.append(f"Its ${facts['spend_usd']:,.2f} of recorded AI and scraping spend stays "
                    f"on the books, so your cost-per-application figures don't change.")
    if moved_to:
        # The re-adoption warning is conditional for the reason the dialog's is: a search that
        # held nothing has no rows for a replacement to pick up, and saying so anyway reads as
        # a warning about something that just happened.
        told.append(f"{facts['file']} was renamed to {moved_to}, so the id {search_id!r} is "
                    f"free again." + (" A new search created under that id would pick the "
                                      "rows above back up." if facts["jobs"] else ""))
    elif facts["file"]:
        told.append(f"{facts['file']} was kept, so adding it back to [[searches]] restores "
                    f"this search exactly as it was"
                    + (f" (its {facts['bookmarks']} feed bookmark(s) are untouched, so it "
                       f"would resume where it left off)." if facts["bookmarks"] else "."))
    if not any((facts["jobs"], facts["spend_rows"], facts["bookmarks"])):
        told.insert(1, "It had no jobs, no recorded spend and no feed history, so nothing "
                       "else changed.")
    return jsonify(ok=True, changed=1, search_id=search_id, message=" ".join(told))


@app.post("/settings/labels")
def settings_labels():
    """Set or remove one `[labels]` entry — the short code stored with a job, and its name.

    `[labels]` is an open-ended MAP like `[company_aliases]`, so it gets its own row-at-a-time
    writer rather than a field on the per-tab save. It does NOT get the alias table's
    whole-block re-emitter: that exists to preserve a grouped, column-aligned layout that a
    hand-maintained alias table has and `set_keys` would flatten, and a label map has no such
    convention — two keys and a display name. `set_keys` is also what already handles a key
    needing quotes (`"us-east" = …`), which a label code may well.

    Removing a label removes the NAME, not the label: jobs keep the code they were ingested
    with and the filter bar falls back to showing the raw code. That is reversible by adding
    the name back, which is why this needs no confirmation where removing a feed does.
    """
    payload = request.get_json(silent=True) or {}
    action = (payload.get("action") or "set").strip()
    key = str(payload.get("key") or "").strip()
    if not key:
        return jsonify(error="invalid", message="A label code is required."), 400
    cfg = current_config()
    search, path, original, err = _lens_target(cfg, payload.get("search_id") or "")
    if err:
        return err
    declared = dict((search.own or {}).get("labels") or {})
    nl = "\r\n" if "\r\n" in original else "\n"

    if action == "remove":
        if key not in declared:
            return jsonify(ok=True, changed=0, message=f"{key!r} has no name set here.")
        value = None
    else:
        name = str(payload.get("name") or "").strip()
        if not name:
            return jsonify(error="invalid", message="A display name is required."), 400
        if declared.get(key) == name:
            return jsonify(ok=True, changed=0,
                           message=f"{key!r} is already shown as {name!r}.")
        value = name

    try:
        candidate = config_set_keys(
            original, {("labels", key): None if value is None else encode_toml_value(value)},
            nl)
    except ConfigError as e:
        return jsonify(error="invalid", message=f"{e} Nothing was written."), 400
    # Removing the last name must leave no `[labels]` behind — same call and same reason as
    # the alias writer's: an empty table is valid and inert, but on a page that exists to say
    # what is configured it reads as something rather than nothing.
    candidate = strip_empty_stanza(candidate, "labels")
    ok, why = verify_candidate(cfg.aliases_path, {path: candidate},
                               {f"{search.id}.labels.{key}"})
    if not ok:
        return jsonify(error="refused", message=why), 400
    if werr := write_config_atomically(path, candidate):
        return jsonify(error="write", message=werr), 500
    return jsonify(ok=True, changed=1, message=(
        f"Jobs labelled {key!r} are now shown as {value!r}." if value is not None else
        f"Removed the name for {key!r} — those jobs now show the raw code in the filter bar."))


@app.post("/settings/aggregators/fork")
def settings_fork_aggregators():
    """Take ownership of the job-board list — the UI form of `./ingest.sh --forkaggregators`.

    Exposed because the name editor below is forked-installs-only, and without this the only
    way to reach it would be a command line. `config.fork_aggregators` is verify-before-write
    and refuses when an inline block merely mirrors what we ship, so the route is a thin
    wrapper over a migrator that already has opinions.
    """
    cfg = current_config()
    changed, msg = fork_aggregators(cfg.aliases_path)
    if not changed:
        return jsonify(error="refused", message=msg), 400
    return jsonify(ok=True, changed=1, message=msg)


@app.post("/settings/aggregators")
def settings_aggregators():
    """Add or remove a job board BY NAME in a forked `aggregators.toml`.

    Names only, and only when forked. Both halves are the recorded decision, not an omission:

    * **Extraction patterns stay upstream's.** Reading each field twice — once off the
      rendered page, once off the JSON-LD — is what turns a layout change into a question the
      user is asked instead of a wrong value nobody sees, and that only works if the patterns
      are maintained by whoever can see the page change. A board with no patterns is still
      worth having: the name alone drives the masked badge, the Masked filter, the canonical
      ranking, and keeps the scorer from reading the board as the employer.
    * **Only a forked install has anything of its own to edit.** A user's file replaces the
      shipped list wholesale (see `config.load_aggregators`), so editing the shipped one is
      not a thing that exists — you fork first, and then upstream additions stop reaching you,
      which is the cost the fork button states before you pay it.

    Adding a name is NOT gated on a re-score, deliberately and for the same reason the list is
    not in `scoring_hash_for_config`: hashing it would mark every stored job stale to add one
    name, and it can only change the verdict for a job that is flagged for re-scoring anyway.
    """
    payload = request.get_json(silent=True) or {}
    action = (payload.get("action") or "add").strip()
    name = (payload.get("name") or "").strip()
    if not name:
        return jsonify(error="invalid", message="A board name is required."), 400

    cfg = current_config()
    local, _shipped = aggregator_sources(cfg.aliases_path.parent)
    if cfg.aggregators_path != local:
        return jsonify(error="unforked", message=(
            "This list ships with the app and updates when you pull. Take your own copy first "
            "if you need to change it — after that, boards added upstream won't reach you.")), 409
    try:
        original = local.read_text(encoding="utf-8")
    except OSError as e:
        return jsonify(error="unreadable", message=f"Could not read {local.name}: {e}"), 500

    if action == "remove":
        patterns = aggregator_pattern_count(original, name)
        candidate, err = remove_aggregator_name(original, name)
    else:
        patterns = 0
        candidate, err = add_aggregator_name(original, name)
    if err:
        return jsonify(error="refused", message=err), 400

    # Verified through the REAL loader, which is what threading candidates into
    # parse_aggregator_file bought: a board list that no longer parses, or that lost a board
    # nobody asked to lose, is refused with the file untouched. `{"aggregators"}` is the only
    # snapshot key this is allowed to move — a stray that reached config.toml would be caught.
    ok, why = verify_candidate(cfg.aliases_path, {local: candidate}, {"aggregators"})
    if not ok:
        return jsonify(error="refused", message=why), 400
    if err := write_config_atomically(local, candidate):
        return jsonify(error="write", message=err), 500

    if action == "remove":
        extra = (f" Its {patterns} extraction rule{'' if patterns == 1 else 's'} went with it; "
                 f"postings already unmasked keep the employer you recorded."
                 if patterns else "")
        return jsonify(ok=True, changed=1, message=(
            f"Removed {name!r} from your board list.{extra}"))
    return jsonify(ok=True, changed=1, message=(
        f"Added {name!r}. Its postings will be badged as hiding the employer, and the scorer "
        f"will stop reading it as the hiring company."))


def _saved_message(n: int, label: str, filename: str) -> str:
    """What the save bar says afterwards. Names the FILE, because that is what changed and the
    page's whole organising idea is one tab per file."""
    return (f"Saved {n} setting{'' if n == 1 else 's'} to {filename}"
            f"{'' if label == 'shared settings' else f' ({label})'}.")


@app.route("/job/<job_id>")
def get_job(job_id: str):
    """Return one job as JSON for the preview panel: meta, salary (display + override
    fields), the raw description and the sanitized AI-formatted HTML, viability + its
    staleness, notes, attachments, and the history timeline."""
    db = get_db()
    # Per-lens fetch: jss columns (status/viability/salary+geo overrides/history) first so they
    # shadow the dormant jobs.* columns; history isn't in _JSS_COLS so add it explicitly.
    row = db.execute(
        f"SELECT {_JSS_COLS}, jss.history AS history, jobs.* "
        f"FROM jobs {_jss_join(_current_search_id())} WHERE jobs.job_id = ?",
        (job_id,),
    ).fetchone()
    if not row:
        return "Not found", 404
    job = dict(row)
    attachments = [
        dict(a) for a in db.execute(
            "SELECT attachment_id, original_name, size, content_type, uploaded_at "
            "FROM job_attachments WHERE job_id = ? ORDER BY uploaded_at", (job_id,)
        ).fetchall()
    ]
    # Cross-lens info: the SAME posting's (viability, status) under every OTHER search it belongs
    # to, so the panel can surface "also appears in <search> — <viability>/<status>". Empty for a
    # single-search setup (there are no other lenses).
    cfg = current_config()
    other_searches = [
        {"search_id":   r["search_id"],
         "search_name": (cfg.get_search(r["search_id"]).name
                         if cfg.get_search(r["search_id"]) else r["search_id"]),
         "viability":   r["viability"],
         "status":      r["status"]}
        for r in db.execute(
            "SELECT search_id, viability, status FROM job_search_state "
            "WHERE job_id = ? AND search_id != ? ORDER BY search_id",
            (job_id, _current_search_id()))
    ]
    return {
        "job_id":           job["job_id"],
        # Non-NULL when this posting is a grouped member (points at a canonical root); the
        # preview pane shows the "Promote to canonical" control only in that case.
        "canonical_id":     job.get("canonical_id"),
        "title":            job["title"],
        "title_actual":     job.get("title_actual"),
        "company":          job["company"],
        "company_actual":   job.get("company_actual"),
        "company_url":      job.get("company_url"),
        "company_hotlisted": _company_key(job.get("company_actual"), job.get("company")) in get_hotlist(db),
        # Two related-but-distinct aggregator flags, and the split is deliberate:
        #   is_masked_employer — the employer is STILL hidden. Drives the to-do badge and the
        #     Masked filter, so it goes away the moment someone sets the real employer.
        #   is_aggregator_posting — this posting came from a page we know how to read, full
        #     stop. Drives the "Look up" row, which must OUTLIVE the unmask: the employer is
        #     not the only thing these pages carry (Haystack retitles roles — a posting fed as
        #     "Creative Project Manager" is "Senior Creative Project Manager" on its own page),
        #     and tying the control to the badge would retire it the moment it was first used.
        "is_masked_employer": (normalize_org(
                                   str(job.get("company_actual") or job.get("company") or ""))
                               in _masked_company_keys()),
        "is_aggregator_posting": (normalize_org(str(job.get("company") or ""))
                                  in _masked_company_keys()),
        "work_arrangement_actual":  job.get("work_arrangement_actual"),
        # What the feed says (glossed), shown as a hint next to the override control.
        "work_arrangement_feed":    _work_arrangement({**job, "work_arrangement_actual": None}),
        "work_arrangement_options": WORK_ARRANGEMENTS,
        # Manual geographic-fit override ('acceptable' or None) — see set_geo_fit_actual.
        "geo_fit_actual":   job.get("geo_fit_actual"),
        "location":         job["location"],
        "job_url":          job["job_url"],
        "apply_url":        job["apply_url"],
        # The links behind the listing, and the one the Apply link should open.
        "posting_url":      job.get("posting_url"),
        "application_url":  job.get("application_url"),
        "posting_host":     host_from_url(job.get("posting_url")),
        "application_host": host_from_url(job.get("application_url")),
        "deepest_link":     deepest_link(job["job_url"], job.get("posting_url"),
                                         job.get("application_url")),
        "easy_apply":       job["easy_apply"],
        "salary_display":   format_salary(job),
        # Approximate USD equivalent for the preview's salary hover (None ⇒ USD/absent currency or
        # no rates available). See format_salary_usd / get_fx_rates.
        "salary_usd_display": format_salary_usd(job, get_fx_rates()),
        "salary_min":       job.get("salary_min"),
        "salary_max":       job.get("salary_max"),
        "salary_min_actual": job.get("salary_min_actual"),
        "salary_max_actual": job.get("salary_max_actual"),
        # Currency: what the feed reported (the editor's "as-is" hint) and any per-lens override
        # (the pre-selected value). None override ⇒ display falls back to the feed currency.
        "salary_currency":        job.get("salary_currency"),
        "salary_currency_actual": job.get("salary_currency_actual"),
        "salary_currency_options": CURRENCY_CHOICES,
        "posted_date":      (job["posted_date"] or "")[:10],
        # Effective description (override wins). When overridden, suppress the AI-formatted HTML —
        # it was rendered from the now-superseded feed text — so the panel renders the pasted text.
        "job_description":  effective_description(job),
        "job_description_html": (None if has_description_override(job)
                                 else format_description_html(job.get("job_description_formatted"))),
        # Override provenance for the panel: whether one is set, the raw override, and the feed's
        # original text (so the user can review or revert to what the feed delivered).
        "has_description_override": has_description_override(job),
        "description_actual":      job.get("description_actual"),
        "description_feed":        job.get("job_description"),
        # Whether the (effective) description is a partial career-site teaser — drives the panel's
        # "paste the full text" nudge. Cleared once an override supersedes the feed text.
        "description_truncated":   description_is_truncated(job),
        "viability":        job.get("viability"),
        "viability_reason": job.get("viability_reason"),
        # The scorer's self-reported factor breakdown, parsed to a list for the preview panel to
        # render under the reason. None (no breakdown / unscored / reject-listed) → the panel omits it.
        "viability_factors": _viability_factors(job.get("viability_factors")),
        "viability_stale":  process_job_row(job).get("viability_stale", False),
        "applied_at":       (job.get("applied_at") or "")[:10] or None,
        "notes":            job.get("notes"),
        "attachments":      attachments,
        "history":          json.loads(job.get("history") or "[]"),
        "other_searches":   other_searches,
    }


@app.route("/jobs/status", methods=["POST"])
def update_jobs_status():
    """Bulk-set status for many jobs (checkbox selection). Logs a from→to history entry
    per changed job and auto-manages applied_at: stamp it when moving into 'applied'
    from an early status, clear it when moving back to an early status."""
    new_status = request.form.get("status", "")
    job_ids    = request.form.getlist("job_ids")
    if new_status not in STATUSES or not job_ids:
        return "Invalid request", 400
    db = get_db()
    sid = _current_search_id()
    # Capture old statuses (per-lens) before the bulk update so we can log accurate from→to.
    placeholders = ",".join("?" * len(job_ids))
    old_statuses = {
        r["job_id"]: r["status"]
        for r in db.execute(
            f"SELECT job_id, status FROM job_search_state "
            f"WHERE search_id = ? AND job_id IN ({placeholders})", [sid, *job_ids]
        ).fetchall()
    }
    # Status/applied_at are per-lens (job_search_state); refreshed_at is a shared jobs column.
    db.executemany(
        f"""UPDATE job_search_state SET status = ?, applied_at = {_APPLIED_AT_CASE_SQL}
           WHERE job_id = ? AND search_id = ?""",
        [(new_status, new_status, new_status, jid, sid) for jid in job_ids],
    )
    db.executemany("UPDATE jobs SET refreshed_at = NULL WHERE job_id = ?",
                   [(jid,) for jid in job_ids])
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for jid in job_ids:
        old = old_statuses.get(jid)
        if old and old != new_status:
            append_history(db, jid, {"ts": ts, "event": "status", "from": old, "to": new_status}, sid)
    db.commit()
    return "", 204


@app.route("/jobs/catchup", methods=["POST"])
def catchup_jobs():
    """"Catch up": set every `new` posting matching the posted filters to 'bulkskipped' in the
    current lens — the "I'm hundreds of postings behind, bury the backlog" action.

    Filter-scoped rather than id-scoped, and that's the whole point. The page renders one page of
    rows, so the sibling low+new bulk-skip (which collects ids in the browser) silently stops at
    the page boundary — fine for the handful of low-viability rows it targets, useless for a
    300-posting backlog. Here the server re-derives the set from the same build_where that produced
    the count on the button, so the write and the number it promised agree by construction.

    No group fan-out, unlike the single-job route: here the filters ARE the selection, and grouped
    view already shows only matching members, so burying a sibling the filter excluded would mean
    acting on a posting the count never mentioned.

    `expect` is the count the page displayed. When it no longer matches we refuse with 409 and
    report the new one instead of burying a different set than the confirm dialog named: ingest
    runs on cron, so a tab left open overnight can be arbitrarily stale, and "everything currently
    new" is a point-in-time claim the user agreed to.
    """
    # The sentinel only ever *detects* the combined view (per the _current_view_id contract); the
    # write target is resolved by _current_search_id. Both are needed: left to the fallback alone,
    # a POST carrying search=__all__ would quietly catch up the DEFAULT lens instead.
    if _current_view_id() == ALL_SEARCHES:
        return "Pick a single search to catch up", 400
    sid = _current_search_id()

    f         = request.form
    label     = f.get("label", "")
    q         = f.get("q", "").strip()
    source    = f.get("source", "")
    viability = f.get("viability", "")
    # Validated exactly as index() does, so an unrecognized value is ignored here the same way it
    # is there — the set acted on always matches the set some reachable view would show.
    if source not in SOURCE_NAMES and source != "":
        source = ""
    if viability not in ("high", "medium", "low", "unscored", ""):
        viability = ""
    _comp, comp_min, comp_max, comp_active = parse_comp(f.get("comp", ""))

    where, params = catchup_where(label, q, source, viability, comp_active, comp_min, comp_max)
    db   = get_db()
    join = _jss_join(sid)
    job_ids = [r["job_id"] for r in
               db.execute(f"SELECT jobs.job_id FROM jobs {join} {where}", params).fetchall()]

    expect = f.get("expect", type=int)
    if expect is not None and expect != len(job_ids):
        return jsonify(error="stale", count=len(job_ids)), 409
    if not job_ids:
        return jsonify(updated=0), 200

    # Same applied_at rule as both status routes. Routed through the shared CASE rather than a
    # plain NULL (which is all it can yield for an early status) so this third writer can't drift
    # if that rule ever changes.
    db.executemany(
        f"""UPDATE job_search_state SET status = ?, applied_at = {_APPLIED_AT_CASE_SQL}
           WHERE job_id = ? AND search_id = ?""",
        [(CATCHUP_TO_STATUS, CATCHUP_TO_STATUS, CATCHUP_TO_STATUS, jid, sid) for jid in job_ids],
    )
    db.executemany("UPDATE jobs SET refreshed_at = NULL WHERE job_id = ?",
                   [(jid,) for jid in job_ids])
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for jid in job_ids:
        # Every selected row was CATCHUP_FROM_STATUS by construction, so `from` needs no lookup.
        # The note is what keeps the timeline honest: this transition was neither a judgment on
        # this job nor the scorer's, and no other field in the status machinery records that.
        append_history(db, jid, {"ts": ts, "event": "status", "from": CATCHUP_FROM_STATUS,
                                 "to": CATCHUP_TO_STATUS, "note": CATCHUP_HISTORY_NOTE}, sid)
    db.commit()
    return jsonify(updated=len(job_ids)), 200


@app.route("/job/<job_id>/status", methods=["POST"])
def update_status(job_id: str):
    """Set status for one job from the preview panel / row dropdown. Status is a
    property of the role, so it's propagated to every current matched-group member
    (with per-row applied_at + history), the same way notes/attachments fan out."""
    new_status = request.form.get("status", "")
    if new_status not in STATUSES:
        return "Invalid status", 400
    db = get_db()
    if not db.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)).fetchone():
        return "Not found", 404
    # Status belongs to the role, not the individual posting: propagate to every
    # current group member so applied_at and the history log land on all of them
    # (and survive a later de-group). applied_at is per-row via the CASE below, so
    # each member transitions from its own previous status correctly.
    members = group_member_ids(db, job_id)
    sid = _current_search_id()
    placeholders = ",".join("?" * len(members))
    # Per-lens old statuses (only members that are members of THIS search appear, so the
    # fan-out stays within the current lens — a group can span searches).
    old_statuses = {
        r["job_id"]: r["status"]
        for r in db.execute(
            f"SELECT job_id, status FROM job_search_state "
            f"WHERE search_id = ? AND job_id IN ({placeholders})", [sid, *members]
        ).fetchall()
    }
    db.executemany(
        f"""UPDATE job_search_state SET status = ?, applied_at = {_APPLIED_AT_CASE_SQL}
           WHERE job_id = ? AND search_id = ?""",
        [(new_status, new_status, new_status, mid, sid) for mid in members],
    )
    db.executemany("UPDATE jobs SET refreshed_at = NULL WHERE job_id = ?",
                   [(mid,) for mid in members])
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for mid in members:
        old = old_statuses.get(mid)
        if old and old != new_status:
            append_history(db, mid, {"ts": ts, "event": "status", "from": old, "to": new_status}, sid)
    db.commit()
    return "", 204


def _ts() -> str:
    """One UTC timestamp format, used for every history event."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _note_stale(job_ids) -> None:
    """Remember, for this request, the jobs whose score it made stale, so that once the request
    has succeeded they can be re-scored straight away (see `_rescore_edited`). Outside a request
    (a test driving a helper directly) there is nothing to hand them to, and that is fine: they
    stay marked, and the scheduled run picks them up as it always did."""
    if has_request_context():
        stale = g.setdefault("stale_jobs", set())
        stale.update(job_ids)


def _mark_stale(db: sqlite3.Connection, job_ids) -> None:
    """Mark every search's state row for these jobs as needing a new score. A shared posting
    fact (employer, title, description, arrangement) feeds every lens's scorer, so an edit to
    one makes the job stale in all of them."""
    ids = list(job_ids)
    if not ids:
        return
    marks = ",".join("?" * len(ids))
    db.execute(f"UPDATE job_search_state SET needs_rescored = 1 WHERE job_id IN ({marks})", ids)
    _note_stale(ids)


def apply_company_actual(db: sqlite3.Connection, job_id: str, value: "str | None",
                         ts: str, search_id: str, note: "str | None" = None) -> list[str]:
    """Write the real-employer override, fanning out to aggregator siblings. No commit.

    Returns the job_ids actually changed (this job first), so a caller can report how far the
    write reached. Split out of the route because the extract flow applies several fields in
    ONE transaction — see apply_extracted.

    `note` records HOW the value was arrived at. It is what separates a value read off an
    aggregator page from one somebody typed, months later when the only question that matters
    is how much to trust it — a hand-typed name carries a human's judgement, a machine-read
    one carries whatever the page said that day. No note means typed by hand.
    """
    # Setting: siblings that are still masked. Clearing: siblings still carrying exactly the
    # value being removed. Collected BEFORE the write, since this job's own row is about to
    # stop matching either query.
    row = db.execute("SELECT company_actual FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    current = row["company_actual"] if row else None
    siblings = aggregator_siblings(db, job_id, holding=None if value else current)
    touched = []
    for jid in (job_id, *siblings):
        prior = db.execute("SELECT company_actual FROM jobs WHERE job_id = ?", (jid,)).fetchone()
        old = prior["company_actual"] if prior else None
        if old == value:
            continue
        # Company is a shared posting fact; it feeds every lens's scorer, so the override lives
        # on jobs but dirties ALL of that job's per-lens state rows for rescoring.
        db.execute("UPDATE jobs SET company_actual = ? WHERE job_id = ?", (value, jid))
        _mark_stale(db, [jid])
        event = {"ts": ts, "event": "company_actual", "from": old, "to": value}
        if jid != job_id:
            # Say where it came from: a value that appeared without the user touching that row
            # should be explainable from its own history, including how it was obtained.
            whence = f"copied from {job_id} (same aggregator in this group"
            event["note"] = f"{whence}; {note})" if note else f"{whence})"
        elif note:
            event["note"] = note
        append_history(db, jid, event, search_id)
        touched.append(jid)
    return touched


def apply_title_actual(db: sqlite3.Connection, job_id: str, value: "str | None",
                       ts: str, search_id: str, note: "str | None" = None) -> list[str]:
    """Write the title override for ONE posting. No commit, no fan-out.

    Unlike the employer, a title legitimately differs across a group's members — that is
    half the reason this field is worth extracting at all (an aggregator's own page routinely
    names the role differently from the feed it sent us). So this stays per-job, and the
    extracted title reaches the group by making this posting the canonical one instead.
    """
    row = db.execute("SELECT title_actual FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    old = row["title_actual"] if row else None
    if old == value:
        return []
    # Shared posting fact → dirty every lens's state row for rescoring.
    db.execute("UPDATE jobs SET title_actual = ? WHERE job_id = ?", (value, job_id))
    _mark_stale(db, [job_id])
    event = {"ts": ts, "event": "title_actual", "from": old, "to": value}
    if note:
        event["note"] = note        # see apply_company_actual: no note means typed by hand
    append_history(db, job_id, event, search_id)
    return [job_id]


# The two stored links, and how the panel and history name each.
JOB_LINK_COLUMNS = {"posting_url": "Posting", "application_url": "Application"}


def apply_job_link(db: sqlite3.Connection, job_id: str, column: str, value: "str | None",
                   ts: str, search_id: str, note: "str | None" = None) -> list[str]:
    """Store (or clear) one of the two links, fanning out to aggregator siblings. No commit.

    The value must already be clean (unmask.clean_job_link). Fans out exactly like the
    employer (see aggregator_siblings): setting reaches same-aggregator siblings with no link
    of their own; clearing takes it back only off siblings still holding this very value.

    Unlike the employer and title, nothing is marked for re-scoring: neither link is in what
    the scorer sees, and neither is matched by `reject_domains`, which reads the feed's own
    job_url/apply_url. A link the user typed deciding a rejection would be a surprise.
    """
    if column not in JOB_LINK_COLUMNS:
        raise ValueError(f"not a link column: {column}")
    row = db.execute(f"SELECT {column} FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    current = row[column] if row else None
    siblings = aggregator_siblings(db, job_id, holding=None if value else current,
                                   column=column)
    touched = []
    for jid in (job_id, *siblings):
        prior = db.execute(f"SELECT {column} FROM jobs WHERE job_id = ?", (jid,)).fetchone()
        old = prior[column] if prior else None
        if old == value:
            continue
        db.execute(f"UPDATE jobs SET {column} = ? WHERE job_id = ?", (value, jid))
        event = {"ts": ts, "event": column, "from": old, "to": value}
        if jid != job_id:
            whence = f"copied from {job_id} (same aggregator in this group"
            event["note"] = f"{whence}; {note})" if note else f"{whence})"
        elif note:
            event["note"] = note        # no note means pasted by hand
        append_history(db, jid, event, search_id)
        touched.append(jid)
    return touched


@app.route("/job/<job_id>/links", methods=["POST"])
def set_job_links(job_id: str):
    """Store or clear the posting and/or application link. Only the fields posted change.

    Works on ANY job, not only an aggregator's: the page behind LinkedIn's Apply button is
    worth keeping whatever it turns out to be, and an employer page no feed of ours knows is
    exactly the case nothing else records. An empty value clears that link.

    Refuses a LinkedIn address and anything that isn't a web address (unmask.clean_job_link),
    and everything is checked before anything is written, so a refusal leaves both links as
    they were. An application link on an aggregator's own site is stored WITH a warning
    rather than refused: typed by hand it is the user's call, but it is very likely a
    redirect that will have expired by the time anyone clicks it.
    """
    db = get_db()
    if not db.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)).fetchone():
        return jsonify(error="Job not found."), 404
    wanted = {}
    for column, label in JOB_LINK_COLUMNS.items():
        if column not in request.form:
            continue
        try:
            wanted[column] = unmask.clean_job_link(request.form[column])
        except unmask.UnmaskError as exc:
            return jsonify(error=f"{label} link: {exc}", field=column), 400
    if not wanted:
        return jsonify(error="Nothing to save."), 400

    warnings = []
    app_url = wanted.get("application_url")
    if app_url and (host := unmask.aggregator_host(app_url, _aggregators())):
        warnings.append(f"That application link is on {host}, an aggregator's own site, so "
                        f"it is probably a redirect that expires. Saved anyway; if it stops "
                        f"working, open it, and paste the address it lands on instead.")
    ts, sid = _ts(), _current_search_id()
    changed, touched = [], set()
    for column, value in wanted.items():
        hit = apply_job_link(db, job_id, column, value, ts, sid)
        if hit:
            changed.append(column)
            touched.update(hit)
    db.commit()
    return jsonify(changed=changed, touched=len(touched), warnings=warnings,
                   links={c: v for c, v in wanted.items()}), 200


# Extracted fields we can write, and the helper that owns each. A field the config extracts
# but that isn't here is REPORTED to the user, never silently dropped — that is what tells us
# a new extraction is worth wiring up. The known gap is deliberate: salary_*_actual and
# geo_fit_actual are PER-LENS (job_search_state), so applying them needs an answer to "which
# lens?" that this shared, objective-facts flow doesn't have.
def apply_application_url(db: sqlite3.Connection, job_id: str, value: "str | None",
                          ts: str, search_id: str, note: "str | None" = None) -> list[str]:
    """The application link, in APPLICABLE_FIELDS' shape. The value arrives resolved and
    checked (see apply_extracted), so this is only the write."""
    return apply_job_link(db, job_id, "application_url", value, ts, search_id, note=note)


APPLICABLE_FIELDS = {
    "company_actual":  apply_company_actual,
    "title_actual":    apply_title_actual,
    "application_url": apply_application_url,
}


@app.route("/job/<job_id>/company_actual", methods=["POST"])
def set_company_actual(job_id: str):
    """Set (or clear, with an empty value) the real employer behind a posting.

    Fans out to the job's *aggregator siblings* — group members carrying the same aggregator
    as their employer and no override of their own (see aggregator_siblings for why only
    those). Who is really hiring is one fact about one job, so learning it once should not
    leave the duplicate copies of that same repost still masked and still needing their own
    URL pasted. Clearing fans out the same way, so an answer discovered to be wrong can be
    taken back off every row it was stamped onto.
    """
    db = get_db()
    if not db.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)).fetchone():
        return "Not found", 404
    apply_company_actual(db, job_id, request.form.get("company_actual", "").strip() or None,
                         _ts(), _current_search_id())
    db.commit()
    return "", 204


@app.route("/job/<job_id>/unmask", methods=["POST"])
def unmask_job(job_id: str):
    """Read the real employer off an aggregator job page the user pasted.

    Deliberately READ-ONLY: it reports what the page says and nothing more. Saving stays with
    /job/<id>/company_actual, which already records history and flags every lens for rescoring
    — so the user confirms a value before it lands, and a wrong extraction costs a glance
    rather than a silent bad override. See unmask.py for why the URL has to come from a human.

    The fetch runs server-side because the browser can't read another origin (CORS), and is
    restricted to configured aggregator hosts so this never becomes a general "make the server
    fetch any URL" button.
    """
    db = get_db()
    if not db.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)).fetchone():
        return jsonify(error="Job not found."), 404
    try:
        found = unmask.fetch_and_extract(request.form.get("url", ""), _aggregators())
    except unmask.UnmaskError as exc:
        # 400 with the message verbatim: every UnmaskError is written for the user and says
        # what to do next, so the UI just shows it.
        return jsonify(error=str(exc)), 400

    # Flatten FieldResult for the client. `value` is null when candidates disagree — the UI
    # must then show them rather than pick one (see FieldResult.value).
    fields = {
        name: {
            "value": fr.value,
            "agreed": fr.agreed,
            # True when the page only named ANOTHER aggregator — a hop, not an answer.
            "chained": fr.chained,
            "candidates": [{"value": c.value, "source": c.source, "chained": c.chained}
                           for c in fr.candidates],
        }
        for name, fr in found["fields"].items()
    }
    # A link is shown as it would be STORED (absolute, tracking stripped), or reported as
    # going through an aggregator — so the panel never offers a value Apply would refuse.
    if "application_url" in found["fields"]:
        fields["application_url"] = unmask.settle_application_url(
            found["fields"]["application_url"], request.form.get("url", ""), _aggregators())
    if not fields:
        return jsonify(error=f"Nothing recognizable found on that {found['host']} page. The "
                             "page layout may have changed, or the employer may not be named."), 422
    return jsonify(aggregator=found["aggregator"], host=found["host"], fields=fields)


@app.route("/job/<job_id>/extract/apply", methods=["POST"])
def apply_extracted(job_id: str):
    """Write the fields the user ticked after a lookup — in ONE transaction.

    Three things happen together here, and together is the point:

    1. **Each ticked field is written** through the same helper its hand-edit route uses, so
       history, needs_rescored and the employer fan-out behave identically either way.
    2. **Each write is stamped with where it came from** (`extracted from <host>`). An
       override read off a page and one a human typed are worth different amounts of trust
       later, and nothing else in the row records the difference.
    3. **This posting becomes its group's canonical** — the reason the whole thing isn't N
       separate calls. The jobs list shows the ROOT's effective title and employer, so
       extracting a better title onto a grouped member would otherwise change nothing
       visible: the group would keep fronting the row with the worse data. Promotion is what
       makes the extraction count, and it is reversible from the same panel. (Only when the
       employer or title changed: a link alone doesn't front the group, so it doesn't move it.)

    One transaction so a half-applied extraction can't leave the group promoted around data
    that didn't land (or vice versa). The host is re-derived from the pasted URL rather than
    taken from the client, so the provenance note states something the server established.
    """
    db = get_db()
    if not db.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)).fetchone():
        return jsonify(error="Job not found."), 404
    url = request.form.get("url", "").strip()
    agg, rule = unmask.rule_for_host(url, _aggregators())
    if rule is None:
        return jsonify(error="That URL isn't a configured aggregator page."), 400

    # Refuse to store one middleman's name as another's employer. Aggregators chain — a
    # Haystack posting's apply link lands on Dice, and only Dice's page names the employer —
    # so an extraction can legitimately come back holding "Dice". Writing that would not
    # unmask the job: it would re-mask it under a different name AND (before the effective-
    # employer fix) clear the very badge that marks it as unfinished. The UI blocks this too;
    # this is the guard that actually holds, since the UI is not a security boundary.
    company = request.form.get("company_actual", "").strip()
    if company and unmask.is_aggregator_name(company, [a.name for a in _aggregators()]):
        # 409 Conflict, not 400: the request is well-formed and the extraction worked — the
        # page simply pointed at the next hop rather than the destination.
        return jsonify(error=f"{company} is another aggregator, not the employer. Follow its "
                             f"link to the page that names who is actually hiring, and paste "
                             f"that URL instead."), 409

    # Name the hop when the page came from a DIFFERENT aggregator than the posting's own, so
    # the history reads "extracted from dice.com (via Haystack)" instead of leaving someone to
    # wonder why a Haystack posting cites a Dice URL. Both halves of the condition matter: the
    # posting's own employer has to BE an aggregator (otherwise there is no chain to describe,
    # just a URL pasted onto an ordinary job), and it has to be a different one.
    names = [a.name for a in _aggregators()]
    scraped = db.execute("SELECT company FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    own = str((scraped["company"] if scraped else "") or "").strip()
    hop = (unmask.is_aggregator_name(own, names)
           and not unmask.is_aggregator_name(own, [agg.name]))
    note = f"extracted from {rule.host} (via {own})" if hop else f"extracted from {rule.host}"

    # An application link is resolved against the page it came from and checked BEFORE any
    # write, so a link we won't keep can't leave the rest of the apply half done.
    values = {f: request.form.get(f, "").strip() for f in APPLICABLE_FIELDS}
    if values.get("application_url"):
        try:
            values["application_url"] = unmask.resolve_application_url(
                values["application_url"], url, _aggregators())
        except unmask.ThroughAggregator as exc:
            # 409 like the chained employer: the request is fine, the link is the wrong hop.
            return jsonify(error=str(exc)), 409
        except unmask.UnmaskError as exc:
            return jsonify(error=f"Application link: {exc}"), 400

    ts, sid = _ts(), _current_search_id()
    applied, touched = [], set()
    for field, write in APPLICABLE_FIELDS.items():
        value = values[field]
        if not value:
            continue                   # absent or blank = the user didn't tick it
        changed = write(db, job_id, value, ts, sid, note=note)
        if changed:
            applied.append(field)
            touched.update(changed)
    if not applied:
        # Nothing to do (everything ticked already matched). Say so rather than promoting a
        # group around a no-op — and store no link either: a page whose answers were all
        # declined is not established as this job's posting.
        return jsonify(applied=[], touched=0, promoted=False), 200

    # The page just applied IS the posting behind LinkedIn's Apply button — more precisely,
    # the page that named the employer, which for a chain (Haystack → Dice) is the last hop,
    # the one worth going back to. Written AFTER the fields so a lookup that changed nothing
    # leaves the link alone (above). rule_for_host matched only the HOST, so the link can
    # still be refused (a non-web scheme); then the fields stand and the link is just skipped.
    try:
        link = unmask.clean_job_link(url)
    except unmask.UnmaskError:
        link = None
    if link and apply_job_link(db, job_id, "posting_url", link, ts, sid, note=note):
        applied.append("posting_url")
    # Promote only for what the group DISPLAYS from its root (employer, title). The links
    # reach the group row from whichever member has them (_first_links), so an apply that
    # only stored a link has no reason to reshuffle the group.
    promoted = None
    if set(applied) & {"company_actual", "title_actual"}:
        promoted, _ = promote_to_canonical(db, job_id, ts, sid)
    db.commit()
    return jsonify(applied=applied, touched=len(touched), promoted=bool(promoted)), 200


@app.route("/job/<job_id>/title_actual", methods=["POST"])
def set_title_actual(job_id: str):
    """Override the scraped job title for one posting (e.g. an aggregator's mangled/generic
    title). Empty clears it. Per-job (not fanned out across a matched group — postings in a
    group legitimately carry different titles). The title feeds the viability prompt, so flag
    for rescoring on change."""
    db = get_db()
    if not db.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)).fetchone():
        return "Not found", 404
    apply_title_actual(db, job_id, request.form.get("title_actual", "").strip() or None,
                       _ts(), _current_search_id())
    db.commit()
    return "", 204


@app.route("/job/<job_id>/description_actual", methods=["POST"])
def set_description_actual(job_id: str):
    """Override a posting's job description with full text pasted from the employer's site.

    The common case is repairing a career-site feed that delivered only a teaser (see
    ingest.feed_description_truncated): the override supersedes the feed text everywhere the
    description is consumed — viability scoring (build_score_message), the preview panel, and the
    cover-letter prompt — while the feed's original stays in job_description for posterity and
    revert. Empty clears the override. Per-job (not fanned out across a matched group — a pasted
    full posting is specific to the source it came from; group members carry their own prose).
    The override changes what the scorer sees, so flag the job for rescoring; the badge/auto-skip
    'partial description' state also clears once an override is present (we now have the full text).
    """
    value = request.form.get("description_actual", "").strip() or None
    db = get_db()
    row = db.execute("SELECT description_actual FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    if not row:
        return "Not found", 404
    had = bool((row["description_actual"] or "").strip())
    # Shared posting fact → dirty every lens's state row for rescoring.
    db.execute("UPDATE jobs SET description_actual = ? WHERE job_id = ?", (value, job_id))
    _mark_stale(db, [job_id])
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # The full text is bulky and lives in the column; history records only that the override was
    # set/cleared (+ length) so the timeline stays legible.
    append_history(db, job_id, {
        "ts": ts, "event": "description_actual",
        "action": "set" if value else "cleared",
        "length": len(value) if value else 0,
        "replaced": had,
    }, _current_search_id())
    db.commit()
    return "", 204


@app.route("/job/<job_id>/geo_fit_actual", methods=["POST"])
def set_geo_fit_actual(job_id: str):
    """Manually override a posting's geographic fit (see viability.manual_geo_fit). The only
    accepted value is 'acceptable' — the candidate asserting they'd work this location, which
    skips the billed location sub-call and spares the job the POOR→low clamp. Empty clears it.
    Per-job (the assertion is about this specific posting/location, not the whole group). Feeds
    the viability verdict, so flag for rescoring on change."""
    value = request.form.get("geo_fit_actual", "").strip().lower() or None
    if value is not None and value not in MANUAL_GEO_FIT_CHOICES:
        return "Invalid geographic-fit override.", 400
    db = get_db()
    if not db.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)).fetchone():
        return "Not found", 404
    sid = _current_search_id()
    # Geo-fit is a per-lens assessment (each search has its own location criteria): write it to
    # THIS search's state row and dirty only that lens for rescoring.
    row = db.execute(
        "SELECT geo_fit_actual FROM job_search_state WHERE job_id = ? AND search_id = ?",
        (job_id, sid),
    ).fetchone()
    old = row["geo_fit_actual"] if row else None
    db.execute(
        "UPDATE job_search_state SET geo_fit_actual = ?, needs_rescored = 1 "
        "WHERE job_id = ? AND search_id = ?",
        (value, job_id, sid),
    )
    _note_stale([job_id])
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    append_history(db, job_id, {"ts": ts, "event": "geo_fit_actual", "from": old, "to": value}, sid)
    db.commit()
    return "", 204


@app.route("/job/<job_id>/work_arrangement", methods=["POST"])
def set_work_arrangement(job_id: str):
    """Override the feed's work arrangement for a job (e.g. a recruiter confirms hybrid
    though the posting reads on-site). Empty clears it. The override wins in viability
    scoring, so flag the job for rescoring."""
    value = request.form.get("work_arrangement", "").strip() or None
    if value is not None and value not in WORK_ARRANGEMENTS:
        return "Invalid work arrangement.", 400
    db = get_db()
    row = db.execute("SELECT work_arrangement_actual FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    if not row:
        return "Not found", 404
    old = row["work_arrangement_actual"]
    # Shared posting fact → dirty every lens's state row for rescoring.
    db.execute("UPDATE jobs SET work_arrangement_actual = ? WHERE job_id = ?", (value, job_id))
    _mark_stale(db, [job_id])
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    append_history(db, job_id, {"ts": ts, "event": "work_arrangement", "from": old, "to": value},
                   _current_search_id())
    db.commit()
    return "", 204


# One `key = value  # comment` line in [company_aliases]: quoted-or-bare key, quoted-or-
# bare value, optional trailing comment. Used to re-align the block on insert.
_ALIAS_LINE_RE = re.compile(
    r'^\s*(?P<key>"(?:[^"\\]|\\.)*"|[^\s=]+)\s*=\s*'
    r'(?P<val>"(?:[^"\\]|\\.)*"|[^\s#]+)\s*(?P<comment>#.*?)?\s*$'
)


def add_company_alias(variant: str, canonical: str, *,
                      origin: str = "the jobs list") -> tuple[bool, str | None]:
    """Add `variant = canonical` to [company_aliases] in config.toml with an EOL
    "# Added YYYY-MM-DD via <origin>." comment, so future ingests normalize the variant.

    `origin` names WHICH route wrote the line, and it is worth a parameter rather than a
    constant because the two routes mean different things months later: a correction from the
    jobs list was made about one posting you were looking at, while one typed on the settings
    page was a deliberate edit of the list itself. The comment is the only record of that.

    The formatting, the guards and the atomic write live in `_rewrite_alias_block`, shared
    with `remove_company_alias`. What belongs HERE is the one thing adding has to decide that
    removing doesn't: whether this variant is already spoken for.

    The refusal when it maps somewhere else is deliberately not an overwrite. An alias is a
    claim about an employer's identity that previous ingests have already acted on, and
    silently re-pointing it would quietly regroup jobs under a different company — so it says
    where the variant currently goes and leaves the decision to a human (who can now remove it
    from the settings page and add it again, which is what made this refusal tolerable).

    Returns (added, error): (True, None) on success; (False, None) if an equivalent alias
    was already present (idempotent no-op); (False, msg) if it refused and wrote nothing
    (variant already maps elsewhere, or a guard tripped)."""
    try:
        original = _config_path.read_text(encoding="utf-8")
    except OSError as e:
        return False, f"could not read config.toml: {e}"
    old_aliases = tomllib.loads(original).get("company_aliases", {})
    v_key = variant.strip().lower()
    for k, val in old_aliases.items():
        if str(k).strip().lower() == v_key:
            if str(val).strip() == canonical.strip():
                return False, None  # already aliased to the same name — nothing to write
            return False, (f"'{variant}' already maps to '{val}' in config.toml; "
                           "edit it there to change the target.")

    new_comment = f"# Added {datetime.now().strftime('%Y-%m-%d')} via {origin}."
    new_row = (toml_basic_string(variant), toml_basic_string(canonical), new_comment)
    return _rewrite_alias_block(
        original, lambda rows: rows + [new_row],
        expected={**old_aliases, variant: canonical},
        create_with=new_row)


def remove_company_alias(variant: str) -> tuple[bool, str | None]:
    """Delete one `[company_aliases]` entry from config.toml. Returns (removed, error).

    The counterpart that was missing: an alias could be created (as a side effect of renaming
    an employer on a job) and then never got rid of, by any route, so a typo was permanent
    short of hand-editing the file that holds the API key.

    It removes the CORRECTION, not its effects. `company_rename` rewrote the stored `company`
    on every matching job at the time, and those rows stay as they are — the alias is what
    stops the feed's spelling coming back on the next ingest, so deleting it means new
    postings arrive under the old name again while the ones you already have keep the new
    one. The UI says that next to the button; it is not a thing to discover afterwards.
    """
    try:
        original = _config_path.read_text(encoding="utf-8")
    except OSError as e:
        return False, f"could not read config.toml: {e}"
    old_aliases = tomllib.loads(original).get("company_aliases", {})
    match = next((k for k in old_aliases if str(k).strip() == variant.strip()), None)
    if match is None:
        return False, None                      # already gone — idempotent, like the adder
    expected = {k: v for k, v in old_aliases.items() if k != match}
    quoted = toml_basic_string(str(match))
    return _rewrite_alias_block(
        original,
        lambda rows: [r for r in rows if r[0] != quoted and r[0] != str(match)],
        expected=expected)


def _rewrite_alias_block(original: str, mutate, *, expected: dict,
                         create_with: "tuple[str, str, str] | None" = None
                         ) -> tuple[bool, str | None]:
    """Re-emit `[company_aliases]` with ``mutate`` applied to its rows, then write it.

    Shared by the adder and the remover because the formatting is the hard part and a second
    copy of it would drift: entries grouped by canonical (an employer's variants sit
    together), canonicals A->Z, the `=` column-aligned, EOL comments aligned into their own
    column. Every other line in the file — comments, prompts, the API key — is untouched.

    Two guards before anything is written, and the second is the one that earns its keep: the
    result must parse as TOML, and its parsed alias map must equal ``expected`` exactly, so a
    re-format that dropped or mangled a row is refused rather than saved. Then temp +
    os.replace.

    ``create_with`` is the row to seed a brand-new table with when the file has none; without
    it a missing table is simply nothing to do (which is the right answer for a removal).
    """
    lines = original.splitlines(keepends=True)
    nl = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    header_idx = next((i for i, ln in enumerate(lines) if ln.strip() == "[company_aliases]"), None)

    if header_idx is None:
        if create_with is None:
            return False, None
        k, v, c = create_with
        block = f"{nl}[company_aliases]{nl}{k} = {v}  {c}{nl}"
        new_text = original + ("" if not original or original.endswith("\n") else nl) + block
    else:
        end = next((i for i in range(header_idx + 1, len(lines))
                    if lines[i].lstrip().startswith("[")), len(lines))
        body = lines[header_idx + 1:end]
        matched = {i: (m["key"], m["val"], m["comment"])
                   for i, ln in enumerate(body) if (m := _ALIAS_LINE_RE.match(ln))}
        pos = sorted(matched)
        rows = mutate([matched[i] for i in pos])
        if not rows:
            # The last entry went: drop the header too rather than leaving an empty table.
            # An empty `[company_aliases]` is valid and harmless, but it reads as "there is
            # something here" on a page whose whole job is saying what is configured.
            new_body: list[str] = [ln for i, ln in enumerate(body) if i not in matched]
            while new_body and not new_body[0].strip():
                new_body.pop(0)
            new_text = "".join(lines[:header_idx] + new_body + lines[end:])
        else:
            # Sorting the quoted text is fine: the leading quote is constant across entries.
            rows = sorted(rows, key=lambda e: (e[1].lower(), e[0].lower()))
            width = max(len(k) for k, _, _ in rows)
            prefixes = [f"{k}{' ' * (width - len(k))} = {v}" for k, v, _ in rows]
            comment_col = max(len(p) for p in prefixes) + 2  # aligned comment column
            emitted = [
                (p + (" " * (comment_col - len(p)) + c if c else "")) + nl
                for p, (_, _, c) in zip(prefixes, rows)
            ]
            # Preserve any non-entry lines (blank/standalone-comment) around the block; only
            # the alias rows are re-ordered.
            preamble  = body[:pos[0]] if pos else []
            between   = [body[j] for j in range(pos[0] + 1, pos[-1]) if j not in matched] if pos else []
            trailing  = body[pos[-1] + 1:] if pos else body
            new_body  = preamble + emitted + between + trailing
            new_text = "".join(lines[:header_idx + 1] + new_body + lines[end:])

    try:
        parsed = tomllib.loads(new_text)  # never write something that won't parse back
    except tomllib.TOMLDecodeError as e:
        return False, f"refused: edit would not parse as TOML ({e})"
    if parsed.get("company_aliases", {}) != expected:
        return False, "refused: re-format would have changed existing aliases"
    tmp = _config_path.with_name(_config_path.name + ".tmp")
    try:
        tmp.write_text(new_text, encoding="utf-8")
        osdeps.replace(tmp, _config_path)
    except OSError as e:
        # temp-then-rename already protects config.toml itself: ENOSPC surfaces at flush/close,
        # so the rename never happens and the live file is untouched. What it doesn't do is clean
        # up the half-written temp — remove it here, both to avoid litter next to a config people
        # read by hand and so a later retry can't inherit a stale one. Reported through the normal
        # refusal channel, which already means "wrote nothing".
        with contextlib.suppress(OSError):
            tmp.unlink()
        return False, f"could not write config.toml: {e}"
    return True, None


@app.route("/job/<job_id>/company_rename", methods=["POST"])
def company_rename(job_id: str):
    """Canonically rename an employer — the "change the underlying name" fork of the
    company editor (vs. the per-job "on behalf of" company_actual override).

    Rewrites the scraped `company` on *every* job with this name and adds a permanent
    [company_aliases] entry so future ingests normalize it too (that alias is what keeps
    the rewrite from reverting on the next re-scrape). Each affected job gets a
    `company_renamed` history event and is flagged for rescoring. The feed's original
    name is still preserved in each job's `raw`."""
    to_name = request.form.get("new_name", "").strip()
    if not to_name:
        return "A new company name is required.", 400
    db = get_db()
    row = db.execute("SELECT company FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    if not row:
        return "Not found", 404
    from_name = (row["company"] or "").strip()
    if not from_name:
        return "This job has no scraped company name to rename.", 400
    if from_name.lower() == to_name.lower():
        return "The new name matches the current company name.", 400
    # Add the alias first: if it refuses (variant already maps elsewhere), change nothing.
    added, err = add_company_alias(from_name, to_name)
    if err:
        return err, 409
    affected = [r["job_id"] for r in db.execute(
        "SELECT job_id FROM jobs WHERE lower(trim(company)) = lower(trim(?))", (from_name,)
    ).fetchall()]
    db.execute(
        "UPDATE jobs SET company = ? WHERE lower(trim(company)) = lower(trim(?))",
        (to_name, from_name),
    )
    # Company is a shared fact; dirty every affected job's per-lens state rows for rescoring.
    if affected:
        _mark_stale(db, affected)
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sid = _current_search_id()
    for jid in affected:
        append_history(db, jid, {"ts": ts, "event": "company_renamed",
                                 "from": from_name, "to": to_name, "via": "web"}, sid)
    db.commit()
    return {"renamed": len(affected), "alias_added": added}, 200


@app.route("/company/hotlist", methods=["POST"])
def toggle_hotlist():
    """Add/remove an employer from the hotlist. `company` is the effective employer name;
    `on` = 1/0. Keyed case-insensitively so any spelling of the same employer matches.
    Highlighting is a display concern, so this is workspace-wide, not per-job."""
    company = request.form.get("company", "").strip()
    if not company:
        return "Company required.", 400
    on = request.form.get("on") in ("1", "true", "on")
    key = company.lower()
    db = get_db()
    if on:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        db.execute(
            "INSERT INTO company_hotlist (name_key, display_name, added_at) VALUES (?, ?, ?) "
            "ON CONFLICT(name_key) DO UPDATE SET display_name = excluded.display_name",
            (key, company, ts),
        )
    else:
        db.execute("DELETE FROM company_hotlist WHERE name_key = ?", (key,))
    db.commit()
    return {"company": company, "hot": on}, 200


def _parse_salary_field(raw: str) -> int | None:
    """Parse a salary input into an annual integer, or None if blank.

    Accepts plain numbers with optional $, commas, and a trailing 'k' shorthand
    (e.g. "120k" → 120000). Raises ValueError on anything else.
    """
    s = (raw or "").strip().lower().replace("$", "").replace(",", "")
    if not s:
        return None
    mult = 1
    if s.endswith("k"):
        mult, s = 1000, s[:-1]
    return int(round(float(s) * mult))


def _score_one_job(db: sqlite3.Connection, job_id: str) -> tuple[bool, str]:
    """Score one job's viability immediately, mirroring rescore_viability.py's per-job
    write (viability/reason/hash + a 'viability' history event). Fail-soft: returns
    (False, reason) when AI is disabled/unconfigured or the call fails, so the caller can
    report it without erroring — the job keeps viability NULL and the next scheduled
    rescore picks it up.

    Deliberately does NOT take the shared run lock: this is one short call, and
    last-write-wins with a concurrent batch rescore is harmless, whereas blocking on the
    lock could hang the web request behind a long-running rescore.
    """
    # Read config fresh so a prompt/key edit is honored without restarting the app.
    sid = _current_search_id()
    try:
        # Keep the AppConfig, not just this search's flat dict: the [[aggregators]] list is a
        # shared global and has to reach the scorer (see job_boards below).
        app_cfg = load_config(_config_path)
        cfg = app_cfg.get_search(sid).config
    except (ConfigError, AttributeError):
        return False, "could not read config.toml"
    vcfg = cfg.get("viability", {})
    if not vcfg.get("enabled", False):
        return False, "viability scoring is disabled in config"
    prompt = vcfg.get("prompt", "").strip()
    if not prompt:
        return False, "no viability prompt configured"
    # Optional geographic-preferences prompt (see rescore_viability.py). When set, run the
    # focused location sub-call and feed its verdict to the scorer in place of raw locations.
    location_prompt = vcfg.get("location_prompt", "").strip()
    geo_uses_description = bool(vcfg.get("location_use_description", True))
    from ai_config import (pricing_for, resolve_ai_settings, resolve_effort, resolve_geo_effort,
                           resolve_geo_model)
    api_key, model = resolve_ai_settings(cfg, "viability")
    if not api_key:
        return False, "no Anthropic API key configured"
    # When the sub-call reads the description this escalates to the viability model — haiku
    # false-POORs remote jobs on noisy descriptions (see resolve_geo_model).
    geo_model = resolve_geo_model(cfg, geo_uses_description)
    # Same refuse-before-spending rule the batch entry points enforce at startup, but scoped to
    # this request: the app hot-reloads config, so a config edit naming an unpriced model must
    # not take the whole UI down — only the routes that would bill against it. Checked against
    # the two models THIS route calls, not the whole config, so an unpriced [descriptions].model
    # (which ingest bills for, not us) doesn't block a scoring request.
    unpriced = sorted({m for m in (model, geo_model) if pricing_for(m) is None})
    if unpriced:
        return False, (f"no pricing configured for {', '.join(unpriced)} — scoring would be "
                       "recorded as $0. Add the model to model_pricing.local.json, or switch "
                       "to a priced model.")
    # Thinking effort for the scorer and geo sub-call (applied only on reasoning models; see
    # viability._thinking_call_config). Resolved the same way rescore_viability does.
    effort     = resolve_effort(cfg, "viability")[0]
    geo_effort = resolve_geo_effort(cfg, geo_uses_description)[0]
    # Fetch with the per-lens state joined (jss columns first, so status/viability/salary/geo
    # come from THIS search's row, shadowing the dormant jobs.* columns build_score_message reads).
    row = db.execute(
        f"SELECT {_JSS_COLS}, jobs.* FROM jobs {_jss_join(sid)} WHERE jobs.job_id = ?",
        (job_id,),
    ).fetchone()
    if not row:
        return False, "job not found"
    # Reject-lists (employer, or posting domain): a listed job in a pre-decision (or already-
    # autoskipped) status is forced to low/autoskipped WITHOUT an AI call, via the SAME
    # reject_verdict the batch rescorer uses, so the "rescore this job" button can't drift from the
    # scheduled run on what counts as denied. Statuses you've acted on aren't in
    # REJECT_DENYABLE_STATUSES, so those still get a real score.
    from viability import (build_reject_domain_set, build_reject_set, reject_verdict,
                           REJECT_DENYABLE_STATUSES)
    verdict = (reject_verdict(dict(row), build_reject_set(cfg), build_reject_domain_set(cfg))
               if row["status"] in REJECT_DENYABLE_STATUSES else None)
    if verdict:
        reason, deny_note = verdict
        rating = "low"
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        # No AI call on the reject path → no factor breakdown; NULL it so a job newly caught by the
        # reject-list doesn't keep a stale breakdown from an earlier real score (mirrors rescore).
        db.execute(
            "UPDATE job_search_state SET viability = ?, viability_reason = ?, "
            "viability_factors = NULL, viability_prompt_hash = ?, needs_rescored = 0 "
            "WHERE job_id = ? AND search_id = ?",
            (rating, reason, scoring_hash_for_config(cfg), job_id, sid),
        )
        old_rating = row["viability"]
        if old_rating is None:
            append_history(db, job_id, {"ts": ts, "event": "viability", "rating": rating, "reason": reason}, sid)
        elif old_rating != rating:
            append_history(db, job_id, {"ts": ts, "event": "rescore", "from": old_rating, "to": rating, "reason": reason}, sid)
        if row["status"] != "autoskipped":
            db.execute("UPDATE job_search_state SET status = 'autoskipped' "
                       "WHERE job_id = ? AND search_id = ?", (job_id, sid))
            append_history(db, job_id, {"ts": ts, "event": "status", "from": row["status"],
                                        "to": "autoskipped", "note": deny_note}, sid)
        db.commit()
        return True, f"{rating} (reject-listed)"
    try:
        import anthropic
        client = anthropic.Anthropic(api_key=api_key)
        # A manual geographic verdict (ACCEPTABLE override, or one of the POOR flags —
        # remote-in-an-unsupported-location / wrong-feed-location) short-circuits the billed
        # sub-call; fit is None only when none applies, which is the signal to run the AI
        # location call. manual_geo_poor carries *which* flag fired, for the reason wording.
        fit, gnote, manual_geo_poor = manual_geo_verdict(dict(row))
        if fit is None and location_prompt:
            fit, match, gusage = assess_location_fit(
                client, location_prompt, dict(row), model=geo_model,
                include_description=geo_uses_description, effort=geo_effort)
            gnote = geo_note(fit, match)
            spend.record_usage(db, feature="location", model=geo_model, usage=gusage,
                                  search_id=sid, job_id=job_id)
        # The location ledger row above holds the write lock until commit; release it before
        # the scoring call, or a running ingest/rescore (and this app's other writes) wait
        # behind a request for the call's whole duration. See runlock.release_write_lock.
        release_write_lock(db)
        rating, reason, factors, usage = score_job(client, prompt, dict(row), model=model,
                                                   geo_note=gnote, effort=effort,
                                                   job_boards=app_cfg.aggregator_names)
        spend.record_usage(db, feature="viability", model=model, usage=usage,
                              search_id=sid, job_id=job_id)
        # Commit the ledger rows now: the failure return below skips the success-path commit,
        # and a billed-but-unusable reply must still be counted.
        db.commit()
        # A POOR geographic fit is disqualifying — clamp to low (the main scorer discounts it).
        # The clamp rewrites only rating/reason; factors stay as the model reported them.
        rating, reason = clamp_viability_for_geo(fit, rating, reason, manual=manual_geo_poor)
    except sqlite3.OperationalError:
        # A DB-layer failure (a full disk, now that record_usage propagates it) is not a scoring
        # failure, and the generic branch below would report it as one — sending you to look at
        # the model or the network. Re-raise so handle_db_busy names the real cause. Safe to be
        # non-fail-soft here: the only caller commits the job row before calling us, so the
        # 503/507 costs nothing already written.
        raise
    except Exception as e:  # network/SDK/config errors — stay fail-soft
        return False, f"scoring call failed: {e}"
    if rating is None:
        return False, "model returned no valid rating"
    db.execute(
        "UPDATE job_search_state SET viability = ?, viability_reason = ?, viability_factors = ?, "
        "viability_prompt_hash = ?, needs_rescored = 0 WHERE job_id = ? AND search_id = ?",
        (rating, reason, json.dumps(factors) if factors else None,
         scoring_hash_for_config(cfg), job_id, sid),
    )
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    append_history(db, job_id, {"ts": ts, "event": "viability", "rating": rating, "reason": reason}, sid)
    db.commit()
    return True, rating


@app.route("/jobs/manual", methods=["POST"])
def add_manual_job():
    """Create a job by hand — for applications that didn't originate in an Apify feed.

    Requires title + company; everything else is optional. source is 'manual' and a
    unique job_id is minted with a 'manual_' prefix (mirroring careersite's 'cs_'). If
    the 'rescore' checkbox is set, viability is scored inline; otherwise it starts NULL
    and the next scheduled rescore evaluates it.
    """
    db = get_db()
    f  = request.form
    title       = f.get("title", "").strip()
    company     = f.get("company", "").strip()
    job_url     = f.get("job_url", "").strip()
    company_url = f.get("company_url", "").strip()
    # Job URL and company URL are required: nearly every feed-sourced job has both (the
    # posting link and the employer site — ~99.7% coverage), so manual entries should too.
    if not title or not company or not job_url or not company_url:
        return "Title, company, job URL, and company URL are required.", 400
    status = (f.get("status", "new").strip() or "new")
    if status not in STATUSES:
        return "Invalid status.", 400
    try:
        sal_min = _parse_salary_field(f.get("salary_min", ""))
        sal_max = _parse_salary_field(f.get("salary_max", ""))
    except ValueError:
        return "Salary must be a number (optionally with $, commas, or a trailing 'k').", 400
    if sal_min is not None and sal_max is not None and sal_min > sal_max:
        return "Minimum salary exceeds maximum.", 400
    # Keep only configured labels; silently drop anything unrecognized.
    label_names = _label_names()
    labels = [lbl for lbl in f.getlist("labels") if lbl in label_names]

    # Manual geographic-fit override ('acceptable' or None). A manual entry often exists only
    # because the candidate would work this location, so let them assert it at entry time; it
    # feeds the inline score below just like it feeds a later rescore. See set_geo_fit_actual.
    geo_fit_actual = f.get("geo_fit_actual", "").strip().lower() or None
    if geo_fit_actual is not None and geo_fit_actual not in MANUAL_GEO_FIT_CHOICES:
        return "Invalid geographic-fit override.", 400

    # Applied timestamp: honor an explicit value, else stamp now when the initial status
    # is an applied-family one so applied_at (and the weekly report) has a time to show.
    applied_at = f.get("applied_at", "").strip() or None
    if applied_at is None and status in _APPLIED_FAMILY:
        applied_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    job_id = f"manual_{uuid.uuid4().hex}"
    db.execute(
        """INSERT INTO jobs
             (job_id, title, company, location, posted_date, job_url, apply_url, company_url,
              easy_apply, salary_min, salary_max, salary_currency, job_description, notes,
              status, applied_at, labels, geo_fit_actual, source, raw)
           VALUES
             (:job_id, :title, :company, :location, :posted_date, :job_url, :apply_url, :company_url,
              0, :salary_min, :salary_max, :salary_currency, :job_description, :notes,
              :status, :applied_at, :labels, :geo_fit_actual, 'manual', :raw)""",
        {
            "job_id": job_id, "title": title, "company": company,
            "location":        f.get("location", "").strip() or None,
            "posted_date":     f.get("posted_date", "").strip() or None,
            "job_url":         job_url,
            "apply_url":       f.get("apply_url", "").strip() or None,
            "company_url":     company_url,
            "salary_min":      sal_min,
            "salary_max":      sal_max,
            "salary_currency": f.get("salary_currency", "").strip() or None,
            "job_description": f.get("job_description", "").strip() or None,
            "notes":           f.get("notes", "").strip() or None,
            "status":          status,
            "applied_at":      applied_at,
            "labels":          json.dumps(labels),
            "geo_fit_actual":  geo_fit_actual,
            # raw is NOT NULL; store the submitted form as the provenance record.
            "raw":             json.dumps(dict(f)),
        },
    )
    # Per-lens state row (membership + status/applied_at/geo-fit) — created before the history
    # appends below, which target this search's history.
    sid = _current_search_id()
    db.execute(
        "INSERT OR IGNORE INTO job_search_state "
        "(job_id, search_id, status, applied_at, geo_fit_actual) VALUES (?, ?, ?, ?, ?)",
        (job_id, sid, status, applied_at, geo_fit_actual),
    )
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    append_history(db, job_id, {"ts": ts, "event": "created", "source": "manual"}, sid)
    if status != "new":
        append_history(db, job_id, {"ts": ts, "event": "status", "from": "new", "to": status}, sid)
    db.commit()

    scored, score_msg = False, ""
    if f.get("rescore") in ("1", "true", "on"):
        scored, score_msg = _score_one_job(db, job_id)
    return {"job_id": job_id, "scored": scored, "score_message": score_msg}, 201


@app.route("/job/<job_id>/salary_actual", methods=["POST"])
def set_salary_actual(job_id: str):
    try:
        sal_min = _parse_salary_field(request.form.get("salary_min", ""))
        sal_max = _parse_salary_field(request.form.get("salary_max", ""))
    except ValueError:
        return "Salary must be a number", 400
    if sal_min is not None and sal_max is not None and sal_min > sal_max:
        return "Minimum salary exceeds maximum", 400
    # Currency override is independent of the min/max override (correct a mislabeled currency
    # without touching the numbers). Blank ⇒ no override (use the feed currency). Restricted to
    # the renderable set so the display always has a glyph and stray codes can't be stored.
    cur = (request.form.get("salary_currency", "") or "").strip().upper() or None
    if cur is not None and cur not in CURRENCY_SYMBOLS:
        return "Unknown currency", 400
    db = get_db()
    if not db.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)).fetchone():
        return "Not found", 404
    # Salary override is a per-lens assessment (comp can differ by the search's location).
    # Fan out across the matched group's members IN THIS SEARCH; each keeps its own copy.
    sid = _current_search_id()
    members = group_member_ids(db, job_id)
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for mid in members:
        prev = db.execute(
            "SELECT salary_min_actual, salary_max_actual, salary_currency_actual "
            "FROM job_search_state WHERE job_id = ? AND search_id = ?", (mid, sid)
        ).fetchone()
        if prev is None:      # not a member of this search — skip
            continue
        old_min, old_max = prev["salary_min_actual"], prev["salary_max_actual"]
        old_cur = prev["salary_currency_actual"]
        if old_min == sal_min and old_max == sal_max and old_cur == cur:
            continue
        db.execute(
            "UPDATE job_search_state SET salary_min_actual = ?, salary_max_actual = ?, "
            "salary_currency_actual = ?, needs_rescored = 1 "
            "WHERE job_id = ? AND search_id = ?",
            (sal_min, sal_max, cur, mid, sid),
        )
        _note_stale([mid])
        append_history(db, mid, {
            "ts": ts, "event": "salary_actual",
            "from": [old_min, old_max], "to": [sal_min, sal_max],
            "cur_from": old_cur, "cur_to": cur,
            "origin": job_id,
        }, sid)
    db.commit()
    return "", 204


@app.route("/job/<job_id>/notes", methods=["POST"])
def set_notes(job_id: str):
    """Save free-text notes for a job, fanned out to every matched-group member (each
    keeps its own copy if the group is later split). Empty input clears the note."""
    value = request.form.get("notes", "").strip() or None
    db = get_db()
    if not db.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)).fetchone():
        return "Not found", 404
    # Propagate to every current group member so each keeps its own copy if the
    # group is later split.
    members = group_member_ids(db, job_id)
    placeholders = ",".join("?" * len(members))
    db.execute(
        f"UPDATE jobs SET notes = ? WHERE job_id IN ({placeholders})",
        [value, *members],
    )
    # Log on every member so the paper trail survives a later de-group. `origin`
    # marks which posting the edit was actually made on. (Notes are shared; the event lands
    # in the current lens's history — see the history-storage note in the plan.)
    sid = _current_search_id()
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for mid in members:
        append_history(db, mid, {"ts": ts, "event": "notes", "origin": job_id}, sid)
    db.commit()
    return "", 204


@app.route("/job/<job_id>/attachment", methods=["POST"])
def upload_attachment(job_id: str):
    """Store an uploaded file under a UUID name on disk and link it to every current
    matched-group member (one physical file, shared metadata; refcounted on delete).
    The client filename is never used on disk — only a UUID + sanitized extension."""
    db = get_db()
    if not db.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)).fetchone():
        return "Not found", 404
    file = request.files.get("file")
    if not file or not file.filename:
        return "No file", 400
    original = file.filename[:255]
    # On-disk name is a UUID (+ a sanitized extension); never the client filename.
    ext = os.path.splitext(secure_filename(file.filename))[1]
    attachment_id = uuid.uuid4().hex
    stored_name = f"{attachment_id}{ext}"
    stored_path = os.path.join(UPLOADS_DIR, stored_name)
    # The bytes land on disk before the rows that reference them, so every failure between the
    # two has to undo the file. The classic one is a full disk: file.save() raises part-way and
    # leaves a truncated (often zero-byte) file behind, and the DB insert then never runs — an
    # orphan under a UUID nothing points at, invisible in the UI, never reached by the refcounted
    # delete path, still occupying the space we just ran out of. `linked` flips only once the rows
    # are committed, so the cleanup can never remove a file an attachment row now depends on.
    linked = False
    try:
        file.save(stored_path)
        size = os.path.getsize(stored_path)
        ctype = file.mimetype or None
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        # Link the one physical file to every current group member (shared metadata).
        members = group_member_ids(db, job_id)
        db.executemany(
            "INSERT INTO job_attachments (job_id, attachment_id, stored_name, original_name, "
            "content_type, size, uploaded_at) VALUES (?,?,?,?,?,?,?)",
            [(mid, attachment_id, stored_name, original, ctype, size, ts) for mid in members],
        )
        sid = _current_search_id()
        for mid in members:
            append_history(db, mid, {"ts": ts, "event": "attachment_added", "name": original, "origin": job_id}, sid)
        db.commit()
        linked = True
    finally:
        if not linked:
            # Best-effort: if even the unlink fails we still want the original error to surface.
            with contextlib.suppress(OSError):
                os.remove(stored_path)
    return {"attachment_id": attachment_id, "original_name": original, "size": size,
            "content_type": ctype, "uploaded_at": ts}, 201


@app.route("/job/<job_id>/attachment/<attachment_id>")
def download_attachment(job_id: str, attachment_id: str):
    """Stream an attachment back under its original filename (404 if the link or the
    on-disk file is missing). basename() guards against path traversal via stored_name."""
    db = get_db()
    row = db.execute(
        "SELECT stored_name, original_name, content_type FROM job_attachments "
        "WHERE job_id = ? AND attachment_id = ?", (job_id, attachment_id),
    ).fetchone()
    if not row:
        abort(404)
    path = os.path.join(UPLOADS_DIR, os.path.basename(row["stored_name"]))
    if not os.path.isfile(path):
        abort(404)
    return send_file(path, as_attachment=True, download_name=row["original_name"],
                     mimetype=row["content_type"] or None)


@app.route("/job/<job_id>/attachment/<attachment_id>/delete", methods=["POST"])
def delete_attachment(job_id: str, attachment_id: str):
    """Unlink an attachment from this job; delete the physical file only once no posting
    references it anymore (reference-counted, so de-grouping doesn't orphan others)."""
    db = get_db()
    row = db.execute(
        "SELECT stored_name, original_name FROM job_attachments "
        "WHERE job_id = ? AND attachment_id = ?", (job_id, attachment_id),
    ).fetchone()
    if not row:
        return "Not found", 404
    db.execute("DELETE FROM job_attachments WHERE job_id = ? AND attachment_id = ?",
               (job_id, attachment_id))
    # Reference count: drop the physical file only once no posting references it.
    remaining = db.execute(
        "SELECT COUNT(*) FROM job_attachments WHERE attachment_id = ?", (attachment_id,)
    ).fetchone()[0]
    if remaining == 0:
        try:
            os.remove(os.path.join(UPLOADS_DIR, os.path.basename(row["stored_name"])))
        except OSError:
            pass
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    append_history(db, job_id, {"ts": ts, "event": "attachment_removed", "name": row["original_name"]},
                   _current_search_id())
    db.commit()
    return "", 204


@app.route("/jobs/autocomplete")
def jobs_autocomplete():
    """Group-level candidates for the manual link/merge picker: one row per canonical group
    whose title/company matches the query, carrying the group's size, earliest first_seen,
    and source(s) so identically-titled groups (e.g. two 24-posting reposts of the same req)
    are distinguishable. The in-progress job's OWN group is excluded — you can't merge a
    group with itself. Quoted phrases stay whole; each token must match title OR company.

    Grouping matters: a search matches individual postings, but the size/first_seen are
    aggregated over the *whole* group (all members), not just the ones that matched — so the
    count shown is the true group size."""
    q       = request.args.get("q", "").strip()
    exclude = request.args.get("exclude", "")
    if not q:
        return []
    db = get_db()
    token_clauses, token_params = search_token_where(
        q, ["j.title", "j.title_actual", "j.company", "COALESCE(j.company_actual, j.company)"])
    if not token_clauses:
        return []
    # The source job's group root, so we can drop it from the merge candidates.
    source_root = ""
    if exclude:
        r = db.execute(
            "SELECT COALESCE(canonical_id, jobs.job_id) AS root FROM jobs WHERE job_id = ?",
            (exclude,)).fetchone()
        source_root = r["root"] if r else exclude
    rows = db.execute(
        f"""
        SELECT r.job_id AS root_id, COALESCE(r.title_actual, r.title) AS title,
               COALESCE(r.company_actual, r.company) AS company,
               grp.size AS size, grp.first_seen AS first_seen, grp.sources AS sources
        FROM (
            SELECT COALESCE(m.canonical_id, m.job_id) AS root_id,
                   COUNT(*) AS size, MIN(m.first_seen) AS first_seen,
                   GROUP_CONCAT(DISTINCT m.source) AS sources
            FROM jobs m
            WHERE COALESCE(m.canonical_id, m.job_id) IN (
                SELECT DISTINCT COALESCE(j.canonical_id, j.job_id)
                FROM jobs j
                WHERE {token_clauses} AND COALESCE(j.canonical_id, j.job_id) != ?
            )
            GROUP BY COALESCE(m.canonical_id, m.job_id)
        ) grp
        JOIN jobs r ON r.job_id = grp.root_id
        ORDER BY grp.first_seen DESC
        LIMIT 10
        """,
        token_params + [source_root],
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["sources"] = ", ".join(
            SOURCE_NAMES.get(s, s) for s in (d.pop("sources") or "").split(",") if s)
        out.append(d)
    return out


def adopt_company_from_root(db: sqlite3.Connection, job_ids: list[str], target_root: str, ts: str,
                            search_id: str) -> tuple[str | None, list[str]]:
    """Give each of `job_ids` a `company_actual` override naming the root's *effective* employer.

    The manual twin of the adoption ingest does when fuzzy dedup auto-links a repost: a
    headhunter/aggregator posting keeps its own row but displays — and gets scored — under the
    real employer, so one group doesn't read as N different companies. Only postings whose
    *effective* company actually differs are touched (case/whitespace-insensitive), so a member
    already naming the employer isn't handed a no-op override. Company is a shared posting fact
    feeding every lens's scorer, so a change dirties all of a job's per-lens state rows (same
    rule as `set_company_actual`).

    Pure DB logic (no request/response) so it's unit-testable. Returns
    (adopted_name, changed_job_ids) — (None, []) when the root is missing or unnamed, which is
    a no-op rather than an error: the merge itself is the point, the renaming is a convenience.
    """
    root = db.execute("SELECT company, company_actual FROM jobs WHERE job_id = ?",
                      (target_root,)).fetchone()
    if not root:
        return None, []
    company = (root["company_actual"] or root["company"] or "").strip()
    if not company:
        return None, []
    changed: list[str] = []
    for jid in job_ids:
        row = db.execute("SELECT company, company_actual FROM jobs WHERE job_id = ?",
                         (jid,)).fetchone()
        if not row or _company_key(row["company_actual"], row["company"]) == _company_key(None, company):
            continue
        old = row["company_actual"]
        db.execute("UPDATE jobs SET company_actual = ? WHERE job_id = ?", (company, jid))
        _mark_stale(db, [jid])
        append_history(db, jid, {"ts": ts, "event": "company_actual", "from": old, "to": company,
                                 "note": "adopted from canonical on link"}, search_id)
        changed.append(jid)
    return company, changed


def _merge_group_into(db: sqlite3.Connection, job_id: str, target_root: str, ts: str,
                      search_id: str, adopt_company: bool = False) -> int:
    """Merge job_id's ENTIRE current group into the group rooted at target_root.

    Re-points the source group's root and every member at target_root (preserving the
    one-hop / no-chain invariant), and inherits the target's status + applied date for any
    moved member still in a new/reviewing state — per lens (status is per-(job, search)), so
    only members that belong to ``search_id`` inherit. Manual merges may cross searches, so the
    canonical_id re-point (shared grouping) is unrestricted. With `adopt_company`, the moved
    postings also take on the target root's employer name (the modal's checkbox — saves doing
    the link and the company override as two separate actions). Pure DB logic (no
    request/response) so it's unit-testable. Returns the number of postings moved.
    """
    row = db.execute("SELECT canonical_id FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    source_root = (row["canonical_id"] if row else None) or job_id
    source_ids = [r["job_id"] for r in db.execute(
        "SELECT job_id FROM jobs WHERE job_id = ? OR canonical_id = ?", (source_root, source_root)
    ).fetchall() if r["job_id"] != target_root]  # never re-point the target onto itself
    if not source_ids:
        return 0
    placeholders = ",".join("?" * len(source_ids))
    db.execute(f"UPDATE jobs SET canonical_id = ? WHERE job_id IN ({placeholders})",
               [target_root, *source_ids])
    append_history(db, source_root, {
        "ts": ts, "event": "linked", "canonical_id": target_root,
        "note": f"merged group of {len(source_ids)}",
    }, search_id)
    root = db.execute("SELECT status, applied_at FROM job_search_state "
                      "WHERE job_id = ? AND search_id = ?", (target_root, search_id)).fetchone()
    if root and root["status"] not in ("new", "reviewing"):
        for mid in source_ids:
            st = db.execute("SELECT status FROM job_search_state WHERE job_id = ? AND search_id = ?",
                            (mid, search_id)).fetchone()
            if st and st["status"] in ("new", "reviewing"):
                db.execute("UPDATE job_search_state SET status = ?, applied_at = ? "
                           "WHERE job_id = ? AND search_id = ?",
                           (root["status"], root["applied_at"], mid, search_id))
                append_history(db, mid, {
                    "ts": ts, "event": "status", "from": st["status"], "to": root["status"],
                    "note": "inherited from canonical on link",
                }, search_id)
    if adopt_company:
        adopt_company_from_root(db, source_ids, target_root, ts, search_id)
    return len(source_ids)


@app.route("/job/<job_id>/link", methods=["POST"])
def link_job(job_id: str):
    """Merge this posting's whole group into the group whose root is `canonical_id` (from the
    picker — always a group root). Empty `canonical_id` unlinks this posting only.

    `adopt_company` (the modal's checkbox) additionally renames the moved postings to the
    target root's employer — the common case where several recruiters post the same req under
    their own agency names."""
    db             = get_db()
    target_raw     = request.form.get("canonical_id", "").strip()
    adopt_company  = request.form.get("adopt_company", "") in ("1", "on", "true")
    ts             = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # ── Unlink (this posting only) ────────────────────────────────────────────
    if not target_raw:
        db.execute("UPDATE jobs SET canonical_id = NULL WHERE job_id = ?", (job_id,))
        append_history(db, job_id, {"ts": ts, "event": "unlinked"}, _current_search_id())
        db.commit()
        return "", 204

    # ── Link / merge group ────────────────────────────────────────────────────
    if target_raw == job_id:
        return {"error": "A job cannot be linked to itself."}, 400
    target_row = db.execute(
        "SELECT job_id, canonical_id FROM jobs WHERE job_id = ?", (target_raw,)).fetchone()
    if not target_row:
        return {"error": f"Job {target_raw!r} not found."}, 404
    resolved_root = target_row["canonical_id"] or target_row["job_id"]

    src = db.execute("SELECT canonical_id FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    source_root = (src["canonical_id"] if src else None) or job_id
    if resolved_root == source_root:
        return {"error": "Those postings are already in the same group."}, 400

    merged = _merge_group_into(db, job_id, resolved_root, ts, _current_search_id(), adopt_company)
    db.commit()
    return {"canonical_id": resolved_root, "merged": merged}, 200


@app.route("/job/<job_id>/promote_canonical", methods=["POST"])
def promote_canonical(job_id: str):
    """Promote this posting to be its group's canonical/root. The canonical is the group's
    representative everywhere (jobs list, dedup resolution, rescore canonical-promotion), so
    this changes which posting fronts the group. Only valid for a grouped member."""
    db = get_db()
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ok, result = promote_to_canonical(db, job_id, ts, _current_search_id())
    if not ok:
        return {"error": result}, (404 if result == "Job not found." else 400)
    db.commit()
    return {"canonical_id": None, "old_canonical": result}, 200


if __name__ == "__main__":
    app.run(debug=True)

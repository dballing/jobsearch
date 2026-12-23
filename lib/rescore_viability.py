#!/usr/bin/env python3
# requires Python 3.11+
"""Re-score job postings for viability using the Anthropic API.

Typically run on a schedule right after ingest (see README's cron line). Engine
settings come from the shared [ai] stanza (api_key/model), overridable per-feature
under [viability]; the candidate profile and on/off toggle live under [viability].
Falls back to the ANTHROPIC_API_KEY env var if no key is configured.

A score is "current" while its stored prompt_hash matches the current prompt — a hash
covering BOTH the config candidate prompt AND the fixed system boilerplate in
viability.py (see viability.prompt_hash), so editing either marks existing scores stale.

Which jobs actually get re-scored is narrower than "everything stale", though. By
DEFAULT only ACTIVE jobs (the UI's Active set) are eligible, and among those only the
ones that are stale, never scored, or flagged needs_rescored — so editing the prompt
does NOT re-score the whole table; a stale score on a skipped/closed/rejected job is
left as-is unless you pass --all. Two cases always override the status filter,
regardless of flags: jobs never scored (viability IS NULL) and jobs flagged
needs_rescored (a viability-relevant field — salary/company override — changed since
the last score). --all scores every status, --early-stage narrows to new/reviewing,
and --force re-scores eligible jobs even when their hash is already current.

Usage:
    python3 rescore_viability.py [--config PATH] [--dry-run] [--force]
        [--all | --early-stage | --autoskipped | --status STATUS]
        [--current-viability LEVEL] [--since YYYY-MM-DD | --previous-days N]

Flags:
    --config PATH      Path to TOML config (default: config.toml).
    --dry-run          Print how many jobs would be scored without scoring them.
    --force            Rescore even jobs whose prompt hash already matches current.
    --all              Score all jobs regardless of status (default: active only).
    --early-stage      Score only new/reviewing/deferred jobs (narrower than default).
    --autoskipped      Score only autoskipped jobs (not plain 'skipped'); promote any that
                       no longer score at/below the auto-skip threshold back to 'new'. Meant
                       for after a prompt change — pair with --force if the prompt is
                       unchanged, since otherwise only stale autoskipped jobs are selected.
    --status STATUS    Score only jobs with exactly this status (e.g. skipped). Unlike the
                       default filter, no NULL/needs_rescored escape — you get exactly that
                       status. Pair with --force to reach non-stale jobs too.
    --current-viability LEVEL
                       Score only jobs whose CURRENT stored score is LEVEL (high/medium/low).
                       Composes with any status filter — e.g. --status skipped
                       --current-viability high --force to revisit skipped-but-strong roles.
    --since DATE       Only jobs first ingested on DATE (UTC, YYYY-MM-DD) or later.
    --previous-days N  Only jobs first ingested within the trailing N days.

(--all/--early-stage/--autoskipped/--status are mutually exclusive, as are
--since/--previous-days.)
"""

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import anthropic

import inert
import osdeps
from config import (DEFAULTS_SHIPPED, ConfigError, load_config,
                    materialize_pinned_paths)
from ai_config import (UnpricedModelError, base_model_id, describe_model_change,
                       describe_pricing_overrides,
                       override_coverage_warnings,
                       format_token_summary, require_priced_models,
                       resolve_ai_settings, resolve_effort, resolve_geo_effort,
                       resolve_geo_model, warn_effort_ignored)
from spend import ensure_spend_ledger, record_usage
from ingest import (adopt_legacy, append_history, backfill_description_truncated,
                    ensure_job_search_state)
from runlock import acquire_run_lock, release_write_lock
from viability import (
    REJECT_DENYABLE_STATUSES, _job_locations, _work_arrangement, assess_location_fit,
    build_reject_domain_set, build_reject_set, clamp_viability_for_geo, description_is_truncated,
    geo_note, manual_geo_verdict, reject_verdict, score_job, scoring_hash_for_config,
)

# Numeric ranking of ratings. Used two ways: to compare a score against the auto-skip
# threshold, and to decide whether a re-evaluated duplicate scored *strictly better*
# than both its prior score and its canonical (the promotion logic below).
VIABILITY_RANK: dict[str, int] = {"low": 0, "medium": 1, "high": 2}


def fetch_available_models(client: anthropic.Anthropic) -> "list | None":
    """Fetch the API's model list as a startup connectivity probe.

    Returns the models on success; None when the API is unreachable — a connection or
    timeout error (APITimeoutError subclasses APIConnectionError), i.e. the network is
    down; or [] for any other failure (reachable but the list couldn't be read, e.g. a
    transient 5xx or auth issue — non-fatal, scoring should still be attempted).

    Isolating this lets rescore abort the whole batch fast on a total outage — the case
    ingest now hands off to us via `ingest && rescore`, since it exits 0 after logging its
    own connection errors — instead of grinding every selected job through the SDK's
    per-call retry/backoff only to fail each one. It's also the fast exit for a standalone
    rescore run while the network is down.
    """
    try:
        return list(client.models.list())
    except anthropic.APIConnectionError:
        return None
    except Exception:
        return []


def check_model_currency(all_models: list, configured_model: str) -> None:
    """Warn if the configured model is unavailable or a newer sibling exists, given the
    already-fetched model list (see fetch_available_models — one call serves both the
    connectivity probe and this check).

    Non-fatal: any failure in the check is silently ignored so scoring can proceed.
    """
    try:
        model_ids  = {m.id for m in all_models}

        # The models API returns dated IDs (e.g. claude-haiku-4-5-20251001) but not undated
        # aliases (e.g. claude-haiku-4-5). Treat a configured model as available if it matches
        # exactly OR an available ID is a dated *snapshot* of it. Matching on a bare prefix
        # instead (the previous rule) silently swallowed point releases: claude-sonnet-5-5
        # starts with "claude-sonnet-5-", so a config on claude-sonnet-5 was read as an alias
        # for its own successor and the "newer model" notice below never fired — the exact case
        # this function exists to catch. base_model_id's 8-digit-date rule is the discriminator.
        def matches_available(name: str) -> bool:
            return any(
                mid == name or base_model_id(mid) == name
                for mid in model_ids
            )

        if not matches_available(configured_model):
            print(
                f"WARNING: configured model '{configured_model}' is not available "
                f"(it may have been retired). Update [viability] model in config.toml.",
                file=sys.stderr,
            )
            return

        # Derive the family prefix — everything before the first digit-led segment.
        # e.g. "claude-haiku-4-5" → "claude-haiku-"
        parts = configured_model.split("-")
        family_parts: list[str] = []
        for part in parts:
            if part and part[0].isdigit():
                break
            family_parts.append(part)
        family_prefix = "-".join(family_parts) + "-"

        family_models = sorted(
            [m for m in all_models if m.id.startswith(family_prefix)],
            key=lambda m: m.created_at,
            reverse=True,
        )

        if family_models:
            newest          = family_models[0].id
            newest_base     = base_model_id(newest)
            configured_base = base_model_id(configured_model)
            pinned = configured_model != configured_base   # config names a dated build

            # Same base model on both sides ⇒ nothing to report, for either kind of config.
            # On the undated alias you already track the newest build automatically. On a pinned
            # build you chose this one over whatever came after: a pin can only ever target a
            # build that already exists, so the act of pinning IS the statement "I know there are
            # later builds of this model and I want this one." Nagging about them is noise.
            if newest_base == configured_base:
                return

            # A different base model in the family is genuinely new information — not "a newer
            # build of your thing" but "the family has moved on past your pin", which may well
            # be past whatever you pinned to avoid. Reported by base id, never the dated build
            # the API hands back: that form isn't what you'd write in config.toml, so printing
            # it only invites pinning a snapshot you didn't mean to pin.
            if pinned:
                print(
                    f"Note: you are pinned to '{configured_model}', but '{newest_base}' is "
                    f"available, with builds past your pin. Worth re-checking if you pinned to "
                    f"avoid a specific regression."
                )
            else:
                print(
                    f"Note: a newer model is available in this family: "
                    f"'{newest_base}' (you are using '{configured_model}'). "
                    f"Consider updating [viability] model in config.toml."
                )
            # Price and thinking-regime deltas, so the note is actionable rather than just
            # "something newer exists". Kept advisory: switching is free in re-scoring terms
            # (the model isn't hashed) but silently mixes two models' ratings in one table.
            for line in describe_model_change(configured_model, newest):
                print(f"      {line}")
    except Exception:
        pass  # Non-fatal — don't interrupt scoring if the check fails.


def open_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    # WAL mode lets the Flask app read/write concurrently without blocking.
    # busy_timeout retries on lock contention instead of raising immediately.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    # Defensive idempotent migrations: ingest.py owns the schema, but this script can be
    # run standalone against a DB ingest hasn't touched yet, so ensure every column we
    # read/write exists. Each ALTER is a no-op once the column is present.
    cols = [row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()]
    if "viability" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN viability TEXT")
        conn.commit()
    if "viability_reason" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN viability_reason TEXT")
        conn.commit()
    if "viability_prompt_hash" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN viability_prompt_hash TEXT")
        conn.commit()
    if "viability_factors" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN viability_factors TEXT")
        conn.commit()
    if "salary_min_actual" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN salary_min_actual INTEGER")
        conn.commit()
    if "salary_max_actual" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN salary_max_actual INTEGER")
        conn.commit()
    if "needs_rescored" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN needs_rescored INTEGER NOT NULL DEFAULT 0")
        conn.commit()
    if "job_description_formatted" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN job_description_formatted TEXT")
        conn.commit()
    if "description_hash" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN description_hash TEXT")
        conn.commit()
    if "description_actual" not in cols:
        # Manual paste-in description override (see viability.effective_description) — the scorer
        # reads it via build_score_message, and it clears the truncation exemption below.
        conn.execute("ALTER TABLE jobs ADD COLUMN description_actual TEXT")
        conn.commit()
    if "description_truncated" not in cols:
        # Teaser-only careersite feed description (see ingest.feed_description_truncated) — the
        # auto-skip exemption below reads it. Backfilled from stored raw JSON the one time it's
        # added; whichever of app/ingest/rescore migrates first both adds and populates it.
        conn.execute("ALTER TABLE jobs ADD COLUMN description_truncated INTEGER NOT NULL DEFAULT 0")
        conn.commit()
        backfill_description_truncated(conn)
    # Per-lens state table (create + backfill), shared with app/ingest so it can't drift.
    ensure_job_search_state(conn)
    ensure_spend_ledger(conn)
    return conn


def rescore_change_note(label: str, old: str | None, new: str) -> str | None:
    """One-line 'Rescored' note for the log when a job's score *changed* value, else None.

    Returns None on a first-time score (old is None) or an unchanged re-score, so a tailed
    viability.log surfaces only the records that actually moved.
    """
    if old is None or old == new:
        return None
    return f"  Rescored: {label} : {old} → {new}"


def valid_since_date(value: str) -> str:
    """argparse type for --since: accept a YYYY-MM-DD calendar date, reject anything else.

    Returns the string unchanged (it's compared directly against ``date(first_seen)`` in
    SQL, both plain YYYY-MM-DD) so we validate the shape but don't reformat it.
    """
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        raise argparse.ArgumentTypeError(f"--since expects YYYY-MM-DD, got {value!r}")
    return value


def positive_int(value: str) -> int:
    """argparse type for --previous-days: a whole number of days >= 1."""
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected an integer, got {value!r}")
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1, got {n}")
    return n


# The full job-status vocabulary, mirrored from app.STATUSES. Duplicated rather than
# imported so this script stays standalone (importing app spins up a Flask app); statuses
# are stable, and validating --status against a fixed set turns a typo into a clear error
# instead of a silent zero-row run.
VALID_STATUSES = (
    "new", "skipped", "autoskipped", "bulkskipped", "reviewing", "deferred",
    "applied", "rejected", "ghosted", "interviewing", "offered",
    "withdrawn", "closed",
)
# Statuses a DEFAULT (no-flag) run leaves alone — the three skip statuses plus the five
# terminal ones. Named rather than inlined in build_selection because the settings page has to
# quote the same figure back to the user before a prompt edit ("N jobs will be re-scored"), and
# a dialog that promised a number the batch run disagreed with would be worse than no dialog.
# One tuple, two readers; `build_selection` interpolates it below.
DEFAULT_RUN_EXCLUDED_STATUSES = (
    "skipped", "autoskipped", "bulkskipped", "rejected", "withdrawn", "ghosted", "closed",
)

# The stored viability tiers (NULL = unscored, which staleness already always selects, so
# it isn't offered here). Used to validate --current-viability.
VALID_VIABILITIES = ("high", "medium", "low")


def valid_status(value: str) -> str:
    """argparse type for --status: one exact job status from VALID_STATUSES."""
    v = value.strip().lower()
    if v not in VALID_STATUSES:
        raise argparse.ArgumentTypeError(
            f"unknown status {value!r}; choose one of: {', '.join(VALID_STATUSES)}")
    return v


def valid_viability(value: str) -> str:
    """argparse type for --current-viability: one stored viability tier (high/medium/low)."""
    v = value.strip().lower()
    if v not in VALID_VIABILITIES:
        raise argparse.ArgumentTypeError(
            f"unknown viability {value!r}; choose one of: {', '.join(VALID_VIABILITIES)}")
    return v


def should_unskip(rating: str, auto_skip_threshold: int) -> bool:
    """True when a rescored autoskipped job now scores strictly ABOVE the auto-skip
    threshold and should be surfaced back to 'new'. Drives --autoskipped re-evaluation:
    after a prompt change, a job the old prompt auto-skipped may now clear the bar."""
    return VIABILITY_RANK.get(rating, -1) > auto_skip_threshold


def should_autoskip(*, auto_skip: bool, status: str, rating: str,
                    auto_skip_threshold: int, truncated: bool) -> bool:
    """Whether a freshly-scored new/reviewing job should be auto-skipped for scoring at/below
    the threshold.

    Returns False when the description is truncated (a careersite teaser — see
    ingest.feed_description_truncated): a possibly-good role must not be silently buried on
    half a posting, so it stays surfaced for manual review even at a low score. Pure and
    caller-agnostic so the whole decision (incl. the truncation exemption) is unit-testable;
    the batch loop reports the exempted case separately."""
    if not auto_skip or status not in ("new", "reviewing"):
        return False
    if truncated:
        return False
    return VIABILITY_RANK.get(rating, -1) <= auto_skip_threshold


def canonical_promotion_applies(
    *,
    new_rating: str,
    prev_rating: str | None,
    canon_rating: str | None,
    canon_hash: str | None,
    current_hash: str,
) -> bool:
    """Whether a skipped/autoskipped duplicate should be reconsidered because it now
    out-scores its canonical.

    Requires the canonical's stored score to be CURRENT (its prompt hash matches this
    run's). A stale canonical score is an unfair, apples-to-oranges yardstick — e.g. the
    canonical was last scored under an older prompt, so a fresh duplicate score will often
    look 'better' purely because of the prompt change, not real merit, and the duplicate
    gets spuriously surfaced. When the canonical is stale we hold off; it'll be re-scored on
    its own eventually, and the comparison can happen then against like-for-like scores.

    Beyond currency, promotion needs the new score to beat BOTH the canonical's and the
    duplicate's own prior score (a strict improvement over the status quo).
    """
    if not canon_hash or canon_hash != current_hash:
        return False
    new_rank   = VIABILITY_RANK.get(new_rating, -1)
    prev_rank  = VIABILITY_RANK.get(prev_rating or "", -1)
    canon_rank = VIABILITY_RANK.get(canon_rating or "", -1)
    return new_rank > canon_rank and new_rank > prev_rank


def reconcile_autoskipped(conn, current_hash: str, auto_skip_threshold: int,
                          *, dry_run: bool = False,
                          search_id: str) -> "list[tuple[str, str]]":
    """One-off repair: flip any 'autoskipped' job whose CURRENT-version score is already above
    the auto-skip threshold back to 'new'.

    Fixes jobs left buried by the pre-fix behaviour — an autoskipped job that rescored above the
    threshold used to stay autoskipped outside --autoskipped mode. Only jobs whose stored score is
    current (``viability_prompt_hash == current_hash``) are touched, so we act on trustworthy
    scores and never resurrect a job off a stale one (a stale autoskipped job is re-scored by the
    normal loop, which now handles the transition itself). Pure DB work — no AI call — so it's
    cheap and unit-testable. Writes a status-history entry per job and commits unless ``dry_run``.
    Returns the list of (job_id, viability) it reset (or would reset, under dry_run)."""
    unskip = [r for r in ("low", "medium", "high") if should_unskip(r, auto_skip_threshold)]
    if not unskip:
        return []
    placeholders = ",".join("?" * len(unskip))
    # Per-lens: reconcile the state rows of one search (status/viability live on job_search_state).
    rows = conn.execute(
        f"SELECT jobs.job_id AS job_id, jss.viability AS viability FROM jobs "
        f"JOIN job_search_state jss ON jss.job_id = jobs.job_id AND jss.search_id = ? "
        f"WHERE jss.status = 'autoskipped' AND jss.viability_prompt_hash = ? "
        f"AND jss.viability IN ({placeholders})",
        [search_id, current_hash, *unskip],
    ).fetchall()
    result = [(r["job_id"], r["viability"]) for r in rows]
    if dry_run or not result:
        return result
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for job_id, rating in result:
        conn.execute("UPDATE job_search_state SET status = 'new' WHERE job_id = ? AND search_id = ?",
                     (job_id, search_id))
        append_history(conn, job_id, {
            "ts": ts, "event": "status", "from": "autoskipped", "to": "new",
            "note": f"reconciled: current score above auto-skip threshold (viability: {rating})",
        }, search_id)
    conn.commit()
    return result


def build_selection(
    *,
    current_hash: str,
    force: bool = False,
    all_statuses: bool = False,
    early_stage: bool = False,
    autoskipped: bool = False,
    status: str | None = None,
    current_viability: str | None = None,
    since: str | None = None,
    previous_days: int | None = None,
    reject_companies: "frozenset[str] | None" = None,
    reject_domains: "frozenset[str] | None" = None,
    job_ids: "tuple[str, ...] | None" = None,
) -> tuple[str, list]:
    """Build the (WHERE clause, params) selecting which jobs to (re)score this run.

    Pure and free of DB/argparse so the whole filter matrix is unit-testable. Conditions
    are AND-ed across independent axes:

      * staleness (skipped when ``force``): only stale / never-scored / needs_rescored jobs.
      * status: the default is the active set (with NULL-viability / needs_rescored escapes
        so a corrected inactive job still gets looked at); ``all_statuses`` drops the status
        filter entirely; ``early_stage`` limits to new/reviewing/deferred; ``autoskipped``
        limits to the autoskipped set (for post-prompt-change re-evaluation); ``status``
        limits to one exact status (e.g. 'skipped'). These are mutually exclusive (enforced
        at the argparse layer). Like ``autoskipped``, an explicit ``status`` gets NO
        NULL/needs_rescored escape — you asked for exactly that status, so that's all you get.
      * current stored viability (optional): ``current_viability`` limits to jobs whose
        EXISTING score is that tier (high/medium/low) — e.g. pair status='skipped' with
        current_viability='high' to revisit skipped-but-strong roles. It filters on the score
        as it stands *before* this run; the run may then change it.
      * ingest-date window (optional): ``since`` is a 'YYYY-MM-DD' lower bound compared to
        ``date(first_seen)``; ``previous_days`` is a rolling N*24h window ending now. Also
        mutually exclusive with each other.
      * job ids (optional): ``job_ids`` limits everything above to exactly these jobs. It is
        what the app passes when an edit to a job makes its score stale, so the run that follows
        the edit scores the edited jobs with every rule a scheduled run applies (auto-skip,
        un-skip, promotion, the reject-lists) and nothing else.

    Note on staleness vs. an explicit selection: unless ``force`` is set, the staleness gate
    still applies, so ``status``/``current_viability`` select only the *stale* subset of the
    matching jobs. To rescore every match regardless of hash, add ``force``.
    """
    conditions: list[str] = []
    params: list = []

    # Status/viability/staleness live per-lens on job_search_state (aliased `jss` by the caller's
    # join); first_seen/company are shared jobs columns (qualified to disambiguate the join).
    if not force:
        conditions.append(
            "(jss.viability IS NULL OR jss.viability_prompt_hash IS NULL "
            "OR jss.viability_prompt_hash != ? OR jss.needs_rescored = 1)"
        )
        params.append(current_hash)

    if all_statuses:
        pass  # No status filter.
    elif early_stage:
        conditions.append("jss.status IN ('new', 'reviewing', 'deferred')")
    elif autoskipped:
        # Only the autoskipped set — never plain 'skipped'. No NULL/needs_rescored escape
        # here: --autoskipped is a deliberate, narrow re-evaluation of exactly that status.
        conditions.append("jss.status = 'autoskipped'")
    elif status is not None:
        # Exactly this status, parameterized. Like --autoskipped, no NULL/needs_rescored
        # escape: an explicit --status is a deliberate, narrow selection of one status.
        conditions.append("jss.status = ?")
        params.append(status)
    else:
        # 'bulkskipped' sits with the other two skip statuses here, and that placement is the
        # whole economic point of the catch-up feature: a scheduled run must not pay to re-score a
        # few hundred postings the user explicitly buried unread. (The NULL/needs_rescored escape
        # still applies to it, exactly as it does to skipped/autoskipped — an unscored row is
        # cheap, and leaving it unscored would make the pile unmineable by viability later.)
        excluded = ", ".join(f"'{s}'" for s in DEFAULT_RUN_EXCLUDED_STATUSES)
        conditions.append(
            f"(jss.status NOT IN ({excluded})"
            f" OR jss.viability IS NULL OR jss.needs_rescored = 1)"
        )

    if current_viability is not None:
        conditions.append("jss.viability = ?")
        params.append(current_viability)

    if since is not None:
        conditions.append("date(jobs.first_seen) >= ?")
        params.append(since)
    elif previous_days is not None:
        conditions.append("jobs.first_seen >= datetime('now', ?)")
        params.append(f"-{int(previous_days)} days")

    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""

    # Reject-list OR (default run only). The reject-lists force the pre-decision jobs of a listed
    # employer OR a listed posting-domain to low/autoskipped without an AI call — but a job already scored under an old config is
    # non-stale, so the staleness gate above would skip it, and adding a company to the list would
    # never take effect on its existing jobs. OR-ing this in pulls such jobs into the run so the
    # in-loop deny check (see main) can autoskip them promptly. Restricted to the plain scheduled
    # run: an explicit narrowing (--all/--early-stage/--autoskipped/--status/--current-viability/
    # date window) is a deliberate, bounded selection we must not silently widen — and each of
    # those already reaches the listed jobs it cares about (autoskipped re-deny via --autoskipped,
    # etc.). The in-loop check (reject_verdict) is authoritative, so each term below only needs to
    # be a superset of the true matches — see the domain term for why that license matters.
    default_mode = not (all_statuses or early_stage or autoskipped or status is not None
                        or current_viability is not None or since is not None
                        or previous_days is not None)
    if (reject_companies or reject_domains) and default_mode:
        deny_terms: list[str] = []
        deny_params: list = []
        if reject_companies:
            placeholders = ", ".join("?" * len(reject_companies))
            deny_terms.append(f"lower(trim(jobs.company)) IN ({placeholders})")
            deny_params.extend(sorted(reject_companies))
        if reject_domains:
            # A deliberately LOOSE substring pre-filter. Host-suffix matching at a label boundary
            # isn't expressible in SQLite's LIKE, and it doesn't need to be: per the note above,
            # each term only has to be a SUPERSET of the true matches because the in-loop
            # reject_verdict is authoritative. So this over-matches (a "notjoin.com" host, or a
            # path segment that spells the host) and the loop prunes those for free. A stray LIKE
            # wildcard in a malformed entry only widens the superset, so it stays safe too.
            for host in sorted(reject_domains):
                deny_terms.append("(lower(COALESCE(jobs.job_url, '')) LIKE ? "
                                  "OR lower(COALESCE(jobs.apply_url, '')) LIKE ?)")
                deny_params.extend([f"%{host}%", f"%{host}%"])
        reject_clause = ("jss.status IN ('new', 'reviewing', 'deferred') "
                         f"AND ({' OR '.join(deny_terms)})")
        base = where[len("WHERE "):] if where else "1"
        where = f"WHERE ({base}) OR ({reject_clause})"
        params.extend(deny_params)
    # Applied LAST and around everything, the reject-list OR included: an OR'd-in term must not
    # reach past an explicit list of jobs and pull in every listed employer's postings.
    if job_ids:
        placeholders = ", ".join("?" * len(job_ids))
        base = where[len("WHERE "):] if where else "1"
        where = f"WHERE ({base}) AND jss.job_id IN ({placeholders})"
        params.extend(job_ids)
    return where, params


def _passthrough_argv(args) -> list[str]:
    """Reconstruct this run's CLI flags (minus --search) to hand to a per-search child process.
    Used by the multi-search fan-out so each search is scored under the same options."""
    out = ["--config", args.config]
    if args.dry_run:            out.append("--dry-run")
    if args.force:              out.append("--force")
    if args.all:               out.append("--all")
    if args.early_stage:       out.append("--early-stage")
    if args.autoskipped:       out.append("--autoskipped")
    if args.status:            out += ["--status", args.status]
    if args.current_viability: out += ["--current-viability", args.current_viability]
    if args.since:             out += ["--since", args.since]
    if args.previous_days is not None: out += ["--previous-days", str(args.previous_days)]
    if args.reconcile_autoskipped:     out.append("--reconcile-autoskipped")
    if args.verbose:           out.append("--verbose")
    for job_id in getattr(args, "job_id", None) or ():
        out += ["--job-id", job_id]
    return out


def jss_join_for(search_id: str) -> str:
    """The join that scopes a selection to one search's state rows."""
    return (f"JOIN job_search_state jss ON jss.job_id = jobs.job_id "
            f"AND jss.search_id = '{search_id}'")


def selection_where(config: dict, **opts) -> tuple[str, list]:
    """The WHERE clause a run with these options scores, for one search's effective config.

    `build_selection` plus the three things it needs from the config (the current scoring
    hash and both reject-lists). Shared by `main` and by the app's "Run rescore now" dialog,
    so the count the dialog quotes before you confirm is computed by the same function the
    run then uses — not a second idea of which jobs a `--force --all` would touch.
    """
    return build_selection(current_hash=scoring_hash_for_config(config),
                           reject_companies=build_reject_set(config),
                           reject_domains=build_reject_domain_set(config), **opts)


def count_selection(conn, config: dict, search_id: str, **opts) -> int:
    where, params = selection_where(config, **opts)
    return conn.execute(f"SELECT COUNT(*) FROM jobs {jss_join_for(search_id)} {where}",
                        params).fetchone()[0]


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Re-score job viability against the current candidate description."
    )
    parser.add_argument(
        "--config", default="config.toml",
        help="Path to TOML config (default: config.toml)",
    )
    parser.add_argument(
        "--search", metavar="SEARCH_ID",
        help="Score only this search ('lens'), by search_id. Default: score EVERY configured "
             "search (each in its own process, under its own [viability] criteria). Use this to "
             "target one search.",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Print count without scoring",
    )
    parser.add_argument(
        "--force", action="store_true",
        help="Rescore all matching jobs regardless of prompt hash",
    )
    # Status-mode filters are mutually exclusive: each replaces the default active-only set.
    status_group = parser.add_mutually_exclusive_group()
    status_group.add_argument(
        "--all", action="store_true",
        help="Score all jobs regardless of status (default: active jobs only)",
    )
    status_group.add_argument(
        "--early-stage", action="store_true",
        help="Score only new/reviewing/deferred jobs (narrower than the default active filter)",
    )
    status_group.add_argument(
        "--autoskipped", action="store_true",
        help="Score only autoskipped jobs (NOT plain 'skipped'); promote any that no longer "
             "score at/below the auto-skip threshold back to 'new'. Use after a prompt change "
             "to recover jobs the old prompt auto-skipped.",
    )
    status_group.add_argument(
        "--status", type=valid_status, metavar="STATUS",
        help="Score only jobs with exactly this status (e.g. skipped). Mutually exclusive "
             "with --all/--early-stage/--autoskipped. Combine with --current-viability and "
             "--force to revisit a targeted set (e.g. skipped-but-high roles).",
    )
    # Filter on the score a job ALREADY has (independent of the status axis above). Not in a
    # mutually-exclusive group — it composes with any status selection.
    parser.add_argument(
        "--current-viability", dest="current_viability",
        type=valid_viability, metavar="LEVEL",
        help="Score only jobs whose CURRENT stored score is this tier (high/medium/low). "
             "Filters on the score before this run; the run may then change it.",
    )
    # Ingest-date window (mutually exclusive): limit to jobs first_seen on/after a date, or
    # within a trailing number of days.
    date_group = parser.add_mutually_exclusive_group()
    date_group.add_argument(
        "--since", type=valid_since_date, metavar="YYYY-MM-DD",
        help="Only jobs first ingested on this date (UTC) or later.",
    )
    date_group.add_argument(
        "--previous-days", dest="previous_days",
        type=positive_int, metavar="N",
        help="Only jobs first ingested within the trailing N days.",
    )
    parser.add_argument(
        "--job-id", dest="job_id", action="append", metavar="ID",
        help="Only this job (repeat for several). The app passes these after an edit makes a "
             "job's score stale, so it is re-scored at once instead of waiting for a scheduled "
             "run. Combines with the other filters; on its own it scores only the stale ones.",
    )
    parser.add_argument(
        "--verbose", action="store_true",
        help="Print one line per job regardless of whether stdout is a TTY",
    )
    parser.add_argument(
        "--reconcile-autoskipped", action="store_true",
        help="One-off: reset to 'new' any autoskipped job whose CURRENT score is already above "
             "the auto-skip threshold (no re-scoring). Honors --dry-run. Ignores all other flags.",
    )
    args = parser.parse_args()

    # Line-buffer stdout so each line is flushed on its newline. When output is
    # redirected to a file (e.g. cron `>> viability.log`), Python block-buffers
    # stdout, which hides the startup banner and per-job progress from a `tail -f`
    # until the buffer fills or the run ends. Mirrors the same fix in ingest.py.
    # And UTF-8, which is a Windows fix: see osdeps.batch_stdio.
    osdeps.batch_stdio()

    config_path = Path(args.config)
    try:
        app_cfg = load_config(config_path)
    except ConfigError as exc:
        sys.exit(str(exc))

    # Refuse to spend before any billed work happens. An unpriced model would score normally and
    # write $0 ledger rows that are indistinguishable from free ones afterwards — and since rows
    # are priced at call time, the real cost can't be reconstructed once the run is over. Checked
    # here on the parent, so a fan-out never starts children that would each die the same way.
    try:
        require_priced_models([(s.id, s.config) for s in app_cfg.searches])
    except UnpricedModelError as exc:
        sys.exit(f"ERROR: {exc}")
    # Write the two paths that name where the data lives into the user's own config if they
    # are only inherited. They ship with defaults like everything else, but absence means
    # "follow config.toml.DEFAULT" — so an upstream edit to either would re-point this install
    # on the next `git pull`, onto a path that almost certainly doesn't exist, where the schema
    # helper would create an empty database. The app would then serve every page and show no
    # jobs while the real data sat elsewhere with nothing pointing at it, and no banner could
    # fire because nothing was edited here. Writing the value it ALREADY resolves to is a
    # behavioural no-op that makes that impossible. Done from the batch entry points because
    # they run on cron and already own a writer lock and a NOTE channel; the web app reports it
    # and offers a button instead of mutating config.toml inside a page load.
    _pinned_written, _pinned_err = materialize_pinned_paths(config_path)
    if _pinned_err:
        print(f"NOTE: could not pin the data paths into your config ({_pinned_err}); they "
              f"still follow {DEFAULTS_SHIPPED}.")
    elif _pinned_written:
        print(f"NOTE: {', '.join('basics.' + k for k in _pinned_written)} "
              f"{'was' if len(_pinned_written) == 1 else 'were'} not set, so "
              f"{'it' if len(_pinned_written) == 1 else 'they'} followed {DEFAULTS_SHIPPED}. "
              f"Written into your config at the current value so a future change to the "
              f"shipped defaults cannot move your data.")

    # Disclose local price overrides on every run. The ledger is the only record of what a lens
    # cost, so "these numbers came from your file, not ours" belongs in the log next to them.
    for line in describe_pricing_overrides():
        print(f"NOTE: local pricing override — {line}")
    for line in override_coverage_warnings():
        print(f"WARNING: {line}", file=sys.stderr)

    # Multi-search fan-out: with no explicit --search on a Path-B config, score EVERY configured
    # search — each in its own child process. The writer lock is process-scoped (fcntl.flock,
    # non-reentrant across fds), so it can't be re-acquired in one process; a child per search
    # serializes cleanly through the lock and keeps the intricate single-search scoring path below
    # untouched. --search (set on the children) takes the single-search path directly.
    if not args.search and app_cfg.is_multi_search:
        rc = 0
        for s in app_cfg.searches:
            print(f"\n=== Search: {s.name} ({s.id}) ===", flush=True)
            child = [sys.executable, os.path.abspath(__file__), "--search", s.id,
                     *_passthrough_argv(args)]
            rc = subprocess.run(child).returncode or rc
        sys.exit(rc)

    # Score one search ("lens"): --search selects it by id, else the single/default search. Each
    # search carries its own [viability] config.
    if args.search:
        search_obj = app_cfg.get_search(args.search)
        if search_obj is None:
            sys.exit(f"Unknown search {args.search!r}. Configured: "
                     f"{', '.join(s.id for s in app_cfg.searches)}")
    else:
        search_obj = app_cfg.default_search()
    config = search_obj.config

    viability_cfg = config.get("viability", {})
    if not viability_cfg.get("enabled", False):
        print("Viability scoring is disabled (set [viability] enabled = true to enable).")
        sys.exit(0)

    viability_prompt = viability_cfg.get("prompt", "").strip()
    if not viability_prompt:
        sys.exit(
            "No viability prompt configured. "
            'Add a [viability] prompt = """...""" section to config.toml.'
        )

    # Optional geographic-preferences prompt. When set, each job gets a focused location
    # sub-call (assess_location_fit) whose verdict is fed to the main scorer in place of the
    # raw location list. Empty → geography stays inline in the main message (legacy path).
    location_prompt = viability_cfg.get("location_prompt", "").strip()
    # Whether the location sub-call reads the job description (catches state-restricted remote
    # etc.). On by default; off dedups the sub-call hard by location set (cheaper) at the cost
    # of that coverage. Folded into the hash so flipping it re-scores.
    geo_uses_description = bool(viability_cfg.get("location_use_description", True))
    # Model for the location sub-call. Cheap [ai] model when it's a plain location match, but
    # escalated to the viability model when it also reads the description (haiku false-POORs
    # remote jobs on noisy prose — see resolve_geo_model); [viability] location_model overrides.
    geo_model = resolve_geo_model(config, geo_uses_description)

    # api_key/model resolve from [viability] -> [ai] -> ANTHROPIC_API_KEY env.
    api_key, model = resolve_ai_settings(config, "viability")
    if not api_key:
        sys.exit(
            "No Anthropic API key found. Set api_key under [ai] (or [viability]) in "
            "config.toml, or the ANTHROPIC_API_KEY environment variable."
        )

    # Thinking effort for the scorer and geo sub-call, resolved like the models (applied only on
    # reasoning models — see viability._thinking_call_config). Warn once if an explicit effort is
    # being thrown away because the resolved model doesn't support adaptive thinking.
    effort,     effort_explicit     = resolve_effort(config, "viability")
    geo_effort, geo_effort_explicit = resolve_geo_effort(config, geo_uses_description)
    warn_effort_ignored("viability", model, effort, effort_explicit)
    warn_effort_ignored("location sub-call", geo_model, geo_effort, geo_effort_explicit)

    # Settings gated off by another setting. Scoped to the search this process is handling
    # (the multi-search run forks one child per search), plus the shared tier — so each
    # child's log reports exactly the config it is about to use. See lib/inert.py.
    for path, entry in sorted({
            **inert.shared_settings(config, app_cfg.raw_canonical),
            **inert.search_settings(config, search_obj.own or {})}.items()):
        if entry.declared:   # dormant shipped values belong on the settings page, not here
            print(f"NOTE: {inert.describe('', path, entry)}", file=sys.stderr)

    auto_skip          = viability_cfg.get("auto_skip", False)
    auto_skip_conf_raw = viability_cfg.get("auto_skip_confidence", "low").lower().strip()
    if auto_skip_conf_raw not in VIABILITY_RANK:
        sys.exit(
            f"Invalid auto_skip_confidence {auto_skip_conf_raw!r}. "
            "Must be 'low' or 'medium'."
        )
    auto_skip_threshold = VIABILITY_RANK[auto_skip_conf_raw]
    # Employers the candidate will never work for, and posting domains they no longer trust:
    # either one's pre-decision jobs are forced to low/autoskipped WITHOUT an AI call (a hard human
    # decision, not a judgment call — see the in-loop deny check).
    reject_set = build_reject_set(config)
    domain_set = build_reject_domain_set(config)
    if reject_set:
        print(f"Company reject-list: {len(reject_set)} employer(s) will be auto-skipped without scoring.")
    if domain_set:
        print(f"Domain reject-list: {len(domain_set)} domain(s) will be auto-skipped without scoring.")
    db_path = config["db_path"]

    # The current scoring hash — centralized so the batch rescore, the on-demand single-job
    # rescore, and the web-UI staleness check all derive it identically (location_prompt, the
    # description toggle, and the effective scorer/geo effort are folded in; the model is not).
    current_hash = scoring_hash_for_config(config)
    # Score/read/write this search's per-lens state rows; the join sources status/viability/
    # overrides from them, and the jss columns come FIRST in the SELECT so they shadow the
    # dormant jobs.* of the same name.
    search_id = search_obj.id
    jss_join = jss_join_for(search_id)
    jss_cols = (
        "jss.status AS status, jss.applied_at AS applied_at, jss.viability AS viability, "
        "jss.viability_reason AS viability_reason, jss.viability_factors AS viability_factors, "
        "jss.viability_prompt_hash AS viability_prompt_hash, jss.needs_rescored AS needs_rescored, "
        "jss.salary_min_actual AS salary_min_actual, jss.salary_max_actual AS salary_max_actual, "
        "jss.salary_currency_actual AS salary_currency_actual, jss.geo_fit_actual AS geo_fit_actual"
    )
    conn = open_db(db_path)
    # One-time pre-split→per-file transition: fold leftover __default__ state into
    # the search that declared adopts_legacy. Unconditional now — it used to be
    # gated on is_multi_search, which meant "this is the multi-FILE shape"; now that
    # every search lives in its own file, a SINGLE-lens install migrating from the
    # old shape has exactly the same legacy rows to re-tag. Gated + idempotent on a
    # read, so it is a no-op on an install that never had any.
    if not args.dry_run:
        adopt_legacy(conn, app_cfg.adopter.id if app_cfg.adopter else None)

    # One-off reconciliation: flip autoskipped jobs whose CURRENT-version score is already above
    # the auto-skip threshold back to 'new', without re-scoring. Runs standalone (ignores the
    # selection flags) and exits. Takes the writer lock for the actual write so it can't collide
    # with a concurrent ingest/rescore; a dry-run only reads, so it needs no lock.
    if args.reconcile_autoskipped:
        if not args.dry_run:
            _lock = acquire_run_lock(db_path, label="reconcile")  # noqa: F841 (held for lifetime)
        matches = reconcile_autoskipped(conn, current_hash, auto_skip_threshold,
                                        dry_run=args.dry_run, search_id=search_id)
        conn.close()
        verb = "Would reset" if args.dry_run else "Reset"
        print(f"{verb} {len(matches)} autoskipped job(s) with a current above-threshold score to 'new'.")
        for job_id, rating in matches:
            print(f"  {job_id}: {rating} → new")
        return

    # Build the selection WHERE clause (see build_selection for the full filter matrix).
    where, params = selection_where(
        config,
        force=args.force,
        all_statuses=args.all,
        early_stage=args.early_stage,
        autoskipped=args.autoskipped,
        status=args.status,
        current_viability=args.current_viability,
        since=args.since,
        previous_days=args.previous_days,
        job_ids=tuple(args.job_id) if args.job_id else None,
    )

    count = conn.execute(f"SELECT COUNT(*) FROM jobs {jss_join} {where}", params).fetchone()[0]
    start_time = datetime.now(timezone.utc)
    print(f"Starting viability scoring at {start_time.strftime('%Y-%m-%d %H:%M:%S %Z')}")

    if args.dry_run:
        print(f"Would score {count} job(s) (run without --dry-run to proceed).")
        conn.close()
        return

    if count == 0:
        print("No jobs need scoring.")
        conn.close()
        return

    # We have real scoring work to do, so claim the shared writer lock now (after the
    # dry-run and count==0 early returns, which write nothing). This makes us mutually
    # exclusive with ingest and with any other rescore: if one is already running we
    # skip rather than (a) crash on the write lock waiting out an ingest's long
    # transaction, or (b) duplicate-score the same needs_rescored jobs as a sibling
    # rescore and waste tokens. Held until the process exits.
    _run_lock = acquire_run_lock(db_path, label="rescore")  # noqa: F841 (held for lifetime)

    print(f"Scoring {count} job(s) with model {model}...")

    client      = anthropic.Anthropic(api_key=api_key)
    # Preflight the API before any per-job work: the model-list call doubles as a
    # connectivity probe. On a total outage (network down at cron time) abort the batch with
    # one clean line rather than sending every selected job through the SDK's retry/backoff
    # only to fail each. sys.exit releases the writer lock (held until process exit) on the
    # way out. A non-connectivity failure returns [] and scoring proceeds as before.
    available_models = fetch_available_models(client)
    if available_models is None:
        conn.close()
        sys.exit("ERROR: the Anthropic API is unreachable (network down?); skipping this run.")
    check_model_currency(available_models, model)
    rows        = conn.execute(f"SELECT {jss_cols}, jobs.* FROM jobs {jss_join} {where}", params).fetchall()
    scored       = 0
    failed       = 0
    auto_skipped = 0
    rejected     = 0   # jobs forced low/autoskipped by the company reject-list (no AI call)
    promoted     = 0   # autoskipped jobs surfaced back to 'new' by --autoskipped re-evaluation
    trunc_exempt = 0   # at/below-threshold jobs left surfaced because their feed desc is truncated
    tally: dict[str, int] = {"high": 0, "medium": 0, "low": 0}
    tok_input   = 0
    tok_output  = 0
    tok_write   = 0
    tok_read    = 0
    # Location sub-call tokens are tracked separately: it may run on a different (cheaper)
    # model than the main scorer, so its cost must be priced against geo_model, not model.
    geo_input   = 0
    geo_output  = 0
    geo_write   = 0
    geo_read    = 0
    # Cache geo verdicts within a run keyed on (locations, work arrangement): many jobs
    # share a location set (single-city employers, fully-remote roles), so this avoids
    # paying for an identical sub-call repeatedly. location_prompt is constant per run.
    geo_cache: dict[tuple, tuple[str | None, str | None]] = {}
    interactive = not args.verbose and sys.stdout.isatty()

    # Score each selected job, then for each success: persist the rating, record a
    # history entry, apply auto-skip / canonical-promotion side-effects, and tally
    # tokens. One commit per job so a mid-run interruption keeps completed work.
    for i, row in enumerate(rows, 1):
        title   = (row["title"]   or "(no title)").strip()
        company = (row["company"] or "(unknown company)").strip()
        label   = f"{title} at {company}"

        if args.verbose:
            print(f"  [{i}/{count}] {label}", end=" ", flush=True)
        elif interactive:
            # \r returns to start of line; \033[K erases to end of line.
            print(f"\r\033[K  [{i}/{count}] Scoring: {label}", end="", flush=True)

        # Reject-lists (employer, or posting domain): a listed job in a pre-decision (or
        # already-autoskipped) status is a hard human "never" — force it to low/autoskipped WITHOUT
        # an AI call. Runs before any scoring so no tokens are spent, and before the geo sub-call so
        # it short-circuits that too. Statuses you've acted on (applied/interviewing/…) aren't in
        # REJECT_DENYABLE_STATUSES, so they fall through to a normal score (your decision stands).
        # In --autoskipped mode this re-denies a still-listed match for free instead of paying to
        # re-score it and possibly promoting it back. Un-listing simply stops this from firing; run
        # --autoskipped afterward to give those jobs a real score.
        current_status = row["status"]
        verdict = (reject_verdict(dict(row), reject_set, domain_set)
                   if current_status in REJECT_DENYABLE_STATUSES else None)
        if verdict:
            reason, deny_note = verdict
            rating = "low"
            old_rating = row["viability"]
            ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            # No AI call here, so there's no factor breakdown — NULL it so a job newly caught by
            # the reject-list doesn't keep a stale breakdown from an earlier real score.
            conn.execute(
                "UPDATE job_search_state SET viability = ?, viability_reason = ?, "
                "viability_factors = NULL, viability_prompt_hash = ?, needs_rescored = 0 "
                "WHERE job_id = ? AND search_id = ?",
                (rating, reason, current_hash, row["job_id"], search_id),
            )
            # Mirror the scored-path history: first-ever verdict vs. a genuine change only.
            if old_rating is None:
                append_history(conn, row["job_id"], {
                    "ts": ts, "event": "viability", "rating": rating, "reason": reason,
                }, search_id)
            elif old_rating != rating:
                append_history(conn, row["job_id"], {
                    "ts": ts, "event": "rescore", "from": old_rating, "to": rating, "reason": reason,
                }, search_id)
            if current_status != "autoskipped":
                conn.execute("UPDATE job_search_state SET status = 'autoskipped' "
                             "WHERE job_id = ? AND search_id = ?", (row["job_id"], search_id))
                append_history(conn, row["job_id"], {
                    "ts": ts, "event": "status", "from": current_status, "to": "autoskipped",
                    "note": deny_note,
                }, search_id)
            rejected += 1
            note = f"  Reject-listed: {label} → autoskipped (low)"
            if args.verbose:
                print(note.strip())
            else:
                print(f"\r\033[K{note}" if interactive else note, flush=True)
            conn.commit()
            continue

        job = dict(row)
        # A manual geographic verdict short-circuits the billed sub-call: an ACCEPTABLE override
        # ("I'd work here") wins over everything and — being ACCEPTABLE, not POOR — never trips
        # the clamp below; failing that, either manual POOR flag is a deterministic POOR verdict
        # (the two geo dead ends the feed/sub-call can't catch: "Remote OK" + an implicit state
        # list, and a feed location that names the wrong city) which does force the score low.
        # fit is None only when none applies — the signal to run the AI sub-call. manual_geo_poor
        # is the flag that fired, so the clamp can attribute the score to it. See the helper.
        fit, gnote, manual_geo_poor = manual_geo_verdict(job)
        # Focused geographic pre-assessment (only when a location_prompt is configured and no
        # manual verdict applied). Its verdict replaces the raw location list in the scorer
        # message; on failure geo_note is None and the scorer falls back to the raw list.
        if fit is None and location_prompt:
            # Key includes the description only when the sub-call reads it: then two jobs
            # sharing a location set but differing in prose (one state-restricts remote, one
            # doesn't) must NOT share a verdict (identical fuzzy-group reposts still dedup).
            # With the toggle off the verdict doesn't depend on prose, so key by location set
            # alone — the hard dedup that keeps it cheap.
            geo_key = (tuple(_job_locations(job)), _work_arrangement(job),
                       (job.get("job_description") or "") if geo_uses_description else "")
            if geo_key in geo_cache:
                fit, match = geo_cache[geo_key]
            else:
                release_write_lock(conn)   # nothing pending today; cheap insurance before a network call
                fit, match, gusage = assess_location_fit(
                    client, location_prompt, job, model=geo_model,
                    include_description=geo_uses_description, effort=geo_effort)
                geo_cache[geo_key] = (fit, match)
                # Ledger the real call only — a geo_cache hit above cost nothing. Attributed to
                # the job that triggered it; jobs reusing the cached verdict carry no geo cost.
                record_usage(conn, feature="location", model=geo_model, usage=gusage,
                             search_id=search_id, job_id=row["job_id"])
                if gusage is not None:
                    geo_input  += getattr(gusage, "input_tokens",                0) or 0
                    geo_output += getattr(gusage, "output_tokens",               0) or 0
                    geo_write  += getattr(gusage, "cache_creation_input_tokens", 0) or 0
                    geo_read   += getattr(gusage, "cache_read_input_tokens",     0) or 0
            gnote = geo_note(fit, match)

        # The location sub-call's ledger row above opened a write transaction; without this it
        # stayed open (holding the database's ONE write lock) through the whole scoring call,
        # which is how a status change in the web app answered "Database busy" mid-run.
        release_write_lock(conn)
        rating, reason, factors, usage = score_job(client, viability_prompt, job, model=model,
                                                    geo_note=gnote, effort=effort,
                                                    job_boards=app_cfg.aggregator_names)
        # A POOR geographic fit is disqualifying; clamp the (billed) score down to low rather
        # than trust the main model, which discounts the pre-assessed verdict (see the helper).
        # The clamp only rewrites rating/reason; the self-reported factors are left as the model
        # returned them (its location factor already reflects the POOR verdict it was handed).
        rating, reason = clamp_viability_for_geo(fit, rating, reason, manual=manual_geo_poor)

        # Tally + ledger the scoring call whether or not it produced a usable rating: a reply we
        # couldn't parse was still billed (score_job returns its usage on that path), so counting
        # only successes undercounted real spend in both the log summary and the ledger.
        record_usage(conn, feature="viability", model=model, usage=usage,
                     search_id=search_id, job_id=row["job_id"])
        if usage is not None:
            tok_input  += getattr(usage, "input_tokens",                0) or 0
            tok_output += getattr(usage, "output_tokens",               0) or 0
            tok_write  += getattr(usage, "cache_creation_input_tokens", 0) or 0
            tok_read   += getattr(usage, "cache_read_input_tokens",     0) or 0

        if rating is None:
            if args.verbose:
                print("FAILED")
            failed += 1
            # Commit so the failed call's ledger rows (geo + scoring) survive even if this is the
            # last job — the success path commits below, but this branch previously wrote nothing.
            conn.commit()
        else:
            tally[rating] = tally.get(rating, 0) + 1
            did_autoskip = False
            did_promote  = False
            did_trunc_exempt = False
            conn.execute(
                "UPDATE job_search_state SET viability = ?, viability_reason = ?, "
                "viability_factors = ?, viability_prompt_hash = ?, needs_rescored = 0 "
                "WHERE job_id = ? AND search_id = ?",
                (rating, reason, json.dumps(factors) if factors else None,
                 current_hash, row["job_id"], search_id),
            )
            old_rating   = row["viability"]
            current_status = row["status"]
            ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if old_rating is None:
                append_history(conn, row["job_id"], {
                    "ts": ts, "event": "viability", "rating": rating, "reason": reason,
                }, search_id)
            elif old_rating != rating:
                append_history(conn, row["job_id"], {
                    "ts": ts, "event": "rescore", "from": old_rating, "to": rating, "reason": reason,
                }, search_id)
            # Note score changes in the log so a tail can spot records that moved. In
            # verbose mode the transition is shown on the per-job line below instead; in
            # interactive mode, clear the transient progress line first so it persists.
            change_note = rescore_change_note(label, old_rating, rating)
            if change_note and not args.verbose:
                print(f"\r\033[K{change_note}" if interactive else change_note, flush=True)

            # Autoskipped re-evaluation: an autoskipped job that now scores strictly above the
            # auto-skip threshold is surfaced back to 'new' for a fresh look; ones still at/below
            # stay autoskipped. This fires on EVERY rescore of an autoskipped job (not only in
            # --autoskipped mode) — otherwise a job whose score recovered stays buried forever,
            # since autoskipped jobs aren't otherwise re-scored. Being first in the chain and
            # claiming ALL autoskipped jobs, it also means the canonical-promotion branch below
            # governs only plain 'skipped' duplicates.
            if current_status == "autoskipped":
                if should_unskip(rating, auto_skip_threshold):
                    conn.execute(
                        "UPDATE job_search_state SET status = 'new' WHERE job_id = ? AND search_id = ?",
                        (row["job_id"], search_id),
                    )
                    append_history(conn, row["job_id"], {
                        "ts": ts, "event": "status",
                        "from": current_status, "to": "new",
                        "note": f"re-evaluated above auto-skip threshold (viability: {rating})",
                    }, search_id)
                    promoted   += 1
                    did_promote = True
                    # Log the promotion for a tailed viability.log (mirrors change_note).
                    note = f"  Promoted: {label} : {current_status} → new (viability: {rating})"
                    if not args.verbose:
                        print(f"\r\033[K{note}" if interactive else note, flush=True)

            # Auto-skip: if enabled and job is new/reviewing and score is at or below the
            # configured threshold, move it to autoskipped — UNLESS its feed description is
            # truncated (a careersite teaser), in which case should_autoskip returns False so
            # the role stays surfaced for a manual look rather than being buried on partial text.
            elif should_autoskip(
                    auto_skip=auto_skip, status=current_status, rating=rating,
                    auto_skip_threshold=auto_skip_threshold,
                    truncated=description_is_truncated(job)):
                conn.execute(
                    "UPDATE job_search_state SET status = 'autoskipped' WHERE job_id = ? AND search_id = ?",
                    (row["job_id"], search_id),
                )
                append_history(conn, row["job_id"], {
                    "ts": ts, "event": "status",
                    "from": current_status, "to": "autoskipped",
                    "note": f"auto-skipped by rescore (viability: {rating})",
                }, search_id)
                auto_skipped += 1
                did_autoskip  = True

            # The auto-skip exemption for a truncated feed description: it scored at/below the
            # threshold and would have been auto-skipped, but we leave it 'new' and log the
            # decision so a tailed viability.log shows why it wasn't buried.
            elif (auto_skip and current_status in ("new", "reviewing")
                    and VIABILITY_RANK.get(rating, -1) <= auto_skip_threshold
                    and description_is_truncated(job)):
                trunc_exempt += 1
                did_trunc_exempt = True
                note = (f"  Partial feed description, not auto-skipped: {label} "
                        f"(viability: {rating})")
                if not args.verbose:
                    print(f"\r\033[K{note}" if interactive else note, flush=True)

            # Canonical promotion. A manually 'skipped' duplicate normally stays hidden, but if a
            # rescore makes it score strictly better than BOTH its canonical and its own prior
            # score, it may be the better representative of the group and worth a fresh look.
            # Surface it (→ new) unless auto-skip is on and it's still at/below threshold (then
            # just re-record it). Autoskipped duplicates are handled by the first branch above, so
            # this governs only plain 'skipped' jobs. Gated on the canonical's score being CURRENT
            # (see canonical_promotion_applies): comparing a fresh duplicate score against a stale
            # canonical score spuriously promotes duplicates purely from a prompt change, not merit.
            elif row["canonical_id"] and current_status == "skipped":
                canonical = conn.execute(
                    "SELECT viability, viability_prompt_hash FROM job_search_state "
                    "WHERE job_id = ? AND search_id = ?",
                    (row["canonical_id"], search_id),
                ).fetchone()
                canon_viability = canonical["viability"] if canonical else None
                canon_hash      = canonical["viability_prompt_hash"] if canonical else None
                new_rank        = VIABILITY_RANK.get(rating, -1)
                if canonical_promotion_applies(
                    new_rating=rating, prev_rating=old_rating,
                    canon_rating=canon_viability, canon_hash=canon_hash,
                    current_hash=current_hash,
                ):
                    if auto_skip and new_rank <= auto_skip_threshold:
                        # Score improved but still at/below threshold — update to
                        # autoskipped to record the re-evaluation.
                        conn.execute(
                            "UPDATE job_search_state SET status = 'autoskipped' "
                            "WHERE job_id = ? AND search_id = ?",
                            (row["job_id"], search_id),
                        )
                        append_history(conn, row["job_id"], {
                            "ts": ts, "event": "status",
                            "from": current_status, "to": "autoskipped",
                            "note": f"re-evaluated; still at/below auto-skip threshold (viability: {rating})",
                        }, search_id)
                        if args.verbose:
                            print(f"    → autoskipped (re-evaluated, still {rating})")
                    else:
                        # Score exceeds threshold (or auto_skip is off) — surface for review.
                        conn.execute(
                            "UPDATE job_search_state SET status = 'new' WHERE job_id = ? AND search_id = ?",
                            (row["job_id"], search_id),
                        )
                        append_history(conn, row["job_id"], {
                            "ts": ts, "event": "status",
                            "from": current_status, "to": "new",
                            "note": f"viability {rating!r} exceeds canonical {canon_viability!r}",
                        }, search_id)
                        if args.verbose:
                            print(f"    → reset to new (scores higher than canonical {row['canonical_id']})")
            if args.verbose:
                # Show the transition when the score changed (e.g. "medium → high"),
                # else just the (unchanged / first-time) rating, plus any status side-effect.
                shown = f"{old_rating} → {rating}" if old_rating and old_rating != rating else rating
                if did_autoskip:
                    print(f"{shown} → autoskipped")
                elif did_promote:
                    print(f"{shown} → promoted to new")
                elif did_trunc_exempt:
                    print(f"{shown} (partial description, not auto-skipped)")
                else:
                    print(shown)
            conn.commit()
            scored += 1

    if interactive:
        print()  # move past the progress line
    # No-op today (every per-job branch above commits), but close() discards an open transaction
    # instead of committing it, so this keeps a later edit from losing a trailing write silently.
    conn.commit()
    conn.close()
    elapsed        = (datetime.now(timezone.utc) - start_time).total_seconds()
    breakdown      = ", ".join(f"{r}: {tally[r]}" for r in ("high", "medium", "low") if tally.get(r))
    fail_note      = f", {failed} failed" if failed else ""
    autoskip_note  = f", {auto_skipped} auto-skipped" if auto_skipped else ""
    reject_note    = f", {rejected} reject-listed" if rejected else ""
    promoted_note  = f", {promoted} promoted to new" if promoted else ""
    trunc_note     = f", {trunc_exempt} kept (partial description)" if trunc_exempt else ""
    # Per-job average over the whole selection (count = jobs processed), for spotting a
    # slow model/API at a glance in a tailed log.
    avg_note       = f" (avg {elapsed / count:.2f}s/job)" if count else ""
    # Lead with walltime (like ingest) so a tailed log surfaces slow runs at a glance.
    print(f"Done in {elapsed:.1f}s{avg_note}. {scored} job(s) scored{fail_note}{autoskip_note}{reject_note}{promoted_note}{trunc_note}." + (f" ({breakdown})" if breakdown else ""))
    summary = format_token_summary(
        model, input=tok_input, output=tok_output,
        cache_write=tok_write, cache_read=tok_read,
    )
    if summary:
        print("  " + summary)
    # Separate line for the location sub-call: it may run on a different model, so its cost
    # is priced independently. Only shown when the sub-call actually ran (tokens spent).
    geo_summary = format_token_summary(
        geo_model, input=geo_input, output=geo_output,
        cache_write=geo_write, cache_read=geo_read,
    )
    if geo_summary:
        print(f"  Location pre-assessment ({geo_model}): {geo_summary}")
    print()


if __name__ == "__main__":
    main()

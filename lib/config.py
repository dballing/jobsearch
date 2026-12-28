#!/usr/bin/env python3
"""Central configuration loader for the job-search tracker.

There used to be no config module: every entry point (app.py, ingest.py,
rescore_viability.py, compare_scoring.py) independently did
``tomllib.load(config.toml)`` and read a flat dict. This module is the single loader
they now share, and it introduces multi-search support *without* changing the
single-search behavior.

Configuration is split across two tiers, by what question each answers:

  **The canonical ``config.toml`` — "how does this system work".** Your accounts, where
  data lives, the AI engine, how postings are deduped and normalized: ``[basics]``,
  ``[ai]``, ``[descriptions]``, ``[company_aliases]``. Plus a ``[[searches]]`` manifest
  naming each search's file.

  **``aggregators.toml.DEFAULT`` — "which job boards hide the employer".** Not yours and
  not per-search: shipped data, tracked in git, read automatically. Fork it to
  ``aggregators.toml`` (``--forkaggregators``) and your copy becomes the whole list. See
  :func:`load_aggregators`.

  **A per-search file — "how does THIS search work".** Who you are and what you want,
  where you'll work, which feeds to pull, which labels: ``[viability]``, ``[[tasks]]``,
  ``[labels]``. One file per search, conventionally ``searches/<id>.toml``.

A search's *effective* config is the union of the canonical globals and its own file.
``SYSTEM_STANZAS``/``SEARCH_STANZAS`` enforce the boundary in BOTH directions, so a stanza
has exactly one home and globals exist exactly once — hence no cross-config consistency
problem (one db_path, one alias namespace, one API key).

The split is mandatory even for a single search. It used to be optional (everything inline
in ``config.toml``, wrapped as one implicit ``__default__`` search), which bought a shorter
first config at the cost of the boundary being a convention rather than a fact: a
``[viability]`` in the canonical file loaded fine and quietly became a global. That shape is
rejected now and ``ingest.py --splitlenses`` migrates it.

``Search.config`` is a flat dict shape-identical to the pre-split single config (``[basics]``
flattened up to the top level), so ``ai_config.*`` and ``viability.scoring_hash_for_config``
consume it unchanged.
"""
from __future__ import annotations

import contextlib
import os
import re
import sys
import tomllib
from dataclasses import dataclass, field, replace as dataclass_replace
from datetime import date
from pathlib import Path

import osdeps
from resume import ResumeError, extract_resume_text
from viability import compose_candidate_prompt, normalize_org

# Search id used for (a) the implicit single search in Path A and (b) the backfill of
# pre-multi-search DB rows. A named search can later adopt those rows via adopts_legacy.
DEFAULT_SEARCH_ID = "__default__"
DEFAULT_SEARCH_NAME = "default"

# Top-level scalars that historically sat bare at the top of config.toml and now belong
# under [basics]. Used only by the --fixbasics migrator to know what to move; the loader
# itself treats every non-table top-level key as a shared global regardless of this list.
_BARE_GLOBAL_KEYS = (
    "api_token", "username", "db_path", "uploads_dir",
    "reset_on_change", "auto_ghost", "auto_ghost_days",
    "fuzzy_dedup", "fuzzy_desc_threshold", "fuzzy_title_threshold",
    "fuzzy_title_word_threshold", "fuzzy_title_id_gate", "inherit_canonical_status",
)


# Which file each top-level stanza belongs in — the whole point of the two-file layout.
# config.toml answers "how does this system work" (accounts, storage, the AI engine, how
# postings are deduped and normalized); a lens file answers "how does THIS search work"
# (who you are, where you'll work, which feeds, which labels).
#
# Enforced in BOTH directions, which is the part that makes the boundary real rather than
# conventional. The lens-file half was always checked; the canonical half was not, so a
# `[viability]` in config.toml loaded fine and silently became a global that no lens could
# then redeclare — a search setting living in the system file, which is exactly the muddle
# this split exists to prevent.
# What a search_id may contain. Shared by the loader's validation and the --splitlenses
# migrator, which must agree: the migrator writes an id the loader then has to accept.
SEARCH_ID_RE = re.compile(r"[A-Za-z0-9_-]+")

SYSTEM_STANZAS = frozenset({
    "basics", "ai", "descriptions", "company_aliases", "searches", "scheduler",
})
SEARCH_STANZAS = frozenset({"viability", "tasks", "labels"})
# `[scheduler]` keys naming a file, resolved against the config file's folder at load.
SCHEDULER_LOG_KEYS = ("ingest_log", "viability_log")

# The aggregator list's two files, both sitting next to the canonical config.
#
# The shipped one is tracked in git and is the whole reason this stanza moved out of
# config.toml: `config.toml.example` only ever reaches NEW users. An existing install
# copied it once, months ago, and never hears from it again — so a board added upstream
# (TalentHop, Dec 2026) silently failed to reach anyone already running the app, who had to
# notice the example had changed and hand-merge the block. A file the loader reads directly
# arrives on a `git pull`.
#
# `.toml.DEFAULT`, not `.toml`, because `.gitignore` blanket-ignores `*.toml` to keep every
# personal config (and the secrets in it) out of the repo — and this file must be tracked.
# Naming it out of the glob's way beats a `!` negation that erodes the blanket; same call,
# and the same reasoning, as `model_pricing.json` being JSON.
AGGREGATORS_SHIPPED = "aggregators.toml.DEFAULT"
AGGREGATORS_LOCAL = "aggregators.toml"

# Every shipped default, in one tracked file that the loader READS — so `config.toml` holds
# only what you changed, and a default we improve later reaches an existing install on a
# pull instead of being frozen at whatever the template said the day it was copied.
#
# It is the source of truth, not a rendering of one: there is deliberately no second copy in
# the code to disagree with it. That is what makes "the file differs from the default in the
# code" a sentence nobody can say — the failure mode of the obvious alternative (generate
# this from a table in Python, then also read it) where a hand-edit silently wins until a
# pull reverts it. `config.toml` is the escape hatch, so no fork mechanism is needed here.
#
# `.toml.DEFAULT` for the same reason as the aggregator file: `.gitignore` blanket-ignores
# `*.toml` to keep personal config out of the repo, and this must be tracked.
DEFAULTS_SHIPPED = "config.toml.DEFAULT"

# The same thing one tier down: the shipped defaults for a SEARCH, overlaid onto each
# `searches/<id>.toml`. A lens is mostly the user's own content, so this file is small — four
# behaviour switches — but they live here for the reason the global ones do: a literal in the
# code is frozen for every search already running, while a value in a tracked file improves on
# a pull. It holds `[viability]` keys ONLY; see the file's own header for why `[[tasks]]` and
# `[labels]` must stay out of a key-wise overlay.
LENS_DEFAULTS_SHIPPED = "search.toml.DEFAULT"


class ConfigError(Exception):
    """A malformed or contradictory configuration: a bad ``[[searches]]`` entry, a search
    file redeclaring a global stanza, conflicting label display names, etc. Entry points
    print the message and exit."""


class UnconfiguredError(ConfigError):
    """Nothing is configured YET — a first run, not a broken config.

    The distinction exists for exactly one caller: ``app.py`` enters setup mode (and serves
    the first-run wizard) on this, and keeps exiting with one line on every other
    :class:`ConfigError`. Collapsing the two sends a pre-split install — a real config
    pointing at a real database full of jobs — to a page headed "there is no usable
    configuration yet", instead of to the ``--splitlenses`` migrator its error message names.

    So it is raised in exactly two places, and the narrowness is the decision: the file is
    absent, or it declares no ``[[searches]]``. Those are the *only* two states the wizard can
    resolve by writing what it already asks for, and the second is precisely the state the
    wizard itself leaves between its own steps — which is what makes "come back later and
    resume" one code path rather than two. Everything else (a misplaced stanza, an inline
    ``[[aggregators]]`` block, unparseable TOML, a duplicate ``search_id``) is a config
    someone already wrote, broken in a way the wizard cannot fix and must not paper over."""


@dataclass
class Search:
    """One job search: a stable id (stored in every per-lens DB row), a display name,
    its fully-merged effective config (canonical globals + the search's own stanzas), and
    its ingest tasks. ``adopts_legacy`` marks the one search that absorbs pre-split
    ``__default__`` rows on first migration.

    The ``id`` is the search's permanent primary key across the DB and MUST NOT be renamed.
    It's stored in every ``job_search_state`` row (membership, status, viability, overrides,
    per-lens history) and is the prefix on every ``ingest_state``/``ingest_history`` key.
    Renaming it in config doesn't migrate those rows — it orphans them: the app then queries
    the new id, finds nothing, so the search shows up empty (all triage/scores/history gone),
    and every task re-ingests its full backlog from scratch. Treat a rename as a destructive
    migration, not a config tweak. (Task names, by contrast, are safe to rename — run-tracking
    keys off the immutable Apify run_id, not the task name; see ingest.runs_to_process.)

    ``own`` and ``path`` exist for the settings UI, which must show the user what their FILE
    says — a question ``config`` cannot answer, in two separate ways. (1) ``config`` is
    ``{**globals, **own}``, so it carries inherited stanzas this search never declared;
    rendering those under the lens would claim it owns settings it doesn't, and (once fields
    are editable) would write a global into a per-search file. (2) ``_apply_resume`` REWRITES
    ``config["viability"]["prompt"]`` to fold in the resume text, so the prompt in ``config``
    appears verbatim in no file anyone can edit. ``own`` is the raw parsed TOML, untouched by
    either. Nothing in the scoring/ingest path should read it — ``config`` remains the
    effective config and the only thing those callers want."""
    id: str
    name: str
    config: dict
    tasks: list[dict] = field(default_factory=list)
    adopts_legacy: bool = False
    own: dict = field(default_factory=dict)     # raw TOML of THIS search's own file
    path: Path | None = None                    # the file `own` was parsed from


# Override columns an [[aggregators.extract]] block may target. Deliberately the full set
# rather than just the one the UI currently applies: an unknown key is almost always a typo,
# and catching it at load beats a rule that silently never fires. Adding extraction for a new
# field is then a config line plus wiring the UI, not a schema change here.
#
# NOTE the split these names hide: company/title/description/work_arrangement overrides live
# on `jobs` (shared across lenses — the real employer is an objective fact about the posting),
# while salary_*/geo_fit live per-lens on `job_search_state`. Anything beyond company_actual
# has to answer "which lens?" before it can be *written*; extraction itself is lens-agnostic.
EXTRACTABLE_FIELDS = frozenset({
    "company_actual", "title_actual", "description_actual", "work_arrangement_actual",
    "salary_min_actual", "salary_max_actual", "salary_currency_actual", "geo_fit_actual",
    # Not an override (no _actual): the link to the application form itself, stored beside
    # the listing rather than replacing anything. See app.apply_job_link.
    "application_url",
})

# Every extraction pattern must capture the value in a group with this name, so the engine
# stays generic: run the regex, take `value`, done. No per-field extraction code.
EXTRACT_GROUP = "value"


@dataclass(frozen=True)
class ExtractRule:
    """How to pull override fields out of one aggregator *host's* job page.

    ``patterns`` maps an override column name to the compiled patterns configured for it.
    A field may carry several: they are ALL run and their results compared (see
    unmask.extract_fields), because a list serves double duty — a fallback for when the site
    changes out from under one pattern, and a cross-check when two read the same fact from
    different parts of the page."""
    host: str
    patterns: dict[str, tuple[re.Pattern, ...]]


@dataclass(frozen=True)
class Aggregator:
    """A job board that reposts under its own name, hiding the real employer.

    ``name`` is the employer-of-record as scraped (what lands in ``jobs.company``) and is the
    only required key: a name-only entry still earns its place by driving the "masked
    employer" badge/filter and by counting as a job board for the scorer's "(posted via …)"
    note. ``extracts`` is empty for an aggregator we can't unmask (Jobgether names only
    itself) or haven't inspected yet."""
    name: str
    extracts: tuple[ExtractRule, ...] = ()


def _parse_patterns(raw: object, *, field_name: str, where: str) -> tuple[re.Pattern, ...]:
    """Compile one extract field's pattern(s). Accepts a single string or a list of them.

    Compiling here, at load, is the point: a typo'd regex or a pattern missing the
    ``(?P<value>…)`` group becomes a startup error naming the field, instead of a mystery
    "couldn't find an employer" weeks later when someone finally pastes a URL."""
    raw_list = [raw] if isinstance(raw, str) else raw
    if not isinstance(raw_list, list) or not raw_list:
        raise ConfigError(
            f"{where}: {field_name} must be a regex string or a non-empty list of them.")
    out = []
    for pat in raw_list:
        if not isinstance(pat, str):
            raise ConfigError(f"{where}: {field_name} patterns must be strings, got {pat!r}.")
        try:
            rx = re.compile(pat, re.S | re.I)
        except re.error as exc:
            raise ConfigError(f"{where}: {field_name} has an invalid regex ({exc}): {pat}") from exc
        if EXTRACT_GROUP not in (rx.groupindex or {}):
            raise ConfigError(
                f"{where}: {field_name} pattern is missing the (?P<{EXTRACT_GROUP}>…) capture "
                f"group that says which part to keep: {pat}")
        out.append(rx)
    return tuple(out)


def parse_aggregators(raw: object, where: str) -> tuple[Aggregator, ...]:
    """Build the ``[[aggregators]]`` list from the shared globals. Pure, so it unit-tests
    without a config file. Absent/empty is fine — the feature simply does nothing."""
    if raw in (None, []):
        return ()
    if not isinstance(raw, list):
        raise ConfigError(f"{where}: [[aggregators]] must be an array of tables.")
    aggs, seen = [], set()
    for i, entry in enumerate(raw):
        label = f"{where}: [[aggregators]] entry #{i + 1}"
        if not isinstance(entry, dict):
            raise ConfigError(f"{label} must be a table.")
        name = str(entry.get("name", "")).strip()
        if not name:
            raise ConfigError(f"{label} is missing a non-empty name.")
        if name.casefold() in seen:
            raise ConfigError(f"{where}: duplicate aggregator name {name!r}.")
        seen.add(name.casefold())

        blocks = entry.get("extract") or []
        if isinstance(blocks, dict):          # a lone [aggregators.extract] table
            blocks = [blocks]
        if not isinstance(blocks, list):
            raise ConfigError(f"{label}: extract must be a table or an array of tables.")
        rules, hosts = [], set()
        for block in blocks:
            if not isinstance(block, dict):
                raise ConfigError(f"{label}: each extract block must be a table.")
            host = str(block.get("host", "")).strip().lower().rstrip(".")
            if not host:
                raise ConfigError(
                    f"{label}: an extract block is missing a non-empty host "
                    "(the site whose job pages these patterns read).")
            if host in hosts:
                raise ConfigError(f"{label}: duplicate extract host {host!r}.")
            hosts.add(host)
            patterns = {}
            for key, val in block.items():
                if key == "host":
                    continue
                if key not in EXTRACTABLE_FIELDS:
                    raise ConfigError(
                        f"{label}: unknown extract field {key!r} for host {host!r}. "
                        f"Known fields: {', '.join(sorted(EXTRACTABLE_FIELDS))}.")
                patterns[key] = _parse_patterns(val, field_name=key, where=f"{label} ({host})")
            rules.append(ExtractRule(host=host, patterns=patterns))
        aggs.append(Aggregator(name=name, extracts=tuple(rules)))
    return tuple(aggs)


def resolve_relative_paths(shared: dict, config_dir) -> dict:
    """Anchor every path-valued key of the effective system config to the config's folder.

    In place (and returned). One function, not a loop at each call site, because there are two
    callers — `load_config` and anything that rebuilds an effective config by hand (the split
    migrator's equivalence test) — and a rule added to one and not the other is a comparison
    that fails for a reason nobody was looking at.

    * `db_path` / `uploads_dir`: see `resolve_pinned_path` for why the anchor is the config.
    * `[scheduler]` log files, for the same reason: the app launches ingest with its own cwd,
      and a log that landed wherever the process happened to start is a log nobody finds. Not
      pinned (each run reads them afresh), just anchored.
    """
    for _k in PINNED_PATH_KEYS:
        if _k in shared:
            shared[_k] = resolve_pinned_path(shared[_k], config_dir)
    if isinstance(shared.get("scheduler"), dict):
        shared["scheduler"] = dict(shared["scheduler"])
        for _k in SCHEDULER_LOG_KEYS:
            if shared["scheduler"].get(_k):
                shared["scheduler"][_k] = resolve_pinned_path(shared["scheduler"][_k],
                                                              config_dir)
    return shared


def resolve_pinned_path(value: str, config_dir) -> str:
    """A ``db_path``/``uploads_dir`` value as an absolute path, anchored to ``config_dir``.

    Relative-to-CWD was the original behaviour and it is a quiet trap: every ``.sh`` wrapper
    ``cd``s to the repo root, so the default works — right up until someone runs
    ``python3 lib/ingest.py`` from elsewhere, at which point ``jobs.db`` names a DIFFERENT
    file, gets created empty, and (because the writer lock is keyed on ``realpath(db_path)``)
    takes a DIFFERENT lock, so it does not even serialize against the real ingest. Resolving
    once at load removes the whole class.

    The anchor is the CONFIG FILE's directory, not the code's — the same choice, and the same
    reason, as :func:`defaults_path_for` and :func:`aggregator_sources`: a path in a config
    file is relative to that config. Anchoring to ``__file__`` would mean a throwaway config
    in a tmp dir saying ``db_path = "jobs.db"`` resolves onto the REAL database, which is a
    far worse failure than anything this fixes. For an ordinary install the two are the same
    directory anyway.

    The result is made ABSOLUTE, which matters because ``--config`` itself defaults to the
    relative ``"config.toml"`` — so ``config_dir`` is often ``.`` and joining alone would hand
    back ``jobs.db`` unchanged, i.e. nothing fixed. Resolving once here pins the answer to the
    cwd at LOAD time, so a later ``chdir`` (or a ``realpath`` taken in another process for the
    writer lock) cannot quietly mean a different file.

    Note what that leaves: with a relative ``--config`` and a foreign cwd the config file
    itself is not found and the run dies loudly, which is the safe failure. The silent one —
    an absolute ``--config`` naming a config whose relative ``db_path`` then resolved against
    whatever directory the process happened to start in — is the case this closes.

    An already-absolute value is returned untouched. ``~`` is deliberately NOT expanded:
    nothing expanded it before, so doing it here would silently relocate anyone who has a
    literal ``~`` directory today.
    """
    return os.path.abspath(os.path.join(str(config_dir), str(value)))


def defaults_path_for(config_dir) -> Path:
    """Where the shipped defaults live for a config in ``config_dir``.

    Beside the config file, not resolved from ``__file__``, for the same reason as
    :func:`aggregator_sources`: it is configuration, so it sits with the configuration — and
    a throwaway config in a tmp dir then gets exactly the defaults it declares instead of
    quietly inheriting the repo's.
    """
    return Path(config_dir) / DEFAULTS_SHIPPED


def lens_defaults_path_for(config_dir) -> Path:
    """Where the shipped per-search defaults live, for a config in ``config_dir``.

    Beside the config rather than beside the lens files: it is shipped configuration, so it
    sits with the other shipped configuration, and `searches/` stays entirely the user's.
    """
    return Path(config_dir) / LENS_DEFAULTS_SHIPPED


def _load_shipped_toml(path: Path, filename: str) -> dict:
    """Parse one of the tracked ``*.toml.DEFAULT`` files. Missing or malformed is a hard error.

    Deliberately not fail-soft. These ship with the app, so an absent one means a broken
    checkout, and carrying on would mean every unset key silently reverting to whatever each
    call site happened to pass as a fallback — precisely the scattered-defaults situation
    these files exist to end. One loud check replaces a dozen quiet ones.
    """
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise ConfigError(
            f"{path}: missing. This file ships with the app and holds every default; "
            f"restore it with `git checkout {filename}`.") from e
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: not valid TOML — {e}") from e
    except OSError as e:
        raise ConfigError(f"{path}: could not be read ({e}).") from e


def load_shipped_defaults(config_dir) -> dict:
    """Parse ``config.toml.DEFAULT`` — the shipped values for the system tier."""
    return _load_shipped_toml(defaults_path_for(config_dir), DEFAULTS_SHIPPED)


def load_lens_defaults(config_dir) -> dict:
    """Parse ``search.toml.DEFAULT`` — the shipped values for a search's own stanzas.

    Guarded the same way the tier split is: a stanza here that a lens file may not declare
    could never be overridden, so it would be a default nobody can escape. Checked at load
    rather than trusted, because the file is hand-written.
    """
    path = lens_defaults_path_for(config_dir)
    parsed = _load_shipped_toml(path, LENS_DEFAULTS_SHIPPED)
    strays = sorted(set(parsed) - SEARCH_STANZAS)
    if strays:
        raise ConfigError(
            f"{path}: declares {strays}, which no search file may override — a default there "
            f"would be unescapable. It holds only {sorted(SEARCH_STANZAS)}.")
    # The collections specifically: a key-wise overlay cannot express *deleting* a list entry,
    # so shipping one would make "I removed that feed" and "I didn't mention it" the same file.
    collections = sorted(k for k in parsed if k in ("tasks", "labels"))
    if collections:
        raise ConfigError(
            f"{path}: must not declare {collections}. The overlay is key-wise, so a shipped "
            f"list entry could not be removed by a search file — see the file's own header.")
    return parsed


def overlay_defaults(defaults: dict, user: dict) -> dict:
    """``defaults`` with ``user`` laid over it, one level into each table. Pure.

    Two levels, not a shallow ``{**defaults, **user}``: ``[ai]`` arrives as a nested dict, so
    a shallow merge would let someone who set only ``ai.model`` wipe the shipped
    ``ai.effort`` — a config error that reads as "the model I asked for, thinking at an
    effort nobody chose".

    Only keys the defaults file mentions can be overlaid, which is what keeps collections
    safe without a guard: ``[company_aliases]`` and ``[[searches]]`` are the user's own data
    and simply aren't in that file. That is the aggregator lesson (a per-key overlay cannot
    express *deleting* a list entry) handled by construction rather than by a check someone
    can later forget.
    """
    out = dict(user)
    for key, dval in defaults.items():
        uval = user.get(key)
        if isinstance(dval, dict) and isinstance(uval, dict):
            out[key] = {**dval, **uval}
        elif key not in user:
            out[key] = dval
    return out


def aggregator_sources(config_dir) -> tuple[Path, Path]:
    """``(your fork, the shipped defaults)`` for a config living in ``config_dir``.

    Both beside the config file rather than resolved from ``__file__``, which is the one
    rule that explains itself: the list is configuration, so it sits with your other
    configuration. It also keeps the test suite honest — a throwaway config in a tmp dir
    gets no aggregators at all, instead of silently inheriting the repo's shipped six and
    making every masked-employer test depend on what we happen to ship this week.
    """
    d = Path(config_dir)
    return d / AGGREGATORS_LOCAL, d / AGGREGATORS_SHIPPED


def parse_aggregator_file(path, candidates: "dict | None" = None) -> tuple:
    """Parse one aggregator file: a bare ``[[aggregators]]`` list and nothing else.

    The stray-key check matters more here than it looks. This file is what you get after
    ``--forkaggregators`` moves a block out of ``config.toml``, and a move that over-reached
    (dragging ``[company_aliases]`` along behind it) would otherwise land here and be
    silently ignored — the aliases would simply stop applying, with nothing to see.
    """
    path = Path(path)
    try:
        # `candidates` for the same reason `_parse_toml_file` takes it: an edit to the forked
        # board list has to be checked by the REAL loader before it is written, and this is
        # the only place that file is parsed.
        if candidates and path in candidates:
            data = tomllib.loads(candidates[path])
        else:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: not valid TOML — {e}") from e
    except OSError as e:
        raise ConfigError(f"{path}: could not be read ({e}).") from e
    if strays := sorted(k for k in data if k != "aggregators"):
        raise ConfigError(
            f"{path}: holds {strays}. This file declares [[aggregators]] and nothing else — "
            f"everything else belongs in config.toml.")
    return parse_aggregators(data.get("aggregators"), str(path))


def load_aggregators(config_path, candidates: "dict | None" = None) -> tuple[tuple, "Path | None"]:
    """The aggregator list for a given canonical config: ``(aggregators, source_file)``.

    Your ``aggregators.toml`` replaces the shipped file **wholesale** — not merged per
    board. Merging would read better on paper (upstream additions keep arriving for boards
    you never touched) and it cannot express the one thing a fork is for: *deleting* a
    board, so its postings stop being badged, filtered and exempted from the scorer's
    "posted via" note. Under a merge a deletion is indistinguishable from "didn't mention
    it", so the entry comes back. Wholesale costs you upstream additions; diff the two files
    when you pull.
    """
    local, shipped = aggregator_sources(Path(config_path).parent)
    for source in (local, shipped):
        # A candidate TEXT for a file that does not exist yet counts as existing — that is
        # what lets "fork the list and edit it" be verified as ONE change rather than needing
        # the file on disk first.
        if source.exists() or (candidates and source in candidates):
            return parse_aggregator_file(source, candidates), source
    return (), None


@dataclass
class AppConfig:
    """The loaded configuration for the whole app: every :class:`Search`, the shared
    globals, and a few derived conveniences (label-name union, the file list to watch for
    mtime-based reloads, the file that owns ``[company_aliases]``)."""
    searches: list[Search]
    shared: dict                 # flattened canonical globals (no [[searches]] / [basics] table)
    source_files: list[Path]     # canonical + every per-search file, for mtime watching
    aliases_path: Path           # always the canonical config (where [company_aliases] lives)
    label_names: dict[str, str]
    aggregators: tuple = ()      # [[aggregators]]: job boards that mask the employer
    # Which file the list above came from (None: neither file exists, so there are no
    # aggregators). The settings page says so out loud, because "forked" is a state you can
    # forget you are in — and being in it is why a board someone else can see is missing here.
    aggregators_path: "Path | None" = None
    # The raw parse of config.toml.DEFAULT. `shared` already has it overlaid; the settings
    # page needs it SEPARATELY, to say which file each value came from — the same
    # file-says/app-uses split as raw_canonical vs shared, for the same reason.
    shipped_defaults: dict = field(default_factory=dict)
    # The raw parse of search.toml.DEFAULT, for the same reason one tier down: the settings
    # page resolves each lens field against it, so `default` is a fact about a file rather
    # than an annotation in the catalog. Each Search.config already has it overlaid.
    lens_defaults: dict = field(default_factory=dict)
    # Files that do NOT exist but whose APPEARANCE would change the config — today just the
    # aggregator fork. mtime watching can't see this: creating a file changes no existing
    # file's timestamp, so `--forkaggregators` followed by an edit would sit there doing
    # nothing until some unrelated config file happened to be saved. A watch list of
    # absences is the honest fix; the alternative (having the migrator touch config.toml to
    # fake a change) hides the mechanism in the wrong place.
    absent_watch: list = field(default_factory=list)
    # Untouched tomllib.load() of the canonical file, for the settings UI. `shared` has had
    # [basics] flattened up and (Path A) the resume folded into [viability].prompt; this is
    # what the file literally says, which is what a settings page must render and — later —
    # edit. See Search.own for the same argument at per-search scope.
    raw_canonical: dict = field(default_factory=dict)

    @property
    def db_path(self) -> str:
        return self.shared["db_path"]

    @property
    def uploads_dir(self) -> str:
        return self.shared["uploads_dir"]

    @property
    def api_token(self) -> str | None:
        return self.shared.get("api_token")

    @property
    def username(self) -> str | None:
        return self.shared.get("username")

    @property
    def aggregator_names(self) -> frozenset:
        """Configured [[aggregators]] names, for ``viability.is_job_board``.

        Keeps the scorer's "(posted via …)" suppression in step with this list: an aggregator
        the user adds here must also count as a job board, or unmasking it would render
        "RealCo (posted via NewBoard)" and score the job down for a staffing arrangement that
        does not exist."""
        return frozenset(a.name for a in self.aggregators)

    def get_search(self, search_id: str) -> Search | None:
        return next((s for s in self.searches if s.id == search_id), None)

    def default_search(self) -> Search:
        """The first configured search — the one single-search callers operate on until they
        are taught to loop ``self.searches``."""
        return self.searches[0]

    @property
    def adopter(self) -> Search | None:
        """The search (if any) marked ``adopts_legacy = true`` — the one that absorbs
        pre-split ``__default__`` rows on migration."""
        return next((s for s in self.searches if s.adopts_legacy), None)

    @property
    def is_multi_search(self) -> bool:
        """More than one search is configured — i.e. there is something to choose between.

        This used to mean "is this the multi-FILE config shape", a question that no longer has
        two answers now that every search lives in its own file. Every surviving caller wanted
        the plural reading anyway: whether to offer the combined all-searches view (nothing to
        combine with one lens) and whether to name the lens in the UI.

        The callers that wanted the OLD meaning were the ``adopt_legacy`` gates, and they are
        unconditional now. A single-lens install migrating from the pre-split shape has legacy
        rows to re-tag exactly like a multi-lens one, so gating adoption on lens count would
        strand precisely the people the migration is for."""
        return len(self.searches) > 1


def _flatten_basics(canonical: dict, source: Path) -> dict:
    """Return the shared globals as a flat dict: the ``[basics]`` table merged up to the top
    level alongside the global tables (``[ai]``, ``[company_aliases]``, …). Falls back to
    today's bare top-level scalars — with a deprecation warning — when ``[basics]`` is absent,
    so an existing ``config.toml`` keeps working. Errors if a key is declared both under
    ``[basics]`` and bare at the top level (ambiguous)."""
    rest = {k: v for k, v in canonical.items() if k not in ("basics", "searches")}
    basics = canonical.get("basics")
    if basics is None:
        # Legacy shape: bare top-level scalars. Still supported; nudge toward [basics] so the
        # warning is visible in CLI logs and app startup (kept a plain stderr line rather than
        # warnings.warn so `pytest -W error` setups don't turn the nudge into a hard failure).
        print(f"DEPRECATION: {source}: put shared settings (db_path, api_token, …) under a "
              "[basics] table; bare top-level keys are deprecated. Run `ingest.py --fixbasics "
              f"--config {source}` to migrate.", file=sys.stderr)
        return rest
    if not isinstance(basics, dict):
        raise ConfigError(f"{source}: [basics] must be a table.")
    dupes = set(basics) & set(rest)
    if dupes:
        raise ConfigError(
            f"{source}: {sorted(dupes)} declared both under [basics] and bare at the top "
            "level — put each in exactly one place.")
    return {**basics, **rest}


def _build_label_names(searches: list[Search]) -> dict[str, str]:
    """Union each search's ``[labels]`` map for the UI, with the legacy per-task ``display``
    fallback. A label key mapping to two different display names across searches is a hard
    error (the UI can't show a key two ways)."""
    names: dict[str, str] = {}
    for s in searches:
        for k, v in (s.config.get("labels", {}) or {}).items():
            if k in names and names[k] != v:
                raise ConfigError(
                    f"label {k!r} maps to both {names[k]!r} and {v!r} across searches — "
                    "give it one display name.")
            names[k] = v
        for t in s.tasks:
            lbl = t.get("label")
            if lbl and lbl not in names and "display" in t:
                names[lbl] = t["display"]
    return names


def _apply_resume(config: dict, base_dir: Path) -> "Path | None":
    """If ``config``'s ``[viability]`` names a ``resume_file``, extract its text and fold it into
    the viability prompt (see :func:`viability.compose_candidate_prompt`), returning the resolved
    resume path so the caller can register it for mtime-based reload. Returns ``None`` when no
    resume is configured.

    The path is resolved relative to ``base_dir`` — the directory of the file that declared
    ``[viability]`` — always a per-search file — so a resume
    lives naturally alongside the search it belongs to; an absolute path is used as-is. A
    configured-but-unreadable resume raises :class:`ConfigError` (loud, not fail-soft: pointing at
    a resume means you intend to use it — see resume.py). Mutates ``config`` in place, rebinding
    only ``config['viability']`` to a fresh dict so no shared/source dict is altered underneath a
    caller."""
    vcfg = config.get("viability")
    if not isinstance(vcfg, dict):
        return None
    rel = vcfg.get("resume_file")
    if not rel:
        return None
    resume_path = Path(rel)
    if not resume_path.is_absolute():
        resume_path = base_dir / resume_path
    try:
        text = extract_resume_text(resume_path)
    except ResumeError as exc:
        raise ConfigError(str(exc)) from exc
    # Copy the sub-dict before mutating so we never alter the caller's `sdict` in place:
    # `config['viability']` is aliased from it, and the settings UI renders that raw dict as
    # "the prompt you wrote" — folding the resume into it would make the page lie.
    new_vcfg = dict(vcfg)
    new_vcfg["prompt"] = compose_candidate_prompt(vcfg.get("prompt", ""), text)
    # Kept for transparency/debugging and tests; not itself hashed (scoring_hash_for_config reads
    # only `prompt`, into which the resume is already folded), so this extra key is inert.
    new_vcfg["resume_text"] = text
    config["viability"] = new_vcfg
    return resume_path


def _parse_toml_file(path: Path, candidates: "dict | None") -> dict:
    """Parse one config file, preferring a caller-supplied candidate TEXT over the file on disk.

    This is the seam that makes verify-before-write mean the whole loader rather than just
    ``tomllib``. A settings save has to know that its edit survives every semantic check
    ``load_config`` makes — the tier split, the search_id charset, a resume_file that must
    exist — and the alternative (write it, then load, then roll back on failure) is a window
    in which a cron run can pick up a config we already know is broken.
    """
    if candidates and path in candidates:
        try:
            return tomllib.loads(candidates[path])
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"{path}: not valid TOML — {e}") from e
    with open(path, "rb") as f:
        return tomllib.load(f)


def load_config(path, candidates: "dict[Path, str] | None" = None) -> AppConfig:
    """Load the canonical config at ``path`` into an :class:`AppConfig`.

    ``candidates`` maps a path to replacement TEXT, used instead of reading that file — see
    :func:`verify_candidate`. Only the canonical and per-search files are substitutable;
    everything else (the shipped defaults, the aggregator list, a resume) is read from disk,
    because nothing writes those.

    The canonical config holds the system-wide stanzas and a ``[[searches]]`` manifest; each
    manifest entry names a per-search file holding that search's own stanzas. A search's
    *effective* config is the canonical globals merged with its file. Raises
    :class:`ConfigError` on any malformed input — including the single-file shape this
    replaced, which is directed at the ``--splitlenses`` migrator."""
    path = Path(path)
    if not path.exists() and not (candidates and Path(path) in candidates):
        raise UnconfiguredError(f"Config file not found: {path}")
    canonical = _parse_toml_file(path, candidates)

    # The shipped defaults, with the user's file laid over them. Done here, once, rather than
    # as a fallback at each read site: `shared` is what every caller sees, so after this line
    # a catalogued key is always present and `.get(key, <literal>)` stops being a thing
    # anyone needs to write (or keep in agreement with anyone else's copy).
    shipped_defaults = load_shipped_defaults(path.parent)
    shared = overlay_defaults(_flatten_basics(shipped_defaults, path),
                              _flatten_basics(canonical, path))
    # Relative paths are resolved HERE, once, against the config file's own directory — never
    # against the process's cwd. See `resolve_relative_paths`.
    resolve_relative_paths(shared, path.parent)
    # The per-search equivalent, applied inside the loop below. Loaded once here rather than
    # per search: it is the same file for all of them, and loading it up front means a broken
    # one is reported before any lens is parsed.
    lens_defaults = load_lens_defaults(path.parent)
    manifest = canonical.get("searches")
    # Watched like any other config file, so editing a default takes effect on the next
    # request. Both always exist — the loaders above would have raised otherwise.
    source_files = [path, defaults_path_for(path.parent),
                    lens_defaults_path_for(path.parent)]

    # A search stanza in the system file is the old single-file shape (or a hand-edit toward
    # it). Named explicitly rather than reported as "no [[searches]]", because the fix is a
    # move, not an addition, and the migrator does it for them.
    misplaced = sorted(set(canonical) & SEARCH_STANZAS)
    if misplaced:
        raise ConfigError(
            f"{path}: {misplaced} belong in a per-search file, not the shared config. "
            f"Run `./ingest.sh --splitlenses <search_id>` to move them (your existing jobs "
            f"and their statuses are carried over).")
    # Same stance, one stanza further out: [[aggregators]] has exactly one legal home, and
    # it is no longer this file. Refused rather than honoured-with-a-warning because the
    # whole point of the move is that the list arrives from upstream — a config that keeps
    # its own inline copy silently opts out of every board added from here on, which is the
    # failure this change exists to end.
    if "aggregators" in canonical:
        raise ConfigError(
            f"{path}: [[aggregators]] now lives in its own file. Run "
            f"`./ingest.sh --forkaggregators` to move your list into {AGGREGATORS_LOCAL}, "
            f"or delete the block to pick up the shipped {AGGREGATORS_SHIPPED} (which is "
            f"how a newly-added board reaches you).")
    if not manifest:
        raise UnconfiguredError(
            f"{path}: no [[searches]] — every job search now lives in its own file under "
            f"searches/. Run `./ingest.sh --splitlenses <search_id>` to migrate, or copy "
            f"search.toml.example to searches/<id>.toml and add a [[searches]] entry.")
    if not isinstance(manifest, list):
        raise ConfigError(f"{path}: [[searches]] must be an array of tables.")
    searches = []
    seen_ids: set[str] = set()
    adopters: list[str] = []
    for i, entry in enumerate(manifest):
        sid = str(entry.get("search_id", "")).strip()
        if not sid:
            raise ConfigError(
                f"{path}: [[searches]] entry #{i + 1} is missing a non-empty search_id.")
        if sid == DEFAULT_SEARCH_ID:
            raise ConfigError(f"{path}: search_id {DEFAULT_SEARCH_ID!r} is reserved.")
        # The charset `--splitlenses` has always required, now enforced on hand-written
        # entries too. A search_id is not just a database key: it names a file, rides in a
        # `?search=` query string, and (on the settings page) becomes an HTML element id and a
        # URL fragment. Three of those four already assumed this charset silently, and the
        # failure modes are all quiet — a quote or a space breaks the settings tab with no
        # error anywhere. Rejecting at load turns that into one clear line.
        if not SEARCH_ID_RE.fullmatch(sid):
            raise ConfigError(
                f"{path}: invalid search_id {sid!r} — letters, digits, underscore and hyphen "
                f"only. It names a file and a URL, not just a database key.")
        if sid in seen_ids:
            raise ConfigError(f"{path}: duplicate search_id {sid!r}.")
        seen_ids.add(sid)
        name = str(entry.get("search_name") or sid)
        rel = entry.get("search_config_file")
        if not rel:
            raise ConfigError(f"{path}: search {sid!r} is missing search_config_file.")
        sfile = path.parent / rel
        # A candidate text stands in for the file, existence included. Without this, a
        # verify-before-write that CREATES a search can never pass: the manifest names a file
        # the writer has deliberately not written yet, and refusing it here would force the
        # create to either skip verification or write first and check afterwards — the window
        # the whole verify-before-write stance exists to close.
        if not (candidates and sfile in candidates) and not sfile.exists():
            raise ConfigError(f"{path}: search {sid!r} config file not found: {sfile}")
        sdict = _parse_toml_file(sfile, candidates)
        # A lens file holds ONLY search stanzas. Checked against the static tier list rather
        # than against whatever the canonical happens to declare: the old dynamic clash test
        # let a system stanza through whenever the canonical didn't use it (a lens could own
        # [ai] if nobody else did), so the boundary moved around depending on the other file's
        # contents instead of being a property of the layout.
        strays = sorted(set(sdict) - SEARCH_STANZAS)
        if strays:
            raise ConfigError(
                f"{sfile}: search {sid!r} declares {strays}, which belong in {path.name} — "
                f"a search file holds only {sorted(SEARCH_STANZAS)}.")
        # Shipped lens defaults under the file's own values — the same two-level overlay the
        # globals get, so a partial `[viability]` can't wipe the siblings it didn't mention.
        # `sdict` stays the RAW parse and is what goes into `Search.own`: the settings page
        # needs "what this FILE says", and an overlaid dict would have it claim four settings
        # it never declared (see the Search.own/.config split in CLAUDE.md).
        applied = overlay_defaults(lens_defaults, sdict)
        effective = {**shared, **applied}
        # A resume_file in this search's [viability] is resolved relative to the search
        # file's own directory and folded into its viability prompt (per-search: each lens
        # can point at a resume tailored to that kind of role).
        resume_path = _apply_resume(effective, sfile.parent)
        adopts = bool(entry.get("adopts_legacy", False))
        if adopts:
            adopters.append(sid)
        searches.append(Search(id=sid, name=name, config=effective,
                               tasks=list(effective.get("tasks", []) or []),
                               adopts_legacy=adopts, own=sdict, path=sfile))
        source_files.append(sfile)
        if resume_path is not None:
            source_files.append(resume_path)
    if len(adopters) > 1:
        raise ConfigError(
            f"{path}: at most one search may set adopts_legacy=true (got {adopters}).")

    # Aggregators are a shared global (whether a posting is an aggregator repost is an
    # objective fact about it, not a per-lens judgement), so they are parsed once and are
    # identical for every lens — but from their own file, not from this one.
    aggregators, agg_path = load_aggregators(path, candidates)
    # Watched for mtime changes like any other config file, so editing your fork takes effect
    # on the next request. Only the file actually in use goes in source_files (_reload_if_stale
    # stats every entry, so naming an absent one would crash the reload); a fork that doesn't
    # exist yet goes in absent_watch instead, so its creation is noticed too.
    local_agg, _shipped_agg = aggregator_sources(path.parent)
    absent_watch = [] if local_agg.exists() else [local_agg]
    if agg_path is not None:
        source_files.append(agg_path)

    return AppConfig(searches=searches, shared=shared, source_files=source_files,
                     aliases_path=path, label_names=_build_label_names(searches),
                     aggregators=aggregators, aggregators_path=agg_path,
                     absent_watch=absent_watch, raw_canonical=canonical,
                     shipped_defaults=shipped_defaults, lens_defaults=lens_defaults)


# ── --fixbasics migrator ─────────────────────────────────────────────────────────────────

def migrate_config_to_basics(path) -> tuple[bool, str]:
    """Rewrite ``path`` in place, moving bare top-level scalars under a ``[basics]`` table
    while preserving comments and the rest of the file. Returns ``(changed, message)``.

    No-op ``(False, …)`` when ``[basics]`` already exists or there are no bare top-level
    settings. Before writing it re-parses the result and verifies the effective globals are
    unchanged (a safety guard mirroring the alias writer), then writes atomically."""
    path = Path(path)
    original = path.read_text(encoding="utf-8")
    parsed = tomllib.loads(original)
    if "basics" in parsed:
        return False, f"{path}: [basics] already present; nothing to migrate."

    lines = original.splitlines(keepends=True)
    nl = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    # Bare top-level assignments can only appear before the first table header in TOML.
    first_header = next((i for i, ln in enumerate(lines) if ln.lstrip().startswith("[")),
                        len(lines))
    assign_re = re.compile(r"^\s*[^#\s]")  # a non-comment, non-blank line = an assignment here
    first_assign = next((i for i in range(first_header) if assign_re.match(lines[i])), None)
    if first_assign is None:
        return False, f"{path}: no bare top-level settings to migrate."

    # Insert [basics] just above the first bare assignment: leading file-level comments stay
    # above it; every bare key (and any interleaved comments) below it fall under [basics].
    new_text = "".join(lines[:first_assign] + [f"[basics]{nl}"] + lines[first_assign:])

    # Guard: the rewrite must parse and yield the same effective globals as before.
    new_parsed = tomllib.loads(new_text)
    before = {k: v for k, v in parsed.items() if k != "searches"}
    after = {**new_parsed.get("basics", {}),
             **{k: v for k, v in new_parsed.items() if k not in ("basics", "searches")}}
    if after != before:
        return False, f"{path}: refused — rewrite would change the effective config."

    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(new_text, encoding="utf-8")
        osdeps.replace(tmp, path)
    except OSError as e:
        # Mirrors the alias writer in app.py: temp-then-rename leaves the live config intact on a
        # failed write (ENOSPC raises at flush/close, before the rename), but the half-written
        # temp has to be cleaned up rather than left beside a hand-edited file.
        with contextlib.suppress(OSError):
            tmp.unlink()
        return False, f"{path}: could not write ({e}); nothing changed."
    return True, f"{path}: moved bare top-level settings under [basics]."


def toml_basic_string(s: str) -> str:
    """Encode ``s`` as a TOML basic (double-quoted) string with the standard escapes.

    Needed wherever a value is written back into a config file: company names contain spaces,
    commas and quotes and can't be bare keys. Lives here rather than in app.py because both
    config writers need it — app.py's alias writer and this module's --splitlenses migrator —
    and config.py is the one of the two that the other can import.
    """
    out = (s.replace("\\", "\\\\").replace('"', '\\"')
            .replace("\n", "\\n").replace("\t", "\\t").replace("\r", "\\r"))
    return f'"{out}"'


# ── --splitlenses migrator ───────────────────────────────────────────────────────────────

# A TOML table header: `[name]` or `[[name]]`, possibly dotted (`[[aggregators.extract]]`).
# Only the BASE name matters for tiering — a sub-table lives wherever its parent does.
_HEADER_RE = re.compile(r"^\s*\[\[?(?P<name>[A-Za-z0-9_.\-]+)\]?\]\s*(?:#.*)?$")


def _toml_segments(lines: list[str]) -> list[tuple[str, int, int]]:
    """Split a TOML file into ``(base_stanza, start, end)`` segments, one per table header.

    ``start`` includes the run of comment/blank lines immediately above the header, because a
    hand-maintained config puts its banner there (`# ── Viability scoring ──`) and a migration
    that left those behind would strand a stanza's explanation above an unrelated one. The run
    is trimmed of leading blanks, which belong to whatever came before.

    Every ``start`` is computed BEFORE any ``end``, and ends are then just the next segment's
    start. Deriving one from the other in a single pass is what went wrong first time round:
    the previous segment's end was still its un-adjusted value (the current header's own line),
    so clamping against it discarded every attached comment.
    """
    heads = [(i, m.group("name").split(".")[0])
             for i, l in enumerate(lines) if (m := _HEADER_RE.match(l))]
    starts: list[int] = []
    for n, (idx, _base) in enumerate(heads):
        floor = heads[n - 1][0] + 1 if n else 0      # never reach past the previous header
        start = idx
        while start > floor and (lines[start - 1].lstrip().startswith("#")
                                 or not lines[start - 1].strip()):
            start -= 1
        while start < idx and not lines[start].strip():   # leading blanks stay behind
            start += 1
        starts.append(start)
    ends = starts[1:] + [len(lines)]
    return [(base, st, en) for (_i, base), st, en in zip(heads, starts, ends)]


def split_lenses(path, search_id: str, search_name: str | None = None,
                 lens_rel: str | None = None) -> tuple[bool, str]:
    """Move the search stanzas out of ``path`` into their own file. Returns ``(changed, msg)``.

    The pre-split shape kept ``[viability]``/``[[tasks]]``/``[labels]`` inline in the canonical
    config. This moves them to ``searches/<search_id>.toml`` (comments and layout intact) and
    appends a ``[[searches]]`` entry marked ``adopts_legacy = true``, so the next run's
    :func:`ingest.adopt_legacy` re-tags the existing ``__default__`` rows onto the named search
    — the jobs, statuses, scores and notes all carry over.

    Writes nothing unless the result verifies: both files must re-parse, and the search's
    effective config must equal the old flattened config exactly, key for key. That guard is
    the whole reason this is worth automating rather than documenting — a hand-move that drops
    one stanza silently re-scores a whole database, and this refuses instead.

    Both files are written only after both are prepared, and the lens file goes first: if the
    canonical write fails, the orphan lens file is harmless (nothing references it yet) and a
    re-run overwrites it, whereas the reverse order would leave a manifest pointing at a file
    that does not exist — a config that no longer loads.
    """
    path = Path(path)
    original = path.read_text(encoding="utf-8")
    parsed = tomllib.loads(original)

    if parsed.get("searches"):
        return False, f"{path}: already has [[searches]]; nothing to migrate."
    if search_id == DEFAULT_SEARCH_ID:
        return False, (f"{search_id!r} is reserved for pre-split rows — pick a real name "
                       "(it is permanent: it tags every row this search owns).")
    if not SEARCH_ID_RE.fullmatch(search_id or ""):
        return False, (f"invalid search_id {search_id!r}: letters, digits, underscore and "
                       "hyphen only (it becomes a filename and a database key).")
    present = sorted(set(parsed) & SEARCH_STANZAS)
    if not present:
        return False, f"{path}: no {sorted(SEARCH_STANZAS)} to move."

    lines = original.splitlines(keepends=True)
    nl = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    segs = _toml_segments(lines)

    moved_idx: set[int] = set()
    lens_lines: list[str] = []
    for base, start, end in segs:
        if base in SEARCH_STANZAS:
            lens_lines.extend(lines[start:end])
            moved_idx.update(range(start, end))
    lens_text = "".join(lens_lines).strip() + nl
    kept_text = "".join(l for i, l in enumerate(lines) if i not in moved_idx).rstrip() + nl

    lens_path = (path.parent / (lens_rel or f"searches/{search_id}.toml"))
    rel = lens_rel or f"searches/{search_id}.toml"
    if lens_path.exists():
        return False, f"{lens_path}: already exists; refusing to overwrite."

    manifest = (f"{nl}# Each job search lives in its own file. adopts_legacy marks the one that"
                f"{nl}# inherits the jobs this config tracked before the split.{nl}"
                f"[[searches]]{nl}"
                f"search_id          = {toml_basic_string(search_id)}{nl}"
                f"search_name        = {toml_basic_string(search_name or search_id)}{nl}"
                f"search_config_file = {toml_basic_string(rel)}{nl}"
                f"adopts_legacy      = true{nl}")
    new_canonical = kept_text + manifest

    # Guard: the move must be settings-neutral. `before` is what the old loader produced as the
    # single search's config; `after` is what the new two-file pair produces for it. Compared
    # pre-resume (no I/O) because the resume is folded in identically on both sides.
    try:
        new_parsed = tomllib.loads(new_canonical)
        lens_parsed = tomllib.loads(lens_text)
    except tomllib.TOMLDecodeError as e:
        return False, f"{path}: refused — the split would not parse as TOML ({e})."
    before = _flatten_basics(parsed, path)
    after = {**_flatten_basics(new_parsed, path), **lens_parsed}
    if after != before:
        lost = sorted(set(before) - set(after))
        changed = sorted(k for k in set(before) & set(after) if before[k] != after[k])
        return False, (f"{path}: refused — the split would change the effective config "
                       f"(lost: {lost or 'none'}; altered: {changed or 'none'}).")
    if strays := sorted(set(lens_parsed) - SEARCH_STANZAS):
        return False, f"{path}: refused — {strays} would land in the search file."

    lens_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        lens_path.write_text(lens_text, encoding="utf-8")
        tmp.write_text(new_canonical, encoding="utf-8")
        osdeps.replace(tmp, path)
    except OSError as e:
        with contextlib.suppress(OSError):
            tmp.unlink()
        return False, f"{path}: could not write ({e}); the shared config is unchanged."
    return True, (f"Moved {present} to {lens_path}. {path} now lists it under [[searches]] "
                  f"as {search_id!r} (adopts_legacy = true) — your existing jobs move onto it "
                  f"on the next ingest or app start.")


# ── --forkaggregators migrator ───────────────────────────────────────────────────────────

def _aggregator_signature(aggs: tuple) -> tuple:
    """A comparable shape for two aggregator lists: names and patterns, order-insensitive.

    Compares the compiled patterns' SOURCE rather than the objects, since ``re.Pattern``
    equality is identity. Order is dropped because the list's order has never meant
    anything — matching is by name.
    """
    return tuple(sorted(
        (a.name, tuple(sorted((r.host, tuple(sorted(
            (f, tuple(rx.pattern for rx in pats)) for f, pats in r.patterns.items())))
            for r in a.extracts)))
        for a in aggs))


def _lift_aggregator_block(original: str) -> tuple[list[str], str, str]:
    """Split a config's text into ``(the [[aggregators]] lines, everything else, newline)``.

    Line-wise via :func:`_toml_segments`, so the block's banner comments travel with it and
    the rest of the file keeps its layout — a round-trip through any TOML dumper would
    delete the comments that ARE this project's documentation.
    """
    lines = original.splitlines(keepends=True)
    nl = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    taken: set[int] = set()
    out: list[str] = []
    for base, start, end in _toml_segments(lines):
        if base == "aggregators":
            out.extend(lines[start:end])
            taken.update(range(start, end))
    kept = "".join(l for i, l in enumerate(lines) if i not in taken).rstrip() + nl
    return out, kept, nl


def drop_inline_aggregators(config_path) -> tuple[bool, str]:
    """The other half of the migration: delete a config's inline ``[[aggregators]]`` block
    and ride the shipped list instead. Returns ``(changed, message)``.

    The counterpart to :func:`fork_aggregators`, and the right answer for most people — a
    block that merely mirrors what we ship buys nothing and costs every board added later.
    Refused if anything would be LOST (a board you have that the shipped file doesn't, or
    one whose patterns you changed), because that is a fork wearing a deletion's clothes.
    Gaining boards is fine and is reported, since that is the entire point.
    """
    config_path = Path(config_path)
    local, shipped = aggregator_sources(config_path.parent)
    original = config_path.read_text(encoding="utf-8")
    parsed = tomllib.loads(original)
    if "aggregators" not in parsed:
        return False, f"{config_path.name}: no inline [[aggregators]] block to drop."
    if not shipped.exists():
        return False, (f"{shipped}: missing — dropping the block would leave no aggregator "
                       f"list at all.")
    inline = parse_aggregators(parsed.get("aggregators"), str(config_path))
    shipped_aggs = parse_aggregator_file(shipped)
    mine = dict(_aggregator_signature(inline))
    theirs = dict(_aggregator_signature(shipped_aggs))
    lost = sorted(n for n, sig in mine.items() if theirs.get(n) != sig)
    if lost:
        return False, (
            f"{config_path.name}: refused — {lost} would be lost (missing from "
            f"{shipped.name}, or configured differently there). Run "
            f"`./ingest.sh --forkaggregators` to keep your version instead, or send those "
            f"boards upstream so everyone gets them.")
    gained = sorted(set(theirs) - set(mine))

    _moved, kept_text, _nl = _lift_aggregator_block(original)
    try:
        kept_parsed = tomllib.loads(kept_text)
    except tomllib.TOMLDecodeError as e:
        return False, f"{config_path}: refused — the result would not parse as TOML ({e})."
    if "aggregators" in kept_parsed:
        return False, f"{config_path}: refused — an [[aggregators]] block would be left behind."
    altered = {k: v for k, v in parsed.items()
               if k != "aggregators" and kept_parsed.get(k) != v}
    if altered:
        return False, f"{config_path}: refused — the removal would alter {sorted(altered)}."
    if local.exists():
        return False, (f"{local} already exists, so it — not the shipped file — would be "
                       f"your list. Delete it first if you meant to ride upstream.")

    tmp = config_path.with_name(config_path.name + ".tmp")
    try:
        tmp.write_text(kept_text, encoding="utf-8")
        osdeps.replace(tmp, config_path)
    except OSError as e:
        with contextlib.suppress(OSError):
            tmp.unlink()
        return False, f"{config_path}: could not write ({e}); nothing was changed."
    extra = f" You also pick up {gained}." if gained else ""
    return True, (f"Removed the inline [[aggregators]] block from {config_path.name}; the "
                  f"list now comes from {shipped.name}, so boards added upstream reach you "
                  f"on a pull.{extra}")


def fork_aggregators(config_path) -> tuple[bool, str]:
    """Give the user their own aggregator list. Returns ``(changed, message)``.

    Two entry states, one command, because from where the user stands they are the same
    wish ("let me edit this list"):

    * ``config.toml`` still holds an inline ``[[aggregators]]`` block — the pre-split shape,
      which the loader now refuses. The block is MOVED out, comments and layout intact.
    * No inline block — the shipped defaults are simply copied.

    Verify-before-write in the move case, the same stance as :func:`split_lenses`: both
    files must re-parse, the forked list must come out identical to the inline one, and
    nothing else may have travelled with it. A half-done move here is expensive in a way
    that isn't obvious — silently dropping a board un-badges its whole backlog and starts
    feeding "(posted via …)" to the scorer again.

    A move whose result is identical to the shipped file says so and declines: that user
    wants the block *deleted*, not forked, or they opt out of every future board for no
    gain.
    """
    config_path = Path(config_path)
    local, shipped = aggregator_sources(config_path.parent)
    if local.exists():
        return False, f"{local}: already yours; edit it directly (nothing to do)."

    original = config_path.read_text(encoding="utf-8")
    parsed = tomllib.loads(original)
    shipped_aggs = parse_aggregator_file(shipped) if shipped.exists() else ()

    if "aggregators" not in parsed:
        if not shipped.exists():
            return False, (f"{shipped}: missing, and {config_path.name} has no "
                           f"[[aggregators]] block to move — nothing to fork.")
        local.write_text(shipped.read_text(encoding="utf-8"), encoding="utf-8")
        return True, (f"Copied {shipped.name} to {local}. It is yours now: the whole list "
                      f"comes from it, so boards added upstream won't reach you until you "
                      f"merge them in. Delete it to go back to the shipped list.")

    inline = parse_aggregators(parsed.get("aggregators"), str(config_path))
    if _aggregator_signature(inline) == _aggregator_signature(shipped_aggs):
        return False, (
            f"{config_path.name}'s [[aggregators]] block is identical to the shipped "
            f"{shipped.name} — delete the block instead of forking it. Then boards added "
            f"upstream reach you automatically; a fork would freeze you at today's list "
            f"for no difference.")

    moved_lines, kept_text, nl = _lift_aggregator_block(original)
    banner = (f"# Your own aggregator list, forked from {shipped.name}. This file is the"
              f"{nl}# WHOLE list — the shipped one is no longer read at all.{nl}{nl}")
    fork_text = banner + "".join(moved_lines).strip() + nl

    try:
        kept_parsed = tomllib.loads(kept_text)
        fork_parsed = tomllib.loads(fork_text)
    except tomllib.TOMLDecodeError as e:
        return False, f"{config_path}: refused — the move would not parse as TOML ({e})."
    if strays := sorted(k for k in fork_parsed if k != "aggregators"):
        return False, (f"{config_path}: refused — {strays} would travel into "
                       f"{local.name} along with the aggregators.")
    if _aggregator_signature(parse_aggregators(fork_parsed.get("aggregators"), str(local))) \
            != _aggregator_signature(inline):
        return False, (f"{config_path}: refused — the moved list isn't identical to the "
                       f"one in place.")
    if "aggregators" in kept_parsed:
        return False, (f"{config_path}: refused — an [[aggregators]] block would be left "
                       f"behind, which the loader rejects.")
    lost = {k: v for k, v in parsed.items()
            if k != "aggregators" and kept_parsed.get(k) != v}
    if lost:
        return False, (f"{config_path}: refused — the move would alter {sorted(lost)}.")

    tmp = config_path.with_name(config_path.name + ".tmp")
    try:
        local.write_text(fork_text, encoding="utf-8")
        tmp.write_text(kept_text, encoding="utf-8")
        osdeps.replace(tmp, config_path)
    except OSError as e:
        with contextlib.suppress(OSError):
            tmp.unlink()
        return False, f"{config_path}: could not write ({e}); nothing was changed."
    return True, (f"Moved {len(inline)} aggregator(s) out of {config_path.name} into "
                  f"{local}. That file is now the whole list — the shipped "
                  f"{shipped.name} is no longer read, so boards added upstream won't "
                  f"reach you until you merge them in.")


# ── --trimdefaults migrator ──────────────────────────────────────────────────────────────

# A `key = value` assignment at the start of a line (any indent). Used to delete whole lines
# from a config, so it deliberately does NOT match a commented-out one: a `#` line is the
# user's note about a setting, not the setting.
_ASSIGN_RE = re.compile(r"^\s*(?P<key>[A-Za-z0-9_-]+)\s*=")


def _strip_keys(text: str, keys: set[tuple[str, str]], nl: str) -> str:
    """Delete the lines assigning ``keys`` (as ``(stanza, key)`` pairs) from a TOML file.

    Line-wise, tracking the current table header, because the alternative — parse, mutate,
    re-emit — would delete every comment in the file, and in this project the comments ARE
    the documentation. A blank line left where the assignment was is harmless; a comment
    above it is the user's and stays.
    """
    out, stanza = [], ""
    for line in text.splitlines(keepends=True):
        if m := _HEADER_RE.match(line):
            stanza = m.group("name").split(".")[0]
        elif (a := _ASSIGN_RE.match(line)) and (stanza, a.group("key")) in keys:
            continue
        out.append(line)
    return "".join(out).rstrip() + nl


def trim_defaults(config_path) -> tuple[bool, str]:
    """Remove keys from ``config.toml`` that merely restate the shipped default.

    Returns ``(changed, message)``. The message names every key removed and its value,
    because the removal **reinterprets** it: afterwards "I deliberately chose this" and "I
    never touched it" are the same file, and a value you meant to pin needs re-adding on
    purpose. That is the intended trade — it is how a later improvement to a default reaches
    you — but it should never happen silently.

    Verify-before-write, the same stance as :func:`split_lenses` and
    :func:`drop_inline_aggregators`: the result must re-parse and must produce a byte-equal
    effective config, or nothing is written. A backup goes to ``config.toml.backup`` first —
    `.backup` is gitignored, whereas the obvious `.bak` is **not**, and this file holds API
    tokens.
    """
    config_path = Path(config_path)
    original = config_path.read_text(encoding="utf-8")
    parsed = tomllib.loads(original)
    shipped = load_shipped_defaults(config_path.parent)

    # Only ever (stanza, key) pairs the shipped file itself declares — so a collection, or
    # anything else the defaults have no opinion about, is unreachable from here.
    flat_user = _flatten_basics(parsed, config_path)
    redundant: dict[tuple[str, str], object] = {}
    for stanza, body in shipped.items():
        if not isinstance(body, dict):
            continue
        for key, dval in body.items():
            uval = (flat_user.get(key) if stanza == "basics"
                    else (flat_user.get(stanza) or {}).get(key))
            if uval is not None and uval == dval:
                redundant[(stanza, key)] = uval
    if not redundant:
        return False, (f"{config_path.name}: nothing to trim — every setting in it either "
                       f"differs from the shipped default or has none.")

    nl = "\r\n" if original.startswith("\r\n") or "\r\n" in original[:200] else "\n"
    trimmed = _strip_keys(original, set(redundant), nl)

    before = overlay_defaults(_flatten_basics(shipped, config_path),
                              _flatten_basics(parsed, config_path))
    try:
        after_parsed = tomllib.loads(trimmed)
    except tomllib.TOMLDecodeError as e:
        return False, f"{config_path}: refused — the result would not parse as TOML ({e})."
    after = overlay_defaults(_flatten_basics(shipped, config_path),
                             _flatten_basics(after_parsed, config_path))
    if after != before:
        lost = sorted(set(before) - set(after))
        altered = sorted(k for k in set(before) & set(after) if before[k] != after[k])
        return False, (f"{config_path}: refused — trimming would change the effective config "
                       f"(lost: {lost or 'none'}; altered: {altered or 'none'}).")

    backup = config_path.with_name(config_path.name + ".backup")
    tmp = config_path.with_name(config_path.name + ".tmp")
    try:
        backup.write_text(original, encoding="utf-8")
        tmp.write_text(trimmed, encoding="utf-8")
        osdeps.replace(tmp, config_path)
    except OSError as e:
        with contextlib.suppress(OSError):
            tmp.unlink()
        return False, f"{config_path}: could not write ({e}); nothing was changed."

    lines = "\n".join(f"  {s}.{k} = {v!r}" for (s, k), v in sorted(redundant.items()))
    return True, (
        f"Removed {len(redundant)} key(s) from {config_path.name} now covered by "
        f"{DEFAULTS_SHIPPED}:\n{lines}\n"
        f"Re-add any you meant to PIN — a pinned value won't change when the shipped default "
        f"does. Previous file saved as {backup.name}.")


# ── Writing a key back (the editable settings page) ───────────────────────────────────────
#
# Line-wise, like `_strip_keys` and app.py's alias writer, and for the same reason: parse →
# mutate → re-emit would delete every comment in the file, and in this project the comments
# ARE the documentation. What's new here is that this writer has to survive a real lens file,
# where `[viability].prompt` is a multi-line triple-quoted block full of English prose — so a scanner
# that only looked at one line at a time would mistake a sentence inside the prompt for an
# assignment, and would replace the opening line of the block while leaving its body behind.
#
# The safety argument is NOT that this is incapable of mangling a file; it is that every
# caller runs `verify_candidate` on the result and compares the reloaded config key-for-key
# before anything is written. A mangling edit is refused, not prevented.

# `key = ` at the start of a line. Deliberately not anchored to a value: the value may be on
# the next line (a triple-quoted block) and may be anything at all.
# A key may be bare or QUOTED. The quoted form is not exotic: it is the only way to write a
# key with a space in it, which is exactly what the open-ended maps in this app hold —
# `"Amazon Web Services (AWS)" = "Amazon"` in [company_aliases], and the feed labels in
# [labels]. A bare-key-only pattern made those invisible to `assignment_spans`, so `set_keys`
# INSERTED a second line for a key that was already there and produced a file tomllib then
# refused to parse ("Cannot overwrite a value") — silently, since nothing re-read the result.
_ASSIGN_LINE_RE = re.compile(
    r"""^(?P<indent>[ \t]*)(?P<key>"[^"]*"|'[^']*'|[A-Za-z0-9_-]+)(?P<pad>[ \t]*)=(?P<rest>.*)$""")


def _unquote_key(key: str) -> str:
    """A TOML key as its logical name, quotes stripped. Callers of `set_keys` name a key the
    way they'd say it out loud (`Sirius XM`), not the way the file spells it (`"Sirius XM"`)."""
    if len(key) >= 2 and key[0] == key[-1] and key[0] in "\"'":
        return key[1:-1]
    return key


_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def render_toml_key(key: str) -> str:
    """A logical key name as TOML source — bare when it can be, quoted when it must be."""
    return key if _BARE_KEY_RE.match(key) else toml_basic_string(key)

# A trailing `# …` on an otherwise complete single-line assignment. Applied only to a value
# that cannot contain a `#` unquoted (we re-split on the LAST quote first), so this never
# eats a hash inside a string.
_EOL_COMMENT_RE = re.compile(r"^(?P<value>.*?)(?P<gap>[ \t]+)(?P<comment>#.*)$")

_MULTILINE_DELIMS = ('"""', "'''")


def _unquoted_bracket_delta(s: str) -> int:
    """``[`` minus ``]`` outside of quotes, for finding where a multi-line array ends.

    Quote-aware because a reject-list entry may legitimately contain a bracket, and a naive
    count would then stop consuming the array partway and leave its tail orphaned below the
    replacement — which is a file that no longer parses. Stops at an unquoted ``#``: anything
    after it is a comment.
    """
    depth, quote, i = 0, "", 0
    while i < len(s):
        c = s[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = ""
        elif c in ("'", '"'):
            quote = c
        elif c == "#":
            break
        elif c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
        i += 1
    return depth


def _multiline_delim(rest: str) -> "str | None":
    """The multi-line delimiter a value STARTS with and does not close on the same line."""
    v = rest.strip()
    for d in _MULTILINE_DELIMS:
        if v.startswith(d):
            # `x = """one line"""` opens and closes; only an unterminated one spans lines.
            return None if len(v) >= 2 * len(d) and v.endswith(d) else d
    return None


def assignment_spans(lines: list[str]) -> list[tuple[str, str, int, int]]:
    """Every LIVE assignment in a TOML file, as ``(stanza, key, start, end)`` half-open spans.

    Skips commented-out lines (a `#auto_skip_confidence = "low"` in a real lens file is a note,
    not a setting) and everything inside a multi-line value, which is what keeps a sentence in
    the middle of a prompt from registering as a key. `end` is one past the assignment's last
    line, so a triple-quoted block's span covers the whole block and replacing it replaces all
    of it.

    Public (no underscore) because the array-of-tables helpers and the tests both need it, and
    because "which lines is this key" is the one question the whole writer is built on.
    """
    spans: list[tuple[str, str, int, int]] = []
    stanza = ""
    i = 0
    while i < len(lines):
        line = lines[i]
        if m := _HEADER_RE.match(line):
            stanza = m.group("name").split(".")[0]
            i += 1
            continue
        if line.lstrip().startswith("#"):
            i += 1
            continue
        if a := _ASSIGN_LINE_RE.match(line.rstrip("\r\n")):
            start = i
            rest = a.group("rest")
            if delim := _multiline_delim(rest):
                i += 1
                while i < len(lines) and delim not in lines[i]:
                    i += 1
                i = min(i + 1, len(lines))      # include the closing delimiter line
            elif (depth := _unquoted_bracket_delta(rest)) > 0:
                # A multi-line array — the shape these files use for a reject-list. Consume
                # through the closing bracket, or a replacement orphans the entries below it.
                i += 1
                while i < len(lines) and depth > 0:
                    depth += _unquoted_bracket_delta(lines[i])
                    i += 1
            else:
                i += 1
            spans.append((stanza, _unquote_key(a.group("key")), start, i))
            continue
        i += 1
    return spans


def encode_toml_value(value: object) -> str:
    """One config value as TOML source text.

    A string containing a newline becomes a triple-quoted block, because that is the shape these files
    already use for prompts and the shape a human would hand-write — a 5,000-character prompt
    emitted as one escaped single-line string is technically valid and unreadable, and this
    file is still meant to be editable by hand.
    """
    if isinstance(value, bool):                 # before int: bool IS an int in Python
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, (list, tuple)):
        items = [encode_toml_value(v) for v in value]
        # One entry inline, several one-per-line — which is the style these files already
        # use (`reject_domains = ["join.com"]` beside a six-line `reject_companies`), and the
        # style the reject-list's own comment argues for as the list grows. Matching it means
        # re-writing a list you didn't change comes out near-identical instead of collapsing
        # six lines into one and showing up as a diff nobody asked for.
        if len(items) <= 1:
            return "[" + ", ".join(items) + "]"
        body = "".join(f"\n     {it}," for it in items)
        return "[" + body + "\n ]"
    s = str(value)
    if "\n" not in s:
        return toml_basic_string(s)
    # A literal `"""` inside the text would close the block early, and a trailing `"` would
    # merge with the closing delimiter — escape both rather than silently emitting bad TOML.
    body = s.replace("\\", "\\\\").replace('"""', '\\"\\"\\"')
    if body.endswith('"'):
        body = body[:-1] + '\\"'
    # TOML strips the newline immediately after the opening delimiter, so adding one is what
    # makes the block start on its own line — the shape every prompt in these files has.
    #
    # The CLOSING end is where this goes wrong invisibly, because the newline BEFORE the
    # delimiter is part of the value. Emitting one unconditionally was a real bug: a value
    # already ending in a newline (which every prompt does) came back with an extra one, and
    # for `prompt` a changed value means a changed scoring hash.
    #
    # Both branches below produce the CORRECT value; they differ only in text. The point of
    # the first is that the common case stays the shape a human wrote — appending a
    # line-continuation `\` to a prompt that already ends in a newline would be a stray
    # backslash line in a file people still edit by hand. The `\` is needed only when the
    # value does NOT end in a newline, where it tells TOML to drop the one before the
    # delimiter.
    if body.endswith("\n"):
        return f'"""\n{body}"""'
    return f'"""\n{body}\\\n"""'


def _render_assignment(key: str, encoded: str, *, indent: str = "", pad: str = " ",
                       comment: str = "", gap: str = "  ", nl: str = "\n") -> str:
    """One `key = value` line (or block), keeping the old line's spacing and EOL comment.

    A comment cannot ride on the opening line of a triple-quoted block — it would become part
    of the
    string — so when the new value is multi-line the comment moves to its own line ABOVE.
    Dropping it instead would quietly delete something the user wrote.
    """
    head = f"{indent}{key}{pad}= "
    if "\n" in encoded:
        above = f"{indent}{comment}{nl}" if comment else ""
        return above + head + encoded.replace("\n", nl) + nl
    tail = f"{gap}{comment}" if comment else ""
    return head + encoded + tail + nl


def _split_eol_comment(rest: str) -> tuple[str, str, str]:
    """A single-line assignment's ``(value, gap, comment)``.

    The comment is only recognised after the value's last quote, so a `#` inside a string
    stays in the string. An unquoted value (a number, a bool, a bare array) has no such
    protection and is split on the first ` #`, which is correct for those.
    """
    body = rest.rstrip("\r\n")
    last_quote = max(body.rfind('"'), body.rfind("'"))
    head, tailpos = ("", 0) if last_quote < 0 else (body[:last_quote + 1], last_quote + 1)
    if m := _EOL_COMMENT_RE.match(body[tailpos:]):
        return head + m.group("value"), m.group("gap"), m.group("comment")
    return body, "", ""


def set_keys(text: str, changes: dict[tuple[str, str], "str | None"], nl: str = "\n",
             *, within: "tuple[int, int] | None" = None) -> str:
    """``text`` with each ``(stanza, key)`` set to an encoded value, or deleted when None. Pure.

    Three cases per key, in order: the assignment exists (replace it in place, keeping its
    indent, its `=` alignment and any trailing comment); the stanza exists but the key doesn't
    (insert after the stanza's last assignment, so new keys join their siblings rather than
    landing past a long prompt); neither exists (append the stanza at the end of the file).

    ``within`` confines the whole operation to a line range, which is what lets the
    array-of-tables helpers reuse this for one `[[tasks]]` entry without a second
    implementation: the same "find the span, replace or insert" logic, bounded.

    Everything outside the touched lines is byte-identical, comments included.
    """
    lines = text.splitlines(keepends=True)
    lo, hi = within if within else (0, len(lines))
    found = [(s, k, a, b) for s, k, a, b in assignment_spans(lines) if lo <= a < hi]
    # An array of tables repeats its keys — a lens file has `name` once per [[tasks]] entry.
    # Keying spans by (stanza, key) would silently keep only the LAST, so "set the feed label"
    # would edit whichever entry happened to come last and leave the others alone. Refused
    # rather than guessed: the caller means ONE entry and must say which, via `within`.
    seen: dict[tuple[str, str], int] = {}
    for s, k, _a, _b in found:
        seen[(s, k)] = seen.get((s, k), 0) + 1
    if dupes := sorted(key for key, n in seen.items() if n > 1 and key in changes):
        raise ConfigError(
            f"{dupes} appear more than once in this range — that is an array of tables, so "
            f"pass `within=` the one entry you mean rather than letting the last win.")
    # Highest line first, so each edit's indices stay valid for the ones not yet applied.
    spans = {(s, k): (a, b) for s, k, a, b in found}
    pending = dict(changes)
    for (stanza, key), (a, b) in sorted(spans.items(), key=lambda kv: -kv[1][0]):
        if (stanza, key) not in pending:
            continue
        encoded = pending.pop((stanza, key))
        if encoded is None:
            lines[a:b] = []
            # Deleting shrinks the range an insert is confined to, exactly as replacing does.
            # Adjusting on only one of the two paths is a bug with no visible symptom: the
            # file stays valid TOML, and the new key simply lands in the NEXT entry.
            hi -= b - a
            continue
        m = _ASSIGN_LINE_RE.match(lines[a].rstrip("\r\n"))
        if b - a > 1:                            # was a block: no EOL comment to preserve
            value, gap, comment = "", "  ", ""
        else:
            value, gap, comment = _split_eol_comment(m.group("rest"))
        # The key AS WRITTEN, not re-rendered: that preserves the file's own spelling
        # (single vs double quotes, a quoted key that didn't need to be) on a line the user
        # is not asking to restyle.
        lines[a:b] = [_render_assignment(m.group("key"), encoded, indent=m.group("indent"),
                                         pad=m.group("pad") or " ", comment=comment,
                                         gap=gap or "  ", nl=nl)]
        # Replacing a 48-line prompt with one line moves every line below it — including the
        # end of the range an insert is confined to. `lo` is safe (edits are all at or after
        # it) but `hi` is not, and a stale `hi` puts a new key outside the entry the caller
        # said to stay inside. Edits run highest-first, so accumulating the delta is exact.
        hi += 1 - (b - a)
    if not pending:
        return "".join(lines)

    # Insert what's left. Grouped by stanza so two new keys in one table arrive together.
    by_stanza: dict[str, list[tuple[str, str]]] = {}
    for (stanza, key), encoded in pending.items():
        if encoded is not None:                  # deleting an absent key is already done
            by_stanza.setdefault(stanza, []).append((key, encoded))
    for stanza, items in by_stanza.items():
        rendered = [_render_assignment(render_toml_key(k), v, nl=nl) for k, v in items]
        here = [(a, b) for s, _k, a, b in assignment_spans(lines)
                if s == stanza and lo <= a < hi]
        # After the last SINGLE-LINE assignment, not simply the last one. In a real lens file
        # the final assignment in [viability] is a 48-line prompt block, so "after the last"
        # drops a new `effort = "medium"` below a wall of prose, nowhere near the short keys
        # it belongs with. Falls back to the end of the stanza when every assignment is a
        # block (or there are none but the header exists).
        if short := [b for a, b in here if b - a == 1]:
            at = max(short)
        elif here:
            at = max(b for _a, b in here)
        else:
            at = None
        if at is not None:
            lines[at:at] = rendered
            continue
        header = next((i for i, name, _arr in header_lines(lines)
                       if name.split(".")[0] == stanza and lo <= i < hi), None)
        if header is not None:
            lines[header + 1:header + 1] = rendered
        else:
            if lines and not lines[-1].endswith(("\n", "\r")):
                lines[-1] += nl
            lines += [nl, f"[{stanza}]{nl}"] + rendered
    return "".join(lines)


def strip_empty_stanza(text: str, stanza: str) -> str:
    """``text`` with ``[stanza]`` removed if it now holds nothing. Pure; a no-op otherwise.

    The same call the alias writer makes for the same reason: an empty `[labels]` is valid
    TOML and changes no behaviour, but it reads as "there is something here" on a page whose
    entire job is saying what is configured — and the next person to open the file has to
    work out whether an empty table means something. Deleting the last entry should leave no
    trace of the table, exactly as never having had one.

    Only a single-bracket stanza, and only when the parse says it is empty: an array of
    tables has no such state (an entry is either there or it isn't), and an unparseable file
    is left alone for the caller's verify step to refuse.
    """
    lines = text.splitlines(keepends=True)
    try:
        if tomllib.loads(text).get(stanza) != {}:
            return text
    except tomllib.TOMLDecodeError:
        return text
    heads = header_lines(lines)
    start = next((i for i, name, is_array in heads
                  if name == stanza and not is_array), None)
    if start is None:
        return text
    end = next((i for i, _n, _a in heads if i > start), len(lines))
    while end > start + 1 and not lines[end - 1].strip():
        end -= 1
    # Take the blank line above the header too, so the gap doesn't widen where it used to be.
    while start > 0 and not lines[start - 1].strip():
        start -= 1
    del lines[start:end]
    return "".join(lines)


def effective_snapshot(cfg: "AppConfig") -> dict:
    """Everything a config DECIDES, flattened for key-for-key comparison before/after a write.

    Built from the declared files (`raw_canonical` / `Search.own`) plus the shared globals,
    deliberately NOT from `Search.config`: `_apply_resume` rewrites the viability prompt there
    to fold the whole resume in, so two loads of the same files differ there whenever the
    resume file is re-read. Comparing the declared side answers the question a save actually
    asks — "did I change anything other than what I meant to?".
    """
    snap: dict = {f"shared.{k}": v for k, v in cfg.shared.items() if k != "searches"}
    snap["searches"] = [s.id for s in cfg.searches]
    # The board list is part of what a config DECIDES (it drives the masked-employer badge,
    # the Masked filter, the unmask lookup and the scorer's "posted via" note), so an edit
    # that moved it without being asked to must be refusable. Names only: the extraction
    # patterns are compiled regexes, which do not compare usefully, and the editor does not
    # touch them.
    snap["aggregators"] = [a.name for a in cfg.aggregators]
    for s in cfg.searches:
        for stanza, body in (s.own or {}).items():
            if isinstance(body, dict):
                for key, val in body.items():
                    snap[f"{s.id}.{stanza}.{key}"] = val
            else:
                snap[f"{s.id}.{stanza}"] = body
    return snap


def verify_candidate(canonical_path, candidates: "dict[Path, str]",
                     expect_changed: "set[str] | None" = None) -> tuple[bool, str]:
    """Would these replacement file texts load, and change only what was intended?

    Returns ``(ok, message)`` and touches nothing. Two checks, and the second is the one that
    earns its keep: the candidate must LOAD (every ``ConfigError`` the real loader can raise,
    not just a TOML syntax error), and the resulting config must differ from the current one
    in exactly ``expect_changed`` — so a writer bug that mangled an unrelated key, dropped a
    search, or re-ordered a list is refused rather than written and discovered later.

    Pass ``expect_changed=None`` to skip the second check (a caller that is adding a whole
    search can't enumerate its keys in advance).
    """
    canonical_path = Path(canonical_path)
    try:
        before = effective_snapshot(load_config(canonical_path))
    except ConfigError as e:
        return False, f"refused: the config does not currently load ({e})"
    try:
        after = effective_snapshot(load_config(canonical_path, candidates))
    except ConfigError as e:
        return False, f"refused: the edit would not load — {e}"
    if expect_changed is None:
        return True, ""
    moved = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
    if unexpected := sorted(moved - expect_changed):
        return False, (f"refused: the edit would also change {unexpected}, which nothing asked "
                       f"for. Nothing was written.")
    return True, ""


def write_config_atomically(path, text: str) -> "str | None":
    """Back up ``path``, then replace it with ``text``. Returns an error message, or None.

    Backup suffix is `.backup`, which `.gitignore` already covers — the obvious `.bak` is
    **not** covered, and these files hold API tokens. Temp-then-rename so a full disk surfaces
    at flush/close and the rename never happens, leaving the live file untouched; the
    half-written temp is removed so a later retry can't inherit a stale one and so nothing
    litters a directory people read by hand.
    """
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    try:
        if path.exists():
            path.with_name(path.name + ".backup").write_text(
                path.read_text(encoding="utf-8"), encoding="utf-8")
        tmp.write_text(text, encoding="utf-8")
        osdeps.replace(tmp, path)
    except OSError as e:
        with contextlib.suppress(OSError):
            tmp.unlink()
        return f"could not write {path.name} ({e}); nothing was changed."
    return None


# ── First run ─────────────────────────────────────────────────────────────────────────────
# Writing the FIRST config.toml, for an install that has none. Pure; the wizard route does the
# reading, verifying and writing, exactly as the create-a-search route does.


def verify_bootstrap(canonical_path, candidates: "dict[Path, str]") -> tuple[bool, str]:
    """Would these replacement file texts LOAD? The first-run half of `verify_candidate`.

    `verify_candidate` refuses outright when the current config does not load — "refused: the
    config does not currently load" — which is every single step of the first-run wizard, by
    construction. Its value is the comparison against a working baseline, so weakening it with
    a flag would invite that flag being passed on the ordinary editing paths where the
    comparison IS the point. This is the same second check with ``before`` omitted, because
    there is nothing to protect yet: a config that does not load has no keys an edit could
    silently mangle.

    So the narrowness is the whole design. It answers one question, it is only useful while
    there is no config, and a caller that has a working baseline should be using
    `verify_candidate` and getting the stronger answer.

    Note what this does NOT do: the first two wizard steps write a config that deliberately
    still fails to load (credentials but no `[[searches]]` yet), so they cannot use even this
    — they verify that the candidate re-parses as TOML and that the key round-trips. Only the
    step that creates the first search produces a loadable config, and that one gets this.
    """
    canonical_path = Path(canonical_path)
    try:
        load_config(canonical_path, candidates)
    except ConfigError as e:
        return False, f"refused: that would not load — {e}"
    return True, ""


_BOOTSTRAP_PROBE_ID = "bootstrapprobe"


def bootstrap_config(path) -> AppConfig:
    """The globals an UNCONFIGURED install resolves to, as an `AppConfig` with no searches.

    The first-run wizard's third step renders the same draft-lens tab the settings page's
    "New search" renders, through the same `_draft_search` / `_lens_resolved` / `plan_changes`
    helpers — and every one of them takes an `AppConfig`. There isn't one yet, by definition.

    This produces it by asking the REAL loader, with a synthetic `[[searches]]` entry and a
    synthetic lens file supplied as candidates, and then dropping the search. Hand-building an
    `AppConfig` instead is the obvious alternative and is the wrong one: `load_config` flattens
    `[basics]`, overlays `config.toml.DEFAULT` two levels deep, resolves the pinned paths
    against the config's own directory, and loads the aggregator list from whichever of three
    files owns it. A second copy of that would drift, and the settings page's entire claim is
    that the cascade it displays is the cascade the app uses.

    Nothing is written and nothing is read from `searches/`: both texts are candidates, which
    is the same mechanism `verify_candidate` already relies on to check a lens file that has
    deliberately not been written yet.

    The returned config is NOT interchangeable with a loaded one — `searches` is empty, which
    no real config may be — so it is for rendering a draft and for nothing else. Three fields
    are narrowed back for the same reason, because each would otherwise report the probe as
    though the user had written it: `source_files` (the probe lens does not exist, and a watch
    list naming it is a lie about the filesystem) and `raw_canonical`'s `searches` key, which
    is what the settings page reads to answer "what does this FILE say?".
    """
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        # No file yet (step one has not run). The skeleton is what the wizard is about to
        # write anyway, so the globals resolve exactly as they will a moment from now.
        text = new_canonical_text(path.parent)
    rel = f"searches/{_BOOTSTRAP_PROBE_ID}.toml"
    probe = path.parent / rel
    cfg = load_config(path, {
        path: text + manifest_entry_text(_BOOTSTRAP_PROBE_ID, "probe", rel),
        probe: "[viability]\n",
    })
    raw = {k: v for k, v in (cfg.raw_canonical or {}).items() if k != "searches"}
    return dataclass_replace(cfg, searches=[], source_files=[path], raw_canonical=raw)


def new_canonical_text(config_dir, nl: str = "\n") -> str:
    """The commented SKELETON for a brand-new `config.toml`: a banner, ``[basics]``, and the two
    pinned paths — the only values it declares.

    `new_lens_text`'s shape and both of its reasons. The values are not here — the wizard
    composes them on top with `set_keys`, the same primitive every other editor uses, which is
    also why ``[basics]`` is the LAST line: `set_keys` inserts a key it cannot find after the
    stanza's last assignment and, failing that, directly under the header, so what the form
    collected lands below the banner rather than spliced into the middle of the prose
    explaining the file. A stanza that does not exist yet (`[ai]`, when the scoring key is
    offered) is appended at the end, which is why only this one needs to be here.

    **The bare ``[basics]`` header is load-bearing and is not decoration.** With no `[basics]`
    table, `_flatten_basics` takes its bare-top-level-key fallback and PRINTS a deprecation
    telling you to run `ingest.py --fixbasics` — so a brand-new install would be advised, on
    its first screen, to migrate a file it has never written. An empty file does not silence
    it; this line does. It is `print`ed rather than raised, so nothing else would ever notice
    it coming back, and `tests/test_setup_mode.py` asserts on exactly that.

    **`db_path` and `uploads_dir` are written from the very first write**, and that is the one
    deliberate exception to "declare nothing". They name WHERE THE DATA IS, and for them absence
    is the hazard rather than the healthy state (see `undeclared_pinned_paths`): left out, the
    first page after setup greeted every new install with the "Write it down" notice, asking
    them to fix a file the app had written for them seconds earlier. The values are the SHIPPED
    ones, verbatim — exactly what `materialize_pinned_paths` would write — so the resolved paths
    are identical to inheriting them, and nothing about where the data goes changes. Read from
    the shipped file beside the config (``config_dir``) rather than passed in, so no caller can
    write a different value; a missing `.DEFAULT` is the loader's own hard error, same as
    everywhere else. They sit directly under the header so the wizard's later `set_keys`
    inserts land after them, below the banner.

    `config.toml.example` stays the hand-editor's template and is not what this replaces: that
    file teaches the shape, with every optional stanza commented out beside its prose. This
    writes a working file for someone who is never going to open it.
    """
    shipped = load_shipped_defaults(config_dir).get("basics") or {}
    pinned = [f"{k} = {encode_toml_value(shipped[k])}" for k in PINNED_PATH_KEYS if k in shipped]
    stamp = date.today().isoformat()
    return nl.join([
        "# ─────────────────────────────────────────────────────────────────────────────",
        f"# jobsearch — system config, created {stamp} by the first-run setup.",
        "#",
        "# This file is 'how the app works': your Apify credentials, the AI engine, and",
        "# the [[searches]] list at the bottom naming each search's own file. How ONE",
        "# search works — who you are, what you want, which feeds bring jobs in — lives",
        "# in searches/<id>.toml instead, and the split is enforced both ways as a",
        "# startup error.",
        "#",
        "# Anything NOT written below comes from config.toml.DEFAULT, which ships with",
        "# the app and which the app READS, so this file only ever holds what you",
        "# actually chose. Deleting a line here is how you go back to the shipped value;",
        "# copying one in freezes you against every later improvement to it.",
        "#",
        "# The one exception is the two paths under [basics] below, which say where",
        "# your data lives. They are written out on purpose, so that a later change",
        "# to the shipped default can never quietly point this install at an empty",
        "# database somewhere else.",
        "#",
        "# All of it is editable from the settings page — you should not need to come",
        "# back here. For the full reference see docs/configuration.md, and for a",
        "# hand-written example with every stanza explained, config.toml.example.",
        "# ─────────────────────────────────────────────────────────────────────────────",
        "",
        "[basics]",
        *pinned,
    ]) + nl


# ── Creating a search ─────────────────────────────────────────────────────────────────────
# Two files, and the ORDER they are written in is the same rule `split_lenses` follows: the
# lens file first, the manifest entry second. An orphan lens file is harmless — nothing reads
# a file no `[[searches]]` entry points at — while a manifest naming a file that isn't there
# is a config that will not load, which on a cron box means ingest stops until someone looks.
# Both candidate texts go through ONE `verify_candidate` before either is written, so a
# half-created search is not a state that exists.


# Names Windows reserves for devices: `con.toml` can't be created there, whatever the
# extension. Checked on every OS so a config written on a Mac still works when copied to one.
WINDOWS_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
     *(f"lpt{i}" for i in range(1, 10))})


def validate_new_search_id(search_id: str, existing: "set[str] | frozenset[str]") -> "str | None":
    """Why this id can't be used, or None. Pure, so every refusal is testable as a sentence.

    The charset is the loader's own `SEARCH_ID_RE`, not a looser one: a search_id is not just
    a database key — it names a file on disk, rides in a URL query string, and becomes an HTML
    element id for the settings tab. The reserved value is checked here too, because
    `__default__` is the tag `ensure_job_search_state` stamps on pre-split rows and a live
    search wearing it would silently adopt them.
    """
    search_id = (search_id or "").strip()
    if not search_id:
        return "A short id is required — it names this search's file and tags all its jobs."
    if not SEARCH_ID_RE.fullmatch(search_id):
        return (f"{search_id!r} won't do: letters, digits, underscore and hyphen only. It "
                f"becomes a filename, a web address and a database key.")
    if search_id == DEFAULT_SEARCH_ID:
        return f"{DEFAULT_SEARCH_ID!r} is reserved for jobs that predate per-search tracking."
    if search_id.lower() in WINDOWS_RESERVED_NAMES:
        return (f"{search_id!r} won't do: Windows reserves that name for a device, so its "
                f"file couldn't be created there. Refused everywhere, so a config can move "
                f"between machines.")
    if search_id in existing:
        return f"You already have a search called {search_id!r}."
    return None


def new_lens_text(search_name: str, nl: str = "\n",
                  origin: str = "the settings page") -> str:
    """The commented SKELETON for a brand-new search: a banner and a bare ``[viability]``.

    The values are not here. The create route composes them on top of this with ``set_keys``
    and ``append_table_entry`` — the same two primitives the per-field and per-feed editors
    use — so a setting is encoded one way in this codebase rather than two. That is also why
    ``[viability]`` is the LAST line: ``set_keys`` inserts a key it can't find after the
    stanza's last assignment and, failing that, directly under the header, so everything the
    form collected lands below the banner rather than in the middle of it.

    What this file must never acquire is a shipped default written out as though the user had
    chosen it. The page would then report it `set` rather than `default`, `--trimdefaults`
    would offer to remove it, and the search would be frozen against every later improvement
    to that value — `settings_write.new_lens_keys` prunes those before they reach here.

    The comments are the deliverable. Someone who opens this file months later needs to know
    what belongs in it and what does not. ``origin`` is part of that: the same provenance rule
    the alias writer's dated EOL comment follows — "created from the settings page" and
    "created from first-run setup" are different facts about a file, and months later the
    banner is the only place either is recorded.
    """
    stamp = date.today().isoformat()
    return nl.join([
        "# ─────────────────────────────────────────────────────────────────────────────",
        f"# {search_name} — created {stamp} from {origin}.",
        "#",
        "# Everything specific to THIS search lives here: who you are and what you want",
        "# ([viability]), which Apify feeds bring jobs in ([[tasks]]), and what the filter",
        "# bar calls each feed's label ([labels]). Shared settings ([basics], [ai], …) are",
        "# INHERITED from config.toml and are never restated here — a file that holds one",
        "# is a hard error, in both directions.",
        "#",
        "# Anything NOT written below comes from search.toml.DEFAULT, which ships with the",
        "# app, so this file only ever holds what this search actually says. That is why it",
        "# is short: a value copied in here on day one stops following later improvements",
        "# to it.",
        "#",
        "# All of it is editable from this search's own tab on the settings page. For how to",
        "# WRITE a candidate prompt — the wording changes the ratings — see",
        "# search.toml.example. Full reference: docs/configuration.md.",
        "# ─────────────────────────────────────────────────────────────────────────────",
        "",
        "[viability]",
    ]) + nl


def manifest_entry_text(search_id: str, search_name: str, rel: str, nl: str = "\n") -> str:
    """One `[[searches]]` block, column-aligned the way `split_lenses` writes it."""
    return (f"{nl}[[searches]]{nl}"
            f"search_id          = {toml_basic_string(search_id)}{nl}"
            f"search_name        = {toml_basic_string(search_name)}{nl}"
            f"search_config_file = {toml_basic_string(rel)}{nl}")


def search_snapshot_keys(search_id: str, own: dict) -> set[str]:
    """Every `effective_snapshot` key one search contributes, given what its file declares.

    Shared by creating and removing, because they move the SAME set in opposite directions:
    `"searches"` (the manifest list itself) plus one key per declared setting. Written once so
    the two cannot drift — a removal that enumerated its keys differently from the create
    would refuse itself.
    """
    keys = {"searches"}
    for stanza, body in (own or {}).items():
        if isinstance(body, dict):
            keys.update(f"{search_id}.{stanza}.{key}" for key in body)
        else:
            keys.add(f"{search_id}.{stanza}")
    return keys


def expected_new_search_keys(search_id: str, lens_text: str) -> set[str]:
    """The `effective_snapshot` keys creating this search is allowed to move.

    Enumerated rather than passing `expect_changed=None`, which is what a caller adding a
    whole search would otherwise have to do. We GENERATED the lens file, so we know exactly
    what it declares — and keeping the guard means a create that somehow perturbed an existing
    search is still refused.
    """
    return search_snapshot_keys(search_id, tomllib.loads(lens_text) or {})


# ── Removing a search ─────────────────────────────────────────────────────────────────────
# The mirror of creating one, and the write order mirrors it too: the MANIFEST entry goes
# first here, the lens file second. Same rule, same reason — a `[[searches]]` entry naming a
# file that isn't there is a config that will not load, so the entry must be gone before the
# file can be moved aside. (Creating runs the other way for the identical reason.)
#
# What removal deliberately does NOT touch is the database. Every `job_search_state` row,
# every `spend_ledger` row and every ingest bookmark keeps this search's id, which is what
# makes the operation reversible: putting the entry back restores the search exactly —
# statuses, scores, notes, where each feed had got to. "Forget the jobs as well" is a
# genuinely different question (it has to decide what becomes of jobs no other search tracks,
# of their attachments, and of a fuzzy group whose ROOT would be deleted) and is not answered
# here; see TODO.md.


def delete_search_entry(text: str, search_id: str) -> tuple[str, "str | None"]:
    """``(new_text, error)`` with one ``[[searches]]`` entry removed, addressed by its id.

    By ID, where `[[tasks]]` is addressed by INDEX — and the asymmetry is a property of the
    tables, not an inconsistency. A lens file may legally hold two feeds with one name (a bug
    we refuse to create, not one we can pretend absent from a file someone already wrote), so
    a name there is a guard and never an address. A duplicate `search_id` is a hard
    `ConfigError` at load, so in this table the id is unique by construction and addressing by
    it is exact. It is also the only address a caller HAS: the page's remove button knows
    which search it belongs to, not which line of `config.toml` it came from.

    The index is still what does the work, so the stale-page guard still applies — passed as
    `expect_name` against `search_id` so a file that changed underneath is refused rather than
    having its neighbouring search removed.
    """
    lines = text.splitlines(keepends=True)
    index = next((n for n, (entry, _s, _e) in enumerate(table_entry_spans(lines, "searches"))
                  if str(entry.get("search_id") or "") == search_id), None)
    if index is None:
        return text, (f"There is no [[searches]] entry for {search_id!r} any more — it may "
                      f"already have been removed. Reload the page.")
    return delete_table_entry(text, "searches", index,
                              expect_name=search_id, name_key="search_id")


# ── Arrays of tables: one entry at a time ──────────────────────────────────────────────────
# `[[tasks]]` and `[[aggregators]]` are both repeated tables, and both are edited one ENTRY at
# a time — which `set_keys` alone cannot express, because an array of tables repeats its keys
# and "set name" would otherwise mean "set the last entry's name". The missing piece is
# therefore not a second writer but a way to say WHICH entry: these helpers find the entry's
# line span and hand it to `set_keys` as `within=`.
#
# Entries are addressed by INDEX, not by name. Two reasons, and the second is the one that
# matters: a lens file is allowed to contain two feeds with the same name (it is a bug we
# refuse to CREATE, not one we can pretend doesn't exist in a file someone already wrote), and
# an index is the only address that stays unambiguous there. The caller pairs the index with
# the name it believes is there, and `expect_name=` refuses the mismatch — a page rendered
# before a hand-edit then fails loudly instead of deleting the neighbouring feed.


def header_lines(lines: list[str]) -> list[tuple[int, str, bool]]:
    """Every LIVE stanza header, as ``(line index, base name, is_array_of_tables)``.

    "Live" means the same thing it means in :func:`assignment_spans`: a commented-out header
    is a note, and a line that merely LOOKS like a header because it sits inside a
    triple-quoted value is prose. The second is not hypothetical — a viability prompt is a
    wall of user-written text in the same file as ``[[tasks]]``, and a prompt containing a
    bracketed word on a line of its own would otherwise cut an entry in half. The line ranges
    `assignment_spans` already identified as the inside of a value are what makes that cheap:
    the multi-line tracking stays in one place instead of being written a second time here.

    The name is reported in FULL, dots included, because the two questions callers ask of it
    need different halves: "is this the start of an entry?" means the exact name
    (``[[aggregators.extract]]`` starts a sub-table, not a board — reading only the base name
    here made every pattern block look like a board, and the span then parsed as a table
    rather than an array), while "does this header END the entry above?" means the base name,
    since a sub-table belongs inside its parent. Callers split; this reports the fact.
    """
    inside: set[int] = set()
    for _stanza, _key, start, end in assignment_spans(lines):
        inside.update(range(start + 1, end))     # start is the assignment; the rest is value
    out: list[tuple[int, str, bool]] = []
    for i, line in enumerate(lines):
        if i in inside or line.lstrip().startswith("#"):
            continue
        if m := _HEADER_RE.match(line):
            out.append((i, m.group("name"), line.lstrip().startswith("[[")))
    return out


def table_entry_spans(lines: list[str], stanza: str) -> list[tuple[dict, int, int]]:
    """Every ``[[stanza]]`` entry as ``(parsed entry, start, end)``, spans half-open.

    A span runs from its own header to whichever comes first: the next ``[[stanza]]`` header,
    or the next header belonging to a DIFFERENT table. The first bound is what keeps entries
    apart; the second is what keeps an entry's own sub-tables (``[[aggregators.extract]]``)
    inside it while stopping a ``[labels]`` stanza that follows the last ``[[tasks]]`` from
    being swallowed by it — delete-the-last-feed would otherwise delete the label map too.

    Prose BETWEEN two entries belongs to the FIRST, which is right where a note explains the
    entry it sits beneath, and is why a dated provenance comment goes on the entry's own
    `name` line rather than above its header: a comment above entry two lives inside entry
    one's span, and removing one feed must not silently take the next one's explanation with
    it. Prose above the FIRST entry (the file's banner) belongs to no entry and is never
    touched.

    The span is parsed with ``tomllib`` rather than scanned for assignments, for the reason
    the aggregator version learned the hard way: a value's EOL comment can itself contain a
    quote, and splitting on the last quote hands back a "name" with half the prose attached.
    A span beginning at a top-level header is a valid TOML document on its own, so the real
    parser is both exact and less code. An unparseable span yields an empty dict rather than
    raising — the writer's job is to refuse, and it cannot refuse what it cannot see.

    Trailing blank lines are trimmed off each span, so removing an entry doesn't leave a
    widening gap behind and re-adding one reads the way it did before.
    """
    heads = header_lines(lines)
    starts = [i for i, name, is_array in heads if name == stanza and is_array]
    spans: list[tuple[dict, int, int]] = []
    for n, start in enumerate(starts):
        end = next((i for i, name, _a in heads
                    if i > start and name.split(".")[0] != stanza), len(lines))
        if n + 1 < len(starts):
            end = min(end, starts[n + 1])
        while end > start + 1 and not lines[end - 1].strip():
            end -= 1
        entry: dict = {}
        try:
            parsed = tomllib.loads("".join(lines[start:end])).get(stanza) or [{}]
        except tomllib.TOMLDecodeError:
            parsed = [{}]
        if parsed and isinstance(parsed[0], dict):
            entry = parsed[0]
        spans.append((entry, start, end))
    return spans


def _entry_span(text: str, stanza: str, index: int,
                expect_name: "str | None",
                name_key: str = "name") -> tuple[list[str], int, int, "str | None"]:
    """``(lines, start, end, error)`` for one entry, with the stale-page guard applied.

    ``name_key`` is which key identifies an entry in THIS table. `[[tasks]]` and
    `[[aggregators]]` both call it `name`; `[[searches]]` calls it `search_id`. It is a
    parameter rather than a second copy of this function because the guard is the same
    question either way — "is the thing the page was looking at still in this position?" —
    and the only variable is where the table writes its own identity.
    """
    lines = text.splitlines(keepends=True)
    spans = table_entry_spans(lines, stanza)
    if not 0 <= index < len(spans):
        return lines, 0, 0, (f"There is no entry #{index + 1} in [[{stanza}]] any more — the "
                             f"file has {len(spans)}. Reload the page.")
    entry, start, end = spans[index]
    if expect_name is not None and str(entry.get(name_key) or "") != expect_name:
        # The page named the entry it was looking at; the file now has something else there.
        # Writing anyway would edit whichever feed happens to occupy that position now.
        return lines, start, end, (
            f"Entry #{index + 1} is {entry.get(name_key) or 'unnamed'!r} now, not "
            f"{expect_name!r} — the file changed since this page was loaded. Nothing was "
            f"written; reload the page.")
    return lines, start, end, None


def set_table_entry(text: str, stanza: str, index: int,
                    changes: dict[str, "object | None"], nl: str = "\n",
                    *, expect_name: "str | None" = None,
                    name_key: str = "name") -> tuple[str, "str | None"]:
    """``(new_text, error)`` with one ``[[stanza]]`` entry's keys set, or deleted when None.

    Values are raw Python here (not pre-encoded, unlike `set_keys`) because every caller is a
    route holding a parsed JSON body, and `encode_toml_value` is the only correct answer for
    all of them. Everything outside the entry's own lines is byte-identical.
    """
    lines, start, end, err = _entry_span(text, stanza, index, expect_name, name_key)
    if err:
        return text, err
    encoded = {(stanza, k): (None if v is None else encode_toml_value(v))
               for k, v in changes.items()}
    return set_keys("".join(lines), encoded, nl, within=(start, end)), None


def delete_table_entry(text: str, stanza: str, index: int,
                       *, expect_name: "str | None" = None,
                       name_key: str = "name") -> tuple[str, "str | None"]:
    """``(new_text, error)`` with one ``[[stanza]]`` entry and its sub-tables removed."""
    lines, start, end, err = _entry_span(text, stanza, index, expect_name, name_key)
    if err:
        return text, err
    del lines[start:end]
    return "".join(lines), None


def append_table_entry(text: str, stanza: str, values: dict, nl: str = "\n",
                       *, comment: "str | None" = None) -> str:
    """``text`` with a new ``[[stanza]]`` entry appended, keys in the order given.

    Inserted after the LAST existing entry of this table rather than at end-of-file, so a new
    feed joins its siblings instead of landing below the label map it has nothing to do with.
    ``comment`` rides on the first key's line — see `table_entry_spans` for why it cannot go
    above the header.
    """
    lines = text.splitlines(keepends=True)
    spans = table_entry_spans(lines, stanza)
    rendered = [f"[[{stanza}]]{nl}"]
    for n, (key, value) in enumerate(values.items()):
        tail = f"  {comment}" if comment and n == 0 else ""
        rendered.append(f"{render_toml_key(key)} = {encode_toml_value(value)}{tail}{nl}")
    if spans:
        at = spans[-1][2]
        lines[at:at] = [nl] + rendered
        return "".join(lines)
    if lines and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += nl
    return "".join(lines) + nl + "".join(rendered)


# ── The forked board list: adding and removing a board BY NAME ─────────────────────────────
# Deliberately names only. Extraction patterns stay upstream's job — reading each field twice
# (once off the rendered page, once off the JSON-LD) is what turns a layout change into a
# question the user is asked instead of a wrong value nobody sees, and hand-maintaining a regex
# against a page that changes without telling you is the opposite of that. What a fork is
# actually for is *deleting* a board, and the second thing it is for is naming one the scorer
# should stop treating as an employer; both are name-only operations.
#
# This is the one list where a user's file replaces the shipped one WHOLESALE (load_aggregators
# explains why), so the only install that can edit it is one that has already forked. An
# unforked install has nothing of its own to edit.

def aggregator_entry_spans(lines: list[str]) -> list[tuple[str, int, int, int]]:
    """Every ``[[aggregators]]`` entry as ``(name, start, end, pattern_count)``.

    A thin projection of :func:`table_entry_spans` — the span-finding rules (sub-tables travel
    with their entry, prose below an entry belongs to it, trailing blanks trimmed, the span
    parsed by `tomllib` rather than scanned) are general and live there. What is specific to a
    board is only which two facts the page needs: its name, and how many extraction patterns
    would go with it if it were removed.
    """
    return [(str(entry.get("name") or ""), start, end, len(entry.get("extract") or []))
            for entry, start, end in table_entry_spans(lines, "aggregators")]


def find_aggregator_entry(lines: list[str], name: str) -> "tuple[str, int, int, int] | None":
    """The span of the board called ``name``, matched the way the app matches board names.

    ``normalize_org``, never ``lower()`` — one entry covers every respelling of a board
    (`"RemoteHunter"`, `"Remote Hunter"`, `"remotehunter"`), which is the point of the
    matching rule and is why the shipped file tells you not to chase a feed's spelling
    changes. Removing by the name the page shows has to find the entry the loader found.
    """
    target = normalize_org(name)
    return next((s for s in aggregator_entry_spans(lines) if normalize_org(s[0]) == target),
                None)


def add_aggregator_name(text: str, name: str, nl: str = "\n") -> tuple[str, "str | None"]:
    """``(new_text, error)`` with ``name`` appended as a bare ``[[aggregators]]`` entry.

    Dated, like the alias writer's comment, because months later "why is this board in my
    list?" is answered by when you added it and nothing else.
    """
    name = name.strip()
    if not name:
        return text, "A board name is required."
    lines = text.splitlines(keepends=True)
    if existing := find_aggregator_entry(lines, name):
        return text, (f"{existing[0]!r} is already on the list — board names are matched "
                      f"ignoring case, spaces and punctuation, so it already covers "
                      f"{name!r}.")
    stamp = date.today().isoformat()
    block = (f"{nl}[[aggregators]]{nl}"
             f"name = {toml_basic_string(name)}  # Added {stamp} via the settings page.{nl}")
    pad = "" if not text or text.endswith(("\n", "\r")) else nl
    return text + pad + block, None


def remove_aggregator_name(text: str, name: str, nl: str = "\n") -> tuple[str, "str | None"]:
    """``(new_text, error)`` with the board called ``name`` and its pattern blocks removed."""
    lines = text.splitlines(keepends=True)
    found = find_aggregator_entry(lines, name)
    if not found:
        return text, f"{name!r} isn't on the list."
    _name, start, end, _patterns = found
    del lines[start:end]
    return "".join(lines), None


def aggregator_pattern_count(text: str, name: str) -> int:
    """How many extraction blocks that board carries, for the confirm dialog.

    Removing a board with patterns throws away work someone did; removing a bare name does
    not. The dialog should be able to tell those apart rather than warning identically.
    """
    found = find_aggregator_entry(text.splitlines(keepends=True), name)
    return found[3] if found else 0


# ── Pinned paths: shipped as a default, but materialized into the user's own file ──────────

# The two keys that name WHERE THE DATA IS. Defined here rather than in app.py because
# config.py owns the writer and cannot import app; app.py's _PINNED_CONFIG_FIELDS is this
# tuple, and a test drift-locks them.
PINNED_PATH_KEYS = ("db_path", "uploads_dir")


def undeclared_pinned_paths(config_path) -> tuple[str, ...]:
    """Which of :data:`PINNED_PATH_KEYS` the user's own file does not declare.

    Absence is the hazard, not a wrong value. These two are shipped with defaults like every
    other key, but every other key can be retuned upstream harmlessly — a changed fuzzy
    threshold arrives on a pull and the next ingest matches a little differently. A changed
    path arrives on a pull and the app opens a DIFFERENT FILE, which it then creates empty,
    serving every page as if nothing were wrong while the real data sits elsewhere with
    nothing pointing at it. An install that never set the key keeps no record of the old value
    to notice the change against.

    So the fix is to stop inheriting: write the current effective value into the user's file,
    where a future upstream edit cannot reach it. Reads the RAW parse, not the overlay —
    `AppConfig.shared` has the shipped value merged in and so can never answer this.
    """
    try:
        with open(config_path, "rb") as fh:
            raw = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        return ()
    basics = raw.get("basics") or {}
    # Pre-[basics] configs keep these at the top level; `_flatten_basics` lifts them at load,
    # so a bare key counts as declared here too or --fixbasics would look like a regression.
    return tuple(k for k in PINNED_PATH_KEYS if k not in basics and k not in raw)


def materialize_pinned_paths(config_path) -> tuple[tuple[str, ...], "str | None"]:
    """Write the shipped value of any undeclared pinned path into the user's config.

    Returns ``(written_keys, error)``; ``((), None)`` means there was nothing to do, which is
    the common case after the first run.

    The value written is the SHIPPED one, verbatim — `jobs.db`, not the absolute path it
    resolves to. By definition the key is absent here, so the shipped value is exactly what
    the config already effectively says, which is what makes this a no-op; writing the
    resolved form instead would bake a machine-specific path into a file that is otherwise
    portable, and would silently stop following the repo if it ever moved. Read from the
    shipped file rather than taken as an argument so no caller can get that wrong.

    Verify-before-write like every other writer here: the candidate goes through the real
    loader and the effective config must come out changed in exactly these keys — which, since
    we write the value it already resolves to, means NO key changes value at all. That is the
    point. A materialization that altered any effective setting would be a bug, so the check
    is `expect_changed=set()` and the guard is total.
    """
    missing = undeclared_pinned_paths(config_path)
    if not missing:
        return (), None
    path = Path(config_path)
    try:
        original = path.read_text(encoding="utf-8")
    except OSError as e:
        return (), f"could not read {path.name}: {e}"
    shipped = load_shipped_defaults(path.parent).get("basics") or {}
    nl = "\r\n" if "\r\n" in original else "\n"
    changes = {("basics", k): encode_toml_value(shipped[k]) for k in missing if k in shipped}
    if not changes:
        return (), None
    candidate = set_keys(original, changes, nl)
    ok, why = verify_candidate(path, {path: candidate}, set())
    if not ok:
        return (), why
    if err := write_config_atomically(path, candidate):
        return (), err
    return tuple(k for (_stanza, k) in changes), None

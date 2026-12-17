#!/usr/bin/env python3
"""Central configuration loader for the job-search tracker.

There used to be no config module: every entry point (app.py, ingest.py,
rescore_viability.py, compare_scoring.py, import_linkedin.py) independently did
``tomllib.load(config.toml)`` and read a flat dict. This module is the single loader
they now share, and it introduces multi-search support *without* changing the
single-search behavior.

One canonical config (the single path passed as today), in one of two shapes:

  **Path A (single search, status quo):** no ``[[searches]]`` table. Every stanza
  lives inline. Wrapped as one implicit :class:`Search` with id ``__default__``.

  **Path B (multi-search):** the canonical config holds the globals common to every
  search (``[basics]``, ``[company_aliases]``, and optionally ``[ai]``/``[descriptions]``…)
  plus a ``[[searches]]`` manifest. Each entry names a per-search file that holds only
  the per-search stanzas (``[viability]``, ``[[tasks]]``, ``[labels]``). A search's
  *effective* config is the union of the canonical globals and that file; a search file
  may not redeclare a global stanza (hard error), so globals exist exactly once — which
  is why there is no cross-config consistency problem (one db_path, one alias namespace,
  one API key).

``Search.config`` is a flat dict shape-identical to today's single config (``[basics]``
flattened up to the top level), so ``ai_config.*`` and ``viability.scoring_hash_for_config``
consume it unchanged.
"""
from __future__ import annotations

import contextlib
import os
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from resume import ResumeError, extract_resume_text
from viability import compose_candidate_prompt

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


class ConfigError(Exception):
    """A malformed or contradictory configuration: a bad ``[[searches]]`` entry, a search
    file redeclaring a global stanza, conflicting label display names, etc. Entry points
    print the message and exit."""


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
    # Untouched tomllib.load() of the canonical file, for the settings UI. `shared` has had
    # [basics] flattened up and (Path A) the resume folded into [viability].prompt; this is
    # what the file literally says, which is what a settings page must render and — later —
    # edit. See Search.own for the same argument at per-search scope.
    raw_canonical: dict = field(default_factory=dict)

    @property
    def db_path(self) -> str:
        return self.shared.get("db_path", "jobs.db")

    @property
    def uploads_dir(self) -> str:
        return self.shared.get("uploads_dir", "uploads")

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
        """The single (Path A) / first (Path B) search — the one single-search callers
        operate on until they are taught to loop ``self.searches``."""
        return self.searches[0]

    @property
    def adopter(self) -> Search | None:
        """The search (if any) marked ``adopts_legacy = true`` — the one that absorbs
        pre-split ``__default__`` rows on migration."""
        return next((s for s in self.searches if s.adopts_legacy), None)

    @property
    def is_multi_search(self) -> bool:
        """True in Path B (a real ``[[searches]]`` manifest). False for the implicit single
        ``__default__`` search (Path A) — where legacy adoption is meaningless (its rows already
        live under the only search) and must not warn."""
        return not (len(self.searches) == 1 and self.searches[0].id == DEFAULT_SEARCH_ID)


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
    ``[viability]`` (the canonical config in Path A, the per-search file in Path B) — so a resume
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
    # Copy the sub-dict before mutating so we never alter a caller's `shared`/`sdict` in place
    # (in Path A `config` IS `shared`; in Path B `config['viability']` is aliased from `sdict`).
    new_vcfg = dict(vcfg)
    new_vcfg["prompt"] = compose_candidate_prompt(vcfg.get("prompt", ""), text)
    # Kept for transparency/debugging and tests; not itself hashed (scoring_hash_for_config reads
    # only `prompt`, into which the resume is already folded), so this extra key is inert.
    new_vcfg["resume_text"] = text
    config["viability"] = new_vcfg
    return resume_path


def load_config(path) -> AppConfig:
    """Load the canonical config at ``path`` into an :class:`AppConfig`.

    Path A (no ``[[searches]]``) yields one implicit ``__default__`` search whose config is
    the whole (flattened) canonical dict — byte-identical behavior to the pre-multi-search
    app. Path B yields one search per manifest entry, each config being the canonical globals
    merged with that search's file. Raises :class:`ConfigError` on any malformed input."""
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"Config file not found: {path}")
    with open(path, "rb") as f:
        canonical = tomllib.load(f)

    shared = _flatten_basics(canonical, path)
    manifest = canonical.get("searches")
    source_files = [path]

    if not manifest:
        # Path A: the whole config is one implicit search. A resume_file (relative to the
        # canonical config) is folded into its viability prompt and watched for reload.
        resume_path = _apply_resume(shared, path.parent)
        if resume_path is not None:
            source_files.append(resume_path)
        # own == the canonical file itself: in Path A the one search declares everything.
        # Kept nested ([basics] not flattened) because `own` means "what the file says".
        searches = [Search(id=DEFAULT_SEARCH_ID, name=DEFAULT_SEARCH_NAME,
                           config=shared, tasks=list(shared.get("tasks", []) or []),
                           own=canonical, path=path)]
    else:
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
            if sid in seen_ids:
                raise ConfigError(f"{path}: duplicate search_id {sid!r}.")
            seen_ids.add(sid)
            name = str(entry.get("search_name") or sid)
            rel = entry.get("search_config_file")
            if not rel:
                raise ConfigError(f"{path}: search {sid!r} is missing search_config_file.")
            sfile = path.parent / rel
            if not sfile.exists():
                raise ConfigError(f"{path}: search {sid!r} config file not found: {sfile}")
            with open(sfile, "rb") as sf:
                sdict = tomllib.load(sf)
            if "searches" in sdict or "basics" in sdict:
                raise ConfigError(
                    f"{sfile}: a per-search file must not contain [[searches]] or [basics] "
                    "(those live only in the canonical config).")
            # A search file may not redeclare a global stanza — globals live once, in canonical.
            clash = set(sdict) & set(shared)
            if clash:
                raise ConfigError(
                    f"{sfile}: search {sid!r} redeclares global stanza(s) {sorted(clash)} — "
                    f"those belong only in {path.name}.")
            effective = {**shared, **sdict}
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
    # objective fact about it, not a per-lens judgement), so they are parsed once from the
    # canonical config and are identical for every lens.
    aggregators = parse_aggregators(shared.get("aggregators"), str(path))

    return AppConfig(searches=searches, shared=shared, source_files=source_files,
                     aliases_path=path, label_names=_build_label_names(searches),
                     aggregators=aggregators, raw_canonical=canonical)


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
        os.replace(tmp, path)
    except OSError as e:
        # Mirrors the alias writer in app.py: temp-then-rename leaves the live config intact on a
        # failed write (ENOSPC raises at flush/close, before the rename), but the half-written
        # temp has to be cleaned up rather than left beside a hand-edited file.
        with contextlib.suppress(OSError):
            tmp.unlink()
        return False, f"{path}: could not write ({e}); nothing changed."
    return True, f"{path}: moved bare top-level settings under [basics]."

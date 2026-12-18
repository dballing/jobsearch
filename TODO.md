# To-Do

## Pre-ingest database backup

Before any ingest run that will actually do work (i.e. at least one task has pending runs),
back up the database using SQLite's `conn.backup()` API. Store dated backups in a `backups/`
subdirectory next to the DB. At most one backup per calendar day; configurable retention
count (default: 7 days). Discussed: 2026-05-28.

## Embedding-based semantic deduplication

Replace (or augment) the current `SequenceMatcher` description comparison in `find_canonical`
with dense vector embeddings and cosine similarity. Embeddings handle reworded/reformatted
descriptions and title variations that character-level similarity misses.

Preferred approach: local embeddings via `fastembed` or `sentence-transformers`
(e.g. `all-MiniLM-L6-v2`) to avoid API cost/dependency. Store as `embedding BLOB` in the
jobs table. Title pre-filter stays as a cheap first pass. Needs a one-time backfill pass for
existing rows (ties into the `--backfill` flag idea). Revisit once the current SequenceMatcher
approach has run long enough to reveal real-world misses. Discussed: 2026-05-28.

## Archival of old closed jobs

Add an `archived` boolean column rather than a separate database. Archiving sets
`archived = true`; all normal queries default to `WHERE archived IS NOT TRUE`. A UI toggle
removes that filter to show everything. No cross-DB canonical_id complications, no ATTACH
overhead, and SQLite handles the current scale (and years more of it) without any
performance concern. Discussed: 2026-05-28.

## Salary fallback: parse the description when the feed's AI misses it

*Only if this starts happening often — first observed 2026-07-23 (all four Intrado Life &
Safety postings), handled by manual override for now, so low priority.*

Apify's AI salary extraction sometimes returns null `ai_salary_*_value` fields (and a zeroed
`salary` object) even when the range is plainly stated in the description text
(e.g. "$67,000-70,000"). `extract_salary` (`ingest.py`) reads only those AI fields, so salary
ends up NULL. The designed remedy today is the manual [Salary override](docs/features.md#salary-override).

If it recurs enough to be worth automating: add a `salary_from_description` fallback that runs
*only* when the AI fields are empty (never overriding a real feed value). Regex the prose for a
clear annual range and feed it through the existing `_normalize_salary` path. Must be
conservative — free-text salary parsing is error-prone: distinguish annual from hourly, a real
comp band from an unrelated dollar amount (revenue, budget, "$1M in savings"), and handle
`$67,000-70,000` / `$67K–$70K` / "up to $70,000" forms. Well-tested against those cases before
trusting it. Revisit once there's evidence it's a pattern, not a one-off.

## Deterministic named-employer viability overrides (pattern-matched, not AI)

Add a config option that forces a viability outcome for specific named employers by
pattern-matching the (effective) employer name, bypassing the AI scorer entirely. Motivation:
a hard "I will not work for Google" is a deterministic rule, but leaving it to the model is
unreliable — the scorer stochastically over-generalized it (dinging Microsoft as "Google-adjacent
big tech") and once mislabeled Microsoft as the excluded company. The exact-employer boilerplate
guardrail (viability.py, v13) mostly contains that, but the model still occasionally slips and
narrates the exclusion.

Design sketch: e.g. `[viability] employer_overrides` mapping a name pattern → forced rating
(likely just `low`, maybe with a canned reason), matched case-insensitively against
`company_actual`/`company` (reuse the `_normalize_org`/company-key normalization). Applied
before/around `score_job` (like the manual geo overrides), so a matched employer never hits the
AI. Decide: exact vs substring vs glob; whether to also support a forced-high "always consider";
and whether these fold into prompt_hash / the rescore-on-change machinery (below). Should also
show in the UI/history why a job was force-rated. Discussed: 2026-08-17.

## Make scorer `effort` a config option, tied into rescore-on-change

The scorer's thinking effort is currently hard-coded (`effort=medium` for adaptive-thinking
models in `viability.score_job`; disabled for Haiku). Make it configurable — e.g.
`[viability] effort = "medium"` — and, crucially, wire it into the same "if it changes, existing
scores are stale and get re-run" mechanism we use for the prompt, `location_prompt`, and
`location_use_description`. Today effort is like model choice: NOT a `prompt_hash` input (the
model never is), so a change wouldn't invalidate scores. Decide how it should tie in: either fold
`effort` into `prompt_hash` (so editing it marks every score stale, like the candidate prompt),
or treat it like the `_SCORING_INPUT_VERSION` re-bump discipline. Either way the intent is: change
the effort setting → next rescore re-runs everything under it. Discussed: 2026-08-17.

## "Import from URL" in the manual Add-job modal

`tools/import_linkedin.py` was deleted on 2026-12-17 (see below). The capability worth keeping
from it was: *paste a URL for a job you applied to outside your feeds, and have the fields
filled in for you* — today **Add job** makes you type title, company, job URL and company URL
by hand, which is the friction that made a CLI importer attractive in the first place.

The shape: a URL box at the top of the modal with a **Look up** button that populates the form
fields, leaving them editable before you save. Nothing new is needed on the write side — the
existing `/jobs/manual` route already mints the `manual_` id, writes the `job_search_state`
row for the current lens and optionally scores inline.

The fetch side already half exists: `lib/unmask.py:fetch_and_extract` reads
**any** field off a pasted page (it is generic over fields, with `_BUILTINS` reading
schema.org `JobPosting` — which is how a Dice posting works with no configured patterns at
all). So this is mostly a matter of pointing the existing extractor at the Add-job form
instead of only at the preview panel's override fields, and widening `_BUILTINS` to cover the
remaining form fields (salary, location, posted date).

Open questions:
- **LinkedIn specifically won't work this way** — it withholds the posting from anything not
  signed in, which is precisely why the old tool paid Apify for a detail-actor call. So either
  accept "works for ATS/career-site/aggregator URLs, not LinkedIn", or keep an Apify path for
  `linkedin.com/jobs/view/*` only. Leaning toward the former: it's free, synchronous, and the
  LinkedIn jobs you actually apply to generally arrive via ingest anyway.
- Whether a lookup that finds nothing should block the save or just leave the form blank
  (should be the latter — the form is the product, the lookup is an accelerant).
- Whether to keep the CLI's bulk/stdin path at all. It was used exactly once in the project's
  life (11 jobs, 2026-05-30), which is the evidence that says no.

Discussed: 2026-12-17.

## Settings page: the two pinned paths, feeds, labels, and creating a search

The settings page became editable on 2026-12-18 for every **catalogued scalar** — one save per
tab, verified against the real loader, with a counted-and-priced confirmation for anything that
moves a scoring hash — and, the same day, for the two open-ended collections that are plain
data the user owns: `[company_aliases]` row by row, and (once forked) the `[[aggregators]]`
board list by name. Four things it still sends you to a text editor for:

- **`db_path` and `uploads_dir`** render but are refused by `app.UNEDITABLE_FIELDS`. They bind
  the open DB handle, its WAL files, the writer lock's identity (`lock_path_for` hashes the
  db_path's realpath) and the attachments directory, so repointing one is a question — *move
  my data there* or *start fresh there* — not a config edit. The start-fresh branch also needs
  `conn.executescript(SCHEMA)` lifted out of `ingest.open_db` into an `ensure_schema(conn)` the
  app can call, which is the same three lines the first-run item below wants. Measured against
  the live DB when this was scoped: 46 attachment rows, 36 distinct `stored_name`, 37 files in
  `uploads/` — so "start fresh" has to state the orphan count out loud.
- **`[[tasks]]` (feeds)** are read-only. The array-of-tables writer exists (`config.set_keys`
  takes `within=`), but the editor needs Apify account lookups to be worth anything: a
  mistyped task name ingests nothing, forever, with no symptom. `GET /v2/actor-tasks` and the
  schedules endpoint are free; a 24h disk cache modelled on `fx_rates.py` would make the fields
  dropdowns and fail soft to free text. It would also surface a real finding from when this was
  scoped — two of the author's lenses scope both feeds to a schedule that is **disabled** in
  Apify, and two tasks are referenced by no lens. That cross-check belongs to a new producer,
  **not** `inert.py`, which must stay pure and I/O-free.
- **`[labels]`** are read-only. The groundwork is now in place — `set_keys` handles quoted
  keys (a label key has spaces in it), and `[company_aliases]` showed the shape a row-by-row
  editor takes — so this is the small one of the four.
- **Creating a search** is the one that makes the rest matter for a new user: two files
  (lens before manifest, per the `split_lenses` ordering rule), `SEARCH_ID_RE` validation, both
  candidates through one `verify_candidate`, and an offer to `ingest.seed_search` so a new
  schedule-scoped feed doesn't probe the whole run backlog one run at a time.

**Deleting** a search stays out of scope on purpose: it owns `job_search_state` rows, so
"remove the lens" and "remove the jobs" are two questions.

Discussed: 2026-12-18.

## First run: the app cannot bootstrap an empty database

`ingest.SCHEMA` is the only thing that CREATEs the tables, and only `ingest.open_db` runs it.
`app._migrate()` just adds columns to what it assumes is already there, so a brand-new
install that opens the UI before its first `./ingest.sh` dies on the first `ALTER TABLE jobs`
with `sqlite3.OperationalError: no such table: jobs`. Found 2026-12-18 while standing a
scratch app up against a fresh DB; not a regression, and invisible to the suite because
`conftest.py` builds its DB through the ingest path.

Deliberately deferred to the packaging/wizard phase rather than patched in isolation: "what
happens when the app starts with no config and no DB" is one question, and answering half of
it — create the tables, then serve an empty UI with no searches configured and no feeds —
only moves the dead end one screen later. The likely shape is that the wizard owns first-run
setup end to end (write `config.toml`, create the DB, then hand off), with `_migrate` calling
the shared schema helper as a safety net rather than as the bootstrap path.

Discussed: 2026-12-18.

## Deleted: tools/import_linkedin.py (2026-12-17)

Recorded here because the deletion is a decision, not just a cleanup. The tool bulk-imported
LinkedIn postings by URL/id via a second Apify actor (`apimaestro~linkedin-job-detail`). It was
run **once**, on 2026-05-30, importing 11 jobs — identifiable in the DB by their nested
`job_info`/`company_info` raw payload, a shape no other code path writes. Those 11 rows are
healthy and stay: they were swept into `midatl_tpm` by the one-time legacy adoption.

It had also been silently broken since the per-lens migration: it wrote `jobs.status` (the
dormant rollback copy nothing reads) and never created a `job_search_state` row, so any
post-lens import would have landed a job belonging to no search — invisible in every listing
while the tool printed `Inserted … → applied`. Repairing it was possible and briefly done, but
~600 lines plus a drift-locked status vocabulary plus a second Apify actor is a lot of surface
for a workflow used once; the manual **Add job** route now covers the one-off case, and the
item above covers the part that was genuinely better.

## Done: `config.toml.DEFAULT` (2026-12-17)

The sketch that stood here — ship the defaults in a tracked `*.toml.DEFAULT`, keep only
overrides in the gitignored file — was built for the system tier. `config.toml.DEFAULT` is
hand-written and **canonical**: the "catalog becomes two sources of truth" open question was
resolved by deleting the other source rather than drift-locking it, so `settings_schema`
carries the schema (label/help/kind/choices/advanced) and the file carries the values.
`./ingest.sh --trimdefaults` strips a config's now-redundant keys, reporting each. What
remains open from that item:

- **An override that matches no known key still survives a pull invisibly.** True before this
  work too, but the overlay removes the one thing that used to surface it: you no longer read
  a freshened example file when you merge. Wants either a schema version per stanza or a
  one-shot "this override matches no catalogued key" warning at load — the latter is cheap and
  the catalog already enumerates every key.

Discussed: 2026-12-17.

## Done: `search.toml.DEFAULT` (2026-12-18)

The second item that stood under the entry above — "a defaults template for a new lens, in
code or in a `search.toml.DEFAULT`, undecided" — was decided in favour of the file, because
the settings page becoming editable means creating a search from the UI, which needs a
starting point anyway. `Field.default` is now gone from the catalog entirely, at both tiers.

The thing worth remembering: moving `location_use_description` out of a `.get(k, True)`
literal and into a shipped file makes the key **present** in every search's effective config
where it used to be **absent**, and `prompt_hash` folds it in. Had the file disagreed with the
literal by even that one value, shipping it would have restamped all ~45k scores as stale —
a four-figure re-score with no visible symptom. Verified against the live three-lens config
before the commit (all three hashes unchanged, `own` untouched, two keys materialised at the
values the code already used) and pinned by
`test_shipping_the_file_cannot_change_a_scoring_hash`.

Discussed: 2026-12-18.

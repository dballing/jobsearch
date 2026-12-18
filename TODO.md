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

## Done: the settings page is fully editable (2026-12-18)

Creating a search was the last thing that needed a text editor. `POST /settings/search`
writes the lens file and the `[[searches]]` entry, verified together through one
`verify_candidate` (`load_config` now lets a candidate text satisfy the lens file's existence
check, which is what makes verify-before-write possible for a create at all).

It shipped twice before it was right, and both corrections came from using it. The first
version was a two-field card (id, name) on the shared tab — `[[searches]]` is a `config.toml`
stanza, so that is where its manifest entry goes — which made it reachable only by scrolling
past every advanced card, i.e. not reachable. A tab-bar *jump* fixed the scrolling and was
reported again as "I don't see where I click to ADD a search". The real defect was the
methodology: it created a search with no criteria, no feeds and scoring off, then told you to
go and fix it in three more places — and none of that can live in `config.toml` before the
search exists, so it could never have been a clean second step.

**+ New search is now a real tab**, rendering a lens pane for a lens that doesn't exist yet
from the same catalog and the same resolver a live lens uses (`app._draft_search` builds a
synthetic `Search` with `path=None`). The whole thing — internal name, display name, every
`[viability]` field, one optional feed — is written in one verified create. A prompt is
required while scoring is on; a value equal to the shipped default is pruned rather than
written (`settings_write.new_lens_keys`), so the file still holds only what the search
actually says.

The pane's *order* took a third pass, also from use: the criteria sat second, which put four
screens of prompt-writing between naming the search and giving it anything to judge. It now
reads name → feed → scoring → criteria, with the criteria revealed by the scoring switch via a
new `Section.gate` in the catalog (the template never names a setting). `effort` and
`auto_skip_confidence` moved below the Advanced line in the same pass — each is a refinement of
the switch above it, and alongside those switches they read as two more decisions to make
before anything works. That reorder lands on the established lens tabs too; the *reveal* does
not, because hiding a key a file declares is the bug the read-only feeds table was fixed not to
have.

A fourth pass added the two axes a reader needs at setup time. `Field.required` (one field:
`viability.prompt`) is enforced by `settings_write.missing_required` only while the section's
gate is on and only where there is no file yet — never on a save, since a file that already
lacks the key is a real state. `location_prompt` got **advice** rather than a requirement,
because a fully-remote-anywhere search has nothing to say there; the two free-text answers were
moved next to each other, the resume path after them, and both textareas given a row FLOOR so
an empty one reads as a paragraph rather than a line. `location_prompt`'s label became
"Locations where you'll work" — the short form read as a question about employers.

A sixth pass closed the last of these: **getting a resume in without touching the
filesystem.** `resume_file` stays a PATH — `config.py` must not grow a database dependency,
since `db_path` comes from the config — and a `resumes` table in `jobs.db` indexes the files
under `searches/resumes/`, giving the field a pull-down of names instead of a path to work out.
The expected hard part turned out not to exist: `_apply_resume` folds the resume TEXT into
`[viability].prompt` and `scoring_hash_for_config` hashes that folded prompt, so freshness
already worked and the path appears in no hash. That is also what makes `import --adopt` free,
and why it ASSERTS the hashes are unchanged rather than trusting the argument. The field is
still deliberately not `required` — a search with no resume is a supported state, it just rates
against a self-description alone.

"Only jobs posted from now on" belongs to a FEED, never to a search: seeding a search created
this second would seed nothing, since it has no tasks. On the create tab it rides the optional
feed. `ingest.seed_task` is the one-task split of `seed_search` that both paths use.

A fifth pass added **removal**, and splitting the two questions is what made it small. A
search owns rows in `job_search_state`, so "remove the lens" and "remove the jobs" used to
read as one blocked item; removal answers the first and says, in the dialog, exactly what it
is not doing about the second. Keeping the rows is not a shortcut — it is what makes the
button reversible, since putting the `[[searches]]` entry back restores the search exactly.
See the still-open item below for the half that is left.

Discussed: 2026-12-18.

## Open: forgetting a removed search's jobs

Removing a search leaves its `job_search_state` rows, its `spend_ledger` rows and its ingest
bookmarks in place, tagged with the id (see `app.remove_search`). The dialog says so, and for
a search you might want back that is the right answer. What has no answer yet is the person
who removed a search for good and would like the rows gone.

It is not a `DELETE` away, which is why it was split off rather than bolted on:

* a job tracked by no other search has to be deleted from `jobs` too, or it is invisible
  debris for ever; one tracked by another search must obviously stay;
* deleting a job means deleting its **attachment files** from `uploads/`, which is the only
  irreversible part of this whole area and needs the relocation flow's care;
* a fuzzy group whose ROOT is deleted strands its members on a `canonical_id` pointing at
  nothing — the self-loop repair of 2026-12-16 is the same class of bug and took a one-off
  script to clean up;
* `spend_ledger` rows must survive regardless. They are what every cost-per-application
  figure is computed from, they are priced at call time, and the spend genuinely happened.

So the shape is probably: a second, separate control that operates on an ALREADY-removed id
(so "stop using this search" and "destroy its history" are never one click), quoting the job
count, the attachment count and the group-root count up front, holding the writer lock, and
refusing rather than half-deleting. `ingest.search_inventory` already produces most of those
figures.

## Done: feeds and labels are editable (2026-12-18)

`[[tasks]]` and `[labels]` are edited per row from each lens's tab. The array-of-tables
writers (`config.table_entry_spans` / `set_table_entry` / `delete_table_entry` /
`append_table_entry`) generalise what `aggregator_entry_spans` was doing, and
`lib/apify_catalog.py` lists the Apify account (24h disk cache, fail-soft) so the task and
schedule fields autocomplete, an unknown task name is confirmed rather than silently accepted,
and a disabled or mismatched schedule is reported in `inert.py`'s vocabulary from a producer
outside it. The finding that motivated the cross-check — two lenses scoping feeds to a
schedule disabled in Apify, and tasks no lens references — is what it now reports.

## Done: the app can bootstrap an empty database (2026-12-18)

`ingest.SCHEMA` used to be reachable only through `ingest.open_db`, so a brand-new install
that opened the UI before its first `./ingest.sh` died on the first `ALTER TABLE jobs` —
`app._migrate()` only adds columns to what it assumes is already there, and `PRAGMA
table_info` on a missing table returns an empty list rather than raising, so the column
guards protected nothing.

`ingest.ensure_schema(conn)` is now the one thing that CREATEs tables, called from
`ingest.open_db`, from `app._init_db` before `_migrate`, and from the relocation flow's
"start fresh". The item said this should wait for the wizard, on the grounds that creating
the tables and then serving an empty UI only moves the dead end one screen later. What
changed is that **"point the app at a new database and start fresh" became a real feature**,
and it cannot exist without an on-demand schema creator — so the safety net got built as a
side effect of something that needed it anyway, which is the right order.

Worth keeping: **a complete database is `ensure_schema` PLUS `app._migrate`**, and the split
is easy to forget. `relocate.create_database` deliberately does only the base, and
`relocate_pinned` re-runs `_init_db` against the new path afterwards. Stopping at the base
gives you a database the app opens happily and then 500s on the first job list (`no such
table: company_hotlist`) — found exactly that way, in verification rather than by a test.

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

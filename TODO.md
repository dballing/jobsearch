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

## Mostly done: deterministic named-employer overrides — only the forced-HIGH half is left

The motivating case shipped as `[viability].reject_companies`: a named employer forces
`low`/`autoskipped` through `viability.reject_verdict` with **no AI call**, from one decision
point shared by the batch loop and the single-job rescore button. That answers the whole reason
the item existed — a hard "I will not work for Google" is a deterministic rule, and leaving it
to the model was unreliable (the scorer over-generalized it onto Microsoft as "Google-adjacent
big tech", and once mislabeled Microsoft as the excluded company). The matched entry, not the
job's host, goes in the stored reason, so the UI says why.

Two of the item's open questions are settled rather than pending. Matching is `normalize_org`,
not glob — one normalization shared with `is_job_board` and with SQL via
`register_sql_helpers`, so the two cannot drift. And the lists are deliberately **out of**
`scoring_hash_for_config`: hashing either would mark the whole database stale to add one name,
and a test pins that (same rule as the aggregator list).

What is genuinely left is the opposite direction: a forced-**high** "always consider this
employer whatever the scorer thinks". It is a different feature, not a missing half — a reject
can bypass the AI entirely because the verdict needs no reasoning, while a forced high still
wants the factor breakdown and the reason text, so it cannot simply skip `score_job`. No
evidence yet that it is wanted. Discussed: 2026-08-17. Reject half done: 2026-11.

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

## Done: scorer `effort` is configurable and tied into rescore-on-change

`[viability].effort` (and `location_effort`) are catalogued settings, shipped in
`search.toml.DEFAULT`, and `prompt_hash` folds both in — so editing one marks the scores under
it stale and the next run re-scores them, which is exactly what the item asked for.

It resolves the "either/or" the item left open in a third way, which is better than both: the
hash takes the **effective** effort, via `effective_effort`, not the configured string. So
raising `effort` on a search pinned to a non-reasoning model moves nothing — correctly, since
nothing about what the model sees or does changed — while the same edit on a reasoning model
invalidates every score under it. A static "effort is a hash input" rule would have been wrong
in one direction and a `_SCORING_INPUT_VERSION` bump wrong in the other (it would have restamped
every search, including the ones the edit could not affect). That asymmetry is also why the
settings page's re-score gate asks `scoring_hash_for_config` rather than consulting a list of
hash-affecting keys. Discussed: 2026-08-17. Done: by 2026-12-18.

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

## Done: a first-run setup wizard (2026-12-18)

With no `config.toml`, `app.py` loaded the config at import and `sys.exit()`d, so a fresh clone
got a dead terminal rather than a page. The wizard was the planned answer and was deferred on
the grounds recorded below — that creating the tables and then serving an empty UI only moves
the dead end one screen later. **That reason expired**: the screens it would have dead-ended
into now exist and are tested. `/settings` renders against an empty database, "+ New search" is
a furnished one-shot create, and `apify_catalog` can check a task name against the real account.
So this was not "build the setup path" but "put a front door on one that already worked".

What is worth keeping, beyond what `CLAUDE.md` now records:

**The config file is the progress, and that decision is what made this small.** No session, no
marker key, no stored step. It rests on one fact checked against the real loader rather than
assumed: an otherwise-empty `config.toml` beside the shipped `.DEFAULT` files fails on *exactly
one* thing, `no [[searches]]`. Write credentials first and the search last and the config loads
if and only if setup finished — so "come back later and resume" needs no code, and the hard part
of the original idea ("tell a never-finished wizard from a merely thin config") has no second
source of truth to disagree with.

**`UnconfiguredError` had to be invented, and narrowly.** The first version entered setup mode
on any `ConfigError`, which swallowed the pre-split single-file install — a config pointing at a
real database full of jobs, whose error already names `--splitlenses`. A setup page there
replaces a correct instruction with a wrong one. It is raised in two places only.

**Two bugs came out of running it, not out of the tests written first.** Setup mode is derived
state and nothing re-asked the question, so a config arriving while the server was up left the
guard redirecting until some later request cleared setup mode from inside a handler with
`_init_db()` never having run — a 500 and a schema-less `jobs.db`. And the done page's cron line
was unquoted, so it broke on a repo path containing spaces, which this one has. Both are the
same lesson the relocation dialog taught: render the thing and read it.

**Not done, deliberately:** no wizard for an existing install (changing a working config is what
`/settings` is for), and no creating Apify tasks from the wizard. That needs an actor choice and
a scraper configuration, too much for a first-run page. It's the settings page's Apify tab now,
and step 3 says to leave the task blank and use that once setup is done.

Discussed: 2026-12-18.

## Next: maintaining Apify tasks from the Apify tab

The tab (2026-12-18) shows the account, adopts existing tasks and schedules into the scheme
(one-click fixes for the findings that have a safe one), and creates a task + schedule + feed.
Deliberately left for this phase, in the same tab:

- Editing any setting of an existing task (titles, exclusions, limit), not only the adoption
  fixes. Same guards as adopt: re-read and `modifiedAt`, a backup, a PUT that keeps every key
  it was not asked to change, and a re-read for the report.
- Enabling, disabling and deleting tasks and schedules. A delete should check which feeds
  read it, the way removing a search reports what stays.
- Adding a region to an existing schedule, attaching a new schedule to an existing task, and
  changing a cadence. A cadence change has to move every region's `timeRange` with it, or it
  reintroduces the exact finding adopt fixes.
- Splitting a schedule that would exceed Apify's per-schedule task cap into siblings, and
  extending the feed's `schedule_name` list to match (see "Outgrowing one schedule").
- Showing each task's spend cap (`maxTotalChargeUsd`) and recent run cost from the spend
  ledger. Never a dollar *estimate* on a confirmation, for the reason the create dialog
  quotes a job ceiling instead.

## Done: the app can bootstrap an empty database (2026-12-18)

`ingest.SCHEMA` used to be reachable only through `ingest.open_db`, so a brand-new install
that opened the UI before its first `./ingest.sh` died on the first `ALTER TABLE jobs` —
`app._migrate()` only adds columns to what it assumes is already there, and `PRAGMA
table_info` on a missing table returns an empty list rather than raising, so the column
guards protected nothing.

`ingest.ensure_schema(conn)` is now the one thing that CREATEs tables, called from
`ingest.open_db`, from `app._init_db` before `_migrate`, and from the relocation flow's
"start fresh". The item said this should wait for the wizard (now built — see above),
on the grounds that creating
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

## Tidy `~/.cache/jobsearch/`

Every database ever opened leaves a `<hash>.lock` (and, with the in-app scheduler, a
`.scheduler.lock`) there, keyed by the database's realpath, so the test suite's throwaway
databases accumulate hundreds of empty lock files. Harmless, but a sweep of lock files whose
database no longer exists (or a test fixture that points `HOME` somewhere disposable for the
runlock tests that don't already) would keep it readable. Per-run `.exit` files are consumed
when read, so they only linger for a run no process ever looked at again. Discussed:
2026-12-19.

## Native Windows support (done, untried by a real user)

The suite passes on Windows in CI as of 2026-12-19 (Python 3.11 and 3.14; 22 tests skipped
as POSIX by nature — signals, zombies, chmod, cron, and `time.tzset`, so the weekly report's
timezone bucketing is exercised on macOS/Linux only). What the code-level work changed:
`lib/osdeps.py` (file lock, process liveness with start time, tree-stop, detached spawn, via
`psutil`), the Python run wrapper, UTF-8 throughout, portable `strftime`, `tzdata` on
Windows, forward-slash paths in config. Plus `.cmd` twins of the entry points (CI builds a
`.venv` and starts `run_app.cmd` on a Windows runner), a done page without the cron line, and
a README section. What's left is what CI can't reach: the experience of a person on a Windows
laptop (the first real Windows user is the final test), and Task Scheduler as a cron
alternative if anyone asks for one. Discussed: 2026-12-19.

## Standalone installer (a downloadable app, no Python needed)

`run_desktop` (2026-12-19) opens the app in its own window from the repo, as a first step. An
installer would wrap `lib/desktop.py`. `tools/make_mac_app.sh` (same day) adds a Mac icon for the
repo's copy; Windows has no equivalent yet (a Start menu shortcut would do). What an installer
still needs, the first two being the large ones:

- **Your data moves out of the repo folder** (config, database, searches, uploads, logs) to a
  per-user folder, with a migration for existing installs.
- **Updates** stop being a `git pull`.
- **Running scripts:** fetch and rescore start as `sys.executable some_script.py`
  (`scheduler.py`, `rescore_viability.py`). Packaged, `sys.executable` is the app itself, so it
  needs a "run this job" mode.
- **Shipped files:** `model_pricing.json` and the `.DEFAULT` files are read from the repo root or
  beside the config.
- **Offline styling:** Bootstrap and Chart.js load from a CDN.
- **Startup errors** show in a dialog on a Mac (`desktop.run_without_terminal`); Windows needs one.
- **Signing:** Apple's developer programme ($99 a year) and a Windows certificate, or every user
  meets a security warning.

Discussed: 2026-12-19.

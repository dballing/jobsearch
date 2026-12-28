# Configuration Reference

Configuration lives in **two kinds of file**, split by question:

| File | Answers | Stanzas |
|------|---------|---------|
| `config.toml` | *What did **you** change?* | `[basics]`, `[ai]`, `[descriptions]`, `[company_aliases]`, `[[searches]]` |
| `searches/<id>.toml` | *How does **this** search work?* | `[viability]`, `[[tasks]]`, `[labels]` |
| `config.toml.DEFAULT` | *What is every global setting otherwise?* | every global default — **shipped with the app**, tracked in git, read automatically |
| `search.toml.DEFAULT` | *What is every per-search setting otherwise?* | the handful of `[viability]` defaults — shipped the same way |
| `aggregators.toml.DEFAULT` | *Which job boards hide the employer?* | `[[aggregators]]` — shipped the same way |

The first two are gitignored — never committed. **You do not normally write either by hand:** start the app with no `config.toml` and it opens on a four-step setup page that writes both for you (see [First run](#first-run)). To write them yourself instead, copy `config.toml.example` → `config.toml` and `search.toml.example` → `searches/<id>.toml`. The three `.DEFAULT` files need no copying: they ship ready to use, and `git pull` is how an improved default — or a newly-added job board — reaches an install that already exists.

**Your files only need what you changed.** The app reads `config.toml.DEFAULT` and lays `config.toml` over it key by key, and does the same for `search.toml.DEFAULT` under each `searches/<id>.toml` — so every setting you leave out has a working value. See [Defaults and overrides](#defaults-and-overrides).

The split is **enforced in both directions**, as a hard startup error rather than a silent merge: a `[viability]` stanza in `config.toml` is an error, and a `[basics]` stanza in a search file is too. Shared settings are *inherited*, not copied — a search file never restates `[basics]` or `[ai]`, but the search still uses them.

**Every search lives in its own file, including the first.** A single-search install is the multi-search case with one `[[searches]]` entry, not a separate shape. (Earlier versions let one search keep everything inline in `config.toml`; see [Migrating a pre-split config](#migrating-a-pre-split-config).)

**Live reload.** The running web app re-reads `config.toml` (and any per-search files) whenever you save an edit — changes take effect on the **next request**, no restart needed. This covers everything display- and scoring-related: search names, labels, viability prompts, feeds, aliases, AI settings. A half-saved or malformed file is ignored (the app keeps serving the last good config and picks up your fix automatically once it parses). **Two exceptions need a restart when edited by hand:** `db_path` and `uploads_dir` — they bind the running process to an open database and attachment directory that can't be swapped mid-flight. Edit one of those in the file and the app shows a **sticky banner** telling you to restart; the banner clears itself once you do (or once you revert the value). The settings page's relocation dialog is the exception to the exception: it relocates the data and re-points the running process in one step, so no restart is needed and no banner appears. The same dialog can also put the path back to the standard location — allowed only when that resolves to the same file, since otherwise it would silently point the app somewhere your data isn't.

**These two are always written into your own file.** Unlike every other key, leaving `db_path` or `uploads_dir` out is not the healthy state: absence means "follow `config.toml.DEFAULT`", and since they name where your data lives, a future change to that shipped value would point the app at a different location — creating an empty database there and serving every page as if nothing were wrong. So the first ingest or re-score run after an upgrade writes the current value into `config.toml` and logs a `NOTE` saying it did; the web UI offers the same as a one-click notice. It writes the value the config already resolved to, so nothing about the app's behaviour changes — and it refuses if that turns out not to be true. A path set via `JOBSEARCH_DB` is left alone, since the file value is inert there anyway. Batch tools (`ingest.sh`, `rescore_viability.sh`) read the config fresh on every run, so reload doesn't apply to them.

**Every relative path is relative to the config file that declares it**, never to the directory you ran the app from. `db_path = "jobs.db"` means the database beside your `config.toml`; `resume_file = "resume.pdf"` in a search file means the one beside *that* file (so each lens can keep its own, and `../resume.pdf` reaches the repo root); `search_config_file`, `aggregators.toml` and the `.DEFAULT` files resolve the same way. This is why the `.sh` wrappers' `cd` to the repo root is a convenience rather than a requirement, and why running `python3 lib/ingest.py --config /somewhere/else/config.toml` from any directory reads the data that config describes instead of creating a fresh, empty database in whatever folder your shell was sitting in. An absolute path is of course taken as written, and `~` is not expanded — spell out the home directory.

<a id="first-run"></a>
## First run

Start the app with no `config.toml` and it does not refuse to start — it serves a four-step
setup page at `/initial-setup`, and redirects every other URL there until there is a config to
serve. The steps are:

1. **Your Apify API token.** Checked against Apify before it is saved, which is also how your
   `username` is filled in for you — both halves are needed (a task is addressed as
   `username~task_name`) and looking yours up by hand is a chore. A rejected token and an
   unreachable Apify are reported as different problems. Skippable: without it nothing is
   fetched, but the app runs and you can add postings by hand. A new token pasted on the
   settings page later is checked the same way, and if it belongs to a different Apify
   account, `username` is updated to match (the page tells you when it does).
2. **An Anthropic API key, optional.** With one, each posting is rated against your criteria;
   without one, postings arrive unrated and everything else works. The key is checked with
   Anthropic before it's saved (a free request that lists models), and a rejected key and an
   unreachable API get different messages. The settings page checks a new key the same way.
   It can't tell whether the account has credit: that only shows on the first billed call.
3. **Your first search** — an id, a name, your criteria, and optionally one Apify task to read.
   If your account has no tasks yet, leave the task blank: once setup is done, the settings
   page's [Apify tab](#creating-and-adopting-apify-tasks-the-apify-tab) can create one and add
   its feed for you. This is the step that produces a config the app can load. With scoring on, it also offers
   the recommended scoring model (ticked, with its price beside the default's). Leaving it
   ticked writes `[viability].model` into that search's own file, so it changes scoring only.
   Unticking it leaves the search to inherit `[ai].model`. The offer is not shown if the
   inherited model is already at or above the recommendation.
4. **What happens next.** Started by `./run_app.sh`, the app fetches and rates postings by
   itself from here, starting at once (see [Running ingest and scoring](#running-ingest-and-scoring-scheduler)),
   and this page says where to watch. Started any other way, or with the scheduler turned off,
   it gives the commands and the cron line that would do it instead.

Two things are worth knowing about how it works, because both are visible:

- **The config file is the only progress record.** There is no marker, no session and nothing
  stored anywhere else. Credentials are written first and the search last, which is what makes
  "the config loads" mean "setup finished" — and why stopping half way and coming back simply
  resumes, pre-populated from whatever is already in the file. A saved credential is reported as
  saved and never rendered back into the box; leaving the box empty keeps it.
- **The file it writes declares almost nothing — except where your data lives.** Every setting
  you do not choose is left out, so it follows `config.toml.DEFAULT` and picks up later
  improvements on a `git pull`. The exceptions are `db_path` and `uploads_dir`, written in at
  their shipped values from the very first save: a changed default for either would otherwise
  quietly point the install at a new, empty database. That is the same thing the "Write it
  down" notice asks an older install to do, so a new one never sees it.
- **It is for a config that will not load, not for a thin one.** With a working config,
  `/initial-setup` hands you to the settings page instead. A config that loads but can never
  bring a job in — no Apify token, or no search with a feed — is a different problem with a
  different answer: an app-wide notice saying so, with a link to where it's fixed (the Apify
  tab, when a token is set and only the feed is missing). An
  install upgrading from the pre-split single-file layout is a third: that one still refuses to
  start, naming `--splitlenses`, because it has a real database full of jobs and a setup page
  would be the wrong advice.

Once setup finishes, the app comes live without a restart — the database is created at that
moment, not before, so a half-finished setup leaves nothing behind but the config file it was
writing.

Everything the page asks about, and everything it does not, is editable afterwards from the
settings page.

## Defaults and overrides

Every setting with a shipped value has it in a tracked file, one per tier:

| Your file | Shipped defaults under it |
|-----------|---------------------------|
| `config.toml` | `config.toml.DEFAULT` |
| `searches/<id>.toml` | `search.toml.DEFAULT` |

The app reads the shipped file, lays yours over it key by key, and uses the result. So:

- **Your files only need the things you changed** — your credentials, your searches, and
  wherever you disagree. An otherwise-empty `config.toml` is a valid one.
- **To go back to a shipped value, delete the key.** That is the whole mechanism; there is no
  "reset" syntax to learn.
- **An improved default reaches you on a `git pull`**, instead of being frozen at whatever the
  template said the day you copied it. That is the point of reading these files rather than
  copying them: it applies to a search you are *already running*, not just a new one.

Two levels of merging, which matters for tables: setting `[ai].model` does **not** wipe the
shipped `[ai].effort`, and one `[viability]` key in a search file doesn't wipe its siblings.

**Collections are never merged** — `[company_aliases]`, `[labels]`, `[[tasks]]`,
`[[searches]]`. They're your data, so they aren't in either defaults file, and that is a rule
rather than an oversight: a key-wise merge cannot express *deleting* an entry, so a shipped
feed or label would be one no file of yours could remove. (`[[aggregators]]` is the same
problem solved the other way — your `aggregators.toml` replaces the shipped list *wholesale*,
precisely so you can delete a board.)

`search.toml.DEFAULT` is deliberately tiny — four behaviour switches. A search is mostly your
own content, and nothing shipped can have an opinion about what job you want. Note that one of
the four, `location_use_description`, feeds the scoring staleness hash: changing it in a
search file marks that search's existing scores stale and they re-score on the next run.

**Don't edit the `.DEFAULT` files.** Nothing stops you, but a pull will conflict with your
edit and the usual way out of that conflict throws it away. Put the value in your own file,
which always wins.

```bash
./ingest.sh --trimdefaults    # remove anything from config.toml that restates a default
```

It reports every key it removes and saves `config.toml.backup` first. Worth knowing what the
removal means: afterwards, "I deliberately chose this value" and "I never touched it" are the
same file, so a value you meant to **pin** should be re-added — a pinned value won't change
when the shipped default does.

If either `.DEFAULT` file is missing, the app refuses to start rather than guessing. They ship
with the code; restore one with `git checkout config.toml.DEFAULT` (or
`git checkout search.toml.DEFAULT`).

`--trimdefaults` covers `config.toml` only. A search file's four defaults are few enough to
spot by eye, and the settings page marks each value `default` or `inherited` anyway.

## Seeing your current configuration

The web app's **gear icon** opens a settings page showing everything below as labelled fields
with plain-English help, plus each file's full text with credentials blanked out. It's the
quickest way to check what the app actually believes without opening an editor — **and to
change it**: each tab is one file, and saving writes that file, keeping the version it
replaced as `<name>.backup`. Nothing is written unless the result still loads and differs from
the live config in exactly the settings you submitted. The files remain the source of truth;
the page and an editor are two views of the same thing. See
[Features → Settings page](features.md#settings-page) for what saving does and what it asks
before doing it.

**A new search can be created from the page too** — the **+ New search** tab at the end of the
tab bar, which is a lens tab for a search that doesn't exist yet, in setup order: what to call
it, where its jobs come from, then — once scoring is switched on — every `[viability]`
setting. Pressing Create writes the lens file and the `[[searches]]` entry together, verifying
both before either is written. `[viability].prompt` is required when scoring is on (without one
the search would rate nothing whatever else it says) and `location_prompt` is strongly
recommended; everything you leave alone writes no line at all and keeps inheriting from
`search.toml.DEFAULT`, which is what keeps a search file holding only what that search
actually says.

**Removing one** is at the bottom of its own tab, and is the same operation run backwards: the
`[[searches]]` entry goes first, then the lens file is renamed `<id>.toml.backup` (or kept, your
choice — keeping it means putting the entry back restores the search exactly, at the cost of the
id staying taken). It is offered only when you have more than one, because the manifest cannot
be empty. **It writes nothing to the database.** Every `job_search_state` row, every
`spend_ledger` row and every ingest bookmark keeps that search's id, which is what makes the
whole thing reversible — and the dialog quotes those counts before you decide, including how
many jobs no *other* search tracks. Dropping the lens and dropping its jobs are still separate
decisions; only the first one has a button.

The open-ended lists are edited a **row at a time** rather than through the tab's save,
because their contents are your own data and there is no fixed field to render: employer name
corrections (`[company_aliases]`, on the shared tab), the job-board list once forked
(`[[aggregators]]`), and — per search — its **feeds** (`[[tasks]]`) and **label names**
(`[labels]`). Those write the moment you click, so a tab with unsaved field edits asks you to
save or discard them first. The feeds editor offers your Apify account's real task and
schedule names, refuses a second feed for a task the search already pulls from (the two would
starve each other — see [Features](features.md#settings-page)), and asks before accepting a
task name your account doesn't have.

`db_path` and `uploads_dir` bind the open database and the attachments folder, so pointing one
somewhere else has to move your data rather than just the setting. They get a **Move…** button
instead of an editable field, which asks where to and then whether to bring the data along or
start fresh, and performs the move itself (under the writer lock, refusing rather than
half-moving). Editing either by hand in the file still works and still raises the restart
banner — the difference is that the file edit doesn't move anything.

> **Adding a config key?** Add it to `lib/settings_schema.py`'s catalog in the same commit,
> alongside the `config.toml.example` entry, and put its shipped default in
> `config.toml.DEFAULT` (or `search.toml.DEFAULT` for a per-search key).
> `tests/test_settings.py` drift-locks all of it: a setting that's in the example but not the
> catalog is invisible on the settings page, and invisibly so. A catalogued key is editable
> from the page for free — the form renders and validates from the catalog entry, so the only
> thing a new key needs beyond the entry itself is a `kind` (and `bounds`/`choices` if the
> value has a legal range).

## Top-level keys (`[basics]`)

Shared, app/DB-wide settings live under a `[basics]` table. (An older layout put these bare at the top level — still accepted, with a deprecation warning; run `python ingest.py --fixbasics` to migrate an existing config in place, comments preserved.)

```toml
[basics]
api_token   = "apify_api_xxxxxxxxxxxxxxxxxxxx" # Apify API token (required)
username    = "your-apify-username"            # Apify username (required)
db_path     = "jobs.db"                        # path to SQLite database (default: jobs.db)
uploads_dir = "uploads"                        # dir for job file attachments (default: uploads)
```

## Your job searches (`[[searches]]`)

`config.toml` must carry a `[[searches]]` manifest with **at least one** entry. Each entry names a file holding that search's own `[viability]` criteria, `[[tasks]]` feeds and `[labels]`. Several searches ("lenses") share one app and one database, scored independently.

**`search.toml.example`** in the repo root is a complete, working lens file — copy it to `searches/<id>.toml` and edit. It sits in the root rather than in `searches/` because that directory is gitignored: a real lens file is as personal as `config.toml` (your criteria, your reject lists, a path to your resume).

```toml
# config.toml — shared globals + the search manifest
[basics]
db_path = "jobs.db"
# … api_token, username, uploads_dir, dedup knobs …

[company_aliases]        # global (written at runtime by the app) → must live here
"Sirius XM" = "SiriusXM"

[[searches]]
search_id          = "tpm"                 # PERMANENT primary key — never rename (see note below)
search_name        = "TPM / Program Mgmt"  # shown in the UI's search selector
search_config_file = "searches/tpm.toml"   # holds [viability], [[tasks]], [labels]
adopts_legacy      = true                  # one-time: this search absorbs the pre-split jobs
                                           # of a DB that began as a single search (at most one)

[[searches]]
search_id          = "director"
search_name        = "Director of Eng/IT"
search_config_file = "searches/director.toml"
```

```toml
# searches/tpm.toml — per-search stanzas only
[viability]
enabled = true
prompt  = """…TPM-specific candidate framing…"""

[[tasks]]
name  = "apify-linkedin-tpm"
label = "dc"
```

Behavior:
- **Per-lens everything.** Status, viability, the salary/geo overrides, and event history are tracked separately per `(job, search)`; the same posting is one row in the jobs table with independent state under each search. Notes, attachments, and the description override are shared (you apply once).
- **The UI** shows one search ("lens") at a time — a selector appears in the navbar; switching sets `?search=<id>` (and a sticky cookie). The selector also offers **"All searches"**, a read-only combined view of every lens at once: a flat, un-grouped list with a **Search** column tagging each row's lens with a stable, color-coded badge (each search keeps its own hue). Because status/viability are per-lens, a posting tracked under two searches appears **once per search** — the row unit is the `(job, search)` tuple, so the same job can read *applied* in one row and *skipped* in another. Per-row status changes and preview-panel edits still work and target that row's own lens; page-wide actions with no single target lens (manual **Add job**, the **bulk-skip**) are hidden until you pick a concrete search. The sentinel is a view only — it is never a write target.
- **Scoring:** `./rescore_viability.sh` scores **every** search (each under its own criteria, in its own child process — the writer lock is process-scoped, so it fans out rather than looping in-process). `--search <id>` narrows to one. `./ingest.sh` already ingests all searches in one run.
- **Dedup:** automatic near-duplicate grouping never crosses searches; a manual merge/promote in the UI may.
- **Inheriting a pre-split database:** set `adopts_legacy = true` on the search that should inherit jobs stored before searches had ids; the next ingest/rescore/app start folds them in automatically (idempotent). At most one search may claim them. See below.
- **`search_id` is permanent; never rename it.** It's the primary key stored in every `job_search_state` row and prefixed onto every run-tracking key. Renaming it in config does **not** migrate those rows — it orphans them: the search then shows up empty (its status, viability, overrides, and history all gone) and every task re-ingests its full backlog. If you truly must change one, it's a manual DB migration (`UPDATE`ing `job_search_state.search_id` plus the `ingest_state`/`ingest_history` key prefixes), not a config edit. `search_name` (the display label) is free to change anytime.
- **Task `name`s, by contrast, are safe to rename** — including renaming on the Apify side, renaming back, or reusing an old name for a new task. Run-tracking keys off the immutable Apify run_id, not the task name, so an already-processed run is never re-ingested and a genuinely new run always is. (One consequence: within a single search, the same run is processed once regardless of which task name it arrived under.)

### Migrating a pre-split config

A `config.toml` written before the two-file layout keeps `[viability]`, `[[tasks]]` and `[labels]` inline and has no `[[searches]]` manifest. That shape no longer loads; the error says so and names the fix:

```bash
./ingest.sh --splitlenses tpm                  # or any id: letters, digits, _ and -
./ingest.sh --splitlenses tpm --lens-name "TPM / Program Mgmt"
```

It moves those stanzas — comments, banners and layout intact — into `searches/tpm.toml`, appends a `[[searches]]` entry for them marked `adopts_legacy = true`, and leaves the system settings where they are. The `adopts_legacy` flag is what carries your **existing jobs** onto the new search: statuses, viability scores, notes, applied dates and ingest bookmarks all re-tag onto `tpm` on the next ingest or app start, so nothing re-scores and no backlog re-ingests.

Pick a real name for the search — it's permanent (see below) and it's what the UI's selector shows. The migrator refuses rather than half-finishing: it writes nothing unless both files re-parse *and* the search's effective config comes out identical to the old flattened one, key for key. It also refuses to overwrite an existing lens file, to run twice, or to accept a `search_id` that isn't usable as a filename and database key.

## Labels

*Lives in a per-search file (`searches/<id>.toml`).*

Map short label keys to display names shown in the UI filter bar. Any label without an entry is shown uppercased.

```toml
# searches/<id>.toml
[labels]
dc = "DC/DMV"
nc = "NC"
```

## Tasks

*Lives in a per-search file (`searches/<id>.toml`).*

Each `[[tasks]]` entry defines one Apify task this search ingests from.

```toml
# searches/<id>.toml
[[tasks]]
name  = "my-job-search-dc-dmv"   # Apify task name (short form)
label = "dc"                      # label key stored in the database
```


Multiple tasks can share the same `label` — they contribute to the same filter group. Use the Source filter in the UI to distinguish LinkedIn from career-site results within a label.

### Per-task keys

| Key | Default | Description |
|-----|---------|-------------|
| `name` | *(required)* | Apify task name (short form — the ingestion script adds `username~` automatically) |
| `label` | *(required unless `label_from_input` is set)* | Short key stored in the database |
| `actor` | `"linkedin"` | `"linkedin"` or `"careersite"`. Use `"careersite"` for `fantastic-jobs/career-site-job-listing-api`. Career-site jobs get a `cs_` ID prefix to avoid collision. Adding a feed from the setup page or the settings page **requires** a choice: it is filled in for you when Apify reports the task runs one of the two scrapers above (the task's own name is never used), and otherwise the box starts empty and the feed is refused until you pick one. An existing feed with no `actor` line keeps meaning LinkedIn. |
| `label_from_input` | *(unset)* | Read the label from a named field in each run's INPUT record. See [Generic tasks](#generic-tasks-with-per-schedule-labels) below. |
| `exclude_ats_duplicates` | `false` | Skip LinkedIn results the actor has flagged as duplicates of career-site postings. Useful when running parallel LinkedIn + career-site tasks for the same geography. **Only does anything on an `actor = "linkedin"` task** — the `ats_duplicate` flag it reads is emitted by the LinkedIn actor alone, so setting it on a `careersite` task is inert (harmless, but it isn't the career-site half of the pairing). The settings page marks it as such. |
| `reset_on_change` | *(global value)* | Per-task override of the global `reset_on_change` setting. |
| `fuzzy_dedup` | *(global value)* | Per-task override of the global `fuzzy_dedup` setting. |
| `schedule_name` | *(unset)* | Ingest only the runs that this Apify **schedule** triggered. Lets two searches share one Apify task, split by schedule. The schedule's console **name** (an opaque schedule id also works). Also accepts a **list** of names, for one search whose task is started by several sibling schedules — see [Outgrowing one schedule](#outgrowing-one-schedule). See [One Apify task, two schedules](#one-apify-task-two-schedules) below. |

### One Apify task, two schedules

Two **searches** (lenses) can share a **single** Apify task definition when the only difference between them is the input a schedule injects — e.g. one scraper invoked by a US schedule and a Europe schedule that pass different location limiters, each feeding a different search. Apify lists runs per *task*, not per *schedule*, so a shared task's run list mixes both schedules' runs; there is no server-side "runs of schedule X" query. Set `schedule_name` on each search's task entry to filter its ingest down to only the runs that schedule triggered — matched on the run's platform-stamped `meta.scheduleId` (already present on the run-list response, so no extra API calls). Without it, **both** searches would ingest **both** schedules' postings.

```toml
# searches/midatl_tpm.toml
[[tasks]]
name          = "derek-tpm-scraper"          # the SHARED Apify task
label         = "tpm"
schedule_name = "job-search-schedule-usa"

# searches/europe_tpm.toml
[[tasks]]
name          = "derek-tpm-scraper"          # same Apify task
label         = "tpm"
schedule_name = "job-search-schedule-europe"
```

`schedule_name` is the schedule's name as shown in the Apify console. Apify stamps each run with the schedule's opaque *id* (in `meta.scheduleId`), not its name, so ingest fetches the account's schedules once per run and resolves the name → id before matching. (An opaque id in the field also works and skips a lookup path; the value is tried as an id first, then as a name.)

A run whose schedule doesn't match is skipped and recorded as seen for *this* search only (so it isn't re-probed each cycle); the sibling search that owns that schedule still ingests it under its own history. Leaving `schedule_name` unset preserves the default single-schedule behavior (every run of the task is ingested).

**Adding a scoped search to a task with history — seed it first.** Resolving a run's schedule costs one API call per run (`scheduleId` is on the run *detail*, not the run *list*). A brand-new search has no ingest history, so it would scan the task's *entire* run backlog one run at a time — slow, and usually pointless (you added the lens to track its schedule going forward, not to dredge a mostly-foreign back-catalog). Run `ingest.py --seed <search_id>` once: it marks the search's current runs all-seen (list-only, no per-run fetch — instant) so the search starts from *now* and only processes runs created afterward. A scoped task also prints a `--seed` hint if a normal ingest is about to probe a large batch.

**Troubleshooting a `0 of N run(s)` dry run:** if scoping matches nothing, ingest prints the schedule ids actually present on that task's runs (`NOTE: … Schedule ids present: <id> (count), …`), and — if the name itself wasn't found among your account's schedules — a `WARNING` listing the known schedule names. Cross-check the spelling against the console.

### Outgrowing one schedule

Apify caps how many tasks a single schedule can start (10 on current plans). A search that needs
more invocations than that — say five career-site entries and five LinkedIn entries, and now a
sixth region for each — has to split them across **sibling schedules**. Give `schedule_name` a
**list**, and the one task entry ingests the runs of all of them:

```toml
# searches/midatl_tpm.toml
[[tasks]]
name          = "derek-career-site-tpm"
schedule_name = ["job-search-schedule-tpm-usa", "job-search-schedule-tpm-usa-2"]
label_from_input = "_jobsearch_label"
actor         = "careersite"
```

A bare string still works and means exactly what it always did, so no existing config changes.

**Do not instead add a second `[[tasks]]` entry for the same task with the other schedule.** It
looks equivalent and silently isn't. The run bookmark (`state_key`) has no schedule component, and
run selection filters against the **whole search's** ingest history — so whichever entry runs
first marks the other's runs as seen (the same `mark_run_seen` that stops foreign runs being
re-probed) and the second entry never sees them again. Not once: permanently, every cycle, with no
error and no log line. You would simply never get those postings. The cross-lens safety argument
for `mark_run_seen` depends on the competing entry being in a **different search**, which is
exactly what isn't true here.

The list form sidesteps it by keeping **one entry per (search, task)**, so there is no second
entry to race with and the bookmark model is untouched. Matching is set membership on the resolved
ids; duplicates and blanks in the list are dropped, and ordering only affects the log line.

Everything else is unchanged: each distinct name is resolved to its opaque id **once per ingest
run**, cached and shared across every task that mentions it (so listing two schedules costs one
extra lookup, not one per task or per Apify run); a run matching none of them is marked seen for
this search only; and an unset — or empty — `schedule_name` still means "ingest every run of this
task".

### Generic tasks with per-schedule labels

Instead of creating one Apify task per search variation, create a single generic task and drive the label from per-schedule input overrides. This reduces maintenance: add the task N times to one schedule, each entry with its own bespoke input overrides.

**(Sample) Apify schedule input override (per entry):**
```json
{
  "locationSearch": ["Virginia, United States", "Washington, District of Columbia, United States"],
  "locationExclusionSearch": ["West Virginia, United States"],
  "_jobsearch_label": "dc"
}
```

**`config.toml`:**
```toml
[[tasks]]
name             = "my-generic-linkedin"
label            = "unknown"          # fallback if field not found in run input
label_from_input = "_jobsearch_label"

[[tasks]]
name             = "my-generic-careersite"
label            = "unknown"
label_from_input = "_jobsearch_label"
actor            = "careersite"
```

The ingest script fetches each run's INPUT record from Apify and extracts the label field. The field is passed through to the actor, which silently ignores it. Existing tasks with a hardcoded `label` and no `label_from_input` are unaffected.

## Creating and adopting Apify tasks (the Apify tab)

The settings page's **Apify** tab (`/settings#apify`) shows what is on your Apify account and
can create new tasks there, so you don't have to leave the app to get a search fetching. It is
the one settings tab that isn't a config file. Its contents are read from Apify the first time
you open it (one request per task and schedule) and cached for a day. **Re-read from Apify**
drops that cache, which is what you want after changing something on apify.com.

### The scheme

Everything the tab creates, and everything it checks, follows the arrangement described in
[Generic tasks](#generic-tasks-with-per-schedule-labels):

- A **task** holds what to search for: titles, exclusions, employment type, seniority
  (LinkedIn), and the most jobs per run (`limit`).
- Its **schedule** says how often, and has **one action per region**. Each action passes that
  region's `locationSearch` / `locationExclusionSearch` / `aiWorkArrangementFilter`, a
  `_jobsearch_label`, and its own `timeRange`.
- The **feed** reads the task with `label_from_input = "_jobsearch_label"` and
  `schedule_name = [<the schedule>]`.

**The search window (`timeRange`) goes on each region's action, not on the task.** The window
that's right depends on how often the schedule runs, and one task can be run by schedules with
different cadences. The task itself carries a neutral `24h`, which only a manual run uses.

### How often, and what it costs

Apify bills for every job a run returns, including ones an earlier run already returned.
De-duplication happens later, in ingest. So each cadence pairs with the narrowest window that
still survives **one missed run**, and the tab shows what that overlap costs:

| Cadence | cron (UTC) | Window | Each job billed up to |
|---|---|---|---|
| Every 30 minutes | `6,36 * * * *` | `1h` | ~2× |
| Twice a day | `6 6,18 * * *` | `24h` | ~2× |
| Every 6 hours | `6 */6 * * *` | `24h` | ~4× |
| Daily | `6 6 * * *` | `7d` | ~7× |

There is **no hourly** preset. Hourly pairs either with `1h`, which loses jobs whenever a run is
missed, or with `24h`, which bills each job ~24×. **`6m` is never used.** It's a backfill window,
and with it the LinkedIn actor refuses description search and returns nothing.

The confirmation before creating quotes a daily **job** ceiling: `limit` × runs a day × regions.
It never quotes a dollar figure, because a guessed price on a spend dialog reads like a measured
one. An optional per-run spend cap (`maxTotalChargeUsd`) makes Apify stop any run that would
bill past it.

### Creating a task

Choose the kind (LinkedIn or career sites; it decides which scraper runs, and is never guessed),
name the task, say what to search for, pick a cadence, and add one or more regions. Each region
gets a short label: its jobs are filed under that label in the filter bar. Then either choose
which search reads it, or leave that for later. You can also create it **disabled**, so nothing
runs, and nothing is billed, until you switch it on at apify.com.

Two settings are always written and never offered:

- **`descriptionType = "text"`**. The LinkedIn actor returns no description at all when this is
  empty, and a job with no description can't be scored.
- **`aiEmploymentTypeFilter`**, never `EmploymentTypeFilter`. The actor's page says the old field
  is *"Deprecated and removed on 22 February 2027"*. The new one filters on an AI-normalised
  type, where the old one used the source's raw, country-specific value.

Creation runs in three steps, and each failure is reported in the step's own terms:

1. **The task.** If this fails, nothing exists.
2. **The schedule.** If this fails, the task is deleted again, so nothing is left behind. If
   that delete also fails, the message names the task, so you can remove it by hand.
3. **The feed**, if you chose a search. It's written as `label = "unknown"` (the fallback) with
   `label_from_input` and `schedule_name` set. If this step fails, the task and schedule still
   exist, and the message tells you what to add by hand.

A name already on your account is refused, and so is a search that already has a feed by that
name. Both are checked before anything is written to Apify.

### Adopting what you already have

Each task and schedule card lists how it differs from the scheme. Where a difference has a safe
fix, it gets an **Adopt** button; a card with more than one also gets **Adopt all**. Nothing
about this is stored: the differences are worked out from the account each time the tab loads.

| Finding | Fix |
|---|---|
| A schedule's regions have no window of their own, so they use the task's | Put the cadence's window on each region. Taken from the **cadence**, never copied from the task. Behaviour changes only if the task's window was wrong for the cadence, and the confirmation says so per region. |
| A region's window is too narrow to survive a missed run | The same fix. |
| A region's window is wider than its cadence needs (billing each job many times over) | Narrow it to the cadence's window. A separate fix from the one above, because it changes what is fetched and billed. |
| A deprecated field that is a pure rename (`aiHasSalary` → `hasSalary`, `includeLinkedIn` → `includeCompanyDetails`) | Rename it. |
| `EmploymentTypeFilter` | Rename it to `aiEmploymentTypeFilter`. The confirmation says that the meaning changes, and how long until the old field is removed. |
| LinkedIn `descriptionType` isn't `text` | Set it. |
| A cron that isn't one of the presets | Reported only. Changing your cadence is your call. |
| A region with no label, while a feed reads labels from the input | Reported only. A label would have to be invented. |
| A scraper the app doesn't read; a schedule that's disabled, read by no search, or runs a missing task; a task with no schedule | Shown as information. |

Each fix asks first, showing the server's own description of the change. Then it:

1. **re-reads the object** and refuses if it was changed on apify.com since the tab loaded (reload
   the tab and look again);
2. **saves the current version** to `~/.cache/jobsearch/apify-backups/<task|schedule>-<name>-<time>.json`,
   so any fix can be undone by hand;
3. changes **only** what the fix names, keeping every other region and setting as it was;
4. **re-reads it again** and reports whether the finding is actually gone. Apify accepting the
   request isn't taken as proof.

A write that loses its connection is reported as possibly having happened, never retried.
Reload the tab to see which way it went.

The token needs permission to create and update tasks and schedules. A token Apify rejects
outright, and one it accepts but won't let do this, get different messages.

## Running ingest and scoring (`[scheduler]`)

While the app is running, it fetches new jobs and scores them itself. That's what a cron line
running `ingest.sh` and then `rescore_viability.sh` used to do.

**When it fetches.** The app reads your Apify schedules (the same ones the Apify tab shows)
and fetches `settle_minutes` after each one fires. It only watches schedules that are enabled
and that run a task one of your feeds reads. If a feed has a `schedule_name`, only the
schedules it lists count. Schedules that fire within five minutes of each other share one
fetch. If the schedules can't be read at all, the app fetches every `fallback_minutes`
instead. That happens with no Apify key, with Apify unreachable, or with a schedule written
in a form the app doesn't understand (names like `MON`, or `L`).

Ingest only collects runs Apify reports as finished. A fetch that comes too early misses that
run, and the next fetch collects it. So the timing doesn't need to be exact, and
`settle_minutes` only has to be long enough that it usually isn't early.

**Catching up.** When the app starts, it fetches at once if a schedule fired since the last
fetch finished, however that fetch was run. A laptop that slept overnight catches up in one
fetch, not one per missed schedule. A restart a few minutes after a fetch does nothing. A
pause works the same way: everything missed while paused is collected by one fetch when you
resume.

**Scoring** runs after every fetch that succeeds, as the cron line's `&&` did.

**If you keep a cron line,** set `enabled = false`. If both run, one of them simply finds the
other already running and skips, so nothing breaks, but two things are doing one job.

| Key | Default | |
|-----|---------|---|
| `enabled` | `true` | Fetch and score automatically while the app runs. |
| `settle_minutes` | `10` | Minutes after a schedule fires before fetching (1–120). |
| `fallback_minutes` | `60` | Minutes between fetches when the schedules can't be read (15–1440). |
| `ingest_log` | `"ingest.log"` | Where each fetch's output goes. Relative to the config file's folder. |
| `viability_log` | `"viability.log"` | Where each scoring run's output goes. Same anchoring. |
| `log_max_mb` | `10` | When a log passes this size, a new one starts; the old one is kept as `<name>.1`. |

## Global keys

These live under `[basics]` in `config.toml` (not inside `[[tasks]]`; bare top-level placement is still accepted but deprecated — see the top of this doc). Per-task overrides where noted.

| Key | Default | Description |
|-----|---------|-------------|
| `reset_on_change` | `true` | Reset `skipped`/`autoskipped` jobs back to `new` if their description changes. Set `false` for tasks where employers frequently make minor edits. Per-task `reset_on_change` overrides this. |
| `auto_ghost` | `false` | Automatically move `applied` jobs to `ghosted` when they've been waiting longer than `auto_ghost_days`. Only affects `applied` — `interviewing` and later statuses are intentionally excluded. |
| `auto_ghost_days` | `180` | Number of days since `applied_at` before auto-ghosting. |
| `fuzzy_dedup` | `true` | Master switch for near-duplicate detection. Per-task `fuzzy_dedup` overrides this. |
| `fuzzy_desc_threshold` | `0.85` | Minimum description similarity (0–1) to consider two jobs near-duplicates. |
| `fuzzy_title_threshold` | `0.6` | Minimum title *character* similarity used as a fast pre-filter before the description check. |
| `fuzzy_title_word_threshold` | `0.6` | Minimum title *word-overlap* (Jaccard on lowercased alnum tokens) required for a near-duplicate. Rejects distinct roles that share a tail phrase but differ by a qualifier — e.g. "Engineering Project Manager" vs "Technical Project Manager" (0.5) — even when their descriptions are near-identical. Suffix/reorder variants ("Software Engineer" vs "Software Engineer - Remote", 0.67) still merge. |
| `fuzzy_title_id_gate` | `true` | When both titles carry a req/posting-ID code and the codes differ (e.g. `[AQ-14258]` vs `[AQ-15000]`, `Req 14258` vs `#15000`, `L5` vs `L4`), treat them as different requisitions and never merge — even with byte-identical descriptions. A shared code, or one side lacking a code, falls through to the normal gates. A "code" is a title token that mixes letters and digits or contains a 4+-digit run; bare short numbers ("Level 3") are ignored. Set `false` to disable. |
| `inherit_canonical_status` | `true` | When a new job is linked as a duplicate, inherit the canonical's current status. Set `false` to always start duplicates as `new`. |

## AI engine settings (`[ai]`)

The AI-backed features (viability scoring and description reformatting) share one
engine configuration. Put the Anthropic key and default model here once:

```toml
[ai]
api_key = "sk-ant-xxxxxxxxxxxxxxxxxxxx"   # or set ANTHROPIC_API_KEY env var
model   = "claude-haiku-5-5"              # default model for all AI features
effort  = "medium"                        # default thinking effort (reasoning models only)
```

| Key | Default | Description |
|-----|---------|-------------|
| `api_key` | *(env)* | Anthropic API key. Falls back to `ANTHROPIC_API_KEY`. |
| `model` | `"claude-haiku-5-5"` | Default model; a feature section may override it. |
| `effort` | `"medium"` | Default thinking effort (`low`/`medium`/`high`/`xhigh`/`max`); a feature section may override it. **Applies only to reasoning models** — see below. |

**Resolution order** for each feature: a value in the feature's own section wins,
then `[ai]`, then the built-in default / `ANTHROPIC_API_KEY`. This is backward
compatible — an `api_key`/`model` left under `[viability]` still works as an override.

### Model pricing

Pricing lives in **`model_pricing.json`** (tracked, shipped) rather than in code, so a model can
be priced without a code change. Rates are USD per *million* tokens; only `input` and `output`
are stored, and the two cache rates are derived from input by a multiplier — `cache_write_mult`
(default 1.25) and `cache_read_mult` (default 0.10). The 0.1× is standard but not universal:
Fable/Mythos 5.1 bill cache hits at 0.025×, per a *footnote* on the pricing page rather than a
column, which is why the multiplier is overridable per model.

**Prices are temporal.** A model maps to either a single rate object — shorthand for "this
price, for all time" — or a *list* of periods, each optionally carrying `effective_start` and
`effective_until` (`YYYY-MM-DD` or `YYYY-MM-DDTHH:MM:SS`, UTC):

```json
"claude-sonnet-5": [
  { "input": 3.00, "output": 15.00, "effective_until": "2026-09-23" },
  { "input": 2.00, "output": 10.00, "effective_start": "2026-09-23" }
]
```

Periods are **half-open** `[start, until)`, so one ending on 2026-09-23 and the next starting
that day don't overlap. Both failure shapes are fatal at load: an **overlap** makes the rate at
an instant ambiguous, and a **gap** makes it unknown — which is the same failure as not knowing
today's price, and we already refuse to run on that. Inventing a neighbouring period's number
would be worse than refusing.

This is what makes a mispriced ledger repairable. `cost_usd` is a *cache* — every AI row stores
the model and all four token counts — so `./tools/reprice.sh` recomputes each row at the rate in
effect at **its own** timestamp. See [Repricing](#repricing) below.

> It's JSON rather than TOML because `.gitignore` carries a blanket `*.toml` — the rule that
> keeps the secret-bearing `config.toml` and every `searches/*.toml` out of the repo. The shipped
> table has to be tracked, and adding a negation to that glob would weaken the protection for
> every other file it covers.

**Adding a model yourself: `model_pricing.local.json`.** Anthropic ships models faster than this
repo does. Drop a file next to the shipped one (gitignored; override the path with
`JOBSEARCH_MODEL_PRICING`) using the same shape, and it merges **per model** over the shipped
table:

```json
{
  "models": {
    "claude-sonnet-5-5": { "input": 2.00, "output": 10.00 },
    "claude-haiku-4-5":  { "input": 0.80, "output": 4.00,
                           "suppress_drift_warning": true,
                           "note": "negotiated rate" }
  }
}
```

A local entry **replaces** the shipped one outright rather than patching individual fields, so an
override always describes a complete, coherent price — a half-inherited hybrid (new input rate,
stale cache multiplier) would be silently wrong with nothing to catch it. Edits are picked up
without a restart. A malformed file is a hard error, not a fall-back to shipped prices: quietly
billing at rates you deliberately overrode is the failure this is meant to prevent.

> **Overriding a model means owning its whole price history.** The replacement is per *model*,
> not per period — splicing your periods into ours would produce a timeline nobody authored, and
> the resulting hybrid would be wrong with nothing to catch it. So if you override
> `claude-sonnet-foo`, it's on you to know that model's pricing history: declaring only
> `{"effective_start": "<today>"}` silently orphans every ledger row written before then, and
> `./tools/reprice.sh` will refuse to run rather than guess what they cost. Consult the
> [canonical pricing table](https://platform.claude.com/docs/en/about-claude/pricing) if you need
> the historical rates, and declare a period covering each era you care about. The batch entry
> points detect the common version of this mistake and print a warning naming the model, the date
> your override starts, and the history it dropped — but the warning is a safety net, not a
> substitute for writing the timeline correctly.

Every run that can spend money **discloses** which models are locally priced — `ingest.py` and
`rescore_viability.py` print a `NOTE:` line at startup, and the stats modal says so next to the
cost figures. `suppress_drift_warning` turns off the *comparison warnings* described below (a
negotiated rate has no reason to match the public page); it does **not** suppress that
disclosure, because a forgotten override quietly distorting months of cost figures is exactly
what the disclosure is for.

**The drift check.** `tests/test_pricing_live.py` diffs `model_pricing.json` against Anthropic's
published pricing page and **fails** on a real mismatch, so the shipped table can't go stale.
Local overrides only ever produce **warnings**, never failures — a deliberate override (a
pre-announcement price, a negotiated deal) must not be able to redden the suite. Two warnings
exist: an override that *disagrees* with the published page (usually a typo, occasionally
intentional), and one that has become *redundant* because the shipped table caught up. The
redundant case matters more than it looks: the override keeps winning, so the next time that
price changes and the shipped table is corrected, your stale local copy silently overrides the
correction.

**Every configured model must be priced, or the run refuses to start.** `ingest.py` and
`rescore_viability.py` check each search's models after loading config and exit before spending
anything; the app's on-demand rescore refuses that one request the same way (it keeps serving,
since config is hot-reloaded). An unpriced model still scores jobs, but its
[spend ledger](features.md) rows are written at $0 and are indistinguishable from genuinely free
ones afterwards — and because rows are priced at call time, the real cost can't be reconstructed
later. The error names the model, the config key and the search, and gives both fixes. A **dated
snapshot** (`claude-sonnet-5-20260101`) needs no entry: it's the same model pinned, so it
inherits its base model's rates. A **point release** (`claude-sonnet-5-5`) does need one — it's a
distinct model that may bill differently, so it is never allowed to inherit its predecessor's
numbers.

### Repricing

When a price changes — or when you discover one changed weeks ago — the ledger can be repaired,
because `cost_usd` is derived from data every row already stores:

```bash
./tools/reprice.sh --dry-run          # show what would move, per lens and model
./tools/reprice.sh                    # apply
./tools/reprice.sh --model claude-sonnet-5 --search europe_tpm   # narrow
```

The sequence is: close the old period and add the new one with the **real effective date from
the announcement**, dry-run, then apply. Each row is recomputed at the rate effective at its own
`ts`, so a single run repairs a mixed-era ledger correctly — there's no cutoff flag to supply,
because the timeline already encodes it.

It's deliberately manual. Anthropic publishes *current* rates, not effective dates or a price
history, so the cutoff is a judgment call made from the announcement email — the one fact this
repo cannot observe. A row whose model has no period covering its timestamp aborts the whole run
(listed per model-month) rather than repricing some rows and leaving others stale. Apify rows are
skipped: their charge was never derived from a token count, so there's nothing to recompute. The
run takes the same writer lock as ingest and rescore.

**`effort` — how it's applied.** Effort controls how much a *reasoning* model (Claude 4.6+/5,
e.g. `claude-sonnet-5`) thinks before answering. It parallels `model`: an `effort` sits alongside
every `model` knob (`[ai]`, `[viability]` + its `location_effort`, `[descriptions]`), with the same
resolution order. But it only *does* anything when the resolved model is a reasoning model — on the
default Haiku (a non-reasoning model) the value is **ignored/thrown away**, and if you set it
explicitly there, the batch runs print a one-line notice saying so. Unlike `model`, the *effective*
effort (i.e. the value actually used — nothing on a non-reasoning model) is folded into the
viability staleness hash, so **changing the effort re-scores every job** when it actually changes
scoring, and is a no-op on a Haiku config.

## Viability scoring (`[viability]`)

*Lives in a per-search file (`searches/<id>.toml`).*

Each score is a `high`/`medium`/`low` rating plus a one-sentence reason and a self-reported **factor breakdown** (a signed −2…+2 contribution, where 0 = no effect, for six fixed dimensions — *role requirements fit*, *role interest fit*, *seniority fit*, *company fit*, *compensation*, *location* — plus any extra axes the model surfaces). The breakdown is always produced when scoring runs — there's no config key for it — and is shown in the job preview panel. Note that *role interest fit* and *seniority fit* read your candidate `prompt` for intangibles (e.g. "I don't want to be farmed out as a consultant") and level tolerance ("open to a small step down"), so state those preferences there. Wording matters: an **absolute** dealbreaker ("won't", "not interested in", "refuse") acts as a **veto** that forces the rating to `low` regardless of other factors, whereas a soft preference ("prefer to avoid", "ideally") is weighted as a strong negative but won't by itself disqualify. See [Features → Viability scoring](features.md#viability-scoring) and, before adopting a prompt edit, the `tools/compare_scoring.sh` stability check described there.

```toml
[viability]
enabled = true
model   = "claude-sonnet-5"     # optional: override [ai].model for scoring
effort  = "medium"              # optional: thinking effort for the scorer (reasoning models only)
prompt  = """
Describe yourself as a candidate…
"""

# Optional: a resume file, folded into the profile as ground-truth of your real experience.
# Path is relative to THIS file. Formats: .md/.txt, .pdf (needs pypdf), .docx (needs python-docx).
resume_file = "resume.md"

# Optional geographic preferences (see below):
location_prompt = """
I currently reside in Alexandria, Virginia.
PREFERRED: DC Metro / Northern Virginia; also fully remote with no state restriction that
bars my current residence (Virginia) — i.e. I can work it without moving.
GOOD: Raleigh/RTP and elsewhere in North Carolina.
ACCEPTABLE: South Carolina.
POOR: on-site/hybrid whose only locations are outside VA/DC/NC/SC, unless fully remote.
State-restricted remote: some "remote" roles restrict eligibility to (or exclude) residents
of certain states. I presently reside in Virginia but am willing to establish residence in
DC, NC, or SC for a role I want. So do NOT treat such a role as closed just because VA is
excluded — it is workable as long as its eligible-state list includes any of DC, NC, or SC.
Rate it by the best eligible state among those: DC → PREFERRED (my metro; no real move);
NC → GOOD; only SC → ACCEPTABLE; none of DC/NC/SC eligible → POOR.
If a posting's ONLY location is an entire country ("United States") with no state or city,
assume it falls within my target areas (my searches are already geographically pre-filtered)
and treat it as at least ACCEPTABLE.
"""
location_model = "claude-haiku-5-5"   # optional; defaults to [ai].model
location_effort = "low"               # optional; effort for the location sub-call (reasoning models only)
location_use_description = true        # optional; default true (see below)

# Optional auto-skip (disabled by default):
auto_skip            = false
auto_skip_confidence = "low"   # "low" (only low) or "medium" (low + medium)

# Optional company reject-list (employers you'll never work for). One name per line reads best
# as the list grows; the inline form ["Initech", "Globex"] is equivalent (TOML parses both the same):
reject_companies = [
    "Initech",
    "Globex",
]
```

> **The author does not recommend anything below Sonnet for `[viability].model`.** The
> settings page says so too, on the field itself, whenever the resolved model is cheaper than
> that — and it is advice rather than a shipped default because a default would populate the
> key in every search and break the `[ai].model` cascade for the people who had already set it
> well (see [features → Settings page](features.md#settings-page)).
> The global default (`[ai].model`) is `claude-haiku-5-5` on purpose — it's the cheapest model,
> and the other AI feature (description reformatting) is high-volume, low-judgment work where
> Haiku is the right call. Viability scoring is different, and it's worth spending a little more
> here for three reasons:
> 1. **The rating is a genuine judgment, not a classification.** Weighing scope, seniority, comp,
>    industry, and deal-breakers against a detailed candidate profile rewards a stronger model
>    with more discerning, better-calibrated ratings and reasons; Haiku is comparatively blunt.
> 2. **It sets the geographic sub-call's model when `location_use_description` is on.** That
>    sub-call then reads full job descriptions, and Haiku mis-reads them — it false-`POOR`s
>    fully-remote roles whose descriptions merely mention other regions (which then get clamped to
>    `low`), where Sonnet correctly tells a real "remote only for residents of X" restriction from
>    incidental prose. Setting a capable `model` fixes scoring *and* geography in one place.
> 3. **The cost delta is small.** The candidate profile (the bulk of the tokens) is prompt-cached,
>    so after the first call a full rescore is cheap, and rescores are incremental. The quality
>    gain far outweighs the few extra cents. (If you'd rather keep scoring on Haiku, set
>    `location_model` to a capable model instead, so at least the description-aware geo call is
>    accurate.)

> **State-restricted remote roles.** A common trap: a posting says "remote" but its description
> excludes your home state (e.g. *"remote, but not eligible to be hired in … VA …"*). With the
> description on (the default), the geo sub-call honors that condition — it drops the remote
> option for you and rates by whatever's left, which is often just an out-of-area office → `POOR`
> → forced to `low`. That's correct **only if you truly can't take the job.** If you'd relocate to
> an *eligible* state you otherwise like, say so in `location_prompt` — the sub-call judges by the
> residence/constraints you state, not just where you live now. Name the states you'd move to and
> the tier each earns, and tell it a role stays workable when its eligible list includes any of
> them (see the example above). Value judgments live entirely in `location_prompt`, so this is the
> place to encode it — no code change. Because your current state (the one being excluded) is
> baked into the wording, **revisit this rule if you actually relocate.** Per job, the manual
> **geo-fit `ACCEPTABLE` override** is the quick escape hatch — it skips the sub-call entirely and
> suppresses the `low`-clamp for that one posting.

| Key | Default | Description |
|-----|---------|-------------|
| `enabled` | `false` | Enable viability scoring. |
| `api_key` | *(from `[ai]`)* | Optional per-feature override of the Anthropic key. |
| `model` | *(from `[ai]`)* | Optional per-feature override of the model. |
| `effort` | *(from `[ai]`)* | Thinking effort for the scorer, applied only on a reasoning `model` (see `[ai].effort`). Its effective value is in the staleness hash, so changing it re-scores. |
| `prompt` | *(required)* | Your candidate description. Be specific: background, target roles, deal-breakers. |
| `resume_file` | *(none)* | Path to a resume file — normally **picked from the resume library** on the settings page rather than typed (see [The resume library](#the-resume-library) below), which writes `resumes/<name>` here. Folded into `prompt` as **authoritative, ground-truth** evidence of your **actual** experience — so `role_requirements_fit` is judged against your real background, not just the self-description. It also **mandates** an extra `application_competitiveness` factor: the **employer's-eye** view of how likely you are to get a positive response (a screen/callback) rather than be filtered out — a distinct question from whether the role fits *you*, with its own signed −2…+2 contribution shown in the breakdown. Resolved **relative to the search file that declares `[viability]`** — so `searches/resume.pdf`, or `../resume.pdf` for one in the repo root, and each lens can point at a resume tailored to that kind of role; an absolute path works too. Formats: **`.md`/`.txt`** (read directly), **`.pdf`** (needs `pypdf`), **`.docx`** (needs `python-docx`) — those two libraries are only required if you actually use those formats. The resume's **text** is folded into the staleness hash (via `prompt`), so **editing the resume re-scores** the jobs that see it, while a rename or a byte-identical copy churns nothing. A configured-but-unreadable resume (missing file, empty/image-only PDF, unsupported format, or a missing extractor library) is a **loud config error** — not silently ignored, since a silent skip would leave scores looking resume-informed when they never saw it. **Tip:** PDF/DOCX text extraction can garble multi-column layouts, tables, or headers. Common **letter-spaced** headers (a title stored with wide tracking that extracts as `P R O F E S S I O N A L  S U M M A R Y`) are **auto-repaired** back to real words; other garble may survive, so run **`./tools/preview_resume.sh <file>`** to print the exact text the scorer will see and sanity-check it before relying on a run. |
| `location_prompt` | *(none)* | Your geographic/remote preferences. When set, a focused single-purpose AI call matches each job's location(s) against this and feeds only the verdict — one of four ordinal tiers `PREFERRED` > `GOOD` > `ACCEPTABLE` > `POOR` — to the main scorer, which reads geography far more reliably than parsing a multi-city list inline. The tier names are generic; **your** prompt decides which locations earn which tier. Put **all** location/remote judgments here and keep geography out of `prompt` so it isn't double-judged. Editing it re-scores every job (it's folded into the staleness hash). The sub-call also reads each job's **description**, so it honors eligibility conditions in the prose (e.g. a "remote" role that only accepts residents of certain states) — **include where you live** so it can tell whether such conditions include you. A **`POOR`** verdict — the bottom tier, meaning no listed location or remote option the candidate can actually work — **deterministically forces the overall viability to `low`** (geography is a hard disqualifier); the main scorer would otherwise discount it and still return `medium`. The other three tiers flow to the scorer as advisory context. When this override fires, the score's reason keeps the model's own explanation with a bracketed `[Forced to LOW: …]` note appended. *Tip:* if your ingest tasks already restrict searches by geography, you can tell the prompt to assume a bare-country location (`"United States"`) is in-area — the feed wouldn't have surfaced it otherwise. |
| `location_effort` | *(auto)* | Thinking effort for the location sub-call (reasoning models only). Mirrors `location_model`'s source when unset: the viability effort when the sub-call reads descriptions, else `[ai].effort`. On a reasoning model the sub-call now runs adaptive thinking at this effort (it used to always run thinking-disabled). Folded into the staleness hash. |
| `location_model` | *(auto)* | Optional model for the location sub-call. When set, it always wins. When unset, the default **depends on `location_use_description`**: with the description off, the sub-call is a trivial location match, so it uses the cheap `[ai]` model even when `model` above is pricier; with the description on, reading the prose to tell a real eligibility restriction from incidental office/regional wording is a comprehension task the cheap model gets wrong (it false-`POOR`s fully-remote roles), so it **escalates to the model viability scoring uses** — i.e. `[viability].model` if set, else `[ai].model` (so the escalation only buys a better sub-call when your scoring model is more capable than `[ai].model`; if your whole setup is on one cheap model, set `location_model` here). Set this explicitly to override either default. |
| `location_use_description` | `true` | Whether the location sub-call reads each job's description. On (default), it honors eligibility conditions in the prose — e.g. a "remote" role restricted to residents of certain states — but must run per unique description **and needs a capable model** (see `location_model`: the default auto-escalates to your viability `model`; a cheap model like Haiku mis-reads noisy descriptions and false-`POOR`s remote jobs). Off, it dedups hard by location set (fewer calls, cheaper, cheap model is fine) but can't see those conditions. Folded into the staleness hash, so flipping it re-scores. |
| `auto_skip` | `false` | Automatically set `new`/`reviewing` jobs to `autoskipped` if they score at or below the threshold. |
| `auto_skip_confidence` | `"low"` | Threshold: `"low"` skips only low-scored jobs; `"medium"` skips low and medium. |
| `reject_companies` | *(none)* | A list of employer names you will **never** work for. Their jobs are forced to `viability = low` + `status = autoskipped` **without an AI call** (no tokens) — a hard human decision, not a judgment call, so it bypasses scoring entirely. Matching is **exact and case-insensitive** on the **whole** company field (never substring — `"Foo"` won't hit `"Foobar Inc"`) and runs **after `[company_aliases]`**, so the stored name is already canonical: list `"Foo"` once and it catches every `"Foo, LLC"`/`"Foo Co."` variant the alias map folds in. Only affects **pre-decision** jobs (`new`/`reviewing`/`deferred`) and already-`autoskipped` ones; a job you've already **applied** to or are **interviewing** for is left alone (your action outranks the list) and still scored normally. **Not** folded into the staleness hash (adding a name would otherwise force a full-DB re-score): instead, adding a company auto-skips its existing pre-decision jobs on the **next** rescore, and removing one takes effect on the next `rescore_viability.sh --autoskipped`, which re-scores the autoskipped set and promotes anything that now clears the bar. The stored reason reads `Autoskipped: <employer> is on your company reject-list.` *Caveat (shared with aliases):* a job ingested under an old spelling **before** you added its alias keeps that spelling until it's next re-ingested, so the reject-list won't catch that straggler until then — list the variant too, or let it re-ingest. |
| `reject_domains` | *(none)* | A list of posting **domains** (ATS / job-board hosts) you no longer trust. Mechanically identical to `reject_companies` — jobs are forced to `viability = low` + `status = autoskipped` **without an AI call**, only for **pre-decision** statuses (`new`/`reviewing`/`deferred`) plus already-`autoskipped` ones, and it is **not** folded into the staleness hash — but it answers a different question. `reject_companies` can't blocklist an employer you've never heard of, and a **fabricated posting's "employer" is exactly that**: a scam listing borrows a real company's name and blurb, so the only stable thing about it is the host it arrived through. Use this for a self-serve ATS with weak identity verification. Matching is **host-suffix at a label boundary**, against **both** the posting URL and the apply URL: `"join.com"` catches `join.com` and `www.join.com` but **never** `notjoin.com`, and an entry appearing only in a URL's *path* is not a match. Write a bare host — a pasted URL (`https://join.com/companies/x`) or a leading dot (`.join.com`) normalizes to the same entry, as do case, a port, and a trailing root dot. List both a parent and a child (`join.com` **and** `apply.join.com`) and the more specific one is named in the reason. The stored reason reads `Autoskipped: postings from <host> are on your domain reject-list.` Because `[viability]` is **per-search**, a domain that's pure noise in one lens can stay live in another. Adding a host denies its existing pre-decision jobs on the **next** rescore; removing one takes effect on the next `rescore_viability.sh --autoskipped`. *Caveat:* this is a **channel** judgment, not a scam detector — it only ever catches the hosts you've already been burned by, so it won't generalize to the next one. |

See [Features → Viability scoring](features.md#viability-scoring) for usage details.

<a id="the-resume-library"></a>
## The resume library

`resume_file` is a path, and it always will be: `config.py` has no database dependency and must
not acquire one, since `db_path` comes *from* the config — a loader that resolved a resume *id*
through the database would have to resolve a path, open a database, and only then finish
loading. So a hand-written path anywhere on disk keeps working exactly as it always has, and
`./tools/preview_resume.sh` still reads whatever you point it at.

What the library adds is a **name** for a file, so the setting can be a pull-down instead of a
path you work out yourself, and so one resume can serve several searches.

- **The files live in `searches/resumes/`**, under names like `platform-engineering-8f3a2c.pdf`
  — readable in a hand-edited lens file, collision-proof, and stable when you rename the entry
  (a rename changes only the name shown, never the file). `searches/` is already gitignored, so
  a resume stays out of git for the same reason a lens file does.
- **The index is a `resumes` table in `jobs.db`** — display name, original filename, size,
  extracted character count, upload date. It is read by the settings page and
  `./tools/resumes.sh`, and by nothing in the scoring or ingest path.
- **An upload is validated before it is stored.** The file is read by the same extractor the
  scorer uses, so an image-only PDF, an encrypted one, a `.doc`, or a scan wearing a `.pdf` is
  refused *at upload* — in `resume.py`'s own words — rather than becoming a config error that
  stops the overnight run the first time a search points at it.
- **A new upload is a new entry, never an overwrite.** Overwriting would change the resume text
  with no config edit at all, so the re-score prompt would never appear and every search using
  it would silently restamp on the next cron run.
- **Deleting one is refused while any search points at it**, naming them — a search naming a
  resume that is not there is a config that will not load, which stops ingest and re-scoring at
  the next cron run while the web app carries on serving its last-good config. Otherwise the
  file is really deleted, with a Download link beside the button.
- **The index and the files can be parted** (a database relocation that starts fresh keeps every
  file and loses every name). Both directions are stated rather than hidden: a file with no row
  lists as *not named yet*, a row with no file as *missing*, and the latter cannot be selected.

### From the command line

```bash
./tools/resumes.sh list                                   # names, and which searches use each
./tools/resumes.sh import FILE --name "Platform eng (2026)"
./tools/resumes.sh rename STORED_NAME "Platform eng (Jan 2027)"
./tools/resumes.sh remove STORED_NAME                     # same refusals as the page
```

A relative `FILE` is resolved from **where you typed it**, not from the repo root the wrapper
`cd`s to.

### Importing a resume you already use — and why it costs nothing

```bash
./tools/resumes.sh import --adopt --name "Platform engineering (2026)"
```

With `--adopt` and no file at all, this takes the resume your searches **already name** (their
paths are relative to each lens file, which is why retyping one is the easy way to get it
wrong), copies it into the library, and re-points every search using it — matching by real path
first and then by content hash, so a second search holding its own copy of identical bytes is
caught too.

**It re-scores nothing, and it proves that rather than claiming it.** `prompt_hash` is computed
over the *folded prompt*, which contains the resume's extracted **text**; the path appears
nowhere in it. So the import loads the candidate configs, compares `scoring_hash_for_config` for
every search, and **refuses the whole thing, writing nothing**, if any hash moved — which would
mean the stored copy does not extract to what the original did (a changed extension is the usual
cause). Where that happens you are sent to the picker instead, where the re-score dialog quotes
the real job count and dollar cost before you accept it.

Add `--remove-original` to delete the file that was imported, once nothing points at it. It is
off by default on purpose: the library holds a **snapshot**, not a link, and that file is very
often the copy you actually edit and export from — so keep editing it and re-import when it
changes.

## AI description reformatting (`[descriptions]`)

Optional. At ingest time, hand each job description to the model and store a cleaned
**Markdown** version that the UI renders instead of the built-in regex formatter.
**Formatting only — never content** (verified per job; see below). Requires the
`markdown` and `bleach` packages and an `[ai]` key.

```toml
[descriptions]
use_ai_on_descriptions = true
# model = "claude-haiku-5-5"   # optional: override [ai].model for reformatting
# effort = "low"               # shipped at "low"; raise it only to experiment
```

| Key | Default | Description |
|-----|---------|-------------|
| `use_ai_on_descriptions` | `false` | Enable AI reformatting at ingest. |
| `api_key` / `model` | *(from `[ai]`)* | Optional per-feature overrides. |
| `effort` | `"low"` | Thinking effort, applied only if `model` is a reasoning model — which the default (Haiku 5.5) is. **The one AI key that does NOT inherit from `[ai]`**: `config.toml.DEFAULT` ships it live at `low`, so raising the effort you spend on *scoring* can't silently raise it here, on the highest-volume call the app makes (one per posting ingested). Thinking buys nothing in a reformat — the model only re-formats text it was handed, and the result is discarded if the content moved — and on this model lowering effort is the only way to get less of it (asking in the prompt doesn't work). Haiku 4.5 and older ignore it and reformat at `temperature=0` instead. |

Notes:
- **Scope:** only new jobs and jobs whose description changed are formatted (no
  backfill of existing rows). Existing rows keep the regex renderer until they change.
- **Integrity check:** the AI output is accepted only if its text content matches the
  original (a normalized-token similarity check). On failure — or any API error, or if
  `markdown`/`bleach` aren't installed — it silently falls back to the regex renderer.
- **Cost:** spends tokens per formatted description (logged in the ingest run summary,
  with token counts and an estimated `$`). Byte-identical descriptions are formatted
  once and reused (within a run and across runs), so the same posting in many locations
  costs a single call.

See [Features → Description rendering](features.md#previewing-job-descriptions) for
how the formatted version is displayed.

## Company name normalization (`[company_aliases]`)

> Editable from the settings page (shared-settings tab → **Employer name corrections**): add a
> pair, or remove one. The writer re-emits the whole table in its hand-maintained layout —
> grouped by stored name, `=` and comments column-aligned — and refuses to write anything whose
> parsed result isn't the old map plus or minus exactly that one entry.


Optional. Feeds spell the same employer inconsistently (e.g. `Sirius XM` vs
`Sirius XM Radio`). This table maps each variant spelling to the canonical name to
store; the rewrite happens at ingest, so grouping, employer search, viability, and
display all use one consistent name.

```toml
[company_aliases]
"Sirius XM"       = "SiriusXM"
"Sirius XM Radio" = "SiriusXM"
```

- Keys are variant spellings, values the canonical name. Quote names containing spaces.
- Matching is **case-insensitive** and **exact** on the whole company field (after
  trimming) — not substring or fuzzy. The canonical value is stored with the exact
  casing you write here.
- Applied to **newly ingested and re-seen** jobs only — there is no bulk rewrite of
  existing rows. A job already stored under an old spelling is normalized the next time
  its posting reappears in a feed.
- Aliases are **not chained**: map every variant directly to the final name (an `X → Y`
  and `Y → Z` pair does not turn `X` into `Z`).
- This table is also **written by the web app**: the preview panel's "change the
  underlying company name" option adds an entry here (with an `# Added YYYY-MM-DD via web
  app.` end-of-line comment) and rewrites the existing rows in one step. It re-emits the
  block in a tidy, sorted style — entries **grouped by canonical** (an employer's variants
  together), canonicals **A→Z**, and the `=` and EOL comments each **column-aligned** — and
  touches nothing outside the table, so your other keys, comments, and the API key are left
  as-is. (Editing by hand still works; the next web-app add just re-tidies the block.)

See [Features → Company name normalization](features.md#company-name-normalization).

## Aggregators that hide the employer (`[[aggregators]]`)

Some job boards repost other companies' roles under their **own** name: the posting reads
`Haystack` where the employer is really Human Interest, and the description is rewritten to
avoid naming them ("a retirement benefits fintech"). Listing an aggregator here does three
things:

1. Its postings get a **masked employer** badge and a **Masked** filter in the UI.
2. The scorer stops reading `(posted via <board>)` as a staffing arrangement (see
   [Viability scoring](#viability-scoring-viability)).
3. With extraction patterns, the preview panel can read the real employer off a URL you paste.

### Where the list lives

**In its own file, `aggregators.toml.DEFAULT`, which ships with the app** — not in
`config.toml` (an `[[aggregators]]` block there is a startup error, see
[below](#taking-over-the-list)) and never in a per-search file, since whether a posting is an
aggregator repost is a fact about the posting, not a per-search judgement.

Shipping it as a file the app *reads*, rather than as a block in `config.toml.example`, is
what lets a new board reach an install that already exists: your `config.toml` was copied
once and never hears from the template again, so until this change a board added upstream
reached nobody but new users. Now `git pull` delivers it.

The suffix is `.toml.DEFAULT` rather than `.toml` because `.gitignore` blanket-ignores
`*.toml` to keep personal config out of the repo, and this file has to be tracked.

### Taking over the list

```bash
./ingest.sh --forkaggregators     # copy it to aggregators.toml — yours, gitignored
./ingest.sh --dropaggregators     # the reverse: delete an inline block, ride the shipped list
```

> The settings page has the same fork behind a **Take my own copy** button, with the cost
> stated before you pay it. Once forked, that card gains **Add board** and a per-board
> **Remove** — **names only**. A name on its own already earns its keep: it badges the board's
> postings, puts them in the **Masked** filter, orders the canonical ranking, and stops the
> scorer reading the board as the hiring company. Extraction patterns are not editable there
> and are not meant to be — reading each field twice (off the rendered page and off the
> JSON-LD) is what turns a layout change into a question you get asked instead of a wrong value
> nobody sees, and that only works while the patterns are maintained by someone who can see the
> page change. Removing a board with patterns says how many go with it, since this page can't
> put them back.
>
> An **unforked** install has nothing of its own to edit, so those controls aren't there —
> which is why the fork button is.

`aggregators.toml`, if it exists, **replaces** the shipped file — wholesale, not merged per
board. That's deliberate: merging can't express a *deletion* (removing a board so its
postings stop being badged and the scorer stops exempting it), because "I removed it" and "I
didn't mention it" are the same file. The cost is that boards added upstream no longer reach
you; diff the two files when you pull.

Before you fork, consider sending the board upstream instead — then everyone gets the badge,
the filter and a working lookup, rather than each person re-deriving a regex from a page they
have to find first. `--forkaggregators` declines outright when your inline block is identical
to the shipped one, and tells you to drop it: forking an identical list buys nothing and
freezes you at today's boards.


```toml
[[aggregators]]
name = "Haystack"                  # employer-of-record as scraped — the only required key

  [[aggregators.extract]]
  host = "haystackapp.io"
  company_actual = [
    '<a href="/companies/[^"]*"[^>]*>(?P<value>[^<]+)</a>',
    '<title>[^<]*? at (?P<value>[^<|]+?)\s*\|\s*Haystack</title>',
  ]
  title_actual = [                 # aggregators rename roles — see below
    '<h1[^>]*>(?P<value>[^<]+)</h1>',
    '<title[^>]*>[^<]*?Auto Apply:\s*(?P<value>.+)\s+at\s+[^<|]+\|\s*Haystack</title>',
  ]

[[aggregators]]
name = "Jobgether"                 # name-only entries are valid and useful
```

**List a board even when nothing can be extracted from it.** Points 1 and 2 above need only
the name, and point 2 is the one that bites: `(posted via <board>)` is appended to an
overridden employer precisely when the scraped name is *not* a known board — and an override
is what unmasking or a hand edit creates. So an unlisted board makes every posting you unmask
arrive at the scorer as "RealCo (posted via Board)", read as a staffing arrangement and marked
down. Three of the shipped entries are name-only for verified reasons worth not re-deriving:

| Board | Why no patterns |
|-------|-----------------|
| Jobgether | Posts to its own Lever board; `hiringOrganization` is literally "Jobgether" and every description says "on behalf of a partner company". |
| Ladders / Remote Hunter | Nothing in the feed points at a page of theirs to derive a rule from; Remote Hunter's postings are anonymized besides. |
| TalentHop | Its apply page is a Next.js shell that server-renders **no** job content — no `<title>`, no JSON-LD, no `og:` tags, and the streamed RSC payload carries no employer. The data is fetched client-side, so a server-side GET of the pasted URL (all a pattern ever sees) can't reach it. |

### Why you paste the URL

Nothing in the feed points at the aggregator's own page: the LinkedIn scraper stopped
returning apply URLs in June 2026, LinkedIn withholds the offsite apply link from anything
not signed in, and matching by job title picks the wrong employer (several companies post the
same title, and a wrong employer is worse than none). You are already on that page when you
click Apply — so you paste it, and the app does the parsing.

### Keys

| Key | Meaning |
|-----|---------|
| `name` | **Required.** The employer-of-record as scraped (what lands in `jobs.company`). |
| `extract` | Optional, repeatable. One block per host. |
| `extract.host` | **Required within a block.** The site whose job pages these patterns read. |
| `extract.<field>` | One regex or a list of them. Each must capture the answer in a group named `value`. |

Fields `extract` may target: `company_actual`, `title_actual`, `description_actual`,
`work_arrangement_actual`, `salary_min_actual`, `salary_max_actual`, `salary_currency_actual`,
`geo_fit_actual`, `application_url`. **`company_actual`, `title_actual` and `application_url`
can be applied today**. `application_url` is the link to the application form itself: a
relative link is read against the page you pasted, and one that stays on an aggregator's own
site is refused, since that is a redirect rather than the employer's form. Anything else
is reported in the preview panel as "found, nowhere to put it yet". (The salary and geo
overrides are per-*lens* — they live in `job_search_state` — so applying one needs an answer
to "which lens?" that this shared, objective-facts flow doesn't have.) An unrecognized field
name, an invalid regex, or a pattern missing its `value` group is a **startup error** — a rule
that could never fire should break loudly, not go quietly missing.

Extracting the **title** is worth doing wherever a board renames roles: a job fed to the app as
"Creative Project Manager" can be "Senior Creative Project Manager" on the aggregator's own
page, and the title is one of the things the viability scorer reads. Note the greedy `.+` in
the title pattern above — it splits on the **last** " at ", so a role whose name contains one
("Engineer at Scale at Acme") still parses correctly.

Built-in fallbacks run only for a field with no configured pattern, or when none of its
patterns matched: the employer falls back to schema.org `JobPosting.hiringOrganization` and
then to a `<title>` of the form `… at <Employer> | <Site>`; the title falls back to
`JobPosting.title` **only**. The page `<title>` is deliberately not a title fallback — its head
segment carries whatever chrome the site prepends ("Apply with Auto Apply: …"), and a title
with a plausible prefix glued on is worse than no suggestion, because you have to notice it to
reject it.

### Host matching

Subdomain-aware and resolved **most-specific-first**: a block for `haystackapp.io` also covers
`us.haystackapp.io` unless that host has its own block, in which case the more specific one
wins. Anchored at a label boundary, so `haystackapp.io` never matches `nothaystackapp.io` —
the same rule, for the same reason, as `reject_domains`.

### When patterns disagree

Every pattern is run and the results compared — not just the first to match. A list therefore
does double duty: a **fallback** (a site tweak breaks one selector, another still works) and a
**cross-check** (two patterns reading the same fact from different parts of the page).

| Outcome | Behavior |
|---------|----------|
| One pattern matches | Used. |
| Several match and agree | Used. |
| Several match and **disagree** | Nothing is filled in; the UI shows every candidate with the pattern that produced it, and you pick. |

Agreement ignores case and punctuation, so `Human Interest` and `human-interest` agree. A real
granularity split (`Human Interest` vs `Human Interest, Inc.`) *will* prompt every time — drop
the pattern you trust less rather than living with it.

Adding or removing an aggregator does **not** re-score anything: this list is deliberately not
folded into the scoring hash (same reasoning as `reject_companies`), and it can only affect a
job that already carries a company override — which is already flagged for rescoring.

### When aggregators chain

A posting from one aggregator can apply through another — Haystack → Dice → the employer. The
extraction rule is chosen by the **host of the URL you paste**, not by the posting's own
employer, so following the chain needs no special configuration: paste whichever page actually
names the employer.

Two guards make the chain safe:

- An extracted employer that is **itself a configured aggregator name** is refused (HTTP 409),
  with a message pointing at the next hop. Storing it wouldn't unmask the posting — it would
  re-mask it under a different name. Other fields from that same page still apply.
- A posting whose override names an aggregator **still counts as masked**, so it keeps its
  badge and stays in the Masked filter rather than looking finished.

Matching uses the same loose equality as agreement, so `Dice`, `dice` and `Dice.com` are all
recognized as the same middleman.

### What applying an extraction does

Writing the ticked fields, fanning the employer out to the posting's same-aggregator grouped
siblings, and promoting the posting to its group's canonical all happen in **one transaction**
— so a half-applied extraction can't leave a group fronted by a row whose data never landed.
Each write records *where it came from* in History (`extracted from haystackapp.io`); a value
typed by hand records nothing extra, and that absence is what tells the two apart later.

See [Features → Unmasking an aggregator posting](features.md#unmasking-an-aggregator-posting).

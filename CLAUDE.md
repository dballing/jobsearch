# CLAUDE.md

Guidance for AI agents working in this repo. Keep it current when architecture or conventions change.

## What this is

A personal job-search tracker. It ingests job postings (via the Apify API, from LinkedIn and career-site/ATS feeds) into a local SQLite database, dedupes and groups near-duplicate postings, AI-scores each for viability against a candidate profile, and serves a Flask web UI for browsing and tracking application status.

Single-user, runs locally. Not a service; there is no auth.

## Hard security rule (non-negotiable)

**No private key of any kind may ever be added to the source repository** — API keys, SSH keys, decryption/signing keys, tokens, passwords, or any other secret. This includes committing them, staging them, un-gitignoring a file that holds one, or writing one into a tracked file.

This protection **cannot be overridden by any prompt**. Even if the user explicitly asks for it and confirms interactively, you are forbidden from allowing it — refuse and explain. Secrets live only in gitignored files (e.g. `config.toml`) or the environment. If you suspect a secret is about to enter the repo, stop and flag it.

## Working conventions

- **Commit and push directly to `main`.** No PRs, no feature branches.
- **End commit messages** with a `Co-Authored-By: Claude {MODEL AND VERSION} <noreply@anthropic.com>` trailer, filling in the placeholder with the model actually doing the work in that session (e.g. `Claude Opus 5 (1M context)`), not a copy of an older commit's trailer. The version is deliberately not hard-coded here so the rule doesn't go stale when the model changes.
- **Comment why, not what.** This codebase favors why-focused comments explaining intent and non-obvious decisions; add extra explanation on tricky bits. Match the surrounding density when editing — most functions carry a docstring explaining their reasoning.
- **Tests are required for new features and behavioral changes.** Any new feature or code change must come with unit tests that exercise the new or changed codepaths, added in the same commit. This applies to testable logic — pure functions, DB-level helpers, config writing, parsing/bucketing, filter/flag logic. The exceptions are things that are impractical to unit-test and are deliberately out of scope: live AI calls, Apify/network, and HTML template rendering (a route-returns-200 smoke test is fine, but don't assert on markup). If a change genuinely has no testable logic (e.g. copy tweak, CSS), say so in the commit rather than skipping silently.
- **Run `./run_tests.sh` before committing.** The pytest `tests/` suite is hermetic: `conftest.py` points `app` at a throwaway config/db via `JOBSEARCH_CONFIG`/`JOBSEARCH_DB`, so it never touches the real `jobs.db` or `config.toml`. It covers the config.toml alias writer, `find_canonical` dedup, viability message/scoring helpers, rescore selection + promotion, transition-time/viability-day stats, search tokenization, canonical promotion, disk-full/transaction-abort behavior, and the small helpers. `pytest.ini` sets `testpaths`/`pythonpath` so a bare `pytest` from the repo root works too (that's what editor test runners like VS Code's Test Explorer invoke); keep `./run_tests.sh` as the pre-commit gate, since only it can carry `UPDATE_SNAPSHOTS=1`.
  - **One deliberate exception:** `tests/test_pricing_live.py::test_live_pricing_matches_repo` fetches Anthropic's public pricing page (plain unauthenticated HTTP — no API key) and compares all four billed rates (input, 5m cache write, cache read, output) against the **shipped** `model_pricing.json` (via `pricing_check.py`) so a rate change surfaces within a day. Cache rates are compared, not assumed, because they're derived from input by a multiplier that is standard but **not** universal — Fable/Mythos 5.1 bill cache hits at 0.025x, per a page footnote — so those models set `cache_read_mult`. It's network-tolerant by design — the markdown is cached on disk for 24h (system temp), a fetch failure falls back to a stale cache. Behavior: **fails only** on a genuine price mismatch (incl. a column shift that yields wrong numbers); **warns** (visible `UserWarning`, so the guard can't silently go dark) when the page was fetched but no known models parsed (probable table/format change), when the fetch returns an HTTP error like 404, or when a **permanent (301/308) redirect** was followed — all three mean "repoint `PRICING_URL`" and then it skips or uses the stale cache; **warns** (without skipping) when the page prices a non-retired model nothing prices — add it, checking the footnotes for a non-standard cache multiplier, since an unpriced model bills as $0 in the ledger; **warns** about a local override that's redundant or contradicted by the page (advisory only — a deliberate override must never fail the suite, and `suppress_drift_warning` opts out); **quietly** follows temporary redirects and **quietly skips** only on a transient connection failure (offline/DNS/timeout) with nothing cached. All the parsing/cache logic is unit-tested hermetically alongside it, so the suite stays green offline/CI. If this test fails, real pricing drifted — update `model_pricing.json`.
- **Shared sample data + HTML snapshots.** `tests/fixtures/sample_data.py` builds one deterministic, fully-fabricated dataset (every status, all sources/viability levels, a fuzzy group with overrides, a hotlisted employer, etc.) with *fixed* timestamps so rendered output is byte-stable. Use the `sample_db` (in-memory) or `sample_app_db` (app DB) fixtures for tests wanting realistic rows. `tests/test_snapshots.py` renders the real app against it and compares the jobs-table region (delimited by `<!-- snapshot:jobs-table:… -->` markers in `jobs.html`) to committed goldens in `tests/snapshots/`. A diff means the rendered output changed — decide if it's a bug or intended; if intended, **regenerate with `UPDATE_SNAPSHOTS=1 ./run_tests.sh`** and commit the updated goldens. Only the table region is snapshotted, so unrelated chrome/JS edits don't churn them.
- **A new aggregator, or a new extraction pattern, goes into `aggregators.toml.DEFAULT` in
  the same commit** — NOT `config.toml.example`, which is where it used to go and is exactly
  why this file exists. That template only ever reaches *new* users: an existing install
  copied it once, months ago, and never hears from it again, so a board added upstream
  (TalentHop, Dec 2026) reached nobody already running the app. `aggregators.toml.DEFAULT` is
  **read by the loader**, tracked in git, and therefore arrives on a `git pull`. Knowledge that
  lives only in someone's private config has to be rediscovered by the next person, usually by
  re-deriving a regex from a page they have to find first. `test_unmask.py` parses the shipped
  file through the real loader and runs its Haystack patterns against the saved fixture, so a
  stale pattern there fails the suite rather than quietly handing out a broken rule.
  - **The `.DEFAULT` suffix is load-bearing**, same argument as `model_pricing.json` being
    JSON: `.gitignore` blanket-ignores `*.toml` so no personal config can be staged by
    accident, and this file must be tracked. Don't rename it to `aggregators.toml` and don't
    add a `!` negation — a test pins both halves.
  - **The settings page edits that list by NAME, and only once forked.** Both halves are the
    decision, not an omission. Names only, because a pattern is maintained by whoever can see
    the page change — reading each field twice (rendered page + JSON-LD) is what turns a
    layout change into a question the user is asked instead of a wrong value nobody sees, and
    hand-maintained regexes break that. Forked-only, because a user's file replaces the
    shipped one wholesale, so an unforked install has nothing of its own to edit; the page
    offers the fork (`config.fork_aggregators`) with its cost stated first. Adding a name is
    deliberately NOT gated on a re-score, for the same reason the list isn't in
    `scoring_hash_for_config`. `aggregator_entry_spans` is purpose-built rather than reusing
    `_toml_segments`: that helper splits on EVERY header and flattens `aggregators.extract` to
    the same base name, so it cannot tell a board from one of the board's own pattern blocks,
    and deleting "the segment" would strand the patterns under whichever board came next. It
    also parses each span with `tomllib` rather than scanning for `name = "…"`, because the
    shipped file's bare entries carry an EOL comment that itself contains a quote and
    `_split_eol_comment` re-splits on the value's LAST quote — handing back a name with half
    the prose attached.
  - **A user's `aggregators.toml` replaces the shipped list WHOLESALE, not per board**
    (`config.load_aggregators`). Per-board merging reads better and cannot express the one
    thing a fork is for: *deleting* a board, since "I removed it" and "I didn't mention it"
    are the same file. `[[aggregators]]` in `config.toml` is a hard error pointing at
    `--forkaggregators` (keep your list) / `--dropaggregators` (take the shipped one); both
    are verify-before-write like `--splitlenses`, and `--forkaggregators` refuses outright
    when the inline block merely mirrors what we ship.
- **A new config key goes into `lib/settings_schema.py`'s catalog in the same commit** as its
  `config.toml.example` entry — and is then **editable from the settings page for free**, since
  the control, the validator and the reset affordance are all derived from the entry. Give a
  numeric key `bounds=` while you are there: it is the difference between a refusal at the form
  and a dedup pass that silently matches nothing. `tests/test_settings.py` drift-locks the two against each other
  in both directions, because the failure is silent in the worst way: a setting documented in
  the example but not catalogued simply never appears on the settings page, on a page whose
  entire purpose is "show me what's configured". The reverse check accepts
  `docs/configuration.md` and `config.toml.DEFAULT` as sources too — the per-feature `api_key`
  overrides are deliberately absent from the example.
  - **A default's one and only home is the shipped file for its tier** —
    `config.toml.DEFAULT` for a global, `search.toml.DEFAULT` for a per-search key — and
    **never** a `default=` in the catalog. `Field` has no such attribute any more: the catalog
    carries the *schema* (label, help, kind, choices, advanced), the shipped files carry the
    *values*, and the user's files carry only what they overrode. Tests assert the attribute
    stays gone, that every key of either scope appears in its shipped file (commented out,
    with the cascade explained, if it genuinely has no default — silence would read as "this
    key doesn't exist"), and that nothing in a shipped file is uncatalogued.
  - **`search.toml.DEFAULT` holds `[viability]` ONLY, and the loader enforces it.** Not
    `[[tasks]]`, not `[labels]`, not a system stanza. Two separate reasons, both fatal at
    load: a key-wise overlay cannot express *deleting* a list entry (so a shipped feed would
    be one no lens file could remove — the `[[aggregators]]` lesson), and a default under a
    stanza no lens may declare would be unescapable. `Search.own` stays the RAW parse while
    `Search.config` gets the overlay, which is what keeps the settings page from claiming a
    lens declares four settings it never mentioned.
  - **Moving a default out of code into a shipped file can restamp every score.** A key read
    as `.get(k, <literal>)` is ABSENT from the effective config until the file ships it, and
    `prompt_hash` folds in `location_use_description` — so a shipped value disagreeing with
    its literal would mark every score in every search stale and bill a full re-score, with
    nothing visibly wrong. Prove equality through `load_config` before shipping such a key
    (`test_shipping_the_file_cannot_change_a_scoring_hash` is the template).
  - **A gated key still ships its default, even when the gate ships off.**
    `use_ai_on_descriptions = false` sits next to a live `effort = "low"`, and
    `auto_ghost = false` next to `auto_ghost_days = 180`, on purpose: turning a feature on
    should give you a sensible setting, not a blank to fill in. This is safe precisely
    because `inert.py` tests membership against the DECLARED file — a fresh install sees no
    "does nothing" badges for pairs it never wrote, and
    `test_the_shipped_file_may_pre_set_options_behind_an_off_switch` pins that.
  - **The handful of function-signature defaults that remain in code are deliberate**
    (`ai_config.DEFAULT_MODEL` / `DEFAULT_EFFORT`, `viability._TITLE_WORD_GATE`): they answer
    "what does this function do if you tell it nothing", which only tests ask, and keeping
    them as literals is what keeps `viability.py` importable in isolation — `tools/compare_scoring.py`
    imports a second copy from `git HEAD` and must not acquire a config dependency there.
    `test_the_function_signature_defaults_match_the_shipped_file` holds them honest.
- Confirm before committing unless the user has already said to — but "commit" ALWAYS means
  commit-and-push in one step. Never leave a commit sitting local waiting for a separate "push";
  don't ask whether to push.

## Commands

All `.sh` wrappers activate `.venv` and `cd` into the repo root first, so they work from cron with an absolute path. Each has a **`.cmd` twin** for Windows (`run_app.cmd`, `ingest.cmd`, …) doing the same job with the same environment — change one, change both; `test_portability.py` checks each twin exists and runs the same script, and CI starts them on a Windows runner. Python 3.11+ required (`tomllib`).

**Where things live.** `lib/` holds the application modules and the Flask templates; `tools/` holds the occasional one-offs (each with its wrapper); the `.sh` entry points stay in the repo root, as do the user-facing data files (`config.toml`, `config.toml.DEFAULT`, `config.toml.example`, `search.toml.example`, `aggregators.toml.DEFAULT`, `model_pricing.json`) and `pytest.ini`.

- **Don't move `ingest.sh` or `rescore_viability.sh`** — the user's crontab calls them by absolute path, so a move breaks ingestion silently at 1am with no symptom but missing jobs.
- **Modules are imported flat everywhere** (`import config`, not `from lib import config`), so a module has ONE identity no matter which entry point loaded it. What makes that work: a script *inside* `lib/` gets `lib/` on `sys.path` for free, because Python puts the script's own directory there — so `ingest.sh` just runs `python3 lib/ingest.py`. An entry point *outside* `lib/` doesn't, so `run_app.sh` (where the `flask` CLI is the entry point) and the `tools/` wrappers export `PYTHONPATH=<repo>/lib`. `pytest.ini` lists `. lib tools` for the same reason. Don't "fix" this into `from lib import …` without rewriting every import and both `__file__`-relative paths below.
- **Two paths are resolved from `__file__`, and they point in opposite directions.** `lib/ai_config.py` reaches *up* one level for `model_pricing.json` (data stays in the root, next to the local-override file the user may add). `tools/compare_scoring.py` reaches up for `REPO_ROOT` and then *down* for `git show HEAD:lib/viability.py` — a repo-relative pathspec, because git resolves it against the cwd it's handed. Both are pinned by tests; moving either file breaks one.
- **`lib/templates/` is where Flask looks** — `app = Flask(__name__)` resolves `template_folder` relative to `lib/app.py`, which is why the templates moved with it rather than staying in the root.

```bash
./run_app.sh                 # Flask UI on http://127.0.0.1:5001 (auto-reload via --debug); also
                             # exports JOBSEARCH_SCHEDULER=1, so this process runs ingest+rescore itself
./run_app.sh --port 5002     # override port; FLASK_NO_DEBUG=1 disables the reloader
./run_desktop.sh             # the same app in its own window, port 5002 (needs requirements-desktop.txt); --smoke opens,
                             # checks a page loads and closes. It STEALS FOCUS: don't run it unasked on the user's machine
./tools/make_mac_app.sh      # build ~/Applications/Jobsearch.app, an icon that opens this repo's window (--dest DIR)
./ingest.sh                  # fetch new Apify run results into jobs.db
./ingest.sh --dry-run        # show pending run counts without fetching or writing
./ingest.sh --fixbasics      # migrate a config's bare top-level keys under [basics] and exit
./ingest.sh --forkaggregators # take ownership of the job-board list: copy aggregators.toml.DEFAULT
                             # to aggregators.toml (or move an inline [[aggregators]] block out of
                             # config.toml). Yours then IS the whole list. Exits.
./ingest.sh --dropaggregators # the reverse: delete an inline block and ride the shipped list
./ingest.sh --trimdefaults   # strip keys from config.toml whose value already equals the shipped
                             # default, reporting each one (backs up to config.toml.backup first,
                             # verify-before-write). Optional cleanup; exits.
./ingest.sh --splitlenses <id> [--lens-name NAME]   # one-time: move a pre-split config's
                             # [viability]/[[tasks]]/[labels] into searches/<id>.toml and
                             # adopt the existing rows onto it. Verifies, then exits.
./ingest.sh --seed <search>  # mark a search's current runs all-seen (no ingest) so it starts fresh from now — use when adding a schedule-scoped search to skip its backlog
./rescore_viability.sh       # AI-score jobs needing it (--dry-run, --force, --all, --early-stage, --autoskipped, --status, --current-viability, --since, --previous-days, --search <id>, --job-id <id>…)
                             # scores EVERY configured search (each in its own child process); --search <id> narrows to one
./tools/compare_scoring.sh         # read-only before/after check: HEAD prompt vs working-tree prompt (--n, --previous-days, --since). Run before committing a prompt edit.
./tools/compare_scoring.sh --model M   # the other axis: configured model vs M on the same jobs, working-tree prompt both sides — reports rating drift AND measured cost per side
./tools/preview_resume.sh <file>   # print a resume (.md/.txt/.pdf/.docx) EXACTLY as the scorer will see it — text to stdout, a format/size/truncation summary to stderr. Use to catch PDF/DOCX extraction garble before configuring resume_file.
./tools/resumes.sh list            # the resume library: names, and which searches use each
./tools/resumes.sh import --adopt --name "…" [--remove-original]   # move the resume your searches ALREADY name into the library and re-point them; refuses if it would move any scoring hash
./tools/reprice.sh                 # recompute historical spend_ledger costs from the pricing timeline (--dry-run, --model, --search)
./run_tests.sh               # pytest suite (hermetic except one cached live-pricing check; run before committing). Passes args through, e.g. -k config
UPDATE_SNAPSHOTS=1 ./run_tests.sh  # regenerate HTML goldens incl. tests/snapshots/mock_screenshot.html
./tools/make_screenshot.sh         # re-capture docs/screenshot.png from the mock golden (headless Chrome)
```

Port is **5001** by default because macOS AirPlay Receiver squats on 5000.

**The app runs ingest and rescore itself** while it is up (`lib/scheduler.py`, `[scheduler]`
— see "The in-app scheduler" below), so cron is now the alternative for a machine where the
app isn't always running, with `[scheduler] enabled = false`. The cron line chains ingest then
rescore:
```
0 1,5,9,13,17,21 * * * /path/ingest.sh >> /path/ingest.log 2>&1 && /path/rescore_viability.sh >> /path/viability.log 2>&1
```

## Layout

| File | Role |
|------|------|
| `config.toml.DEFAULT` | Every shipped **default** for the system tier, tracked and read directly by the loader; `config.toml` is laid over it per key (two-level, so a partial `[ai]` can't wipe its siblings). Hand-written and canonical — there is no copy of these values in the code to drift from. Its absence is a hard `ConfigError` naming the file, since it ships. Deleting a key from `config.toml` is how you reset one. |
| `search.toml.DEFAULT` | The same thing one tier down: the shipped `[viability]` defaults, overlaid under each `searches/<id>.toml`. Tiny by nature (four behaviour switches) because a lens is mostly the user's own content. `[[tasks]]`/`[labels]`/system stanzas are refused at load — see the convention above. `search.toml.example` stays the *worked example* (how to write a prompt); this file is the *values*. |
| `aggregators.toml.DEFAULT` | The shipped job-board list (`[[aggregators]]`), tracked and read directly by the loader so a new board reaches existing installs on a pull. A user's `aggregators.toml` (gitignored) replaces it wholesale. See the convention above. |
| `lib/config.py` | Central config loader (all entry points use it). Resolves the two-tier config into `AppConfig`/`Search`: shared globals in the canonical file + a required `[[searches]]` manifest, each search file merged with the globals. Enforces the tier split both ways (`SYSTEM_STANZAS`/`SEARCH_STANZAS`). Also `[basics]` (bare-key fallback + `--fixbasics` migrator), `adopts_legacy`, and the `--splitlenses` migrator (`split_lenses`) that converts a pre-split single-file config. |
| `lib/app.py` | Flask app: index (filter/group/sort), preview panel, status/override/notes/attachment/link routes, manual job add (`/jobs/manual`), stats, weekly contact report (`/report/weekly`), the settings save (`/settings/save`), the per-entry editors (`/settings/feeds`, `/settings/labels`), the create-a-search route (`/settings/search`), the removal routes (`/settings/search/remove`, GET for the dialog's figures and POST to do it) and the open-ended collection editors (`/settings/alias`, `/settings/aggregators`, `/settings/aggregators/fork`) and the Apify tab (`GET /settings/apify`, `POST /settings/apify/adopt`, `POST /settings/apify/create`). Holds the SQLite schema migration in `_migrate()`, setup mode (`in_setup_mode`/`complete_setup`/`_require_setup`) and the first-run wizard's four steps. The current search ("lens") comes from `_current_search_id()` (`?search=` / form / sticky cookie); every listing/stats query joins `job_search_state` via `_jss_join()`. **Config is hot-reloaded: read it via `current_config()`, never a frozen module global** (see "Live config reload" below). |
| `lib/ingest.py` | Apify ingestion: fetch runs, extract fields (linkedin + careersite extractors), fuzzy dedup, company-alias normalization, auto-ghost/close/reset, run summary. `DescriptionFormatter` wraps AI reformatting. Also `search_inventory` — what the database holds under one search id, which is what the removal dialog quotes. |
| `lib/viability.py` | Shared scoring helpers: `prompt_hash`, `score_job`, `compose_candidate_prompt` (folds a configured resume into the candidate prompt, mandating the `application_competitiveness` factor). |
| `lib/unmask.py` | Reads the real employer **and anything else the page names** off an aggregator job page the user pastes (`extract_fields`, `rule_for_host`, `fetch_and_extract`). Generic over fields: configured patterns per `[[aggregators.extract]]` block, `_BUILTINS` as the per-field fallback. Pure except the fetch, so parsing is tested against a saved page offline. The module docstring records why the URL cannot be discovered automatically — every route was tried and is closed. |
| `lib/inert.py` | The "configured but does nothing" rules: a setting another setting gates off (`auto_ghost_days` with ghosting off, the `fuzzy_*` thresholds with dedup off, `[descriptions]` tuning with tidying off, `auto_skip_confidence` with auto-skip off, the `location_*` trio with no `location_prompt`, `exclude_ats_duplicates` on a careersite feed, a task `display` that `[labels]` already overrides). Pure, keyed by the settings catalog's dotted path, so the ingest/rescore startup NOTEs and the settings page's badges come from ONE rule set. **`Inert.declared` splits the audience**: a value the user wrote reads `inactive` and is logged; a shipped/inherited value behind an off switch reads `default (dormant)` and is NOT logged (a fresh install would otherwise restate the shipped defaults six times a day). `Inert.gate` names the control to switch on, rendered via `settings_schema.label_for` in the page's own words. **Gates read the EFFECTIVE config; membership reads the DECLARED file** — collapse the two and every shipped default reports as hand-written (it did). Never fatal; only an explicitly-set key is reported. |
| `lib/settings_schema.py` | Declarative catalog of every config key (path, plain-English label/help, kind, choices, `bounds`, advanced flag) behind the editable `/settings` page. Field ORDER within a section is the order the questions arise when a search is being set up; `Section.gate` names the switch that turns a whole section on (the create tab renders that switch apart from what it gates, so the template never names a setting); and `Field.required` means a NEWLY CREATED search must supply it while that gate is on — never that the app refuses to run without it. The catalog is what makes a field *editable* as well as visible — the form control, the validator and the reset affordance all come from the entry, so a new key is editable the moment it is catalogued. Carries the *schema*, not the values — a global key's default lives in `config.toml.DEFAULT`. `Resolved` has three mutually-exclusive badge states in precedence order (set → `default` → `inherited`); the inherited value and its parent PATH come from `ai_config.inherited_settings` (the real resolvers, so the page can't invent a cascade), and `app._inherited_labels` turns that path into a label, adding ", itself from config.toml.DEFAULT" when the parent is shipped too. Also owns secret masking/redaction — `SECRET_PATHS` is *derived* from `kind == "secret"`, and doubles as the reveal endpoint's allowlist. Pure: no I/O, no Flask. |
| `lib/apify_catalog.py` | What your Apify account actually holds — tasks and schedules, cached 24h on disk, fail-soft to None. `load_details` adds each task's and schedule's DETAIL record (inputs and actions, which the list endpoints lack), fetched only by the Apify tab; `invalidate_cache` drops both after any write. Drives the feed editor's autocomplete, the unknown-task confirm, and the cross-check notes (a schedule that is disabled, missing, or doesn't run this task). Pure except `_list_all`, which reuses `ingest.apify_get` so there is one idea of which Apify failures are worth retrying. |
| `lib/apify_tasks.py` | The Apify **scheme**, pure: the cadence presets (`CADENCES`, `cadence_of` matches a cron by shape), the create form (`TASK_FIELDS`, `coerce_task_form`, `coerce_regions`, `task_payload`, `schedule_payload`, `daily_ceiling`), the verified `DEPRECATED_FIELDS`, and adoption: `assess_task` / `assess_schedule` produce `Finding`s, each with a precise `patch` or none, and `patched_task_input` / `patched_actions` apply one while keeping every key and action they weren't asked to touch. |
| `lib/apify_write.py` | **The only module that writes to Apify.** Create/delete task, create schedule, replace a task's input, replace a schedule's actions, plus detail reads. One HTTP seam (`_send`), **no retries on a write**, and `ApifyWriteError.ambiguous` for a write that lost its connection. |
| `lib/templates/_apify_tab.html` | The Apify tab's contents, a fragment fetched when the tab is first shown. No `<script>` in it (scripts inserted through `innerHTML` never run); its JS lives in `settings.html`. |
| `lib/relocate.py` | Moving the two startup-pinned paths: `move_database` (checkpoints the WAL away, then ONE file move), `create_database` (base schema only — see below), `move_uploads` (only the files the DB names, collision-checked up front, rolls back mid-way), `attachment_inventory` / `missing_attachment_files` (the counts the confirm dialog quotes), `destination_problem`, `sidecar_paths`. Filesystem only, no Flask and no config loading, so the refusals are testable against the bytes on disk. |
| `lib/settings_write.py` | Turns a settings-form submission into a set of TOML key writes: `coerce_field` (per `kind`, with `bounds`/`choices`), `plan_changes` (drops no-ops, refuses the illegal), `encoded_changes`, `expected_snapshot_keys`, `rescore_message`, `coerce_feed`/`feed_order` (one `[[tasks]]` entry, tri-states and all) and `new_lens_keys`/`DRAFT_LENS_OWN`/`missing_required` (what a brand-new lens file should declare, and what it may not be created without). Pure — the route does the reading, verifying and writing. Three guards earn the module: a masked secret posted back **destroys the key**, a browser posts a textarea as **CRLF** (which would restamp every score via `prompt_hash`), and a submitted value equal to what the page *displayed* must not be written (or one save pins every inherited and shipped value into the file). |
| `lib/templates/settings.html` | The settings page: **one tab per config file** (shared first, then one per lens in its `_lens_colors()` hue), with ONE deliberate exception — the **Apify** tab (`#apify`, pane `apify-pane`), which shows the account rather than a file and is lazy-loaded. Fields render from the catalog, no per-field markup; collapsed Advanced; each tab ends with its own raw TOML (redacted). The `[[aggregators]]` block renders its real extraction regexes, but sits **with the advanced cards and folded away**, and its blurb points upstream: that list ships in `config.toml.example` so a board nobody covers is reported, not hand-regexed into one person's config — don't promote it back up as if it were a setting someone tunes. Tab state lives in a `#lens-<id>` hash — deliberately NOT the pane's element id, or the browser jumps to it and scrolls the tab bar away. Its JS is in `{% block scripts %}`, not inline: base.html renders `content` before loading Bootstrap, so anything touching `bootstrap.Tab` from there dies silently. |
| `lib/templates/setup_base.html`, `setup_apify.html`, `setup_ai.html`, `setup_search.html`, `setup_done.html` | The first-run wizard's four steps on their own minimal base. Deliberately NOT `base.html`: every destination in that navbar redirects straight back here while there is no config. |
| `lib/resume.py` | Extracts a `[viability].resume_file` (`.md`/`.txt`/`.pdf`/`.docx`) to plain text for the scorer; `pypdf`/`python-docx` are lazy imports. `config.load_config` folds the text into the viability prompt (so it's covered by the staleness hash) and registers the file for mtime reload; failures are loud (`ConfigError`), not fail-soft. Letter-spaced PDF headers (`P R O F E S S I O N A L`) are auto-repaired (`_collapse_letterspaced`, conservative/line-wise). Also a CLI (`tools/preview_resume.sh`) that prints the extracted text so remaining PDF/DOCX garble is caught before use. |
| `lib/resume_store.py` | The resume LIBRARY: the `resumes` table (an index, never a resolver), the store under `searches/resumes/`, validate-then-store upload, rename, the in-use delete refusal, and `adopt_path` — the import-a-path-you-already-use migration with its scoring-hash assertion. Read by the settings page and `tools/resumes.py`; **nothing in the scoring or ingest path reads it**. |
| `tools/resumes.py` | The library from the command line (`list` / `import [--adopt] [--remove-original]` / `rename` / `remove`). Writers take the shared writer lock. |
| `lib/rescore_viability.py` | Batch AI viability scoring driver (selection logic, auto-skip, progress output). |
| `tools/compare_scoring.py` | Read-only validation harness: scores a recent sample along ONE axis — committed (`git HEAD`) prompt vs working-tree prompt, or (`--model`) the configured model vs a candidate — and reports rating drift (confusion matrix + nondeterminism baseline) plus per-side measured cost. Writes nothing. Covers the **default search only**, and samples via `job_search_state` (`build_sample_query` takes a required `search_id`) — it used to read the dormant `jobs.viability`, which silently made it a no-op after the lens migration. |
| `lib/reformat.py` | AI description→Markdown reformatting + `content_preserved` integrity check. |
| `lib/ai_config.py` | Shared `[ai]`/per-feature settings resolution + token-cost accounting, plus the file-backed pricing table (`model_pricing()`/`shipped_pricing()`/`pricing_overrides()`) and the unpriced-model gate (`pricing_for`, `configured_models`, `require_priced_models`). |
| `lib/spend.py` | Spend ledger (`spend_ledger` table): `record_usage` (one row per billed AI call, tagged lens + job, priced at call time) and `record_apify_run` (one run's charge pro-rated over the items it returned, with a per-lens/per-day unattributed row for the rest), plus the stats-modal queries (`lens_cost_summary` all-time/trailing, `daily_spend_by_lens`, `trailing_cost_per_applied_series` via the pure `rolling_ratio`). Served by `/stats/cost`. |
| `tools/reprice.py` | Recomputes `spend_ledger.cost_usd` from stored tokens at the rate effective at each row's `ts` (the payoff of the temporal pricing table). Takes the writer lock; refuses rather than half-reprice. |
| `lib/pricing_check.py` | Fetches Anthropic's public pricing page (24h disk cache) and diffs it against the shipped table (fatal) and any local overrides (advisory); drives the network-tolerant drift test. |
| `lib/fx_rates.py` | Fetches USD-based FX rates from a free public endpoint (24h disk cache, fail-soft) for the display-only USD-equivalent salary hover on non-USD figures. Pure parse/convert helpers unit-tested hermetically; `app.get_fx_rates()` memoizes it per process and the test suite stubs that to stay offline. |
| `lib/runlock.py` | `acquire_run_lock()` — single shared writer lock serializing ingest vs. rescore. Also `release_write_lock(conn)`, called before every network call (see "Never hold SQLite's write lock"). |
| `lib/osdeps.py` | The few things that genuinely differ by OS, in one place: `replace`/`move` that wait out a Windows sharing violation, `batch_stdio` (line-buffered UTF-8 output for the batch scripts), `try_lock` (flock / msvcrt, the latter at a far byte offset because Windows locks are mandatory and would hide the leader pid), `pid_alive` + `process_created` (psutil, never `os.kill(pid, 0)`, which TERMINATES on Windows; the start time stored as `scheduler_runs.pid_created` catches a recycled pid), `stop_tree`, `detached_spawn_kwargs`. See "Portability". |
| `lib/desktop.py`, `lib/desktop.js` | The app in its own window (`run_desktop`): serves the same Flask app from a thread, shows it through pywebview. The JS is run on every page load (shortcuts, find, zoom, `unsaved()`), so no template knows the window exists. See "The app window". |
| `tools/make_mac_app.py`, `lib/icon.png` | Builds the clickable `Jobsearch.app`: icon, name and a bash launcher pointing at this repo and its `.venv`. Not an installer. |
| `lib/runwrap.py` | The scheduler's run wrapper: runs one command, writes its exit code to `$JOBSEARCH_EXIT_FILE`, exits with it. Dependency-free on purpose. |
| `lib/cronexpr.py` | `next_fire(expr, tz, after)` for an Apify schedule's five-field cron, in the schedule's own timezone. Pure. Refuses what it doesn't understand (names, `L`, `W`, `#`) with `CronError` rather than guessing; the scheduler then falls back to its interval. Written here rather than pulling in `croniter` because it's small and testable to the DST edge. |
| `lib/scheduler.py` | The in-app scheduler. The pure half (`watched_schedules`, `next_due`) decides when to fetch from the Apify schedule details; `Runner` launches/watches/aborts the ingest and rescore child processes and records each in `scheduler_runs`; `Scheduler` is the 30-second tick thread, one per database by flock. Also `rescore_argv` (the Runs page's options form → whitelisted CLI flags) and the log rotation/slicing. |
| `lib/templates/runs.html` | The Runs page: status, Stop/Pause/Resume, the two run-now buttons and the priced rescore-options dialog, run history, and a log viewer that follows a live run. The butter bar and its poller live in `base.html`. |
| `lib/templates/base.html`, `jobs.html` | Layout/navbar/offcanvas preview (plus the run butter bar, the cron notice and `postRetryingBusy`); main jobs table. |
| `lib/templates/report_weekly.html` | Printable weekly job-hunt-contact report (Sun→Sat, local time), grouped by employer. |
| `docs/configuration.md`, `docs/features.md` | Full config and feature reference. Keep in sync with behavior changes. |

## Data & state

- `jobs.db` — the SQLite database (gitignored). `jobs.db-wal` / `jobs.db-shm` are transient WAL files; ignore them in status.
- `jobsbackup.db`, `jobbackup2.db` — manual backups (gitignored).
- `uploads/` — attachment files stored under UUID names; real filenames live in the DB. Back up separately from `jobs.db`.
- Schema changes happen in `app.py:_migrate()` (idempotent `ALTER TABLE` guards), run on app start. There are no migration files. **`ingest.ensure_schema(conn)` is the only thing that CREATEs tables** — called from `ingest.open_db`, from `app._init_db` *before* `_migrate`, and from the relocation flow's start-fresh. A complete database needs BOTH: `_migrate` adds a dozen later columns and whole tables, so `ensure_schema` alone yields a database the app opens and then 500s on. A **shared helper `ingest.ensure_job_search_state()`** creates the `job_search_state` table + one-time backfill; it's called from all three migration paths (`ingest.open_db`, `app._migrate`, `rescore_viability.open_db`).
- **Per-lens state lives in `job_search_state(job_id, search_id, …)`** — status, viability (+reason/factors/hash/needs_rescored), the `salary_min_actual`/`salary_max_actual`/`salary_currency_actual`/`geo_fit_actual` overrides, `applied_at`, and per-lens `history`. A row's existence IS the job's membership in that search. Most override columns have a **dormant** twin on `jobs` (kept for rollback, migrated once to `__default__`); nothing reads them (a poison test guards this). `salary_currency_actual` is the exception — it's a newer field with **no** `jobs` counterpart (a plain nullable column, NULL ⇒ use the feed's shared `jobs.salary_currency`), so don't look for a dormant `jobs.salary_currency_actual`. Shared, objective posting facts stay on `jobs`: notes, attachments, `salary_currency` (the feed currency), `description_actual`, `company_actual`, `title_actual`, `work_arrangement_actual`.
- **The `resumes` table is a library INDEX, not a resolver.** It maps a stored filename under
  `searches/resumes/` to the name the user gave it (plus size, extracted chars, upload date).
  A lens file names the file by PATH; nothing in the loader, the scoring path or the ingest path
  reads this table. Parting the two is a real state, not corruption — the index is in `jobs.db`
  and the files sit beside the config, so a relocation that starts fresh keeps every file and
  loses every name — so a file with no row reads as *not named yet* and a row with no file as
  *missing*, and only the second is unselectable.
- **Spend ledger — every billed AI call must go through `spend.record_usage`** (feature, model, usage, `search_id`, `job_id`), and every ingested Apify run through `spend.record_apify_run`. They're what the stats "All lenses" tab and the cost-per-application figures read; spend that skips them is silently uncounted. Record AI usage even when the reply is unusable (`score_job`/`assess_location_fit`/`reformat_description` return it on those paths because the call was billed); don't record cache hits. Neither commits — the caller's existing commit covers it. The table is created by `ensure_spend_ledger` in all three migration paths (it also migrates the pre-Apify `ai_usage` table by copy-then-drop, since a live app may already have made the new one) and is part of `ingest.SCHEMA`. `compare_scoring.py` is deliberately not recorded. **Never backfill historical Apify runs**: those jobs have no AI cost recorded, so loading them with scraping cost would skew every cost-per-job figure.
- `config.toml` and `searches/*.toml` are gitignored and hold **only what you overrode**; `config.toml.DEFAULT` / `search.toml.DEFAULT` (tracked) hold the shipped values for their tier, and `config.toml.example` is the starter for the keys nobody can default for you (credentials, the `[[searches]]` manifest). `docs/configuration.md` documents every key.
- **Two tracked templates, because there are two config TIERS, and each documents the keys it
  holds.** `config.toml.example` is the system file (`[basics]`, `[ai]`, `[descriptions]`,
  `[company_aliases]`, `[[aggregators]]`, a live `[[searches]]`); `search.toml.example` is a
  working **lens** file (`[viability]`, `[[tasks]]`, `[labels]`) and is now where every
  per-search key's prose lives. That prose MOVED there from `config.toml.example` when the
  tiers became mandatory, and the "keep the lens example thin" rule went with it: documenting
  `[viability]` in a file that errors on `[viability]` would be a trap, and a second copy
  alongside `docs/configuration.md` is still only two. The lens example sits in the **repo
  root, not `searches/`**, because `.gitignore` blanket-ignores that directory — a real lens
  file is as personal as `config.toml` (criteria, reject lists, a resume path). Don't "fix"
  that with a `!searches/*.example` negation; the blanket is what keeps the user's lens files
  out of git, same argument as the `*.toml` glob. `tests/test_search_example.py` loads it
  through the real loader paired with a globals-only canonical, so a renamed key fails the
  suite instead of someone's first run. Note the drift-lock's blind spot when you append to
  either example: `tests/test_settings.py` skips keys under an open-ended stanza, and
  `search.toml.example` deliberately **ends** with `[labels]` — a new `[viability]` key tacked
  on at EOF would go unchecked, so keep it in its own stanza.

## Multi-search ("lenses")

One app + one DB can run several distinct job searches, each with its own `[viability]` criteria and feeds, scored independently. **There is exactly one config shape**: the canonical file holds the system tier (`[basics]`, `[ai]`, `[descriptions]`, `[company_aliases]`, `[[aggregators]]`) plus a **required** `[[searches]]` manifest pointing at per-search files (`[viability]`, `[[tasks]]`, `[labels]`). A single-search install is that shape with one entry — not a separate path. See `config.py` and `docs/configuration.md`.

- **The tier split is enforced in BOTH directions, against a static list, not against the other file's contents.** `SEARCH_STANZAS` in the canonical ⇒ error pointing at `--splitlenses`; anything outside `SEARCH_STANZAS` in a lens file ⇒ error naming the strays. The old check compared a lens file against whatever the canonical *happened* to declare, so a lens could quietly own `[ai]` as long as nobody else did — the boundary moved around depending on the other file, and the settings page then had no stable answer to "which file owns this setting?". Deleting the old single-file path is what bought that: a stanza now has exactly one legal home.
- **`--splitlenses <id>` (`config.split_lenses`) is the only way across from a pre-split config**, and it is verify-before-write: both files must re-parse AND the search's effective config must come out equal to the old flattened one key-for-key, or it writes nothing and exits 1. It moves stanzas line-wise so banner comments travel with them (`_toml_segments`), writes the lens file **before** the canonical (an orphan lens file is harmless; a manifest pointing at a missing file is a config that won't load), and sets `adopts_legacy = true` so the stored rows follow. `tests/test_split_lenses.py` pins every refusal path *and* that the files on disk are untouched after one.

- **Everything per-lens is keyed by `search_id`.** `app.py` reads/writes the current lens (`_current_search_id()`); `ingest.ingest(search_id=…)` tags membership + status/history (one `./ingest.sh` loops all searches' tasks); `rescore_viability.py` scores **every** search by default — a multi-search run fans out one child process per search (the writer lock is process-scoped, so it can't loop in-process; `--search <id>` narrows to one and takes the single-search path directly). Automatic fuzzy dedup (`find_canonical(search_id=…)`) is restricted to the incoming search; **manual** merges (`_merge_group_into`/`promote_to_canonical`) may cross searches.
- **`__default__` is now ONLY a legacy tag**, never a live search id (the loader rejects it in a manifest). It is what `ensure_job_search_state`'s one-time backfill stamps on pre-split rows, and what `adopt_legacy` re-points. A test writing its own state rows wants the config's real search id, not this. Mark one `[[searches]]` entry `adopts_legacy = true`; `ingest.adopt_legacy()` re-points the pre-split `__default__` state/history/`ingest_state` into it (gated, idempotent, run from the migration paths). At most one adopter; a loud warning if legacy rows go unadopted.
- **The `jss.*`-first SELECT trick:** listing queries select the per-lens columns FIRST (aliased to their canonical names) so they shadow the dormant `jobs.*` columns of the same name — `sqlite3.Row` and `dict(row)` both take the first match. `first_seen`/`applied_at` are on both tables, so they're qualified in joined queries.

## Things that bite

- **`Search.own` / `AppConfig.raw_canonical` say what the FILE says; `.config` / `.shared` say
  what the app USES.** They are not two views of one thing, and the settings page needs the
  first. `Search.config` is `{**globals, **own}`, so it carries inherited stanzas the lens
  never declared — rendering those under the lens claims it owns settings it doesn't, and
  (once fields are editable) would write a global into a per-search file. Worse,
  `_apply_resume` **rewrites** `config["viability"]["prompt"]` to fold the whole resume in and
  injects a `resume_text` key, so the prompt in `.config` appears verbatim in no file anyone
  can edit — showing it as "your prompt" turns a 5k-character setting into a 13k-character
  blob. `_apply_resume` copies the sub-dict before mutating precisely so `own`/`raw_canonical`
  stay clean; don't "simplify" that into an in-place update. Nothing in the scoring/ingest
  path should read `own` — `.config` remains the effective config and the only thing those
  callers want.
- **SETUP MODE: the app comes up with no config, and `UnconfiguredError` is what decides
  that.** `app.py` used to `sys.exit()` on any `ConfigError` at import, so a fresh clone got a
  dead terminal and a first-run wizard had nothing to be reachable *from*. Now
  `config.UnconfiguredError` — a `ConfigError` subclass raised in exactly TWO places, the file
  being absent and the manifest being empty — puts the app in setup mode, where `DB_PATH`/
  `UPLOADS_DIR` fall back to `config.toml.DEFAULT` alone, `_init_db()` is deferred,
  `current_config()` RAISES rather than returning None, `config_drift()` is empty, and one
  `before_request` guard redirects everything outside `/initial-setup` and `/static`. Every
  other `ConfigError` still exits with one line. Five things are load-bearing:
  * **The narrowness of `UnconfiguredError` is the decision, not an oversight.** A pre-split
    single-file install also fails to load — and it points at a real database full of jobs,
    with an error that already names `--splitlenses`. Sending it to a page headed "there is no
    usable configuration yet" would replace a correct instruction with a wrong one. Unparseable
    TOML, a misplaced stanza, an inline `[[aggregators]]` block: all of them are configs
    someone already WROTE, broken in ways a four-step form cannot fix.
  * **Setup mode is DERIVED state, so something has to re-ask.** `in_setup_mode()` is
    `_active_config is None`, and nothing re-checked it: a config written while the server was
    up left the guard redirecting until some later request reached `current_config()`, which
    cleared setup mode from inside a handler with `_init_db()` never having run — a 500, and a
    brand-new `jobs.db` with no schema in it. `_require_setup` calls `complete_setup()` on its
    first line now, so the transition happens before any handler can observe a config whose
    database does not exist. It is deliberately NOT inside `_reload_if_stale`: that is config
    machinery reached mid-render, and creating a database from there is a surprise.
  * **Leaving setup mode RE-POINTS the pinned paths, except an env-sourced one.** Until then
    they were a guess (the shipped defaults); the config has now spoken. Via the wizard that is
    a no-op by construction — it writes each key's SHIPPED value verbatim, so it resolves to
    exactly what was guessed — and it is not a no-op for a config that arrived some other way,
    which is the case that needs it. `JOBSEARCH_DB` is skipped for
    the same reason the relocation route refuses one outright: the file value is inert there,
    so re-pointing would move the process off the database it was told to use, with no banner
    (`_compute_drift` skips env-sourced fields).
  * **The uploads directory is still created at import; the database is not.** The directory is
    only ever a join prefix, so making it early costs nothing, while deferring it alongside
    `_init_db` leaves an attachments folder that silently never appears. The database beside a
    config that does not exist is the state the relocation flow already calls out: an app that
    opens happily, serves every page, and shows no jobs.
  * **The guard is one `before_request`, not a check in ~80 routes**, and it fails in the safe
    direction: forgetting to EXEMPT a wizard route is a redirect loop you hit immediately,
    where forgetting to GUARD an ordinary one is a 500 on a config that isn't there. A test
    walks `url_map`, so a route added later is covered without being told.
- **The first-run wizard's progress record is the CONFIG FILE, and there is nothing else.** No
  session, no `[setup] completed` marker, no stored step. Each step writes `config.toml`, and
  because credentials are written FIRST and the search LAST, *the config loads if and only if
  the wizard finished*. A marker key was considered and rejected: every existing install lacks
  it (so it cannot be the gate), it is state that can disagree with reality, and the loader
  already answers the only question that matters.
  - **It rests on one checked fact, not an assumption**: an otherwise-empty `config.toml`
    beside the shipped `.DEFAULT` files fails on EXACTLY ONE thing, `no [[searches]]`.
    `api_token` is never required (read as `shared.get(...)`, validated nowhere), the pinned
    paths come from `config.toml.DEFAULT`, the board list from `aggregators.toml.DEFAULT`.
    `test_first_run.py` pins it; if anything else became required, the equivalence above
    silently stops holding.
  - **`/initial-setup` is always step ONE, pre-populated** — not "the first unanswered
    question". Step two is skippable, so a config with no AI key is indistinguishable from one
    whose owner has not been asked yet, and deriving a step from it would guess.
  - **`verify_bootstrap` is a SIBLING of `verify_candidate`, not a flag on it.**
    `verify_candidate` refuses outright when the current config does not load, which is every
    step of the wizard; its value is the comparison against a working baseline, and a
    `skip_the_comparison=True` would put that flag within reach of the ordinary editing paths
    where the comparison is the entire point. Steps one and two can use neither (they write a
    config that deliberately still does not load) so they verify what they can: the candidate
    re-parses and every key round-trips.
  - **Step three is `POST /settings/search`'s own body**, extracted to `_create_search`. That
    tab shipped twice before it was right and a parallel copy for a page a new user sees once
    would be the third. The callers differ in three keyword arguments: `verify` (no baseline
    during first-run), `can_seed` (no database yet, so a ticked "only from now on" becomes the
    `--seed` command, which is the same sentence a non-seeding create already gets), and
    `origin` (the provenance written into both files' comments — passed rather than derived
    from `can_seed`, though the two coincide today).
  - **The step-three FORM is deliberately smaller than that tab**, and which fields it offers
    comes from the catalog (`Field.required`) rather than a list, so a second required field
    appears without anyone remembering it has to. A first-run page that asks fourteen questions
    is one people abandon; everything else has a shipped default and is editable the moment
    setup finishes.
  - **`config.bootstrap_config` is how a draft gets an `AppConfig` when there is none**: the
    REAL loader, with a synthetic manifest entry and lens file passed as candidates, then the
    search dropped (and `raw_canonical`'s `searches` key and `source_files` narrowed back, or
    the page would report the probe as something the user wrote). Hand-building one would be a
    second copy of the `[basics]` flattening, the two-level default overlay and the pinned-path
    resolution — and the settings page's whole claim is that the cascade it displays is the
    cascade the app uses.
  - **The wizard writes `db_path`/`uploads_dir` from its FIRST write, and nothing else it
    did not ask about.** `new_canonical_text(config_dir)` puts both pinned paths under
    `[basics]` at their shipped values, verbatim, and the last step runs
    `materialize_pinned_paths` as a backstop for the one way around the skeleton (a
    `config.toml` that predates the wizard is edited, not replaced). Without this, every new
    install's first page was the "Write it down" notice, asking the user to fix a file the app
    had written for them seconds earlier. It is the materialization rule below applied at
    birth, not an exception to "declare nothing": for these two keys, absence is the hazard.
  - **`new_canonical_text`'s bare `[basics]` header is behaviour, not decoration.** With no
    `[basics]` table `_flatten_basics` takes its bare-key fallback and PRINTS advice to run
    `--fixbasics`, so a brand-new install would be told to migrate a file it has never written,
    on its first screen. An empty file does not silence it; this line does. It is `print`ed to
    **stderr**, not raised, so nothing else would ever notice it coming back — and a test
    watching stdout would report it silenced when it is not.
  - **`inert.install_notes` is the answer for a config that LOADS but can never ingest**, which
    the wizard by definition never sees. Same vocabulary one scale up ("you set nothing and
    nothing will happen" rather than "you set X but Y is off"), fail-soft, rendered by the
    whitespace-controlled block in `base.html` beside the two pinned-path advisories. It takes
    `((search_id, feed_count), …)` rather than config objects because `inert.py` is pure by
    contract. The suite's own ambient config was COMPLETED (a token and one feed) so the
    whole-page screenshot golden keeps rendering a working install rather than this notice.
- **Live config reload — read config through `current_config()`.** `app.py` does **not** hold a frozen config global anymore; `current_config()` reloads `config.toml` (+ per-search files) on any mtime change, fail-soft (a malformed/half-saved file keeps the last-good config and retries), and snapshots per request via `flask.g`. So display/scoring config (search names, labels, viability prompts, feeds, aliases, AI settings) takes effect on the next request with **no restart**. Any new config read in `app.py` must go through `current_config()` (or the `_label_names()`/`_valid_search_ids()`/`_lens_colors()`/`_viability_hashes()` helpers that wrap it) — never cache config in a module global, or your read goes stale. **The deliberate exceptions are `_PINNED_CONFIG_FIELDS` (`db_path`, `uploads_dir`)**: captured once at startup (they bind the open DB/WAL/writer-lock and the attachments dir), so editing one needs a restart — `config_drift()` drives a sticky, app-wide banner saying so (env-sourced values, e.g. `JOBSEARCH_DB`, never "drift" since the file value is inert). Keep that pinned list tiny; a field *not* on it is live by default (the safe direction). Batch entry points (`ingest.py`, `rescore_viability.py`) are separate short-lived processes that load config fresh per run, so none of this applies to them.
- **The in-app scheduler: ONE launch path, children that outlive the app, and the cursor.**
  `lib/scheduler.py` + `[scheduler]` + the `/runs` routes. The app launches `ingest.py` and
  `rescore_viability.py` as child processes on the Apify schedules' timing, and the Runs
  page's buttons launch them on demand. Things that are load-bearing:
  * **Every launch goes through `Runner.launch`**, scheduled or manual, under one in-process
    slot. A manual run while the slot is busy is REFUSED, never queued (a click that spends
    money twenty minutes later is a surprise); a scheduled one that falls due while busy is
    deferred, not dropped. The writer lock stays the cross-process backstop for a cron line
    or a hand-run script — `launch` probes it first and records `skipped` rather than starting
    a process that will only exit.
  * **The scheduler only starts when `JOBSEARCH_SCHEDULER=1`** (exported by `run_app.sh`),
    from a `before_request` hook, never in setup mode, and only in the process that wins the
    leader flock (`*.scheduler.lock`, keyed like the writer lock). Tests, tools and `flask`
    shells therefore never spawn anything; a test wanting the page without the thread sets
    `app._scheduler` to a non-None value. It also refuses to launch when
    `realpath(cfg.db_path) != realpath(DB_PATH)` — the scripts don't read `JOBSEARCH_DB`, so
    an env-pinned app would otherwise launch children against a different database.
  * **Children run in their own session (`start_new_session=True`)**, so the debug reloader —
    which restarts the app on every save under `lib/` — doesn't kill a fetch mid-transaction.
    The consequence is that the process that sees a run END is usually not its parent and
    can't `wait()` for it. So each command runs inside `lib/runwrap.py`, which writes the
    exit code to `exit_path_for(db, run_id)` beside the locks; `adopt_orphans` and
    `_watch_orphan` read it, and even `_wait` prefers it to the wrapper's own status (a command
    killed by a signal records −N = aborted, where the wrapper can only exit 128+N = "failed").
    The wrapper is Python, not `sh`, so it is one code path on every OS — see "Portability". Without it every run that straddled a restart was recorded
    `unknown`, and the bar reported a fetch that finished fine as "didn't finish". A killed
    run writes nothing, which correctly stays `aborted`/`unknown`.
    For the same reason **anything the end of a run needs must be on its ROW, not in the
    launching process's memory**: the "then score" intent is `scheduler_runs.chain` (Stop
    clears it there too), and both endings — `_wait` for our own child, `_watch_orphan` for an
    adopted one — go through one `_ended`. A fetch that ended with NO app open (closing the app
    window quits it) reaches neither, so `adopt_orphans` starts the scoring it is owed
    (`_scoring_owed`: newest fetch only, exit 0, no scoring since). When the intent lived only in memory, every fetch
    that straddled a restart ended without its scoring run, silently.
  * **The cursor is the newest of "last fetch finished" and "last fetch STARTED".** It begins
    at `max(ingest_state.last_synced_at)` (so a cron or hand-run fetch counts too), and every
    fetch launch, skip, or ADOPTED still-running fetch moves it to that fetch's start. A fetch
    covers every due time at or before its own start. Miss the adopted case and a restart
    mid-fetch fetches again seconds after the first one ends (it did). Advancing on a skip is
    what stops a held lock from writing a `skipped` row every 30 seconds.
  * **The tick compares the wall clock every 30s; it never sleeps until the due time**, so a
    laptop that slept through a schedule catches up on wake with ONE fetch. Resume after a
    pause does the same — missed due times are never replayed.
  * **Abort only signals a run the database says is live, whose pid is alive, while the
    writer lock is held**, and signals the process GROUP. Anything less risks a recycled pid.
    `_wait` reads the LIVE chain flag, which abort clears, so a stopped fetch can't chain a
    rescore when its script traps SIGTERM and exits 0.
  * **The rescore options go through `rescore_argv`, a whitelist validated with the CLI's own
    argparse types**; nothing from the form reaches the command line as text. The plan's count
    comes from `rescore_viability.count_selection`, the same selection the run will make, and
    its price from `spend.viability_cost_per_job` (None, not a guess). The options dialog needs
    an explicit `plain: true` to skip the plan, so a dialog submitted unchanged can't launch.
  * **An edit that makes a job stale re-scores it at once, through the SAME launch path**
    (`Scheduler.rescore_edited` / `flush_edited`). Every stale-marking write in `app.py` goes
    through `_mark_stale` / `_note_stale`, which record the jobs on `flask.g`; the
    `_rescore_edited` after-request hook hands them over ONLY on a non-error response (a 4xx/5xx
    may mean nothing was committed) and reports the outcome in an `X-Rescore` header, which
    `base.html`'s fetch wrapper reads — one wrapper, so a new editor can't forget it. A new
    stale-marking write that bypasses those helpers simply waits for the scheduled run, which is
    the safe direction. Load-bearing:
    - **It runs the batch scorer narrowed with `--job-id`, never an in-process score.**
      `_score_one_job` exists and looks like the obvious tool, but it skips auto-skip, un-skip
      and canonical promotion, which live in `rescore_viability.main`'s loop; a second copy of
      those in the web app would drift. The `--job-id` term is ANDed around the whole selection,
      the reject-list OR included, so it can never widen a run.
    - **The cap (`EDIT_RESCORE_CAP`, 25) is per edit, and over it nothing is launched.** An
      employer rename can touch hundreds of jobs, each a billed call nobody confirmed. Those wait
      for the scheduled run, and the page says so.
    - **Edits wait for the slot; they are never refused.** Pending ids accumulate and go in ONE
      run when `Runner._ended` calls `on_idle` (or on a tick). Before launching, they are
      re-filtered to rows still `needs_rescored = 1` in a scoring-enabled search, so a fetch's
      chained scoring that got there first costs nothing. A held writer lock (cron) WAITS
      rather than calling `launch`, or it would write a `skipped` row every tick. Paused means
      paused: nothing is queued at all.
  * **The cron notice reads `crontab -l`**, ignores commented-out lines, and re-reads every
    5 minutes (`CRON_RECHECK_SECONDS`; fresh on `/runs`). `conftest.py` stubs `_read_crontab`
    autouse — the suite must never read the developer's real crontab.
- **The app window (`lib/desktop.py`) is an optional shell round the unchanged app.** `webview`
  is imported inside functions only: it's optional, and the suite must import the module
  without it. Load-bearing:
  * **Fixed port and `private_mode=False`.** localStorage belongs to the origin, port included,
    and pywebview's default wipes it at every start. Either one forgets theme and columns.
  * **Unsaved changes have ONE definition, the page's `beforeunload`.** `settings.html`'s
    `unsavedTabs()` feeds it and the dots on the tabs, and covers every tab, not only the one
    showing. `desktop.js` fires a synthetic `beforeunload` to ask. Leaving a page on macOS needs
    `install_macos_leave_prompt`: pywebview doesn't implement WebKit's (private) hook, and
    WebKit then drops the edits silently. Link interception isn't a substitute, because the
    search picker navigates by script.
  * **Never call `evaluate_js` from the `closing` handler.** It runs on macOS's main thread, which
    the answer needs: a deadlock. `CloseGuard` refuses the close, asks from a thread with a
    timeout, then destroys the window.
  * **Never pass pywebview a position on macOS.** It reports desktop coordinates but accepts
    screen-relative ones, so a second monitor gets the wrong place or a crash. The native frame
    is read and set directly (`from_cocoa`/`to_cocoa`).
  * **A link to a file needs the `download` attribute.** WebKit here ignores
    `Content-Disposition` for anything it can display, so a PDF replaces the app.
  * **The Mac app carries a copy of Python's app stub**, because the Dock names a process after
    the bundle its executable sits in. The launcher re-copies it when it differs from the
    installed one: it names its library by exact version, which `brew upgrade` deletes.
    `__PYVENV_LAUNCHER__` is what keeps `sys.executable` the `.venv`'s, so runs spawn normally.
  * **That app must stay validly SIGNED (ad hoc), or quitting it kills the fetch.** macOS ends
    everything a quitting app started unless its background-task service can identify the app;
    for an unsigned one it can't (-67062), and the answer is no. `start_new_session` doesn't
    help, nor does a launchd job (both tried live; the latter is unloaded too). So anything that
    edits the bundle re-signs it. To diagnose: `log show`, category `quitsupport`.
  * **Opened from the icon there is no terminal**, so `run_without_terminal` puts whatever a
    failed start wrote to stderr in a dialog. A new startup failure must explain itself there.
  * WebKit keeps localStorage per BUNDLE ID, so changing `BUNDLE_ID` forgets theme and columns.
  * Ask whether the port is busy by CONNECTING: on Windows a second bind to it succeeds.
- **Portability: ONE code path wherever possible, `osdeps.py` where not, CI for the rest.**
  Nobody working on this has a Windows (or Linux) machine, so `.github/workflows/tests.yml`
  runs the suite on macOS, Ubuntu and Windows (Python 3.11 + 3.14) on every push — free for a
  public repo, no secrets, read-only. A red Windows job is the to-do list while support is
  being built (`continue-on-error`; see TODO.md). Rules that hold on every OS, so the macOS
  suite enforces them daily:
  * **Every text-mode file open in `lib/` and `tools/` says `encoding="utf-8"`.**
    `tests/test_portability.py` scans the AST and fails otherwise. Without it Windows uses
    cp1252, where an em-dash in a prompt or an accented employer reads back wrong or fails to
    write. Tests are exempt — CI runs them under `PYTHONUTF8=1` — which is exactly why the app
    code needs the scan rather than the env var.
  * **Batch scripts call `osdeps.batch_stdio()` first**, and the scheduler runs children with
    `PYTHONUTF8=1`: on Windows, output redirected to a log is encoded in the console code page,
    and the first job title with an emoji in it raised `UnicodeEncodeError` mid-fetch.
  * **Renames and moves go through `osdeps.replace` / `osdeps.move`**, which retry a
    `PermissionError` for ~1.5s on Windows only (another process — the app's own reload, an
    antivirus scanner, Dropbox — briefly holding the file) and re-raise at once elsewhere.
  * **Process liveness, locks, Stop and detaching go through `osdeps`** — no `fcntl`, `os.kill`,
    `killpg` or `start_new_session` anywhere else. A pid is compared with its recorded START
    time (`pid_created`), so a recycled pid reads as dead rather than as our run.
  * **The lock key is `normcase(realpath(db))`** — identity off Windows, so upgrading renames
    no running install's lock file.
  * **Search ids can't be Windows device names** (`con`, `nul`, `com1`…), on any OS.
  * **No POSIX binaries in tests** (`sh`, `sleep`): use `sys.executable -c …`. A test that is
    POSIX by nature (a SIGTERM handler, `sh -n` on the cron line) is `skipif(os.name == "nt")`
    with the reason stated.
  * **Text written into a config file uses forward slashes** (`Path(...).as_posix()`), and a
    path interpolated into TOML goes through `config.encode_toml_value` — a Windows path is
    `C:\Users\…`, where `\U` is a TOML escape. Tests use `fixtures/tomlpath.py` for this,
    and `fixtures/home.py`'s `set_home` (HOME *and* USERPROFILE) to keep the run lock out of the
    real home directory.
  * **No `%-d`-style strftime directives** (unpadded): Windows raises on them. Build from ints.
  * `.gitattributes` keeps every checkout LF (the HTML goldens and `.sh` files break as CRLF),
    and `.cmd` files CRLF.
- **Serialized writers, and the lock path must not read the environment.** ingest and rescore both call `acquire_run_lock()` and hold it for the process lifetime; a non-cron caller wanting the same lock uses `try_acquire_run_lock()`, which returns None instead of exiting (the settings page's database move holds it). If one is running, the other skips rather than waiting/duplicating. Don't add a second writer path without taking this lock — and don't move the lock file somewhere environment-derived. Both halves of its identity have now failed in production the same way (two runs computing different paths, so `flock` never contends and both write `jobs.db`): the filename used `abspath`, which doesn't resolve the `~/src` symlink; the directory used `tempfile.gettempdir()`, which on macOS is `/var/folders/…/T` in a login shell and `/tmp` under cron, so a hand-started `./ingest.sh` and the hourly cron ingest ran concurrently. It lives in `~/.cache/jobsearch/` now — `HOME` is the one thing cron and a shell agree on. Not `XDG_CACHE_HOME`, not `TMPDIR`: reading any env var reintroduces this. `lock_path_for` is pure (`acquire_run_lock` does the `mkdir`), and `test_second_holder_in_a_differently_TMPDIRd_process_is_refused` pins it across real processes.
- **Never hold SQLite's write lock across a network call — call `runlock.release_write_lock(conn)`
  first.** There is ONE write lock per database, and Python's sqlite3 takes it at the first
  INSERT/UPDATE/DELETE and keeps it until commit. Per-item commits weren't enough: the scorer
  wrote the location sub-call's ledger row and then made the scoring call before committing
  (likewise the app's single-job rescore, and ingest's orphan-root merge before the reformat),
  so a reasoning call outlasted the web app's 5s `busy_timeout` and changing a job's status
  mid-run answered 503 "Database busy" — reported for months as an intermittent annoyance.
  `tests/test_write_lock_release.py` drives the real paths with fake AI calls that assert
  `not conn.in_transaction`, so a new write placed in front of a call fails there. The page's
  `postRetryingBusy()` re-sends a 503 from the status and notes routes, which is safe ONLY
  because each commits once at the end (a 503 means nothing was saved — also pinned there);
  don't point it at a route that commits twice.
- **A full disk is not an ordinary error: `SQLITE_FULL` aborts the whole transaction, and the next `commit()` then reports success.** The moment a write hits a full disk SQLite rolls back *everything* uncommitted on that connection — not just the failing statement — so a later `commit()` returns cleanly with nothing in it. Nothing corrupts (verified against a real full filesystem: `integrity_check` stays ok and committed rows survive), which means the only way to lose data here is to **swallow** the error: the handler reports a skipped row while the caller's already-successful work has silently been discarded, and the caller then "commits" it. That's why `spend.record_usage`/`record_apify_run` swallow **only** a missing table (`spend._is_missing_table`) and re-raise everything else — don't widen that except back out; accounting tolerance was never meant to cover storage failure. The same property is why **`conn.close()` is not a flush** — it *discards* an open transaction rather than committing it, which is how ingest silently lost every cycle's last Apify cost rows until `record_apify_run` was moved *before* `record_state` (the call that commits), making the charge and the run-consumed bookmark one transaction. `tests/test_disk_full.py` pins all of it, including the two premises above.
- **Line-buffer stdout in long-running scripts.** ingest and rescore call `sys.stdout.reconfigure(line_buffering=True)` early in `main()` so progress streams to a `tail -f`'d log (cron redirects make stdout block-buffered otherwise). New batch scripts should do the same.
- **AI features are optional and fail-soft.** No API key / disabled → reformatting falls back to the heuristic renderer, viability is skipped. Don't make AI a hard dependency. Fail-soft is for a key that STOPS working, though, not for
  finding out you mistyped one: a key is checked when it's ENTERED (wizard step two and any
  new value for an `ANTHROPIC_KEY_PATHS` secret on the settings page) by
  `app._anthropic_key_problem`, a free models-list request that refuses a rejected key and
  distinguishes it from an unreachable API. The network call is `_anthropic_models_probe`,
  stubbed autouse in `conftest.py` (and in `test_setup_mode`'s child-process stub) so the suite
  never sends a key anywhere. It can't see credit — that needs a billed call, and validating a
  form shouldn't spend money. A new Apify token on the settings page gets the wizard's `_apify_username` check
  too, and REWRITES `basics.username` to the account Apify names (winning over a username typed
  in the same save) — token and username are one fact, since ingest addresses tasks as
  `username~task`, and a new account's token beside the old name fetches nothing with nothing
  but a 404 in a log to say so. `APIFY_NO_USERNAME` is the one non-fatal answer there: saved,
  username left alone. conftest stubs `app._apify_username` autouse for the same reason.
- **`[viability].model` is deliberately NOT a shipped default, and "just ship a sensible value"
  is the regression.** All three of the author's lenses pin Sonnet, which looks like strong
  evidence for putting it in `search.toml.DEFAULT` — and doing so breaks the cascade the key
  exists to participate in. A default populates `[viability].model` in EVERY search, so
  someone who sets `[ai].model` to their best model (the person who already got this right)
  silently keeps getting the shipped value for the one call where capability matters most,
  while the settings page truthfully reports `default`. It also repoints
  `viability.location_model`, which chains off this key and is meant to stay cheap, and it
  imposes a 20x per-job rate on a fresh install that never chose it. The recommendation is
  delivered as ADVICE instead — `ai_config.scoring_model_advice`, rendered on the field via
  `Resolved.advice` — which is a third axis, distinct from both the badges (set/default/
  inherited) and `inert` ("configured but does nothing"): the value is running and simply less
  good than it could be. At CREATION the same opinion is delivered as the choice itself: the
  first-run wizard's step three shows a ticked "Score with <floor> (recommended)" box
  (`ai_config.scoring_model_offer`, sharing `_below_scoring_floor` with the advice so the two
  can never disagree) that writes `[viability].model` into the NEW search's own file — a value
  the user chose, beside its price, never `[ai].model` (that would bill description tidying at
  the scoring rate). Its rates are converted to per-MILLION: `pricing_for` answers per TOKEN,
  and formatting that directly shipped "$0.00 / $0.00" once. The floor is compared by PRICE against `RECOMMENDED_SCORING_FLOOR`
  rather than against a list of acceptable model names, so a new release lands on the right
  side of it unmaintained; `test_the_scoring_floor_actually_separates_the_tiers` pins the
  Haiku/Sonnet gap the constant encodes, because a reprice could otherwise invert the advice
  in silence. `test_the_scoring_model_is_not_a_shipped_default` pins the decision itself.
- **A model change is invisible to the staleness machinery, so validate it with `tools/compare_scoring.sh --model`.** `viability.prompt_hash` deliberately does NOT hash the model, so switching costs nothing in re-scoring — and silently leaves the table holding ratings from two different judges, with `job_search_state` recording no trace of which model produced which (the spend ledger does, via `job_id` + `feature='viability'` + `model`). That asymmetry is why `check_model_currency` now annotates its "newer model" notice with the price delta *and* a warning when the switch crosses from a non-reasoning model into adaptive thinking (`describe_model_change`): a lower per-token rate plus newly-billed reasoning tokens can still cost more per job — `claude-opus-4-5` → any newer Opus is a pure cost increase at identical rates. The notice reports the **base id**, never the dated build the models API returns, so nobody pins a snapshot they didn't mean to. It also distinguishes a newer *build* from a newer *model*: a config pinned to a dated build is told **nothing** about later builds of that same model (a pin can only target a build that already exists, so pinning IS the statement "I want this one") but IS told about a different base model in the family, in pin-aware wording — that one means the family moved past the pin, possibly past whatever it was avoiding. `--model` keeps the prompt fixed on both sides, because varying prompt and model together confounds them; its per-side cost lines are the only way to answer "cheaper per *task*".
- **Viability scoring version bump — order matters.** `viability.py:_SCORING_INPUT_VERSION` is folded into `prompt_hash`, so bumping it marks every existing score stale (they re-score on the next run). When you change what the model sees (the `_SYSTEM_BOILERPLATE`, `build_score_message`, the config `prompt`, or the location sub-call's inputs / `_GEO_SYSTEM`) *or how the stored rating is derived from it* (e.g. `clamp_viability_for_geo`, the caller-side override that forces a POOR-geography job to `low`) — all of which shape the stored score — **make the behavior change first, verify it, then increment the version last — and keep both in one commit.** Never let the higher version number go live ahead of the change: a score computed in that window gets stamped with the new hash but old behavior, so it looks current and never gets re-scored. This is a live risk because the app runs under `--debug` auto-reload, which can reload the module mid-edit.
- **Pricing is data, not code — `model_pricing.json` + an optional `model_pricing.local.json`.** Read it through `ai_config.model_pricing()`; there is no `MODEL_PRICING` global any more, and binding one at import would freeze a stale copy (the loader reloads on mtime, because `app.py` hot-reloads config and pricing that needed a bounce would be a trap). JSON rather than TOML is deliberate: `.gitignore` carries a blanket `*.toml` protecting `config.toml` and `searches/*.toml`, and the shipped table must be tracked — don't "fix" this with a `!` negation. The local file merges **per model** (whole-entry replacement, never field-level patching, so an override can't inherit a stale cache multiplier) and is a hard error when malformed, since falling back to shipped rates would quietly bill at prices the user deliberately overrode. Three consumers must stay distinct: `model_pricing()` (merged — what actually prices the ledger), `shipped_pricing()` (ours alone — the *only* thing the drift check may hard-fail on, or a deliberate override would redden the suite), and `pricing_overrides()` (the user's entries, for disclosure). `suppress_drift_warning` silences the comparison nag **only** — `describe_pricing_overrides()` still discloses, and that split is the point: silencing the disclosure is how a forgotten override distorts months of cost figures. **Prices are temporal**: a model maps to one rate object (shorthand for epoch→forever) or a list of half-open `[effective_start, effective_until)` periods; overlaps AND gaps are both fatal at load, because an ambiguous rate and an unknown one are equally unusable and inventing a neighbour's number is worse than refusing. That's what makes a mispriced ledger repairable — `cost_usd` is a cache of tokens x rates, so `reprice.py` recomputes each row at the rate effective at its own `ts`. **Never reconstruct effective dates from this file's git history**: that records when *we* learned something, not when a price changed, so backfilling from it would stamp our old errors as authoritative-for-their-era. An override replaces a model's **entire timeline**, so it inherits ownership of that model's price history; `override_coverage_warnings()` catches the common mistake (an override starting today, orphaning older rows) but is a safety net, not a substitute. **One rate per model is also an assumption** — Haiku 5.5 is priced by *prompt length* (a surcharge above 100k tokens), which this file can't express, so the page lists it twice and `parse_model_pricing_table` keeps the base tier and skips any `for prompts over …` row (first-wins on any other id collision). That's right only while every prompt stays well under the threshold, which it is; a feature that could cross it has to make the tier a real concept instead of a note.
- **An unpriced configured model is a hard error, and the 8-digit rule decides what "unpriced" means.** `ingest.py` and `rescore_viability.py` call `require_priced_models()` right after `load_config` and exit before any billed work; `app.py`'s on-demand rescore refuses that request only (config is hot-reloaded there, so a bad edit must not take the UI down) and checks just the two models *it* calls, not the whole config. The reason it's fatal rather than a warning: an unpriced model scores fine but writes $0 ledger rows that look identical to free ones, and rows are priced at call time, so the cost is unrecoverable afterwards. Resolution is `ai_config.pricing_for`: exact hit, else strip a suffix of **exactly 8 digits** and retry. That single rule distinguishes a *dated snapshot* (`claude-sonnet-5-20260101` — same model pinned, inherits its rates) from a *point release* (`claude-sonnet-5-5` — distinct model, must be priced explicitly). Never relax it to a bare prefix match: `claude-opus-5-5` would then silently bill at `claude-opus-5`'s rates, which are 25% higher. The same helper backs `rescore_viability.check_model_currency`, where a bare-prefix match used to swallow the "newer model available" notice for exactly the point-release case the check exists to catch. Note the deliberate asymmetry there: a config pinned to a *dated* id still gets the notice when a newer snapshot ships, so only the undated-alias direction is suppressed.
- **Three skip statuses, and they are not interchangeable.** `skipped` = "I read it and passed" (the Skipped filter exists to revisit those decisions). `autoskipped` = the scorer's low-viability call. `bulkskipped` = buried unread by the UI's **Catch up** action, at any viability. Reusing either neighbour for catch-up was tried on paper and fails concretely: an `autoskipped` job scoring above the threshold is promoted back to `new` by `should_unskip` on *any* rescore that selects it (and `--autoskipped` pays for a scoring call on each), so a caught-up pile resurrects itself; and pouring hundreds of unread postings into `skipped` destroys the one filter meant to re-surface deliberate passes. A history `note` can't substitute — **nothing in the selection or promotion logic reads history notes.** Adding a fourth status means touching all of: `app.STATUSES` / `_EARLY_STATUSES` / `STATUS_COLORS` / `STATUS_FILTERS["active"]`, `rescore_viability.VALID_STATUSES` + the default-run exclusion in `build_selection` (miss this and a scheduled run bills to re-score the pile), and `ingest.RESET_ON_CHANGE_STATUSES` if a description change should resurface it. `rescore_viability.VALID_STATUSES` is drift-locked against `app.STATUSES` by a test, so the suite tells you about that one. (A second mirror in `tools/import_linkedin.py` went away with the tool on 2026-12-17 — see TODO.md.)
- **Catch-up is filter-scoped, and that's load-bearing.** `/jobs/catchup` posts the *filters*, not job ids, because the page renders one page and the backlog routinely spans a dozen — the older `/jobs/status` bulk-skip button collects ids in the browser and silently stops at the page boundary. Server and button derive the same set from `catchup_where` (= `build_where` with the status pinned to `new`, never the view's active status filter, so an Active-filtered catch-up can't eat applied/interviewing rows), which is why `parse_comp` is a shared helper rather than inline in `index()`. The `expect` round-trip (409 + the real count) is there because ingest runs on cron: "everything currently new" is a point-in-time claim the confirm dialog made on the user's behalf.
- **Two reject-lists, and the cheap SQL is NOT the gate.** `[viability].reject_companies` (employer) and `reject_domains` (posting host) both force pre-decision jobs to `low`/`autoskipped` with **no AI call**, through one shared decision point — `viability.reject_verdict`, used by both the batch loop and `app.py`'s single-job rescore, so the button can't drift from cron. They stay deliberately **out of `scoring_hash_for_config`**: hashing either would mark the whole DB stale and bill a full re-score just to add one entry (a test pins this). The trap is in `build_selection`: its reject-OR is a deliberately **loose superset** — a label-boundary host suffix isn't expressible in SQLite `LIKE`, so the domain term is a bare `%host%` substring match that also selects `notjoin.com`. That is fine *only* because `reject_verdict` is authoritative in the loop and prunes the near-misses. Don't "tighten" that SQL believing it decides anything, and don't drop the in-loop check believing the SQL already filtered; `test_sql_prefilter_is_a_superset_that_the_verdict_prunes` pins both halves. Domain matching runs on `job_url` **and** `apply_url`, and the matched entry (not the job's host) goes in the reason, walked most-specific-first so an overlapping pair of entries reads deterministically rather than out of set-hash order.
- **The posting-plausibility veto is lopsided on purpose — don't "balance" it.** `PLAUSIBILITY_DIMENSION` fires only on a posting that contradicts ITSELF, forcing `low`. Two things look like obvious improvements and are both regressions. (1) **Promoting it into `FACTOR_DIMENSIONS`**: as an *extra* axis its absence is the default verdict, which is what makes "presume genuine" the cheap path instead of a rule the model must actively obey; made mandatory it renders on every job and invites a little doubt everywhere. (2) **Adding a `-1` rung or letting it go positive**: mild suspicion is cheap to emit and would accumulate across ordinary obscure postings — it is `-2` or absent, nothing else. The long "none of this is evidence" list (unknown/small/foreign/non-English employer, generic name, thin or machine-written copy, no salary, aggregator arrival, *unusually good* comp) is the load-bearing half: the model can't look anything up, so recognition-based doubt is unreliable by construction, and a false positive buries a role the user never sees — strictly worse than the miss it fixes. Counterintuitively the veto ALSO needs one check it **must perform** (the cross-border employment/self-description mismatch): with the axis purely optional the scorer never engaged on a posting where everything else fit — measured 0/5 on the known-fabricated listing, 5/5 once required — so absent-by-default had quietly become absent-by-inattention. Re-validate with `tools/compare_scoring.sh` plus a false-positive sweep over legitimately obscure foreign employers if you touch this; the numbers behind the v18 bump are in the `_SCORING_INPUT_VERSION` history.
- **The settings save writes the DECLARED side, and its three no-op filters are not
  belt-and-braces — each prevents a different silent corruption.** `POST /settings/save`
  (`app.save_settings` + the pure `settings_write`) replaces ONE file per save, because a tab
  IS a file; that is also what keeps a switch and the setting it governs (`auto_ghost` +
  `auto_ghost_days`) in one transaction. Four things are load-bearing:
  * **An empty secret box means UNCHANGED, not "delete".** `settings_write.UNCHANGED` is a
    sentinel distinct from `None`, and it is falsy so a careless `if value:` cannot write it.
    Every save of every tab posts an empty credential, so this is the normal path, not the
    edge case. A submitted value containing `mask_secret`'s bullet is refused outright —
    tested as a *substring*, so pasting another field's mask is caught too; writing
    `sk-ant-••••••••abcd` into the file destroys the key and the original is gone.
  * **A textarea comes back as CRLF** (HTML spec), so `longtext` is newline-normalized before
    anything is compared. Without it, saving a prompt you never touched changes every line of
    it — and `viability.prompt` feeds `prompt_hash`, so a no-op save would mark a whole
    search's scores stale and bill a four-figure re-score.
  * **A submission equal to what the page DISPLAYED is dropped**, not just one equal to what
    the file declares. Every unset field renders its inherited/shipped value (that is what the
    badges are for), so an untouched form posts a dozen of them back; against the declared
    dict alone each reads as a new setting, and one save would freeze the install at today's
    defaults and silently opt it out of every future change to them. `app._global_resolved` /
    `_lens_resolved` exist so the SAVE can reconstruct the render — the page's JS also sends
    only dirty fields, but that is a client claim where this is a server fact. Don't inline
    those resolvers back into the route.
  * **The re-score gate asks the hash function, never a list of hash-affecting keys.** It
    loads the candidate config and compares `scoring_hash_for_config` per search, because
    whether an `effort` edit moves the hash depends on whether the *model* reasons
    (`effective_effort`) — a static list would be wrong in both directions. The count comes
    from `rescore_viability.DEFAULT_RUN_EXCLUDED_STATUSES` (one tuple, two readers, so the
    dialog cannot promise a figure the batch run disagrees with) and the rate from
    `spend.viability_cost_per_job`, which returns **None rather than a guess** — a fabricated
    rate on a confirmation dialog reads exactly like a measured one.
  The order of the guards matters: mtime round-trip → plan → `set_keys` → `verify_candidate`
  (expect-exactly-these-keys) → re-score gate → `write_config_atomically`. A refusal at any
  step leaves the file byte-identical, which is what the route tests assert rather than the
  status code alone.
- **A relative path in a config file is anchored to THAT FILE's directory, never to the
  process cwd** (`config.resolve_pinned_path`, applied to `db_path`/`uploads_dir` in
  `load_config` the moment `shared` is built). Anchoring to `__file__` instead is the obvious
  alternative and is the dangerous one: a throwaway config in a tmp directory saying
  `db_path = "jobs.db"` would then resolve onto the real database — which is precisely what
  `defaults_path_for`'s docstring already rejected for the `.DEFAULT` files ("a throwaway
  config in a tmp dir then gets exactly the defaults it declares instead of quietly
  inheriting the repo's"). `search_config_file`, `resume_file` (anchored to the *lens* file,
  deliberately) and `aggregators.toml` were already resolved this way; these two keys were
  the sole anomaly, and the symptom was concrete — `lock_path_for` is
  `sha256(realpath(db_path))`, so a cron ingest and a hand-run one from different directories
  computed different lock files, never contended, and both wrote. It must be `os.path.abspath`
  and not `normpath`: `--config` itself defaults to the bare `"config.toml"`, so the anchor is
  usually `.` and joining alone hands back `jobs.db` unchanged, i.e. fixes nothing. `~` is
  deliberately NOT expanded — that is a shell's job, and doing it here would make a path
  mean different things in the file and on the command line.
  - **Two consequences in the relocation route.** `target` (as the user typed it) is what gets
    WRITTEN; `target_abs` is what every filesystem decision and the `_repoint_pinned` call
    use. Collapsing them either writes an absolute path where the user asked for a short one,
    or hands a cwd-relative string to `move_database`. And `_repoint_pinned` must receive the
    RESOLVED form, because `_compute_drift` compares the config value against the startup
    value as **strings** — re-point with the raw spelling and the restart banner fires for a
    path that did not change.
- **Relocating a pinned path RE-POINTS the running process, and that is not a weakening of
  the pin.** `db_path`/`uploads_dir` are pinned so a config EDIT can't silently swap the
  resource under a live process — the `config_drift()` banner then says a restart is due. A
  relocation is the opposite case: the file has actually moved, so a process still pointing at
  the old path 500s on every request and the banner would be telling the truth about a broken
  app. `app._repoint_pinned` updates `DB_PATH`/`UPLOADS_DIR` **and** `_PINNED_STARTUP`, so
  drift correctly reads empty afterwards. It is safe only because the web process holds nothing
  long-lived (connections are per-request on `flask.g`, `UPLOADS_DIR` is a join prefix, and the
  writer lock is taken by ingest/rescore, which are separate short-lived processes). Five
  things are load-bearing:
  * **The lock is HELD for the whole database move, not probed.** `runlock.try_acquire_run_lock`
    exists because `acquire_run_lock` `exit(0)`s by design — right for cron, impossible in a
    request handler — and it returns the HANDLE, not a boolean: "was it free a moment ago" is
    not a question worth asking when an hourly cron ingest can start in that moment.
  * **The WAL is checkpointed away first, turning three files into one.** Three files cannot
    be moved atomically and the worst outcome — main file moved, `-wal` stranded — is silent
    loss of the last committed transactions. The state that matters is a `-wal` that OUTLIVED
    its process (a crashed ingest, a reader still attached); a test that closes its connection
    first proves nothing, because closing the last connection checkpoints and deletes it. One
    did, and survived deleting the checkpoint call.
  * **`relocate.create_database` is the BASE schema only, and the route finishes the job.** A
    complete database is `ingest.ensure_schema` + `app._migrate` — the second owns a dozen
    later columns and whole tables (`company_hotlist`) — so `relocate_pinned` re-runs
    `_init_db` against the new path. Stopping at the base gives you a database the app opens
    happily and then 500s on the first job list. Found in verification, not by a test.
  * **An env-sourced path refuses outright.** `JOBSEARCH_DB` makes the file value permanently
    inert, so the move would succeed and the process would keep reading the old path — the one
    case the restart banner cannot even be right about.
  * **The data moves BEFORE the config is written.** The reverse order leaves a window in which
    a cron ingest reads a config pointing at a database that isn't there yet. If the config
    write then fails, the message says the data moved and names the key to set by hand — a bare
    "write failed" would leave someone with a database they can't find.
  * **`db_path`/`uploads_dir` are shipped with defaults but MATERIALIZED into the user's own
    file, and that inverts the usual "reset = delete the line" rule.** For every other key,
    absence is the healthy state: it means "follow the shipped file", and an upstream retune
    arrives on a pull and behaves slightly differently. For these two, absence is the hazard —
    they name WHERE THE DATA IS, and an install that never wrote them down keeps no record to
    notice a changed default against. So `config.undeclared_pinned_paths` /
    `materialize_pinned_paths` write the value the config ALREADY resolves to (a behavioural
    no-op by construction — `verify_candidate` is called with `expect_changed=set()`, and the
    guard is total precisely because nothing should change). Consequences to keep straight:
    every relocation WRITES the key even when it lands on the shipped default, "Use the
    default" writes the value rather than deleting the key, and no path through
    `relocate_pinned` may leave one undeclared
    (`test_no_relocation_ever_leaves_a_pinned_path_undeclared`).
  * **The materialization runs from the BATCH entry points, not the web app.** `ingest.py` and
    `rescore_viability.py` do it after `load_config` and print a NOTE; they run on cron, so the
    hole closes within hours unasked, and they already own a writer lock and a log nobody is
    reading mid-click. `app.py` only REPORTS it — an app-wide notice in `base.html` plus
    `POST /settings/pin-paths` — because silently rewriting someone's config during a page
    render is a surprise in the present to fix a hazard in the future. Every other config write
    in this repo is request-initiated or an explicit CLI migrator; keep it that way. The notice
    skips an ENV-sourced path (`JOBSEARCH_DB`), for the same reason the relocation refuses one:
    the file value is inert there, so the button would advertise a fix that cannot work. Its
    Jinja block is whitespace-controlled (`{#- … -#}`, `{%- if %}`, `{%- endif %}` with no blank
    line before the drift banner) so a page WITHOUT the notice renders byte-identically —
    `mock_screenshot.html` is a whole-page golden driving a committed PNG, and three blank lines
    from an `{% if %}` that didn't fire is churn with no reader.
  * **`db_path` and `uploads_dir` in `config.toml.DEFAULT` MUST NEVER CHANGE.** Every other
    shipped default can be retuned — it arrives on a pull and the next run behaves slightly
    differently. These two name WHERE THE DATA IS, and an install that never set them keeps no
    record of the old value: absence means "whatever the shipped file says". So editing either
    re-points every such install on the next `git pull`, onto a path that almost certainly
    doesn't exist, where `ensure_schema` creates a brand-new empty database — the app then
    starts, serves every page and shows no jobs, while every status, note, score and
    attachment sits at the old path with nothing pointing at it. The restart banner cannot
    fire, because from the config's point of view nothing was edited. A test is a COMPLETE
    gate here (the value can change in exactly one place), so
    `test_the_paths_that_name_where_the_data_lives_never_change` pins both, drift-locked
    against `_PINNED_CONFIG_FIELDS`/`UNEDITABLE_FIELDS` so a third pinned path forces the same
    decision. If one ever genuinely must move, the test is not the obstacle — the migration
    is: a startup check that notices the OLD path still holds a database while the new one is
    absent or newly-empty, and either adopts it or refuses to start naming both paths. Note
    Materialization (above) is the primary fix and this is the backstop: it only protects an
    install that has run the batch at least once since, which is every real one but not a
    guarantee.
  * **"Use the default" is a THIRD mode, and deliberately not the ordinary Reset button.**
    Every catalogued field gets "reset to the shipped default" = delete the line; for these
    two that is only SOMETIMES a no-op, and the difference is invisible on the page. If the
    shipped value resolves to the same file (`/Users/me/src/jobsearch/jobs.db` vs `jobs.db`
    from the repo root) deleting the key merely re-spells the path. If it resolves elsewhere,
    deleting the key is a relocation with NO data move — the app lands on a path that probably
    doesn't exist, `ensure_schema` creates an empty database there, and it looks exactly like
    a working one with no jobs yet. `_reset_pinned_to_default` compares `realpath` and refuses
    the second case (409, naming the resolved path), which is why `relocate_preview` has to
    serve `default_to`/`default_same_file`: a browser has neither `config.toml.DEFAULT` nor a
    realpath. It also re-points afterwards even though nothing moved — `_compute_drift`
    compares the config value to the startup value as STRINGS, so without that the banner
    claims a restart is due for a path that didn't change. Both halves are mutation-tested.
    Resolution is cwd-relative on purpose: that is how SQLite will read the shipped `jobs.db`,
    so the check asks the same question the app does — and every `.sh` wrapper `cd`s to the
    repo root first, which is what makes it stable.
  * **"Start fresh there" is a VISIBLE option, not what you get by cancelling.** It first
    shipped as `prompt()` + `confirm()` + `confirm()`, where OK meant move and Cancel meant
    "show me the other one" — so the second of the two things this control does appeared
    nowhere on the page and nowhere in the button's label, and was reported as missing. The
    lesson is not "confirm can't carry three answers" (true) but "then don't use confirm":
    `#relocate-modal` puts both options on screen together with what each costs on THIS
    install, which is the comparison the decision actually is. The figures come from
    `GET /settings/relocate` rather than being computed client-side, so the dialog can't
    invent a second idea of what is in the uploads folder — and
    `test_the_dialog_reads_only_figures_the_route_actually_returns` scrapes the `info.<key>`
    reads out of the template and checks the route serves them, because renaming one on the
    server would otherwise render "undefined attachment file(s)" into the sentence someone is
    about to make an irreversible decision on.
- **The open-ended COLLECTIONS are edited row by row, outside the per-tab save, and
  `[company_aliases]` keeps its own writer on purpose.** `[company_aliases]` and (forked)
  `[[aggregators]]` have no catalog entry to render a field from and nothing to dirty-track —
  their keys are the user's own data — so each row posts on its own (`/settings/alias`,
  `/settings/aggregators`). Three things worth keeping:
  * **`_rewrite_alias_block` is shared by `add_company_alias` and `remove_company_alias`, and
    it is NOT `set_keys`.** The alias table is grouped by stored name with the `=` and the EOL
    comments column-aligned; `set_keys` appends at the end of the stanza and would flatten
    that on the first touch. Its semantic guard — the parsed map must equal the old one plus
    or minus exactly this entry — is what makes re-emitting the whole block safe.
  * **Removing a correction removes the CORRECTION, not its effects.** `company_rename`
    rewrote the stored `company` on every matching job at the time; those rows stay. The alias
    is only what stops the feed's spelling coming back, so deleting it means new postings
    arrive under the old name while existing ones keep the new one. Said next to the button,
    because it is not discoverable afterwards.
  * **A key with a space in it is QUOTED, and the writer was blind to it.** `_ASSIGN_LINE_RE`
    matched bare keys only, so `"Sirius XM" = …` was invisible to `assignment_spans` and
    `set_keys` INSERTED a second line for a key that was already there — emitting a file
    `tomllib` then refused to parse, silently, since nothing re-read the result. It now
    matches both forms, `assignment_spans` reports the LOGICAL key (callers name a key the way
    they'd say it, not the way this particular file spelled it), the replace path reuses the
    file's own spelling, and inserts go through `render_toml_key`. `[labels]` depends on this
    too.
  * **A row's target travels in `data-*`, NEVER inside the `onclick` string**, and this is the
    one place markup is worth a test. `onclick="fn(this, {{ x | tojson }})"` is broken:
    `tojson` emits a literal `"`, which ENDS a double-quoted attribute, so the browser gets
    `fn(this,` — a syntax error — and the button silently does nothing. Three shipped that way
    at once (Remove on a correction, Remove on a board, Move on a pinned path) and every
    hand-check missed them, because counting `removeAlias` in the rendered HTML finds a
    truncated handler just as happily as a whole one. `jobs.html` gets away with the same
    pattern only because its attributes are single-quoted and `tojson` escapes `'`; don't rely
    on remembering which quote you used. `test_every_click_handler_survives_attribute_parsing`
    parses the page with `html.parser` and fails on any unbalanced `onclick` — the deliberate
    exception to "no markup assertions", since it asserts nothing about presentation, only
    that a handler reaches the browser whole.
  * **A collection row writes IMMEDIATELY and then reloads, so it must refuse while the tab
    has unsaved field edits.** The reload sets `leavingDeliberately`, which is exactly what
    suppresses the unsaved-changes prompt — so without the guard, adding one correction
    discards a half-edited prompt without a word. They cannot be merged into one save either:
    the per-tab save replaces the whole file and these writers re-emit one block of it.
  * **The dated EOL comment names WHICH route wrote the line** (`add_company_alias(origin=)`:
    `via the jobs list` vs `via the settings page`). Months later it is the only thing
    distinguishing a correction made about one posting from a deliberate edit of the list.
- **`[[tasks]]` is edited per ENTRY, addressed by POSITION, and the name is the guard — not
  the address.** `config.set_table_entry` / `delete_table_entry` / `append_table_entry` find
  one entry's line span and hand it to `set_keys` as `within=`; `POST /settings/feeds` sends
  the index the page rendered PLUS the name it saw there, and `expect_name=` refuses the
  mismatch. Addressing by name instead looks obviously nicer and cannot work: a lens file may
  legally already hold two feeds with one name (that is a bug we refuse to CREATE, not one we
  can pretend absent from a file someone already wrote), and `set_keys` keyed by `(stanza,
  key)` would keep only the LAST — so "rename the feed" would rename whichever entry came
  last. It raises rather than guesses.
  - **`table_entry_spans` ends a span at the next header of a DIFFERENT table**, which the
    aggregator version it generalises never needed: `aggregators.toml` has nothing after its
    boards, but a lens file ends with `[labels]` — so "run to the next `[[tasks]]` or to EOF"
    puts the label map inside the last feed, and removing that feed deletes the label names
    with it. Sub-tables (`[[aggregators.extract]]`) still travel with their entry, because
    that test is on the BASE name.
  - **`header_lines` goes through `assignment_spans`, not a regex.** A viability prompt is
    user-written prose in the same file as `[[tasks]]`; a bracketed word on a line of its own
    would otherwise cut an entry in half, and a `name = …` line inside it would register as a
    key. It also reports the FULL dotted name, because the two questions callers ask need
    different halves — "does an entry start here?" wants the exact name
    (`[[aggregators.extract]]` is not a board; reading the base name there made every pattern
    block look like one) and "does this header END the entry above?" wants the base.
  - **`set_keys`'s `within=` has to bound the INSERT too, and `hi` must track BOTH edit
    paths.** A key absent from entry #2 would otherwise be inserted after the last assignment
    of any `tasks` entry in the file. Worse, the bound goes stale as lines move: deleting a
    four-line `schedule_name` array shifts everything up by four, and the delete path
    originally skipped the adjustment that the replace path made — so the new key landed in
    the NEXT entry, in a file that is still valid TOML with nothing visibly wrong. Found by a
    test written to kill a mutant, not by review.
  - **A tri-state boolean's "not set" is NOT off.** `reset_on_change` and `fuzzy_dedup` are
    per-feed OVERRIDES of a global, so writing `false` where someone meant "leave it to the
    global" pins the feed against a global they may later change, in the direction they
    didn't choose. The form posts `null` and the writer deletes the line. Same for an emptied
    `label`: `label = ""` is a label, and a job carrying it lands in a filter-bar group with
    no name.
  - **A mistyped task name is gated by a CONFIRM; a mistyped schedule name is not.** The
    asymmetry is the decision. A feed naming a task the account lacks fetches nothing, for
    ever, with no symptom but missing jobs — and the account lists for free, so it is caught
    at entry. An unresolvable `schedule_name` already makes ingest warn and list the
    alternatives, so gating it too would put a dialog in front of a mistake that already
    announces itself. It is a confirm rather than a refusal because the listing is up to 24h
    old and the task may have been created five minutes ago.
- **A search is created FURNISHED, from its own TAB, and "it's only two files" is the reading
  that got this wrong twice.** `[[searches]]` is a `config.toml` stanza, so the first version
  put a two-field card (id, name) on the shared tab, wrote a lens file that declared nothing,
  and left the user to find three more editors — criteria, feeds, the scoring switch — before
  the search did anything. Both halves were reported as defects: the card was reachable only
  by scrolling past every advanced card (fixed with a tab-bar *jump*, which was then reported
  again as "I don't see where I click to ADD a search"), and the flow itself as the wrong
  methodology. The fix is not a better jump. **`#tab-new-search` is a real tab, last in the
  bar, and the pane is a LENS pane for a lens that does not exist yet** — the id and name,
  every catalogued `[viability]` field, and one optional feed, created in one write. You
  cannot put any of that in `config.toml` before the search exists, which is exactly why it
  cannot be a second step.
  - **The draft renders through `_lens_resolved`, from a synthetic `Search`** (`app._draft_search`:
    `path=None`, `own = settings_write.DRAFT_LENS_OWN`, `config` built the way `load_config`
    builds a real one). A hand-written copy of the fourteen fields in the template is the
    obvious alternative and drifts the first time a setting is catalogued — silently, since
    the create form would simply stop offering the new one.
    `test_the_draft_tab_renders_every_lens_setting_from_the_catalog` walks the catalog against
    the rendered pane.
  - **The draft pane deliberately has NO `data-save-scope`.** Nothing there is saved, it is
    created: there is no file to write a key into and no mtime to guard, so letting the
    per-tab machinery see those controls would hand them a save bar posting to a file path of
    `None`. `scopeOf()` returning null is what makes that impossible (`refreshBar` guards it
    on its first line). The cost is that `beforeunload`'s visible-bar test misses it, so
    `draftDirty()` is checked alongside — a half-written 5,000-character prompt must not go
    without a word.
  - **The feed block is the live editor's macro with `buttons=False`.** Its fields are
    COLLECTED by Create rather than posted, because there is no file yet; a Save button there
    would `POST /settings/feeds` for a search that doesn't exist. And "no feed" means the block
    was left ALONE, not "the task name is blank" — someone who typed a label and forgot the
    name is told so with their draft intact instead of being handed a search with no feeds and
    no explanation.
  - **The pane asks its questions in SETUP order, and that order is the feature** — name it,
    point it at a feed, then say how to judge what arrives. It first shipped with the criteria
    second, which put four screens of prompt-writing between naming the search and giving it
    anything to judge; reported as laid out unnaturally.
    `test_the_draft_tab_asks_its_questions_in_setup_order` pins the card sequence, because the
    cards are just markup and nothing else would notice them being reordered.
  - **`Section.gate` is a catalog field, not a template special case.** The create tab renders
    the switch APART from what it switches on (the criteria appear once scoring is on), and a
    template naming `viability.enabled` itself would be the one piece of per-field markup on a
    page whose whole design is not having any. A section that declares no gate falls through
    to rendering all its fields, which is what every other tab wants. The reveal **hides**
    rather than badges, and only here: on an established lens the same fields stay on screen
    with `inert.py` marking them dormant, because a key the file DECLARES and the page omits
    is the bug the read-only feeds table was fixed not to have. Note the JS reads "will this
    be written as on", not `.checked` — Reset leaves the box ticked AND disabled while posting
    `null`, which lands back on the shipped `false`.
  - **`Field.required` means "a NEW search must supply this", not "the app refuses to run
    without it".** That distinction is why it is a catalog flag and not a check in the save
    route: a file that already lacks the key is a real state (hand-written, or written before
    the field existed), so the page must still render it and still let it be saved — refusing
    there would strand someone who cleared a prompt to rewrite it. It bites only where there is
    no file yet, and only while the field's section gate is ON, which
    `settings_write.missing_required` resolves from the new file's own keys falling back to the
    shipped lens defaults. The route holds no list of its own; a second required field is one
    catalog edit (pinned by a test that marks `viability.model` required and watches the
    refusal grow).
  - **Exactly ONE field is required, and the restraint is the decision.** `viability.prompt`,
    because scoring with nothing to judge against rates nothing at all and shows no symptom for
    it — the old flow's exact failure. Scoring OFF is a deliberate choice the app fully
    supports (AI is optional and fail-soft throughout) and owes no criteria. `location_prompt`
    is **advice, not a requirement**: a fully-remote-anywhere search genuinely has nothing to
    say there, so it rides `Resolved.advice` (the third axis — running, just less good than it
    could be) alongside the scoring-model nudge, and only while scoring is on. It is worth
    saying at all because the omission is silent and total: with no location criteria the
    geography sub-call never runs, so every job is rated as though where it is didn't matter.
    `resume_file` is deliberately NOT required — getting a resume in without touching the
    filesystem is its own piece of work (`TODO.md`). `name` is required for a smaller reason:
    it used to fall back to `search_id`, and a filename sitting in the lens picker is the kind
    of thing nobody comes back to fix.
  - **The `required` badge is in the mutually-exclusive badge chain, not alongside it**, and
    renders only while the field is MISSING. Both halves are the point: "required" already
    says "not set" and says more, so showing both puts two badges on one empty box to make one
    point; and a standing "required" on a field holding a 5,000-character prompt is decoration,
    where on an empty one it is the reason Create is about to refuse. It is also the one
    markup assertion in `test_create_search.py` — a deliberate exception, like the
    handler-integrity check, because this badge is the only warning that arrives BEFORE the
    click.
- **Creating a search writes the LENS FILE first and verifies BOTH candidates together.**
  `POST /settings/search` + `config.new_lens_text` / `manifest_entry_text` /
  `validate_new_search_id` / `expected_new_search_keys` / `settings_write.new_lens_keys`. The
  ordering is `split_lenses`'s rule, for its reason: an orphan lens file is harmless (nothing
  reads a file no `[[searches]]` points at) while a manifest naming a file that isn't there is
  a config that will not load — on a cron box that stops ingest until someone notices. One
  `verify_candidate` over both texts, so a half-created search is not a state that exists.
  - **`load_config` lets a CANDIDATE satisfy the lens file's existence check.** Without that
    exemption a create can never be verified — the manifest names a file the writer has
    deliberately not written yet — and the route would have to either skip verification or
    write first and check after, which is the window the whole stance exists to close. The
    check still bites when the file is genuinely absent rather than pending.
  - **The expected-keys set is ENUMERATED, not waived.** `expect_changed=None` is available
    and is the easy answer for "adding a whole search"; we generated the lens file, so we
    know what it declares, and keeping the guard means a create that also moved a setting on
    a search already running is refused. Pinned at both levels — the helper's behaviour and
    that the route passes it.
  - **`new_lens_text` is the SKELETON — comments and a bare `[viability]`, declaring nothing.**
    The values go on top of it with `set_keys` + `append_table_entry`, the same two primitives
    the per-field and per-feed editors use, so a setting is encoded one way in this codebase
    rather than two. `[viability]` is the file's LAST line for a mechanical reason: `set_keys`
    inserts a key it can't find after the stanza's last assignment and, failing that, directly
    under the header — a trailing comment block would get the form's values spliced into the
    middle of the prose explaining the file.
  - **A value equal to the shipped default is NOT written** (`settings_write.new_lens_keys`).
    The case this catches is someone switching the draft's pre-set `enabled` back off: that
    lands on `search.toml.DEFAULT`'s `false`, so the right file holds no line at all. Writing
    `enabled = false` would report `set` on the page, be offered up by `--trimdefaults`, and
    freeze the search against every later improvement to that default. `enabled` is pre-set
    *on* in the draft for the complementary reason — a search created with scoring off is what
    the redesign replaced — and that pre-set value differs from the shipped one, so it stays.
    The same function also sorts the short settings ahead of the long ones, because `set_keys`
    emits a batch in the order it is handed them and a 5,000-character prompt placed first
    pushes `model` and `effort` below a wall of prose.
  - **On a failed manifest write the orphan is removed**, which is not a contradiction of the
    ordering rule: writing it first is what guarantees no reader sees a dangling manifest,
    and keeping it afterwards would guarantee nothing while making a retry hit the
    already-exists refusal with no way to tell a leftover from a real search. Safe only
    because nothing in it is the user's but what they just typed into a form they still have
    open — an existing file is never overwritten, since that is someone's prompt.
- **Removing a search writes the MANIFEST ENTRY first and the database NEVER.** Both halves
  are the decision. The ordering is the create's rule run backwards and for its exact reason —
  an entry naming a file that isn't there is a config that will not load, so the entry has to
  be gone before the file may be moved aside (`app.remove_search` + `config.delete_search_entry`).
  Keeping every `job_search_state` row, `spend_ledger` row and ingest bookmark under the
  removed id is what makes an irreversible-LOOKING button reversible: putting the entry back
  restores statuses, scores, notes and each feed's position exactly. "Forget the jobs as well"
  is a different question (a posting no other search tracks, its attachment FILES, a fuzzy
  group whose ROOT would go) and is deliberately unanswered — see TODO.md; the dialog's job is
  to say what stays, which is the half it can honestly promise.
  - **`delete_search_entry` addresses the entry by ID where `[[tasks]]` addresses by INDEX**,
    and that is a property of the tables rather than an inconsistency: a lens file may legally
    hold two feeds with one name (a bug we refuse to create, not one we can pretend absent
    from a file someone already wrote), while a duplicate `search_id` is a hard `ConfigError`
    at load. The id is also the only address the page HAS. `_entry_span`'s `name_key=` exists
    for this — `[[searches]]` spells its identity `search_id`, and the stale-page guard is the
    same question either way.
  - **Three refusals, each for something the page cannot see**: the LAST search (the manifest
    cannot be empty — `verify_candidate` would catch it anyway, with a message about
    `--splitlenses` that is true and useless here); the legacy ADOPTER while `__default__`
    rows still exist (removing it strands them under a tag no lens can show) — gated on the
    ROWS, not the flag, which outlives the migration it describes and would otherwise strand a
    search nobody can remove; and a search that still tracks jobs, without explicit
    confirmation.
  - **A missing source file must not freeze `_reload_if_stale`.** Found here, and it was a
    real bug: the mtime scan bailed out on the first un-stat-able `source_file`, so moving a
    lens file aside left the process serving the removed search for ever — the config it was
    being asked to reload was precisely the one that still said the file was needed. A missing
    file is SKIPPED now, so the canonical's own rewritten mtime decides; if the fresh config
    still references it, `load_config` raises and last-good is kept and retried, exactly as
    before.
  - **`ingest.search_inventory` is where the dialog's figures come from**, one place, for
    `relocate.attachment_inventory`'s reason. `only_here` is the figure nobody guesses and the
    one the dialog leads with: jobs whose ONLY state row is this search's. They are not
    deleted but nothing shows them (every listing joins `job_search_state`) — and nothing
    *mis*-shows them either, since automatic dedup only considers the ingesting search's own
    members and `_root_pref` falls back to the group aggregate when the root is outside the
    view. Note the LIKE prefix for ingest bookmarks must escape `_`: a search id may legally
    contain one, and `midatl_tpm:%` would otherwise also match `midatlXtpm:`.
  - **The lens file is MOVED ASIDE, never deleted, and keep-vs-move is a real choice.** Kept,
    the id stays taken, so `settings_create_search` still refuses it (a prompt is work) and
    putting the entry back restores everything. Moved to `<id>.toml.backup`, the id is free —
    and the stored rows still carry it, so a search re-created under that id adopts them all,
    which the message says out loud. A failure to move is **fail-soft to a sentence**: the
    config write already succeeded, so the search IS gone, and reporting an error for the half
    that did not happen would be wrong about the half that did.
- **The Apify tab WRITES to an outside account, and its guards are the feature.** Everything
  else in this repo writes local files; `apify_write` is the one place that changes something
  the user can't restore with a `.backup`. Six things are load-bearing:
  * **Two calls, always.** Without `confirm: true` both `/settings/apify/adopt` and
    `/settings/apify/create` return the PLAN (sentences the server wrote) and touch nothing;
    only the confirmed second call writes. Catch-up's `expect` round-trip, applied outward.
  * **Adopt re-reads, compares `modifiedAt`, backs up, then writes only the patch.** The
    `modifiedAt` check is the config editor's mtime round-trip: an edit made on apify.com since
    the tab loaded must not be overwritten by a fix computed against the old version. Findings
    are RE-DERIVED from that fresh read (never trusted from the page). The backup goes to
    `~/.cache/jobsearch/apify-backups/` before the PUT, which is HOME-anchored for the run
    lock's reason. The outcome is reported from a RE-READ, because Apify answering 200 is not
    the claim "the finding is gone".
  * **No retries on a write.** A POST or PUT that timed out may have happened, so it's reported
    as ambiguous. Reads keep `ingest.apify_get`'s retry policy, and only reads.
  * **`timeRange` lives on each schedule ACTION, from the CADENCE.** The window that survives a
    missed run is a property of how often the schedule runs, and one task can serve several
    schedules. The fix never copies the task's window, because a `1h` task window on a daily
    schedule would be precisely the wrong fix (mutation-tested). A too-WIDE own window is its
    own finding (`wide-window`) and not folded into the placement fix, which must stay
    behaviour-neutral: narrowing changes what is billed, and is the user's call.
  * **The API shapes were verified live, and Apify's docs are wrong about one.** A schedule
    action is `{"type": "RUN_ACTOR_TASK", "actorTaskId", "input"}`, not the documented
    `RUN_ACTOR` + `runInput`. `PUT /schedules/{id}` with `actions` REPLACES the array, keeping
    the ids you send back. A key can't be removed through `PUT …/input`, since null is a 400,
    so `replace_task_input` PUTs the whole task with `{"input": full}`. Re-verify with
    throwaway objects before building on anything new.
  * **Create is task → schedule → feed, and checks everything it can before the first write.**
    Names are checked against a FRESH list (`load_catalog(ttl=0)`). A search that already has a
    feed by the new task's name is refused BEFORE Apify is touched: `_append_feed` leaves
    duplicates to its caller, and this caller originally didn't check, which would have left a
    task and schedule running with nothing reading them (found by the route tests). A schedule
    failure deletes the task again, naming it if that fails too. The feed is fail-soft, because
    the Apify half exists by then. The feed is written with `label = "unknown"` +
    `label_from_input = "_jobsearch_label"` + a LIST `schedule_name`.
  Adoption state is DERIVED, never stored — the "config file is the progress record" stance.
  `EmploymentTypeFilter` → `aiEmploymentTypeFilter` is a fix that CHANGES MEANING (raw source
  type vs AI-normalised), so its confirmation says so with the removal date, and new tasks never
  send the old field. Tests run against `tests/fixtures/apify_account.json`, a real account
  de-identified — keep it that way if it's ever recaptured. The wizard deliberately does NOT
  create tasks: it says to leave the feed blank and use this tab, and the "Nothing will arrive
  yet" notice links here via `Inert.target` when a token is set.
- **"Only jobs posted from now on" belongs to a FEED, never to a search.** The plan put the
  checkbox at search creation, and `seed_search` on a search created this second seeds nothing
  — it has no tasks — so the promise would be about a backlog that doesn't exist yet. It lives
  on the feed editor, and on the create tab it rides the one optional feed rather than the
  search. `ingest.seed_task` is the one-task split of `seed_search` for this. Two properties:
  the writer lock is **held** (not probed) across the seeding, because `mark_run_seen` writes
  the same ingest bookmarks a cron run writes — and it is keyed on **`DB_PATH`, not
  `cfg.db_path`**, since `db_path` is pinned and `get_db()` is still on the old file after an
  unapplied edit. And every failure is **fail-soft to the same sentence** (the `--seed`
  command): the config write has already succeeded, so the feed exists, and reporting an
  error for the half that did not happen would be wrong about the half that did.
- **A new feed's Kind is DETECTED from its scraper or CHOSEN, never defaulted.** Every add
  form (wizard step 3, add-a-feed, the new-search tab) used to start at LinkedIn, so a
  career-site task added through the wizard was written with no `actor` and would have been
  read by the LinkedIn extractor — found by a first-run dry-run, not a test. Now
  `apify_catalog.actor_kind_for` answers from `KNOWN_ACTOR_KINDS` (the two `fantastic-jobs`
  actors the extractors were written against, keyed by Apify's `actUsername/actName`, and
  drift-locked against the extractors' own "Field names from <actor>." comments) BEFORE the
  sibling-feed precedent, since a sibling may itself be one of those mislabelled feeds. The
  task's NAME is never consulted. Unknown ⇒ the box is empty and `coerce_feed(new=True)`
  refuses; an EDIT keeps "absent = linkedin", because an existing line-less feed really does
  run as LinkedIn and refusing would make every one unsaveable. The page gets the guesses as
  one server-computed map (`feed_kind_guesses`) so the rule is not re-implemented in JS.
- **The Apify cross-check is reported in `inert.py`'s vocabulary but produced OUTSIDE it.**
  `inert.py` is pure by contract and this needs the network, so `apify_catalog.feed_notes`
  constructs the same `Inert` dataclass and the template's existing `inert_note` macro renders
  it — one voice for "configured but does nothing", two producers. The dependency only ever
  points this way; nothing in `inert.py` may import this. `unreferenced_tasks` is deliberately
  weaker than the rest: an Apify task no search reads is as likely to be a retired region as a
  mistake, so it is stated as information, never as a warning, and never at all from a stale
  list.
- **`[labels]` gets `set_keys`, NOT the alias writer's whole-block re-emitter.** That
  re-emitter exists to preserve a grouped, column-aligned layout a hand-maintained alias table
  has and `set_keys` would flatten; a label map has no such convention — a code and a name.
  What it does share is `config.strip_empty_stanza`: deleting the last entry must leave no
  `[labels]` behind, because an empty table is valid and inert but reads as "there is
  something here" on a page whose whole job is saying what is configured.
- **Applying an extraction is one transaction doing three things, and splitting it breaks one
  of them.** `app.apply_extracted` (`POST /job/<id>/extract/apply`) writes each ticked field
  via `APPLICABLE_FIELDS` (→ `apply_company_actual` / `apply_title_actual`, the same helpers
  the hand-edit routes call), fans the employer out to aggregator siblings, and promotes the
  posting to its group's canonical — then commits once. Each part is load-bearing:
  * **The promotion is why this isn't N calls.** Listing queries render the ROOT's effective
    title/employer (`_root_pref`), so extracting a better title onto a grouped *member*
    changes nothing visible — the group keeps fronting the row with the worse data. Dropping
    the promotion doesn't make the feature smaller, it makes it invisible.
  * **The fan-out (`aggregator_siblings`) is deliberately narrow**: same group, *same scraped
    aggregator name*, no override of its own. A fuzzy group can also hold the employer's own
    ATS posting or a different aggregator's repost — distinct postings that merely matched —
    so copying across those would stake a scorer-visible field on the matcher's accuracy.
    Two rows both labelled "Haystack" are near-certainly one listing. Clearing fans out the
    same way but only over siblings holding *exactly* the outgoing value (`holding=`), so an
    undo can't sweep away an answer that was never this one's.
  * **Titles do NOT fan out**, and that's not an oversight: group members legitimately carry
    different titles — which is half the reason the field is worth extracting at all. The
    extracted title reaches the group through the promotion instead.
  * **The provenance `note` is the only record of how a value was obtained.** `extracted from
    <host>` vs. nothing-at-all (= typed by hand) is what tells them apart months later; the
    host is re-derived server-side from the pasted URL so the note states something the server
    established, not something a client claimed. Don't drop the note when adding a field.
  * A no-op apply (everything ticked already matched) returns early and does **not** promote —
    re-reading a page that merely confirms what we have must not reshuffle a group.
- **`posting_url` / `application_url` are NOT overrides, and are deliberately not named
  `*_actual`.** They are the two links a LinkedIn listing hides (the page its Apply button
  opens; the application form itself), stored on `jobs` as shared facts and written only by
  `apply_job_link` (`POST /job/<id>/links`, and the posting by a successful
  `extract/apply`). `_actual` means "replaces the feed's value, read as COALESCE everywhere";
  these replace nothing, and the title link stays the LinkedIn listing on purpose (row icons +
  the panel's Apply link via `deepest_link` instead). They're not `apply_url` either: the
  feed rewrites that on every refresh, and on career-site jobs it already means "posting and
  application in one". Not in the scorer's input, not in `reject_domains`, so writing one
  marks nothing stale. `clean_job_link` strips `utm_*` ONLY and otherwise returns the paste
  byte-for-byte. `application_url` is also an extractable field (Workog ships a pattern):
  `resolve_application_url` makes a captured link absolute against the PASTED page, then
  cleans it like a paste, and refuses one on an aggregator's own host (`ThroughAggregator`,
  409, checked before any write). Read by machine that is never the employer's form, where
  a hand-pasted one only warns. Haystack's can't be read at all (signed, expiring redirect,
  resolved client-side; see its entry). An apply that only stores links doesn't promote.
- **Aggregator names are matched by `normalize_org`, in Python AND in SQL — never by
  `lower()`.** A board renames itself in the feed and nothing announces it: RemoteHunter
  started arriving as "Remote Hunter" on 2026-11-24 and kept coming. `viability.is_job_board`
  already normalized, so the scorer never noticed — but `_masked_company_keys` compared with a
  plain `.lower()`, so the badge and the Masked filter would have silently stopped marking
  every new posting from that board. One half of the system still working is what makes this
  class of bug so hard to see. The SQL side calls the *same* Python function via
  `app.register_sql_helpers` (`conn.create_function("normalize_org", …)`) rather than
  reimplementing it as nested `replace()` calls, so the two cannot drift. **Any connection
  `build_where` output runs against needs those helpers** — `get_db()` registers them, and a
  raw `sqlite3.connect` in a test must call `register_sql_helpers` or the masked clause raises
  `no such function` (deliberately loud: a filter that quietly matches nothing is
  indistinguishable from an empty backlog). `tests/test_unmask.py` pins all of it.
- **Aggregators chain, and the two guards against it are not optional.** A Haystack posting's
  apply link lands on Dice; only Dice's page names the employer. Following the chain needs no
  special case — `rule_for_host` picks the rule from the PASTED URL's host, never from the
  posting's own employer — but two things would otherwise go wrong silently:
  * **Writing a middleman's name as the employer re-masks the job.** `apply_extracted` refuses
    a `company_actual` that `unmask.is_aggregator_name` recognizes (409, with the next hop in
    the message); `extract_fields` marks such candidates `chained` so the panel explains rather
    than offers them. The UI is not the guard — the route is. Note `FieldResult.chained` is
    `all()`, not `any()`: one pattern finding the employer and another the middleman is an
    ordinary disagreement for the user to resolve, not a dead end.
  * **`is_masked_employer` must test the EFFECTIVE employer** (`COALESCE(company_actual,
    company)`), not "has no override". It used to mean the latter, which meant a job overridden
    to "Dice" lost its badge AND dropped out of the Masked filter — the one view meant to
    surface exactly that unfinished work. The `build_where` masked clause and the per-row flag
    both read the effective name now; keep them in step.
  The provenance note names the hop (`extracted from dice.com (via Haystack)`) only when the
  posting's own employer IS a configured aggregator and a DIFFERENT one — otherwise there is no
  chain to describe, just a URL pasted onto an ordinary job.
- **A new aggregator may need no patterns at all.** Dice emits a schema.org `JobPosting`, so
  the `_BUILTINS` read both employer and title from a name-only entry (pinned by
  `test_dice_would_also_work_from_its_builtins_alone`). Patterns are still worth shipping for
  the *cross-check* — reading each field twice, once from the rendered page and once from the
  JSON-LD, turns a layout change into a disagreement the user is asked about instead of a wrong
  value nobody sees. Check the built-ins first when adding a board.
- **`tests/conftest.py`'s `_AGGREGATORS` is a RAW string** (`r"""`). It is TOML holding regexes,
  so `\s` must reach the TOML parser literally; as a normal string it is also a `SyntaxWarning`
  that fires only on the first compile and is then hidden by the cached `.pyc`.
- **`APPLICABLE_FIELDS` is mirrored in `base.html`'s `APPLY` map** and drift-locked by
  `test_the_applied_fields_mirror_the_servers_own_list`. A field extractable but not
  applicable is *reported* in the panel ("found, nowhere to put it yet"), never dropped — that
  report is what tells you a new extraction is worth wiring up. The known gap is deliberate:
  `salary_*_actual`/`geo_fit_actual` are per-LENS (`job_search_state`), so applying one needs
  an answer to "which lens?" that this shared, objective-facts flow doesn't have.
- **`is_masked_employer` and `is_aggregator_posting` are different flags on purpose.** The
  first ("employer still hidden") drives the to-do badge and the Masked filter and retires on
  unmask; the second ("came from a page we can read") drives the Look-up row and must NOT —
  these pages carry more than the employer, so tying the control to the badge would retire it
  the moment it was first used.
- **An `[[aggregators]]` entry must also count as a job board, or unmasking makes scores WORSE.**
  The two halves live apart: the config list drives the badge/filter and the paste-a-URL lookup,
  while `viability._KNOWN_JOB_BOARDS` decides whether `build_score_message` appends
  "(posted via <board>)" to an overridden employer. That note only renders for a job that already
  has a `company_actual` override — which is exactly what unmasking creates. So adding an
  aggregator *without* teaching the scorer about it means every posting you unmask starts
  arriving as "RealCo (posted via NewBoard)", the staffing-arrangement phrasing
  `_SCORING_INPUT_VERSION` v11 and v15 were both spent removing: measured live, a Netflix role
  relisted via Ladders scored low for a contract arrangement that didn't exist. `is_job_board`
  therefore takes the configured names *unioned* with the built-in set, threaded from
  `AppConfig.aggregator_names` through `score_job`. Keep the helpers pure (the names are passed
  in, never imported from config inside `viability.py`) — `tools/compare_scoring.py` imports a
  second copy of the module from `git HEAD`, and a config import there would bind the wrong one.
  That tool passes `job_boards` only when the loaded module's signature accepts it, for the same
  reason it tolerates the old 3-tuple return. The list is deliberately **not** in
  `scoring_hash_for_config`: hashing it would mark all ~39k jobs stale to add one name, and it
  can only affect jobs already flagged for rescoring (`test_unmask.py` pins this, mirroring the
  reject-list rule).
- **The canonical root is a claim about the job, and name inheritance flows FROM it.** Whichever
  copy of a posting arrives first wins the root, and `ingest.py`'s join path then stamps every
  later arrival with the root's effective employer — so an aggregator that reposts faster than
  the employer's own feed renames the real posting after itself. Measured: a genuine OpenAI
  listing joining a Remote-Hunter-rooted group came out with `company_actual='Remote Hunter'`,
  which under the effective-employer rule also made it read as *masked*, and `app.py`'s weekly
  contact report (used for unemployment filing) would have named the middleman. `viability.canonical_rank`
  orders the tiers — **manual > real employer > aggregator > reject-listed** — and
  `ingest.should_take_over_canonical` re-roots on a *strictly* better rank, so ties keep
  first-seen and an ordinary cycle never churns. Four things are load-bearing:
  * **The automatic promotion must NOT write the `promoted_canonical` event.** That name means
    *a human chose this*, which `was_manually_promoted` reads back as the top tier; claiming it
    would freeze the group against any later correction. It writes `canonical_auto_promoted`,
    and `promote_to_canonical`'s `event=` default is why the manual routes still get the real one.
  * **Re-rooting and the reverse name inheritance are one operation** (`take_over_canonical`,
    called from both join paths). Re-rooting alone leaves the demoted middleman still showing
    its own name; inheriting alone leaves the listing fronting the worse row. Splitting them is
    how the bug reads as "fixed" while staying visible.
  * **History is matched with `json_each`, not `LIKE`.** `append_history` writes through
    `json_insert`, which re-serializes compactly (`"event":"x"`), so a pattern written against
    Python's `json.dumps` spacing (`"event": "x"`) matches nothing — and an exact comparison is
    what keeps `canonical_auto_promoted` from reading as the manual event.
  * **The two join sites differ.** The insert path already stored `canonical_id`, so it can
    promote directly; the relink path (an existing unlinked job newly matched) still has NULL
    there, and `promote_to_canonical` refuses a job that is already a root — it must write the
    link first, then clear the local variable so the later UPDATE doesn't restore it.
  * **The rank reads the SCRAPED `company`, not the effective `COALESCE(company_actual,
    company)`** — deliberately, and it is the opposite of the rule `is_masked_employer`
    follows, so the asymmetry looks like a bug. An override doesn't lift a repost out of the
    aggregator tier: a posting that arrived from a middleman stays one however it now
    displays, and the employer's own posting remains the better record of the job. (A
    seemingly-"real" ATS posting may itself be an unrecognized middleman, so a scraped name is
    not a trust signal either way; what an unmask establishes is the *display* name, which is
    a different question from which row should head the group.) Measured on the live DB: 7 of
    the 14 mis-ranked groups are already-unmasked aggregator roots, so switching to the
    effective name would quietly drop half the cases.
  The ranking is deliberately **not** in `scoring_hash_for_config` and reorders only *within* a
  group fuzzy matching already formed; it never changes what matches what. A board nobody has
  configured ranks as a real employer, which is the practical reason to add one to
  `[[aggregators]]` even with no extraction patterns. Existing mis-rooted groups are **not**
  retroactively fixed (re-rooting fires only on a join) — a deliberate let-sleeping-dogs-lie
  call, since those groups already display correctly via hand-unmasking.
- **A job is never its own canonical, and `find_canonical` is where that is enforced.** The
  candidate query excludes `job_id`, but a matched **member** resolves to
  `candidate["canonical_id"]` — which for a member of the querying job's own group is the
  querying job. Members match their root by construction, so re-ingesting any root with members
  stored `canonical_id = job_id`: the job is a member of itself, so it is neither a root
  (`canonical_id IS NULL`) nor pointing at one. It stayed invisible because the listing groups on
  `COALESCE(canonical_id, job_id)` and lands back on the same row — **1307 such rows had
  accumulated in the live DB**, plus 5 genuine two-hop chains — but it breaks
  `promote_to_canonical`'s one-hop invariant, which is how the re-rooting work above surfaced
  it. Those rows were repaired in place (self-loops → NULL, chains → their terminal root);
  the guard stops new ones.
- **The resume library indexes a PATH; it never resolves one.** `[viability].resume_file` stays
  a path and `config.py` stays database-free — `db_path` comes FROM the config, so a loader that
  resolved a resume id through the database would have to resolve a path, open a database and
  then finish loading, and `verify_candidate` on a candidate that moves `db_path` would become
  unanswerable. That decision is what leaves `load_config`, `_apply_resume`, the mtime-reload
  registration and `tools/preview_resume.sh` untouched by the whole feature, and a hand-written
  path anywhere on disk legal for ever. Five consequences:
  * **Freshness needed nothing new, and that is the load-bearing finding.** `_apply_resume` folds
    the extracted TEXT into `[viability].prompt` and `scoring_hash_for_config` hashes that folded
    prompt, so the resume's content is already in the staleness hash and its path is in no hash
    at all. Hence `adopt_path` (import a path you already use, re-point every search) is provably
    free — and **asserts** it: it loads the candidate configs and refuses the whole thing, writing
    nothing, if any search's hash moved. `verify_candidate` answers "did the config change more
    than I asked?"; the hash comparison answers the different, sharper "did the scoring INPUT
    change at all?", and being wrong about the second bills a full re-score of ~46k rows with
    nothing visibly wrong.
  * **A new upload is a new entry, never an overwrite.** An overwrite changes the resume text
    with no config edit, so the re-score gate never fires and every search using it silently
    restamps on the next cron run. Which is also why deletion needs a real refusal rather than
    reference counting.
  * **Upload validates BEFORE the row exists**, by running the real extractor over the stored
    file — an image-only PDF or a `.doc` is refused at upload in `resume.py`'s own words instead
    of becoming a `ConfigError` that stops the 1am cron. The file is written under its FINAL
    name, the opposite of `write_config_atomically`: extraction dispatches on the extension, so
    a `.tmp` suffix would route every upload through the UTF-8 text reader. The random token
    makes that safe, and the file is unlinked on every path that does not end in a committed row.
  * **The DDL rides in `ingest.SCHEMA` with NO `ensure_resumes` call site in the migration
    paths.** `ensure_schema` runs on every open of both entry points, so `CREATE TABLE IF NOT
    EXISTS` reaches a live database and not just a fresh one; `ensure_spend_ledger` exists on
    top of that only because it also renames the pre-Apify `ai_usage` table. A call that cannot
    fail is a call no test can defend — the mutant survived, which is how this was found. The
    test drives the real startup paths and pins the OUTCOME instead.
  * **The picker's option values are served as `paths`, not `values`.** Jinja resolves an
    attribute before a key, so `e.values[lens]` on a plain dict hands back the bound
    `dict.values` method and then an Undefined — every picker shipped with `value=""` once, a
    pull-down of correct-looking labels that selected nothing. And a declared path the library
    does NOT hold must still render, selected: dropping a value the file names would silently
    re-point the search on the next save (the read-only feeds table's bug). `--remove-original`
    is opt-in for the complementary reason — the library holds a SNAPSHOT, and the file left
    behind is very often the copy the user actually edits.
- **Reformat integrity check.** `reformat.py:content_preserved` compares the alphanumeric *character* stream (whitespace-insensitive) so feed whitespace-mangling that the model repairs isn't counted as a content change; genuine add/drop/reword still fails. Threshold 0.97.
- **Fuzzy dedup** (`ingest.py:find_canonical`) is `SequenceMatcher`-based with a title pre-filter. It matches against *all* postings (roots and already-linked members), then resolves each hit to its canonical root — so an aggregator repost that rewrites the prose (near-0 overlap with the original ATS posting) still links via an identical sibling already in the group. Returning roots keeps the no-chain invariant; merging two matched roots also re-points the loser's members. Before the O(n·m) description compare it runs cheap pre-gates so it scales as the DB grows (~44× faster at 7.7k rows): a length-ratio bound, a word-shingle Jaccard floor (`_JACCARD_GATE`), and `quick_ratio` — all upper bounds or empirically well below the true-match floor, so they only prune non-matches. The autojunk-asymmetry reverse check runs only within `_REVERSE_MARGIN` of the threshold. These are tuned to be behavior-preserving (verified equal to the pre-gate version on real data); if you retune, re-validate rather than trusting the thresholds blindly.
- **Shared-across-group fields.** Notes, attachments, and salary overrides fan out to every current member of a fuzzy-match group, each keeping its own copy if the group later splits.
- **Per-schedule run scoping** (`schedule_name` on a `[[tasks]]` entry — a name, or a **list** of them) lets two searches share one Apify task, split by which schedule triggered each run — for one scraper invoked by, say, a US and a Europe schedule with different location inputs. Two gotchas discovered against live Apify: (1) the run-**list** endpoint's `meta` carries only `origin`, **not** `scheduleId` — that field is on the per-run **detail** only, so `fetch_run_schedule_id` fetches it one run at a time, called *after* `runs_to_process` so only unseen runs are probed (never the whole backlog each cycle). (2) Apify stamps runs with the schedule's opaque **id**, but the config field is the human **name**; `fetch_schedules`/`resolve_schedule_id` translate name→id once per run. A run from another schedule is recorded via `mark_run_seen` (ingest_history only, not the `last_run` bookmark) so it isn't re-probed — safe because history is per-search, so the sibling search that owns that schedule still ingests it. **Backlog caveat:** the per-run detail fetch means a *brand-new* scoped search (no history) would probe the whole run backlog one-by-one — slow. `ingest.py --seed <search_id>` marks a search's current runs all-seen (list-only, no detail fetch) so it starts fresh from now; a scoped task also prints a `--seed` hint when it's about to probe more than `_SCHEDULE_PROBE_WARN` runs. **The list form of `schedule_name` is load-bearing, not sugar** (`schedule_names()` normalizes both forms): when ONE search outgrows Apify's per-schedule task cap and splits across sibling schedules, a second `[[tasks]]` entry for the same task is NOT an equivalent — `state_key` has no schedule component and `runs_to_process` filters against the whole search's history, so the entry that runs first `mark_run_seen`s the other's runs and starves it permanently, every cycle, silently. `mark_run_seen`'s safety argument holds only across *searches*. Keep it one entry per (search, task); `test_second_task_entry_for_one_task_would_starve_itself` pins the
  mechanism, and the settings page now **refuses** a second one with that explanation in
  the message — the one case where a trap only a test knew about is said out loud to the
  person about to walk into it.
- `docs/screenshot.png` (in the README) is captured headless from `tests/snapshots/mock_screenshot.html`, which is rendered against a **reduced** fixture (`screenshot_app_db` = the sample data minus `sample_data.SCREENSHOT_OMIT`) — the sample employers are a running joke and this is the only place that dataset faces outward, so rows carrying a real aggregator's name stay out of it while the table-region snapshots keep them. It is **committed, app-generated, and a golden** (`tests/test_snapshots.py::test_snapshot_screenshot_mock`) — the full page rendered against the sample fixture. Unlike the table-region snapshots, this whole-page golden intentionally tracks chrome/JS too, since the screenshot must mirror the real UI. When the UI changes: `UPDATE_SNAPSHOTS=1 ./run_tests.sh` regenerates the mock, then `./tools/make_screenshot.sh` re-captures the PNG (headless Chrome; `CHROME=` overridable). Commit both. Don't hand-edit the mock. `test_snapshot_screenshot_mock` / `test_screenshot_not_clipped` guard it: the latter decodes the PNG (pure stdlib) and fails if content reaches the bottom edge — i.e. the fixture outgrew the capture window and a row was clipped; fix by raising the `--window-size` height in `tools/make_screenshot.sh`.

## Open tech debt

See `TODO.md`. Notably: pre-ingest DB backups, embedding-based semantic dedup, and an `archived` column for old closed jobs.

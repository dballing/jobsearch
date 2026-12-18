# Job Search Tracker

A personal tool for ingesting job search results from multiple sources (via Apify) into a local SQLite database, and reviewing them through a Flask web UI.

![Job Search Tracker UI](docs/screenshot.png)

---

## How it works

1. You configure one or more Apify Actor tasks using either:
   - **[fantastic-jobs/advanced-linkedin-job-search-api](https://apify.com/fantastic-jobs/advanced-linkedin-job-search-api)** — LinkedIn job postings (default)
   - **[fantastic-jobs/career-site-job-listing-api](https://apify.com/fantastic-jobs/career-site-job-listing-api)** — career-site postings from 54+ ATS platforms (Greenhouse, Lever, Workday, Ashby, etc.)
2. A cron job runs `ingest.sh` on a schedule, fetching the latest results and inserting new jobs into a local SQLite database. If AI viability scoring is enabled, the same cron line also runs `rescore_viability.sh` so freshly ingested jobs get scored.
3. You run the Flask app locally to browse, filter, sort, and track your application status for each job.

---

## Prerequisites

- Python 3.11 or later (3.11 introduced `tomllib`). Python 3.12+ recommended.
- An [Apify](https://apify.com) account (free tier is sufficient for personal use)

> **Linux note:** On Debian/Ubuntu, `python3-venv` is a separate package and may not be installed by default. If `python3 -m venv .venv` fails, run `sudo apt install python3-venv` first.

---

## Apify setup

### 1. Create an Apify account

Sign up at [apify.com](https://apify.com). The free tier includes enough monthly compute to run several searches multiple times per day.

### 2. Find your API token

In the Apify Console, go to **Settings → Integrations → API tokens**. Copy your personal API token — you'll need it in `config.toml`.

### 3. Set up the Actor(s)

Navigate to the Actor(s) you want to use in the Apify Store and click **Try for free**:

- **[fantastic-jobs/advanced-linkedin-job-search-api](https://apify.com/fantastic-jobs/advanced-linkedin-job-search-api)** — LinkedIn postings
- **[fantastic-jobs/career-site-job-listing-api](https://apify.com/fantastic-jobs/career-site-job-listing-api)** — career-site postings across ATS platforms

### 4. Create a Task for each search

Rather than running the Actor directly, create a **Task** for each search so you can save your parameters and schedule runs.

1. In the Actor page, click **Create new Task**.
2. Give the task a descriptive name, e.g. `my-job-search-dc-dmv`.
3. Configure your search parameters (keywords, location, date range, job type, etc.).
4. Save the task. Repeat for each additional search.

> **Note on date range:** Both actors support four windows: **1h**, **24h**, **7d**, and **6m** (all active jobs). The first three return full job descriptions; the 6-month window does not.

> **Note:** Use the short task name (e.g. `my-job-search-dc-dmv`) in `config.toml` — the ingestion script adds `username~` automatically.

### 5. Schedule each task

In each task's **Schedules** tab, create a schedule. `0 1,5,9,13,17,21 * * *` runs every 4 hours.

---

## Local setup

### 1. Clone the repo

```bash
git clone git@github.com:dballing/jobsearch.git
cd jobsearch
```

### 2. Set up the virtual environment

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 3. Start it and follow the page

```bash
./run_app.sh
```

With no `config.toml`, the app opens on a four-step setup page instead of the jobs list: your
Apify token (checked against Apify, which also fills in your username), an optional Anthropic
key for rating postings, and your first search. It writes `config.toml` and
`searches/<id>.toml` for you and then comes live without a restart — stop half way and it
picks up where you left off, since the config file is the only progress record there is.

Everything it writes is editable afterwards from the settings page, and so is everything it
does not ask about.

<details>
<summary>Or write the files by hand</summary>

There are two: `config.toml` says how the *system* works, and one file per job search says
what *that search* is looking for.

```bash
cp config.toml.example config.toml
mkdir -p searches && cp search.toml.example searches/dc.toml
```

Minimal `config.toml`:

```toml
[basics]
api_token = "apify_api_xxxxxxxxxxxxxxxxxxxx"
username  = "your-apify-username"

[[searches]]
search_id          = "dc"
search_name        = "DC / DMV roles"
search_config_file = "searches/dc.toml"
```

Minimal `searches/dc.toml`:

```toml
[labels]
dc = "DC/DMV"

[[tasks]]
name  = "my-job-search-dc-dmv"
label = "dc"
```

Add as many `[[searches]]` entries as you have distinct searches; each is scored under its own
criteria and the UI switches between them.

</details>

→ See **[Configuration reference](docs/configuration.md)** for all available options. Upgrading
an older install whose `config.toml` holds everything in one file? Run
`./ingest.sh --splitlenses <search_id>` — it splits the files and carries your existing jobs
and their statuses over.

### 4. Run the first ingestion

```bash
./ingest.sh
```

### 5. Browse what arrived

Open [http://127.0.0.1:5001](http://127.0.0.1:5001) — it has been running since step 3, and
auto-reloads. (Port 5001 by default: macOS AirPlay Receiver occupies 5000. Override with
`./run_app.sh --port N`.)

---

## Scheduled ingestion (cron)

```
0 1,5,9,13,17,21 * * * /path/to/jobsearch/ingest.sh >> /path/to/jobsearch/ingest.log 2>&1 && /path/to/jobsearch/rescore_viability.sh >> /path/to/jobsearch/viability.log 2>&1
```

Use the absolute path to `ingest.sh`. The script changes into its own directory, so relative paths in `config.toml` work correctly.

The `&& …/rescore_viability.sh` chained onto the end is what AI-scores newly ingested jobs for viability. Keep it if you've enabled AI scoring (most setups have) — without it, new jobs land in the database unscored and stay that way until you run a scoring pass by hand. `rescore_viability.sh` only runs when `ingest.sh` succeeds, and it scores every configured search. If you're not using AI scoring, drop that half and cron just `ingest.sh`.

---

## Documentation

- **[Configuration reference](docs/configuration.md)** — both config files, tasks, labels, viability config, auto-ghost, generic tasks with per-schedule labels
- **[Features](docs/features.md)** — web UI, grouping (matched-jobs & employer), status reference, fuzzy dedup, manual linking, viability scoring, auto-skip, importing existing applications, known limitations

---

## Project structure

```
jobsearch/
├── ingest.sh                # venv wrapper for lib/ingest.py (this is what cron calls)
├── rescore_viability.sh     # venv wrapper for lib/rescore_viability.py (cron calls this too)
├── run_app.sh               # venv wrapper for Flask
├── run_tests.sh             # hermetic pytest suite (run before committing)
├── model_pricing.json       # per-model API rates (+ optional model_pricing.local.json override)
├── lib/                     # the application itself — imported flat (`import config`), see CLAUDE.md
│   ├── app.py               # Flask web application (routes, schema migration, stats)
│   ├── ingest.py            # Apify ingestion: fetch, extract, fuzzy dedup, run summary
│   ├── rescore_viability.py # AI viability scoring driver (selection, auto-skip, promotion)
│   ├── viability.py         # shared scoring helpers (prompt_hash, score_job, location sub-call)
│   ├── reformat.py          # AI description→Markdown reformatting + integrity check
│   ├── ai_config.py         # shared [ai]/per-feature settings + token-cost accounting
│   ├── config.py            # config loader (every entry point goes through it)
│   ├── spend.py             # spend ledger: one row per billed AI call / Apify run
│   ├── resume.py            # resume extraction (.md/.txt/.pdf/.docx) for the scorer
│   ├── resume_store.py      # the resume library: store, index, adopt-a-path migration
│   ├── pricing_check.py     # pricing-page drift check (drives the live pricing test)
│   ├── fx_rates.py          # FX rates for the display-only USD-equivalent salary hover
│   ├── runlock.py           # single shared writer lock (serializes ingest vs. rescore)
│   └── templates/           # Flask templates (here because Flask looks beside app.py)
│       ├── base.html        # base layout, navbar, offcanvas preview, stats modal
│       ├── jobs.html        # main jobs table with filters and column picker
│       └── report_weekly.html   # printable weekly job-hunt-contact report
├── tools/                   # occasional one-offs, each with its own venv wrapper
│   ├── compare_scoring.py/.sh  # before/after scoring-stability check (run before a prompt edit)
│   ├── reprice.py/.sh          # recompute historical ledger costs from the pricing timeline
│   ├── preview_resume.sh       # print a resume exactly as the scorer will see it
│   ├── resumes.sh              # the resume library from the command line
│   └── make_screenshot.sh      # regenerate docs/screenshot.png from the mock golden (headless Chrome)
├── config.toml              # your local system config — only what you changed (gitignored)
├── config.toml.DEFAULT      # every shipped default, read by the app; yours is laid over it
├── config.toml.example      # starter for the keys you must supply (the setup page writes its own)
├── search.toml.DEFAULT      # shipped defaults for a search, laid under each searches/*.toml
├── search.toml.example      # worked example of a per-search file (searches/ is gitignored)
├── aggregators.toml.DEFAULT # the shipped job-board list, read directly (fork: aggregators.toml)
├── searches/                # one file per job search (gitignored)
├── requirements.txt         # Python dependencies
├── jobs.db                  # SQLite database (gitignored)
├── uploads/                 # attachment files under UUID names (gitignored)
├── TODO.md                  # known open issues and future ideas
├── docs/
│   ├── configuration.md     # full config reference
│   ├── features.md          # feature documentation
│   └── screenshot.png       # UI screenshot (used in README; captured from the mock golden)
└── tests/                   # hermetic pytest suite
    ├── conftest.py          # throwaway config/db setup; sample_db / sample_app_db fixtures
    ├── fixtures/
    │   └── sample_data.py   # deterministic fabricated dataset (all permutations)
    ├── snapshots/           # committed HTML goldens
    │   ├── jobs_all_flat.html
    │   ├── jobs_all_grouped.html
    │   └── mock_screenshot.html  # full page → source for docs/screenshot.png
    └── test_*.py            # unit + snapshot tests
```

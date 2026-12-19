# Job Search Tracker

A personal tool for ingesting job search results from multiple sources (via Apify) into a local SQLite database, and reviewing them through a Flask web UI.

![Job Search Tracker UI](docs/screenshot.png)

---

## How it works

1. Job postings come from two scrapers on [Apify](https://apify.com), each run as a saved
   **task** on a **schedule** in your Apify account:
   - **[fantastic-jobs/advanced-linkedin-job-search-api](https://apify.com/fantastic-jobs/advanced-linkedin-job-search-api)** — LinkedIn job postings
   - **[fantastic-jobs/career-site-job-listing-api](https://apify.com/fantastic-jobs/career-site-job-listing-api)** — career-site postings from 54+ ATS platforms (Greenhouse, Lever, Workday, Ashby, etc.)

   The app creates those tasks and schedules for you from its settings page. You don't need
   to configure anything on Apify's site.
2. While the app is running, it fetches each schedule's results a few minutes after it fires,
   dedupes them into a local SQLite database, and (with an Anthropic key) rates each new
   posting against your criteria.
3. You browse, filter, sort, and track your application status in the web UI.

---

## Prerequisites

- macOS, Linux or Windows. The test suite runs on all three on every push.
- Python 3.11 or later (3.11 introduced `tomllib`). Python 3.12+ recommended.
- An **Apify** account with an API token (below).
- Optionally, an **Anthropic** API key, for rating postings and tidying their descriptions.
  Without one, everything else works and postings arrive unrated.

> **Linux note:** On Debian/Ubuntu, `python3-venv` is a separate package and may not be installed by default. If `python3 -m venv .venv` fails, run `sudo apt install python3-venv` first.

> **Windows note:** Each `.sh` command below has a `.cmd` twin (`run_app.cmd`, `ingest.cmd`, …).
> See [Windows](#windows) for the few differences.

---

## Accounts and keys

Setting up these two accounts is the only work you do outside the app.

### Apify

1. Sign up at [apify.com](https://apify.com). The free plan includes $5 of usage a month.
2. In the Apify Console, go to **Settings → Integrations → API tokens** and copy your personal
   API token. The setup page asks for it and checks it.

The token needs to be able to create and update tasks and schedules, because that's how the
app sets up your searches. A personal token can.

**What it costs.** Both scrapers charge per job they return. LinkedIn starts at $1.50 per
1,000 jobs and career sites at $4.00 per 1,000. The total depends on how broad your searches
are and how often they run. Before the app creates a task, it shows the most jobs that task
can return in a day, so you can price it before confirming. Actual spend appears on the stats
page.

### Anthropic (optional)

1. Sign up at [console.anthropic.com](https://console.anthropic.com) and add credit under
   **Billing**. The API is billed separately from a Claude.ai subscription and doesn't work
   with no credit.
2. Under **API keys**, create a key. The setup page asks for it.

Rating costs a fraction of a cent per posting. Every call is recorded on the stats page.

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

On Windows, in a Command Prompt:

```bat
py -m venv .venv
.venv\Scripts\activate.bat
pip install -r requirements.txt
```

### 3. Start it and follow the page

```bash
./run_app.sh
```

(On Windows: `run_app.cmd`.) Open [http://127.0.0.1:5001](http://127.0.0.1:5001). (Port 5001 by default, because macOS
AirPlay Receiver occupies 5000. Use `./run_app.sh --port N` to change it.)

With no `config.toml`, the app opens on a four-step setup page instead of the jobs list. It
asks for:
- your Apify token, which it checks against Apify (this also fills in your username);
- an optional Anthropic key;
- your first search.

It writes `config.toml` and `searches/<id>.toml` for you and then goes live without a restart.
If you stop halfway, it picks up where you left off, because the config file is the only
progress record there is.

Everything it writes is editable afterwards from the settings page, and so is everything it
doesn't ask about.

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

The task named in `[[tasks]]` must exist in your Apify account. The settings page's Apify
tab can create it.

Add as many `[[searches]]` entries as you have distinct searches; each is scored under its own
criteria and the UI switches between them.

</details>

→ See **[Configuration reference](docs/configuration.md)** for all available options. Upgrading
an older install whose `config.toml` holds everything in one file? Run
`./ingest.sh --splitlenses <search_id>` — it splits the files and carries your existing jobs
and their statuses over.

### 4. Create your Apify task

If you don't have a task yet, leave the setup page's task field blank. Then open
**Settings → Apify**, describe the search (keywords, locations, how often), and confirm. The
app creates the task and its schedule in your Apify account and adds the feed to your search.
That tab also lists tasks you already have, and offers fixes for settings on them that would
miss jobs or bill more than they need to.

### 5. Let it run

That's all. While the app runs, it:
- fetches once at start if a schedule has fired since the last fetch;
- then fetches a few minutes after each of your schedules fires;
- rates whatever arrived.

A bar at the top of the page shows a run while it happens. The **Runs** page (the
circular-arrows button in the navbar) shows each run's output and lets you pause, stop a run, or start
a fetch or re-rating by hand.

A newly created task has produced nothing yet, so the list stays empty until its schedule has
run once.

---

## The app in its own window

If you'd rather not keep the app in a browser tab, it can open in a window of its own. Install
one extra package, once:

```bash
.venv/bin/pip install -r requirements-desktop.txt      # Windows: .venv\Scripts\pip
```

Then start it with `./run_desktop.sh` (Windows: `run_desktop.cmd`) instead of `run_app`.

- **Closing the window quits the app.** A fetch already in progress still finishes, and the
  next start catches up with one fetch. If a page has unsaved changes, it asks first.
- **Job postings open in your normal browser,** where you're signed in to LinkedIn and the rest.
- **Back, reload, find and zoom** are in the **Page** menu, with their shortcuts.
- **It keeps its own preferences.** Theme and column choices made in your browser don't carry
  over, but the window remembers its own.
- It uses port 5002, so it can run alongside `run_app`. Set `JOBSEARCH_DESKTOP_PORT` to change it.

### An icon for it, on a Mac

```bash
./tools/make_mac_app.sh
```

This builds `Jobsearch.app` in your own `Applications` folder (the one in your home folder).
Open it from Finder or Spotlight, and drag it to the Dock to keep it there.

It opens the copy of the app in this folder, so your data stays where it is and a `git pull`
still updates it. If you quit during a fetch, the Dock shows Jobsearch running in the background
until the fetch is done; let it finish. It only works on this Mac; if you move this folder, run the command again. If
the app can't start, it shows you why, and the details are in `~/Library/Logs/Jobsearch.log`.

### What it needs

It uses the web engine your system already has. On **Windows 10** that occasionally needs
Microsoft's free [WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/);
Windows 11 includes it. On **Linux** you also choose a toolkit: see the notes in
`requirements-desktop.txt`. The window is untested there, and the browser always works.

---

## Running without the app open

The app only fetches while it's running. If you close it, the next start catches up with one
fetch, so a laptop that's closed overnight loses nothing.

For a machine where the app isn't always running (or a headless box), you can use cron
instead. Set `enabled = false` under `[scheduler]` in `config.toml`, and add:

```
0 1,5,9,13,17,21 * * * /path/to/jobsearch/ingest.sh >> /path/to/jobsearch/ingest.log 2>&1 && /path/to/jobsearch/rescore_viability.sh >> /path/to/jobsearch/viability.log 2>&1
```

Use absolute paths, and quote them if they contain spaces. Each script changes into its own
directory, so relative paths in `config.toml` work. `rescore_viability.sh` only runs when
`ingest.sh` succeeds, and it scores every configured search. If you're not using AI scoring,
drop the part from `&&` onwards.

If a cron line and the app's scheduler both run, nothing breaks: they share a lock, so one
skips. But the app shows a notice naming the cron line to remove, because two things are
doing one job.

Windows has no cron, so there the app is the way to fetch unattended: leave `run_app.cmd`
running.

---

## Windows

It runs natively; no WSL needed. What's different:

- **Install Python from [python.org](https://www.python.org/downloads/windows/)**, not the
  Microsoft Store. The Store version redirects some of its files into a private folder, which
  makes where the database and logs end up hard to predict.
- **Use the `.cmd` launchers**: `run_app.cmd`, `ingest.cmd`, `rescore_viability.cmd`,
  `run_tests.cmd`. They're Command Prompt scripts rather than PowerShell ones, because
  PowerShell refuses to run unsigned scripts by default. From PowerShell, run them as
  `.\run_app.cmd`.
- **No cron.** Fetching unattended means leaving the app running. Closing its window stops the
  app. A fetch already in progress carries on to the end, and the next start picks it up.
- **Antivirus and Dropbox** can briefly lock a file the app is about to replace. It waits a
  moment and retries, which covers the usual case; if a save still fails with a permissions
  error, try again.

Support is new. Every push runs the full test suite on Windows and starts the app there,
which proves the parts that differ between systems: file locking, starting and stopping runs,
text encoding. But nobody has used it on a Windows laptop day to day yet. If something
misbehaves, please [open an issue](../../issues).

---

## Documentation

- **[Configuration reference](docs/configuration.md)** — both config files, tasks, labels, viability config, auto-ghost, generic tasks with per-schedule labels
- **[Features](docs/features.md)** — web UI, grouping (matched-jobs & employer), status reference, fuzzy dedup, manual linking, viability scoring, auto-skip, importing existing applications, known limitations

---

## Project structure

```
jobsearch/
├── ingest.sh                # venv wrapper for lib/ingest.py (the app runs it; or cron)
├── rescore_viability.sh     # venv wrapper for lib/rescore_viability.py (runs after each fetch)
├── run_app.sh               # venv wrapper for Flask
├── run_desktop.sh           # the app in its own window (needs requirements-desktop.txt)
├── tools/make_mac_app.sh    # build a clickable Jobsearch.app that opens it
├── run_tests.sh             # hermetic pytest suite (run before committing)
├── *.cmd                    # Windows twins of the .sh scripts above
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
│   ├── scheduler.py         # in-app scheduler: when to fetch, launching and watching runs
│   ├── desktop.py/.js       # the app's own window, and what a page needs inside one
│   ├── cronexpr.py          # next fire time of an Apify schedule's cron expression
│   └── templates/           # Flask templates (here because Flask looks beside app.py)
│       ├── base.html        # base layout, navbar, offcanvas preview, stats modal
│       ├── jobs.html        # main jobs table with filters and column picker
│       ├── runs.html        # the Runs page: run history, live logs, pause/stop/run-now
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

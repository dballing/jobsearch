# Features

## First run

Started with no `config.toml`, the app serves a four-step setup page rather than refusing to
start: your Apify token (verified, and your username read back from it), an optional Anthropic
key for rating postings, your first search, and a page saying what happens next. It writes both
config files for you and comes live without a restart. Started by `./run_app.sh`, the app then
fetches straight away and on every schedule after that (see
[Fetching and scoring](#fetching-and-scoring-the-runs-page)); started any other way, the last
page gives the commands and a cron line instead.

There is no progress marker anywhere — the config file *is* the progress, written credentials
first and search last, so "the config loads" means "setup finished" and stopping half way and
coming back resumes where you were. A saved credential is shown as saved, never rendered back
into a box you could accidentally post a mask from.

It is only for a config that will not load. With a working one it hands you to the settings
page instead. A config that loads but can never fetch anything — no token, or no search with a
feed — gets an app-wide notice saying so rather than an empty jobs table with no explanation.
With a token but no feed, the notice links straight to the settings page's Apify tab, which
can create a task and its feed for you.

See **[First run](configuration.md#first-run)** for the detail.

## Web UI

### Switching searches (lenses)

With more than one search configured, the navbar carries a lens picker. Up to **five** searches it's a row of buttons — the active one filled with that lens's own colour, the same one its rows carry in the "All searches" Search column — and above five it falls back to a dropdown, since a longer row wraps the navbar.

Either way each entry is badged with how many jobs are still `new` in that lens, e.g. `Europe TPM (143)`. A group of reposts counts as one job, as it is one row of the list, and it counts while any of its postings is still `new`. The badge is there so unreviewed work is visible from whichever lens you're in rather than only after switching to go looking for it. The **All** entry sums the others and opens the combined all-searches view: every lens at once, flat, each posting labelled with the search it belongs to (a job tracked under two searches appears once per search). Per-row edits there carry their own lens, but the page-wide actions — manual add, bulk-skip, [Catch up](#catch-up) — are hidden, since a selection there can span lenses. Switching lens drops the current filters and sort, and the choice sticks in a cookie.

A single search needs no picker, so none is shown.

### Filtering

- **Label** — filter to a specific search dimension (geography, role type, etc.), or show all.
- **Source** — filter to LinkedIn or career-site results only. Appears automatically when both sources are present.
- **Status** — see [Status reference](#status-reference) below.
- **Viability** — filter by AI viability score (High / Medium / Low / Unscored). Appears once any jobs have been scored.

### Searching

The search box matches job title and company. Multiple words are matched independently (each must appear, in any order); wrap a phrase in quotes (`"senior tpm"`) to match it as a unit. Matching is whitespace-insensitive, so a search built from a displayed title still finds its stored original even if that has irregular spacing. A plain **Search** keeps your current filters applied (search *within* the filtered set).

**Search all** runs the same term against **every** job with a clean slate — all statuses, default grouping and sort — so nothing is hidden behind your filters. This is handy when a job looks familiar and you want to find its potential duplicate to [link manually](#manual-linking), without losing your place. While in this mode a banner shows "your filters are paused"; click the **✕ / Restore filters** button (or run a normal search) to return to exactly the filtered view you came from. Your prior view is remembered in the URL, so linking a job (which reloads the page) doesn't lose it.

Two in-row shortcuts run a Search all seeded from a specific job, using the same paused-filters / restore mechanism — handy for hunting near-duplicates that fuzzy dedup missed:

- **🔍 next to a title** — find every job whose title matches that string, across all statuses.
- **🔍 next to a salary** — find every job with that identical salary band. An exact-matching comp range with slightly different descriptions is a strong missed-duplicate signal. (Shown only for real salaries — blank and `$0k–$0k` hourly-rate rows are skipped.)

In both cases you can match the duplicate and jump straight back to where you were.

### Grouping

Two independent **Group by** toggles in the filter bar control how rows are organised. Either, both, or neither can be active:

- **Matched-Jobs** (default on) — near-duplicate jobs (see [Fuzzy near-duplicate detection](#fuzzy-near-duplicate-detection)) are collapsed into a single expandable row. Click the ▸ chevron in the Location cell to expand the group and see each posting. Turn this off for a flat list of every posting.
- **Employer** (default off) — postings are grouped under a header row for each employer (the effective company name). Each employer section is collapsible via the ▾ chevron on its header, and the postings inside are indented and shown in a smaller font. With **Matched-Jobs** also on, the two nest: an employer section contains matched-job groups, which themselves expand to individual postings — a double-indent at the deepest level.

When grouping by employer, employer sections are listed alphabetically by default. A near-duplicate group whose postings span two slightly different company names is filed under just one employer (its alphabetically-first effective name) and shown whole.

### Columns and sorting

Click any column header to sort; click again to reverse; click a third time to return to the default. Sorting is case-insensitive.

When grouping by **Employer**, sorting works on two independent axes: the **Company** header re-orders the employer sections themselves (A→Z / Z→A), while every other column sorts the postings *within* each employer. Changing one does not reset the other.

Use the **⊞ columns** button in the filter bar to show or hide individual columns. Preferences are saved in `localStorage` per browser.

The **Per page** dropdown sets how many rows are shown per page — 25 (default), 50, 100, 200, or **All** (everything on one page; handy for Ctrl-F, slower on large result sets). When grouping by employer it counts employer sections per page. Changing it preserves your current filters and sort.

### Idle refresh

Leave the jobs list alone for 10 minutes and it reloads itself, keeping your search, filters, sort and page, so newly fetched jobs and scores appear without you asking. It waits while a dialog or job preview is open, or while there's text you've typed but not submitted. Expanded groups go back to their default state.

To refresh by hand, click **↻ Refresh** at the top of the page, left of the search buttons. It reloads the same way, as ⌘R / Ctrl+R would.

### Re-scoring after an edit

An edit that changes what the scorer sees (the employer, title, description, work arrangement, salary or location override, or an [unmask](#unmasking-an-aggregator-posting)) re-scores the job straight away, in every search it belongs to. The bar at the top says **Re-scoring the jobs you edited…** while it runs. When it finishes the list refreshes itself. If the job's preview is open, its score updates in place, and the list refreshes once you close the panel. Anything you've half-written is left alone: an open dialog or a search typed but not run means the new score waits for your next refresh.

It's the same scoring run the schedule does, limited to the edited jobs, so the same rules apply: a job that now scores below your auto-skip line is auto-skipped, and an auto-skipped one that now scores above it comes back as new. Some edits wait for the next scheduled scoring run instead:

- **More than 25 jobs at once**, such as renaming an employer with many postings. Each job is a billed call nobody confirmed, so the bar says how many jobs are waiting instead.
- **While a fetch or scoring run is going.** Edits made meanwhile are scored together, in one run, as soon as it ends. A fetch's own scoring usually gets to them first.
- **While scheduling is paused** on the Runs page, or when the app isn't running the scheduler, such as a second copy of the app on the same database.

### Status reference

| Status | Meaning |
|--------|---------|
| `new` | Freshly ingested, not yet reviewed |
| `skipped` | Not a fit — skip for now (set manually) |
| `autoskipped` | Automatically skipped by viability scoring (see [Viability → Auto-skip](#auto-skip)) |
| `bulkskipped` | Cleared in bulk by [Catch up](#catch-up) — buried **without being read**, at whatever viability. Distinct from both neighbours: `skipped` means you looked and passed, and an `autoskipped` job is promoted back to `new` whenever it rescores above the auto-skip threshold, which would resurrect a whole caught-up pile |
| `reviewing` | Opened but not decided yet |
| `deferred` | On the radar but not being acted on — e.g. a role you'd discuss with a recruiter while interviewing elsewhere, but aren't applying to in parallel. Counts as **Active** and keeps getting (re)scored, but the automations leave it alone: it is never auto-closed on expiry, auto-skipped on a low score, or reset on a description change. Clear it manually when it's no longer relevant. |
| `applied` | Application submitted |
| `rejected` | Rejected by employer |
| `ghosted` | Applied but never heard back |
| `interviewing` | Active interview process |
| `offered` | Offer received |
| `withdrawn` | You withdrew your application |
| `closed` | Posting expired or no longer active |

With **Matched-Jobs** grouping on, if all postings in a group share the same status, a group-level dropdown updates all of them at once.

**Applied date on a status change.** Changing status keeps the **Applied** date in step automatically. Moving into an *early* status (`new`, `reviewing`, `deferred`, `skipped`, `autoskipped`) means no application is outstanding, so it **clears** the date. Moving into any *applied-family* status (`applied`, `interviewing`, `offered`, `rejected`, `withdrawn`, `ghosted`) **stamps the current time — but only when the date is empty**, so a real application date is never overwritten by a later toggle (e.g. `applied → interviewing` keeps the original date). This means a job that reaches the applied family by any path (e.g. straight to `interviewing`, or back to `applied` after being cleared) always ends up with a date rather than sitting blank.

> **Tip:** If a job you've marked `skipped` (or that was auto-set to `autoskipped`) has its description updated by the employer, it is automatically reset to `new` on the next ingest run. These jobs display a ↻ icon next to their title.

### Previewing job descriptions

Click the &#9783; icon next to any job title to open a side panel with the full description and application history. The **View Job** button links to the original posting.

Descriptions arrive from feeds with inconsistent layout (hard wrapping, inline bullet glyphs, single-line walls). By default the panel applies a built-in heuristic formatter that reflows the text into paragraphs and bullet lists. Optionally, you can enable **AI reformatting** (`[descriptions]`, see [Configuration](configuration.md#ai-description-reformatting-descriptions)): at ingest time the model re-emits each description as clean Markdown, which the panel shows instead. It changes formatting only — a per-job content-integrity check rejects any output that altered the wording, and the panel falls back to the heuristic formatter whenever an AI version isn't available (feature off, API error, integrity failure, or missing libraries).

### Cover letter prompt

The preview panel also provides a **Cover Letter Prompt** button. Clicking it copies a ready-to-paste prompt to your clipboard containing the job title, company, location, salary (if known), and full description. Paste it directly into whatever AI chat session you use to generate cover letters — no manual copy-paste of the job description required. The button briefly flashes "✓ Copied!" to confirm the clipboard write succeeded.

The prompt also embeds **today's date** (read from your browser) with an instruction to date the letter with exactly that date — models have no reliable clock and otherwise routinely hallucinate the date on a generated letter.

### Company name override

When a job is posted by a third party (e.g. a job board or recruiting firm) rather than the actual employer, the ingested company name may reflect the posting agent rather than the hiring organization. To correct this, open the job preview and enter the real employer name in the **Actual company name** field below the meta bar, then press Save or Enter.

- The override replaces the displayed company name in the table and preview panel. The original name is shown in muted italic as "(via Original Name)" in the preview.
- In the main table, an asterisk (<sup>*</sup>) appears next to the company name when an override is active; hovering shows the original name.
- Both the original and override names are searched when using the title/company search bar.
- The cover letter prompt includes both names (e.g. "Company: Actual Co (advertised by Posting Agent)").
- Viability scoring sends the real employer to the AI, keeping the "posted via *Posting Agent*" note **only when the posting agent might be a recruiter/staffing firm** — for a recognized job board or aggregator (Ladders, LinkedIn, Indeed, …) the "via" is pure distribution, so it's dropped and the scorer sees just the employer. The scorer is also told to judge whether a role is a third-party contract/staffing arrangement **only from that note or explicit contract terms**, treating generic "our client" / vertical body-text boilerplate as neutral. Together these stop the model from mistaking an aggregator repost (e.g. a Netflix role relisted via Ladders) for a contract role.
- The override is cleared by deleting the field contents and saving. The original ingested name is always preserved.

**Canonical rename (change the underlying name).** The same editor has a checkbox, **"Change the underlying company name everywhere (adds a permanent alias)"** — off by default. With it checked, Save doesn't set a per-job "(via …)" override; instead it treats the typed value as the employer's real name and, in one step: (1) rewrites the scraped `company` on **every** job with that name, flagging each for rescoring and logging a `company_renamed` history event; and (2) appends the mapping to `[company_aliases]` in `config.toml` (with an `# Added YYYY-MM-DD via the jobs list.` comment) so future ingests normalize it too — that alias is what keeps the rewrite from reverting on the next re-scrape. The feed's original spelling is still preserved in each job's `raw`. Use this for a genuine variant spelling ("X, LLC" → "X"); use the plain override for a third-party "posted via" correction.

### Job title override

When a feed's title is mangled or generic (e.g. an aggregator's "Program Manager - Req# 12345"), open the job preview and type the real title in the **Title override** field below the meta bar, then Save or Enter.

- The override replaces the displayed title everywhere it's shown (table, grouped header, preview panel, cover-letter prompt) and is what viability scoring sees. The preview shows the original in muted italic as "(originally …)".
- In the table an asterisk (<sup>*</sup>) appears next to the title; hovering shows the original. Both the original and the override are searched by the title/company search bar, and column-sorting orders by the effective (override-aware) title.
- It's **per-job**, not fanned out across a matched group — postings in a group legitimately carry different titles, so each is overridden on its own. (Group headers still show one representative title with "(varies)".)
- Changing it flags the job for rescoring (the title feeds the AI prompt). Clear it by emptying the field and saving; the original scraped title is always preserved.

### Job description override

When a feed delivers the wrong or a partial description — most often a career-site (ATS) feed that ships only a short teaser while the full posting is rendered client-side (see [the partial-description flag](#auto-skip)) — you can paste the real, complete description from the employer's site. In the preview panel, under the description, click **Paste full text** (labelled **Edit pasted text** once an override exists) to open a dialog, paste the posting, and Save.

- The override replaces the feed's description **everywhere the description is consumed**: viability scoring (the scorer reads the pasted text, not the teaser), the preview panel, and the cover-letter prompt. The feed's original text is kept in the database and can be viewed ("Show the feed's original") or restored ("Revert to feed description").
- Saving it flags the job for rescoring, so the next run re-scores it on the full text. It also **clears the ⚠ partial badge and the auto-skip exemption** for that job — once you've supplied the complete posting, it's no longer judged on partial data and auto-skip applies normally.
- It's **per-job**, not fanned out across a matched group — a pasted posting is specific to the source it came from.
- Because the override is entered by hand (not AI-reformatted), the panel renders it with the heuristic formatter rather than the AI-cleaned Markdown (which was derived from the now-superseded feed text).

### Company website link

Ingest records the employer's own site in a `company_url` column, taken from the feed (preferring the real domain — LinkedIn's `linkedin_org_url` / careersite's `domain_derived` — and falling back to the source's `organization_url`, i.e. a LinkedIn/ATS company page). It's surfaced in three places:

- **Jobs table** — a box-arrow link-out icon next to the company name opens the site in a new tab.
- **Preview panel** — the company name itself is the link.
- **Weekly report** — the employer heading links to the site; the raw URL is also printed as plain text so a paper/PDF copy carries the address.

The icon/link only appears when a URL is known (~99.7% of listings; roughly 82% resolve to the employer's own site, the rest to a company page).

### Work arrangement override

The feed classifies each job's work arrangement (remote / hybrid / on-site), and that classification is sent to the viability scorer since remote status often decides fit. When the feed is wrong or absent — e.g. a recruiter confirms a role is hybrid though the posting reads on-site — the preview panel's **Work arrangement** dropdown overrides it (On-site / Hybrid / Fully remote / Remote-hybrid-if-near-an-office; blank uses the feed's value, shown as a hint). The override wins in scoring and flags the job for rescoring. It's per-job (not fanned out across a matched group).

The dropdown also carries two special flags for the geographic dead ends the feed and the location sub-call can't catch. Selecting either skips the AI location call and deterministically forces the score to **low**, with a reason that attributes the clamp to that specific manual flag — the same mechanism as an AI-assessed POOR geographic fit, just triggered by hand.

- **Remote (unsupported location)** — a role that genuinely is remote but only for residents of states/regions you can't be in. Such postings report a plain "Remote OK" and hide the restriction in an *implicit* list of eligible states rather than an explicit eligibility sentence, so the location sub-call rates the remote option a good fit and the job scores viable. (Observed: NVIDIA's "Senior Manager, Customer Program Management," remote only in CA/TX/WA.)
- **Feed location incorrect (unviable location)** — the feed's *location itself* is wrong, and the job's real location is one you can't work. Scrapers resolve ambiguous place names badly: "Washington, United States" becomes Washington DC when the job is in Seattle. Everything downstream — the sub-call's tier, the scorer's location factor, the row's displayed city — then reasons about a place the job isn't in, and no amount of AI judgment fixes false input data, so this flag records the conclusion instead of asking for a re-assessment. Use it only when the real location is *unviable*; if the mis-located job is still one you'd take, use the [location viability override](#location-viability-override) below instead.

### Location viability override

The positive counterpart to the two POOR-geography flags above: when you'd take a job at its stated location even though the geographic check would otherwise sink it, tick **Location viability: Acceptable (override)** in the preview panel (or, for a hand-entered job, the same checkbox in the [Add a job manually](#add-a-job-manually) dialog). This is the usual reason a job gets entered by hand at all — you're tracking it *because* you'd work it.

- When set, the job's geographic fit is forced to **ACCEPTABLE**: the AI location sub-call is skipped (no cost), and — because ACCEPTABLE isn't POOR — the job is spared the POOR→low geographic clamp, so the scorer judges it on scope/comp/industry without a location penalty.
- It's per-job (the assertion is about this specific posting/location, not a whole matched group) and, like the other overrides, flags the job for rescoring. Only "Acceptable" is offered — you're asserting the location is *workable*, not ranking it — and the override wins over either POOR-geography flag if a job somehow carries both.
- Untick it to clear the override; the next rescore returns the job to the AI-assessed geographic fit.

### Unmasking an aggregator posting

Some job boards repost other companies' roles under their **own** name and rewrite the description so the employer is never named — a posting reads `Haystack`, pays $200–220k, and describes "a retirement benefits fintech". The employer is on the aggregator's own job page, but nothing in the feed links to it: the LinkedIn scraper stopped returning apply URLs in June 2026, LinkedIn withholds the offsite apply link from anything not signed in, and matching by job title lands on the wrong employer (several companies post the same title). So the last step stays human — and only that step.

The boards ship with the app in `aggregators.toml.DEFAULT`, so this works out of the box and a board added upstream arrives on a `git pull`; `./ingest.sh --forkaggregators` hands you your own copy if you want to change the list (see [Configuration](configuration.md#aggregators-that-hide-the-employer-aggregators)). Then:

- Postings from a configured aggregator that **have no employer override yet** show a 👁 **masked employer** badge in the jobs table, and the toolbar gains a **Masked** filter so the backlog can be worked in one deliberate pass instead of being stumbled across. Both disappear for a posting once its employer is known — the badge is a to-do marker, not a permanent label.
- Open any posting from a configured aggregator and its preview panel gains an **Extract info** row: click *open posting* to reach the aggregator, copy the URL of the page that names the employer, paste it back, and press **Look up**. The app fetches that page and reads every field the patterns for that host know how to find. Unlike the badge, this row stays available **after** the employer is known, because the employer is not the only thing these pages carry.
- The lookup **writes nothing**. It lists what it found — each field with its value and what you currently have — and pre-ticks only the ones that would actually change something. You tick what to keep and press **Apply selected**. A bad extraction therefore costs a glance rather than a silent wrong value. If the configured patterns disagree with each other, that field is offered as a choice between the candidates and can't be applied until you pick one.
- **Employer** (`company_actual`), **job title** (`title_actual`) and the **application link** (`application_url`, see [below](#the-links-behind-a-listing)) can be applied today. The title is worth having because aggregators rename roles — a job fed to the app as "Creative Project Manager" is "Senior Creative Project Manager" on its own page, and the title is one of the things the viability scorer reads. Anything else the config extracts is listed as *"found, nowhere to put it yet"* rather than silently dropped.
- Applying does three things in one step: each field is written exactly as a hand edit would be (flagged for rescoring in every lens, recorded in History); the employer **fans out** to any grouped sibling that carries the same aggregator and has no override of its own, so one lookup clears all the duplicate copies of that repost; and the posting becomes its **group's canonical** listing, so the better data is what the jobs table actually shows for the group. The promotion is reversible from the same panel.
- **Aggregators chain.** A Haystack posting's apply link can land on **Dice**, and only the Dice page finally names the employer. That works as-is: the extraction rule is picked from the **URL you paste**, not from the posting's own employer, so pasting a Dice URL onto a Haystack posting reads it with Dice's patterns. What's refused is storing one middleman's name as another's employer — if a lookup comes back holding `Dice`, the row says so and tells you to follow the next hop instead of offering it. (Any other field found on that same page, like the title, still applies normally.) The History note names the hop: *(extracted from dice.com (via Haystack))*.
- A posting whose employer override is **itself an aggregator** still counts as masked — it keeps the badge and stays in the **Masked** filter. Otherwise a half-followed chain would look finished and quietly drop out of the one view meant to surface unfinished work.
- History distinguishes the two routes: a value read off a page records *(extracted from haystackapp.io)*, a hand-typed one records nothing extra. Months later that is the only record of how much to trust the value — a name a human typed carries their judgement, a machine-read one carries whatever the page said that day. A fanned-out sibling records both hops.
- The resulting row displays `Human Interest (via Haystack)`, the ordinary [company name override](#company-name-override) presentation.

Only the fetch is automated; finding the URL is not, and the app never guesses an employer it could not read directly off a page.

### The links behind a listing

A LinkedIn listing hides two addresses worth keeping, and every job's preview panel has a **Links** row for them:

- **Posting URL**: the page LinkedIn's **Apply** button opens. Usually an aggregator's page, or an employer's own posting on a site no career-site feed covers.
- **Application URL**: where the application form itself is. Sometimes that's the same page; sometimes it's one click further in, as when the posting is on an aggregator and offers "apply on the company's site".

Paste either into its box and press **Save**, or press **Clear** to remove it. This works on **any** job, not only an aggregator's, and a successful lookup ([above](#unmasking-an-aggregator-posting)) fills in the posting URL for you with the page it read. Where an aggregator's page links straight to the employer's own posting (Workog's "Apply on Pinterest's site"), the lookup also offers that as the **Application link**, with a box to tick like the employer and title. Where the page's link only goes through the aggregator (Haystack's "Or apply on the company's site" is its own expiring redirect), the lookup says so and stores nothing; click through and paste where it lands.

- **Where the links show.** The job title always opens the **LinkedIn listing**, so you can always tell where a click goes, and the listing is where the job's own state lives (closed, reposted, "you applied"). Each stored link adds a small icon beside the title: ↳ for the posting and ✈ for the application. At a glance you can see which jobs you've already looked behind. In the panel, the Links row lists every address with its site, plus an **Apply** button that opens the furthest one known: the application, then the posting, then the listing.
- **The weekly contact report** names the same address for each role: the application if you stored one, then the posting, then the listing. That's where you actually applied, which is what the report is evidence of.
- **What's cleaned and refused.** `utm_*` tracking parameters are removed. Nothing else is: a parameter that looks like tracking but turns out to be needed would leave a link that no longer opens the job. A LinkedIn address is refused in either box, because the listing is already stored. An application link on an aggregator's own site is saved but with a warning, because it's usually a redirect that expires. Haystack's "Or apply on the company's site" link is one, and is broken within hours.
- **Copies of one listing share their links.** As with the employer, a link fans out to grouped copies of the same aggregator listing that have no link of their own, and clearing it takes it back off only the copies that got it this way.
- Neither link affects scoring, so saving one never triggers a re-score, and neither is checked by `reject_domains`.

### Company name normalization

Feeds spell the same employer inconsistently (e.g. "Sirius XM" vs "Sirius XM Radio"). The optional `[company_aliases]` config table maps variant spellings to one canonical name, applied automatically at ingest — so the stored value, and therefore grouping, employer search, viability scoring, and display, all use a single consistent name. See [Configuration](configuration.md#company-name-normalization-company_aliases).

- Matching is **case-insensitive** and **exact** on the whole company field (after trimming whitespace) — not substring or fuzzy.
- Applied to **newly ingested and re-seen** jobs only; a job already stored under an old spelling is normalized the next time its posting reappears in a feed (there is no bulk rewrite of existing rows).
- Aliases are not chained: map every variant directly to the final name.
- Each rewrite is recorded in the job's **History** as a `Company normalized: <feed name> → <canonical> (auto)` entry, so there's an audit trail of what the feed originally said and when it was canonicalized.
- This is distinct from the per-job **Company name override** above. Normalization canonicalizes the *feed's* spelling for everyone via config; the override manually corrects a single posting (e.g. a recruiting firm shown instead of the employer). They stack — an override's muted "(via …)" original reflects the normalized feed name.

### Salary override

The upstream feed extracts salary with its own AI, which sometimes misses a figure that is stated in the job description. To fill it in (or correct a wrong value), open the job preview and enter the annual **Salary override** min and/or max below the meta bar, then press Save or Enter. Inputs accept plain numbers, `$`/commas, or a `k` shorthand (e.g. `120k` → 120000).

- The override wins over the feed value everywhere salary is shown, sorted, or matched (table display, the Salary column sort, and the exact comp-range search icon).
- It is **shared across the matched group** like notes/attachments: the same role across locations shares one salary, so saving fans the value out to every current posting in the group (and each keeps its own copy if the group is later split). Every member's History records the edit.
- In the main table, an asterisk (<sup>*</sup>) appears next to an overridden salary; hovering shows the feed's original value (or notes the feed had none).
- Either bound may be left blank (e.g. a minimum-only "$120k+"). The override is cleared by emptying both fields and saving; the feed value then shows again.
- Setting or clearing an override flags the job for re-scoring (see [Viability scoring](#viability-scoring)), since compensation feeds the candidate evaluation.

**Currency.** Salaries are shown in the currency the feed reported (`€`, `£`, `$`, …); a currency without a dedicated glyph shows as its code (e.g. `CHF 120k`), and a posting with no currency defaults to `$`. The same currency also reaches the viability scorer, so a €/£ role is comp-judged in its real currency rather than mislabeled as dollars. Next to the salary-override fields is a **currency selector** for correcting a feed that stamped the wrong currency (e.g. a euro band tagged USD). It's independent of the min/max band — you can change just the currency and leave the numbers as-is; leaving it on "feed default" keeps whatever the feed reported. The stored/displayed figure is never rewritten into dollars: `€100k` stays `€100k`. Like the band, the currency override is per-lens, fans out across the matched group, records in History, and flags a re-score.

**USD equivalent on hover.** A non-USD salary (table rows, grouped rows, and the preview panel) carries a dotted underline; hovering shows an approximate USD figure, e.g. `≈ $130k – $160k USD`. This is display-only — the underlying value stays in its real currency and the scorer still judges it in that currency. Rates come from a free public FX endpoint, cached on disk for 24h (fetched at most once a day) and fail-soft: if rates can't be fetched and nothing is cached, the salary simply shows with no tooltip. The `≈` is a reminder that it's a daily-rate approximation, not a booked conversion, and a currency with no available rate gets no tooltip rather than a wrong number.

### Notes

The preview panel has a **Notes** box for free-text notes about a role (recruiter contacts, follow-ups, impressions). Notes are **shared across the matched group**: saving writes the same text to every current posting in the fuzzy-match group, and editing any posting updates the whole group. Each posting keeps its own copy, so if the group is later split they all retain the note. Every member's History records the edit (the posting you actually typed on reads "Note updated"; siblings read "Note updated (on a grouped posting)").

### Attachments

The preview panel also lets you attach **files** to a job — cover letters, documents shared during interviews, etc. Files are stored on disk under UUID names (in `uploads_dir`, see [Configuration](configuration.md)); the real filename and metadata live in the database, and downloads serve the original filename.

- Attachments are **shared across the matched group** like notes: uploading links the file to every current posting in the group.
- Each file shows its name (click to download), size, and a **×** to remove it from the current posting.
- Removal is **reference-counted**: removing a file from one posting only unlinks it there; the physical file is deleted only once no posting references it anymore. So if you attach a file while jobs are grouped, then later split them, removing it from one job leaves the others' copies intact.
- Max upload size is 25 MB per file.
- The `uploads/` directory lives outside `jobs.db`, so back it up separately from the database.

### Bulk-skip low-viability jobs

When any `new` jobs on the current page have a `low` viability score, a **Skip N low & new** button appears in the filter bar. Clicking it confirms and sets all matching jobs on that page to `skipped` in one action.

### Catch up

For when you're hundreds of postings behind: **Catch up (N)** sets every `new` job matching the **current filters** to [`bulkskipped`](#status-reference) — declaring backlog bankruptcy rather than judging each role.

- **It is filter-scoped, not page-scoped.** Unlike the bulk-skip button beside it, the count and the action cover every matching posting across all pages. Narrow the set first and the action narrows with it: Status filters don't matter (catch-up always acts on `new`), but **Viability**, **Label**, **Source**, the text search, and the comp-range search all do. So `Viability: Medium` → **Catch up** buries the mediums and leaves every `high` for a human look.
- **It only ever touches `new`.** Jobs you've moved to `reviewing`, `deferred`, or anything in the applied family are left alone, even when the active filter (e.g. **Active**) would otherwise include them.
- **The count is checked before it writes.** If a scheduled ingest changed the backlog while the page sat open, the action is refused with the new number and nothing is changed — reload and confirm the real figure.
- **Nothing is lost.** The pile has its own **Caught up** status filter, so pairing it with `Viability: High` mines it for anything that deserved a second look. A caught-up job whose description is later rewritten by the employer is automatically reset to `new` on the next ingest, same as a skipped one.
- Scheduled rescores skip `bulkskipped` jobs, so a buried pile costs nothing to keep. `./rescore_viability.sh --status bulkskipped` scores it deliberately if you want to.
- Hidden in the combined all-searches view (a filter there can span lenses, so there's no single lens to write to) and when the backlog is empty.

### Add a job manually

The green **Add job** button in the toolbar opens a form for jobs that didn't come through an Apify feed — e.g. an application you submitted directly. **Title** and **company** are required (validated client- and server-side); everything else is optional: location, status, applied date, job/apply URLs, salary min/max/currency (the `k` shorthand works), posted date, labels, description, and notes. The **Applied at** field has a **Now** button that fills it with the current date and time. The form is cleared each time the dialog opens, so a previous entry never carries over.

Manually added jobs get `source = manual` (shown as "Manual" and filterable once one exists) and a `manual_`-prefixed id. A **Score viability now** checkbox scores the job inline; unchecked (or when AI is disabled/unconfigured — which surfaces a note), it starts unscored and the next scheduled rescore evaluates it. A **Location viability: Acceptable** checkbox sets the [location viability override](#location-viability-override) at entry time, so the inline score treats the location as workable. An applied-family status with no explicit applied date stamps the current time so the [weekly contact report](#weekly-contact-report) picks it up.

### Company hotlist

Employers you're especially keen on can be **hotlisted** so their fresh openings stand out. In the preview panel, click the **Hotlist ☆** star next to the company controls to toggle the employer on/off the list (workspace-wide, stored in the DB; matched case-insensitively on the effective company name).

While a hotlisted employer has a job in an **actionable** state — `new` or `reviewing` — that row is given a soft warm background tint in the jobs table (across flat, matched-group, and employer-grouped views). Once the job moves on (applied, rejected, etc.) it reverts to the normal look, so the highlight only ever flags employers with something new to act on.

### Weekly contact report

The calendar-week icon in the navbar opens `/report/weekly` — a printable record of job-search **contacts** in a Sun→Sat week (local time), intended as on-demand evidence of job-search activity for Virginia unemployment.

A "contact" is an actual exchange with an employer:

- the **application** you submitted (sourced from `applied_at`), and
- a **status change** that reflects engagement: `interviewing`, `offered`, `rejected`, or `withdrawn`.

`ghosted` is deliberately **excluded** — it's auto-inferred silence (the absence of a response), not a contact event. A role appears if it had any such contact in the week; matched-group duplicates collapse to one entry. Entries are grouped by employer and show the title, application URL, applied date/time, and each in-week contact's date/time.

**Applications only by default.** The report opens listing just the applications you submitted that week — the figure a claim usually turns on. Tick **Show all activity** to add the follow-up contacts (interviews, offers, rejections, withdrawals); doing so can also add *employers*, since a role whose only in-week contact was a follow-up is absent from the default view entirely. The default never hides anything quietly: when there are follow-ups to show, the summary line says how many are being withheld. (That note is on-screen only — it names a checkbox, so it isn't printed.)

**The week it opens on is the prior complete week**, not the current one — "what did I do last week" is the usual question, and the current week is partial by definition, so defaulting to it invites printing a report that's missing days. The bare `/report/weekly` URL means last week; **This week** is a separate button for checking in-progress activity.

**Copy buttons for form-filling.** A clipboard icon sits beside every employer name and job title; clicking it copies that text verbatim, for pasting into an unemployment claim form. The icon turns into a green check for a moment to confirm. Titles get one too — Virginia's form doesn't ask for them, but other states' do. The icons are screen-only (never printed), and are omitted where a posting has no name to copy.

Navigation: previous/next week, a date picker, **Last week** (back to the default), and **This week**. The picker shows the whole week as a range (`11/22/2026 – 11/28/2026`) rather than just its first day, which read ambiguously as either end. The **Print** button (or your browser's print/Save-as-PDF) hides the app chrome and prints just the report. Weeks are bucketed in the **server's local timezone**, so evening activity isn't misfiled into the next UTC day.

---

### Stats modal

The bar-chart icon in the navbar opens the stats modal. It looks the same wherever you open it: **one tab per search lens, then All lenses**. With a single search, that's just the lens tab and All lenses.

- **A lens tab** (named for the search): totals, counts by status / viability / label, application-pipeline timing, viability by day (with its label filter), and 7-day ingest activity, all for that lens. Any lens can be viewed from here without switching lenses in the navbar.
- **All lenses**: [cost](#cost), with every search side by side. It stays a separate tab even with one search, because its content isn't part of a lens tab.

The modal opens on the lens you're viewing, or on **All lenses** from the "All searches" view. Each tab loads its data the first time you select it, and switching back to a tab you've already opened doesn't refetch until the modal is closed and reopened.

### Cost

The stats modal's **All lenses** tab shows what the job hunt costs — Anthropic calls and Apify scraping — from one ledger (`spend_ledger` table). Each entry records a USD cost tagged with the lens, and where possible the job, that caused it:

| Spend | Recorded when | Charged to |
|-------|---------------|------------|
| Viability score | every scoring call (rescore batch or the manual-add "Score viability now") | the lens being scored |
| Location sub-call | every real call (a within-run cache hit is free and not recorded) | the lens being scored |
| Description reformat | every real AI call during ingest (exact-match cache hits are free) | the lens whose ingest triggered it; a later lens picking up the same posting gets it free |
| Apify run | every ingested run, from the `usageTotalUsd` already on the run object (no extra API call) | split evenly across the items the run returned; see below |

AI calls that were billed but returned an unusable reply are counted too. `compare_scoring.py` is a dev harness and stays read-only (not recorded).

**How an Apify run is split.** Every item the run returned takes an equal share, *including* re-sightings of postings already known — watching for changes is precisely what the run paid for, so a posting that stays listed keeps accruing a little. Two cases have no job to charge: items that produced no row (skipped ATS duplicates) and runs that returned nothing at all, which on a frequent schedule is most of them. Their share goes to one **unattributed row per lens per day**, so the lens total stays exact while per-job figures stay honest. If two lenses ingest the same run (a shared task with no schedule scoping), the charge is split between them, since Apify billed it once.

It covers every lens at once, and the row for the lens you're viewing is highlighted, so lenses can be compared side by side.

- **Spend is additive.** A job scored three times contributes three calls, each on the day it ran. A prompt edit that re-scores everything is real money and shows up as such.
- **Total**: all spend in the lens, AI and Apify together — hover it for the split between the two. The muted line under it splits the **AI** half into **initial** (the first call of each kind for a job in that lens) and **tuning** (every later call of that kind — prompt edits, version bumps, `--force`). The split explains a high total without changing it.
- **Per applied**: total spend ÷ the number of **tracked** jobs in the lens whose status is in the applied family (applied, interviewing, offered, rejected, ghosted, withdrawn). "Tracked" means the job has ledger spend in that lens *and* you applied to it on or after the day tracking began. Both halves matter: a job you applied to months ago picks up a ledger row the moment it's rescored, and counting it would divide today's spend by an application whose own cost was never recorded — deflating the figure just as a backfill would.
- **Per High**: total spend ÷ tracked jobs currently rated High (and scored since tracking began).
- **High / Medium / Low / Other**: spend grouped by each job's **current** rating in that lens. A job scored High and later rescored Low files all its spend under Low. Other = unscored or failed jobs, plus the unattributed Apify rows.

**Window toggle — All time / 90d / 30d.** All time is the absolute cost of finding these jobs. The trailing windows show the running cost lately, so up-front tuning spend ages out once a lens settles:

- spend = everything recorded in the last N days (including rescores and re-scrapes of older jobs);
- per applied = that spend ÷ tracked jobs whose **applied date** falls in the window. It's a rate, so a batch of recent jobs you haven't reviewed yet doesn't inflate it;
- per High = that spend ÷ tracked High jobs first scored in the window;
- initial vs tuning is still decided by each job's whole history.

**Charts:** daily spend stacked by lens (last 30 days), and a **trailing 30-day cost per application** line per lens over the last 90 days, for watching a lens settle after tuning. A day with no applications in its window is a gap, not a zero. A lens's line starts only once it has 30 days of tracking, because a partial window would understate spend.

Notes:
- Days are UTC, like the other stats charts.
- AI costs are **estimates** from `ai_config.MODEL_PRICING`, priced when the call was made (a later price change doesn't rewrite history). They won't match the Anthropic invoice to the cent. Calls on a model with no pricing data are flagged as understating the total. Apify figures are that platform's own reported charge for the run.
- **Nothing is backfilled, deliberately.** Apify keeps run history, so past runs *could* be imported — but the jobs they found have no AI cost recorded, so importing them would load long-idle jobs with scraping cost they never had scoring cost for, and every cost-per-job figure would be skewed. Tracking therefore starts from the first recorded call, and the tab says so until then.
- Ingest prints its Apify charge per task and for the whole run, mirroring the AI token-cost lines.

### Settings page

The gear icon in the navbar opens **`/settings`** — everything the app is currently
configured with, laid out as labelled fields with plain-English explanations, so you don't
have to open a TOML file to find out what it's doing.

**One tab per config file.** "Shared settings" is `config.toml`; after it comes one tab per
search, carrying that search's own colour — the same hue its rows have in the All-searches
view and its tab in the stats modal. Each tab opens by naming the file it shows and when that
file last changed, so "which file do I edit for this?" is answered next to the setting rather
than in a separate index. The chosen tab is remembered in the address bar (`#lens-<id>`), so
a reload during a save-and-refresh loop lands you back where you were, and a tab is a link you
can send someone.

**The Apify tab** (`#apify`) is the exception to one-tab-per-file. It shows your Apify account
rather than a config file: each task, the schedules that run it, their regions, labels and
windows, and which searches read it. It reports how each one differs from the standard setup,
with an **Adopt** button where the fix is safe (each fix saves the old version first). It can
also create a new task and schedule, and add the feed that reads them, in one go. See
**[Creating and adopting Apify tasks](configuration.md#creating-and-adopting-apify-tasks-the-apify-tab)**.

**Editing.** Change what you like and a save bar appears at the foot of the tab, counting
your unsaved changes. **Save changes** writes that one file and keeps the version it replaced
alongside it as `<name>.backup`. The app picks the save up by itself — no restart. You can
still edit the files by hand in any editor; the page and the files are two views of one thing.

A few things the page does on purpose:

- **A value you didn't set still shows.** A field marked `default` or `inherited` renders the
  value actually in effect, so you can see what you'd be changing. Saving without touching it
  writes nothing — those values stay unset, and keep tracking the shipped defaults.
- **"Reset to the shipped default"** appears under any setting your file declares. It deletes
  the line rather than blanking it, which is what resetting means once the defaults live in
  their own file.
- **A credential's box starts empty.** Its current value is shown masked beside it, read-only,
  with the reveal button. Leaving the box alone keeps the key; type a new one to replace it, or
  **Clear** to remove it. The masked form is never accepted as a value — pasting it back would
  write `sk-ant-••••••••abcd` into your config and destroy the key.
- **An edit that changes how a search is scored asks first**, with a count and a price:
  "this changes how Mid-Atlantic TPM is scored, so 110 jobs will be re-scored on the next
  scheduled run — about $1.03 at your recent average of $0.0094/job". The count comes from your
  database and the rate from your own spend ledger; if there's nothing to average, it says so
  rather than guessing. It also names the auto-skipped pile it *isn't* including.
- **If the file changed underneath you** — a cron run, a hand edit, another tab — the save is
  refused and asks you to reload, rather than overwriting what the other edit did.
- **Nothing is written unless the whole file still loads.** The candidate file is re-parsed by
  the same loader the app starts with, and compared against the live config key for key: if it
  would change anything you didn't ask for, the save is refused and the file is untouched.

`db_path` and `uploads_dir` work differently, because changing either has to move data rather
than just a setting. Each has a **Change where … lives…** button instead of an editable box.
It opens a dialog: type the new path, press **Check**, and both options appear together —
**bring my data with it** and **start fresh there** — each with what it would actually cost on
this install (how many attachment files would travel, whether the path already exists, how many
records already point at files that are missing). Neither is the default, and there is no way
to get one by dismissing the other: getting this wrong either strands every attachment record
or silently serves an empty database, and both look fine until you go looking for something.

What it does for you:

- **The database** — takes the writer lock first, so an ingest or re-score running right now
  blocks the move rather than racing it; folds the write-ahead log back into the file so
  there's one file to move, not three; then moves it and updates the setting. *Start fresh*
  creates a new empty database and leaves the old one exactly where it is, naming the path so
  you can point back.
- **The attachments** — moves the files your attachments actually reference (a stray file
  nothing is tracking stays put), refusing up front if any name already exists at the
  destination. *Start fresh* says how many records will point at files that are no longer
  there, and where the files remain.
- **Use the default** — a third option, offered only when the key is actually in your file.
  It sets the path to the standard location (`jobs.db` / `uploads`) — **written out, not left
  blank**, which is the one way these two differ from every other setting's *Reset*. If the
  default names the same file your data is already in (`/Users/me/src/jobsearch/jobs.db` and
  `jobs.db` are the same bytes when the app runs from the repo root), that's a pure
  re-spelling: nothing moves, nothing restarts. If it names a *different* file, setting it
  would point the app at an empty `jobs.db` it would happily create, so the button is disabled
  and the dialog says to enter that path and choose move-or-fresh explicitly. The app works
  out which case you're in — by resolving both paths the way SQLite would — rather than asking
  you to.

### Why these two paths are always written down

`db_path` and `uploads_dir` ship with defaults like everything else, but they're the only
settings the app writes into *your* `config.toml` on its own. Everywhere else, leaving a key
out is the healthy state: it means "follow the shipped default", and when that default is
retuned upstream you get the improvement on your next `git pull`.

These two name **where your data is**, and that makes absence a trap. An install that never
wrote them down keeps no record of the old value — so if the shipped default ever changed,
the app would simply start looking somewhere else, create an empty database there, and serve
every page as though nothing had happened while every job, status, note and attachment sat at
the old path with nothing pointing at it. No prompt, and not even the restart banner, because
from the config's point of view nothing was edited.

So the first `./ingest.sh` or `./rescore_viability.sh` after an upgrade writes the current
value into your config and says so:

```
NOTE: basics.uploads_dir was not set, so it followed config.toml.DEFAULT. Written into
      your config at the current value so a future change to the shipped defaults cannot
      move your data.
```

Nothing about how the app behaves changes — it writes the value the config already resolved
to, and refuses if that turns out not to be true. The web UI shows a notice with a **Write it
down** button rather than editing your config during a page load, and skips the notice
entirely for a path that `JOBSEARCH_DB` already overrides, where writing the file would fix
nothing. Every relocation records its destination for the same reason, even when you move
back to the standard location.

Either way the app keeps working afterwards — no restart, because the move is a thing the app
did rather than a setting that went stale underneath it. (The restart banner still appears if
you edit one of those paths by hand in the file, which is a different situation: the data
didn't move.) If one of them is being set by an environment variable, the move is refused
rather than half-done, since the file value would never take effect.

What it covers:

- **Your accounts** — whether the Apify and Anthropic credentials are set, each masked to a
  vendor prefix and its last four characters. A **reveal** button fetches the full value on
  demand; it is never written into the page, so a screenshot or a saved copy can't leak it.
- **Default AI settings** — which model the AI features use and how hard it thinks, unless a
  search or a feature overrides it. Kept apart from the credentials above: those are
  paperwork, these are two real decisions about how your jobs get judged.
- **One tab per search** — its internal id (with a warning never to rename it), what it's
  looking for (the candidate and location prompts as *you* wrote them, not with your resume
  folded in), its reject lists, its feeds, its label names, and its file as raw text. The
  feeds table shows every key of each `[[tasks]]` entry: where the label comes from (a static
  one, or the run-input field it's read from, with the static value shown as the fallback it
  actually is), which schedules it accepts runs from, and any per-feed override of a global
  setting. A key the table has no column for is listed verbatim rather than dropped — so a
  setting can't be in the file and absent from the page, and a mistyped key shows up instead
  of looking like nothing at all.
- **Feeds**, in each lens tab — **editable**, a row at a time. **Edit** opens the row's fields
  below it, **Remove** takes the feed out, and **Add a feed** opens the same form empty. The
  task and schedule boxes offer your Apify account's real names as you type (see below), and
  the per-feed overrides are three-way — *on*, *off*, or **left to the shared setting**, which
  is not the same as off: these override a global, so pinning one to "off" would hold the feed
  against a global you might later change.
  Two things it refuses. **A second feed for a task this search already pulls from**, because
  the two would share one ingest history — whichever runs first marks the other's runs as
  seen, and the other never sees a job again, silently, every cycle. (To spread one search
  across sibling Apify schedules, put both schedule names on the existing entry; the field
  takes several.) And **a task your Apify account doesn't have**, which it asks about rather
  than blocking: a feed naming a task that isn't there fetches nothing, for ever, with no
  symptom but missing jobs — but the listing can be up to a day old, so if you created the
  task five minutes ago, say yes.
  Removing a feed removes the *source*, not its results: jobs it already brought in keep their
  status, label and scores, and the ingest bookmark survives too, so adding it back resumes
  where it left off instead of re-importing the backlog.
  Adding one offers **"only jobs posted from now on"**, ticked by default — it marks that
  Apify task's existing runs as already seen, so the first ingest doesn't import its whole
  history. It belongs to the *feed*, not the search, since a feed is the only thing that has a
  backlog. If it can't be done (an ingest is running, or Apify is unreachable) the feed is
  still added and the page gives you the `./ingest.sh --seed <search>` command to run later.
- **Adding a search** — the **+ New search** tab at the end of the tab bar. It is a lens tab
  for a search that doesn't exist yet, asking its questions in the order they actually come up:
  1. **What to call it** — the **internal name** (permanent: it names the file and tags every
     job the search tracks) and the **display name** the picker and tabs use.
  2. **Where jobs come from** — its first feed, using the same fields the live feed editor has.
     You can leave it for later, but a search with no feed never receives any jobs, so it
     needs one eventually; once the search is saved its own tab is where feeds get added,
     changed and removed.
  3. **Scoring**, and then **what you're looking for** — the criteria appear once scoring is
     switched on, since with it off there is nothing to fill in: the search still collects and
     groups postings, it just doesn't rate them. **About you, and what you want** is badged
     `required` there, and **Locations where you'll work** carries the lightbulb that says it's
     strongly recommended.

  Everything you fill in becomes the search's own file the moment you press **Create this
  search**, so there's nothing to go back and fill in afterwards. Anything you leave alone
  writes no line at all and keeps following the shipped default, exactly as on any other tab.
  Two files are written — the search's own, then the `[[searches]]` entry in `config.toml`
  that points at it — and neither is written unless both would load, so a half-created search
  isn't a state you can end up in. An existing file of that name is never overwritten; that's
  someone's prompt.
- **Removing a search** — at the bottom of that search's own tab, since a tab is a file and
  this is what takes the file away. It is offered only when there is more than one search: the
  `[[searches]]` manifest cannot be empty.

  **Nothing stored is deleted.** Every job, score, note, applied-date and spend record keeps
  the search's id, so putting the `[[searches]]` entry back restores it exactly — including
  where each feed had got to, so it resumes rather than re-reading its whole backlog. The
  dialog states, from your actual database, how many jobs it tracks, how many of those no
  other search tracks (those are the ones nothing will show while it's gone), how many you had
  applied to, and how much recorded spend it carries. A search that still tracks jobs needs an
  explicit confirmation; one that holds nothing goes in a click.

  You choose what happens to the search's own file:
  - **Keep it** (the default) — putting the search back in `[[searches]]` restores criteria,
    feeds and label names unchanged. The id stays taken, so you can't create a *new* search
    under it.
  - **Move it aside** — renamed `<id>.toml.backup`, which frees the id. The stored rows still
    carry that id, so a new search created under it later picks them all back up.

  What it won't do is forget the jobs. Deleting those is a different question with a different
  answer (what becomes of a posting no other search tracks, of its attachment files, of a
  duplicate group whose lead posting would go), and the spend records are what every
  cost-per-application figure is computed from. See `TODO.md`.
- **Label names**, in each lens tab — the short code a feed stamps on its jobs, and what the
  filter bar shows instead. Editable the same way: change a name and **Save**, **Remove** one,
  or add a new code and name. Removing a name changes no job — those jobs just show the raw
  code again, which is why this one needs no confirmation.
- **What your Apify account actually contains.** The app lists your tasks and schedules (a
  free read, cached for a day) and uses it three ways: to offer real names as you type, to ask
  about an unknown task name, and to mark a feed that can't be working — a schedule that is
  **switched off** in Apify, one that doesn't exist, or one that doesn't run that task. Those
  appear in the same "— inactive: …" wording as any other setting that's configured but can't
  do anything. The `config.toml` tab also lists tasks **no search is reading**, stated as
  information rather than a warning: a task nothing reads is as likely to be a retired region
  as a mistake. With no API token or no network there's no listing, the boxes are plain text,
  and the page says so — a typo can't be caught there, so it tells you that up front.
- **Employer name corrections**, in the `config.toml` tab — which feed spelling maps to which
  stored name. This one is plain data you own, so it's **editable row by row**: type a pair and
  **Add**, or **Remove** one you no longer want. The app also adds to it every time you rename
  an employer in the jobs list. A correction governs what *arrives*, so removing one leaves the
  jobs you already have under the name they were given and lets new postings come in under the
  feed's own spelling again — the page says that next to the button rather than leaving it to
  be discovered. Re-pointing a spelling that already maps somewhere else is refused rather than
  silently overwritten (it would regroup jobs under a different company); remove it and add it
  again, which is now something you can do from here. Each entry the app writes carries a
  dated comment naming where it came from (`# Added 2026-12-18 via the settings page.`
  versus `… via the jobs list.`), which months later is the only record of whether it was
  a decision about the list or about one posting. Unlike the fields above it, a row here
  is written the moment you click — so if the tab has unsaved field changes, the button
  says to save or discard those first rather than reloading the page out from under them.
- **Your resumes**, in the `config.toml` tab — the library every search's resume pull-down
  reads. Upload a file once, give it a name, and pick it by that name on any search; one
  resume can serve several. The row shows what it came from, how many characters the scorer
  reads out of it, and **which searches use it** — or `no search`, which is the line that
  makes pruning safe to attempt. The file is read by the same extractor the scorer uses
  **before** it is stored, so an image-only PDF or a mislabelled `.doc` is refused there and
  then, rather than becoming a config error that stops the overnight run the first time a
  search points at it. A new upload is always a new entry, never an overwrite: overwriting
  would change the resume text with no config edit, so the re-score prompt would never appear
  and every search using it would silently restamp on the next cron run. Removing one is
  **refused while any search points at it**, naming them — otherwise the file is really
  deleted, with Download beside the button rather than a directory quietly filling with
  `.removed` copies. Unlike the corrections above, uploading does **not** refuse while the tab
  has unsaved edits: it writes to the database, not to a config file, so there is nothing to
  discard, and the pickers are updated in place. Choosing the new resume dirties the field
  like any other setting, so the tab's own save writes it — through the usual re-score dialog,
  which quotes the real job count and cost first.
- **Tidying up job descriptions** — the on/off switch for AI reformatting, with its model,
  effort and per-feature key folded away beneath it. Whether postings get cleaned up is an
  ordinary choice; which model does it isn't.
- **When an application goes quiet** — auto-ghosting: how long an `applied` job waits for a
  reply before the app stops treating it as live. Its own card because it's the one setting
  here that rewrites your data on its own, rather than describing how something is displayed.
- **Advanced**, collapsed — **Where your data lives** (the database and attachment paths,
  each with a button that moves the data for you, or starts fresh), **Tweaks** (near-duplicate
  matching and what happens when a posting you've already seen changes), and the list of
  [aggregator sites](#unmasking-an-aggregator-posting). Each board says whether the real
  employer can be read automatically and, folded away per site, the extraction patterns it
  runs — worth being able to read without opening the file, since those are what break when a
  board is redesigned. They sit under Advanced because they're regexes and because that list
  **ships with the app** in `aggregators.toml.DEFAULT`: a board nobody has covered yet is
  better reported upstream, where the rule reaches every install on its next pull, than
  hand-written into one person's config. The card says which file the list came from, and
  warns you when it's your own fork (which is why upstream boards would stop arriving).

A value your file doesn't mention still shows what's actually in effect, badged with where
it came from — so "I never set this" and "this is set to nothing" are distinguishable, and
the page never leaves you asking "then what *is* it using?". Three states:

- **`default`** — from `config.toml.DEFAULT`, the shipped file your `config.toml` is laid
  over. See [Configuration → Defaults and overrides](configuration.md#defaults-and-overrides).
- **`inherited`** — from another key, named underneath (`↳ from [ai].model`). The per-feature
  overrides work this way: leave `[descriptions].model` alone and reformatting uses `[ai]`'s.
  Where the parent is *itself* unset, the line says so (`↳ from [ai].model, itself from
  config.toml.DEFAULT`), because for a per-search setting the parent lives on another tab.
- **`not set`** — nothing is in effect, from any source.
- **`required`** — nothing is in effect *and* a new search can't be created without it while
  scoring is on. Shown in place of `not set`, and only while the field is empty. Exactly one
  field carries it: **About you, and what you want**, because scoring a job with nothing to
  judge it against rates nothing at all and gives no sign that it didn't. It does not stop an
  existing search being saved — a file that already lacks the key is a real state, and
  refusing there would strand you halfway through rewriting a prompt.

A setting that another setting switches off is marked too, independently of the three
above, and the wording depends on whose value it is:

- **`(dormant)`**, appended to `default` or `inherited` — a value you didn't choose, sitting
  ready behind an off switch. `config.toml.DEFAULT` pre-sets these deliberately, so that
  enabling a feature gives you a sensible setting instead of a blank: ghosting ships off with
  `auto_ghost_days = 180` waiting, tidying off with `effort = "low"` waiting. Informational —
  there is nothing to do about it.
- **`inactive`** — a value *you* wrote that isn't running. Either the switch was meant to be
  on, or the line is a leftover from a feature you turned off. Both carry the reason and,
  where there's a control to point at, which one to switch on: *"there is no location_prompt,
  so the location sub-call never runs — switch on Locations where you'll work to use it"*.

Some fields carry a third kind of note, on a different axis again: **advice**, marked with a
lightbulb. Nothing is broken and nothing is idle — we would simply counsel differently. There
are two:

- A search's **Model used for scoring**: if it resolves to a model cheaper than Sonnet (usually
  by inheriting `[ai].model`, which is tuned for bulk description tidying) the page says so,
  because rating a job against your background is the one AI call where model capability
  visibly changes the answer.
- A scoring search with no **Locations where you'll work**: strongly recommended rather than
  required, because a search for fully-remote work anywhere genuinely has nothing to say
  there. Worth saying anyway because the omission is silent and total — with no location
  criteria the geography check never runs, so a role you could never take is rated the same as
  one down the road, and nothing on the job list hints that a whole dimension was skipped.

The model one is advice rather than a shipped default on purpose. A default would populate
`[viability].model` in every search and silently break the cascade: someone who points
`[ai].model` at their best model — the person who has already got this right — would keep
getting the shipped value for the call they most wanted it on, while this page truthfully
reported `default`. It would repoint `location_model` too, which chains off the same key and
is meant to stay cheap.

`ingest.sh` and `rescore_viability.sh` print the `inactive` ones at startup from the same
rules, so the log and the page can't disagree. Dormant ones stay off the log: a cron job
running six times a day restating the shipped defaults is a log nobody reads. Neither is ever
a failure.

The badges are mutually exclusive and resolved in that order. `inherited` values come from
the same functions the scorer and reformatter call, so the page can't claim a fallback the
code doesn't honour — which matters most for the location sub-call, whose parent depends on
whether it reads the description.

The settings catalog lives in `lib/settings_schema.py`; a test keeps it in step with
`config.toml.example` and `search.toml.example`, so a newly added setting can't silently go
missing from this page.


## Fetching and scoring (the Runs page)

While the app is running, it fetches new postings and scores them itself. It used to take a
cron line running `ingest.sh` and then `rescore_viability.sh`.

**When.** The app reads your Apify schedules and fetches a few minutes after each one fires
(`settle_minutes`, default 10). Only schedules that are enabled and run a task one of your
feeds reads count. Schedules that fire within five minutes of each other share a fetch. If the
schedules can't be read (no token, Apify unreachable, a cron the app doesn't understand), it
fetches every `fallback_minutes` instead. Scoring runs after every fetch that succeeds.

**Starting up.** The app fetches at once only if a schedule has fired since the last fetch
finished, however that fetch was run. A laptop that slept overnight catches up with one fetch;
a restart a minute after a fetch does nothing.

**Restarts don't interrupt a run.** Fetches and scoring runs as separate processes, so
restarting the app (including the automatic reload when a file changes) doesn't stop one. The
restarted app picks the run up, shows it as still going, and records how it really ended.

**The bar.** While a fetch or scoring is running, a bar under the navbar says so on every
page: "Fetching new jobs", "Scoring jobs", or "Fetching new jobs, then scoring them". It shows
how long the run has been going and has a link to its output. When the run ends, the bar shows the result once. For a
fetch, that's how many new jobs it added to your jobs list, counted the way the list shows
them: a group of reposts is one job, a repost that joined a job already on the list is none,
and a job the scorer autoskipped isn't counted. With more than one search it also says which
searches they're in ("3 new jobs (2 in Mid-Atlantic TPM, 1 in Europe TPM)"). It updates on its own, without reloading the page. While
scheduled runs are paused, a quieter bar says so.

**The Runs page** (the clock button in the navbar) has:
- what's running now, or when the next fetch is due and why;
- **Stop**, for the run in progress. The posting being worked on is rolled back; everything
  already saved stays. A fetch that's stopped part-way picks up the rest next time.
- **Pause** / **Resume** for scheduled runs. A pause survives restarts. Resuming doesn't
  replay every missed schedule: one fetch collects what arrived while paused.
- **Run full ingestion now**: the same fetch-then-score a schedule runs.
- **Run rescore now**: scores what a scheduled run would (new and changed postings, every
  search).
  **Options…** opens the rescore command's other switches: one search, a status scope
  (early-stage, auto-skipped, one status, or everything), a current rating, a date range, and
  *force*. Before anything runs, it shows how many jobs that choice would rate in each search
  and, where there's a measured rate, roughly what it would cost. The switches that can be
  expensive or surprising come with a warning. A large run's button names the spend
  ("Score 1,840 jobs, about $23.00") instead of saying OK.
- the last 50 runs, each with its output. A running one's output follows live.

Only one run happens at a time. Both buttons are refused while something is
running, rather than queued. A scheduled fetch that falls due during a run happens when the run
ends, unless that run was itself a fetch that already covered it.

**Changing a job's status during a run.** Fetching and scoring release the database
between postings, and never hold it during a call to Apify or Anthropic, so the jobs list
stays usable. If a save does meet a busy database, the page quietly retries it.

**Output** goes to `ingest.log` and `viability.log` beside your config, the same files the
README's cron line used, so older output stays in one place. Each log starts over at
`log_max_mb`, keeping the previous one as `<name>.1`. See
[Configuration → Running ingest and scoring](configuration.md#running-ingest-and-scoring-scheduler).

**Using cron instead.** The app only fetches while it is running. For a machine where it
isn't always running, set `[scheduler] enabled = false` and keep a cron line. If the app sees
a crontab line running `ingest.sh` while its own scheduler is on, it shows a notice naming
that line, so nothing ends up fetching twice. If both do run, they share a lock, so one simply
skips. Commented-out lines don't count, and removing the line clears the notice within a few
minutes.

**One scheduler per database.** If two copies of the app are open on the same database, only
the first schedules. The other one's Runs page says so, and its buttons are disabled.

## Re-ingestion behavior

When a job already exists in the database and appears again in a subsequent ingest run:

- All mutable fields (title, company, location, salary, description) are refreshed.
- `first_seen` is preserved.
- If the job appears under a new label, that label is added to its list.
- If the posting has expired and status is `new` or `reviewing`, it is automatically set to `closed`.
- If the description changed and status was `skipped` or `autoskipped`, it resets to `new` (unless `reset_on_change = false` for that task).
- If `auto_ghost = true` and status is `applied` and `applied_at` is at least `auto_ghost_days` old, it moves to `ghosted`. See [Configuration → auto_ghost](configuration.md#global-keys).

### Run summary

Each ingest run ends with a breakdown so you can see what actually happened (a per-run line uses a compact one-line form; the final grand total is the block below):

```
Done in 540.6s. 230 postings seen.
  New:      1 standalone, 8 grouped, 0 arrived-expired
  Existing: 0 updated, 145 unchanged, 76 ATS duplicates skipped
  Side-ops: 12 auto-ghosted
```

- **New** — postings inserted this run: **standalone** (no fuzzy match — a genuinely new role), **grouped** (fuzzy-matched an existing role on arrival — a fresh duplicate posting), **arrived-expired** (inserted straight to `closed`). "Postings seen" is the run total; `standalone` is your count of net-new roles.
- **Existing** — postings seen again: **updated** (data changed), **unchanged**, and **ATS duplicates skipped**.
- **Side-ops** — operations on rows that weren't new inserts: **re-linked** (an existing unlinked posting newly grouped), **orphan merges** (existing canonicals merged into one group), **reset→new** (a `skipped` posting whose description changed), **auto-closed** (an existing posting that expired), **auto-ghosted** (the post-ingest aging step). Only non-zero categories are shown.

---

## Fuzzy near-duplicate detection

When the same job appears on multiple platforms or under slightly different titles, the fuzzy dedup feature detects and groups these automatically.

### How it works

On each new job ingested, the script:

1. Pre-filters existing canonical jobs by title *character* similarity > 60 % (fast upper-bound check).
2. Applies a title *word-overlap* gate (`fuzzy_title_word_threshold`, default 0.6): the titles' word sets must share at least that Jaccard fraction. Character similarity rewards a shared tail phrase, so two distinct roles with the same suffix — "Engineering Project Manager" vs "Technical Project Manager" (0.5 word-overlap) — are kept apart even when their descriptions are near-identical boilerplate, while suffix/reorder variants an aggregator produces ("Software Engineer" vs "Software Engineer - Remote", 0.67) still pass.
3. Applies a *req/posting-ID* gate (`fuzzy_title_id_gate`, default on): if both titles carry an identifier code and the codes differ — `[AQ-14258]` vs `[AQ-15000]`, `Req 14258` vs `#15000`, `L5` vs `L4` — the postings are different requisitions and never merge, even with byte-identical descriptions (the common case: one ATS template reused across many reqs). A shared code, or one side lacking a code, falls through. A "code" is a title token that mixes letters and digits or has a 4+-digit run; bare short numbers ("Level 3") are ignored.
4. Computes a full `SequenceMatcher` ratio on the job description.
5. If the ratio meets `fuzzy_desc_threshold` (default 0.85), the new job is recorded as a duplicate (`canonical_id` set to the canonical's `job_id`).

No company filter is applied — the same job often appears under different company names when posted by recruiters. Detection is cross-task.

### UI behavior

Fuzzy-linked jobs are collapsed into a single group row when **Matched-Jobs** grouping is on. Expand to see each posting individually with its own status dropdown and description preview. When the group's postings carry slightly different **titles** or **salaries** (e.g. `- AI` vs `-Ai/ML`, or feed-noise salary differences), the header shows the canonical root's concrete value followed by a small **(varies)** note, rather than an opaque "(varied)" — so the group stays identifiable and the salary is a real posting's band (not a synthetic MIN–MAX envelope). Column sorting and the salary comp-search likewise track the root's value. The **Posted** and **First Seen** columns show the group's *earliest* member date (the group was first posted/seen on that date) rather than "(varied)". The set-like columns — **viability**, **labels**, and **source** — show the *union* of the distinct values across the group (one badge each; viability best→worst) instead of "(varied)". Hovering a viability badge lists *every* reason at that level across the group's postings (deduped), not just one. Only **Status** and **Applied** still collapse to "(varied)" when members disagree — status because it's an editable control (a single dropdown can't represent mixed statuses; expand to set each), and applied date because there's no meaningful single value.

### Status inheritance

When `inherit_canonical_status = true` (default), a newly linked duplicate starts with the same status **and applied date** as its canonical — so an auto-linked duplicate of a role you've already applied to isn't left `applied` without an `applied_at`. See [Configuration](configuration.md#global-keys).

### Company-name inheritance

A newly linked duplicate also adopts its canonical's **effective employer name** as a `company_actual` override when its own scraped company differs — so a repost surfaced under an aggregator name (e.g. "RemoteHunter", "Jobgether") shows the real employer ("Cribl") without a manual re-override on every repost. A genuine copy that already names the employer gets no override. This is independent of `inherit_canonical_status` (naming is a display concern, not application status). A **manual** link offers the same thing as an opt-in checkbox — see [Manual linking](#manual-linking).

### Automatic re-rooting

Name inheritance runs *from* the group's root, so whichever copy of a job arrives first decides what the whole group is called — and aggregators frequently repost faster than the employer's own feed does. Left alone, that means the genuine posting joins an aggregator-rooted group and is stamped with the **middleman's** name: the jobs table, and the [weekly contact report](#weekly-contact-report), both name the aggregator instead of the employer you actually applied to.

So a posting that joins a group is ranked against the current root, and takes the root over when it represents the group **strictly better**. The order is:

1. **A posting you promoted by hand** — a human's choice is never overridden automatically.
2. **A real employer.**
3. **An aggregator** — any configured [`[[aggregators]]`](configuration.md#aggregators-that-hide-the-employer-aggregators) name, unioned with the boards the scorer knows about built-in.
4. **A posting you've rejected** — its employer is in `reject_companies`, or its URL's host is in `reject_domains`. A copy you've said you don't want should never be the face of a job you might still take another way.

When a takeover happens the name inheritance simply runs the other way: the demoted aggregator and its siblings adopt the real employer's name, which is the unmasking you'd otherwise do by hand. An existing override is never overwritten — that's someone's deliberate answer. Ties don't promote, so an ordinary re-ingest never churns the root, and re-rooting is counted as **re-rooted** in the [run summary](#run-summary) side-ops.

Ranking reads the employer the feed **scraped**, not any override you've since applied — so a board posting you already unmasked to the real employer still ranks as an aggregator and still yields the root to the employer's own posting. An override settles what a posting *displays*, which is a separate question from which copy should represent the group; the employer's own listing stays the better record of the job either way.

Groups that are already mis-rooted are **not** fixed retroactively — re-rooting only fires when a posting joins. In practice those groups display correctly anyway, because the root was unmasked by hand.

This only reorders *within* a group that fuzzy matching already formed; it never changes what matches what. An aggregator nobody has named is indistinguishable from an employer, so it can still win the root — which is the practical reason to add a board to `[[aggregators]]` even with no extraction patterns.

### Notes

- Match candidates include both canonical roots **and** already-linked members; every hit is resolved to its canonical root before linking, so reposts that rewrite the prose still link via an identical sibling, and no chains form.
- Existing jobs before `fuzzy_dedup` was enabled are not retroactively linked — only new/re-ingested jobs are checked.
- A job is never its own canonical. Resolving a matched *member* to its root can land back on the querying job itself (members match their own root by construction), which would store a self-referential `canonical_id`; that case is discarded, so roots stay roots.

### Manual linking

When fuzzy matching doesn't catch two postings you can tell are the same role, link them manually. Click the **🔗 link icon** next to any job title:

1. Type a title or company name to search. Multiple words narrow results (all must match); wrap a phrase in quotes for an exact match (e.g. `"senior tpm" zillow`).
2. Select the match from the results.
3. Optionally check **Also set the company to "…"** (see below).
4. Click **Link to selected**.

If the job being linked has `new` or `reviewing` status, it inherits the canonical's status. If you select a job that is itself already linked, your job is linked to the root directly — no chains are created.

**Rename-on-merge.** Selecting a target enables a checkbox naming its employer — check it and every posting moved by the merge also gets a `company_actual` override pointing at that employer, in the same action. This is the manual twin of [Company-name inheritance](#company-name-inheritance) on an auto-link: when several recruiters post the same req at "Foo, Inc." under their own agency names, the group reads as one employer instead of N. Details:

- It applies to the **moved** group (the posting you clicked and its current group members), not to the target group — the target already names the employer.
- The name adopted is the target root's *effective* company (its own override if it has one, else its feed value), and postings whose effective company already matches are skipped rather than given a no-op override.
- Each rename is recorded in that posting's History as a `company_actual` event noted `adopted from canonical on link`, and flags the posting for rescoring (the employer feeds the viability prompt).
- The checkbox stays disabled until a target is selected, and for a target group with no employer name at all.

Leaving it unchecked links the postings and nothing else, exactly as before.

To **unlink** a job, click its 🔗 icon (blue when a link is active) and click **Unlink**.

**Promote to canonical.** The *canonical* is the group's root — the posting that represents the group in the jobs list, that new duplicates resolve to, and that viability's canonical-promotion compares against. When fuzzy matching (or a manual link) picks a canonical you'd rather wasn't the representative, open any grouped member's preview pane and click **Promote to canonical**: that posting becomes the root, and the former root and every sibling are re-pointed at it (one hop, no chains). The change is recorded in History (`Promoted to canonical…` on the new root, `Replaced as group canonical…` on the old).

---

## Viability scoring

`rescore_viability.sh` uses the Anthropic API to rate each job as **high**, **medium**, or **low** viability against your candidate description.

### Setup

Add a `[viability]` section to `config.toml` — see [Configuration → Viability scoring](configuration.md#viability-scoring-viability).

### Running

```bash
./rescore_viability.sh
```

While the app is running, this happens after every fetch, and the Runs page can start one by
hand (with these switches behind **Options…**). See [Fetching and scoring](#fetching-and-scoring-the-runs-page).
For cron instead, chain it after ingestion:
```
0 1,5,9,13,17,21 * * * /path/to/jobsearch/ingest.sh >> /path/to/jobsearch/ingest.log 2>&1 && /path/to/jobsearch/rescore_viability.sh >> /path/to/jobsearch/viability.log 2>&1
```

| Flag | Effect |
|------|--------|
| `--dry-run` | Show how many jobs would be scored without scoring them |
| `--early-stage` | Score only `new`/`reviewing`/`deferred` jobs (narrower than the default active filter) |
| `--autoskipped` | Score only `autoskipped` jobs (not plain `skipped`); any that no longer score at/below the auto-skip threshold are surfaced back to `new` (logged to `viability.log` and job history). Meant for after a prompt change — pair with `--force` if the prompt is unchanged |
| `--status STATUS` | Score only jobs with exactly this status (e.g. `skipped`). Unlike the default filter this has no NULL/needs-rescored escape — it's exactly that status. Pair with `--force` to also reach jobs whose hash is already current |
| `--current-viability LEVEL` | Score only jobs whose **current** stored score is `high`/`medium`/`low`. Composes with any status filter — the run may then change the score |
| `--force` | Rescore all matching jobs even if the prompt hash is current |
| `--all` | Also score closed/ghosted/skipped jobs (default: exclude them) |
| `--since YYYY-MM-DD` | Only jobs first ingested (UTC) on that date or later |
| `--previous-days N` | Only jobs first ingested within the trailing N days |
| `--job-id ID` | Only this job; repeat for several. Combines with the other filters, so on its own it scores only those that are stale. The app uses it to re-score jobs you've just edited |
| `--config PATH` | Use a different config file |

`--early-stage`/`--all`/`--autoskipped`/`--status` are mutually exclusive, as are `--since`/`--previous-days`. A typical post-prompt-change sweep of what was auto-skipped: `./rescore_viability.sh --autoskipped`. To revisit strong roles you'd manually skipped and see how many still score high: `./rescore_viability.sh --status skipped --current-viability high --force` (drop `--force` to re-check only the ones with stale scores).

### How it works

- Each job is scored in one Anthropic API call. Your candidate `prompt` is sent as a cached system prompt, so repeated calls within a session only pay full token cost on the first.
- Alongside the rating and one-sentence reason, the scorer self-reports a **factor breakdown**: for six fixed dimensions — *role requirements fit* (can I do it?), *role interest fit* (do I want it? — captures intangibles like consulting/farm-out or industry aversion), *seniority fit* (is the level right? — weighted gently, since a small step up/down is normal), *company fit* (size, stage, viability, exclusions), *compensation*, and *location* — plus any extra axes it finds relevant, it gives a signed contribution from **−2 to +2** (where **0 = no effect on the rating**) and a terse note. This makes the verdict auditable: a factor merely *mentioned* in the reason (score 0) is now distinguishable from one that actually **lowered** the rating (a negative score) — e.g. a job with no listed salary should show `compensation: 0`, not a silent dock. The scorer is required to explain the rating *entirely* through the factors, so nothing is scored invisibly. It's a model self-report of *how it weighed each factor*, not internal arithmetic — the rating itself is a single holistic judgment, with no numeric formula under the hood (the rating is deliberately **not** a threshold on the sum of the factor scores: some negatives are near-vetoes a sum can't model). In particular, an **absolute dealbreaker** stated in your profile (e.g. "won't", "not interested in") or an inability to do the core job acts as a **veto** — it forces the rating to `low` regardless of how positive everything else is; a softer preference ("prefer to avoid") is weighted as a strong negative but won't by itself disqualify. The breakdown shows in the job **preview panel** under the reason.
- **Optional resume (`[viability].resume_file`).** Upload a resume on the settings page (or point the key at a file by hand — it is a path, and always will be) and its text is folded into your candidate profile as **authoritative, ground-truth** evidence of your **actual** experience — so `role requirements fit` is judged against your real background, not just how you described yourself. It also **mandates** an extra factor, `application competitiveness`: the **employer's-eye** view of how likely you are to get a positive response (a recruiter screen / callback) versus being filtered out — a *distinct* question from whether the role is a good fit **for you** — with its own signed −2…+2 contribution in the breakdown, so you can see how much "would they even respond?" moved the rating. The resume is per-search (each lens can use one tailored to that kind of role) and its **text** is part of the staleness hash, so editing the resume re-scores — while *moving* it does not, which is what makes `./tools/resumes.sh import --adopt` free and why it asserts that rather than claiming it; `.pdf`/`.docx` need `pypdf`/`python-docx` respectively (only if you use them). Because PDF/DOCX extraction can garble multi-column layouts or tables, run **`./tools/preview_resume.sh <file>`** first to see the exact text the scorer will use. See [Configuration → Viability scoring](configuration.md#viability-scoring-viability).
- A SHA-256 hash of the prompt is stored with each score. On subsequent runs, only jobs with a missing or stale hash are re-scored. (When a resume is configured, its extracted text is part of that prompt, so editing the resume marks scores stale exactly as editing the prompt does.)
- Jobs with `NULL` viability are always scored regardless of status (they may have inherited a status from a canonical without ever being evaluated).
- Jobs are also flagged for re-scoring when a viability-relevant field changes independently of the prompt — a manual [salary override](#salary-override), [company override](#company-name-override), [job title override](#job-title-override), [work arrangement override](#work-arrangement-override), or [location viability override](#location-viability-override). Such a flagged job is re-scored even if its prompt hash is current and even if it is `skipped`/`closed` (so a correction that improves it can resurface it). The flag clears once the job is successfully re-scored.
- **That re-scoring starts as soon as you save the edit**, in every search the job belongs to, rather than waiting for the next scheduled run. See [Re-scoring after an edit](#re-scoring-after-an-edit).
- When a linked (`skipped`/`autoskipped`) job scores strictly better than both its canonical and its own previous score, it is automatically reset to `new` for human review — unless `auto_skip` is enabled and the score is still below the threshold, in which case it updates to `autoskipped` instead. This only fires when the canonical's own score is **current** (its prompt hash matches this run's): a stale canonical score is an apples-to-oranges yardstick that would spuriously promote duplicates purely because of a prompt change, so the comparison waits until the canonical is itself re-scored.

### Fabricated-posting veto

Scam postings reach the feeds, and the convincing ones are not obviously bad: a real company's
name and real "about us" blurb are pasted onto an invented role. Every individual fact then checks
out, so the scorer rates it well — one such listing scored `high` and cost an application before
this existed.

The scorer therefore reports one more optional axis, `posting plausibility`. It is **absent on a
genuine posting** — that absence is the default verdict, not an oversight — and when it does fire
it is a **veto**: `−2` and an automatic `low`, named in the reason. There is no middle setting.

The design is deliberately lopsided, because the naive version is **worse than the problem**. The
model cannot look anything up, so an obscure, small, foreign, or blandly-named employer is
indistinguishable to it from a fake one — and a false positive buries a real opportunity you never
see, which is worse than passing along a bad posting you can judge yourself. So the prompt
**forbids** recognition-based doubt outright. None of the following may lower a rating or even be
mentioned as a caveat: an employer the model has never heard of; a small, local, regional, foreign,
or non-English employer; a generic or confusing company name; a thin, templated, or
machine-written description; a missing salary; arrival via a recruiter or aggregator; or
compensation and remote flexibility that look unusually **good** — a strong offer is what you are
looking for, never a warning sign.

What's left is the one thing the model *can* assess from the text: whether the posting contradicts
**itself**. Concretely, it must check whether the posting places employment in a country the
employer's own self-description doesn't place it in — a business presenting itself as serving one
region only, hiring a resident of another country under that country's employment terms (at-will,
W2, 401(k), hourly US rates). That asserts a legal entity and payroll the posting's own text
denies. Expansion counts as an explanation only if the posting *says* so; an employer that
describes itself as multinational, or a role located where it says it operates, doesn't trip the
check at all. Other ordinary explanations — a subsidiary, a holding company, a rebrand, clumsy
translation — also defeat the veto.

Measured before adoption: 5/5 on the known-fabricated listing (`high` → `low`), 0/10 on legitimate
obscure Swiss/German/French employers posting in their own languages, and 0/15 rating drift on a
broad recent sample — against an 80% same-prompt nondeterminism baseline, so the change costs
nothing on ordinary postings.

This is a coherence check, not a fraud detector. It catches a self-contradicting posting; it will
not catch a carefully consistent fake. For a whole channel you've stopped trusting, see
[`reject_domains`](configuration.md#viability-scoring-viability).

### Auto-skip

Once you have confidence in your viability prompt, enable automatic skipping:

```toml
[viability]
auto_skip            = true
auto_skip_confidence = "low"   # "low" or "medium"
```

Any `new` or `reviewing` job that scores at or below the threshold is automatically set to `autoskipped` after rescoring. The `autoskipped` status is functionally identical to `skipped` but is historically distinguishable from a manually-set skip. The rescore summary line reports how many were auto-skipped.

**Partial-description exemption.** Some career-site (ATS) feeds — Oracle HCM, Workable, ADP, Greenhouse, etc. — deliver only a short teaser in the job description, with the full body (responsibilities, qualifications, benefits) rendered client-side and never reaching the feed. Ingest flags these postings (short `description_text` plus an actor-extracted requirements summary — evidence a fuller posting existed) and viability scoring **still scores them but never auto-skips them**, so a possibly-good role isn't silently buried on half a posting. They stay `new`/`reviewing` for a manual look, carry a **⚠ partial** badge in the viability column, and the rescore summary reports how many were kept this way. Open the source link to read the full posting; if the employer later exposes the full text, the next ingest clears the flag.

### Validating a prompt change

The scoring prompt is tuned over time, and the premise is that the *current* prompt is scoring correctly — so `tools/compare_scoring.sh` checks that a prompt edit doesn't unintentionally shift ratings before you adopt it. It samples recent jobs (10 per stored tier by default) and scores each one **twice** on identical inputs — once with the committed (`git HEAD`) prompt and once with your working-tree prompt — then reports how often the two agree, a confusion matrix, and (as a model-nondeterminism baseline) how often re-scoring with the *same* prompt disagrees with the stored score. It writes nothing to the database. It compares **one lens** — the default search — and prints which, since in a multi-search config it's otherwise non-obvious whose criteria a sampled job is being judged against.

**Evaluating a model change instead: `--model`.** The same harness has a second axis. `--model claude-sonnet-5-5` holds the prompt fixed (working tree on both sides) and varies the *model*, so the confusion matrix attributes drift to the model rather than the prompt — varying both at once would confound them. This matters more than it looks, because a model change is otherwise invisible: the model is deliberately **not** part of the scoring hash, so switching re-scores nothing and leaves your table holding ratings from two different judges with nothing marking which is which. If the newer model is even slightly stricter, older ratings read as artificially strong — and the auto-skip threshold acts on them.

It also prints **measured cost per side** on the same jobs, which is the only way to answer "is it actually cheaper?". A lower per-token rate is not the same as a lower bill: moving from a non-reasoning model to an adaptive-thinking one adds billed reasoning tokens that didn't exist before, and `claude-opus-4-5` → any newer Opus costs the same per token while adding exactly that. In the other direction the effect can favour the newer model — on one sample, Sonnet 5.5 spent 43% fewer output tokens than Sonnet 5 at identical rates, for ~10% less. Either way, measure rather than assume; `rescore_viability.py` prints the price delta and a thinking-regime warning when it spots a newer model in your family, and points here.

```bash
./tools/compare_scoring.sh --previous-days 30       # 10 jobs per tier from the last 30 days
./tools/compare_scoring.sh --n 15 --since 2026-07-01
./tools/compare_scoring.sh --tier medium --n 25     # focus on one band (where churn usually is)
./tools/compare_scoring.sh --reasons                # also print reasons/factors for unchanged jobs
./tools/compare_scoring.sh --model claude-sonnet-5-5 # the OTHER axis: current model vs a candidate
```

Because the harness writes nothing, the reasons and factor breakdowns it computes never reach the database — so it prints the old/new reason and the **new factor breakdown** inline for every job whose rating *changed* (add `--reasons` to see them for all jobs). That's where you judge whether a move is an *improvement*: the harness only measures drift, not correctness.

Run it **while HEAD still holds the old prompt** — i.e. before committing the change. If new-vs-old drift is materially larger than the nondeterminism baseline (or skews consistently up/down), revisit the prompt before committing.

### UI

Once any jobs are scored:

- A **Viability** column shows color-coded badges (green/yellow/red). Hover for the one-sentence reason.
- The **preview panel** shows the full factor breakdown under the reason — each dimension's signed contribution (−2…+2; 0 = no effect) and note.
- A **Viability** filter appears in the filter bar.
- Stale scores (prompt changed since last score) are shown at 50% opacity with a tooltip.

---

## Importing existing applications

Use **[Add job](#add-a-job-manually)** in the toolbar — the green button in the jobs toolbar
opens a form for an application that didn't come through a feed. It writes into whichever
search you're currently viewing.

> A CLI bulk-importer (`tools/import_linkedin.sh`) used to live here, fetching LinkedIn
> postings by URL or id through a second Apify actor. It was removed on 2026-12-17: it had
> been run once in the project's life, and had been silently broken since status moved
> per-lens (it wrote the dormant `jobs.status` and created no search-membership row, so an
> import reported success and was invisible). The part worth keeping — paste a URL, get the
> fields filled in — is tracked in `TODO.md` as an addition to the Add-job dialog.

---

## Known limitations

### Displayed location may not match search geography

Each posting can include multiple locations. The **Location** column shows only the first one returned by Apify, which may not be the one that matched your search geography. Hover over the location to see the full list, or click through to the original posting.

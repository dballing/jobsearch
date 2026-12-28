#!/usr/bin/env python3
"""A declarative catalog of every configuration setting, for the settings UI.

One table describing each key — where it lives in the TOML, what to call it in plain
English, what kind of value it holds — instead of hand-written markup per field. Three
reasons it is worth the indirection rather than writing the page by hand:

* **The read-only page and a future editable one share it.** Making a field editable
  becomes "drop the `disabled` attribute and validate against `kind`", not a second pass
  over bespoke HTML that has already drifted from the first.
* **It is the only place plain-English help exists.** ``docs/configuration.md`` is written
  for someone who already knows what an ATS feed or a staleness hash is; the intended reader
  of this page does not, and that prose cannot be reused verbatim.
* **It can be drift-locked against the shipped examples.** ``tests/test_settings.py`` asserts
  the catalog and ``config.toml.example`` / ``search.toml.example`` describe the same set of
  keys, so a new setting cannot quietly become invisible in the GUI — the same stance as the
  ``APPLICABLE_FIELDS`` / ``base.html`` mirror.

NOT everything is a field. Four stanzas are open-ended **collections** whose keys are the
user's own data rather than a fixed vocabulary (``[company_aliases]``, ``[labels]``,
``[[tasks]]``, ``[[aggregators]]``, plus the ``[[searches]]`` manifest). They get purpose-built
read-only renderers; ``COLLECTION_MEMBER_KEYS`` below records their inner key names so the
drift lock can tell "a collection's key" from "a setting nobody catalogued".

Pure: no config loading, no I/O, no Flask. The settings route resolves values against the
raw dicts the loader now preserves (``AppConfig.raw_canonical`` / ``Search.own``).
"""
from __future__ import annotations

from dataclasses import dataclass, field as dc_field

# Which file a setting belongs in. This is about *where it is written*, not a hard rule the
# loader enforces: in Path A (no [[searches]]) everything is in the one canonical file, and
# even in Path B a lens may declare a stanza the canonical happens not to use. The settings
# page uses it to decide which raw dict to look in and where to say the value came from.
GLOBAL = "global"   # the canonical config.toml — shared by every search
LENS = "lens"       # a per-search file (the canonical config itself, in Path A)

# Rendering/validation kinds. `secret` is the one with behavior attached (see mask_secret and
# SECRET_PATHS); the rest select a form control today and will select a validator in the
# editable phase.
# `resume` is a `path` whose options come from the resume library (lib/resume_store.py)
# rather than from the catalog: a pull-down of names you uploaded, where `choice` would need a
# fixed vocabulary. The VALUE is still a path all the way down — `coerce_field` treats it as
# one, and a hand-written path outside the library stays legal for ever — which is the reason
# this is a kind rather than a widget bolted onto `path`.
KINDS = frozenset({"text", "longtext", "bool", "number", "list", "secret", "path", "choice",
                   "resume"})

EFFORT_CHOICES = ("low", "medium", "high", "xhigh", "max")


@dataclass(frozen=True)
class Field:
    """One configuration key.

    ``path`` is the key's position in the TOML as written — ``("basics", "api_token")``, not
    the flattened ``api_token`` that ``AppConfig.shared`` exposes — because this catalog
    describes the *file*, which is what the page shows and what a later editor must write.
    ``value_in`` handles the deprecated bare-top-level shape.
    """
    path: tuple[str, ...]
    scope: str
    label: str
    help: str
    kind: str
    # NOTE: there is deliberately no `default` here, at either scope. Every shipped value
    # lives in a tracked file the loader reads — config.toml.DEFAULT for a global,
    # search.toml.DEFAULT for a lens — so "the catalog says 180 but the file says 90" is not
    # a state that exists. This catalog carries the SCHEMA; those files carry the values, and
    # a test pins the correspondence in both directions.
    advanced: bool = False
    choices: tuple[str, ...] = ()
    # Inclusive (min, max) for a `number`, either end None for unbounded. Schema, like
    # `choices` — the editable page validates against it, so an out-of-range threshold is
    # refused at the form rather than silently producing a dedup pass that matches nothing.
    bounds: "tuple[float | None, float | None] | None" = None
    doc_anchor: str | None = None
    # "A NEWLY CREATED search must supply this" — not "the app refuses to run without it".
    #
    # The distinction is the whole reason this is a separate flag rather than a check in the
    # save route. A file that already lacks the key is a real state (hand-written, or written
    # before the field existed) and the page must still render it and still let it be saved —
    # refusing there would strand someone who cleared a prompt to rewrite it. It bites only
    # where there is no file yet and we are composing one, and only while the field's section
    # is switched on: `viability.prompt` is required because scoring with nothing to judge
    # against rates nothing at all, but a search with scoring OFF is a supported thing to want
    # and owes no criteria.
    required: bool = False

    @property
    def dotted(self) -> str:
        return ".".join(self.path)

    @property
    def key(self) -> str:
        """The leaf key name — what to look for inside the stanza."""
        return self.path[-1]

    @property
    def stanza(self) -> str:
        """The table this key sits in (``basics``, ``viability``, …)."""
        return self.path[0] if len(self.path) > 1 else ""


# ── The catalog ───────────────────────────────────────────────────────────────────────────
# Ordered friendly-first within each section; `advanced=True` collapses a field out of the
# main flow. Help text is written for someone who has never heard of Apify or a prompt hash:
# say what the setting does to what they see, not how it is implemented.

FIELDS: tuple[Field, ...] = (
    # ── Accounts ──────────────────────────────────────────────────────────────────────
    Field(("basics", "api_token"), GLOBAL, "Apify API token",
          "The key that lets this app download job postings from Apify. Without it no new "
          "jobs arrive. Find it in Apify under Settings → Integrations → API tokens.",
          "secret", doc_anchor="top-level-keys-basics"),
    Field(("basics", "username"), GLOBAL, "Apify username",
          "Your Apify account name. Used to address the scraping tasks you set up there.",
          "text", doc_anchor="top-level-keys-basics"),
    Field(("ai", "api_key"), GLOBAL, "Anthropic API key",
          "The key for the AI features: scoring how well a job fits you, and tidying up "
          "job descriptions. Leave it unset to turn both off — everything else still works.",
          "secret", doc_anchor="ai-engine-settings-ai"),
    Field(("ai", "model"), GLOBAL, "Default AI model",
          "Which Claude model the AI features use unless a feature overrides it. Cheaper "
          "models cost less per job but judge less well.",
          "text", doc_anchor="ai-engine-settings-ai"),
    Field(("ai", "effort"), GLOBAL, "Default thinking effort",
          "How hard the model thinks before answering. Only applies to models that support "
          "it. More effort costs more.",
          "choice", choices=EFFORT_CHOICES, doc_anchor="ai-engine-settings-ai"),

    # ── What you're looking for (per search) ──────────────────────────────────────────
    Field(("viability", "enabled"), LENS, "Score jobs with AI",
          "When on, every new posting gets a high / medium / low rating against the "
          "description of yourself below, plus a sentence saying why.",
          "bool", doc_anchor="viability-scoring-viability"),
    Field(("viability", "prompt"), LENS, "About you, and what you want",
          "Describe yourself as a candidate and what you're looking for: your background, "
          "the roles you want, and your deal-breakers. Be specific — this is the whole basis "
          "for the rating. Wording matters: \"I won't do X\" rules a job out entirely, while "
          "\"I'd prefer to avoid X\" only counts against it.",
          "longtext", doc_anchor="viability-scoring-viability", required=True),
    # Directly after the description above, and before the resume, so the two free-text
    # answers sit together: they are the pair someone actually has to WRITE, the resume is a
    # file path, and splitting them put a one-line box between two paragraphs.
    #
    # "Locations where you'll work", not "Where you'll work" — the short form reads as a
    # question about employers as easily as about geography, which is the opposite of the one
    # thing this field exists to keep separate from the description above it.
    Field(("viability", "location_prompt"), LENS, "Locations where you'll work",
          "Where you live and which locations you'd accept, in your own words. Keep all "
          "location and remote-work preferences here and out of the description above, so "
          "they aren't weighed twice.",
          "longtext", doc_anchor="viability-scoring-viability"),
    Field(("viability", "resume_file"), LENS, "Your resume",
          "A resume (.md, .txt, .pdf or .docx) read as the factual record of your actual "
          "experience, so the rating is judged against your real background rather than only "
          "your self-description. Upload it once and pick it here; the same resume can be used "
          "by every search.",
          "resume", doc_anchor="viability-scoring-viability"),
    Field(("viability", "model"), LENS, "Model used for scoring",
          "Overrides the default model, for this search's ratings only. Worth setting to a "
          "capable model: the rating is a judgement call, not a simple classification.",
          "text", doc_anchor="viability-scoring-viability"),
    Field(("viability", "auto_skip"), LENS, "Automatically hide poor matches",
          "When on, jobs that score badly are set aside for you instead of sitting in the "
          "new pile. You can still find them under the Autoskipped filter.",
          "bool", doc_anchor="viability-scoring-viability"),
    Field(("viability", "reject_companies"), LENS, "Employers you'll never work for",
          "Jobs from these employers are hidden immediately, with no AI call and no cost. "
          "Names must match in full (not as a fragment) but ignore capitalisation.",
          "list", doc_anchor="viability-scoring-viability"),
    Field(("viability", "reject_domains"), LENS, "Job-posting sites you don't trust",
          "Postings arriving via these websites are hidden immediately, with no AI call. "
          "Useful for a site that keeps sending you fabricated listings. Write a bare host "
          "name, e.g. example.com.",
          "list", doc_anchor="viability-scoring-viability"),
    # Advanced from here. `effort` and `auto_skip_confidence` sit below the line because each
    # is a REFINEMENT of the switch above it — "how hard does it think" only means something
    # once you have chosen a model, and "how poor before hiding" only once hiding is on. Shown
    # alongside their switches they read as two more decisions to make before the search works,
    # on a page whose first job is getting someone to a working search.
    Field(("viability", "effort"), LENS, "Thinking effort for scoring",
          "How hard the model thinks when rating a job. Only applies to models that support "
          "it.",
          "choice", advanced=True, choices=EFFORT_CHOICES,
          doc_anchor="viability-scoring-viability"),
    Field(("viability", "auto_skip_confidence"), LENS, "How poor before hiding",
          "\"low\" hides only the worst-rated jobs; \"medium\" also hides middling ones.",
          "choice", advanced=True, choices=("low", "medium"),
          doc_anchor="viability-scoring-viability"),
    Field(("viability", "location_model"), LENS, "Model for the location check",
          "The location match runs as its own small AI call. Leave unset to let it pick "
          "sensibly; set it if you want that one call on a different model.",
          "text", advanced=True, doc_anchor="viability-scoring-viability"),
    Field(("viability", "location_effort"), LENS, "Thinking effort for the location check",
          "Thinking effort for that location call. Leave unset to follow the scorer's.",
          "choice", advanced=True, choices=EFFORT_CHOICES,
          doc_anchor="viability-scoring-viability"),
    Field(("viability", "location_use_description"), LENS, "Read the full posting for location",
          "On: the location check reads the whole job description, so it notices rules like "
          "\"remote, but only for residents of certain states\". Off is cheaper but blind to "
          "those.",
          "bool", advanced=True, doc_anchor="viability-scoring-viability"),
    Field(("viability", "api_key"), LENS, "Anthropic key for scoring",
          "Overrides the main Anthropic key for this search's ratings only. Rarely needed.",
          "secret", advanced=True, doc_anchor="viability-scoring-viability"),

    # ── Tidying up job descriptions ───────────────────────────────────────────────────
    Field(("descriptions", "use_ai_on_descriptions"), GLOBAL, "Tidy up job descriptions",
          "When on, each new posting's description is reformatted into clean, readable text "
          "as it arrives. Wording is never changed — only the formatting — and the result is "
          "checked against the original before it's kept.",
          "bool", doc_anchor="ai-description-reformatting-descriptions"),
    Field(("descriptions", "model"), GLOBAL, "Model used for tidying",
          "Overrides the default model for reformatting. This is high-volume, low-judgement "
          "work, so the cheapest model is the right choice.",
          "text", advanced=True, doc_anchor="ai-description-reformatting-descriptions"),
    Field(("descriptions", "effort"), GLOBAL, "Thinking effort for tidying",
          "Ships at low and deliberately does not follow the default thinking level: a "
          "reformat has no judgement to exercise, and thinking bills as output tokens on "
          "the most frequent call the app makes.",
          "choice", advanced=True, choices=EFFORT_CHOICES,
          doc_anchor="ai-description-reformatting-descriptions"),
    Field(("descriptions", "api_key"), GLOBAL, "Anthropic key for tidying",
          "Overrides the main Anthropic key for reformatting only. Rarely needed.",
          "secret", advanced=True, doc_anchor="ai-description-reformatting-descriptions"),

    # ── Housekeeping ──────────────────────────────────────────────────────────────────
    Field(("basics", "db_path"), GLOBAL, "Database file",
          "Where every job, note and attachment record is stored. The button below changes it "
          "— bringing the database along, or starting a fresh empty one and leaving yours "
          "where it is. Either way no restart; editing the path by hand does need one.",
          "path", advanced=True, doc_anchor="top-level-keys-basics"),
    Field(("basics", "uploads_dir"), GLOBAL, "Attachments folder",
          "Where files you attach to a job are saved. The button below changes it — bringing "
          "the files along, or starting an empty folder and leaving them behind. Back it up "
          "alongside the database; the two belong together.",
          "path", advanced=True, doc_anchor="top-level-keys-basics"),
    Field(("basics", "auto_ghost"), GLOBAL, "Give up on silent applications",
          "When on, an application with no reply after the number of days below is moved to "
          "\"ghosted\" on its own. Only applications are affected — never an interview.",
          "bool", doc_anchor="global-keys"),
    Field(("basics", "auto_ghost_days"), GLOBAL, "Days before giving up",
          "How long to wait for a reply before marking an application ghosted.",
          "number", bounds=(1, None), doc_anchor="global-keys"),
    Field(("basics", "reset_on_change"), GLOBAL, "Re-surface edited postings",
          "When an employer edits a posting you'd already set aside, put it back in the new "
          "pile so you look again.",
          "bool", advanced=True, doc_anchor="global-keys"),
    Field(("basics", "inherit_canonical_status"), GLOBAL, "Copies inherit your decision",
          "When the same job turns up again from another source, give the new copy the "
          "status you already set, instead of starting it as new.",
          "bool", advanced=True, doc_anchor="global-keys"),
    Field(("basics", "fuzzy_dedup"), GLOBAL, "Group near-duplicate postings",
          "Recognise the same job posted twice — on LinkedIn and the employer's own site, "
          "say — and show them as one row.",
          "bool", advanced=True, doc_anchor="global-keys"),
    Field(("basics", "fuzzy_desc_threshold"), GLOBAL, "Description similarity needed",
          "How alike two descriptions must be (0 to 1) to count as the same job. Higher is "
          "stricter.",
          "number", advanced=True, bounds=(0, 1), doc_anchor="global-keys"),
    Field(("basics", "fuzzy_title_threshold"), GLOBAL, "Title similarity needed",
          "How alike two job titles must be, letter by letter, before their descriptions are "
          "even compared.",
          "number", advanced=True, bounds=(0, 1), doc_anchor="global-keys"),
    Field(("basics", "fuzzy_title_word_threshold"), GLOBAL, "Title word overlap needed",
          "How much of two titles' wording must match. Stops roles that merely end the same "
          "way from being merged.",
          "number", advanced=True, bounds=(0, 1), doc_anchor="global-keys"),
    Field(("basics", "fuzzy_title_id_gate"), GLOBAL, "Trust job reference numbers",
          "When two titles carry different requisition numbers, treat them as different jobs "
          "even if the text matches.",
          "bool", advanced=True, doc_anchor="global-keys"),

    # ── Running ingest and scoring ────────────────────────────────────────────────────
    Field(("scheduler", "enabled"), GLOBAL, "Fetch and score automatically",
          "When on, the app fetches new jobs a few minutes after each of your Apify "
          "schedules fires, then scores them — what a cron line used to do. It only runs "
          "while the app does, and catches up when it starts. Turn it off to keep using cron.",
          "bool", doc_anchor="running-ingest-and-scoring-scheduler"),
    Field(("scheduler", "settle_minutes"), GLOBAL, "Minutes to wait after a schedule fires",
          "Apify needs a few minutes to finish a run. A run still going is simply collected "
          "next time.",
          "number", advanced=True, bounds=(1, 120),
          doc_anchor="running-ingest-and-scoring-scheduler"),
    Field(("scheduler", "fallback_minutes"), GLOBAL, "Minutes between fetches without schedules",
          "Used when your Apify schedules can't be read — no Apify key, Apify unreachable, or "
          "a schedule the app can't interpret.",
          "number", advanced=True, bounds=(15, 1440),
          doc_anchor="running-ingest-and-scoring-scheduler"),
    Field(("scheduler", "ingest_log"), GLOBAL, "Fetch log",
          "Where each fetch's output is written. Relative to the config file's folder.",
          "path", advanced=True, doc_anchor="running-ingest-and-scoring-scheduler"),
    Field(("scheduler", "viability_log"), GLOBAL, "Scoring log",
          "Where each scoring run's output is written. Relative to the config file's folder.",
          "path", advanced=True, doc_anchor="running-ingest-and-scoring-scheduler"),
    Field(("scheduler", "log_max_mb"), GLOBAL, "Largest log before starting a new one (MB)",
          "The previous log is kept beside the new one as <name>.1.",
          "number", advanced=True, bounds=(1, 1000),
          doc_anchor="running-ingest-and-scoring-scheduler"),
)


# ── Sections: the order the page reads in ─────────────────────────────────────────────────

@dataclass(frozen=True)
class Section:
    key: str
    title: str
    blurb: str
    scope: str
    stanzas: tuple[str, ...]      # which stanza(s) of FIELDS belong here
    advanced: bool = False
    only: tuple[str, ...] = ()    # restrict to these leaf keys (splits one stanza in two)
    exclude: tuple[str, ...] = dc_field(default_factory=tuple)
    # The dotted path of the field that switches this whole section on, when there is one.
    #
    # Declared rather than hard-coded in the template because the create tab renders the gate
    # APART from what it gates — the criteria only appear once scoring is on — and a template
    # that named `viability.enabled` itself would be the one piece of per-field markup on a
    # page whose whole design is not having any. An established lens tab still renders the
    # gate as the section's first field, deliberately: hiding settings a file DECLARES is the
    # bug the read-only feeds table was fixed not to have, and `inert.py` already badges the
    # dependants as dormant, which is the honest way to say it there.
    gate: "str | None" = None

    def fields(self) -> tuple[Field, ...]:
        out = [f for f in FIELDS if f.stanza in self.stanzas
               and (not self.only or f.key in self.only)
               and f.key not in self.exclude]
        return tuple(out)


# `[basics]` splits across two sections — the two account credentials read as "your accounts"
# alongside the Anthropic key, while the dedup/housekeeping knobs belong well out of the way.
_ACCOUNT_BASICS = ("api_token", "username")
# `[ai]` splits the same way `[basics]` does: the key is a credential and belongs with the
# other credentials, while the model and effort are a judgement about how the AI should
# behave. Grouping them under "Your accounts" filed two real decisions — which model judges
# your jobs, and how hard it thinks — under a heading that reads like paperwork, so nobody
# would look there to change them.
# ...and `[basics]` splits further still: ghosting is its own card (a real decision that
# rewrites statuses), storage is its own (restart-pinned paths), and what remains is tuning.
_GHOSTING = ("auto_ghost", "auto_ghost_days")
_STORAGE = ("db_path", "uploads_dir")
_AI_CREDENTIAL = ("api_key",)
_AI_DEFAULTS = ("model", "effort")

SECTIONS: tuple[Section, ...] = (
    Section("accounts", "Your accounts",
            "The two services this app talks to. Jobs come from Apify; the AI features need "
            "Anthropic.",
            GLOBAL, ("basics", "ai"), only=_ACCOUNT_BASICS + _AI_CREDENTIAL),
    Section("ai_defaults", "Default AI settings",
            "Which model the AI features use, and how hard it thinks, unless a search or a "
            "feature overrides it.",
            GLOBAL, ("ai",), only=_AI_DEFAULTS),
    Section("viability", "What you're looking for",
            "How each job is judged. Every search has its own answers here.",
            LENS, ("viability",), gate="viability.enabled"),
    # Not `advanced`: whether postings get tidied at all is an ordinary choice, and the
    # section-level flag also decides which PASS of the shared tab a card lands in. The three
    # tuning knobs inside it stay advanced, so the card shows the switch and folds the rest.
    Section("descriptions", "Tidying up job descriptions",
            "Optional AI clean-up of posting text as it arrives.",
            GLOBAL, ("descriptions",)),
    # Ghosting earns its own card. Buried among the dedup thresholds it read as plumbing,
    # but "stop waiting after 60 days" is a decision about how you run your search, and it
    # silently rewrites job statuses — the one setting here that changes data on its own.
    # Its own card, not a tweak: whether the app fetches on its own (or leaves it to cron) is
    # the first thing someone upgrading from cron needs to find.
    Section("scheduler", "Fetching and scoring on a schedule",
            "The app runs the fetch and the scoring itself, timed from your Apify schedules. "
            "The Runs page shows what ran, its output, and lets you run one now.",
            GLOBAL, ("scheduler",)),
    Section("ghosting", "When an application goes quiet",
            "An application nobody ever answers shouldn't sit in your list looking live. "
            "These decide when the app gives up on one and marks it ghosted.",
            GLOBAL, ("basics",), only=_GHOSTING),
    Section("housekeeping", "Where your data lives",
            "The database and attachment paths. Each has a button that changes one — moving "
            "the data there, or starting fresh and leaving it where it is — and re-points "
            "the app in one step, no restart. Hand-editing a path does need one, since the "
            "running process is holding the old location open.",
            GLOBAL, ("basics",), advanced=True, only=_STORAGE),
    # Everything left over: how near-duplicate postings are matched, and what happens to a
    # job whose description changes. Real knobs, but tuning them needs the reasoning in
    # docs/configuration.md, not a label on a form.
    Section("tweaks", "Tweaks",
            "Duplicate detection, and what happens when a posting you've already seen "
            "changes. Sensible defaults — you shouldn't need to touch these.",
            GLOBAL, ("basics",), advanced=True,
            exclude=_ACCOUNT_BASICS + _GHOSTING + _STORAGE),
)


# ── [[tasks]] rendering ───────────────────────────────────────────────────────────────────
# A feed's keys are collection members, not catalogued Fields, so nothing drift-locks the
# settings page against them — which is how `label_from_input`, `exclude_ats_duplicates` and
# `reset_on_change` all ended up configured-but-invisible, readable only in the raw TOML at
# the bottom of the tab. The table names the keys it renders specially here, and anything it
# has never heard of is listed verbatim rather than dropped: a page whose whole purpose is
# "show me what's configured" must not silently omit a line of the file. That also surfaces a
# MISTYPED key, which is otherwise indistinguishable from one that isn't doing anything.
TASK_RENDERED_KEYS: frozenset[str] = frozenset({
    "name", "actor", "label", "label_from_input", "schedule_name",
    "exclude_ats_duplicates", "reset_on_change", "fuzzy_dedup", "display",
})


def extra_task_keys(task: dict) -> tuple[tuple[str, object], ...]:
    """Key/value pairs of a ``[[tasks]]`` entry that the feeds table has no column for.

    Sorted for a stable render. Pure, so the "nothing is dropped" promise is testable without
    going near the template.
    """
    return tuple(sorted((k, v) for k, v in (task or {}).items()
                        if k not in TASK_RENDERED_KEYS))


# ── Secrets ───────────────────────────────────────────────────────────────────────────────
# Derived from the catalog rather than listed twice: a new `kind="secret"` field is masked
# everywhere automatically, and nothing can be marked secret in one place and plain in
# another. These are also the ONLY paths the reveal endpoint will serve, so this doubles as
# that route's allowlist — which is why it must stay derived, not hand-maintained.
SECRET_PATHS: frozenset[tuple[str, ...]] = frozenset(
    f.path for f in FIELDS if f.kind == "secret")


def is_secret(path: "tuple[str, ...] | str") -> bool:
    """True if this key holds a credential and must never be rendered in full."""
    if isinstance(path, str):
        path = tuple(path.split("."))
    return path in SECRET_PATHS


def mask_secret(value: object) -> str:
    """Render a credential as evidence-it-is-set without putting it on screen.

    Keeps a recognizable vendor prefix when there is one (``apify_api_``, ``sk-ant-``) plus
    the last four characters, which between them answer the only question the page can
    usefully answer at a glance: is this the key I think it is? A short or empty value is
    masked whole rather than partly shown — a 6-character value revealing 4 of them is not a
    mask, and a nearly-empty key is the case where someone most likely pasted the wrong thing.
    """
    s = "" if value is None else str(value)
    if not s:
        return ""
    prefix = next((p for p in ("apify_api_", "sk-ant-api", "sk-ant-") if s.startswith(p)), "")
    rest = s[len(prefix):]
    if len(rest) < 8:
        return prefix + "•" * max(len(rest), 4)
    return f"{prefix}{'•' * 8}{rest[-4:]}"


def redact_toml(text: str, secrets: "set[str] | frozenset[str]") -> str:
    """Replace each literal secret VALUE wherever it appears in raw TOML text.

    Value-based rather than line-based on purpose: the raw view exists so people can read
    their file as written — comments, layout and all — and a line-matching redactor would
    have to re-implement TOML parsing to know which `api_key = …` is which, and would miss a
    key pasted into a comment. Matching the values themselves cannot miss an occurrence, and
    the secrets set comes from the same catalog the fields do. Longest-first so one secret
    that contains another can't leave a tail behind.
    """
    for s in sorted((x for x in secrets if x), key=len, reverse=True):
        text = text.replace(s, mask_secret(s))
    return text


def secret_values(*raw_dicts: dict) -> frozenset[str]:
    """Every credential value present in the given raw config dicts, for redact_toml."""
    found: set[str] = set()
    for d in raw_dicts:
        for path in SECRET_PATHS:
            val = value_in(d, path)
            if isinstance(val, str) and val:
                found.add(val)
    return frozenset(found)


# ── Value lookup ──────────────────────────────────────────────────────────────────────────

_MISSING = object()

# Keys that historically sat bare at the top of config.toml and now belong under [basics].
# The loader still accepts that shape (with a deprecation warning), so the settings page has
# to find them there too — otherwise an older config renders as if nothing were configured,
# which is exactly backwards: the people most likely to still have one are the least likely
# to recognise what the empty page means.
_BARE_FALLBACK_STANZA = "basics"


def value_in(raw: dict, path: "tuple[str, ...] | str") -> object:
    """The value of ``path`` in a raw (as-parsed) config dict, or None if absent.

    Walks the declared path, then — for a `[basics]` key — retries bare at the top level for
    the deprecated flat shape.
    """
    if isinstance(path, str):
        path = tuple(path.split("."))
    cur: object = raw
    for part in path:
        if not isinstance(cur, dict) or part not in cur:
            cur = _MISSING
            break
        cur = cur[part]
    if cur is not _MISSING:
        return cur
    if len(path) == 2 and path[0] == _BARE_FALLBACK_STANZA:
        return raw.get(path[1])
    return None


def default_for(f: Field, defaults: dict | None) -> object:
    """The shipped default for one field, or None if nothing ships one.

    ``defaults`` is the raw parse of whichever ``*.toml.DEFAULT`` owns this field's tier —
    ``config.toml.DEFAULT`` for a global, ``search.toml.DEFAULT`` for a lens. There is no
    catalog fallback: a default the catalog could supply would be a second source of truth
    for a value, which is the thing those files exist to prevent.
    """
    return value_in(defaults, f.path) if defaults is not None else None


def field_for(dotted: str) -> "Field | None":
    """The catalog entry for a dotted path, or None if the key isn't catalogued."""
    return next((f for f in FIELDS if f.dotted == dotted), None)


# ── Collections ───────────────────────────────────────────────────────────────────────────
# Stanzas whose keys are the user's own data, not a fixed vocabulary. They get purpose-built
# read-only renderers in the template rather than catalog entries. The inner key names are
# recorded here so the drift-lock test can tell a collection member (a per-task `actor`, a
# manifest `search_id`) from a setting someone forgot to catalog.

# Open-ended: the KEYS are the user's own words, so they can never be enumerated. Anything
# inside one of these is data, full stop.
OPEN_ENDED_STANZAS: tuple[str, ...] = (
    "company_aliases",   # variant spelling -> canonical employer name
    "labels",            # label key -> display name
)

# Fixed-vocabulary collections: repeated tables whose inner keys ARE a known set
# (COLLECTION_MEMBER_KEYS below). Listed separately from the open-ended ones because the
# distinction decides how a reader — or a drift-check — tells data from a setting: inside
# `[labels]` an unknown key is normal, inside `[[tasks]]` it is a typo or an uncatalogued
# setting. Treating all five as opaque would blind any such check to everything after the
# last collection header in a file, which in config.toml.example is most of the tail.
TABLE_COLLECTION_STANZAS: tuple[str, ...] = (
    "tasks",             # [[tasks]]: the Apify feeds this search pulls from
    "aggregators",       # [[aggregators]]: job boards that hide the real employer
    "searches",          # [[searches]]: the manifest naming each per-search file
)

COLLECTION_STANZAS: tuple[str, ...] = OPEN_ENDED_STANZAS + TABLE_COLLECTION_STANZAS

COLLECTION_MEMBER_KEYS: frozenset[str] = frozenset({
    # [[tasks]]
    "name", "label", "actor", "label_from_input", "exclude_ats_duplicates",
    "reset_on_change", "fuzzy_dedup", "schedule_name", "display",
    # [[searches]]
    "search_id", "search_name", "search_config_file", "adopts_legacy",
    # [[aggregators]] / [[aggregators.extract]] — `host` plus any EXTRACTABLE_FIELDS name
    "host", "company_actual", "title_actual", "description_actual",
    "work_arrangement_actual", "salary_min_actual", "salary_max_actual",
    "salary_currency_actual", "geo_fit_actual", "application_url",
})


# What each extractable field is called on the settings page. The names in
# `config.EXTRACTABLE_FIELDS` are database column names (`work_arrangement_actual`), which is
# the right vocabulary for a config file and the wrong one for a reader being shown what a
# board's patterns pull off a page. Deliberately spelled out here rather than imported from
# `config` — this module stays free of the loader (see the module docstring), the same reason
# COLLECTION_MEMBER_KEYS restates those names above; `tests/test_settings.py` drift-locks both
# against the real set, so a new extractable field fails the suite instead of rendering as a
# bare column name.
EXTRACT_FIELD_LABELS: dict[str, str] = {
    "company_actual": "Employer",
    "title_actual": "Job title",
    "description_actual": "Job description",
    "work_arrangement_actual": "Remote or on-site",
    "salary_min_actual": "Salary, bottom of range",
    "salary_max_actual": "Salary, top of range",
    "salary_currency_actual": "Salary currency",
    "geo_fit_actual": "Location fit",
    "application_url": "Application link",
}


# ── Resolution: a field plus the value a given file gives it ──────────────────────────────

@dataclass(frozen=True)
class Resolved:
    """One catalog field paired with what a particular config file says about it.

    ``display`` is what the page shows — already masked for a secret, so a template can never
    print a credential by reaching for the wrong attribute. ``raw`` is kept for the few
    renderers that need the real type (a checkbox, a list), and is None for a secret: the
    plaintext reaches the page only through the reveal endpoint, never the initial render.
    """
    field: Field
    raw: object
    is_set: bool
    display: str

    # Whether a real value is in effect that the user did not choose. Derived from `display`
    # rather than from the catalog, because the default now comes from a file this module
    # does not read — so "is there a default?" is answerable only from what was resolved.
    has_default: bool = False

    # Where an unset-and-undefaulted value came from instead — a dotted source like
    # "[ai].model", supplied by the caller (ai_config.inherited_settings). Kept as the
    # caller's string rather than derived here: this module declares the schema and does not
    # know the cascades, and guessing one would be a claim the resolvers might not honour.
    inherited_from: str | None = None

    # An inert.Inert (why it currently does nothing, and the dotted path of the setting that
    # would activate it) or None. Orthogonal to the badge states above: an inert field may be
    # set, defaulted or inherited, and is still inert — which is the distinction the page
    # draws, since "a shipped value waiting for the feature" and "you set this and it isn't
    # running" want different words. Held opaquely and supplied by the caller for the same
    # reason as inherited_from: the rules are about feature behaviour, which this module
    # doesn't know.
    inert: object | None = None

    # Advice about the value that IS in effect — it works, but we'd counsel against it. A
    # different axis again from `inert` ("configured but does nothing"): an inert setting is
    # idle, this one is running and doing its job less well than it could. Supplied by the
    # caller for the same reason as the two above — judging a model needs the pricing table,
    # which this module deliberately cannot read.
    advice: str | None = None

    @property
    def is_dormant(self) -> bool:
        """Inert, and a value the user didn't choose — shipped or inherited. Informational:
        it is how a feature comes with sensible settings ready for the day you enable it."""
        return self.inert is not None and not self.is_set

    @property
    def is_inactive(self) -> bool:
        """Inert, and the user's OWN value. Actionable, in a way dormant isn't: either the
        gate was meant to be on, or this line is a leftover."""
        return self.inert is not None and self.is_set

    @property
    def is_default(self) -> bool:
        """A real value is in effect that the user didn't choose, taken from the shipped file."""
        return not self.is_set and self.has_default

    @property
    def is_inherited(self) -> bool:
        """Unset here, but another key supplies it — a different thing from `default`, and the
        two are mutually exclusive by construction (a key with a shipped default never falls
        through to a parent)."""
        return not self.is_set and not self.has_default and self.inherited_from is not None


def _as_display(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (list, tuple)):
        return "\n".join(str(v) for v in value)
    return str(value)


def label_for(dotted: str) -> str:
    """A catalogued field's plain-English label, or the dotted path if it isn't one.

    Used to phrase the "turn this on" nudge in the words the page itself uses for that
    control, rather than making the reader map `descriptions.use_ai_on_descriptions` back to
    the switch two rows up. Falls back to the path so an uncatalogued gate still points
    somewhere real.
    """
    for f in FIELDS:
        if f.dotted == dotted:
            return f.label
    return dotted


def resolve_field(f: Field, raw: dict, defaults: dict | None = None,
                  inherited: "dict[str, tuple[object, str]] | None" = None,
                  inert: "dict[str, str] | None" = None,
                  advice: "dict[str, str] | None" = None) -> Resolved:
    """Pair a field with the value ``raw`` gives it, falling back to the shipped default.

    Falling back here rather than in the template is what lets the page say "180 days
    (default)" for a key the file never mentions — which is most of them, and is the
    difference between a settings page and a dump of the file.

    ``defaults`` is the parsed shipped file for this field's tier —
    ``AppConfig.shipped_defaults`` when ``raw`` is the canonical config,
    ``AppConfig.lens_defaults`` when it is a lens file — so the page reports what the app
    will actually use rather than a number this module claims separately. Passing None means
    "nothing ships a default for this dict", which is now only true of a test's stub.
    """
    value = value_in(raw, f.path)
    is_set = value is not None
    shown = value if is_set else default_for(f, defaults)
    has_default = not is_set and shown is not None
    # Only now, with nothing from the file and nothing shipped, does a parent key get a look
    # in — so an explicit value and a shipped default both still win, and the badge states
    # stay mutually exclusive.
    source = None
    if not is_set and not has_default and inherited:
        inherited_value, source = inherited.get(f.dotted, (None, None))
        if inherited_value is None:
            source = None            # the parent is unset too: genuinely nothing in effect
        else:
            shown = inherited_value
    entry_inert = (inert or {}).get(f.dotted)
    entry_advice = (advice or {}).get(f.dotted)
    if f.kind == "secret":
        # Never carry the plaintext past this point: `raw` is what a template reaches for
        # when it wants a checkbox state or a list, and a secret has no such use. An inherited
        # credential is masked exactly like an owned one — the reveal endpoint is the only way
        # to the plaintext either way.
        return Resolved(f, None, is_set, mask_secret(shown), has_default, source,
                        entry_inert, entry_advice)
    return Resolved(f, shown, is_set, _as_display(shown), has_default, source,
                    entry_inert, entry_advice)


def resolve_section(section: Section, raw: dict, defaults: dict | None = None,
                    inherited: "dict[str, tuple[object, str]] | None" = None,
                    inert: "dict[str, str] | None" = None,
                    advice: "dict[str, str] | None" = None) -> tuple[Resolved, ...]:
    """Every field of a section, resolved against one raw config dict."""
    return tuple(resolve_field(f, raw, defaults, inherited, inert, advice)
                 for f in section.fields())

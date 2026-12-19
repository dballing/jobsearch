"""Live-pricing drift check for the shipped model_pricing.json table.

Anthropic doesn't expose per-token prices via the Models API — the only machine-readable
source is the public pricing page — so this fetches that page's markdown and compares its base
input/output per-MTok rates against the shipped pricing table. A rate change (or a current
model we forgot to price) then surfaces within a day instead of silently skewing every cost
line.

Kept off the hot path so it doesn't undermine the otherwise-hermetic test suite: the markdown
is cached on disk for 24h (network hit only on a cold/stale cache), a fetch failure falls back
to a stale cache and finally to "skip", and the pytest wrapper fails *only* on a real price
mismatch. The parsing/compare logic is split into pure functions so it unit-tests without any
network; see tests/test_pricing_live.py.
"""
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
import warnings

from ai_config import (model_pricing, override_is_silenced, pricing_overrides,
                       shipped_pricing)

PRICING_URL = "https://platform.claude.com/docs/en/about-claude/pricing.md"
CACHE_TTL_SECONDS = 24 * 60 * 60
# System temp (not the repo) so the cache persists across runs on a dev machine without being
# committed or needing a .gitignore entry; overridable for tests.
_DEFAULT_CACHE = os.path.join(tempfile.gettempdir(), "jobsearch_pricing_cache.json")


def parse_price(cell: str) -> "float | None":
    """Pull the dollar figure out of a '$5 / MTok' pricing cell, or None if the cell has none."""
    m = re.search(r"\$([\d.]+)", cell)
    return float(m.group(1)) if m else None


def display_to_model_id(display: str) -> str:
    """Map a pricing-table display name to its API model id: 'Claude Opus 4.8' → 'claude-opus-4-8'.
    Trailing markdown links/parentheticals (e.g. a '([retired …])' note) are dropped first."""
    name = re.split(r"[(\[]", display)[0].strip()
    return name.lower().replace(" ", "-").replace(".", "-")


# A row qualified "(for prompts over N tokens)" is a long-prompt SURCHARGE tier, not a separate
# model: the page lists one model id twice, once per tier. Our tables hold a single rate per
# model with no notion of prompt length, so the base tier is the one we keep. Without this the
# two rows collapse onto the same id and whichever the page happens to list LAST silently wins —
# which is how Claude Haiku 5.5 read as $0.50/$2.50 (its >100k rate) instead of the $0.10/$0.50
# that every prompt this app sends would actually bill at, a 5x overstatement.
_SURCHARGE_TIER_RE = re.compile(r"for prompts over", re.I)


def parse_model_pricing_table(markdown: str) -> "dict[str, dict[str, float]]":
    """Extract {model_id: {input, cache_write, cache_read, output}} in $/MTok from the page's
    'Model pricing' table — the same four keys the pricing tables store, so they compare directly.

    Scoped to the one table whose header carries 'base input', so the half-price Batch table
    (and every other table on the page) is ignored — matching on those would produce spurious
    mismatches. Returns {} when that table can't be found, which the caller treats as
    'couldn't parse, skip' rather than a failure."""
    prices: "dict[str, dict[str, float]]" = {}
    in_table = False
    for line in markdown.splitlines():
        s = line.strip()
        if not in_table:
            # The Model-pricing header is the anchor. Matched case-insensitively and without the
            # trailing 'tokens' because the page has already re-cased this header once ('Base
            # Input Tokens' -> 'Base input tokens'), which silently blanked the check; prose
            # capitalization is editorial churn, not a pricing change, so don't depend on it.
            # Still unambiguous: the other model tables head their columns 'Batch input',
            # 'Additional input tokens' or plain 'Input', none of which contain 'base input'.
            if s.startswith("|") and "base input" in s.lower():
                in_table = True
            continue
        if not s.startswith("|"):
            break                        # first non-table line ends the section
        if set(s) <= set("|-: "):
            continue                     # header/body separator row (|---|---|)
        cells = [c.strip() for c in s.strip("|").split("|")]
        if len(cells) < 6:               # Model | Base Input | 5m | 1h | Hits | Output
            continue
        if _SURCHARGE_TIER_RE.search(cells[0]):
            continue                     # long-prompt tier of a model already priced above
        # The 1h cache-write column (cells[3]) is skipped: our tables only know the 5m TTL,
        # which is what every call site uses.
        rates = {"input":       parse_price(cells[1]),
                 "cache_write": parse_price(cells[2]),
                 "cache_read":  parse_price(cells[4]),
                 "output":      parse_price(cells[-1])}
        model_id = display_to_model_id(cells[0])
        # First row wins on any id collision, so a later variant of a model can never quietly
        # redefine its rates — the surcharge skip above is the known case, this is the backstop.
        if all(v is not None for v in rates.values()) and model_id not in prices:
            prices[model_id] = rates
    return prices


def parse_retired_model_ids(markdown: str) -> "set[str]":
    """Model ids the page marks '(retired…)' in their display name. They stay listed for the
    clouds that still serve them, but we can't call them, so they're excluded from the
    'unpriced model' nag — otherwise it would grow a permanent tail of models we'll never use.
    Their *prices* are still compared if we happen to carry one."""
    retired = set()
    # Scanned off the raw rows, not the parsed ids, because display_to_model_id deliberately
    # strips the '([retired …])' parenthetical that carries the signal. Rows from the other
    # model tables (batch etc.) name the same models, so matching them too is harmless.
    for line in markdown.splitlines():
        s = line.strip()
        if s.startswith("|") and "retired" in s.lower():
            retired.add(display_to_model_id(s.strip("|").split("|")[0].strip()))
    return retired


def missing_from_repo(live: "dict[str, dict[str, float]]", retired: "set[str]") -> "list[str]":
    """Live, callable models that nothing prices. Anything we can call but can't price silently
    costs $0 in the spend ledger, which understates every cost figure — so these get surfaced for
    adding rather than ignored.

    Checked against the MERGED table: a model the user has already priced locally is solved for
    them, and nagging about it would just train them to ignore the warning."""
    priced = model_pricing()
    return sorted(m for m in live if m not in priced and m not in retired)


def _compare(table: "dict[str, dict[str, float]]", live: "dict[str, dict[str, float]]",
             label: str) -> "list[str]":
    """Mismatch lines for every rate that disagrees, across models priced in both tables.

    All four billed rates are checked, not just base input/output: the cache rates are derived
    from input by a multiplier that is standard but not universal (Fable/Mythos 5.1 bill cache
    hits at 0.025x, a footnote the table itself doesn't show), so a derived-but-wrong cache rate
    is exactly the kind of quiet error worth catching.

    A model on only one side is not a mismatch: a repo-only model has nothing to compare against,
    and a live-only one is reported by missing_from_repo. Rounded to 4dp for float noise."""
    problems = []
    for model, pricing in table.items():
        if model not in live:
            continue
        for rate in ("input", "cache_write", "cache_read", "output"):
            repo_rate = round(pricing[rate] * 1_000_000, 4)
            live_rate = round(live[model][rate], 4)
            if repo_rate != live_rate:
                problems.append(
                    f"{model} {rate}: {label} ${repo_rate} vs live ${live_rate} per MTok")
    return problems


def compare_to_repo(live: "dict[str, dict[str, float]]") -> "list[str]":
    """Drift between the SHIPPED table and live pricing. This is the hard failure.

    Deliberately ignores local overrides: they're the user's data, and a deliberate override
    (a pre-announcement price, a negotiated rate) must not be able to fail our suite."""
    return _compare(shipped_pricing(), live, "repo")


def override_problems(live: "dict[str, dict[str, float]]") -> "list[str]":
    """Advisory findings about local overrides — never fatal. Two shapes, both silent rot:

    * **redundant** — the shipped table has caught up and now agrees with the override, so the
      override does nothing *today*. It's still dangerous: it keeps winning, so the next time
      Anthropic changes that price and we ship the correction, the stale local copy silently
      overrides it. Flagged so it gets deleted while it's still harmless.
    * **disagrees** — the override contradicts the published page. Usually a typo or a rate
      that moved; occasionally deliberate. Either way the ledger is being priced off it, and
      rows are priced at call time, so a wrong one can't be repaired after the fact.

    An entry with ``suppress_drift_warning`` opts out of both (a negotiated rate has no reason
    to match the public page). That silences only these lines — the override disclosure the
    batch entry points print is not suppressible.
    """
    out = []
    overrides = pricing_overrides()
    # Everything here is about *today's* price, since that's what the published page states —
    # a historical period of an override has nothing live to be compared against.
    merged    = model_pricing()
    shipped   = shipped_pricing()
    for model in sorted(overrides):
        if override_is_silenced(model):
            continue
        if model not in merged:
            continue        # override timeline doesn't cover now; disclosed elsewhere, not drift
        if overrides[model]["_shipped"] and model in shipped and merged[model] == shipped[model]:
            out.append(f"{model}: local override now matches the shipped price — it is redundant "
                       f"and safe to delete (leaving it means it will silently win the next time "
                       f"this model's price changes)")
            continue
        for line in _compare({model: merged[model]}, live, "local override"):
            out.append(line + " — check the override, or set \"suppress_drift_warning\": true "
                              "if the difference is intentional")
    return out


class _PermanentRedirectRecorder(urllib.request.HTTPRedirectHandler):
    """Follows redirects like the default handler (so a moved page still fetches) but records the
    target of any *permanent* (301/308) redirect — the signal that PRICING_URL should be repointed.
    Temporary redirects (302/303/307) are followed silently and not recorded."""

    def __init__(self):
        self.permanent_to = None

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if code in (301, 308):
            self.permanent_to = newurl
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _http_get(url: str, timeout: float = 15) -> "tuple[str, str | None]":
    """GET `url`, following redirects, returning (body_text, permanent_redirect_target_or_None).
    The second value is set only when a 301/308 was followed. Raises urllib.error.HTTPError on a
    4xx/5xx and OSError/URLError on a connection failure — same as urllib — so the caller branches
    on structural vs transient failures. Kept separate from the cache logic so both unit-test
    without a live server."""
    recorder = _PermanentRedirectRecorder()
    opener = urllib.request.build_opener(recorder)
    req = urllib.request.Request(url, headers={"User-Agent": "jobsearch-pricing-check"})
    with opener.open(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8"), recorder.permanent_to


def load_pricing_markdown(cache_path: str = _DEFAULT_CACHE, ttl: int = CACHE_TTL_SECONDS,
                          url: str = PRICING_URL, now: "float | None" = None) -> "str | None":
    """Return the pricing-page markdown, cached on disk for `ttl` seconds — network hit only on
    a cold or stale cache. On a fetch failure, fall back to a stale cache if one exists (so the
    check still runs offline against last-known pricing); return None only when there's nothing
    cached AND the fetch failed, which signals the caller to skip. `now`/`url`/`cache_path` are
    injectable so the cache/fallback logic is unit-testable without the clock or the network."""
    now = time.time() if now is None else now
    try:
        with open(cache_path, encoding="utf-8") as f:
            cached = json.load(f)
    except (OSError, ValueError):
        cached = None
    if cached and (now - cached.get("fetched_at", 0)) < ttl:
        return cached["markdown"]
    try:
        markdown, redirected_to = _http_get(url)
    except urllib.error.HTTPError as e:
        # The server answered with an error status (404 = page moved/renamed; 5xx = down). Unlike
        # being offline, this is a structural break in the check itself worth surfacing — warn so
        # PRICING_URL gets fixed — then fall back to a stale cache if we have one, else skip. The
        # warning shows in pytest's summary even when we then validate against the stale cache.
        warnings.warn(
            f"Pricing page fetch got HTTP {e.code} for {url} — the page may have moved/renamed; "
            "the drift check is running on cached data or skipping. Update pricing_check.PRICING_URL.",
            stacklevel=2)
        return cached["markdown"] if cached else None
    except Exception:
        # Offline / DNS / timeout / connection refused — transient and external; stay quiet and
        # fall back to a stale cache if present, else return None so the caller skips.
        return cached["markdown"] if cached else None
    if redirected_to:
        # A permanent (301/308) redirect was followed: the fetch succeeded, so the check still runs
        # correctly this time, but PRICING_URL now points at a stale location that will eventually
        # 404 — surface it so it gets repointed. Temporary redirects don't reach here.
        warnings.warn(
            f"Pricing page permanently redirected to {redirected_to} (from {url}) — the fetch "
            "still worked, but update pricing_check.PRICING_URL before the old URL is retired.",
            stacklevel=2)
    try:
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump({"fetched_at": now, "markdown": markdown}, f)
    except OSError:
        pass                             # caching is best-effort; a write failure just re-fetches
    return markdown

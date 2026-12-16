#!/usr/bin/env python3
# requires Python 3.11+
"""Read the real employer (and anything else the page names) off an aggregator job page.

Why this is half-manual. Aggregators (Haystack, Jobgether, …) repost jobs under their own
name and hide the employer. The obvious automation — follow the posting's application URL
and parse the employer off it — cannot be built from what we have:

  * the LinkedIn feed carries NO apply_url (the actor's ``external_apply_url`` was removed in
    June 2026 with no replacement; see ingest.py), so there is no link to follow;
  * the description is anonymized on purpose ("a retirement benefits fintech", "on behalf of
    a partner company") — the employer name is simply absent from it;
  * LinkedIn's own pages withhold the offsite apply URL from unauthenticated requests (it is
    behind the sign-in modal), and rate-limit hard;
  * matching the posting against the aggregator's site by title is unreliable — several
    employers list the identical title, and attributing the WRONG employer is worse than
    leaving one masked.

What IS reliable: the aggregator's job page itself, which is ordinary server-rendered HTML
naming the employer plainly. The only step that can't be automated is *discovering* that
URL — and the user is already looking at that page when they click Apply. So they paste it,
and this module does the part that was always meant to be automatic.

Everything except :func:`fetch_and_extract` is pure, so the parsing is unit-tested against a
saved page with no network.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from html import unescape

from viability import host_from_url, normalize_org

# Short, because this runs inline on a user-facing request: the user is sitting there waiting
# with the page already open in another tab. A slow aggregator should fail fast enough to
# retry rather than hang the preview panel.
DEFAULT_TIMEOUT = 10

# Generic, no-identity User-Agent. This is the user's private job search; nothing about them
# (name, email, which lens, which job) is ever sent to an aggregator.
_USER_AGENT = "Mozilla/5.0 (compatible; jobsearch/1.0; +local-personal-use)"

# Guard against a response that isn't a web page at all (a huge PDF, a tarball). We only ever
# regex HTML; anything past this is a misdirected paste, not a job posting.
_MAX_BYTES = 4_000_000


class UnmaskError(Exception):
    """A pasted URL we refuse or a fetch that failed. The message is shown to the user
    verbatim, so it has to say what to do next, not just what went wrong."""


def _compare_key(text: str) -> str:
    """Loose equality key for deciding whether two extracted values say the same thing.

    This is ``viability.normalize_org`` reused deliberately rather than reimplemented: case,
    punctuation and spacing differ constantly between two reads of the same page (one from a
    link's text, one from the ``<title>``), and none of those differences mean the patterns
    disagree. It is org-shaped — it also strips a trailing ".com"/".io" — which is harmless
    for the non-employer fields: a *job title* ending in a TLD-like suffix doesn't occur, and
    if one did the only effect would be two candidates agreeing over a trailing dot-suffix."""
    return normalize_org(text)


@dataclass(frozen=True)
class Candidate:
    """One extracted value plus where it came from, so a disagreement can name its sources."""
    value: str
    source: str          # "pattern 1" / "built-in: JSON-LD" / "built-in: <title>"
    chained: bool = False
    """True when this value is itself a configured aggregator's name — i.e. the page named
    another middleman rather than the employer.

    Aggregators chain: a Haystack posting's apply link lands on Dice, and Dice's page is the
    one that finally names DivIHN. Reading "Dice" off such a page and storing it as the
    employer would not unmask anything — it would re-mask the job under a *different* name,
    and worse, it would clear the masked badge (the to-do marker) in the process. So the
    extractor marks it and the caller refuses to apply it; the user follows the next hop and
    pastes that page instead."""


@dataclass(frozen=True)
class FieldResult:
    """Every candidate found for one field, and whether they agree.

    Agreement matters: patterns are ALL run rather than stopping at the first hit, because a
    configured list does double duty — a fallback for when a site change breaks one pattern,
    and a cross-check when two read the same fact from different parts of the page. Stopping
    early throws the cross-check away and lets a pattern that has started matching the wrong
    element (a "similar companies" sidebar, say) return a wrong employer silently."""
    candidates: tuple[Candidate, ...]

    @property
    def agreed(self) -> bool:
        """True when every candidate says the same thing. Compared through
        :func:`_compare_key` so "Human Interest" and "human-interest" agree instead of nagging
        over punctuation — a *genuine* split ("Human Interest" vs "Human Interest, Inc.", or
        "Creative Project Manager" vs "Senior Creative Project Manager") still disagrees,
        which is the prompt to pick one or drop the weaker pattern from config."""
        keys = {_compare_key(c.value) for c in self.candidates}
        return len(keys) == 1

    @property
    def chained(self) -> bool:
        """True when every candidate merely names another aggregator — a dead end, not an
        answer. Not `any()`: if one pattern found the real employer and another found the
        middleman, that is an ordinary disagreement for the user to resolve."""
        return bool(self.candidates) and all(c.chained for c in self.candidates)

    @property
    def value(self) -> "str | None":
        """The agreed value, or None when the candidates conflict.

        None on conflict is deliberate: the caller must not auto-fill a guess. The UI shows
        every candidate and lets the user pick, which turns a silent wrong answer into a
        visible one-click decision — and the user is already confirming before save anyway."""
        return self.candidates[0].value if (self.candidates and self.agreed) else None


def rule_for_host(url: object, aggregators) -> tuple:
    """``(Aggregator, ExtractRule)`` whose host covers ``url``, or ``(None, None)``.

    Matching is subdomain-aware and walks most-specific-first, so a block for
    "haystackapp.io" covers "us.haystackapp.io" while a block naming that subdomain
    explicitly wins over it. This is the same rule (and the same reason) as
    ``viability.matched_reject_domain``: anchor at a label boundary so "haystackapp.io" never
    catches "nothaystackapp.io", and resolve overlaps deterministically rather than by
    whichever entry iteration happened to reach first."""
    host = host_from_url(url)
    if not host:
        return (None, None)
    by_host = {}
    for agg in aggregators or ():
        for rule in agg.extracts:
            # First writer wins per host; duplicates inside one aggregator are already a
            # ConfigError, and across two aggregators the first listed is the deterministic
            # choice (config order is the user's stated preference).
            by_host.setdefault(rule.host, (agg, rule))
    if not by_host:
        return (None, None)
    labels = host.split(".")
    for i in range(len(labels)):                 # most specific suffix first
        hit = by_host.get(".".join(labels[i:]))
        if hit:
            return hit
    return (None, None)


def _clean(text: object) -> str:
    """Normalize one captured value: unescape entities, strip tags, collapse whitespace.

    Captures come out of raw HTML, so "Moody&#39;s   Analytics" and a stray nested <span> are
    both ordinary. Done once here so every pattern — configured or built-in — yields a value
    that can go straight into the company field without the user tidying it."""
    s = re.sub(r"<[^>]+>", " ", str(text or ""))
    return " ".join(unescape(s).split())


def is_aggregator_name(value: str, names) -> bool:
    """True when `value` names one of the configured aggregators.

    Compared through :func:`_compare_key`, the same loose equality used for agreement, so
    "Dice", "dice" and "Dice.com" all resolve to the same middleman."""
    key = _compare_key(value)
    return bool(key) and key in {_compare_key(n) for n in (names or ())}


def _apply_patterns(html: str, patterns, names=()) -> list[Candidate]:
    """Run every configured pattern for one field, in config order."""
    out = []
    for i, rx in enumerate(patterns, start=1):
        m = rx.search(html)
        if not m:
            continue
        value = _clean(m.group("value"))
        if value:
            out.append(Candidate(value=value, source=f"pattern {i}",
                                 chained=is_aggregator_name(value, names)))
    return out


def _jsonld_jobposting(html: str) -> "dict | None":
    """The page's schema.org JobPosting object, if it has one.

    Many ATSs emit this and it is the most trustworthy signal when present — but plenty of
    aggregators don't (Haystack's JSON-LD describes Haystack the *site*, not the posting),
    which is why everything built on it is a fallback rather than the primary path. A
    malformed block is skipped rather than fatal: pages routinely carry several, and one bad
    one shouldn't throw away a good one."""
    for block in re.findall(
            r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", html, re.S | re.I):
        try:
            data = json.loads(block)
        except (ValueError, TypeError):
            continue
        for item in (data if isinstance(data, list) else [data]):
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                return item
    return None


def _jsonld_employer(html: str) -> "str | None":
    """The employer from a JobPosting's ``hiringOrganization`` (a string or an object)."""
    item = _jsonld_jobposting(html)
    if not item:
        return None
    org = item.get("hiringOrganization")
    name = org.get("name") if isinstance(org, dict) else org
    return _clean(name) or None if isinstance(name, str) and name.strip() else None


def _jsonld_title(html: str) -> "str | None":
    """The role name from a JobPosting's ``title``.

    Deliberately the ONLY built-in title extractor. The ``<title>`` element can't serve as
    one the way it does for the employer: its head segment carries whatever chrome the site
    prepends ("Apply with Auto Apply: Senior Technical Program Manager at …"), and a title
    with a plausible-looking prefix glued on is worse than no suggestion at all — the user
    has to notice it to reject it. Sites that need the ``<title>`` get a configured pattern
    that knows their exact prefix."""
    item = _jsonld_jobposting(html)
    title = (item or {}).get("title")
    return _clean(title) or None if isinstance(title, str) and title.strip() else None


# "<Job title> at <Employer> | <Site>" — the shape most aggregators give their job pages.
# The employer is taken from the LAST " at " before the trailing separator, because job titles
# contain " at " far more often than employer names do ("Engineer at Scale at Acme").
_TITLE_RE = re.compile(r"<title[^>]*>(?P<text>[^<]{3,300})</title>", re.S | re.I)


def _title_employer(html: str) -> "str | None":
    """The employer from a ``<title>`` of the form "… at <Employer> | <Site>"."""
    m = _TITLE_RE.search(html)
    if not m:
        return None
    text = _clean(m.group("text"))
    # Drop the trailing site-name segment ("… | Haystack") before looking for " at ".
    head = re.split(r"\s[|–—-]\s", text)[0]
    parts = re.split(r"\s+at\s+", head, flags=re.I)
    if len(parts) < 2:
        return None
    employer = _clean(parts[-1])
    return employer or None


# Built-in extractors, by the override column they fill — the safety net for a site nobody
# has written a rule for yet. Each entry is (label, extractor); they run in order and every
# hit becomes a candidate, so two built-ins that disagree surface as a conflict exactly like
# two configured patterns would.
_BUILTINS = {
    "company_actual": (("JSON-LD", _jsonld_employer), ("<title>", _title_employer)),
    "title_actual":   (("JSON-LD", _jsonld_title),),
}


def extract_fields(html: str, rule, aggregator_names=()) -> "dict[str, FieldResult]":
    """Every override field this page yields, each with all of its candidates.

    Configured patterns run first (all of them — see :class:`FieldResult`). A field's
    built-in extractors are tried only when that field has no configured pattern or none of
    them matched: they are a safety net for a site we haven't written a rule for, not a vote
    to be counted against a rule the user deliberately wrote. A field with no candidates is
    simply absent from the result — never a guess."""
    # Only the employer can be a middleman's name; a job title never is. Passing the names
    # through per-field keeps the chain check from firing on an unrelated field that happens
    # to read like one.
    chainable = {"company_actual": aggregator_names}
    out: dict[str, FieldResult] = {}
    patterns = dict(getattr(rule, "patterns", {}) or {})
    for field_name, pats in patterns.items():
        found = _apply_patterns(html, pats, chainable.get(field_name, ()))
        if found:
            out[field_name] = FieldResult(candidates=tuple(found))

    for field_name, extractors in _BUILTINS.items():
        if field_name in out:
            continue
        names = chainable.get(field_name, ())
        builtin = [Candidate(value=v, source=f"built-in: {label}",
                             chained=is_aggregator_name(v, names))
                   for label, fn in extractors if (v := fn(html))]
        if builtin:
            out[field_name] = FieldResult(candidates=tuple(builtin))
    return out


def fetch_page(url: str, timeout: float = DEFAULT_TIMEOUT) -> str:
    """GET ``url`` and return its HTML. The only networked function in this module."""
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT,
                                               "Accept": "text/html,*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(_MAX_BYTES + 1)
            charset = resp.headers.get_content_charset() or "utf-8"
    except urllib.error.HTTPError as exc:
        raise UnmaskError(
            f"The aggregator returned HTTP {exc.code} for that URL. If the posting has been "
            "taken down, the employer can still be set by hand.") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise UnmaskError(f"Could not reach that URL ({exc}). Check the link and try again.") from exc
    if len(raw) > _MAX_BYTES:
        raise UnmaskError("That URL returned far too much data to be a job posting.")
    return raw.decode(charset, "replace")


def fetch_and_extract(url: str, aggregators, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """Fetch an aggregator job page and read whatever the config says it carries.

    Raises :class:`UnmaskError` — with a message written for the user — when the URL is one we
    will not fetch. The host allow-list is the real guard: it keeps this from becoming a
    general-purpose "make the server fetch any URL" button, and it catches the likeliest
    mistake (pasting the LinkedIn posting back in, which is exactly the page that does NOT
    name the employer)."""
    text = (url or "").strip()
    if not text:
        raise UnmaskError("Paste the aggregator URL that shows the real employer.")
    scheme = text.split(":", 1)[0].lower() if ":" in text else ""
    if scheme != "https":
        raise UnmaskError("Only https:// URLs can be looked up.")

    agg, rule = rule_for_host(text, aggregators)
    if rule is None:
        host = host_from_url(text) or "that host"
        raise UnmaskError(
            f"{host} isn't a configured aggregator. Add an [[aggregators]] entry with an "
            f"extract block for it, or set the employer by hand.")

    names = [a.name for a in (aggregators or ())]
    fields = extract_fields(fetch_page(text, timeout), rule, aggregator_names=names)
    return {"aggregator": agg.name, "host": rule.host, "fields": fields}

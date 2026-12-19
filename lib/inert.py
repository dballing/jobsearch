"""Settings that are configured but cannot do anything, because another setting gates them.

A key that silently does nothing is worse than one that errors: it reads as working, and the
only way to find out otherwise is to go read the code that was supposed to consume it. Every
rule here is the same shape — *you set X, but Y is off, so X is never consulted* — and every
one of them is a plausible mistake rather than a contrived one, usually because the gate and
the gated key are in different stanzas, or because the gate's default makes the pair look
live.

Three deliberate properties:

* **Pure, and keyed by the settings catalog's dotted path.** The batch entry points print
  these as startup notes; the settings page marks the same fields in place. One rule set, so
  a note in the ingest log and a badge on the page can't disagree.
* **Never fatal.** An inert key changes no behaviour, and failing a 1am cron ingest over a
  harmless leftover is the worse trade. Same stance as `ai_config.warn_effort_ignored`.
* **Whose value it is decides how loudly it is said.** Every gated key here has a shipped
  default, and `config.toml.DEFAULT` deliberately pre-sets some of them behind an off switch
  so that enabling a feature gives a sensible setting rather than a blank. Those come back
  with ``declared=False``: the settings page shows them quietly ("default (dormant)") and
  the batch logs drop them, because a cron log restating the shipped defaults every run is
  one nobody reads. A key the user actually wrote comes back ``declared=True`` and is said
  out loud in both places — it is either a gate they meant to turn on, or a leftover.

What is deliberately NOT here: cases that already announce themselves. `[viability].enabled
= false` makes the whole stanza inert, but `rescore_viability.py` says so and exits; an
unpriced model is fatal; `use_ai_on_descriptions` with no key already warns; an unresolvable
`schedule_name` warns and lists the alternatives. Repeating those would dilute the notices
that aren't said anywhere else.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Inert:
    """Why a setting currently does nothing, and what would change that.

    ``gate`` is the dotted path of the setting that would activate it, or None where there
    isn't one to point at (a feed on the wrong actor has no switch to flip). Callers show it
    as a nudge — the reason alone tells you something is off without telling you what to go
    and turn on, which for `location_*` means hunting through a stanza for an empty string.
    """
    why: str
    gate: str | None = None
    # Did the USER write this key, or is it a shipped/inherited value sitting behind the
    # gate? Same fact, two audiences — see the module docstring.
    declared: bool = True
    # A settings-page tab where the fix is made (``"apify"`` → ``/settings#apify``), or None
    # for "the settings page" in general. A name, not a URL: this module is pure and knows no
    # routes, so the shell turns it into a link.
    target: str | None = None


# Gate → the keys it switches off, within one stanza. Written as data because the interesting
# part is the pairing, and a reader checking "is this list complete?" should not have to read
# control flow to do it.
_SHARED_RULES: tuple[tuple[str, str, bool, tuple[str, ...], str], ...] = (
    # (stanza, gate key, gate default, gated keys, why)
    ("basics", "auto_ghost", False, ("auto_ghost_days",),
     "auto-ghosting is off, so nothing is ever waiting this long"),
    ("basics", "fuzzy_dedup", True,
     ("fuzzy_desc_threshold", "fuzzy_title_threshold", "fuzzy_title_word_threshold",
      "fuzzy_title_id_gate"),
     "near-duplicate grouping is off, so no postings are ever compared"),
    ("descriptions", "use_ai_on_descriptions", False, ("model", "effort", "api_key"),
     "description tidying is off, so no reformatting call is ever made"),
)

_SEARCH_RULES: tuple[tuple[str, str, bool, tuple[str, ...], str], ...] = (
    ("viability", "auto_skip", False, ("auto_skip_confidence",),
     "auto-skip is off, so no job is ever skipped on its rating"),
)


def _section(cfg: dict, stanza: str, probe: str) -> dict:
    """A stanza of `cfg`, falling back to the bare top level for a `[basics]` key.

    The loader still accepts the layout that predates `[basics]`, and an un-migrated config
    is *more* likely to hold leftovers than a fresh one — so a rule that only looked under
    the stanza would stop firing exactly where it is most useful.
    """
    section = cfg.get(stanza, {}) or {}
    if stanza == "basics" and probe not in section and probe in cfg:
        return cfg
    return section


def _apply(effective: dict, declared: dict, rules) -> "dict[str, Inert]":
    out: dict[str, str] = {}
    for stanza, gate, gate_default, gated, why in rules:
        if _section(effective, stanza, gate).get(gate, gate_default):
            continue
        for key in gated:
            # The gate above reads the EFFECTIVE config, because its value is what decides
            # whether the feature runs: a fuzzy_dedup nobody wrote still gates, and reading
            # it from the file alone would make it look falsy and report everything.
            if key not in _section(effective, stanza, key):
                continue
            out[f"{stanza}.{key}"] = Inert(why, f"{stanza}.{gate}",
                                           declared=key in _section(declared, stanza, key))
    return out


def shared_settings(shared: dict, declared: dict | None = None) -> "dict[str, Inert]":
    """Inert keys in the system tier, as {dotted path: why}.

    `shared` is the EFFECTIVE config (gates are read from it, defaults included); `declared`
    is what `config.toml` itself says (`AppConfig.raw_canonical`) and decides which keys are
    the user's own. Pass both from any caller holding an overlaid config — omitting
    `declared` treats every shipped default as hand-written, which is only ever right for a
    dict that genuinely is one file's contents.
    """
    return _apply(shared, shared if declared is None else declared, _SHARED_RULES)


def search_settings(config: dict, declared: dict | None = None) -> "dict[str, Inert]":
    """Inert keys in one search, as {dotted path: why}. `declared` is the lens's own file
    (`Search.own`); see shared_settings for why the two dicts are not interchangeable."""
    own = config if declared is None else declared
    out = _apply(config, own, _SEARCH_RULES)
    viability = config.get("viability", {}) or {}
    declared_viability = (own.get("viability", {}) or {})
    # Not a boolean gate, so it can't be expressed as a rule row: the location sub-call only
    # happens when there is a geography prompt to run it against. Three keys go quiet on one
    # empty string, in a different part of the same stanza — the easiest of these to miss.
    if not str(viability.get("location_prompt") or "").strip():
        for key in ("location_model", "location_effort", "location_use_description"):
            if key in viability:
                out[f"viability.{key}"] = Inert(
                    "there is no location_prompt, so the location sub-call never runs",
                    "viability.location_prompt", declared=key in declared_viability)
    return out


def task_settings(task: dict, labels: dict | None = None) -> "dict[str, Inert]":
    """Inert keys on one `[[tasks]]` entry, as {bare key: why}.

    `labels` is the union of every search's `[labels]` map, which is what
    `config._build_label_names` consults before falling back to a task's `display`.
    """
    out: dict[str, str] = {}
    if task.get("exclude_ats_duplicates") and task.get("actor") == "careersite":
        # Measured on a real database: 3,989 of 4,000 LinkedIn items carry an `ats_duplicate`
        # flag (223 of them true) against 0 of 4,000 career-site items. The check runs for
        # every item regardless of actor, so there is no error — the condition just can never
        # be true. A plausible mistake, because the setting exists FOR the case where a
        # LinkedIn feed and a career-site feed cover one geography, making "set it on both
        # halves" the obvious reading.
        # No `gate` to name: the fix is to move the setting to the other feed, not to switch
        # something on here.
        out["exclude_ats_duplicates"] = Inert(
            "this is a careersite feed, and the 'ats_duplicate' flag it reads is emitted "
            "only by the linkedin actor — set it on the LinkedIn half of the pair")
    label = task.get("label")
    if task.get("display") and label and label in (labels or {}):
        # `display` is the pre-[labels] way of naming a label, and [labels] wins outright.
        # Worth catching because you would only reach for `display` if you didn't know
        # [labels] existed — so the odds of setting both unknowingly are highest here.
        out["display"] = Inert(
            f"[labels] already names {label!r}, and it wins — this legacy key is ignored")
    return out


def describe(scope: str, path: str, entry: "Inert | str") -> str:
    """One warning as a batch entry point prints it. Shared so the two logs read alike."""
    why = entry if isinstance(entry, str) else entry.why
    gate = None if isinstance(entry, str) else entry.gate
    where = f" in {scope}" if scope else ""
    nudge = f" Turn on {gate} to use it." if gate else ""
    return f"{path}{where} does nothing: {why}.{nudge}"


def install_notes(has_api_token: bool, searches: "tuple[tuple[str, int], ...]",
                  ) -> "list[Inert]":
    """Why this install cannot bring a job in, for an app-wide notice. ``[]`` when it can.

    The same vocabulary one scale up. Every other rule here is "you set X but Y is off"; these
    are "you set nothing, and nothing will happen" — which until now the app said nowhere. A
    config with no Apify credentials, or with no search that names a feed, is perfectly VALID,
    so the loader is happy, the first-run wizard never sees it (it is for a config that does
    not LOAD), and the jobs list serves an empty table for ever with nothing on screen saying
    why. An empty table reads as "nothing matched yet", which is indistinguishable from
    "nothing was ever going to arrive".

    ``searches`` is ``((search_id, feed_count), …)`` rather than the config objects, because
    this module is pure by contract — it is read by the batch entry points, the settings page
    and now the shell, and acquiring a config dependency would make `inert` unimportable from
    the one place (`tools/compare_scoring.py`'s second copy of `viability`) that must not have
    one.

    Deliberately NOT reported: a search with feeds but no criteria (scoring off is a supported
    choice and `rescore_viability.py` already says so and exits), and anything the wizard is
    mid-way through — this is for a config that loads, which is the state the wizard has left.
    """
    notes: list[Inert] = []
    if not has_api_token:
        notes.append(Inert(
            why=("No Apify API token is set, so nothing can be fetched — the jobs list will "
                 "stay empty however often ingest runs."),
            gate="basics.api_token"))
    if searches and not any(count for _sid, count in searches):
        notes.append(Inert(
            why=(f"No search has a feed yet, so there is nothing for ingest to read. Add an "
                 f"Apify task to "
                 + (f"“{searches[0][0]}”" if len(searches) == 1 else "one of your searches")
                 + "."),
            gate=None,
            # The Apify tab both creates a task (with its feed) and lists the ones you already
            # have. Only with a token: without one that tab can show nothing, and the token
            # note above already sends the reader to the right place.
            target="apify" if has_api_token else None))
    return notes

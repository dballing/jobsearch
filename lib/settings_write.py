#!/usr/bin/env python3
"""Turning a settings-page form submission into a set of TOML key writes.

Pure: no I/O, no Flask, no config loading. The route does the reading, verifying and writing
(`config.set_keys` / `verify_candidate` / `write_config_atomically`); everything here is
"what did the user actually ask for, and is it legal" — which is the half worth testing
exhaustively, because the failure modes are silent rather than loud. Three of them:

* **A masked secret posted back destroys the key.** `sk-ant-••••••••abcd` is a perfectly
  valid TOML string and the app would happily write it, after which nothing works and the
  original is gone. Secrets therefore render EMPTY and an empty submission means "unchanged",
  which is the only shape where the no-op case cannot overwrite anything.
* **A browser submits a textarea with CRLF line endings.** Saving a prompt you did not touch
  would then change every line of it — and `viability.prompt` feeds `prompt_hash`, so an
  untouched save would mark a whole search's scores stale and bill a re-score. Newlines are
  normalized before anything is compared.
* **A value equal to what the file already says must not be written.** The page renders
  inherited and defaulted values in their fields, so a plain save of an untouched form would
  otherwise PIN every one of them into the file — turning "I changed the ghost window" into a
  config that has frozen eleven other settings at today's shipped values.

Comparison is always against the DECLARED dict (`AppConfig.raw_canonical` / `Search.own`),
never the effective config: `_apply_resume` rewrites `[viability].prompt` in the effective
copy to fold the resume in, so comparing there would see a 13k-character blob where the file
holds 5k and conclude the user had edited it.
"""
from __future__ import annotations

from settings_schema import LENS, SECTIONS, Field, field_for, mask_secret, value_in

# The character `mask_secret` pads with. Any submitted credential containing it is a mask
# that came back from the page rather than a key someone typed, and is refused outright —
# checked as a substring, not against this field's own mask, so pasting the WRONG field's
# mask is caught too (it would be just as destructive and twice as confusing).
MASK_CHAR = "•"


class _Unchanged:
    """Sentinel: this field was submitted, but says nothing — leave the file alone.

    Distinct from None, which means *delete the key*. Only an empty secret produces it: for
    every other kind an empty box legibly means "unset this", but for a credential it means
    "I did not retype my API key", which is the normal case on every save.
    """
    def __repr__(self) -> str:                      # pragma: no cover - debugging aid
        return "UNCHANGED"
    def __bool__(self) -> bool:
        return False


UNCHANGED = _Unchanged()


def normalize_newlines(s: str) -> str:
    """CRLF/CR → LF. Browsers normalize textarea content to CRLF on submit (HTML spec), so
    without this a prompt that came out of the file as LF goes back in as CRLF — a changed
    value, a changed `prompt_hash`, and a four-figure re-score, from a save that changed
    nothing a human could see."""
    return s.replace("\r\n", "\n").replace("\r", "\n")


def coerce_field(f: Field, raw: object, *, current: object = None) -> tuple[object, "str | None"]:
    """One submitted value as the Python value to write. Returns ``(value, error)``.

    ``value`` is the value, or None to DELETE the key (which is what "reset to default" and
    "clear this box" both mean — with the shipped defaults in a tracked file, resetting a
    setting is deleting the line), or ``UNCHANGED``.

    ``current`` is the declared value, needed only to recognize a secret posted back masked.
    """
    if raw is None:
        return None, None                           # explicit reset
    if f.kind == "bool":
        if isinstance(raw, bool):
            return raw, None
        s = str(raw).strip().lower()
        if s in ("true", "on", "yes", "1"):
            return True, None
        if s in ("false", "off", "no", "0"):
            return False, None
        if s == "":
            return None, None
        return None, f"{f.label}: expected a yes/no value, got {raw!r}."
    if isinstance(raw, bool):
        return None, f"{f.label}: expected a value, got a checkbox."

    if f.kind == "secret":
        s = str(raw)                                # NOT stripped until after the empty test:
        if not s.strip():                           # a key is never whitespace, but a key with
            return UNCHANGED, None                  # a stray space is a key someone pasted.
        s = s.strip()
        if MASK_CHAR in s:
            return None, (f"{f.label}: that is the masked display value, not the key itself. "
                          f"Leave the box empty to keep the current one, or paste the real "
                          f"key. Nothing was written.")
        if current is not None and s == mask_secret(current):
            return None, (f"{f.label}: that is this key's own masked value. Nothing was "
                          f"written.")
        return s, None

    if f.kind in ("longtext",):
        # Whitespace is CONTENT here: a prompt ends with a newline and `encode_toml_value`
        # reproduces that exactly. Only the line endings are normalized.
        s = normalize_newlines(str(raw))
        return (None, None) if not s.strip() else (s, None)

    s = normalize_newlines(str(raw)).strip()
    if f.kind == "list":
        items = [ln.strip() for ln in s.split("\n")]
        items = [it for it in items if it]
        return (items or None), None
    if s == "":
        return None, None
    if f.kind == "number":
        try:
            # int-if-it-looks-like-one, so `180` does not come back as `180.0` and churn the
            # file. A threshold typed as `0.82` stays a float; TOML and every consumer accept
            # either, and matching what the user typed keeps the diff to the line they meant.
            value: float | int = int(s)
        except ValueError:
            try:
                value = float(s)
            except ValueError:
                return None, f"{f.label}: {s!r} is not a number."
        if f.bounds:
            lo, hi = f.bounds
            if lo is not None and value < lo:
                return None, f"{f.label}: must be at least {lo} (got {value})."
            if hi is not None and value > hi:
                return None, f"{f.label}: must be at most {hi} (got {value})."
        return value, None
    if f.kind == "choice":
        if f.choices and s not in f.choices:
            return None, (f"{f.label}: {s!r} is not one of {', '.join(f.choices)}.")
        return s, None
    return s, None                                  # text / path


def plan_changes(submitted: dict, declared: dict, scope: str,
                 rendered: "dict | None" = None
                 ) -> tuple[dict[tuple[str, str], object], list[str]]:
    """What to write, given ``{dotted: raw}`` and the declared file dict. Returns (plan, errors).

    The plan maps ``(stanza, key)`` to a Python value, or None to delete.

    Two no-op filters, and the second is the one that matters. A submitted value equal to what
    the FILE says is obviously nothing to write. But the page renders inherited and shipped
    values in their boxes — that is the point of the badges — so an untouched form posts them
    back, and against the declared dict (where they are absent) each would read as a new
    setting. One save of a tab nobody edited would then freeze a dozen values into the file,
    quietly opting the install out of every future change to a shipped default.

    ``rendered`` is ``{dotted: the value the page showed}``; a submission matching it on a key
    the file does not declare is dropped. The page's JS also sends only dirty fields, but that
    is a claim a client makes and this is a fact the server can check — and "pin this
    inherited value into my file" is not an action the UI offers, so there is nothing to lose
    by refusing to infer it.
    """
    rendered = rendered or {}
    plan: dict[tuple[str, str], object] = {}
    errors: list[str] = []
    for dotted, raw in submitted.items():
        f = field_for(dotted)
        if f is None:
            errors.append(f"{dotted} is not a known setting.")
            continue
        if f.scope != scope:
            errors.append(f"{f.dotted} belongs in the {f.scope} config, not this file.")
            continue
        if len(f.path) != 2:                        # every catalogued key is stanza.key today
            errors.append(f"{f.dotted} is not a writable shape.")
            continue
        current = value_in(declared, f.path)
        # The deprecated bare-top-level shape: the value is really at the file's top level, so
        # writing it under [basics] would create a SECOND copy of the same setting, and the
        # loader's fallback would keep reading the old one. Refuse and point at the migrator
        # rather than producing a file that disagrees with itself.
        if (current is not None and f.path[0] == "basics"
                and f.path[1] not in (declared.get("basics") or {})):
            errors.append(f"{f.dotted} is written as a bare top-level key. Run "
                          f"`./ingest.sh --fixbasics` first, then edit it here.")
            continue
        value, err = coerce_field(f, raw, current=current)
        if err:
            errors.append(err)
            continue
        if value is UNCHANGED:
            continue
        if value is None and current is None:
            continue                                # already absent; deleting is a no-op
        if value is not None and _same(value, current):
            continue                                # the file already says this
        if (value is not None and current is None
                and _same(value, rendered.get(dotted))):
            continue                                # unchanged from what the page displayed
        plan[(f.path[0], f.path[1])] = value
    return plan, errors


def _same(value: object, current: object) -> bool:
    """Equality as TOML sees it, which is not quite Python's.

    A list submitted as a list and stored as a list compares fine, but an int and a float of
    the same magnitude are the same TOML number for every consumer here while `180 == 180.0`
    already agrees — the case worth spelling out is bool, where Python's `True == 1` would
    call a checkbox equal to a count.
    """
    if isinstance(value, bool) != isinstance(current, bool):
        return False
    if isinstance(value, (list, tuple)) and isinstance(current, (list, tuple)):
        return list(value) == list(current)
    return bool(value == current)


def encoded_changes(plan: dict[tuple[str, str], object]) -> dict[tuple[str, str], "str | None"]:
    """The plan as `config.set_keys` wants it: encoded TOML text, or None to delete."""
    from config import encode_toml_value
    return {k: (None if v is None else encode_toml_value(v)) for k, v in plan.items()}


def expected_snapshot_keys(plan: dict[tuple[str, str], object], scope: str,
                           search_id: "str | None") -> set[str]:
    """The `config.effective_snapshot` keys this plan is allowed to move.

    Feeding these to `verify_candidate` as ``expect_changed`` is what makes the write
    verify-before-write in the strong sense: not merely "the result parses", but "the result
    differs from today in exactly the settings I submitted and in nothing else".

    The two tiers flatten differently, which is the whole reason this is a function rather
    than a comprehension at the call site. A lens's keys survive stanza-wise
    (``<id>.viability.effort``); the canonical's do not — ``_flatten_basics`` lifts
    ``[basics]`` to the top level, so a `[basics]` key is ``shared.<key>`` while every other
    global stanza is one opaque dict under ``shared.<stanza>``.
    """
    keys: set[str] = set()
    for stanza, key in plan:
        if scope == "lens":
            keys.add(f"{search_id}.{stanza}.{key}")
        elif stanza == "basics":
            keys.add(f"shared.{key}")
        else:
            keys.add(f"shared.{stanza}")
    return keys


# ── Feeds: the one collection whose inner keys ARE a known vocabulary ──────────────────────
# `[[tasks]]` sits between the two kinds of thing this module handles. Its keys are not
# catalogued `Field`s (there is no single "the label" setting — there is one per feed), but
# unlike `[company_aliases]` they are not the user's own words either: the set is fixed and
# `ingest.py` reads exactly these names. So the coercion is hand-written here rather than
# derived from the catalog, and kept pure for the same reason everything else here is.

# Keys the editor owns, and what shape each has to be. `display` is deliberately absent: it is
# the legacy predecessor of `[labels]`, the page says so, and offering a field for it would
# invite new uses of a key we want to see less of. An existing one is left untouched, since a
# per-entry write only touches the keys it is given.
FEED_BOOL_KEYS = ("exclude_ats_duplicates", "reset_on_change", "fuzzy_dedup")
FEED_TEXT_KEYS = ("label", "label_from_input")


def coerce_feed(submitted: dict, kinds: "tuple[str, ...]", *,
                new: bool = False) -> tuple[dict, list[str]]:
    """One feed form as ``({key: value|None}, errors)``; None means *delete this key*.

    The tri-state is the whole job. A feed's booleans are "on", "off" and **absent**, and
    absent is not a synonym for off: `reset_on_change` and `fuzzy_dedup` are per-feed
    OVERRIDES of a global, so writing `false` where the user meant "don't override" pins the
    feed against a global they may later change, silently and in the direction they didn't
    choose. The form sends null for that, and null deletes the line.

    An empty text box is likewise a deletion rather than `""` — `label = ""` is a label, and a
    job carrying it lands in a filter-bar group with no name.
    """
    values: dict[str, "object | None"] = {}
    errors: list[str] = []

    name = str(submitted.get("name") or "").strip()
    if not name:
        errors.append("An Apify task name is required — it is what the feed fetches.")
    values["name"] = name

    actor = submitted.get("actor")
    actor = str(actor).strip() if actor is not None else ""
    # A NEW feed must say which extractor reads it. The page pre-selects the kind when the
    # task's actor is one we know (`apify_catalog.actor_kind_for`) and otherwise leaves the
    # box EMPTY rather than on LinkedIn — so "no kind" here means nobody chose, and quietly
    # writing the default would be a guess: a career-site task read by the LinkedIn extractor
    # fails with no error anywhere. An EDIT keeps the old meaning (absent = the default),
    # because a feed already in a file without `actor` genuinely is a LinkedIn feed today.
    if new and not actor:
        errors.append("Choose what kind of feed this is (LinkedIn or Career sites). It "
                      "decides how its results are read, and the wrong one fails quietly.")
    if actor and actor not in kinds:
        errors.append(f"{actor!r} isn't a kind of feed this app can read "
                      f"({' or '.join(kinds)}).")
    # Absent rather than written when it is the default: `actor = "linkedin"` is what the
    # loader assumes anyway, and a config that states its defaults back to itself is the thing
    # `--trimdefaults` exists to undo.
    values["actor"] = actor if actor and actor != kinds[0] else None

    for key in FEED_TEXT_KEYS:
        raw = submitted.get(key)
        text = str(raw).strip() if raw is not None else ""
        values[key] = text or None

    for key in FEED_BOOL_KEYS:
        raw = submitted.get(key)
        if raw is None or raw == "":
            values[key] = None
        elif isinstance(raw, bool):
            values[key] = raw
        elif str(raw).lower() in ("true", "false"):
            values[key] = str(raw).lower() == "true"
        else:
            errors.append(f"{key} has to be on, off, or left to the global setting.")
            values[key] = None

    raw_sched = submitted.get("schedule_name")
    if isinstance(raw_sched, str):
        raw_sched = [raw_sched]
    names = [str(s).strip() for s in (raw_sched or []) if str(s or "").strip()]
    if len(set(names)) != len(names):
        errors.append("The same schedule is listed twice.")
    # One name writes a BARE STRING and several write a list, because `schedule_names()`
    # normalizes both and churning an existing single value into a one-element list would be a
    # diff nobody asked for. The list form is not sugar: it is how one search spreads across
    # sibling schedules, which a second `[[tasks]]` entry for the same task cannot do without
    # starving one of them.
    values["schedule_name"] = (names[0] if len(names) == 1 else names) if names else None

    return values, errors


def feed_order(values: dict) -> dict:
    """The same keys, in the order a hand-written entry puts them, dropping the Nones.

    Only for a NEW entry: an edit replaces keys in place and never re-orders a file. The order
    matters just enough to be worth fixing — `name` first because it is the identity, then the
    kind, then the label, then the narrowing, then the overrides — so two feeds added months
    apart read the same.
    """
    order = ("name", "actor", "label", "label_from_input", "schedule_name") + FEED_BOOL_KEYS
    return {k: values[k] for k in order if values.get(k) is not None}


def duplicate_feed_message(name: str) -> str:
    """Why a second `[[tasks]]` entry naming the same task is refused.

    This surfaces in the UI a trap that previously only a test knew about
    (`test_second_task_entry_for_one_task_would_starve_itself`): `state_key` has no schedule
    component and `runs_to_process` filters against the whole search's ingest history, so of
    two entries naming one task the one that runs first marks the other's runs seen. The
    second then finds nothing, every cycle, for ever, and says nothing about it.
    """
    return (f"This search already pulls from {name!r}. A second entry for the same task "
            f"would permanently starve one of the two — they share one ingest history, so "
            f"whichever runs first marks the other's runs as seen and the other never sees a "
            f"job again. To split one search across sibling Apify schedules, add the extra "
            f"schedule to the existing entry instead: its 'Only from schedule' field takes "
            f"more than one.")


def rescore_message(lens_name: str, search_id: str, count: int, autoskipped: int,
                    rate: "float | None") -> str:
    """The sentence the confirm dialog shows before a hash-affecting save. Pure.

    Three things it must say, each learned the expensive way:

    * **The count**, because "this will re-score your jobs" is not a number anyone can act on.
    * **The money**, from the user's OWN `spend_ledger` average — and OMITTED rather than
      guessed when the ledger has nothing to average. A made-up rate on a confirmation dialog
      is worse than no rate, because it reads exactly like a measured one.
    * **The pile it excludes.** A scheduled run skips the skip statuses, so the honest figure
      is small — but the autoskipped backlog is four orders of magnitude larger and re-scoring
      it is one flag away. Saying only the small number would be true and misleading.
    """
    if not count:
        head = f"No jobs in {lens_name} need re-scoring as a result."
    else:
        job_s = "job" if count == 1 else "jobs"
        head = (f"This changes how {lens_name} is scored, so {count:,} {job_s} will be "
                f"re-scored on the next scheduled run")
        head += (f" — about ${count * rate:,.2f} at your recent average of "
                 f"${rate:,.4f}/job." if rate else
                 ". There is no recent scoring spend to estimate a cost from.")
    if autoskipped:
        head += (f" {autoskipped:,} auto-skipped jobs are NOT included; re-check those with "
                 f"`./rescore_viability.sh --autoskipped --search {search_id}`.")
    return head


# ── A search that does not exist yet ───────────────────────────────────────────────────────
# The create tab is the lens tab with nothing in it, posting to a route that writes a whole
# file instead of one key. `plan_changes` still does the coercion and the two no-op filters —
# the draft renders inherited and shipped values in its boxes exactly as a live lens does, so
# "dropped because it equals what the page displayed" means the same thing on both. What is
# different is only the last step: a live save hands the plan to `set_keys` against the user's
# file, while a create hands it to `set_keys` against a generated skeleton.

# What the draft DECLARES before the user touches anything. Pre-setting `enabled` is the whole
# point of the redesign: the previous flow created a search with scoring off and no criteria,
# then told you to go and fix it in three more places. It renders as a switch that is on and
# badged `set`, so turning it off again is a visible choice rather than a default nobody saw.
DRAFT_LENS_OWN = {"viability": {"enabled": True}}

_LENS_POSITIONS: "dict[str, int] | None" = None


def _lens_position(dotted: str) -> tuple[int, int]:
    """Sort key for one lens setting: short values first, then catalog order.

    Purely cosmetic and worth the twelve lines anyway. `set_keys` emits a batch of inserted
    keys in the order it is given them, and a 5,000-character prompt placed first pushes
    `model`, `effort` and the rest below a wall of prose — which is the same complaint that
    made `set_keys` itself insert after the last SINGLE-LINE assignment rather than the last
    one. A file someone has to read later should open with the knobs.
    """
    global _LENS_POSITIONS
    if _LENS_POSITIONS is None:
        _LENS_POSITIONS = {f.dotted: i for i, f in enumerate(
            f for sec in SECTIONS if sec.scope == LENS for f in sec.fields())}
    f = field_for(dotted)
    multiline = 1 if (f is not None and f.kind in ("longtext", "list")) else 0
    return (multiline, _LENS_POSITIONS.get(dotted, len(_LENS_POSITIONS)))


def new_lens_keys(plan: dict[tuple[str, str], object], own: dict,
                  lens_defaults: dict) -> dict[tuple[str, str], object]:
    """The ``(stanza, key) -> value`` set a brand-new lens file should DECLARE.

    ``own`` is the draft's pre-set content (`DRAFT_LENS_OWN`) and ``plan`` is
    `plan_changes`'s delta from it, so the two together are the file's eventual contents.

    The pruning is the part that matters. A value equal to what `search.toml.DEFAULT` ships
    is dropped rather than written, for the reason every shipped default exists: a key in the
    file reads as a deliberate choice, is reported `set` instead of `default`, is offered up
    by `--trimdefaults`, and stops following later improvements to that value. The case this
    actually catches is the user switching the draft's pre-set `enabled` back OFF — which
    lands on the shipped `false` and must therefore write no line at all, rather than writing
    `enabled = false` and freezing the search against it.
    """
    merged: dict[tuple[str, str], object] = {}
    for stanza, body in (own or {}).items():
        if isinstance(body, dict):
            for key, value in body.items():
                merged[(stanza, key)] = value
    merged.update(plan)
    out = {}
    for (stanza, key), value in merged.items():
        if value is None:                       # "reset to default" on a file with no lines
            continue
        shipped = (lens_defaults or {}).get(stanza) or {}
        if key in shipped and _same(value, shipped[key]):
            continue
        out[(stanza, key)] = value
    return {k: out[k] for k in sorted(out, key=lambda sk: _lens_position(f"{sk[0]}.{sk[1]}"))}


def missing_required(keys: dict[tuple[str, str], object],
                     lens_defaults: dict) -> "list[Field]":
    """Catalogued fields a brand-new lens file must supply and doesn't. Pure.

    ``keys`` is `new_lens_keys`' output — what the file is about to DECLARE — so a field
    absent from it is a field the search will inherit or go without, which for a `required`
    field is the same thing.

    Two properties, both deliberate:

    * **A field is only required while its section's gate is ON.** The gate's own value comes
      from ``keys`` when the new file sets it and from the shipped lens defaults otherwise, so
      this asks the question the created search will actually answer. `viability.prompt` is
      required because scoring with nothing to judge against rates nothing at all and shows no
      symptom for it; a search with scoring OFF is a supported thing to want and owes no
      criteria.
    * **Whitespace is not an answer.** A textarea holding three spaces coerces to a value, and
      a prompt of three spaces is exactly the failure this check exists to prevent.
    """
    out: list[Field] = []
    for sec in SECTIONS:
        if sec.scope != LENS:
            continue
        if sec.gate is not None:
            gf = field_for(sec.gate)
            on = keys.get((gf.path[0], gf.path[1])) if gf else None
            if on is None and gf is not None:
                on = ((lens_defaults or {}).get(gf.path[0]) or {}).get(gf.path[1])
            if not on:
                continue
        for f in sec.fields():
            if not f.required:
                continue
            value = keys.get((f.path[0], f.path[1]))
            if value is None or not str(value).strip():
                out.append(f)
    return out

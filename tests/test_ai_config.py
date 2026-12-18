"""Model/key resolution in ai_config — especially resolve_geo_model, which escalates the
location sub-call to a capable model when it reads job descriptions — plus the pricing table."""

import pytest

import ai_config
from ai_config import (DEFAULT_EFFORT, DEFAULT_MODEL, UnpricedModelError, base_model_id,
                       configured_models, describe_model_change, effective_effort, estimate_cost,
                       is_reasoning_model,
                       model_pricing, pricing_for, require_priced_models, resolve_effort,
                       resolve_geo_effort, resolve_geo_model, unpriced_models)


# ── effort resolution (parallels the model resolution) ────────────────────────
def test_is_reasoning_model():
    for m in ("claude-sonnet-5", "claude-opus-5", "claude-opus-4-6", "claude-fable-5",
              "claude-sonnet-4-6", "claude-haiku-5-5", "claude-haiku-5-5-20260501"):
        assert is_reasoning_model(m), m
    for m in ("claude-haiku-4-5", "claude-haiku-4-5-20251001", "claude-sonnet-4-5", "", None):
        assert not is_reasoning_model(m), m


def test_haiku_5_5_is_a_reasoning_model_but_haiku_4_5_is_not():
    """The cheap model crossed the thinking line at 5.5: it runs adaptive thinking by default and
    400s on a non-default `temperature`. Mislabelling it would send reformat's temperature-0 engine
    (reformat.py) at a model that rejects it — every description would fall back to the heuristic
    renderer. Pinned separately from the loop above because the whole Haiku-5.5 switch rests on it."""
    assert is_reasoning_model("claude-haiku-5-5")
    assert not is_reasoning_model("claude-haiku-4-5")
    # The shipped default is that model, so the default path must be the adaptive-thinking one.
    assert is_reasoning_model(DEFAULT_MODEL)


def test_resolve_effort_precedence_and_explicit_flag():
    # section wins over [ai] wins over the built-in default; the bool reports "came from config".
    assert resolve_effort({"ai": {"effort": "high"}, "viability": {"effort": "max"}},
                          "viability") == ("max", True)
    assert resolve_effort({"ai": {"effort": "high"}}, "viability") == ("high", True)
    assert resolve_effort({}, "viability") == (DEFAULT_EFFORT, False)


def test_resolve_geo_effort_mirrors_geo_model():
    # explicit location_effort always wins
    cfg = {"viability": {"location_effort": "xhigh", "effort": "high"}, "ai": {"effort": "low"}}
    assert resolve_geo_effort(cfg, True) == ("xhigh", True)
    # else inherits the viability effort when the sub-call reads descriptions, else [ai].effort
    cfg2 = {"viability": {"effort": "high"}, "ai": {"effort": "low"}}
    assert resolve_geo_effort(cfg2, True) == ("high", True)
    assert resolve_geo_effort(cfg2, False) == ("low", True)
    assert resolve_geo_effort({}, True) == (DEFAULT_EFFORT, False)


def test_effective_effort_is_none_on_non_reasoning_model():
    assert effective_effort("claude-sonnet-5", "high") == "high"
    assert effective_effort("claude-haiku-4-5", "high") is None
    # Haiku 5.5 does take effort, so it's the one Haiku whose effort reaches the scoring hash.
    assert effective_effort("claude-haiku-5-5", "low") == "low"


def test_warn_effort_ignored_only_when_explicit_and_non_reasoning(capsys):
    from ai_config import warn_effort_ignored
    warn_effort_ignored("viability", "claude-haiku-4-5", "high", True)   # explicit + non-reasoning
    assert "ignored" in capsys.readouterr().err
    warn_effort_ignored("viability", "claude-haiku-4-5", "high", False)  # just the default → silent
    warn_effort_ignored("viability", "claude-sonnet-5", "high", True)    # applies → silent
    assert capsys.readouterr().err == ""


# ── Pricing table ─────────────────────────────────────────────────────────────
def test_current_models_are_priced():
    """Every model the app might be configured to use must be priced, or
    estimate_cost returns None and the cost line silently disappears. Opus 5 in particular
    was missing — the table jumped from Fable 5 straight to Opus 4.8."""
    for model in ("claude-fable-5-2", "claude-mythos-5-2",
                  "claude-fable-5-1", "claude-fable-5", "claude-opus-5", "claude-opus-4-8",
                  "claude-sonnet-5", "claude-haiku-5-5", "claude-haiku-4-5"):
        assert model in model_pricing(), model
    # The built-in fallback model is reached with no config at all, so it must be priced or every
    # default-path call would write a $0 ledger row that looks exactly like a free one.
    assert DEFAULT_MODEL in model_pricing()


def test_fable_and_mythos_cache_hits_use_the_cheaper_multiplier():
    """Fable/Mythos 5.1 AND 5.2 bill cache hits at 0.025x base input, not the 0.1x the rest of the
    lineup uses — a footnote on the pricing page rather than a column. Deriving the standard
    multiplier would overcharge every cached call 4x, which for a cache-heavy workload is most of
    the bill. Checked here as well as in the live drift test so a "cleanup" that drops
    cache_read_mult fails offline instead of waiting on the network."""
    assert estimate_cost("claude-fable-5-1", cache_read=1_000_000) == 0.25
    assert estimate_cost("claude-mythos-5-1", cache_read=1_000_000) == 0.25
    # 5.2 carries the footnote down to a lower base, so the cache rate falls with it.
    assert estimate_cost("claude-fable-5-2", cache_read=1_000_000) == 0.20
    assert estimate_cost("claude-mythos-5-2", cache_read=1_000_000) == 0.20
    # Base rates are unchanged from Fable 5, and the standard 0.1x still applies elsewhere.
    assert estimate_cost("claude-fable-5-1", input=1_000_000) == 10.00
    assert estimate_cost("claude-fable-5", cache_read=1_000_000) == 1.00


def test_fable_5_2_priced_at_8_and_40_per_million():
    """Fable/Mythos 5.2 undercut the 5.1 pair's $10/$50. Cache writes stay on the standard
    1.25x, so only the read multiplier is special-cased."""
    for model in ("claude-fable-5-2", "claude-mythos-5-2"):
        assert estimate_cost(model, input=1_000_000) == 8.00, model
        assert estimate_cost(model, output=1_000_000) == 40.00, model
        assert estimate_cost(model, cache_write=1_000_000) == 10.00, model


def test_opus_5_priced_at_5_and_25_per_million():
    """Opus 5 is $5 / $25 per MTok (same as Opus 4.8)."""
    assert estimate_cost("claude-opus-5", input=1_000_000) == 5.00
    assert estimate_cost("claude-opus-5", output=1_000_000) == 25.00


def test_sonnet_5_priced_at_the_permanent_2_and_10():
    """The launch 'introductory' $2/$10 is now the standard price (the $3/$15 increase was
    cancelled), so the table must not have been bumped."""
    assert estimate_cost("claude-sonnet-5", input=1_000_000) == 2.00
    assert estimate_cost("claude-sonnet-5", output=1_000_000) == 10.00


def test_unpriced_model_returns_none():
    """An unknown model yields None (not 0) so the caller can omit the cost line rather than
    print a misleading $0.0000."""
    assert estimate_cost("some-unknown-model", input=1_000_000) is None


def test_explicit_location_model_always_wins():
    """An explicit [viability].location_model overrides both defaults, either toggle state."""
    cfg = {"ai": {"model": "claude-haiku-4-5"},
           "viability": {"model": "claude-sonnet-5", "location_model": "claude-opus-4-8"}}
    assert resolve_geo_model(cfg, True) == "claude-opus-4-8"
    assert resolve_geo_model(cfg, False) == "claude-opus-4-8"


def test_escalates_to_viability_model_when_reading_description():
    """With the description on and no explicit override, use the (stronger) viability model —
    the cheap ai.model false-POORs remote jobs on noisy descriptions."""
    cfg = {"ai": {"model": "claude-haiku-4-5"}, "viability": {"model": "claude-sonnet-5"}}
    assert resolve_geo_model(cfg, True) == "claude-sonnet-5"


def test_uses_cheap_ai_model_when_not_reading_description():
    """Without the description the sub-call is a trivial match, so the cheap ai.model stands
    even though the viability model is pricier."""
    cfg = {"ai": {"model": "claude-haiku-4-5"}, "viability": {"model": "claude-sonnet-5"}}
    assert resolve_geo_model(cfg, False) == "claude-haiku-4-5"


def test_escalation_falls_back_to_ai_model_then_default():
    """If the description is read but no viability model is configured, escalation resolves to
    ai.model, then the built-in default — never to nothing."""
    assert resolve_geo_model({"ai": {"model": "claude-haiku-4-5"}}, True) == "claude-haiku-4-5"
    assert resolve_geo_model({}, True) == DEFAULT_MODEL


def test_default_when_nothing_configured():
    assert resolve_geo_model({}, False) == DEFAULT_MODEL


# ── unpriced-model gate ───────────────────────────────────────────────────────
# A configured model with no pricing entry bills at $0 in the spend ledger, and rows are
# priced at call time, so the real cost can't be reconstructed afterwards. The entry points
# refuse to run rather than spend silently; these cover the resolution rules behind that.
def test_base_model_id_strips_only_a_dated_suffix():
    assert base_model_id("claude-sonnet-5-20260101") == "claude-sonnet-5"
    assert base_model_id("claude-sonnet-5") == "claude-sonnet-5"
    assert base_model_id("CLAUDE-SONNET-5") == "claude-sonnet-5"   # normalized
    assert base_model_id("") == ""
    assert base_model_id(None) == ""
    # A point release is NOT a date — it must survive intact or it inherits the wrong rates.
    assert base_model_id("claude-sonnet-5-5") == "claude-sonnet-5-5"
    # Near-misses on the 8-digit shape stay untouched.
    assert base_model_id("claude-sonnet-5-2026010") == "claude-sonnet-5-2026010"
    assert base_model_id("claude-sonnet-5-202601011") == "claude-sonnet-5-202601011"


def test_pricing_for_dated_snapshot_inherits_its_base_model():
    """A pinned snapshot IS the base model, so it prices identically rather than as unknown."""
    assert pricing_for("claude-sonnet-5-20260101") == model_pricing()["claude-sonnet-5"]
    assert estimate_cost("claude-sonnet-5-20260101", input=1_000_000) == \
           estimate_cost("claude-sonnet-5", input=1_000_000)


def test_pricing_for_point_release_does_not_inherit_predecessor():
    """The whole point of the gate: a point release must not quietly bill at its predecessor's
    rates (Opus 5.5 is 20% cheaper than Opus 5), so an unpriced one resolves to None, not a
    guess. Asserted against a shipped model + a fictional successor, so shipping any real .5
    can't turn this guard into a false pass."""
    assert pricing_for("claude-sonnet-5") is not None          # the predecessor IS priced
    assert pricing_for("claude-sonnet-5-9") is None            # its point release is not
    assert estimate_cost("claude-sonnet-5-9", input=1_000_000) is None


def test_configured_models_covers_every_billable_surface():
    """All four model-bearing config keys are reported, including both location resolutions —
    which one applies is per-job, so both are reachable and both must be priced."""
    cfg = {"ai": {"model": "claude-haiku-4-5"},
           "viability": {"model": "claude-sonnet-5"},
           "descriptions": {"model": "claude-opus-5"}}
    found = configured_models(cfg)
    # viability model, descriptions model, and the geo sub-call's two resolutions
    # (escalated → the viability model; plain → [ai].model).
    assert set(found) == {"claude-sonnet-5", "claude-opus-5", "claude-haiku-4-5"}
    assert "[descriptions].model" in found["claude-opus-5"]
    assert any("location_model" in w for w in found["claude-haiku-4-5"])


def test_unpriced_models_flags_only_the_unpriced():
    priced = {"ai": {"model": "claude-haiku-4-5"}, "viability": {"model": "claude-sonnet-5"}}
    assert unpriced_models(priced) == {}
    broken = {"ai": {"model": "claude-haiku-4-5"}, "viability": {"model": "claude-fictional-9"}}
    assert list(unpriced_models(broken)) == ["claude-fictional-9"]


def test_require_priced_models_passes_when_all_priced():
    require_priced_models([("default", {"viability": {"model": "claude-sonnet-5"}})])


def test_require_priced_models_names_model_search_and_remediation():
    """The error has to be actionable on its own: which model, which lens, and both fixes."""
    with pytest.raises(UnpricedModelError) as exc:
        require_priced_models([
            ("midatl_tpm", {"viability": {"model": "claude-sonnet-5"}}),      # fine
            ("europe_tpm", {"viability": {"model": "claude-fictional-9"}}),  # unpriced
        ])
    msg = str(exc.value)
    assert "claude-fictional-9" in msg and "europe_tpm" in msg
    assert "[viability].model" in msg
    assert "model_pricing.local.json" in msg   # remediation: add the model
    assert "switching the config" in msg   # remediation: or use a priced one
    assert "midatl_tpm" not in msg         # the healthy lens isn't dragged into the error


def test_require_priced_models_accepts_a_dated_snapshot_pin():
    """Pinning a snapshot is legitimate config, not an error — it inherits the base rates."""
    require_priced_models([("s", {"viability": {"model": "claude-sonnet-5-20260101"}})])


# ── newer-model advisory (describe_model_change) ──────────────────────────────
# The currency notice used to say only "something newer exists". These two facts decide whether
# the upgrade is worth taking, and neither is visible in a bare model id.
def test_cheaper_successor_is_reported_with_the_delta():
    lines = " ".join(describe_model_change("claude-sonnet-4-6", "claude-sonnet-5"))
    assert "cheaper" in lines and "-33%" in lines
    assert "$2/$10 vs $3/$15" in lines


def test_more_expensive_successor_is_also_reported():
    """'Newer and dearer' is just as decision-relevant as the reverse — a one-directional hint
    would quietly push users toward upgrades that cost them more."""
    lines = " ".join(describe_model_change("claude-sonnet-5", "claude-sonnet-4-6"))
    assert "costs MORE" in lines and "+50%" in lines


def test_same_price_successor_says_so():
    lines = " ".join(describe_model_change("claude-opus-4-8", "claude-opus-5"))
    assert "unchanged" in lines


def test_crossing_into_adaptive_thinking_is_flagged():
    """The case where 'cheaper per token' is most likely to be wrong: the newer model bills
    reasoning tokens the old one never produced, which no price table can show."""
    lines = " ".join(describe_model_change("claude-sonnet-4-5", "claude-sonnet-5"))
    assert "adaptive thinking" in lines and "NOT necessarily cheaper per job" in lines
    # ...and it is NOT claimed when both sides already think.
    assert "adaptive thinking" not in " ".join(
        describe_model_change("claude-sonnet-4-6", "claude-sonnet-5"))


def test_opus_4_5_upgrade_is_a_pure_cost_increase():
    """Same rates AND newly-billed thinking tokens — the concrete answer to 'why would I ever
    stay on an older model'."""
    lines = " ".join(describe_model_change("claude-opus-4-5", "claude-opus-5"))
    assert "unchanged" in lines and "adaptive thinking" in lines


def test_unpriced_side_produces_no_price_claim():
    """Guessing a delta is worse than staying quiet, so an unpriced model yields no price line."""
    lines = " ".join(describe_model_change("claude-sonnet-5", "claude-fictional-9"))
    assert "cheaper" not in lines and "costs MORE" not in lines and "unchanged" not in lines


def test_advice_points_at_the_comparison_harness_by_base_id():
    """The suggested command must name a model you'd actually put in config — not the dated
    build the models API hands back."""
    lines = describe_model_change("claude-sonnet-4-6", "claude-sonnet-5-5-20260929")
    assert lines[-1].endswith("./tools/compare_scoring.sh --model claude-sonnet-5-5")


# ── inherited_settings: what the settings page's `inherited` badge reports ─────

def test_inherited_settings_reports_the_ai_parents():
    cfg = {"ai": {"model": "claude-opus-5", "effort": "high", "api_key": "k"}}
    got = ai_config.inherited_settings(cfg)
    assert got["descriptions.model"] == ("claude-opus-5", "ai.model")
    assert got["viability.effort"] == ("high", "ai.effort")
    assert got["viability.api_key"] == ("k", "ai.api_key")


def test_inherited_settings_tracks_a_feature_override_rather_than_the_parent():
    """It answers "what WOULD this resolve to", so a section that overrides its parent reports
    its own value — the caller only consults the entry for a key the file leaves unset, and an
    override elsewhere in the same section still moves the answer (e.g. location_* below)."""
    cfg = {"ai": {"model": "a", "effort": "low"},
           "viability": {"model": "b", "effort": "max"}}
    got = ai_config.inherited_settings(cfg)
    assert got["viability.model"] == ("b", "ai.model")   # parent path, not where it won from
    assert got["descriptions.model"] == ("a", "ai.model")


def test_the_location_pair_follows_the_description_toggle():
    """The reason this is computed by the real resolvers rather than declared as a fixed parent
    in the catalog: the location sub-call escalates to the VIABILITY model when it reads the
    description, and falls back to the cheap [ai] model when it doesn't. A static
    "inherits from [ai].model" would be wrong half the time."""
    base = {"ai": {"model": "haiku", "effort": "low"},
            "viability": {"model": "sonnet", "effort": "max"}}

    on = ai_config.inherited_settings(
        {**base, "viability": {**base["viability"], "location_use_description": True}})
    assert on["viability.location_model"] == ("sonnet", "viability.model")
    assert on["viability.location_effort"] == ("max", "viability.effort")

    off = ai_config.inherited_settings(
        {**base, "viability": {**base["viability"], "location_use_description": False}})
    assert off["viability.location_model"] == ("haiku", "ai.model")
    assert off["viability.location_effort"] == ("low", "ai.effort")


def test_the_location_toggle_defaults_to_on_like_every_real_call_site():
    cfg = {"ai": {"model": "haiku"}, "viability": {"model": "sonnet"}}
    assert ai_config.inherited_settings(cfg)["viability.location_model"][0] == "sonnet"


def test_inherited_settings_reports_none_when_the_parent_is_unset():
    """A missing credential must come back as None so the page can say "not set" instead of
    claiming an inheritance that resolves to nothing."""
    got = ai_config.inherited_settings({"ai": {"model": "m"}})
    assert got["viability.api_key"][0] is None
    assert got["descriptions.api_key"][0] is None


# ── scoring_model_advice ──────────────────────────────────────────────────────
# An OPINION about [viability].model, deliberately not a shipped default: a default would
# populate the key in every search and break the [ai].model cascade (see the function's own
# docstring), so this is how the recommendation reaches someone without taking the choice.

def _cfg(ai_model="claude-haiku-5-5", v_model=None):
    v = {"prompt": "p"} | ({"model": v_model} if v_model else {})
    return {"ai": {"model": ai_model}, "viability": v}


def test_advice_fires_when_scoring_inherits_the_bulk_tidying_model():
    advice = ai_config.scoring_model_advice(_cfg())
    assert advice and "does not recommend anything below" in advice
    assert "claude-haiku-5-5" in advice


def test_the_inherited_case_says_where_the_value_came_from():
    """"Set it here instead" is the actionable half — the reader is looking at a field that
    shows a value no file of theirs contains."""
    assert "inherited from [ai].model" in ai_config.scoring_model_advice(_cfg())


def test_the_explicitly_set_case_does_not_claim_it_was_inherited():
    advice = ai_config.scoring_model_advice(_cfg(v_model="claude-haiku-5-5"))
    assert advice and "inherited" not in advice


def test_advice_is_silent_at_or_above_the_floor():
    assert ai_config.scoring_model_advice(_cfg(v_model="claude-sonnet-5-5")) is None
    assert ai_config.scoring_model_advice(_cfg(v_model="claude-opus-5-5")) is None


def test_advice_is_silent_when_a_capable_model_is_inherited():
    """Someone who points [ai].model at a strong model has already answered this — and is
    exactly the person a shipped default would have overridden."""
    assert ai_config.scoring_model_advice(_cfg(ai_model="claude-opus-5-5")) is None


def test_advice_is_silent_for_an_unpriced_model():
    """require_priced_models already refuses that config loudly; a second complaint about the
    same line is noise."""
    assert ai_config.scoring_model_advice(_cfg(v_model="no-such-model-9")) is None


def test_a_dated_snapshot_is_judged_as_its_base_model():
    """A pinned build IS that model, so it must land on the same side of the floor."""
    assert ai_config.scoring_model_advice(_cfg(v_model="claude-sonnet-5-5-20260101")) is None
    assert ai_config.scoring_model_advice(_cfg(v_model="claude-haiku-5-5-20260101")) is not None


def test_the_scoring_floor_is_priced_at_all():
    """If the floor model fell out of the pricing table the comparison would short-circuit and
    the advice would silently never fire again."""
    assert ai_config.pricing_for(ai_config.RECOMMENDED_SCORING_FLOOR) is not None


def test_the_scoring_floor_actually_separates_the_tiers():
    """The cost of naming a floor instead of deriving one: a price change could invert the
    comparison and the advice would quietly start meaning something else. This pins the
    separation the constant is supposed to express — every Haiku below it, every Sonnet and
    Opus at or above — so a repriced table fails here rather than in silence.
    """
    floor = ai_config.pricing_for(ai_config.RECOMMENDED_SCORING_FLOOR)["output"]
    priced = {m: ai_config.pricing_for(m) for m in ai_config.model_pricing()}
    for model, rates in priced.items():
        if rates is None:
            continue
        if model.startswith("claude-haiku"):
            assert rates["output"] < floor, f"{model} is no longer below the scoring floor"
        elif model.startswith(("claude-sonnet", "claude-opus")):
            assert rates["output"] >= floor, f"{model} fell below the scoring floor"


# ── scoring_model_offer ───────────────────────────────────────────────────────
# The first-run wizard's version of the same opinion: at creation the choice has not been made
# yet, so it is offered as a ticked box (writing [viability].model into the new search's own
# file) rather than advised about afterwards.

def test_the_offer_names_the_floor_and_prices_it_against_what_scoring_would_inherit():
    offer = ai_config.scoring_model_offer(_cfg())
    floor = ai_config.pricing_for(ai_config.RECOMMENDED_SCORING_FLOOR)
    here = ai_config.pricing_for("claude-haiku-5-5")
    assert offer["model"] == ai_config.base_model_id(ai_config.RECOMMENDED_SCORING_FLOOR)
    assert offer["current"] == "claude-haiku-5-5"
    # Per MILLION tokens, as the page says — `pricing_for` is per TOKEN, and formatting that
    # directly rendered "$0.00 / $0.00" on a live install. Pinned against the per-token rates
    # (not a literal, which a reprice would break) plus a floor no per-token figure can reach.
    assert offer["model_rates"] == pytest.approx((floor["input"] * 1e6, floor["output"] * 1e6))
    assert offer["current_rates"] == pytest.approx((here["input"] * 1e6, here["output"] * 1e6))
    assert all(f"{r:.2f}" != "0.00" for r in offer["model_rates"]), \
        "the recommended model's price would render as $0.00"
    # Computed from the table, never asserted as a literal: a reprice must move the figure the
    # page shows, not leave a stale "20x" in it.
    assert offer["ratio"] == round(floor["output"] / here["output"], 1)


def test_the_offer_and_the_advice_never_disagree():
    """One condition behind both, so the wizard cannot offer a step-up the settings page would
    then call unnecessary, nor stay quiet where the settings page would then complain."""
    cases = [_cfg(), _cfg(v_model="claude-haiku-5-5"), _cfg(v_model="claude-sonnet-5-5"),
             _cfg(ai_model="claude-opus-5-5"), _cfg(v_model="no-such-model-9"),
             _cfg(v_model="claude-haiku-5-5-20260101")]
    for cfg in cases:
        assert (ai_config.scoring_model_offer(cfg) is None) == \
               (ai_config.scoring_model_advice(cfg) is None), cfg


def test_no_offer_when_the_inherited_model_is_already_capable():
    """Someone whose [ai].model is already strong has answered this; offering them a
    DOWNGRADE labelled 'recommended' would be worse than silence."""
    assert ai_config.scoring_model_offer(_cfg(ai_model="claude-opus-5-5")) is None
    assert ai_config.scoring_model_offer(_cfg(ai_model="claude-sonnet-5-5")) is None

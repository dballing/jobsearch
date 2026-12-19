"""Settings that are configured but gated off by another setting (lib/inert.py).

The rules are pure dict→dict, so every one is pinned here without touching a DB, the network
or a template. Two properties matter more than the individual rules and are asserted
repeatedly: an inert key is only reported when it was EXPLICITLY set (every gated key has a
default, so firing on an unwritten one would make the notice worthless on sight), and the
notice never depends on which entry point asked.
"""
from pathlib import Path

import config as cfg_module
import inert

_REPO = Path(__file__).resolve().parent.parent


# ── shared tier ───────────────────────────────────────────────────────────────

def test_auto_ghost_days_is_inert_with_ghosting_off():
    cfg = {"basics": {"auto_ghost": False, "auto_ghost_days": 60}}
    assert "basics.auto_ghost_days" in inert.shared_settings(cfg)


def test_auto_ghost_days_is_fine_with_ghosting_on():
    cfg = {"basics": {"auto_ghost": True, "auto_ghost_days": 60}}
    assert inert.shared_settings(cfg) == {}


def test_the_fuzzy_thresholds_go_quiet_together():
    """Four knobs, one gate. Reported individually so the message names the key you wrote."""
    cfg = {"basics": {"fuzzy_dedup": False, "fuzzy_desc_threshold": 0.9,
                      "fuzzy_title_id_gate": True}}
    got = inert.shared_settings(cfg)
    assert set(got) == {"basics.fuzzy_desc_threshold", "basics.fuzzy_title_id_gate"}
    assert all("near-duplicate grouping is off" in e.why for e in got.values())


def test_fuzzy_dedup_defaults_to_on_so_thresholds_alone_are_live():
    """The gate's default is what makes this pair look live, and it genuinely is."""
    assert inert.shared_settings({"basics": {"fuzzy_desc_threshold": 0.9}}) == {}


def test_description_tuning_is_inert_with_tidying_off():
    cfg = {"descriptions": {"use_ai_on_descriptions": False,
                            "model": "claude-haiku-5-5", "effort": "low"}}
    got = inert.shared_settings(cfg)
    assert set(got) == {"descriptions.model", "descriptions.effort"}


def test_an_unwritten_gated_key_is_never_reported():
    """Every gated key has a default. Reporting the ones nobody wrote would fire on almost
    every config, and a notice that always appears is a notice nobody reads."""
    assert inert.shared_settings({"basics": {"auto_ghost": False}}) == {}
    assert inert.shared_settings({"descriptions": {"use_ai_on_descriptions": False}}) == {}


def test_a_pre_basics_config_still_gets_checked():
    """The loader still accepts bare top-level keys from the layout that predates [basics],
    and an un-migrated config is *more* likely to hold leftovers, not less — so the rule has
    to look there too rather than silently stop firing."""
    assert "basics.auto_ghost_days" in inert.shared_settings(
        {"auto_ghost": False, "auto_ghost_days": 60})


def test_an_empty_config_is_quiet():
    assert inert.shared_settings({}) == {}
    assert inert.search_settings({}) == {}
    assert inert.task_settings({}) == {}


# ── per-search tier ───────────────────────────────────────────────────────────

def test_auto_skip_confidence_is_inert_with_auto_skip_off():
    cfg = {"viability": {"auto_skip": False, "auto_skip_confidence": "medium"}}
    assert set(inert.search_settings(cfg)) == {"viability.auto_skip_confidence"}


def test_the_location_knobs_go_quiet_without_a_location_prompt():
    """Three keys switched off by one empty string, in a different part of the same stanza —
    the easiest of these to miss, since nothing about `location_model` suggests it depends on
    a *prompt* being non-empty."""
    cfg = {"viability": {"location_prompt": "   ", "location_model": "claude-sonnet-5-5",
                         "location_effort": "low", "location_use_description": True}}
    got = inert.search_settings(cfg)
    assert set(got) == {"viability.location_model", "viability.location_effort",
                        "viability.location_use_description"}
    assert all("no location_prompt" in e.why for e in got.values())


def test_a_whitespace_only_prompt_counts_as_absent():
    """It is `.strip()`ed at the call site, so blank-but-present must read as absent here or
    the page would call a dead sub-call live."""
    assert inert.search_settings({"viability": {"location_prompt": "\n\t ",
                                                "location_model": "m"}})


def test_a_real_location_prompt_keeps_its_knobs_live():
    cfg = {"viability": {"location_prompt": "I live in Maryland.", "location_model": "m",
                         "location_effort": "low"}}
    assert inert.search_settings(cfg) == {}


# ── per-feed tier ─────────────────────────────────────────────────────────────

def test_exclude_ats_duplicates_on_a_careersite_feed():
    """It skips LinkedIn items the LinkedIn actor flagged as reposts of an ATS posting; the
    career-site actor emits no such flag, so the condition can never fire. Nothing errors —
    which is the problem, since a key that quietly does nothing reads like one that works."""
    got = inert.task_settings({"name": "t", "actor": "careersite",
                               "exclude_ats_duplicates": True})
    assert set(got) == {"exclude_ats_duplicates"}
    assert "linkedin actor" in got["exclude_ats_duplicates"].why


def test_the_same_setting_on_a_linkedin_feed_is_silent():
    assert inert.task_settings({"name": "t", "actor": "linkedin",
                                "exclude_ats_duplicates": True}) == {}


def test_the_actor_defaults_to_linkedin_here_too():
    """`actor` is optional and defaults to linkedin at ingest, so an entry omitting it is a
    LinkedIn feed where the setting works — warning there would be a false positive."""
    assert inert.task_settings({"name": "t", "exclude_ats_duplicates": True}) == {}


def test_an_explicitly_false_flag_is_silent():
    assert inert.task_settings({"name": "t", "actor": "careersite",
                                "exclude_ats_duplicates": False}) == {}


def test_a_legacy_display_loses_to_a_labels_entry():
    """`display` is the pre-[labels] way of naming a label and [labels] wins outright
    (config._build_label_names consults it first). Worth catching because you'd only reach
    for `display` if you didn't know [labels] existed."""
    got = inert.task_settings({"name": "t", "label": "cs", "display": "Career sites"},
                              {"cs": "Career Sites"})
    assert "display" in got and "cs" in got["display"].why


def test_a_display_with_no_labels_entry_still_does_its_job():
    """The legacy fallback is still wired up, so this one is live, not inert."""
    assert inert.task_settings({"name": "t", "label": "cs", "display": "Career sites"},
                               {"other": "Other"}) == {}


# ── the shared phrasing ───────────────────────────────────────────────────────

def test_describe_names_the_scope_when_there_is_one():
    assert inert.describe("search 'eu'", "viability.location_model",
                          inert.Inert("no prompt")) == (
        "viability.location_model in search 'eu' does nothing: no prompt.")


def test_describe_omits_an_empty_scope():
    assert inert.describe("", "basics.auto_ghost_days", inert.Inert("ghosting is off")) == (
        "basics.auto_ghost_days does nothing: ghosting is off.")


def test_describe_points_at_the_switch_when_there_is_one():
    """The reason alone says something is off without saying what to turn on — which for the
    location trio means hunting a stanza for an empty string."""
    line = inert.describe("", "descriptions.effort",
                          inert.Inert("tidying is off", "descriptions.use_ai_on_descriptions"))
    assert line.endswith("Turn on descriptions.use_ai_on_descriptions to use it.")


def test_a_rule_with_no_switch_to_point_at_adds_no_nudge():
    """`exclude_ats_duplicates` on a careersite feed is fixed by moving the setting, not by
    enabling something — a "turn on X" nudge there would send the reader looking for a
    control that doesn't exist."""
    entry = inert.task_settings({"name": "t", "actor": "careersite",
                                 "exclude_ats_duplicates": True})["exclude_ats_duplicates"]
    assert entry.gate is None
    assert "Turn on" not in inert.describe("", "x", entry)


def test_every_gate_a_rule_names_is_a_real_setting():
    """A nudge pointing at a path that is in no config file would be worse than no nudge."""
    import settings_schema as ss
    catalogued = {f.dotted for f in ss.FIELDS}
    cases = [
        inert.shared_settings({"basics": {"auto_ghost": False, "auto_ghost_days": 1},
                               "descriptions": {"use_ai_on_descriptions": False,
                                                "model": "m", "effort": "low"}}),
        inert.shared_settings({"basics": {"fuzzy_dedup": False, "fuzzy_desc_threshold": 0.9,
                                          "fuzzy_title_threshold": 0.6,
                                          "fuzzy_title_word_threshold": 0.6,
                                          "fuzzy_title_id_gate": True}}),
        inert.search_settings({"viability": {"auto_skip": False,
                                             "auto_skip_confidence": "low",
                                             "location_model": "m", "location_effort": "low",
                                             "location_use_description": True}}),
    ]
    gates = {e.gate for got in cases for e in got.values() if e.gate}
    assert gates, "no rule named a gate — the assertion below would pass vacuously"
    assert gates <= catalogued, f"not catalogued: {gates - catalogued}"


# ── declared vs effective ─────────────────────────────────────────────────────
#
# The gate is read from the EFFECTIVE config (its value decides whether the feature runs);
# membership is tested against what the USER WROTE. Collapsing the two was a real bug: the
# effective config has every shipped default merged in, so `key in effective` is true for
# nearly every key, and a run reported four fuzzy thresholds when the file declared two.

def test_a_shipped_default_is_not_reported_as_yours(tmp_path):
    """Against the real config.toml.DEFAULT: the thresholds sitting behind a gate you turned
    off are reported as DORMANT, and only the one your file names is yours. Collapsing the
    two was a real bug — a file declaring one threshold produced four identical warnings."""
    shipped = cfg_module.load_shipped_defaults(_REPO)
    effective = cfg_module.overlay_defaults(
        cfg_module._flatten_basics(shipped, tmp_path / "config.toml"),
        {"fuzzy_dedup": False, "fuzzy_desc_threshold": 0.9})
    declared = {"basics": {"fuzzy_dedup": False, "fuzzy_desc_threshold": 0.9}}
    got = inert.shared_settings(effective, declared)
    assert {k for k, e in got.items() if e.declared} == {"basics.fuzzy_desc_threshold"}
    assert {"basics.fuzzy_title_threshold", "basics.fuzzy_title_word_threshold",
            "basics.fuzzy_title_id_gate"} <= {k for k, e in got.items() if not e.declared}


def test_the_gate_itself_is_read_from_the_effective_config(tmp_path):
    """The mirror image: a gate the user never wrote still gates. Reading the gate from the
    declared file would make an unwritten `fuzzy_dedup` look falsy and report everything."""
    shipped = cfg_module.load_shipped_defaults(_REPO)
    effective = cfg_module.overlay_defaults(
        cfg_module._flatten_basics(shipped, tmp_path / "config.toml"), {})
    # Shipped fuzzy_dedup is true, so a declared threshold is live even though the gate is
    # mentioned in no file at all.
    got = inert.shared_settings(effective, {"basics": {"fuzzy_desc_threshold": 0.9}})
    assert not any(k.startswith("basics.fuzzy_") for k in got)


def test_omitting_declared_treats_the_dict_as_one_files_contents():
    """The convenience default, pinned so its meaning is deliberate rather than incidental:
    with one dict, every key in it counts as declared."""
    one_file = {"basics": {"auto_ghost": False, "auto_ghost_days": 60}}
    assert inert.shared_settings(one_file) == inert.shared_settings(one_file, one_file)
    assert all(e.declared for e in inert.shared_settings(one_file).values())


def test_a_lens_reports_only_what_its_own_file_declares():
    """A lens's effective config carries every inherited global, so the same trap applies
    one tier down."""
    effective = {"ai": {"model": "m"},
                 "viability": {"auto_skip": False, "auto_skip_confidence": "medium"}}
    inherited = inert.search_settings(effective, {"viability": {"auto_skip": False}})
    assert set(inherited) == {"viability.auto_skip_confidence"}
    assert not inherited["viability.auto_skip_confidence"].declared
    own = inert.search_settings(effective, effective)
    assert own["viability.auto_skip_confidence"].declared


def test_the_shipped_file_may_pre_set_options_behind_an_off_switch(tmp_path):
    """`enabler = false` plus a ready-made value for what it enables is the RIGHT shape for
    config.toml.DEFAULT -- it is how turning a feature on gives you a sensible setting
    instead of a blank. Two of the three gates ship that way today (auto_ghost off with
    auto_ghost_days = 180 waiting, tidying off with effort = "low" waiting).

    So an empty user config must produce no notices at all, whatever the shipped file
    pre-sets. This is the invariant behind the declared/effective split rather than a
    restatement of it: the split is the mechanism, and this is the thing it must buy. Were
    it ever lost, a fresh install would open the settings page to "does nothing" badges on
    settings it had never touched, which reads as a broken install.
    """
    shipped = cfg_module.load_shipped_defaults(_REPO)
    effective = cfg_module.overlay_defaults(
        cfg_module._flatten_basics(shipped, tmp_path / "config.toml"), {})
    got = inert.shared_settings(effective, {})
    assert got, "the shipped file does pre-set options behind an off switch — see the docstring"
    assert not any(e.declared for e in got.values()), (
        "a fresh install must see these as dormant, never as its own leftovers")


def test_turning_the_switch_on_keeps_the_pre_set_value_live():
    """The other half of the promise: the value waiting behind the gate is a real one, not a
    placeholder -- flipping the enabler must not then need a second edit."""
    effective = {"descriptions": {"use_ai_on_descriptions": True, "effort": "low"}}
    assert inert.shared_settings(effective, effective) == {}
    assert effective["descriptions"]["effort"] == "low"


def test_the_batch_logs_report_only_what_you_declared(tmp_path):
    """A dormant entry belongs on the settings page, not in a cron log that runs six times a
    day. Pinned on the walker rather than the rules, because that filter is the only thing
    between a fresh install and a log restating the shipped defaults forever."""
    import ingest

    class _S:
        id, own, tasks = "demo", {}, []
        config = {"viability": {"auto_skip": False}}

    class _Cfg:
        shared = cfg_module.overlay_defaults(
            cfg_module._flatten_basics(cfg_module.load_shipped_defaults(_REPO),
                                       tmp_path / "config.toml"), {})
        raw_canonical: dict = {}
        searches = [_S()]

    assert ingest.inert_config_notes(_Cfg()) == []
    # ...and the same config with ONE of those keys actually written down reports that one.
    _Cfg.raw_canonical = {"basics": {"auto_ghost_days": 90}}
    notes = ingest.inert_config_notes(_Cfg())
    assert len(notes) == 1 and "auto_ghost_days" in notes[0]


# ── "This install cannot bring a job in" ──────────────────────────────────────────────────
# The same vocabulary one scale up. Every other rule in this module is "you set X but Y is
# off"; this is "you set nothing, and nothing will happen" — which the app said NOWHERE. Such
# a config is perfectly valid, so the loader is happy and the first-run wizard never sees it
# (that is for a config that does not LOAD), and the only symptom is an empty jobs table —
# which reads as "nothing matched yet", indistinguishable from "nothing was ever going to
# arrive".

def test_a_complete_install_is_reported_as_nothing_at_all():
    """The direction that matters most: the notice is on every page of the app, so a false
    positive is a permanent banner on a working install."""
    assert inert.install_notes(True, (("uk_sre", 2),)) == []
    assert inert.install_notes(True, (("a", 0), ("b", 1))) == []


def test_no_apify_token_is_reported_with_the_key_to_set():
    notes = inert.install_notes(False, (("uk_sre", 2),))
    assert len(notes) == 1
    assert notes[0].gate == "basics.api_token"
    assert "nothing can be fetched" in notes[0].why


def test_no_feed_anywhere_is_reported_and_names_the_search_when_there_is_only_one():
    """Named where naming it is useful and not where it would be a guess — with one search
    there is no question which needs the feed, with three there is."""
    one = inert.install_notes(True, (("uk_sre", 0),))
    assert len(one) == 1 and "uk_sre" in one[0].why and one[0].gate is None
    many = inert.install_notes(True, (("a", 0), ("b", 0)))
    assert len(many) == 1 and "one of your searches" in many[0].why


def test_the_no_feed_note_points_at_the_apify_tab_only_when_there_is_a_token():
    """That tab creates a task with its feed — but without a token it can show nothing, and
    the token note is already sending the reader to the right place."""
    assert [n.target for n in inert.install_notes(True, (("a", 0),))] == ["apify"]
    assert [n.target for n in inert.install_notes(False, (("a", 0),))] == [None, None]


def test_both_problems_are_reported_together():
    """A fresh install that skipped step one of the wizard has both, and being told about one
    at a time would mean fixing it only to be told about the next."""
    assert len(inert.install_notes(False, (("a", 0),))) == 2


def test_a_config_with_no_searches_at_all_is_not_this_functions_problem():
    """It cannot happen through the loader (a manifest-less config is an `UnconfiguredError`
    and the app is in setup mode, where the wizard is saying considerably more than this), so
    claiming "no search has a feed" about a config with no searches would be noise about a
    state this notice is not for."""
    assert inert.install_notes(True, ()) == []
    assert [n.gate for n in inert.install_notes(False, ())] == ["basics.api_token"]

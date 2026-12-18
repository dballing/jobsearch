"""`search.toml.DEFAULT`: the shipped values for a SEARCH, and the overlay onto each lens.

The sibling of `test_shipped_defaults.py`, one tier down, and the quiet mistake here is a
different one. At the global tier a bad overlay produces a config that is subtly not what
either file says. Here the risk is narrower and more expensive: `location_use_description` is
folded into `prompt_hash`, so a shipped value that disagreed with the in-code fallback would
mark every stored score in every search stale the moment this file started shipping — a
four-figure re-score that looks like nothing at all went wrong.

The other thing pinned here is the `own` / `config` split. The overlay must reach
`Search.config` (what the app uses) and must NOT reach `Search.own` (what the file says),
because the settings page renders `own` and would otherwise claim the lens declares four
settings it has never mentioned.
"""
from pathlib import Path

import pytest

import config as cfg
import viability
from config import (LENS_DEFAULTS_SHIPPED, ConfigError, lens_defaults_path_for, load_config,
                    load_lens_defaults, overlay_defaults)

_REPO = Path(__file__).resolve().parent.parent

_CANONICAL = """[basics]
api_token = "t"
username = "u"

[[searches]]
search_id = "tpm"
search_name = "TPM"
search_config_file = "searches/tpm.toml"
"""


def _install(tmp_path, lens: str, *, lens_defaults: "str | None" = None) -> Path:
    """A loadable two-file config whose lens file is `lens`.

    conftest already copied the real `config.toml.DEFAULT` and `search.toml.DEFAULT` into
    tmp_path; pass `lens_defaults` to replace the latter with a stub.
    """
    (tmp_path / "searches").mkdir(exist_ok=True)
    (tmp_path / "searches" / "tpm.toml").write_text(lens, encoding="utf-8")
    if lens_defaults is not None:
        (tmp_path / LENS_DEFAULTS_SHIPPED).write_text(lens_defaults, encoding="utf-8")
    p = tmp_path / "config.toml"
    p.write_text(_CANONICAL, encoding="utf-8")
    return p


def _shipped(tmp_path, text: str) -> dict:
    """Parse `text` as the shipped lens defaults in tmp_path."""
    (tmp_path / LENS_DEFAULTS_SHIPPED).write_text(text, encoding="utf-8")
    return load_lens_defaults(tmp_path)


# ── load_lens_defaults ────────────────────────────────────────────────────────

def test_a_missing_file_is_a_hard_error(tmp_path):
    (tmp_path / LENS_DEFAULTS_SHIPPED).unlink()
    with pytest.raises(ConfigError) as e:
        load_lens_defaults(tmp_path)
    assert LENS_DEFAULTS_SHIPPED in str(e.value) and "git checkout" in str(e.value)


def test_malformed_toml_is_a_hard_error(tmp_path):
    with pytest.raises(ConfigError, match="not valid TOML"):
        _shipped(tmp_path, "[viability\nenabled = false\n")   # unclosed table header


def test_a_stanza_no_lens_may_declare_is_refused(tmp_path):
    """A default under a stanza a search file can't own would be unescapable: the overlay
    puts it in every search's effective config and no search file is allowed to override it.
    Caught at load rather than trusted, because this file is hand-written."""
    with pytest.raises(ConfigError, match="unescapable"):
        _shipped(tmp_path, '[ai]\nmodel = "x"\n')


def test_a_shipped_task_list_is_refused(tmp_path):
    """The aggregator lesson, enforced. A key-wise overlay cannot express *deleting* a list
    entry, so a shipped `[[tasks]]` would be a feed no search file could remove."""
    with pytest.raises(ConfigError, match="must not declare"):
        _shipped(tmp_path, '[[tasks]]\nname = "shipped-feed"\n')


def test_shipped_labels_are_refused_the_same_way(tmp_path):
    with pytest.raises(ConfigError, match="must not declare"):
        _shipped(tmp_path, '[labels]\ndc = "DC/DMV"\n')


def test_the_defaults_sit_beside_the_config_not_beside_the_code(tmp_path):
    """Same rule as the global file and the aggregator list: it is configuration, so it sits
    with the configuration, and a throwaway config in a tmp dir gets exactly the defaults it
    declares instead of quietly inheriting the repo's."""
    assert lens_defaults_path_for(tmp_path) == tmp_path / LENS_DEFAULTS_SHIPPED


# ── through the real loader ───────────────────────────────────────────────────

def test_a_lens_that_declares_nothing_still_gets_the_shipped_values(tmp_path):
    c = load_config(_install(tmp_path, '[viability]\nprompt = "about me"\n'))
    v = c.get_search("tpm").config["viability"]
    assert v["auto_skip_confidence"] == "low"
    assert v["location_use_description"] is True
    assert v["enabled"] is False


def test_the_lens_file_wins_over_the_shipped_value(tmp_path):
    c = load_config(_install(
        tmp_path, '[viability]\nprompt = "p"\nauto_skip_confidence = "medium"\n'))
    assert c.get_search("tpm").config["viability"]["auto_skip_confidence"] == "medium"


def test_a_partial_viability_keeps_its_shipped_siblings(tmp_path):
    """Two levels, not a shallow merge: declaring one [viability] key must not wipe the
    others. This is the same failure the global overlay was built two-level to avoid."""
    c = load_config(_install(tmp_path, '[viability]\nenabled = true\nprompt = "p"\n'))
    v = c.get_search("tpm").config["viability"]
    assert v["enabled"] is True                      # the file's
    assert v["auto_skip_confidence"] == "low"        # still shipped
    assert v["location_use_description"] is True     # still shipped


def test_a_false_lens_value_is_not_treated_as_absent(tmp_path):
    """`location_use_description = false` is a decision. A truthiness-based overlay would
    replace it with the shipped `true` — and silently change the scoring hash with it."""
    c = load_config(_install(
        tmp_path, '[viability]\nprompt = "p"\nlocation_use_description = false\n'))
    assert c.get_search("tpm").config["viability"]["location_use_description"] is False


def test_the_overlay_does_not_reach_search_own(tmp_path):
    """`Search.own` is what the FILE says, and the settings page renders it. If the overlay
    leaked in, the page would show the lens declaring four settings it never mentioned — and
    once fields are editable, a save would write a shipped default into the user's file as if
    they had chosen it."""
    c = load_config(_install(tmp_path, '[viability]\nprompt = "about me"\n'))
    own = c.get_search("tpm").own["viability"]
    assert set(own) == {"prompt"}


def test_the_loader_refuses_without_the_shipped_file(tmp_path):
    p = _install(tmp_path, '[viability]\nprompt = "p"\n')
    (tmp_path / LENS_DEFAULTS_SHIPPED).unlink()
    with pytest.raises(ConfigError, match=LENS_DEFAULTS_SHIPPED):
        load_config(p)


def test_the_shipped_lens_file_is_watched_for_edits(tmp_path):
    """So editing a default takes effect on the next request, like every other config file."""
    c = load_config(_install(tmp_path, '[viability]\nprompt = "p"\n'))
    assert lens_defaults_path_for(tmp_path) in c.source_files


def test_lens_defaults_are_exposed_raw_for_the_settings_page(tmp_path):
    """The page resolves each lens field against this to say "default", so it needs the raw
    parse separately from the overlaid config — the same file-says/app-uses split as
    shipped_defaults vs shared."""
    c = load_config(_install(tmp_path, '[viability]\nprompt = "p"\n'))
    assert c.lens_defaults["viability"]["auto_skip_confidence"] == "low"


def test_every_search_gets_them_independently(tmp_path):
    """Two lenses, one shipped file: the overlay must not let one search's value leak into
    the other (which a shared mutable dict would do)."""
    (tmp_path / "searches").mkdir(exist_ok=True)
    (tmp_path / "searches" / "a.toml").write_text(
        '[viability]\nprompt = "a"\nauto_skip_confidence = "medium"\n')
    (tmp_path / "searches" / "b.toml").write_text('[viability]\nprompt = "b"\n')
    p = tmp_path / "config.toml"
    p.write_text(_CANONICAL.replace(
        '[[searches]]\nsearch_id = "tpm"\nsearch_name = "TPM"\n'
        'search_config_file = "searches/tpm.toml"\n',
        '[[searches]]\nsearch_id = "a"\nsearch_config_file = "searches/a.toml"\n'
        '[[searches]]\nsearch_id = "b"\nsearch_config_file = "searches/b.toml"\n'),
        encoding="utf-8")
    c = load_config(p)
    assert c.get_search("a").config["viability"]["auto_skip_confidence"] == "medium"
    assert c.get_search("b").config["viability"]["auto_skip_confidence"] == "low"


# ── the file we ship ──────────────────────────────────────────────────────────

def test_the_repo_ships_a_lens_defaults_file_that_parses():
    assert load_lens_defaults(_REPO)["viability"]["auto_skip_confidence"] == "low"


def test_the_shipped_lens_file_is_tracked_despite_the_blanket_toml_ignore():
    """The whole reason for the suffix, for the third time. Renamed to `search.toml`,
    .gitignore swallows it and the next clone can't start the app at all."""
    assert not LENS_DEFAULTS_SHIPPED.endswith(".toml")
    assert (_REPO / LENS_DEFAULTS_SHIPPED).exists()


def test_the_shipped_lens_file_carries_no_credentials():
    """It is tracked, so a real key in it would be committed. `[viability].api_key` is a
    deliberately commented-out placeholder."""
    assert "api_key" not in load_lens_defaults(_REPO)["viability"]


def test_the_shipped_lens_file_may_pre_set_options_behind_an_off_switch():
    """`auto_skip` ships off while `auto_skip_confidence` ships set, on purpose: turning the
    switch on should give you a sensible threshold, not a blank to fill in. Safe because
    inert.py tests membership against the DECLARED file, so a fresh install sees "default
    (dormant)" rather than a note telling it something it never wrote does nothing."""
    v = load_lens_defaults(_REPO)["viability"]
    assert v["auto_skip"] is False and v["auto_skip_confidence"] == "low"


def test_shipping_the_file_cannot_change_a_scoring_hash(tmp_path):
    """The expensive mistake, pinned end to end through the real loader.

    Before this file existed, a lens that didn't mention `location_use_description` had the
    key ABSENT from its effective config and the scorer fell back to `True` in code. Now the
    key is PRESENT in every search. Those two must hash identically, or merely shipping the
    file restamps every score in every search as stale. Compared through `load_config` rather
    than by reading the value, so it covers the overlay as well as the value.
    """
    p = _install(tmp_path, '[viability]\nprompt = "about me"\nlocation_prompt = "near here"\n')
    with_file = viability.scoring_hash_for_config(load_config(p).get_search("tpm").config)
    stub = {k: v for k, v in load_lens_defaults(tmp_path)["viability"].items()
            if k != "location_use_description"}
    body = "".join(f"{k} = {str(v).lower() if isinstance(v, bool) else repr(v)}\n"
                   for k, v in stub.items())
    _shipped(tmp_path, "[viability]\n" + body)
    without = viability.scoring_hash_for_config(load_config(p).get_search("tpm").config)
    assert with_file is not None and with_file == without

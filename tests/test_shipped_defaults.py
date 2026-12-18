"""`config.toml.DEFAULT`: the shipped values, the overlay, and `--trimdefaults`.

The overlay is where a mistake would be quietest. A shallow merge, or one that reached into
a collection, produces a config that loads fine and is subtly not what either file says —
and since every read site now trusts the overlay instead of carrying its own fallback, there
is nothing downstream to catch it.
"""
from pathlib import Path

import pytest

import ai_config
import config as cfg
from config import (DEFAULTS_SHIPPED, ConfigError, defaults_path_for, load_config,
                    load_shipped_defaults, overlay_defaults, trim_defaults)

_REPO = Path(__file__).resolve().parent.parent

_BASICS = """[basics]
api_token = "t"
username = "u"
"""
_MANIFEST = """
[[searches]]
search_id = "tpm"
search_name = "TPM"
search_config_file = "searches/tpm.toml"
"""


def _install(tmp_path, *, extra="", defaults=None) -> Path:
    """A loadable config. conftest already put the real config.toml.DEFAULT in tmp_path."""
    (tmp_path / "searches").mkdir(exist_ok=True)
    (tmp_path / "searches" / "tpm.toml").write_text("[viability]\nenabled = false\n")
    if defaults is not None:
        (tmp_path / DEFAULTS_SHIPPED).write_text(defaults, encoding="utf-8")
    p = tmp_path / "config.toml"
    p.write_text(_BASICS + extra + _MANIFEST, encoding="utf-8")
    return p


# ── overlay_defaults (pure) ───────────────────────────────────────────────────

def test_the_user_value_wins():
    assert overlay_defaults({"a": 1}, {"a": 2}) == {"a": 2}


def test_an_unset_key_comes_from_the_defaults():
    assert overlay_defaults({"a": 1}, {}) == {"a": 1}


def test_a_partial_table_keeps_its_shipped_siblings():
    """The reason this is a two-level merge. A shallow {**defaults, **user} would replace the
    whole [ai] table, so setting only `model` would silently drop the shipped `effort` — a
    config that reads as "the model I asked for, thinking at an effort nobody chose"."""
    out = overlay_defaults({"ai": {"model": "shipped", "effort": "medium"}},
                           {"ai": {"model": "mine"}})
    assert out["ai"] == {"model": "mine", "effort": "medium"}


def test_a_key_the_defaults_never_mention_survives():
    """Collections ride through untouched — which is how [company_aliases] and [[searches]]
    stay safe without a guard: they simply aren't in the defaults file, so there is nothing
    to merge them against."""
    user = {"company_aliases": {"X": "Y"}, "searches": [{"search_id": "a"}]}
    assert overlay_defaults({"basics": {}}, user)["company_aliases"] == {"X": "Y"}
    assert overlay_defaults({"basics": {}}, user)["searches"] == [{"search_id": "a"}]


def test_a_list_is_replaced_not_merged():
    """Same lesson as the aggregator fork: a per-item merge can't express removing an item,
    so lists are taken whole."""
    assert overlay_defaults({"x": [1, 2, 3]}, {"x": [1]}) == {"x": [1]}


def test_the_inputs_are_not_mutated():
    d, u = {"ai": {"model": "s"}}, {"ai": {"model": "m"}}
    overlay_defaults(d, u)
    assert d == {"ai": {"model": "s"}} and u == {"ai": {"model": "m"}}


# ── load_shipped_defaults ─────────────────────────────────────────────────────

def test_a_missing_file_is_a_hard_error(tmp_path):
    """Not fail-soft on purpose. Carrying on would mean every unset key reverting to whatever
    each call site last passed as a fallback — the scattered-defaults situation this file
    exists to end. One loud failure beats thirteen quiet ones."""
    (tmp_path / DEFAULTS_SHIPPED).unlink()
    with pytest.raises(ConfigError, match="missing"):
        load_shipped_defaults(tmp_path)


def test_the_missing_file_error_names_the_file_and_the_fix(tmp_path):
    (tmp_path / DEFAULTS_SHIPPED).unlink()
    with pytest.raises(ConfigError, match=f"git checkout {DEFAULTS_SHIPPED}"):
        load_shipped_defaults(tmp_path)


def test_malformed_toml_is_a_hard_error(tmp_path):
    (tmp_path / DEFAULTS_SHIPPED).write_text('[basics]\ndb_path = "unterminated\n')
    with pytest.raises(ConfigError, match="not valid TOML"):
        load_shipped_defaults(tmp_path)


def test_the_defaults_sit_beside_the_config_not_beside_the_code(tmp_path):
    assert defaults_path_for(tmp_path) == tmp_path / DEFAULTS_SHIPPED


# ── through the real loader ───────────────────────────────────────────────────

def test_an_unset_key_arrives_from_the_shipped_file(tmp_path):
    shipped = load_shipped_defaults(tmp_path)
    loaded = load_config(_install(tmp_path))
    assert loaded.shared["auto_ghost_days"] == shipped["basics"]["auto_ghost_days"]


def test_a_set_key_overrides_it(tmp_path):
    loaded = load_config(_install(tmp_path, extra="auto_ghost_days = 7\n"))
    assert loaded.shared["auto_ghost_days"] == 7


def test_every_search_inherits_the_overlaid_globals(tmp_path):
    loaded = load_config(_install(tmp_path))
    assert loaded.default_search().config["fuzzy_desc_threshold"] == \
        loaded.shared["fuzzy_desc_threshold"]


def test_setting_only_the_model_keeps_the_shipped_effort(tmp_path):
    """The two-level merge, end to end through the loader — the case that would break
    silently and bill differently."""
    shipped = load_shipped_defaults(tmp_path)
    loaded = load_config(_install(tmp_path, extra='\n[ai]\nmodel = "claude-opus-5-5"\n'))
    assert loaded.shared["ai"]["model"] == "claude-opus-5-5"
    assert loaded.shared["ai"]["effort"] == shipped["ai"]["effort"]


def test_the_loader_refuses_without_the_shipped_file(tmp_path):
    p = _install(tmp_path)
    (tmp_path / DEFAULTS_SHIPPED).unlink()
    with pytest.raises(ConfigError, match=DEFAULTS_SHIPPED):
        load_config(p)


def test_the_shipped_file_is_watched_for_edits(tmp_path):
    """Editing a default is a live config change like any other."""
    assert defaults_path_for(tmp_path) in load_config(_install(tmp_path)).source_files


def test_shipped_defaults_are_exposed_raw_for_the_settings_page(tmp_path):
    """Separate from `shared`, which already has them overlaid — the page has to say which
    file a value came from, the same file-says/app-uses split as raw_canonical."""
    loaded = load_config(_install(tmp_path, extra="auto_ghost_days = 7\n"))
    assert loaded.shipped_defaults["basics"]["auto_ghost_days"] != 7
    assert loaded.shared["auto_ghost_days"] == 7


# ── the file we ship ──────────────────────────────────────────────────────────

def test_the_repo_ships_a_defaults_file_that_parses():
    assert load_shipped_defaults(_REPO)["basics"]["db_path"]


def test_the_shipped_file_declares_no_collections():
    """[company_aliases], [[searches]] and the lens stanzas are the user's own data. One of
    them here would be overlaid under every config that didn't mention it."""
    shipped = load_shipped_defaults(_REPO)
    assert not set(shipped) & set(cfg.SEARCH_STANZAS)
    assert "company_aliases" not in shipped and "searches" not in shipped


# ── the two defaults that must never move ─────────────────────────────────────

# Most shipped defaults can be retuned freely: a changed `fuzzy_desc_threshold` arrives on a
# pull and the next ingest matches slightly differently. These two cannot, and the asymmetry
# is the whole point of this test. `db_path` and `uploads_dir` name WHERE THE DATA IS, and an
# install that never set them has no record of the old value — absence means "whatever the
# shipped file says". So changing either here re-points every such install on the next
# `git pull`, to a path that almost certainly does not exist, where `ensure_schema` creates a
# brand-new empty database. The app then starts, serves 200, and shows no jobs: every status,
# note, score and attachment is still on disk at the old path with nothing pointing at it and
# nothing saying so. No click, no prompt, no banner — the restart banner cannot fire, because
# from the config's point of view nothing was edited.
#
# This is a repo-only hazard, which is what makes a test a complete gate: the value can change
# in exactly one place and this is it.
#
# If you ever genuinely must move one, the test is not the obstacle — the migration is. You
# owe: a startup check that notices the OLD path still holds a database while the new one is
# absent (or newly created and empty), and either adopts it or refuses to start with a message
# naming both paths. Write that first, then change this.

_IMMOVABLE_DEFAULTS = {"db_path": "jobs.db", "uploads_dir": "uploads"}


@pytest.mark.parametrize("key,expected", sorted(_IMMOVABLE_DEFAULTS.items()))
def test_the_paths_that_name_where_the_data_lives_never_change(key, expected):
    assert load_shipped_defaults(_REPO)["basics"][key] == expected, (
        f"{key} changed in {cfg.DEFAULTS_SHIPPED}. Every install that never set it will "
        f"follow this on the next pull and land on an empty database. Read the comment above "
        f"this test before changing it.")


def test_the_pinned_path_keys_are_one_list(_=None):
    """`config.PINNED_PATH_KEYS` (which the writer uses) and `app._PINNED_CONFIG_FIELDS`
    (which the hot-reload exception uses) are the same two keys for the same reason. config.py
    owns the definition because it cannot import app."""
    import app
    assert cfg.PINNED_PATH_KEYS == app._PINNED_CONFIG_FIELDS


def test_both_immovable_defaults_are_the_pinned_fields_the_app_protects():
    """The list above is the same two fields `app._PINNED_CONFIG_FIELDS` refuses to hot-reload
    and `UNEDITABLE_FIELDS` refuses to save — not a coincidence, the same reason. Drift-locked
    so a third pinned path can't be added without someone deciding whether it is immovable
    too."""
    import app
    assert set(_IMMOVABLE_DEFAULTS) == set(app._PINNED_CONFIG_FIELDS)
    assert {f.split(".", 1)[1] for f in app.UNEDITABLE_FIELDS} == set(_IMMOVABLE_DEFAULTS)


def test_the_shipped_file_carries_no_credentials():
    """It is tracked, so a real token in it would be committed. The three credential keys are
    deliberately commented-out placeholders."""
    shipped = load_shipped_defaults(_REPO)
    assert "api_token" not in shipped.get("basics", {})
    assert "api_key" not in shipped.get("ai", {})
    assert "api_key" not in shipped.get("descriptions", {})


def test_the_shipped_file_is_tracked_despite_the_blanket_toml_ignore():
    """The whole reason for the suffix. Renamed to `config.toml.DEFAULT`'s obvious
    alternative, .gitignore swallows it and the next clone can't start the app at all."""
    assert not DEFAULTS_SHIPPED.endswith(".toml")
    assert (_REPO / DEFAULTS_SHIPPED).exists()


def test_reformat_effort_ships_live_and_does_not_follow_the_ai_default():
    """`[descriptions].effort` is the one AI key shipped LIVE instead of left to inherit [ai].

    Every other per-feature key is commented out so it cascades from [ai]. This one isn't, and
    the asymmetry is the point: reformatting is the app's highest-volume call (one per posting
    ingested) and the only feature where thinking buys nothing — the model re-formats text it
    was handed, and content_preserved throws the result away if the wording moved. Inheriting
    would mean raising the effort spent on *scoring* silently raised the reformat bill too.
    Measured at `low` on Haiku 5.5: ~1,680 output tokens/call, against ~1,040 on the
    non-reasoning Haiku 4.5 — thinking bills as output, so the cascade is not free.
    """
    shipped = load_shipped_defaults(_REPO)
    assert shipped["descriptions"]["effort"] == "low"
    # The sibling keys stay commented out — if one of these ever ships live, the comment
    # above needs rewriting, because "the one key that doesn't inherit" stops being true.
    assert "model" not in shipped["descriptions"]
    assert "api_key" not in shipped["descriptions"]


def test_reformat_effort_survives_a_raised_global_effort(tmp_path):
    """The behavioural half of the above, through the real resolver: cranking [ai].effort must
    not drag reformatting up with it."""
    cfg_obj = load_config(_install(tmp_path, extra='[ai]\neffort = "max"\n'))
    assert cfg_obj.shared["ai"]["effort"] == "max"
    assert cfg_obj.shared["descriptions"]["effort"] == "low"
    # resolve_effort returns (effort, was_set_explicitly).
    assert ai_config.resolve_effort(cfg_obj.shared, "descriptions")[0] == "low"
    assert ai_config.resolve_effort(cfg_obj.shared, "viability")[0] == "max"


# ── --trimdefaults ────────────────────────────────────────────────────────────

def test_trim_removes_a_key_that_merely_restates_the_default(tmp_path):
    shipped = load_shipped_defaults(tmp_path)
    days = shipped["basics"]["auto_ghost_days"]
    p = _install(tmp_path, extra=f"auto_ghost_days = {days}\n")
    changed, msg = trim_defaults(p)
    assert changed and "auto_ghost_days" in msg
    assert "auto_ghost_days" not in p.read_text()
    assert load_config(p).shared["auto_ghost_days"] == days      # unchanged in effect


def test_trim_keeps_a_key_you_actually_changed(tmp_path):
    p = _install(tmp_path, extra="auto_ghost_days = 7\n")
    trim_defaults(p)
    assert "auto_ghost_days = 7" in p.read_text()


def test_trim_reports_each_removal_with_its_value(tmp_path):
    """Stripping a key reinterprets it: afterwards "I chose this" and "I never touched it"
    are the same file. Saying what was removed is what makes that recoverable."""
    shipped = load_shipped_defaults(tmp_path)
    p = _install(tmp_path, extra=f'\n[ai]\nmodel = "{shipped["ai"]["model"]}"\n')
    _changed, msg = trim_defaults(p)
    assert "ai.model" in msg and shipped["ai"]["model"] in msg


def test_trim_writes_a_gitignored_backup_first(tmp_path):
    shipped = load_shipped_defaults(tmp_path)
    p = _install(tmp_path, extra=f"auto_ghost_days = {shipped['basics']['auto_ghost_days']}\n")
    before = p.read_text()
    trim_defaults(p)
    backup = tmp_path / "config.toml.backup"
    assert backup.exists() and backup.read_text() == before
    # `.backup` is covered by .gitignore; `.bak` is NOT, and would leave a file holding the
    # user's API tokens stageable.
    assert backup.suffix == ".backup"


def test_trim_never_touches_a_collection(tmp_path):
    shipped = load_shipped_defaults(tmp_path)
    p = _install(tmp_path,
                 extra=f"auto_ghost_days = {shipped['basics']['auto_ghost_days']}\n"
                       '\n[company_aliases]\n"Globex Corp" = "Globex"\n')
    trim_defaults(p)
    assert '"Globex Corp" = "Globex"' in p.read_text()
    assert len(load_config(p).searches) == 1


def test_trim_leaves_comments_and_layout_alone(tmp_path):
    shipped = load_shipped_defaults(tmp_path)
    p = _install(tmp_path,
                 extra=f"# a note of my own\nauto_ghost_days = "
                       f"{shipped['basics']['auto_ghost_days']}\nauto_ghost = true\n")
    trim_defaults(p)
    text = p.read_text()
    assert "# a note of my own" in text and "auto_ghost = true" in text


def test_trim_with_nothing_redundant_changes_nothing(tmp_path):
    p = _install(tmp_path, extra="auto_ghost_days = 7\n")
    before = p.read_text()
    changed, msg = trim_defaults(p)
    assert not changed and "nothing" in msg.lower()
    assert p.read_text() == before
    assert not (tmp_path / "config.toml.backup").exists()


def test_trim_is_not_repeatable(tmp_path):
    shipped = load_shipped_defaults(tmp_path)
    p = _install(tmp_path, extra=f"auto_ghost_days = {shipped['basics']['auto_ghost_days']}\n")
    assert trim_defaults(p)[0] is True
    assert trim_defaults(p)[0] is False


def test_trim_refuses_rather_than_change_the_effective_config(tmp_path, monkeypatch):
    """The verify-before-write guard, forced to fire. Same stance as --splitlenses and
    --dropaggregators: a half-done migration of a config file is worse than none."""
    shipped = load_shipped_defaults(tmp_path)
    p = _install(tmp_path, extra=f"auto_ghost_days = {shipped['basics']['auto_ghost_days']}\n")
    before = p.read_text()
    # Sabotage the rewrite so the result no longer matches the original's effective config.
    monkeypatch.setattr(cfg, "_strip_keys", lambda text, keys, nl: text.replace(
        'username = "u"', ""))
    changed, msg = trim_defaults(p)
    assert not changed and "refused" in msg
    assert p.read_text() == before

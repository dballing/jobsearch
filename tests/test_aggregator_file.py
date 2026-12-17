"""The aggregator list's own file: shipped defaults, a local fork, and the two migrators.

The thing under test is a precedence rule with teeth in both directions. Getting it wrong
is quiet in a way the rest of the config isn't: a list that silently comes out EMPTY doesn't
error, it just stops badging masked employers, stops offering the lookup, and starts feeding
"(posted via <board>)" to the scorer again — all of which look like "no aggregator postings
arrived this week".
"""
from pathlib import Path

import pytest

import config as cfg
from config import (AGGREGATORS_LOCAL, AGGREGATORS_SHIPPED, ConfigError,
                    aggregator_sources, drop_inline_aggregators, fork_aggregators,
                    load_aggregators, load_config, parse_aggregator_file)

_REPO = Path(__file__).resolve().parent.parent

SHIPPED = """# A banner that must travel with the block.
[[aggregators]]
name = "Haystack"

  [[aggregators.extract]]
  host = "haystackapp.io"
  company_actual = '<a href="/companies/[^"]*"[^>]*>(?P<value>[^<]+)</a>'

[[aggregators]]
name = "Ladders"
"""

CANONICAL = """[basics]
db_path = "jobs.db"
uploads_dir = "up"

[[searches]]
search_id = "tpm"
search_name = "TPM"
search_config_file = "searches/tpm.toml"
"""


def _install(tmp_path, *, shipped=SHIPPED, local=None, inline=None) -> Path:
    """Write a loadable two-file config, optionally with a shipped/local/inline board list."""
    (tmp_path / "searches").mkdir(exist_ok=True)
    (tmp_path / "searches" / "tpm.toml").write_text("[viability]\nenabled = false\n")
    canonical = tmp_path / "config.toml"
    canonical.write_text(CANONICAL + (inline or ""), encoding="utf-8")
    if shipped is not None:
        (tmp_path / AGGREGATORS_SHIPPED).write_text(shipped, encoding="utf-8")
    if local is not None:
        (tmp_path / AGGREGATORS_LOCAL).write_text(local, encoding="utf-8")
    return canonical


# ── Precedence ────────────────────────────────────────────────────────────────

def test_the_shipped_file_is_read_when_there_is_no_fork(tmp_path):
    aggs, src = load_aggregators(_install(tmp_path))
    assert [a.name for a in aggs] == ["Haystack", "Ladders"]
    assert src.name == AGGREGATORS_SHIPPED


def test_a_local_fork_wins_over_the_shipped_file(tmp_path):
    path = _install(tmp_path, local='[[aggregators]]\nname = "Only Mine"\n')
    aggs, src = load_aggregators(path)
    assert [a.name for a in aggs] == ["Only Mine"]
    assert src.name == AGGREGATORS_LOCAL


def test_a_fork_replaces_the_list_wholesale_so_a_board_can_be_deleted(tmp_path):
    """The reason the fork isn't merged per board. Under a merge, "I removed Ladders" and
    "I didn't mention Ladders" are the same file, so the deletion can't be expressed — and
    deleting a board (its postings stop being badged, filtered and exempted from the
    scorer's "posted via" note) is most of why you'd fork at all."""
    path = _install(tmp_path, local='[[aggregators]]\nname = "Haystack"\n')
    aggs, _src = load_aggregators(path)
    assert [a.name for a in aggs] == ["Haystack"]      # Ladders is gone, not inherited


def test_no_files_at_all_means_no_aggregators(tmp_path):
    aggs, src = load_aggregators(_install(tmp_path, shipped=None))
    assert aggs == () and src is None


def test_the_chosen_file_is_watched_for_edits(tmp_path):
    """Config is hot-reloaded off source_files' mtimes, so a fork you edit has to be in
    there or your change waits for an unrelated file to move."""
    loaded = load_config(_install(tmp_path, local=SHIPPED))
    assert tmp_path / AGGREGATORS_LOCAL in loaded.source_files
    assert loaded.aggregators_path.name == AGGREGATORS_LOCAL


def test_an_absent_file_is_not_watched(tmp_path):
    """_reload_if_stale stats every entry; naming a file that doesn't exist would turn a
    missing fork into a crash on the next request."""
    loaded = load_config(_install(tmp_path))
    assert all(p.exists() for p in loaded.source_files)


def test_a_fork_that_does_not_exist_yet_is_watched_for_its_appearance(tmp_path):
    """mtime watching is blind to a file being CREATED — no existing file's timestamp moves.
    Without this, `--forkaggregators` followed by an edit does nothing visible until some
    unrelated config file happens to be saved."""
    loaded = load_config(_install(tmp_path))
    assert loaded.absent_watch == [tmp_path / AGGREGATORS_LOCAL]


def test_an_existing_fork_is_not_in_the_absent_list(tmp_path):
    """It's in source_files instead; being in both would make every request look stale."""
    loaded = load_config(_install(tmp_path, local=SHIPPED))
    assert loaded.absent_watch == []
    assert tmp_path / AGGREGATORS_LOCAL in loaded.source_files


def test_the_sources_sit_beside_the_config_not_beside_the_code(tmp_path):
    local, shipped = aggregator_sources(tmp_path)
    assert local.parent == shipped.parent == tmp_path


def test_a_throwaway_config_inherits_nothing_from_the_repo(tmp_path):
    """The practical payoff of resolving beside the config: a test fixture's config gets the
    boards it declares, not whatever the repo happens to ship this week."""
    assert load_config(_install(tmp_path, shipped=None)).aggregators == ()


# ── The inline block is refused ───────────────────────────────────────────────

def test_an_inline_block_in_the_canonical_is_an_error(tmp_path):
    path = _install(tmp_path, inline='\n[[aggregators]]\nname = "Mine"\n')
    with pytest.raises(ConfigError, match="own file"):
        load_config(path)


def test_the_error_names_the_migrator(tmp_path):
    path = _install(tmp_path, inline='\n[[aggregators]]\nname = "Mine"\n')
    with pytest.raises(ConfigError, match="forkaggregators"):
        load_config(path)


def test_aggregators_is_no_longer_a_system_stanza():
    """Drift lock: the stanza has one home, and it isn't config.toml any more."""
    assert "aggregators" not in cfg.SYSTEM_STANZAS
    assert "aggregators" not in cfg.SEARCH_STANZAS


# ── parse_aggregator_file ─────────────────────────────────────────────────────

def test_a_stray_stanza_in_the_aggregator_file_is_an_error(tmp_path):
    """A fork that over-reached and dragged [company_aliases] out of config.toml would
    otherwise be silently ignored here — the aliases would just stop applying."""
    p = tmp_path / AGGREGATORS_LOCAL
    p.write_text('[company_aliases]\n"X" = "Y"\n\n[[aggregators]]\nname = "A"\n')
    with pytest.raises(ConfigError, match="company_aliases"):
        parse_aggregator_file(p)


def test_malformed_toml_names_the_file(tmp_path):
    p = tmp_path / AGGREGATORS_LOCAL
    p.write_text('[[aggregators]]\nname = "unterminated\n')
    with pytest.raises(ConfigError, match=AGGREGATORS_LOCAL):
        parse_aggregator_file(p)


def test_an_empty_file_is_a_legitimate_empty_list(tmp_path):
    p = tmp_path / AGGREGATORS_LOCAL
    p.write_text("# I don't want any of these treated specially.\n")
    assert parse_aggregator_file(p) == ()


# ── --forkaggregators ─────────────────────────────────────────────────────────

def test_fork_copies_the_shipped_file(tmp_path):
    path = _install(tmp_path)
    changed, msg = fork_aggregators(path)
    assert changed and AGGREGATORS_LOCAL in msg
    assert (tmp_path / AGGREGATORS_LOCAL).read_text() == SHIPPED
    assert load_config(path).aggregators_path.name == AGGREGATORS_LOCAL


def test_fork_refuses_to_overwrite_an_existing_fork(tmp_path):
    path = _install(tmp_path, local='[[aggregators]]\nname = "Mine"\n')
    changed, msg = fork_aggregators(path)
    assert not changed and "already yours" in msg
    assert 'name = "Mine"' in (tmp_path / AGGREGATORS_LOCAL).read_text()


def test_fork_moves_an_inline_block_out_with_its_comments(tmp_path):
    inline = ('\n# Why this board is here.\n[[aggregators]]\nname = "Mine"\n'
              '\n  [[aggregators.extract]]\n  host = "mine.example"\n'
              "  title_actual = '<h1>(?P<value>[^<]+)</h1>'\n")
    path = _install(tmp_path, inline=inline)
    changed, _msg = fork_aggregators(path)
    assert changed
    forked = (tmp_path / AGGREGATORS_LOCAL).read_text()
    assert "# Why this board is here." in forked        # the banner travelled
    assert "[[aggregators]]" not in path.read_text()    # and left nothing behind
    aggs = load_config(path).aggregators                # the config loads again
    assert [a.name for a in aggs] == ["Mine"]
    assert aggs[0].extracts[0].host == "mine.example"


def test_fork_leaves_the_rest_of_the_config_alone(tmp_path):
    path = _install(tmp_path, inline='\n[[aggregators]]\nname = "Mine"\n')
    fork_aggregators(path)
    kept = path.read_text()
    assert 'search_id = "tpm"' in kept and 'db_path = "jobs.db"' in kept


def test_fork_declines_when_the_inline_block_just_mirrors_the_shipped_one(tmp_path):
    """Forking an identical list buys nothing and costs every board added later, so the
    answer is "delete it", and the message has to say so — otherwise the migrator cheerfully
    freezes you at today's list for no reason at all."""
    path = _install(tmp_path, inline="\n" + SHIPPED)
    changed, msg = fork_aggregators(path)
    assert not changed
    assert "delete the block" in msg
    assert not (tmp_path / AGGREGATORS_LOCAL).exists()
    assert "[[aggregators]]" in path.read_text()        # untouched


def test_fork_with_nothing_to_copy_or_move_changes_nothing(tmp_path):
    path = _install(tmp_path, shipped=None)
    changed, msg = fork_aggregators(path)
    assert not changed and "nothing to fork" in msg


def test_fork_is_not_repeatable(tmp_path):
    path = _install(tmp_path, inline='\n[[aggregators]]\nname = "Mine"\n')
    assert fork_aggregators(path)[0] is True
    assert fork_aggregators(path)[0] is False


# ── --dropaggregators ─────────────────────────────────────────────────────────

def test_drop_removes_an_inline_block_that_mirrors_the_shipped_one(tmp_path):
    path = _install(tmp_path, inline="\n" + SHIPPED)
    changed, _msg = drop_inline_aggregators(path)
    assert changed
    assert "[[aggregators]]" not in path.read_text()
    loaded = load_config(path)
    assert [a.name for a in loaded.aggregators] == ["Haystack", "Ladders"]
    assert loaded.aggregators_path.name == AGGREGATORS_SHIPPED


def test_drop_reports_the_boards_you_gain(tmp_path):
    """Dropping a trimmed block ADDS boards. That is the point of the command, so it is
    stated rather than left for the user to notice weeks later."""
    path = _install(tmp_path, inline='\n[[aggregators]]\nname = "Ladders"\n')
    changed, msg = drop_inline_aggregators(path)
    assert changed and "Haystack" in msg


def test_drop_refuses_when_a_board_would_be_lost(tmp_path):
    path = _install(tmp_path, inline='\n[[aggregators]]\nname = "Only Mine"\n')
    changed, msg = drop_inline_aggregators(path)
    assert not changed and "Only Mine" in msg
    assert "[[aggregators]]" in path.read_text()


def test_drop_refuses_when_your_patterns_differ_from_the_shipped_ones(tmp_path):
    """Same board name, your own regex: silently replacing it with ours is exactly the
    "lost work" case, even though nothing disappears from the list."""
    inline = ('\n[[aggregators]]\nname = "Haystack"\n\n  [[aggregators.extract]]\n'
              '  host = "haystackapp.io"\n'
              "  company_actual = '<b>(?P<value>[^<]+)</b>'\n")
    path = _install(tmp_path, inline=inline)
    changed, msg = drop_inline_aggregators(path)
    assert not changed and "Haystack" in msg


def test_drop_refuses_without_a_shipped_file(tmp_path):
    path = _install(tmp_path, shipped=None, inline='\n[[aggregators]]\nname = "Mine"\n')
    changed, msg = drop_inline_aggregators(path)
    assert not changed and "no aggregator list at all" in msg


def test_drop_refuses_when_a_fork_would_shadow_the_shipped_file(tmp_path):
    """Otherwise the command's promise ("you now ride upstream") is false on arrival."""
    path = _install(tmp_path, local=SHIPPED, inline="\n" + SHIPPED)
    changed, msg = drop_inline_aggregators(path)
    assert not changed and AGGREGATORS_LOCAL in msg


def test_drop_with_no_inline_block_changes_nothing(tmp_path):
    path = _install(tmp_path)
    before = path.read_text()
    changed, msg = drop_inline_aggregators(path)
    assert not changed and "no inline" in msg
    assert path.read_text() == before


# ── The file we actually ship ─────────────────────────────────────────────────

def test_the_repo_ships_an_aggregator_file_that_loads():
    """It is read by every install on every start, not just copied by new users, so a typo
    here is a startup error for everyone rather than a bad first run for someone."""
    aggs = parse_aggregator_file(_REPO / AGGREGATORS_SHIPPED)
    assert len(aggs) >= 5
    assert any(a.extracts for a in aggs)


def test_the_example_config_no_longer_declares_aggregators():
    """Drift lock in the other direction: re-adding the block to the template would hand
    every new user a config the loader refuses."""
    import tomllib
    data = tomllib.loads((_REPO / "config.toml.example").read_text(encoding="utf-8"))
    assert "aggregators" not in data


def test_the_shipped_file_is_tracked_despite_the_blanket_toml_ignore():
    """The whole reason for the `.toml.DEFAULT` suffix. If someone renames this file to
    `aggregators.toml`, .gitignore swallows it and the next clone has no boards at all."""
    assert not AGGREGATORS_SHIPPED.endswith(".toml")
    assert (_REPO / AGGREGATORS_SHIPPED).exists()

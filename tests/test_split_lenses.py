"""The --splitlenses migrator: move a pre-split config's search stanzas into their own file.

Every install made before the two-file layout keeps its settings inline in `config.toml`, a
shape the loader now refuses outright. This is the only supported way across, so it has to be
both correct and *safe to refuse* — a half-done move would either strand a manifest pointing at
a missing file (config no longer loads) or quietly drop a stanza, and dropping `[viability]`
re-scores an entire database at real API cost. Every refusal path below therefore asserts the
files on disk are untouched, not just that the return value said no.

Pure and hermetic: file operations under tmp_path, no DB and no network. (The other half of
the migration — re-tagging the stored `__default__` rows onto the named search — is
`ingest.adopt_legacy`, covered by test_multi_search.py.)
"""
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

import config
from config import ConfigError, load_config, split_lenses

# A realistic pre-split config: banner comments above stanzas, inline comments, the search
# stanzas interleaved with the system ones rather than conveniently grouped at the end.
PRE_SPLIT = """# ── My job search ─────────────────────────────────────────────
[basics]
api_token = "tok"          # apify
db_path = "jobs.db"
uploads_dir = "up"

# ── Viability scoring ─────────────────────────────────────────
# What the AI is told to look for.
[viability]
enabled = true
prompt = "I am a technical program manager."
reject_companies = ["Initech"]

[company_aliases]
"Sirius XM" = "SiriusXM"

# ── Feeds ─────────────────────────────────────────────────────
[[tasks]]
name = "tpm-linkedin"
label = "dc"

[[tasks]]
name = "tpm-ats"
label = "dc"

[labels]
dc = "DC/DMV"

[ai]
model = "claude-haiku-5-5"
"""


@pytest.fixture
def pre_split(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(PRE_SPLIT, encoding="utf-8")
    return p


def test_the_pre_split_config_is_exactly_what_the_loader_now_refuses(pre_split):
    """Pins the premise: without the migrator this file is dead, which is what makes the
    migrator the only path forward rather than a convenience."""
    with pytest.raises(ConfigError, match="--splitlenses"):
        load_config(pre_split)


def test_it_moves_the_search_stanzas_and_leaves_the_system_ones(pre_split):
    changed, msg = split_lenses(pre_split, "tpm", "TPM roles")
    assert changed, msg

    canonical = tomllib.loads(pre_split.read_text(encoding="utf-8"))
    lens = tomllib.loads((pre_split.parent / "searches" / "tpm.toml").read_text(encoding="utf-8"))
    assert set(canonical) == {"basics", "company_aliases", "ai", "searches"}
    assert set(lens) == {"viability", "tasks", "labels"}
    # Repeated [[tasks]] blocks survive as a list, not as the last one wins.
    assert [t["name"] for t in lens["tasks"]] == ["tpm-linkedin", "tpm-ats"]


def test_the_result_loads_and_is_settings_neutral(pre_split):
    """The point of the move is that nothing changes. Checked here against the ORIGINAL file's
    own flattened globals rather than against the migrator's internal guard, so a bug in that
    guard can't certify itself."""
    # Built the way the loader builds it — shipped defaults with the file laid over them —
    # so this compares effective config to effective config. Reaching for the raw parse here
    # would now be comparing a pre-overlay dict to a post-overlay one and failing for a
    # reason that has nothing to do with the migration.
    # Two overlays, because there are two shipped-defaults tiers: the globals go under the
    # whole file, then the per-search defaults go under its [viability]. Order matters only
    # in that both sit UNDER what the file says; neither can alter a value it declares.
    before = config.overlay_defaults(
        config.load_lens_defaults(pre_split.parent),
        config.overlay_defaults(
            config._flatten_basics(config.load_shipped_defaults(pre_split.parent), pre_split),
            config._flatten_basics(tomllib.loads(PRE_SPLIT), pre_split)))
    # Hand-built from the overlay helpers because the real loader REFUSES a pre-split file
    # (lens stanzas in the canonical) — which means it also skips the data-path resolution
    # `load_config` does, so apply it here or the comparison fails on a difference the split
    # had nothing to do with.
    for _k in config.PINNED_PATH_KEYS:
        if _k in before:
            before[_k] = config.resolve_pinned_path(before[_k], pre_split.parent)
    assert split_lenses(pre_split, "tpm", "TPM roles")[0]

    cfg = load_config(pre_split)
    assert [s.id for s in cfg.searches] == ["tpm"]
    search = cfg.get_search("tpm")
    assert search.name == "TPM roles"
    assert search.config == before
    assert [t["name"] for t in search.tasks] == ["tpm-linkedin", "tpm-ats"]
    assert cfg.label_names == {"dc": "DC/DMV"}


def test_the_new_search_adopts_the_legacy_rows(pre_split):
    """Without adopts_legacy the migration would silently orphan every stored row: status,
    scores, notes and applied dates all hang off search_id = '__default__'."""
    assert split_lenses(pre_split, "tpm")[0]
    cfg = load_config(pre_split)
    assert cfg.adopter is not None and cfg.adopter.id == "tpm"


def test_comments_travel_with_their_stanza(pre_split):
    """Banner comments are this project's documentation. A move that left them behind would
    strand each explanation above an unrelated stanza — worse than deleting them, because the
    file would then actively mislead."""
    assert split_lenses(pre_split, "tpm")[0]
    kept = pre_split.read_text(encoding="utf-8")
    moved = (pre_split.parent / "searches" / "tpm.toml").read_text(encoding="utf-8")

    assert "# ── Viability scoring ──" in moved and "# ── Viability scoring ──" not in kept
    assert "# What the AI is told to look for." in moved
    assert "# ── Feeds ──" in moved and "# ── Feeds ──" not in kept
    assert "# ── My job search ──" in kept        # the file-level banner stays put
    assert "# apify" in kept                      # inline comments preserved
    assert kept.startswith("# ── My job search ──")


def test_it_is_not_repeatable(pre_split):
    assert split_lenses(pre_split, "tpm")[0]
    changed, msg = split_lenses(pre_split, "other")
    assert changed is False and "already has [[searches]]" in msg


def test_it_refuses_to_overwrite_an_existing_lens_file(pre_split):
    (pre_split.parent / "searches").mkdir()
    (pre_split.parent / "searches" / "tpm.toml").write_text("# mine\n", encoding="utf-8")
    changed, msg = split_lenses(pre_split, "tpm")
    assert changed is False and "already exists" in msg
    assert pre_split.read_text(encoding="utf-8") == PRE_SPLIT
    assert (pre_split.parent / "searches" / "tpm.toml").read_text(encoding="utf-8") == "# mine\n"


@pytest.mark.parametrize("bad", ["bad id!", "a/b", "", "tpm.toml", "../x"])
def test_it_refuses_an_unusable_search_id(pre_split, bad):
    """The id becomes both a filename and a database key, so anything path-ish or exotic is a
    problem later rather than now."""
    changed, msg = split_lenses(pre_split, bad)
    assert changed is False and "invalid search_id" in msg
    assert pre_split.read_text(encoding="utf-8") == PRE_SPLIT


def test_it_refuses_the_reserved_legacy_id(pre_split):
    """'__default__' is the tag the stored rows already carry. Naming the new search after it
    would make adopt_legacy a no-op pointed at itself, and the reserved id is rejected by the
    loader anyway — better to say why here than to write a config that won't load."""
    changed, msg = split_lenses(pre_split, config.DEFAULT_SEARCH_ID)
    assert changed is False and "reserved" in msg
    assert pre_split.read_text(encoding="utf-8") == PRE_SPLIT


def test_it_refuses_a_config_with_nothing_to_move(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('[basics]\ndb_path = "jobs.db"\n', encoding="utf-8")
    changed, msg = split_lenses(p, "tpm")
    assert changed is False and "to move" in msg
    assert not (tmp_path / "searches").exists()


def test_a_write_failure_leaves_the_shared_config_untouched(pre_split, monkeypatch):
    """Same contract as the other temp-then-rename writers (add_company_alias, --fixbasics):
    a full disk must not leave a config that no longer loads."""
    import os
    real = os.replace

    def boom(src, dst):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", boom)
    changed, msg = split_lenses(pre_split, "tpm")
    assert changed is False and "could not write" in msg
    assert pre_split.read_text(encoding="utf-8") == PRE_SPLIT
    assert not pre_split.with_name("config.toml.tmp").exists()
    monkeypatch.setattr(os, "replace", real)


def test_a_search_only_config_still_splits(tmp_path):
    """The degenerate case: nothing but search stanzas. The canonical ends up holding only the
    manifest, which must still be a loadable file rather than an empty one."""
    p = tmp_path / "config.toml"
    p.write_text('[viability]\nprompt = "p"\n', encoding="utf-8")
    assert split_lenses(p, "solo")[0]
    cfg = load_config(p)
    assert cfg.get_search("solo").config["viability"]["prompt"] == "p"


def test_the_lens_file_path_can_be_overridden(pre_split):
    assert split_lenses(pre_split, "tpm", lens_rel="lenses/mine.toml")[0]
    assert (pre_split.parent / "lenses" / "mine.toml").is_file()
    assert load_config(pre_split).get_search("tpm").path == pre_split.parent / "lenses/mine.toml"


def test_the_app_refuses_to_start_with_one_line_not_a_traceback(pre_split, tmp_path):
    """Every install upgrading from the single-file layout hits this exactly once, and the
    intended reader is someone who did not write the loader. Checked in a subprocess because
    the failure is at import: app.py loads the config to open the DB before any route exists,
    so there is no last-good config to fall back on and no request to fail soft on."""
    root = Path(__file__).resolve().parent.parent
    env = {**os.environ, "JOBSEARCH_CONFIG": str(pre_split),
           "JOBSEARCH_DB": str(tmp_path / "jobs.db"),
           "PYTHONPATH": str(root / "lib")}
    r = subprocess.run([sys.executable, "-c", "import app"], env=env,
                       capture_output=True, text=True)
    assert r.returncode == 1
    assert "--splitlenses" in r.stderr
    assert "Traceback" not in r.stderr, r.stderr

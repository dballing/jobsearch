"""The shipped per-search ("lens") example must stay loadable.

`search.toml.example` is the only copy-pasteable illustration of a Path B lens file, and the
failure mode of an example is that it rots quietly: a key gets renamed, the file still parses
as TOML, and the next person's first run dies on a config they copied from us. So these parse
it through the REAL loader, in the real shape -- paired with a globals-only canonical config,
because a Path B canonical no longer declares the per-search stanzas itself.
"""
import tomllib
from pathlib import Path

import pytest

import viability
from config import ConfigError, load_config

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "search.toml.example"

# A Path B canonical: shared globals + a manifest, and none of the per-search stanzas.
CANONICAL = """
[basics]
apify_token = "x"
db_path = "jobs.db"

[[searches]]
search_id          = "tpm"
search_name        = "TPM"
search_config_file = "SEARCHFILE"
"""


@pytest.fixture
def loaded(tmp_path):
    """The shipped example, loaded exactly as a user's copy in searches/ would be."""
    searches = tmp_path / "searches"
    searches.mkdir()
    lens = searches / "tpm.toml"
    lens.write_text(EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    canonical = tmp_path / "config.toml"
    canonical.write_text(CANONICAL.replace("SEARCHFILE", "searches/tpm.toml"), encoding="utf-8")
    return load_config(str(canonical))


def test_the_example_exists_and_is_tracked_as_an_example():
    """The *.toml ignore exempts only .example, which is why the name matters."""
    assert EXAMPLE.is_file()
    assert EXAMPLE.name.endswith(".toml.example")


def test_the_shipped_example_loads_through_the_real_loader(loaded):
    assert [s.id for s in loaded.searches] == ["tpm"]
    assert loaded.searches[0].name == "TPM"


def test_it_declares_only_per_search_stanzas():
    """The split is enforced at load, so an example that got it wrong would be a trap."""
    data = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    assert set(data) <= {"viability", "tasks", "labels"}, f"unexpected stanza: {sorted(data)}"
    assert "searches" not in data and "basics" not in data


def test_redeclaring_a_global_is_still_a_loud_error(tmp_path):
    """Pins the rule the example's header describes, so the prose can't outlive the behaviour."""
    searches = tmp_path / "searches"
    searches.mkdir()
    (searches / "tpm.toml").write_text(
        EXAMPLE.read_text(encoding="utf-8") + '\n[company_aliases]\n"Foo Inc" = "Foo"\n',
        encoding="utf-8")
    canonical = tmp_path / "config.toml"
    canonical.write_text(
        CANONICAL.replace("SEARCHFILE", "searches/tpm.toml")
        + '\n[company_aliases]\n"Bar Inc" = "Bar"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="redeclares global stanza"):
        load_config(str(canonical))


def test_its_viability_settings_reach_the_search(loaded):
    cfg = loaded.searches[0].config
    assert cfg["viability"]["enabled"] is True
    assert "technical program manager" in cfg["viability"]["prompt"]
    assert "Alexandria" in cfg["viability"]["location_prompt"]


def test_its_reject_lists_parse_into_working_sets(loaded):
    """Not just present -- actually usable by the helpers that consume them."""
    cfg = loaded.searches[0].config
    rejects = viability.build_reject_set(cfg)
    assert viability.is_rejected_company("Initech", rejects)
    assert viability.is_rejected_company("globex", rejects), "case-insensitive"
    assert not viability.is_rejected_company("Initech Solutions", rejects), "whole-field"
    domains = viability.build_reject_domain_set(cfg)
    assert viability.matched_reject_domain("https://join.com/jobs/1", domains)
    assert not viability.matched_reject_domain("https://notjoin.com/jobs/1", domains), \
        "label-boundary, as the example claims"


def test_its_tasks_and_labels_reach_the_search(loaded):
    cfg = loaded.searches[0].config
    tasks = cfg["tasks"]
    assert [t["name"] for t in tasks] == ["my-tpm-search", "my-tpm-search-career-sites"]
    assert {t["label"] for t in tasks} == {"dc"}, "one label, as the comment explains"
    assert cfg["labels"]["dc"] == "DC/DMV"


def test_it_keeps_one_tasks_entry_per_apify_task():
    """The example's own warning: two entries for ONE task share a history scope and the
    first to run starves the second. An example that violated it would teach the bug."""
    data = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    names = [t["name"] for t in data["tasks"]]
    assert len(names) == len(set(names)), f"duplicate task entry: {names}"


def test_the_commented_resume_path_is_relative_to_the_search_file():
    """A lens file resolves resume_file against ITS OWN directory, so an example copied into
    searches/ needs a ../ for a repo-root resume. Pins the claim, since getting it wrong is a
    loud ConfigError on someone's first run."""
    text = EXAMPLE.read_text(encoding="utf-8")
    assert "# resume_file" in text, "must ship commented -- the file won't exist"
    assert "../resume.pdf" in text


def test_a_resume_in_the_search_files_own_directory_resolves(tmp_path):
    """The other half of that claim, exercised rather than asserted."""
    searches = tmp_path / "searches"
    searches.mkdir()
    (searches / "cv.md").write_text("# CV\n\nTPM, 15 years.\n", encoding="utf-8")
    (searches / "tpm.toml").write_text(
        EXAMPLE.read_text(encoding="utf-8").replace(
            '# resume_file = "../resume.pdf"', 'resume_file = "cv.md"'),
        encoding="utf-8")
    canonical = tmp_path / "config.toml"
    canonical.write_text(CANONICAL.replace("SEARCHFILE", "searches/tpm.toml"), encoding="utf-8")
    cfg = load_config(str(canonical))
    assert "TPM, 15 years." in cfg.searches[0].config["viability"]["prompt"]

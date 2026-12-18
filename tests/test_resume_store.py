"""The resume library: a named file in the store, and a path in the lens file.

The load-bearing property these tests exist to pin is the one that is expensive to get wrong:
**the config holds a PATH, and the staleness hash covers the resume's TEXT**, so importing a
file a search already uses re-points it for free, while genuinely changing the resume moves the
hash and goes through the re-score dialog. `adopt_path` asserts the first rather than trusting
it, because being wrong about it bills a full re-score of every job in every affected search
with nothing visibly wrong.
"""
import argparse
import os
import shutil
import sqlite3
import tempfile
import tomllib
from pathlib import Path

import pytest

import config
import ingest
import resume_store
from resume import extract_resume_text
from viability import scoring_hash_for_config

_FIXTURE_PDF = Path(__file__).parent / "fixtures" / "sample_resume.pdf"
_PROMPT = "Twenty years of platform engineering; after staff+ IC roles, not management."
_SYSTEM = '[basics]\napi_token = "apify_api_NOT-A-REAL-TOKEN"\nusername = "someone"\n'


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(ingest.SCHEMA)
    yield conn
    conn.close()


def _install(tmp_path, *, lenses, resume_rel=None):
    """Write a loadable config with one lens file per entry in `lenses`.

    `lenses` is {search_id: resume_file value or None}. Returns the canonical path.
    """
    searches = tmp_path / "searches"
    searches.mkdir(exist_ok=True)
    manifest = ""
    for sid, rel in lenses.items():
        body = f'[viability]\nprompt = "{_PROMPT}"\n'
        if rel:
            body += f'resume_file = "{rel}"\n'
        (searches / f"{sid}.toml").write_text(body, encoding="utf-8")
        manifest += (f'\n[[searches]]\nsearch_id = "{sid}"\nsearch_name = "Search {sid}"\n'
                     f'search_config_file = "searches/{sid}.toml"\n')
    canonical = tmp_path / "config.toml"
    canonical.write_text(_SYSTEM + manifest, encoding="utf-8")
    return canonical


# ── Naming: cosmetic on purpose, except the extension ─────────────────────────────────────

@pytest.mark.parametrize("name, slug", [
    ("Platform engineering (2026)", "platform-engineering-2026"),
    ("  spaced  out  ", "spaced-out"),
    ("Linux / sysadmin", "linux-sysadmin"),
    ("!!!", "resume"),
    ("日本語", "resume"),
    ("", "resume"),
])
def test_the_slug_is_recognizable_and_never_refuses_a_real_name(name, slug):
    """The display name carries the meaning; the slug only has to make a directory listing
    readable. So a name that transliterates to nothing falls back rather than being refused —
    refusing a perfectly good Japanese name because of how it slugifies would be absurd."""
    assert resume_store.slug_for(name) == slug


def test_the_stored_name_keeps_the_extension_and_drops_the_client_filename():
    """The extension is NOT cosmetic: `extract_resume_text` dispatches on `suffix.lower()`, so
    losing it would route a PDF through the UTF-8 text reader. Everything else about the
    client's filename is discarded, as `upload_attachment` discards it."""
    name = resume_store.stored_name_for("Platform engineering", "Derek Balling Resume.PDF",
                                        token="8f3a2c")
    assert name == "platform-engineering-8f3a2c.pdf"
    assert "Derek" not in name


@pytest.mark.parametrize("original, expect_ext", [
    ("cv.pdf", ".pdf"), ("cv.docx", ".docx"), ("cv.md", ".md"),
    ("cv", ""),                       # extension-less is a real case: read as UTF-8 text
    ("cv.tar.gz", ".gz"),
    ("../../etc/passwd", ""),         # no separator may survive into a filename
    ("cv.wayyytoolongextension", ""),
])
def test_only_a_plausible_extension_survives(original, expect_ext):
    name = resume_store.stored_name_for("x", original, token="aaaaaa")
    assert name == f"x-aaaaaa{expect_ext}"
    assert "/" not in name and "\\" not in name


def test_the_path_written_into_a_lens_file_is_relative_to_that_file(tmp_path):
    """`_apply_resume` resolves relative to the directory of the file that declared
    `[viability]`, so the value is computed per lens file rather than hard-coded."""
    conventional = tmp_path / "searches" / "tpm.toml"
    assert resume_store.relative_to_lens("cv-1.pdf", tmp_path, conventional) == "resumes/cv-1.pdf"
    # A lens file somewhere else still gets a path that actually reaches the store.
    elsewhere = tmp_path / "elsewhere" / "tpm.toml"
    rel = resume_store.relative_to_lens("cv-1.pdf", tmp_path, elsewhere)
    assert os.path.normpath(elsewhere.parent / rel) == str(
        resume_store.store_dir(tmp_path) / "cv-1.pdf")


# ── Adding: validated before the entry exists ─────────────────────────────────────────────

def test_a_good_resume_lands_with_its_character_count(db, tmp_path):
    entry, err = resume_store.add_resume(db, tmp_path, "Platform engineering", "cv.md",
                                         b"# Derek\n\nTwenty years of platform work.\n")
    assert err is None and entry is not None
    assert entry.chars == len("# Derek\n\nTwenty years of platform work.")
    assert (resume_store.store_dir(tmp_path) / entry.stored_name).exists()
    assert db.execute("SELECT COUNT(*) FROM resumes").fetchone()[0] == 1


@pytest.mark.parametrize("name, data, original, because", [
    ("", b"text", "cv.md", "A name is needed"),
    ("x", b"", "cv.md", "empty"),
    ("x", b"   \n\t\n", "cv.md", "extracted to no text"),
    ("x", b"\x89PNG\r\n\x1a\n\x00", "cv.md", "not valid UTF-8"),
    ("x", b"anything", "cv.doc", "legacy .doc isn't supported"),
    ("x", b"anything", "cv.xyz", "unsupported resume format"),
])
def test_a_file_that_cannot_be_read_is_refused_at_upload(db, tmp_path, name, data, original,
                                                         because):
    """In `resume.py`'s own words, and at UPLOAD — not as a ConfigError that stops the 1am cron
    the first time a search points at it. Nothing is left in the store or the table."""
    entry, err = resume_store.add_resume(db, tmp_path, name, original, data)
    assert entry is None and because in err
    assert db.execute("SELECT COUNT(*) FROM resumes").fetchone()[0] == 0
    directory = resume_store.store_dir(tmp_path)
    assert not directory.exists() or list(directory.iterdir()) == []


def test_an_oversized_file_is_refused_before_anything_is_written(db, tmp_path):
    entry, err = resume_store.add_resume(db, tmp_path, "x", "cv.md",
                                         b"a" * (resume_store.MAX_UPLOAD_BYTES + 1))
    assert entry is None and "MB limit" in err
    assert not resume_store.store_dir(tmp_path).exists()


def test_identical_bytes_return_the_existing_entry_rather_than_a_second_copy(db, tmp_path):
    """With "a new upload is a new entry" as the rule, an accidental re-upload would otherwise
    quietly double the library."""
    data = b"# Derek\n\nSame bytes both times.\n"
    first, _ = resume_store.add_resume(db, tmp_path, "Platform engineering", "cv.md", data)
    again, note = resume_store.add_resume(db, tmp_path, "Another name", "other.md", data)
    assert again.stored_name == first.stored_name
    assert "already have these exact bytes" in note and "Platform engineering" in note
    assert db.execute("SELECT COUNT(*) FROM resumes").fetchone()[0] == 1
    assert len(list(resume_store.store_dir(tmp_path).iterdir())) == 1


def test_a_real_pdf_round_trips(db, tmp_path):
    pytest.importorskip("pypdf")
    entry, err = resume_store.add_resume(db, tmp_path, "From a PDF", "sample_resume.pdf",
                                         _FIXTURE_PDF.read_bytes())
    assert err is None and entry.stored_name.endswith(".pdf")
    # The committed fixture is a deliberately tiny one-page PDF ("Derek Balling TPM"), so the
    # figure to pin is that `chars` reflects the EXTRACTED text rather than the file size.
    assert entry.chars == len(extract_resume_text(_FIXTURE_PDF))
    assert entry.chars < entry.size


# ── The library's two tolerated mismatches ────────────────────────────────────────────────

def test_a_row_whose_file_is_gone_is_reported_missing_and_is_not_offerable(db, tmp_path):
    """The index lives in jobs.db and the files live beside the config, so a database
    "start fresh" parts them. Saying so beats pretending."""
    entry, _ = resume_store.add_resume(db, tmp_path, "Platform engineering", "cv.md", b"body")
    (resume_store.store_dir(tmp_path) / entry.stored_name).unlink()
    found = resume_store.get_entry(db, tmp_path, entry.stored_name)
    assert found.exists is False and found.usable is False and found.named is True


def test_a_file_nobody_named_is_listed_as_unnamed_rather_than_hidden(db, tmp_path):
    directory = resume_store.store_dir(tmp_path)
    directory.mkdir(parents=True)
    (directory / "orphan.md").write_text("left behind", encoding="utf-8")
    [entry] = resume_store.library(db, tmp_path)
    assert entry.stored_name == "orphan.md" and entry.named is False and entry.usable is True


def test_an_empty_library_on_a_database_without_the_table_is_not_an_error(tmp_path):
    """`library` is read by the settings page, which must render against a database that
    predates this feature rather than 500."""
    bare = sqlite3.connect(":memory:")
    assert resume_store.library(bare, tmp_path) == []
    bare.close()


def _open_as_ingest(path: str) -> None:
    ingest.open_db(path).close()


def _open_as_app(path: str) -> None:
    """What `app._init_db` does: the base schema, then the later columns and tables."""
    import app
    conn = sqlite3.connect(path)
    ingest.ensure_schema(conn)
    app._migrate(conn)
    conn.commit()
    conn.close()


@pytest.mark.parametrize("drive", [_open_as_ingest, _open_as_app],
                         ids=["ingest.open_db", "app._init_db"])
def test_a_database_from_before_the_feature_gains_the_table_on_the_next_open(drive):
    """Driven through the real startup paths, against a database seeded with `ingest.SCHEMA`
    minus this module's DDL — the closest thing to an install from before the feature.

    What this pins is the OUTCOME, not a particular mechanism. `ensure_schema` runs on every
    open of both entry points, so the `CREATE TABLE IF NOT EXISTS` in `ingest.SCHEMA` reaches a
    live database by itself and no `ensure_resumes` call site is needed; drop the DDL from
    `SCHEMA` without adding one and this fails. The symptom it guards against is quiet —
    `library` tolerates a missing table (it has to, for exactly this database), so the settings
    page would render an empty library beside a full directory and only the first upload would
    raise."""
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "jobs.db")
        seed = sqlite3.connect(path)
        seed.executescript(ingest.SCHEMA.replace(resume_store.SCHEMA, ""))
        seed.close()
        assert not _has_resumes(path), "the fixture should start without the table"
        drive(path)
        assert _has_resumes(path)


def _has_resumes(path: str) -> bool:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND "
                            "name='resumes'").fetchone() is not None
    finally:
        conn.close()


# ── Deletion ──────────────────────────────────────────────────────────────────────────────

def test_a_resume_two_searches_use_cannot_be_deleted_and_both_are_named(db, tmp_path):
    """A hard guard, not a courtesy: `config.py` turns a missing resume into a ConfigError, so
    deleting one in use stops ingest and re-scoring at the next cron run while the web app
    carries on serving the last-good config — nothing visible changes."""
    entry, _ = resume_store.add_resume(db, tmp_path, "Shared", "cv.md", b"body", token="aaaaaa")
    canonical = _install(tmp_path, lenses={"one": "resumes/shared-aaaaaa.md",
                                           "two": "resumes/shared-aaaaaa.md"})
    cfg = config.load_config(canonical)
    ok, message = resume_store.delete_resume(db, tmp_path, entry.stored_name, cfg.searches)
    assert ok is False
    assert "'Search one'" in message and "'Search two'" in message
    assert "config that won't load" in message
    assert (resume_store.store_dir(tmp_path) / entry.stored_name).exists()
    assert db.execute("SELECT COUNT(*) FROM resumes").fetchone()[0] == 1


def test_one_remaining_user_is_still_enough_to_refuse(db, tmp_path):
    resume_store.add_resume(db, tmp_path, "Shared", "cv.md", b"body", token="aaaaaa")
    canonical = _install(tmp_path, lenses={"one": "resumes/shared-aaaaaa.md", "two": None})
    cfg = config.load_config(canonical)
    ok, message = resume_store.delete_resume(db, tmp_path, "shared-aaaaaa.md", cfg.searches)
    assert ok is False and "'Search one'" in message and "Search two" not in message


def test_a_resume_no_search_uses_is_deleted_file_and_all(db, tmp_path):
    entry, _ = resume_store.add_resume(db, tmp_path, "Unused", "cv.md", b"body", token="aaaaaa")
    canonical = _install(tmp_path, lenses={"one": None})
    cfg = config.load_config(canonical)
    ok, message = resume_store.delete_resume(db, tmp_path, entry.stored_name, cfg.searches)
    assert ok is True and message == "Removed."
    assert not (resume_store.store_dir(tmp_path) / entry.stored_name).exists()
    assert db.execute("SELECT COUNT(*) FROM resumes").fetchone()[0] == 0


def test_a_file_that_cannot_be_unlinked_is_clutter_not_a_failure(db, tmp_path):
    """The row goes first, which picks the safer orphan — a leftover file lists as unnamed,
    where a leftover row would point at nothing."""
    entry, _ = resume_store.add_resume(db, tmp_path, "Unused", "cv.md", b"body", token="aaaaaa")
    path = resume_store.store_dir(tmp_path) / entry.stored_name
    path.unlink()
    path.mkdir()                       # a directory where the file was: unlink() raises
    (path / "occupied").write_text("in the way", encoding="utf-8")
    canonical = _install(tmp_path, lenses={"one": None})
    ok, message = resume_store.delete_resume(db, tmp_path, entry.stored_name,
                                             config.load_config(canonical).searches)
    assert ok is True and "harmless" in message
    assert db.execute("SELECT COUNT(*) FROM resumes").fetchone()[0] == 0


def test_renaming_touches_no_file_and_no_path(db, tmp_path):
    entry, _ = resume_store.add_resume(db, tmp_path, "Old name", "cv.md", b"body")
    before = (resume_store.store_dir(tmp_path) / entry.stored_name).read_bytes()
    assert resume_store.rename_resume(db, entry.stored_name, "Platform engineering (2027)") is None
    assert resume_store.get_entry(db, tmp_path,
                                  entry.stored_name).display_name == "Platform engineering (2027)"
    assert (resume_store.store_dir(tmp_path) / entry.stored_name).read_bytes() == before


def test_renaming_something_that_is_not_in_the_library_says_so(db, tmp_path):
    assert "isn't in the library" in resume_store.rename_resume(db, "nope.md", "x")


# ── Adopting a path a search already uses: the claim, checked ─────────────────────────────

def test_a_byte_identical_copy_of_a_pdf_extracts_to_identical_text(tmp_path):
    """The premise everything below rests on. Stated as its own test because if it ever stops
    being true the guard in `adopt_path` is the only thing standing between a resume import and
    a four-figure re-score."""
    pytest.importorskip("pypdf")
    from resume import extract_resume_text
    copy = tmp_path / "copy.pdf"
    shutil.copyfile(_FIXTURE_PDF, copy)
    assert extract_resume_text(copy) == extract_resume_text(_FIXTURE_PDF)


def test_adopting_a_path_two_searches_share_repoints_both_and_invalidates_nothing(db, tmp_path):
    """The whole point of the operation. Through the REAL loader: every affected search's
    scoring hash is byte-identical afterwards, and the only thing that moved in the config is
    the path."""
    pytest.importorskip("pypdf")
    original = tmp_path / "cv.pdf"
    shutil.copyfile(_FIXTURE_PDF, original)
    canonical = _install(tmp_path, lenses={"one": "../cv.pdf", "two": "../cv.pdf"})
    before = config.load_config(canonical)
    hashes = {s.id: scoring_hash_for_config(s.config) for s in before.searches}
    snap_before = config.effective_snapshot(before)

    entry, message, ok = resume_store.adopt_path(db, before, original, "Platform engineering",
                                                 token="8f3a2c")
    assert ok and entry is not None, message
    assert "re-pointed" in message and "stays current" in message

    after = config.load_config(canonical)
    assert {s.id: scoring_hash_for_config(s.config) for s in after.searches} == hashes
    moved = {k for k in set(snap_before) | set(config.effective_snapshot(after))
             if snap_before.get(k) != config.effective_snapshot(after).get(k)}
    assert moved == {"one.viability.resume_file", "two.viability.resume_file"}
    for sid in ("one", "two"):
        body = tomllib.loads((tmp_path / "searches" / f"{sid}.toml").read_text())
        assert body["viability"]["resume_file"] == "resumes/platform-engineering-8f3a2c.pdf"


def test_adopting_also_catches_a_search_holding_its_own_copy_of_the_same_bytes(db, tmp_path):
    """Two lenses often carry duplicate copies (`../cv.pdf` and `searches/cv.pdf`). Adopting one
    and leaving the other pointing at a duplicate is half a migration — and it is provably safe
    to do both, since identical bytes extract to identical text."""
    original = tmp_path / "cv.md"
    original.write_text("# Derek\n\nPlatform work.\n", encoding="utf-8")
    canonical = _install(tmp_path, lenses={"one": "../cv.md", "two": "own-copy.md"})
    shutil.copyfile(original, tmp_path / "searches" / "own-copy.md")
    cfg = config.load_config(canonical)
    hashes = {s.id: scoring_hash_for_config(s.config) for s in cfg.searches}

    entry, message, ok = resume_store.adopt_path(db, cfg, original, "Shared", token="aaaaaa")
    assert ok, message
    assert "'Search one'" in message and "'Search two'" in message
    after = config.load_config(canonical)
    assert {s.id: scoring_hash_for_config(s.config) for s in after.searches} == hashes


def test_adopting_a_path_nobody_uses_imports_it_and_says_nothing_was_repointed(db, tmp_path):
    original = tmp_path / "cv.md"
    original.write_text("# Derek\n", encoding="utf-8")
    canonical = _install(tmp_path, lenses={"one": None})
    cfg = config.load_config(canonical)
    before = (tmp_path / "searches" / "one.toml").read_bytes()
    entry, message, ok = resume_store.adopt_path(db, cfg, original, "Spare", token="aaaaaa")
    assert ok and "nothing was re-pointed" in message
    assert (tmp_path / "searches" / "one.toml").read_bytes() == before


def test_a_repoint_that_would_move_the_scoring_hash_is_refused_and_writes_nothing(
        db, tmp_path, monkeypatch):
    """The guard, exercised by making the stored copy extract differently from the original.

    A changed file extension is the real-world cause, but the guard is deliberately written
    against the SYMPTOM rather than the cause: the question it asks is "did the scoring input
    move?", which stays correct whatever made it move. Simulated here by patching the loader's
    own extractor, since a byte-identical copy with the same extension cannot drift on its own.
    """
    import config as config_mod
    real = config_mod.extract_resume_text
    store = resume_store.store_dir(tmp_path)

    def _drifting(path):
        text = real(path)
        return text + "\n\nAN EXTRA LINE" if str(store) in str(path) else text

    original = tmp_path / "cv.md"
    original.write_text("# Derek\n\nPlatform work.\n", encoding="utf-8")
    canonical = _install(tmp_path, lenses={"one": "../cv.md"})
    cfg = config.load_config(canonical)
    before = (tmp_path / "searches" / "one.toml").read_bytes()

    monkeypatch.setattr(config_mod, "extract_resume_text", _drifting)
    entry, message, ok = resume_store.adopt_path(db, cfg, original, "Drifty", token="aaaaaa")

    assert "REFUSED" in message and "re-score every job" in message and "one" in message
    assert (tmp_path / "searches" / "one.toml").read_bytes() == before
    # The import itself stands — the bytes are in the library and the config is untouched,
    # which is the honest half-outcome rather than a rollback of something that worked.
    assert entry is not None and resume_store.get_entry(db, tmp_path, entry.stored_name)


def test_adopting_something_already_in_the_library_is_refused(db, tmp_path):
    entry, _ = resume_store.add_resume(db, tmp_path, "Already", "cv.md", b"body", token="aaaaaa")
    canonical = _install(tmp_path, lenses={"one": None})
    cfg = config.load_config(canonical)
    stored = resume_store.store_dir(tmp_path) / entry.stored_name
    _e, message, ok = resume_store.adopt_path(db, cfg, stored, "Again")
    assert ok is False and "already in the library" in message


def test_adopting_a_file_that_is_not_there_says_so(db, tmp_path):
    canonical = _install(tmp_path, lenses={"one": None})
    cfg = config.load_config(canonical)
    _e, message, ok = resume_store.adopt_path(db, cfg, tmp_path / "nope.pdf", "Ghost")
    assert ok is False and "isn't there" in message


# ── What the loader does with a stored resume ─────────────────────────────────────────────

def test_a_search_pointed_at_a_stored_resume_loads_and_folds_the_text_in(db, tmp_path):
    resume_store.add_resume(db, tmp_path, "Platform engineering", "cv.md",
                            b"# Derek\n\nTwenty years of platform work.\n", token="aaaaaa")
    canonical = _install(tmp_path, lenses={"one": "resumes/platform-engineering-aaaaaa.md"})
    cfg = config.load_config(canonical)
    search = cfg.get_search("one")
    assert "Twenty years of platform work." in search.config["viability"]["prompt"]
    # ...and `own` still holds the prompt the user wrote, not the composed one. The settings
    # page renders `own`, and this is the trap `_apply_resume` copies its sub-dict to avoid.
    assert search.own["viability"]["prompt"] == _PROMPT


def test_pointing_a_search_at_a_different_resume_does_move_the_hash(db, tmp_path):
    """The complement of the adopt guarantee, and the reason the re-score dialog exists: a
    genuinely different resume is a genuinely different scoring input."""
    resume_store.add_resume(db, tmp_path, "First", "cv.md", b"# Derek\n\nOne.\n", token="aaaaaa")
    resume_store.add_resume(db, tmp_path, "Second", "cv.md", b"# Derek\n\nTwo.\n", token="bbbbbb")
    canonical = _install(tmp_path, lenses={"one": "resumes/first-aaaaaa.md"})
    first = scoring_hash_for_config(config.load_config(canonical).get_search("one").config)
    (tmp_path / "searches" / "one.toml").write_text(
        f'[viability]\nprompt = "{_PROMPT}"\nresume_file = "resumes/second-bbbbbb.md"\n',
        encoding="utf-8")
    second = scoring_hash_for_config(config.load_config(canonical).get_search("one").config)
    assert first != second


# ── The CLI's path resolution ─────────────────────────────────────────────────────────────
# Its own section because the wrapper does something the other wrappers don't have to care
# about: it `cd`s to the repo root, and this is the one tool that takes a FILE argument.

def test_a_relative_file_is_anchored_to_where_you_typed_it(tmp_path, monkeypatch):
    """`tools/resumes.sh` cds to the repo root, so without this a relative path is silently
    re-resolved there — reported as "claims the file isn't there" for a file plainly in front
    of you. The wrapper hands the original directory through in JOBSEARCH_CWD."""
    import resumes
    canonical = _install(tmp_path, lenses={"one": None})
    cfg = config.load_config(canonical)
    elsewhere = tmp_path / "desktop"
    elsewhere.mkdir()
    (elsewhere / "cv.md").write_text("body", encoding="utf-8")
    monkeypatch.setenv("JOBSEARCH_CWD", str(elsewhere))
    monkeypatch.chdir(tmp_path)          # what the wrapper's `cd` leaves behind
    assert resumes._resolve_file(cfg, "cv.md") == elsewhere / "cv.md"


def test_the_repo_root_still_works_as_a_fallback(tmp_path, monkeypatch):
    """Anchoring to the caller's directory must not BREAK the habit of running it from the
    repo root with a repo-relative path — so the cwd is tried too, second."""
    import resumes
    canonical = _install(tmp_path, lenses={"one": None})
    cfg = config.load_config(canonical)
    (tmp_path / "cv.md").write_text("body", encoding="utf-8")
    monkeypatch.setenv("JOBSEARCH_CWD", str(tmp_path / "nowhere"))
    monkeypatch.chdir(tmp_path)
    assert resumes._resolve_file(cfg, "cv.md") == Path("cv.md")


def test_a_missing_file_is_answered_with_the_paths_the_config_already_names(tmp_path,
                                                                            monkeypatch, capsys):
    """The common failure is typing the name as the LENS FILE spells it, which is relative to
    that file's own directory and so means nothing from a shell. "Not found" is true and
    useless; the paths that do work are the answer."""
    import resumes
    searches = tmp_path / "searches"
    canonical = _install(tmp_path, lenses={"one": "cv.md"})
    searches.joinpath("cv.md").write_text("body", encoding="utf-8")
    cfg = config.load_config(canonical)
    monkeypatch.setenv("JOBSEARCH_CWD", str(tmp_path))
    monkeypatch.chdir(tmp_path)          # so neither candidate can land on a repo-root file
    assert resumes._resolve_file(cfg, "cv.md") is None
    err = capsys.readouterr().err
    assert str(searches / "cv.md") in err
    assert "--adopt" in err


def test_adopt_with_no_file_takes_the_one_the_searches_name(tmp_path):
    """The whole migration as one command, because the config already answers "which file?".
    Its paths are relative to each lens file, which is exactly why asking the user to retype
    one is asking them to get it wrong."""
    canonical = _install(tmp_path, lenses={"one": "cv.md", "two": "cv.md"})
    (tmp_path / "searches" / "cv.md").write_text("body", encoding="utf-8")
    cfg = config.load_config(canonical)
    import resumes
    [only] = resumes._declared_resume_paths(cfg)
    assert only.resolve() == (tmp_path / "searches" / "cv.md").resolve()


def test_adopt_with_no_file_refuses_when_the_searches_disagree(tmp_path, capsys):
    """Two different resumes is a real arrangement (one search per discipline), and guessing
    between them would re-point a search at the wrong person's history."""
    canonical = _install(tmp_path, lenses={"one": "a.md", "two": "b.md"})
    for name in ("a.md", "b.md"):
        (tmp_path / "searches" / name).write_text(name, encoding="utf-8")
    cfg = config.load_config(canonical)
    import resumes
    assert len(resumes._declared_resume_paths(cfg)) == 2
    args = argparse.Namespace(file=None, adopt=True, name="x", remove_original=False)
    assert resumes.cmd_import(cfg, None, args) == 1
    assert "can't choose" in capsys.readouterr().err


# ── The file that was adopted ─────────────────────────────────────────────────────────────

def test_the_original_is_kept_by_default_and_the_message_says_so(db, tmp_path):
    """Opt-in, because the leftover is not obviously junk: it is very often the copy someone
    actually edits and exports from, and the store holds a SNAPSHOT rather than a link. Silent
    deletion here would be the most destructive thing in the module."""
    original = tmp_path / "cv.md"
    original.write_text("body", encoding="utf-8")
    cfg = config.load_config(_install(tmp_path, lenses={"one": "../cv.md"}))
    _e, message, ok = resume_store.adopt_path(db, cfg, original, "Shared", token="aaaaaa")
    assert ok and original.exists()
    assert "read by no search" in message and "--remove-original" in message


def test_remove_original_deletes_it_once_nothing_points_at_it(db, tmp_path):
    original = tmp_path / "cv.md"
    original.write_text("body", encoding="utf-8")
    cfg = config.load_config(_install(tmp_path, lenses={"one": "../cv.md", "two": "../cv.md"}))
    _e, message, ok = resume_store.adopt_path(db, cfg, original, "Shared", token="aaaaaa",
                                              remove_original=True)
    assert ok and not original.exists()
    assert "Deleted the original" in message
    # The imported copy is of course still there — that is the file the searches now read.
    assert (resume_store.store_dir(tmp_path) / "shared-aaaaaa.md").is_file()
    for sid in ("one", "two"):
        body = (tmp_path / "searches" / f"{sid}.toml").read_text()
        assert 'resume_file = "resumes/shared-aaaaaa.md"' in body


def test_the_original_is_never_deleted_when_the_repoint_did_not_happen(db, tmp_path):
    """`--remove-original` is conditioned on the WRITTEN config, not on the request: with
    nothing re-pointed, that file is still the one every search reads."""
    original = tmp_path / "cv.md"
    original.write_text("body", encoding="utf-8")
    cfg = config.load_config(_install(tmp_path, lenses={"one": None}))
    _e, message, ok = resume_store.adopt_path(db, cfg, original, "Spare", token="aaaaaa",
                                              remove_original=True)
    assert ok and original.exists()          # no search pointed at it, so nothing was re-pointed
    assert "Deleted the original" not in message


def test_remove_original_without_adopt_is_refused(tmp_path, capsys):
    """Without --adopt nothing is re-pointed, so "the original" is still live."""
    import resumes
    cfg = config.load_config(_install(tmp_path, lenses={"one": None}))
    args = argparse.Namespace(file="cv.md", adopt=False, name="x", remove_original=True)
    assert resumes.cmd_import(cfg, None, args) == 1
    assert "only makes sense with --adopt" in capsys.readouterr().err


def test_listing_does_not_create_the_table(tmp_path):
    """`CREATE TABLE IF NOT EXISTS` is a WRITE, and `list` takes no writer lock — so on a
    database an hourly cron ingest is holding, a read command would contend for one. `library`
    tolerates a missing table by design (it has to, for a database that predates the feature),
    so there is nothing to gain by creating it here."""
    import types

    import resumes
    db_file = tmp_path / "jobs.db"
    sqlite3.connect(db_file).close()
    cfg = types.SimpleNamespace(db_path=str(db_file))
    for writing, expected in ((False, None), (True, (1,))):
        conn = resumes._open(cfg, writing=writing)
        try:
            found = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='resumes'").fetchone()
            assert (tuple(found) if found else None) == expected
        finally:
            conn.close()

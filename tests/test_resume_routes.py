"""The resume picker and the library card: the routes behind them, and the three claims the
page makes that nothing else would notice breaking.

Route coverage is smoke-level per CLAUDE.md, with two deliberate markup assertions in the
spirit of the handler-integrity exception — they assert nothing about presentation, only that a
value reaches the browser at all:

* the option VALUE is the lens-relative path (it shipped as `value=""` once, because Jinja
  resolves `e.values[lens]` to Python's `dict.values` METHOD before the key — so every picker
  rendered correct-looking labels that selected nothing);
* a declared path the library doesn't hold still renders, selected (dropping it would silently
  re-point the search on the next save — the bug the read-only feeds table was fixed not to
  have).

Everything else here is the same refusal set `test_resume_store.py` pins at the store level,
checked once through the route so the two cannot drift.
"""
import os
import re
import sqlite3
from pathlib import Path

import pytest

import app
import config
import resume_store


_SYSTEM = '[basics]\napi_token = "apify_api_NOT-A-REAL-TOKEN"\nusername = "someone"\n'
_PROMPT = "Twenty years of platform engineering; after staff+ IC roles, not management."


@pytest.fixture
def client():
    app.app.config.update(TESTING=True)
    return app.app.test_client()


@pytest.fixture
def install(tmp_path, monkeypatch):
    """Two searches, neither naming a resume. Returns (canonical, config_dir)."""
    searches = tmp_path / "searches"
    searches.mkdir(exist_ok=True)
    manifest = ""
    for sid, name in (("one", "First"), ("two", "Second")):
        (searches / f"{sid}.toml").write_text(
            f'[viability]\nenabled = true\nprompt = "{_PROMPT}"\n', encoding="utf-8")
        manifest += (f'\n[[searches]]\nsearch_id = "{sid}"\nsearch_name = "{name}"\n'
                     f'search_config_file = "searches/{sid}.toml"\n')
    canonical = tmp_path / "config.toml"
    canonical.write_text(_SYSTEM + manifest, encoding="utf-8")
    monkeypatch.setattr(app, "_config_path", canonical)
    monkeypatch.setattr(app, "_active_config", config.load_config(canonical))
    monkeypatch.setattr(app, "_active_mtime", 0.0)
    yield canonical, tmp_path
    # The library index lives in the shared throwaway DB, not in tmp_path.
    con = sqlite3.connect(os.environ["JOBSEARCH_DB"], timeout=5)
    con.execute("DELETE FROM resumes")
    con.commit()
    con.close()


def _upload(client, name="Platform engineering (2026)", filename="cv.md", data=b"A resume."):
    import io
    return client.post("/settings/resume", data={
        "display_name": name, "file": (io.BytesIO(data), filename)},
        content_type="multipart/form-data")


# ── Upload ────────────────────────────────────────────────────────────────────────────────

def test_an_uploaded_resume_lands_and_comes_back_in_the_library(client, install):
    _canonical, config_dir = install
    r = _upload(client)
    assert r.status_code == 201
    [entry] = r.get_json()["resumes"]
    assert entry["display_name"] == "Platform engineering (2026)"
    assert entry["chars"] == len("A resume.")
    assert (resume_store.store_dir(config_dir) / entry["stored_name"]).is_file()


def test_the_route_refuses_what_the_scorer_could_not_read_and_stores_nothing(client, install):
    """The point of validating at upload: `resume.py`'s own refusal arrives here, now, rather
    than as a ConfigError that stops the 1am cron the first time a search points at it."""
    _canonical, config_dir = install
    r = _upload(client, filename="scan.pdf", data=b"not a pdf at all")
    assert r.status_code == 400
    assert "pdf" in r.get_json()["message"].lower()
    assert not list(resume_store.store_dir(config_dir).glob("*")) or \
        not list(resume_store.store_dir(config_dir).iterdir())


def test_a_resume_with_no_name_is_refused(client, install):
    assert _upload(client, name="  ").status_code == 400


# ── What the picker renders ───────────────────────────────────────────────────────────────

def test_each_lens_picker_offers_the_path_relative_to_its_own_file(client, install):
    """Not `resumes/<name>` built in the template: `_apply_resume` resolves `resume_file`
    against the directory of the file that DECLARED it, so the server computes one value per
    lens. It shipped empty once (Jinja's attribute-before-key resolution on `.values`), which
    renders as a pull-down of correct labels that all select nothing."""
    stored = _upload(client).get_json()["resumes"][0]["stored_name"]
    page = client.get("/settings").get_data(as_text=True)
    pickers = re.findall(r"<select[^>]*data-resume-picker.*?</select>", page, re.S)
    assert len(pickers) == 3                      # two lenses + the create tab's draft
    for markup in pickers:
        assert f'value="resumes/{stored}"' in markup


def test_a_declared_path_the_library_does_not_hold_still_renders_selected(client, install,
                                                                          tmp_path):
    """A hand-written path stays legal for ever — the pull-down is an affordance, not a
    constraint — so the page must show what the FILE says even when it knows nothing about it.
    This is every existing install's state before anything is imported."""
    (tmp_path / "cv.md").write_text("body", encoding="utf-8")
    lens = tmp_path / "searches" / "one.toml"
    lens.write_text(lens.read_text() + 'resume_file = "../cv.md"\n', encoding="utf-8")
    app._active_config = config.load_config(tmp_path / "config.toml")
    page = client.get("/settings").get_data(as_text=True)
    assert '<option value="../cv.md" selected>../cv.md</option>' in page
    # …and the page offers the migration, since the command is the one thing not guessable.
    assert "resumes.sh import" in page


# ── Rename ────────────────────────────────────────────────────────────────────────────────

def test_renaming_changes_the_name_and_nothing_else(client, install):
    _canonical, config_dir = install
    stored = _upload(client).get_json()["resumes"][0]["stored_name"]
    before = (resume_store.store_dir(config_dir) / stored).read_bytes()
    r = client.post("/settings/resume/rename",
                    json={"stored_name": stored, "display_name": "Linux / sysadmin (2027)"})
    assert r.status_code == 200
    assert r.get_json()["resumes"][0]["display_name"] == "Linux / sysadmin (2027)"
    assert (resume_store.store_dir(config_dir) / stored).read_bytes() == before


def test_renaming_something_absent_is_refused(client, install):
    assert client.post("/settings/resume/rename",
                       json={"stored_name": "ghost.md", "display_name": "x"}).status_code == 400


# ── Delete ────────────────────────────────────────────────────────────────────────────────

def test_deleting_a_resume_in_use_is_refused_by_name_and_keeps_the_file(client, install,
                                                                        tmp_path):
    """A hard guard: `config.py` turns a missing resume into a ConfigError, so this would stop
    ingest and re-scoring at the next cron run while the web app carried on serving the
    last-good config — nothing visible would change."""
    _canonical, config_dir = install
    stored = _upload(client).get_json()["resumes"][0]["stored_name"]
    for sid in ("one", "two"):
        lens = tmp_path / "searches" / f"{sid}.toml"
        lens.write_text(lens.read_text() + f'resume_file = "resumes/{stored}"\n',
                        encoding="utf-8")
    app._active_config = config.load_config(tmp_path / "config.toml")
    r = client.post("/settings/resume/delete", json={"stored_name": stored})
    assert r.status_code == 409
    assert "First" in r.get_json()["message"] and "Second" in r.get_json()["message"]
    assert (resume_store.store_dir(config_dir) / stored).is_file()


def test_deleting_an_unused_resume_removes_the_row_and_the_file(client, install):
    _canonical, config_dir = install
    stored = _upload(client).get_json()["resumes"][0]["stored_name"]
    r = client.post("/settings/resume/delete", json={"stored_name": stored})
    assert r.status_code == 200
    assert r.get_json()["resumes"] == []
    assert not (resume_store.store_dir(config_dir) / stored).exists()


# ── Download ──────────────────────────────────────────────────────────────────────────────

def test_a_stored_resume_can_be_downloaded(client, install):
    stored = _upload(client, data=b"the real bytes").get_json()["resumes"][0]["stored_name"]
    r = client.get(f"/settings/resume/{stored}")
    assert r.status_code == 200 and r.data == b"the real bytes"


def test_a_resume_downloads_when_the_config_path_is_relative(client, install, monkeypatch):
    """How the app really runs: in the repo, with a bare "config.toml". Every other test here has
    an absolute one, which is how a 500 on every real download went unnoticed."""
    canonical, config_dir = install
    stored = _upload(client, data=b"the real bytes").get_json()["resumes"][0]["stored_name"]
    monkeypatch.chdir(config_dir)
    monkeypatch.setattr(app, "_config_path", Path(canonical.name))
    monkeypatch.setattr(app, "_active_config", config.load_config(canonical.name))
    assert not app.current_config().aliases_path.is_absolute()
    r = client.get(f"/settings/resume/{stored}")
    assert r.status_code == 200 and r.data == b"the real bytes"


@pytest.mark.parametrize("attempt", ["..%2fconfig.toml", "nope.md"])
def test_the_download_route_serves_only_what_is_in_the_store(client, install, attempt):
    """`basename` is the guard, the same one `download_attachment` uses — the store directory
    sits next to the lens files and the config itself."""
    assert client.get(f"/settings/resume/{attempt}").status_code == 404


# ── The catalog ───────────────────────────────────────────────────────────────────────────

def test_the_resume_kind_coerces_to_a_plain_path():
    """`resume` is a path all the way down — which is the reason it is a KIND and not a widget
    bolted onto `path`. `coerce_field`'s text/path tail already does the right thing, and this
    pins that it stays that way."""
    import settings_schema
    import settings_write
    field = settings_schema.field_for("viability.resume_file")
    assert field.kind == "resume"
    assert settings_write.coerce_field(field, "resumes/cv-8f3a2c.pdf") == \
        ("resumes/cv-8f3a2c.pdf", None)

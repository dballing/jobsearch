"""The read-only settings page: the field catalog, secret handling, and the loader fields
that back it.

Four things are pinned here, each for a different reason:

  * **The catalog matches the shipped examples.** A setting nobody catalogued is invisible in
    the GUI — and silently so, which is the worst failure mode for a page whose whole purpose
    is "show me what's configured". Drift-locked in both directions, mirroring the
    ``APPLICABLE_FIELDS`` / ``base.html`` precedent.
  * **Credentials never reach the page.** The initial render carries only the masked form,
    including inside the raw-TOML view; the plaintext exists solely behind the reveal
    endpoint, whose allowlist is the catalog itself.
  * **The loader's ``own`` / ``raw_canonical`` say what the FILE says.** Rendering
    ``Search.config`` instead would show inherited globals as if the lens declared them, and
    would show a viability prompt with the whole resume folded in — text that appears in no
    file the user can edit.
  * **The route survives the configs people actually have**, including the near-empty one a
    first-time user starts with and a half-saved one mid-edit.

Everything runs against throwaway configs on ``tmp_path``; the real ``config.toml`` is never
read.
"""
import re
from pathlib import Path

import pytest

from fixtures.tomlpath import toml_path

import ai_config
import settings_schema as ss
from config import (EXTRACTABLE_FIELDS, load_config, load_lens_defaults,
                    load_shipped_defaults)

import app

_ROOT = Path(__file__).resolve().parent.parent

# Fabricated, never-valid credentials. Shaped like the real thing so the vendor-prefix branch
# of mask_secret is exercised, but they are not keys and never were.
FAKE_APIFY = "apify_api_0000000000000000DEADBEEF"
FAKE_ANTHROPIC = "sk-ant-api03-0000000000000000CAFE"


# ── helpers ───────────────────────────────────────────────────────────────────

def _arm(monkeypatch, path):
    """Point app's config globals at `path` and return the loaded AppConfig.

    Mirrors tests/test_config_reload.py:_arm — _reload_if_stale reassigns these directly, so
    monkeypatch is what restores the process's real startup config on teardown."""
    cfg = load_config(path)
    monkeypatch.setattr(app, "_config_path", path)
    monkeypatch.setattr(app, "_active_config", cfg)
    monkeypatch.setattr(app, "_active_mtime",
                        max(p.stat().st_mtime for p in cfg.source_files))
    return cfg


def _path_b(tmp_path, *, secrets=True) -> Path:
    """A two-file Path B config: canonical globals + one lens file."""
    canonical = tmp_path / "config.toml"
    canonical.write_text(
        "[basics]\n"
        + (f'api_token = "{FAKE_APIFY}"\n' if secrets else "")
        + f'db_path = {toml_path(tmp_path / "jobs.db")}\nuploads_dir = {toml_path(tmp_path / "up")}\n'
          "auto_ghost_days = 42\n\n"
          "[ai]\n"
        + (f'api_key = "{FAKE_ANTHROPIC}"  # inline comment\n' if secrets else "")
        + 'model = "claude-haiku-5-5"\n\n'
          "[company_aliases]\n"
          '"Globex Corp" = "Globex"\n\n'
          "[[searches]]\n"
          'search_id = "tpm"\nsearch_name = "TPM roles"\n'
          'search_config_file = "tpm.toml"\n',
        encoding="utf-8")
    (tmp_path / "tpm.toml").write_text(
        "[viability]\n"
        "enabled = true\n"
        'prompt = "I am a technical program manager."\n'
        'reject_companies = ["Initech", "Globex"]\n\n'
        "[labels]\n"
        'dc = "DC Metro"\n\n'
        "[[tasks]]\n"
        'name = "tpm-linkedin"\nlabel = "dc"\n',
        encoding="utf-8")
    return canonical


def _single_lens(tmp_path, *, lens: str = '[viability]\nenabled = true\n'
                                           'prompt = "I am a sysadmin."\n') -> Path:
    """A one-search install — still two files, which is the whole point of the layout: the
    single-search case is the multi-search case with one entry, not a separate shape."""
    (tmp_path / "searches").mkdir(exist_ok=True)
    (tmp_path / "searches" / "solo.toml").write_text(lens, encoding="utf-8")
    p = tmp_path / "config.toml"
    p.write_text(
        "[basics]\n"
        f'api_token = "{FAKE_APIFY}"\n'
        f'db_path = {toml_path(tmp_path / "jobs.db")}\nuploads_dir = {toml_path(tmp_path / "up")}\n\n'
        "[[searches]]\n"
        'search_id = "solo"\nsearch_name = "My job search"\n'
        'search_config_file = "searches/solo.toml"\n',
        encoding="utf-8")
    return p


# ── 1. Catalog drift lock against the shipped examples ────────────────────────

# A TOML assignment, as the examples write them — including the commented-out ones, which is
# how most optional settings are documented. The RHS must look like a TOML VALUE (quoted,
# numeric, boolean or array), which is what separates a real example line from English prose
# that happens to contain an equals sign: config.toml.example line 39 reads
# "# status=autoskipped WITHOUT an AI call", and `autoskipped` is not a TOML value.
_ASSIGNMENT_RE = re.compile(
    r"""^(?P<key>[a-z_][a-z0-9_]*)\s*=\s*(?P<val>["'\[]|true\b|false\b|-?\d)""")


def _documented_keys(path: Path) -> set[str]:
    """Leaf key names an example file demonstrates, commented-out lines included.

    LEAF names, not (stanza, key) pairs, because position in the file does not reliably give
    the stanza: `config.toml.example` deliberately parks the commented-out global defaults
    beneath a commented-out `[descriptions]` header, noting in prose that they "bind to the
    most recent real table header, which is [basics]". A test that read the stanza off the
    nearest header would call those `descriptions.*` and be wrong in exactly the way the file
    warns about. The stanza half is pinned separately, by the section and kind tests below.

    Collections are excluded, two ways, and the split matters. The OPEN-ENDED ones
    (`[labels]`, `[company_aliases]`) are skipped by stanza, because their keys are the user's
    own words — `dc`, `nc` — and can't be listed in advance. The fixed-vocabulary ones
    (`[[tasks]]`, `[[aggregators]]`, `[[searches]]`) are skipped by member NAME instead:
    skipping them by stanza too would blind this check to every line after the last such
    header, which in `config.toml.example` is the whole tail of the file — and a new setting
    appended at the end is exactly what this test is for.

    The stanza is tracked from UNCOMMENTED headers only, which is the rule TOML itself applies
    and the one the example's own note appeals to.
    """
    keys: set[str] = set()
    stanza = ""
    for line in path.read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if m := re.match(r"^\[\[?([a-z_][a-z0-9_.]*)\]?\]$", raw):   # a REAL table header
            stanza = m.group(1).split(".")[0]
            continue
        if stanza in ss.OPEN_ENDED_STANZAS:
            continue
        stripped = raw.lstrip("#").strip()
        if (m := _ASSIGNMENT_RE.match(stripped)) and m["key"] not in ss.COLLECTION_MEMBER_KEYS:
            keys.add(m["key"])
    return keys


def _catalog_leaf_names() -> set[str]:
    return {f.key for f in ss.FIELDS}


def test_every_setting_in_the_examples_is_catalogued():
    """A key shipped in an example but missing from the catalog is invisible on the settings
    page — and invisibly so. This is the direction that actually bites: someone adds a config
    key, documents it in the example, and the GUI silently never mentions it."""
    for example in ("config.toml.example", "search.toml.example"):
        missing = _documented_keys(_ROOT / example) - _catalog_leaf_names()
        assert not missing, (
            f"{example} documents settings the catalog doesn't know: {sorted(missing)} — "
            "add them to settings_schema.FIELDS")


def test_every_catalogued_setting_is_documented_somewhere():
    """The reverse: a catalogued key nothing documents is either a typo or a setting that no
    longer exists, and either way the page would render a field that does nothing.

    Accepts `config.toml.DEFAULT` and `docs/configuration.md` as well as the examples.
    The DEFAULT file is now the primary documentation for every global setting — the
    example was trimmed to the keys you must supply once that file started shipping, so
    looking only at the examples would call most of the catalog undocumented. And two real
    keys are in neither: the per-feature `[viability].api_key` / `[descriptions].api_key`
    overrides live in the reference's key tables, omitted from the example on purpose as
    noise for the one reader in a hundred who needs a second Anthropic key."""
    documented = (_documented_keys(_ROOT / "config.toml.example")
                  | _documented_keys(_ROOT / "search.toml.example")
                  | _keys_mentioned(_ROOT / "config.toml.DEFAULT"))
    reference = (_ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    documented |= set(re.findall(r"`([a-z_][a-z0-9_]*)`", reference))
    invented = _catalog_leaf_names() - documented
    assert not invented, (
        f"catalogued but documented nowhere: {sorted(invented)} — either it's a typo, or "
        "config.toml.example and docs/configuration.md need it")


def test_every_field_lands_in_exactly_one_section():
    """A field in no section never renders; a field in two renders twice. Both are silent."""
    placed = [f.dotted for sec in ss.SECTIONS for f in sec.fields()]
    assert sorted(placed) == sorted(set(placed)), "a field is in two sections"
    assert set(placed) == {f.dotted for f in ss.FIELDS}, "a field is in no section"


def test_every_field_declares_a_known_kind_and_scope():
    for f in ss.FIELDS:
        assert f.kind in ss.KINDS, f"{f.dotted}: unknown kind {f.kind!r}"
        assert f.scope in (ss.GLOBAL, ss.LENS), f"{f.dotted}: unknown scope {f.scope!r}"
        assert f.help and f.label, f"{f.dotted}: needs a label and help text"
        if f.kind == "choice":
            assert f.choices, f"{f.dotted}: a choice field needs choices"


def test_doc_anchors_resolve_to_real_headings():
    """A `docs` link per field is only useful if it lands somewhere. Slugify the reference's
    headings the way GitHub does and check each anchor exists."""
    doc = (_ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    slugs = set()
    for line in doc.splitlines():
        if line.startswith("#"):
            title = line.lstrip("#").strip()
            slugs.add(re.sub(r"[^\w\s-]", "", title).strip().lower().replace(" ", "-"))
    for f in ss.FIELDS:
        if f.doc_anchor:
            assert f.doc_anchor in slugs, f"{f.dotted}: no heading #{f.doc_anchor}"


def test_every_extractable_field_has_a_friendly_label():
    """The aggregator patterns render under these labels, so a new extractable field must
    bring one. settings_schema deliberately restates the names instead of importing the
    loader (see its docstring), which is exactly the kind of copy that rots silently: the
    page would fall back to printing `work_arrangement_actual` at a reader who has never
    seen a database column."""
    assert set(ss.EXTRACT_FIELD_LABELS) == set(EXTRACTABLE_FIELDS)


def test_collection_member_keys_cover_every_extractable_field():
    """The other copy of the same names. Miss one here and the drift lock above reads an
    extract pattern's field as an uncatalogued setting."""
    assert EXTRACTABLE_FIELDS <= ss.COLLECTION_MEMBER_KEYS


def test_no_field_declares_a_default_in_the_catalog():
    """One home per value, now at BOTH tiers. A global default belongs in
    config.toml.DEFAULT and a per-search one in search.toml.DEFAULT, which the loader reads;
    a `default=` here would be a second opinion that only the settings page consults, so the
    page could say 180 while ingest used 90 and nothing would notice. The attribute is gone
    from the dataclass, so this asserts against the class rather than the instances — a
    re-added field would otherwise pass silently until someone used it."""
    assert not hasattr(ss.Field, "default"), (
        "Field grew a `default` again — the value belongs in config.toml.DEFAULT (global) "
        "or search.toml.DEFAULT (per-search)")
    assert "default" not in ss.Field.__dataclass_fields__


def test_every_shipped_default_is_a_catalogued_global_key():
    """A typo in config.toml.DEFAULT would otherwise be a key the loader faithfully overlays
    and nothing ever reads."""
    shipped = load_shipped_defaults(_ROOT)
    catalogued = {f.dotted for f in ss.FIELDS if f.scope == ss.GLOBAL}
    present = {f"{stanza}.{key}" for stanza, body in shipped.items() for key in body}
    assert present <= catalogued, f"not in the catalog: {sorted(present - catalogued)}"


def _keys_mentioned(path: Path) -> set[str]:
    """Leaf key names a file assigns, commented-out lines included.

    Deliberately NOT `_documented_keys`: that one drops anything in COLLECTION_MEMBER_KEYS,
    which is right for the examples (where `reset_on_change` and `fuzzy_dedup` also appear
    as per-task keys under `[[tasks]]`) and wrong here — config.toml.DEFAULT holds no
    collections at all, so those two are unambiguously the global settings, and filtering
    them would quietly exempt them from the check.
    """
    keys = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip().lstrip("#").strip()
        if m := _ASSIGNMENT_RE.match(stripped):
            keys.add(m["key"])
    return keys


def test_every_global_key_appears_in_the_shipped_file():
    """Live if it has a default, commented out if it hasn't — either way the file answers
    "what can I configure?", and a new key can't quietly skip it."""
    documented = _keys_mentioned(_ROOT / "config.toml.DEFAULT")
    missing = {f.key for f in ss.FIELDS if f.scope == ss.GLOBAL} - documented
    assert not missing, (f"config.toml.DEFAULT never mentions {sorted(missing)} — add the "
                         f"value, or a commented-out line saying what unset means")


def test_every_shipped_lens_default_is_a_catalogued_lens_key():
    """The per-search half of the same check. A typo in search.toml.DEFAULT would be a key
    the loader faithfully overlays onto every search and nothing ever reads."""
    shipped = load_lens_defaults(_ROOT)
    catalogued = {f.dotted for f in ss.FIELDS if f.scope == ss.LENS}
    present = {f"{stanza}.{key}" for stanza, body in shipped.items() for key in body}
    assert present <= catalogued, f"not in the catalog: {sorted(present - catalogued)}"


def test_every_lens_key_appears_in_the_shipped_lens_file():
    """Live if it has a default, commented out if it hasn't — so the file answers "what can a
    search configure?" and a new per-search key can't quietly skip it."""
    documented = _keys_mentioned(_ROOT / "search.toml.DEFAULT")
    missing = {f.key for f in ss.FIELDS if f.scope == ss.LENS} - documented
    assert not missing, (f"search.toml.DEFAULT never mentions {sorted(missing)} — add the "
                         f"value, or a commented-out line saying what unset means")


def test_the_shipped_lens_file_declares_no_collections():
    """`[[tasks]]` and `[labels]` must never acquire shipped entries. The overlay is key-wise,
    so a shipped list entry could not be DELETED by a search file — "I removed that feed" and
    "I didn't mention it" would be the same file, which is the aggregator lesson. The loader
    refuses it too; this says so at the level of the file, where someone would add one."""
    shipped = load_lens_defaults(_ROOT)
    assert set(shipped) == {"viability"}, (
        f"search.toml.DEFAULT declares {sorted(set(shipped) - {'viability'})} — it holds "
        f"[viability] only")


def test_the_shipped_lens_default_agrees_with_the_in_code_hash_fallback():
    """The one that would have been expensive to get wrong.

    `location_use_description` is folded into `prompt_hash`, and until now its default lived
    only as `vcfg.get("location_use_description", True)` inside viability.py. Moving the value
    into search.toml.DEFAULT means every search now has the key PRESENT where before it was
    absent — so if the file and that literal ever disagreed, the mere act of shipping the file
    would restamp every stored score in every search as stale and bill a full re-score. This
    asserts the two resolve to the same hash rather than comparing them by eye.
    """
    import viability
    shipped = load_lens_defaults(_ROOT)["viability"]["location_use_description"]
    absent = {"viability": {"prompt": "about me", "location_prompt": "near here"}}
    present = {"viability": {**absent["viability"], "location_use_description": shipped}}
    assert viability.scoring_hash_for_config(absent) is not None
    assert (viability.scoring_hash_for_config(absent)
            == viability.scoring_hash_for_config(present))


def test_the_other_shipped_lens_defaults_match_their_in_code_fallbacks():
    """The same deliberate-second-copy problem as DEFAULT_MODEL, one tier down.

    These three are read as `.get(key, <literal>)` in rescore_viability/app/compare_scoring.
    Those fallbacks are now unreachable in production (the loader raises if the shipped file
    is missing), exactly like the signature defaults below — but they are still a second
    answer, and this is what stops the two drifting apart unnoticed.
    """
    v = load_lens_defaults(_ROOT)["viability"]
    assert v["enabled"] is False              # rescore_viability.py / app.py / compare_scoring
    assert v["auto_skip"] is False            # rescore_viability.py
    assert v["auto_skip_confidence"] == "low"  # rescore_viability.py


def test_the_function_signature_defaults_match_the_shipped_file():
    """The one deliberate second copy, held honest.

    DEFAULT_MODEL/DEFAULT_EFFORT/_TITLE_WORD_GATE are Python signature defaults — "what this
    function does if you tell it nothing" — which keeps viability.py and reformat.py unit-
    testable with no config at all, and keeps viability.py importable in isolation for
    tools/compare_scoring.py's git-HEAD trick. Every real caller passes a resolved config
    value, so these only ever surface in tests; this test is what stops them drifting into a
    second answer nobody notices.
    """
    import ai_config
    import ingest
    shipped = load_shipped_defaults(_ROOT)
    assert ai_config.DEFAULT_MODEL == shipped["ai"]["model"]
    assert ai_config.DEFAULT_EFFORT == shipped["ai"]["effort"]
    assert ingest._TITLE_WORD_GATE == shipped["basics"]["fuzzy_title_word_threshold"]


# ── 2. Secrets ────────────────────────────────────────────────────────────────

def test_secret_paths_are_derived_from_the_catalog():
    """The reveal endpoint's allowlist IS this set, so it must not be hand-maintained."""
    assert ss.SECRET_PATHS == frozenset(f.path for f in ss.FIELDS if f.kind == "secret")
    assert ("basics", "api_token") in ss.SECRET_PATHS
    assert ("ai", "api_key") in ss.SECRET_PATHS
    assert ("basics", "db_path") not in ss.SECRET_PATHS


def test_mask_keeps_the_vendor_prefix_and_last_four():
    masked = ss.mask_secret(FAKE_APIFY)
    assert masked.startswith("apify_api_")      # enough to tell which service it's for
    assert masked.endswith(FAKE_APIFY[-4:])     # enough to tell which key it is
    assert FAKE_APIFY[10:-4] not in masked      # and nothing in between


def test_mask_hides_a_short_value_entirely():
    """4 revealed characters of a 6-character value is not a mask — and a nearly-empty value
    is exactly the case where someone pasted the wrong thing and needs to be told nothing."""
    assert ss.mask_secret("abcdef") == "••••••"
    assert ss.mask_secret("") == ""
    assert ss.mask_secret(None) == ""


def test_resolve_never_carries_a_secret_in_raw():
    f = ss.field_for("ai.api_key")
    r = ss.resolve_field(f, {"ai": {"api_key": FAKE_ANTHROPIC}})
    assert r.is_set is True
    assert r.raw is None                        # templates reach for .raw; it must be empty
    assert FAKE_ANTHROPIC not in r.display


def test_redact_toml_catches_a_secret_pasted_into_a_comment():
    """Value-based, not line-based: a key echoed in a comment is still a leak, and a
    line-matching redactor would have to re-implement TOML to find it."""
    text = f'[ai]\napi_key = "{FAKE_ANTHROPIC}"\n# old key was {FAKE_ANTHROPIC}\n'
    out = ss.redact_toml(text, {FAKE_ANTHROPIC})
    assert FAKE_ANTHROPIC not in out
    assert out.count(ss.mask_secret(FAKE_ANTHROPIC)) == 2


def test_no_credential_appears_anywhere_in_the_rendered_page(tmp_path, monkeypatch):
    """The whole point. Includes the raw-TOML block, which is the easy place to forget."""
    _arm(monkeypatch, _path_b(tmp_path))
    html = app.app.test_client().get("/settings").get_data(as_text=True)
    assert FAKE_APIFY not in html
    assert FAKE_ANTHROPIC not in html
    assert ss.mask_secret(FAKE_APIFY) in html        # shown, but masked
    assert "View the file as written" in html        # the raw block really did render
    # ...and the rest of the raw file is intact, so redaction didn't just blank the view.
    assert "auto_ghost_days = 42" in html


def test_reveal_returns_a_real_secret(tmp_path, monkeypatch):
    _arm(monkeypatch, _path_b(tmp_path))
    data = app.app.test_client().get("/settings/secret/basics.api_token").get_json()
    assert data == {"value": FAKE_APIFY, "set": True}


def test_reveal_refuses_anything_not_marked_secret(tmp_path, monkeypatch):
    """The catalog is the allowlist — otherwise this is a general config-dump endpoint one
    guessed path away."""
    _arm(monkeypatch, _path_b(tmp_path))
    client = app.app.test_client()
    assert client.get("/settings/secret/basics.db_path").status_code == 404
    assert client.get("/settings/secret/viability.prompt").status_code == 404
    assert client.get("/settings/secret/company_aliases.Globex Corp").status_code == 404


def test_reveal_refuses_an_unknown_lens(tmp_path, monkeypatch):
    """Falling back to the canonical config would answer a question nobody asked."""
    _arm(monkeypatch, _path_b(tmp_path))
    resp = app.app.test_client().get("/settings/secret/viability.api_key?lens=nope")
    assert resp.status_code == 404


# ── 3. The loader fields the page is built on ─────────────────────────────────

def test_search_own_holds_only_the_lens_files_own_stanzas(tmp_path):
    """`config` is the effective config and carries every inherited global; showing that
    under the lens would claim it declares settings it doesn't — and, once editable, would
    write a global into a per-search file."""
    cfg = load_config(_path_b(tmp_path))
    lens = cfg.get_search("tpm")
    assert set(lens.own) == {"viability", "labels", "tasks"}
    assert "ai" not in lens.own and "company_aliases" not in lens.own
    assert "ai" in lens.config                       # inherited — present in the effective one
    assert lens.path == tmp_path / "tpm.toml"


def test_raw_canonical_keeps_basics_nested(tmp_path):
    """`shared` flattens [basics] up to the top level; `raw_canonical` is what the file says,
    which is what the page renders and a later editor must write back."""
    cfg = load_config(_path_b(tmp_path))
    assert "basics" in cfg.raw_canonical
    assert "api_token" not in cfg.raw_canonical      # not flattened here
    assert "api_token" in cfg.shared                 # flattened there


def test_a_lone_search_still_owns_its_own_file(tmp_path):
    """A one-search install is not a special case: `path` is the lens file (never the system
    config) and `own` carries no inherited system stanzas. That uniformity is what lets the
    settings page — and, later, an editor — answer "which file does this setting live in?"
    without branching on how many searches there are."""
    p = _single_lens(tmp_path)
    cfg = load_config(p)
    lens = cfg.default_search()
    assert lens.path == p.parent / "searches" / "solo.toml"
    assert lens.own["viability"]["prompt"] == "I am a sysadmin."
    assert "basics" not in lens.own                  # inherited, not declared here
    assert lens.config["api_token"] == FAKE_APIFY    # but still EFFECTIVE for this search


def test_own_keeps_the_prompt_the_user_wrote_not_the_resume_composed_one(tmp_path):
    """_apply_resume rewrites config['viability']['prompt'] to fold in the whole resume. That
    text appears verbatim in no file anyone can edit, so the page must not show it as "your
    prompt" — and must never render the resume body as a side effect."""
    (tmp_path / "cv.md").write_text("# CV\nTwenty years of widget wrangling.\n", encoding="utf-8")
    canonical = _path_b(tmp_path)
    (tmp_path / "tpm.toml").write_text(
        '[viability]\nprompt = "I am a TPM."\nresume_file = "cv.md"\n', encoding="utf-8")
    cfg = load_config(canonical)
    lens = cfg.get_search("tpm")
    assert lens.own["viability"]["prompt"] == "I am a TPM."          # the file
    assert "widget wrangling" in lens.config["viability"]["prompt"]  # the composed one
    assert "widget wrangling" not in lens.own["viability"]["prompt"]
    assert "resume_text" not in lens.own                             # loader's injected key


def test_the_rendered_page_shows_the_file_prompt_and_not_the_resume(tmp_path, monkeypatch):
    """The end-to-end version of the test above — this is the regression that would make the
    page useless (a 13k-character blob where a 5k prompt should be)."""
    (tmp_path / "cv.md").write_text("# CV\nTwenty years of widget wrangling.\n", encoding="utf-8")
    canonical = _path_b(tmp_path)
    (tmp_path / "tpm.toml").write_text(
        '[viability]\nprompt = "I am a TPM."\nresume_file = "cv.md"\n', encoding="utf-8")
    _arm(monkeypatch, canonical)
    html = app.app.test_client().get("/settings").get_data(as_text=True)
    assert "I am a TPM." in html
    assert "widget wrangling" not in html


# ── 4. Value resolution ───────────────────────────────────────────────────────

def test_value_in_falls_back_to_the_deprecated_bare_shape():
    """The loader still accepts bare top-level keys. If the page didn't look there too, an
    older config would render as though nothing were configured — backwards, since the people
    most likely to still have one are the least likely to read that right."""
    assert ss.value_in({"basics": {"db_path": "a.db"}}, "basics.db_path") == "a.db"
    assert ss.value_in({"db_path": "a.db"}, "basics.db_path") == "a.db"
    assert ss.value_in({}, "basics.db_path") is None


def test_an_unset_global_field_resolves_to_the_shipped_default():
    """The default comes from config.toml.DEFAULT now, not from the catalog — so this reads
    the real shipped file rather than restating 180 here, which would be the fourth copy of
    a number the whole change exists to have exactly one of."""
    shipped = load_shipped_defaults(_ROOT)
    r = ss.resolve_field(ss.field_for("basics.auto_ghost_days"), {}, shipped)
    assert r.is_set is False and r.is_default is True
    assert r.display == str(shipped["basics"]["auto_ghost_days"])


def test_a_global_field_has_no_default_without_the_shipped_file():
    """Nothing to fall back on: the catalog deliberately no longer carries global defaults,
    so a caller who forgets to pass them gets "not set" rather than a stale number."""
    r = ss.resolve_field(ss.field_for("basics.auto_ghost_days"), {})
    assert r.is_set is False and r.is_default is False


def test_an_unset_lens_field_resolves_from_the_shipped_lens_file():
    """A lens default now comes from search.toml.DEFAULT, the same way a global one comes
    from config.toml.DEFAULT — passed in by the caller, never claimed by this module."""
    r = ss.resolve_field(ss.field_for("viability.auto_skip_confidence"), {},
                         load_lens_defaults(_ROOT))
    assert r.is_set is False and r.is_default is True and r.display == "low"


def test_a_lens_field_resolves_to_nothing_without_the_shipped_file():
    """And with no defaults dict there is no fallback at all — the catalog holds no values,
    so "unset" stays unset rather than quietly producing one."""
    r = ss.resolve_field(ss.field_for("viability.auto_skip_confidence"), {})
    assert r.is_set is False and r.is_default is False and r.display == ""


def test_a_set_field_is_not_marked_default():
    r = ss.resolve_field(ss.field_for("basics.auto_ghost_days"), {"basics": {"auto_ghost_days": 42}})
    assert r.is_set is True and r.is_default is False and r.display == "42"


def test_a_false_bool_still_counts_as_set():
    """`auto_ghost = false` is a decision, not an absence — and a plain truthiness check here
    would quietly relabel it "default", which is the opposite claim when the default is true."""
    r = ss.resolve_field(ss.field_for("basics.reset_on_change"),
                         {"basics": {"reset_on_change": False}})
    assert r.is_set is True and r.is_default is False
    assert r.raw is False and r.display == "No"


def test_a_list_field_renders_its_entries():
    r = ss.resolve_field(ss.field_for("viability.reject_companies"),
                         {"viability": {"reject_companies": ["Initech", "Globex"]}})
    assert r.raw == ["Initech", "Globex"]
    assert r.display == "Initech\nGlobex"


# ── 5. The route, against the configs people actually have ────────────────────

def test_renders_for_a_multi_search_config(tmp_path, monkeypatch):
    _arm(monkeypatch, _path_b(tmp_path))
    html = app.app.test_client().get("/settings").get_data(as_text=True)
    assert "TPM roles" in html                  # the lens card
    assert "tpm-linkedin" in html               # its feed
    assert "Globex Corp" in html                # the shared alias table


def test_each_lens_view_carries_the_app_wide_lens_colour(tmp_path, monkeypatch):
    """The settings tab chips claim to show "the same colour this search has everywhere else".
    Pinned against _lens_colors() rather than re-deriving the palette here, because a second
    copy of the assignment is exactly how one search ends up two colours."""
    _arm(monkeypatch, _path_b(tmp_path))
    with app.app.test_request_context("/settings"):
        cfg = app.current_config()
        expected = app._lens_colors()
        views = [app._lens_settings_view(s, frozenset(), expected.get(s.id, ""))
                 for s in cfg.searches]
    assert views, "fixture should configure at least one search"
    assert {v["id"]: v["color"] for v in views} == expected
    assert all(v["color"].startswith("#") for v in views)


def test_every_configured_search_gets_its_own_tab(tmp_path, monkeypatch):
    """One tab per file is the page's organising idea, so a lens silently missing a tab would
    hide a whole config file. Counts panes, not markup details — the ids are derived from
    search_id, which the loader now constrains to a charset safe in an HTML id."""
    _arm(monkeypatch, _path_b(tmp_path))
    html = app.app.test_client().get("/settings").get_data(as_text=True)
    with app.app.test_request_context("/settings"):
        ids = [s.id for s in app.current_config().searches]
    for sid in ids:
        assert f'id="tab-{sid}"' in html
    # The shared file gets one too, and it is the one that starts selected.
    assert 'id="tab-shared"' in html
    assert html.count('tab-pane fade show active') == 1


def test_the_page_shows_an_aggregators_extraction_patterns(tmp_path, monkeypatch):
    """The patterns are the part of an [[aggregators]] entry that breaks when a site is
    redesigned, so "which expression is it actually running?" has to be answerable from the
    page. Asserting on the pattern text, not on the markup around it."""
    canonical = _path_b(tmp_path)
    # Beside the config, not inside it: config.toml rejects an inline [[aggregators]] block.
    (tmp_path / "aggregators.toml").write_text(
        '[[aggregators]]\nname = "Haystack"\n\n'
        "  [[aggregators.extract]]\n"
        '  host = "haystackapp.io"\n'
        "  work_arrangement_actual = 'Workplace:\\s*(?P<value>Remote|Hybrid)'\n",
        encoding="utf-8")
    _arm(monkeypatch, canonical)
    html = app.app.test_client().get("/settings").get_data(as_text=True)
    assert "haystackapp.io" in html
    assert "Workplace:" in html                      # the pattern itself, not a summary
    assert "(?P&lt;value&gt;Remote|Hybrid)" in html  # escaped, i.e. shown rather than parsed
    assert ss.EXTRACT_FIELD_LABELS["work_arrangement_actual"] in html


def test_creating_a_fork_takes_effect_without_a_restart(tmp_path, monkeypatch):
    """The end-to-end version of absent_watch: fork while the app is running and the next
    request serves YOUR list. Otherwise the app keeps serving the shipped boards and nothing
    says why."""
    canonical = _path_b(tmp_path)
    (tmp_path / "aggregators.toml.DEFAULT").write_text('[[aggregators]]\nname = "Shipped"\n',
                                                       encoding="utf-8")
    _arm(monkeypatch, canonical)
    client = app.app.test_client()
    assert "Shipped" in client.get("/settings").get_data(as_text=True)
    (tmp_path / "aggregators.toml").write_text('[[aggregators]]\nname = "Forked"\n',
                                               encoding="utf-8")
    html = client.get("/settings").get_data(as_text=True)
    assert "Forked" in html and "Your own copy" in html


def test_the_page_says_when_the_board_list_is_your_own_fork(tmp_path, monkeypatch):
    """Forking is a state you forget you are in, and it is the whole explanation for "why
    doesn't my install know about that board?" — so it has to be on the page, not deducible
    from a filename."""
    canonical = _path_b(tmp_path)
    (tmp_path / "aggregators.toml").write_text('[[aggregators]]\nname = "Haystack"\n',
                                               encoding="utf-8")
    _arm(monkeypatch, canonical)
    html = app.app.test_client().get("/settings").get_data(as_text=True)
    assert "aggregators.toml" in html
    assert "boards added upstream" in html
    # In the card header, so it's answerable without expanding the collapsed list.
    assert "Your own copy" in html


def test_the_page_says_when_the_board_list_is_the_shipped_one(tmp_path, monkeypatch):
    canonical = _path_b(tmp_path)
    (tmp_path / "aggregators.toml.DEFAULT").write_text('[[aggregators]]\nname = "Haystack"\n',
                                                       encoding="utf-8")
    _arm(monkeypatch, canonical)
    html = app.app.test_client().get("/settings").get_data(as_text=True)
    assert "ships with the app" in html
    assert "aggregators.toml.DEFAULT" in html
    assert "Shipped with the app" in html
    assert "Your own copy" not in html


def test_the_page_names_the_file_a_default_comes_from(tmp_path, monkeypatch):
    """`default` used to be a claim this app made about itself; it is a pointer to a file
    you can open now, which is the difference between "trust me" and "go and look"."""
    _arm(monkeypatch, _path_b(tmp_path))
    html = app.app.test_client().get("/settings").get_data(as_text=True)
    assert "config.toml.DEFAULT" in html


def test_renders_for_a_single_search_config(tmp_path, monkeypatch):
    _arm(monkeypatch, _single_lens(tmp_path))
    resp = app.app.test_client().get("/settings")
    assert resp.status_code == 200
    assert "I am a sysadmin." in resp.get_data(as_text=True)


def test_renders_for_a_nearly_empty_config(tmp_path, monkeypatch):
    """The shape a first-time user starts with — a db path and one empty lens, which is what
    `--splitlenses` (or a future wizard) leaves behind. It is the shape most likely to hit a
    None, and the one where a 500 would be hardest for them to interpret."""
    (tmp_path / "searches").mkdir()
    (tmp_path / "searches" / "solo.toml").write_text("", encoding="utf-8")
    p = tmp_path / "config.toml"
    p.write_text(f'[basics]\ndb_path = {toml_path(tmp_path / "jobs.db")}\n'
                 '[[searches]]\nsearch_id = "solo"\n'
                 'search_config_file = "searches/solo.toml"\n', encoding="utf-8")
    _arm(monkeypatch, p)
    resp = app.app.test_client().get("/settings")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "not set" in html                    # credentials reported absent, not crashed on
    assert "never receive any jobs" in html     # and the reason nothing is arriving is said


def test_renders_from_last_good_when_the_file_is_mid_save(tmp_path, monkeypatch):
    """current_config() is fail-soft by contract (_reload_if_stale). A settings page that 500s
    on a malformed config fails exactly when someone most needs to look at it."""
    p = _path_b(tmp_path)
    _arm(monkeypatch, p)
    p.write_text('[basics]\napi_token = "unterminated', encoding="utf-8")
    resp = app.app.test_client().get("/settings")
    assert resp.status_code == 200
    assert "TPM roles" in resp.get_data(as_text=True)   # still the last-good config


def test_a_config_with_no_secrets_at_all_renders(tmp_path, monkeypatch):
    """No API keys configured is a legitimate state (AI features are optional and fail-soft),
    and redact_toml must not choke on an empty secrets set."""
    _arm(monkeypatch, _path_b(tmp_path, secrets=False))
    assert app.app.test_client().get("/settings").status_code == 200


def test_the_settings_page_is_linked_from_the_navbar(tmp_path, monkeypatch):
    """Unreachable is indistinguishable from unbuilt for the reader this page is for."""
    _arm(monkeypatch, _path_b(tmp_path))
    html = app.app.test_client().get("/settings").get_data(as_text=True)
    assert 'href="/settings"' in html


def test_the_page_writes_nothing(tmp_path, monkeypatch):
    """Phase 1 is read-only, and that is what makes it safe to hand to anyone. Pinned by
    checking both config files are byte-identical after a render."""
    canonical = _path_b(tmp_path)
    lens = tmp_path / "tpm.toml"
    before = (canonical.read_bytes(), lens.read_bytes())
    _arm(monkeypatch, canonical)
    client = app.app.test_client()
    client.get("/settings")
    client.get("/settings/secret/basics.api_token")
    assert (canonical.read_bytes(), lens.read_bytes()) == before


@pytest.mark.parametrize("method", ["post", "put", "delete"])
def test_settings_rejects_writes(tmp_path, monkeypatch, method):
    """Read-only means the route refuses the verbs, not merely that it happens not to write."""
    _arm(monkeypatch, _path_b(tmp_path))
    resp = getattr(app.app.test_client(), method)("/settings")
    assert resp.status_code == 405


# ── the `inherited` badge: unset here, supplied by a parent key ────────────────
#
# Three mutually-exclusive states, in precedence order: a value you set (no badge), a value
# from config.toml.DEFAULT (`default`), a value from another key (`inherited`). Only when all
# three miss is a field really `not set`. The distinction is not cosmetic — four of these
# resolve to the user's own [ai].api_key, and calling that a `default` would name
# config.toml.DEFAULT as the source of a credential that file deliberately never contains.

_AI_SHARED = {"ai": {"model": "claude-opus-5", "effort": "high", "api_key": "sk-ant-parent"}}


def _labels(effective):
    """ai_config's (value, parent-path) map rendered the way app.py renders it. These tests
    are about settings_schema's three badge states, not about how a parent path is spelled."""
    return {k: (v, f"[{parent.split('.')[0]}].{parent.split('.', 1)[1]}")
            for k, (v, parent) in ai_config.inherited_settings(effective).items()}


def _field(dotted):
    for sec in ss.SECTIONS:
        for f in sec.fields():
            if f.dotted == dotted:
                return f
    raise AssertionError(f"no catalogued field {dotted!r}")


def test_an_unset_field_names_the_parent_it_inherits_from():
    r = ss.resolve_field(_field("descriptions.model"), {}, None,
                         _labels(_AI_SHARED))
    assert (r.is_inherited, r.is_default, r.is_set) == (True, False, False)
    assert r.inherited_from == "[ai].model"
    assert r.display == "claude-opus-5"      # the value actually in effect, not a blank


def test_an_explicit_value_beats_an_inherited_one():
    raw = {"descriptions": {"model": "claude-haiku-5-5"}}
    r = ss.resolve_field(_field("descriptions.model"), raw, None,
                         _labels({**_AI_SHARED, **raw}))
    assert (r.is_set, r.is_inherited) == (True, False)
    assert r.display == "claude-haiku-5-5"


def test_a_shipped_default_beats_an_inherited_one():
    """`default` and `inherited` must never both fire. A key the shipped file answers never
    falls through to a parent — which is why [descriptions].effort reads `default`, not
    `inherited`, now that config.toml.DEFAULT ships it live."""
    f = _field("descriptions.effort")
    r = ss.resolve_field(f, {}, {"descriptions": {"effort": "low"}},
                         _labels(_AI_SHARED))
    assert (r.is_default, r.is_inherited) == (True, False)
    assert r.display == "low"                # the shipped low, NOT the parent's "high"


def test_an_inherited_secret_is_masked_like_an_owned_one():
    """The inherited path must not become a way to read a credential out of the page. The
    reveal endpoint stays the only route to plaintext."""
    r = ss.resolve_field(_field("descriptions.api_key"), {}, None,
                         _labels(_AI_SHARED))
    assert r.is_inherited and r.inherited_from == "[ai].api_key"
    assert "sk-ant-parent" not in r.display
    assert r.raw is None                     # nothing for a template to reach past the mask


def test_nothing_is_inherited_when_the_parent_is_unset_too():
    """With no [ai].api_key anywhere, the feature override inherits *nothing* — the row has to
    stay `not set`, because claiming an inheritance that resolves to None would tell the user
    a credential is in effect when none is."""
    r = ss.resolve_field(_field("descriptions.api_key"), {}, None,
                         _labels({"ai": {"model": "m"}}))
    assert (r.is_set, r.is_default, r.is_inherited) == (False, False, False)
    assert r.inherited_from is None


def test_every_badge_state_is_mutually_exclusive_across_the_whole_catalog():
    """Belt and braces for the template, which chains if/elif on these three."""
    inherited = _labels(_AI_SHARED)
    for sec in ss.SECTIONS:
        for f in sec.fields():
            r = ss.resolve_field(f, {}, {"descriptions": {"effort": "low"}}, inherited)
            assert sum((r.is_set, r.is_default, r.is_inherited)) <= 1, f.dotted


# ── the second hop: where the PARENT's value came from ────────────────────────

def test_the_label_says_when_the_parent_is_itself_the_shipped_default():
    """"Inherits [ai].model" is only half an answer when [ai].model is a value the user never
    chose either. The chain usually ends in config.toml.DEFAULT, and for a lens field the
    parent lives on a different tab, so making the reader go and look is a poor answer."""
    labels = app._inherited_labels(
        {"ai": {"model": "claude-haiku-5-5"}},     # effective
        {},                                        # canonical file says nothing
        {"ai": {"model": "claude-haiku-5-5"}})     # ...so it came from the shipped file
    assert labels["descriptions.model"] == ("claude-haiku-5-5",
                                            "[ai].model, itself from config.toml.DEFAULT")


def test_the_label_stops_at_one_hop_when_the_parent_is_the_users_own():
    """No suffix when the user DID set the parent — naming config.toml.DEFAULT there would be
    a plain lie, and it is the api_key rows (never shipped) that this protects."""
    labels = app._inherited_labels(
        {"ai": {"model": "claude-opus-5", "api_key": "k"}},
        {"ai": {"model": "claude-opus-5", "api_key": "k"}},
        {"ai": {"model": "claude-haiku-5-5"}})
    assert labels["descriptions.model"] == ("claude-opus-5", "[ai].model")
    assert labels["descriptions.api_key"] == ("k", "[ai].api_key")


def test_a_lens_parent_is_looked_up_in_the_lens_file_not_the_canonical():
    """[viability].model is a per-search stanza, so "did the user set it" is a question about
    the LENS file. Reading it from the canonical would answer about a file that cannot legally
    contain it, and every lens would then claim the parent was shipped."""
    effective = {"ai": {"model": "haiku"}, "viability": {"model": "sonnet"}}
    labels = app._inherited_labels(effective, {}, {"ai": {"model": "haiku"}},
                                   {"viability": {"model": "sonnet"}})
    # location_model inherits the viability model (the description toggle defaults on), and
    # that model is the lens's own — no shipped-default suffix.
    assert labels["viability.location_model"] == ("sonnet", "[viability].model")
    # ...while its api_key still reaches the canonical [ai], which here IS shipped-sourced.
    assert labels["viability.effort"][1].endswith("itself from config.toml.DEFAULT") is False


# ── section layout ────────────────────────────────────────────────────────────

def test_every_global_field_lands_in_exactly_one_section():
    """[basics] is now split four ways (accounts / ghosting / storage / tweaks) by leaf-key
    tuples. Those are hand-maintained, so a new key is one typo away from appearing twice or
    — worse, since nothing would look wrong — not at all."""
    counts = {}
    for sec in ss.SECTIONS:
        if sec.scope != ss.GLOBAL:
            continue
        for f in sec.fields():
            counts.setdefault(f.dotted, []).append(sec.key)
    catalogued = {f.dotted for f in ss.FIELDS if f.scope == ss.GLOBAL}
    assert set(counts) == catalogued, "a global key is in no section (or in one twice)"
    dupes = {k: v for k, v in counts.items() if len(v) > 1}
    assert not dupes, f"keys in more than one section: {dupes}"


def test_the_reformatting_switch_is_not_buried():
    """Whether postings get tidied at all is an ordinary choice; its model/key/effort are not.
    A section that is itself `advanced` lands in the shared tab's second pass AND renders
    collapsed, so this flag is what decides whether the switch is visible at all."""
    sec = next(s for s in ss.SECTIONS if s.key == "descriptions")
    assert not sec.advanced
    plain = [f.dotted for f in sec.fields() if not f.advanced]
    assert plain == ["descriptions.use_ai_on_descriptions"]


def test_ghosting_is_its_own_visible_card():
    """It rewrites job statuses on its own — the only setting here that changes data without
    being asked again — so it doesn't belong folded in among the dedup thresholds."""
    sec = next(s for s in ss.SECTIONS if s.key == "ghosting")
    assert not sec.advanced
    assert [f.dotted for f in sec.fields()] == ["basics.auto_ghost", "basics.auto_ghost_days"]
    assert not any(f.advanced for f in sec.fields())


def test_the_viability_fields_read_in_setup_order():
    """Pinned because the ORDER is the feature, and a careless catalog edit is how it goes.

    The sequence is the order the questions actually arise when a search is being set up: who
    you are, your resume, where you'll work, which model judges it, whether poor matches get
    hidden, and the two never-lists. `effort` and `auto_skip_confidence` sit below the Advanced
    line because each only means something once the switch above it has been decided — shown
    alongside their switches they read as two more decisions to make before anything works.
    """
    sec = next(s for s in ss.SECTIONS if s.key == "viability")
    assert [f.key for f in sec.fields() if not f.advanced] == [
        "enabled", "prompt", "location_prompt", "resume_file", "model",
        "auto_skip", "reject_companies", "reject_domains",
    ]
    # The two free-text answers are ADJACENT: they are the pair someone has to write, the
    # resume is a file path, and splitting them put a one-line box between two paragraphs.
    keys = [f.key for f in sec.fields()]
    assert keys.index("location_prompt") == keys.index("prompt") + 1
    assert [f.kind for f in sec.fields() if f.kind == "longtext"] == ["longtext"] * 2
    assert [f.key for f in sec.fields() if f.advanced] == [
        "effort", "auto_skip_confidence",
        "location_model", "location_effort", "location_use_description", "api_key",
    ]


def test_a_sections_gate_names_a_boolean_field_of_its_own():
    """`Section.gate` is what lets the create tab render the switch apart from what it switches
    on without this project's one rule — no per-field markup — being broken in the template.
    A gate pointing at a field that is in another section, or isn't a checkbox, would render a
    card that can never be revealed."""
    for sec in ss.SECTIONS:
        if sec.gate is None:
            continue
        gate = next((f for f in sec.fields() if f.dotted == sec.gate), None)
        assert gate is not None, f"{sec.key}: gate {sec.gate} is not one of its fields"
        assert gate.kind == "bool", f"{sec.key}: gate {sec.gate} is not a switch"


def test_an_all_advanced_section_has_nothing_left_to_fold():
    """The template flattens the per-field split inside an advanced section. That is only
    correct while such sections really are advanced to a one — if a plain field lands in
    `tweaks` or `housekeeping`, it would be silently promoted out of the inner disclosure
    into a card that is itself collapsed, which is not what marking it plain asked for."""
    for sec in ss.SECTIONS:
        if sec.advanced:
            assert all(f.advanced for f in sec.fields()), sec.key


# ── [[tasks]]: nothing in the file may go unrendered ──────────────────────────

def test_an_unknown_task_key_is_surfaced_rather_than_dropped():
    """A feed's keys are collection members, not catalogued Fields, so no drift lock protects
    them — which is exactly how label_from_input, exclude_ats_duplicates and reset_on_change
    ended up configured-but-invisible, readable only in the raw TOML dump. Anything the table
    has no column for gets listed verbatim instead."""
    extras = ss.extra_task_keys({"name": "t", "actor": "linkedin",
                                 "some_future_key": 7, "another": "x"})
    assert extras == (("another", "x"), ("some_future_key", 7))


def test_a_mistyped_task_key_shows_up():
    """The practical payoff: a typo'd key does nothing at ingest, and before this it also
    looked like nothing on the page — indistinguishable from a key doing its job."""
    assert ss.extra_task_keys({"name": "t", "lable": "oops"}) == (("lable", "oops"),)


def test_a_fully_known_task_has_no_leftovers():
    task = {k: "v" for k in ss.TASK_RENDERED_KEYS}
    assert ss.extra_task_keys(task) == ()


def test_every_key_the_table_renders_is_a_known_task_key():
    """TASK_RENDERED_KEYS is the table's claim about what it handles specially. If it claims a
    key that isn't a real [[tasks]] key, that key is both unrendered-by-column and excluded
    from the catch-all — invisible twice over, which is the bug this whole helper exists to
    make impossible."""
    assert ss.TASK_RENDERED_KEYS <= ss.COLLECTION_MEMBER_KEYS


def test_the_real_configs_feeds_are_fully_rendered():
    """End-to-end over the shipped examples: no feed in a tracked example carries a key the
    page would quietly swallow."""
    import tomllib
    raw = tomllib.loads(Path("search.toml.example").read_text())
    for task in raw.get("tasks") or []:
        assert ss.extra_task_keys(task) == (), task


# ── dormant vs inactive ───────────────────────────────────────────────────────
#
# Same fact, two audiences. A shipped or inherited value sitting behind an off switch is the
# feature arriving ready for the day you enable it — worth noting, nothing to do. A value you
# WROTE that isn't running is either a gate you meant to turn on or a leftover line.

def _inert(why, gate=None):
    import inert
    return inert.Inert(why, gate)


def test_a_shipped_value_behind_an_off_switch_is_dormant_not_inactive():
    f = _field("descriptions.effort")
    r = ss.resolve_field(f, {}, {"descriptions": {"effort": "low"}}, None,
                         {"descriptions.effort": _inert("tidying is off",
                                                        "descriptions.use_ai_on_descriptions")})
    assert (r.is_default, r.is_dormant, r.is_inactive) == (True, True, False)


def test_your_own_value_behind_an_off_switch_is_inactive():
    f = _field("descriptions.effort")
    r = ss.resolve_field(f, {"descriptions": {"effort": "max"}}, None, None,
                         {"descriptions.effort": _inert("tidying is off",
                                                        "descriptions.use_ai_on_descriptions")})
    assert (r.is_set, r.is_dormant, r.is_inactive) == (True, False, True)


def test_an_inherited_value_behind_an_off_switch_is_dormant():
    """You didn't choose it here either, so it reads the same as a shipped one."""
    f = _field("descriptions.model")
    r = ss.resolve_field(f, {}, None, _labels({"ai": {"model": "claude-haiku-5-5"}}),
                         {"descriptions.model": _inert("tidying is off",
                                                       "descriptions.use_ai_on_descriptions")})
    assert (r.is_inherited, r.is_dormant, r.is_inactive) == (True, True, False)


def test_a_live_setting_is_neither():
    r = ss.resolve_field(_field("descriptions.effort"), {"descriptions": {"effort": "low"}})
    assert (r.is_dormant, r.is_inactive) == (False, False)


def test_the_nudge_uses_the_pages_own_words_for_the_switch():
    """"descriptions.use_ai_on_descriptions" asks the reader to map a path back to a control
    they can see two rows up; the label is what that control is actually called."""
    assert ss.label_for("descriptions.use_ai_on_descriptions") == "Tidy up job descriptions"
    assert ss.label_for("not.catalogued") == "not.catalogued"


# ── advice: the value works, we'd just counsel against it ─────────────────────

def test_advice_rides_on_the_resolved_field():
    """A third axis, orthogonal to set/default/inherited AND to inert. An inert setting is
    idle; an advised one is running and doing its job less well than it could."""
    r = ss.resolve_field(ss.field_for("viability.model"), {}, None, None, None,
                         {"viability.model": "use something stronger"})
    assert r.advice == "use something stronger"
    assert r.inert is None and r.is_inactive is False


def test_advice_is_absent_by_default():
    assert ss.resolve_field(ss.field_for("viability.model"), {}).advice is None


def test_a_lens_on_the_bulk_tidying_model_is_advised(tmp_path):
    """End to end through app's own helper, so the page can't quietly stop asking."""
    assert "does not recommend anything below" in app._lens_advice(
        {"ai": {"model": "claude-haiku-5-5"}, "viability": {"prompt": "p"}})["viability.model"]


def test_a_lens_on_a_capable_model_is_not_advised():
    # Asserted per key rather than `== {}`: the dict carries more than one axis now, and a
    # whole-dict assertion here would start failing for reasons that have nothing to do with
    # the model.
    assert "viability.model" not in app._lens_advice(
        {"ai": {"model": "claude-haiku-5-5"},
         "viability": {"prompt": "p", "model": "claude-sonnet-5-5"}})


# ── advice: the geography criteria, which are recommended rather than required ─

def test_a_scoring_lens_with_no_location_criteria_is_advised():
    """Strongly recommended, not required, because a fully-remote-anywhere search genuinely has
    nothing to say here. Worth saying at all because the omission is silent and total: with no
    location criteria the geography sub-call never runs, so every job is rated as though where
    it is didn't matter and nothing on the job list hints a dimension was skipped."""
    advice = app._lens_advice({"viability": {"enabled": True, "prompt": "p"}})
    assert "Strongly recommended" in advice["viability.location_prompt"]
    # ...and it says when leaving it empty is the right answer, or it reads as a defect.
    assert "doesn't matter" in advice["viability.location_prompt"]


def test_location_criteria_that_are_set_draw_no_advice():
    advice = app._lens_advice(
        {"viability": {"enabled": True, "prompt": "p", "location_prompt": "Boston"}})
    assert "viability.location_prompt" not in advice
    # Whitespace is not an answer, here or in the required check.
    advice = app._lens_advice(
        {"viability": {"enabled": True, "prompt": "p", "location_prompt": "  \n "}})
    assert "viability.location_prompt" in advice


def test_a_lens_that_does_not_score_is_not_advised_about_geography():
    """Advising about a feature that isn't running is noise, and this page has to stay worth
    reading — `inert.py` already reports the location_* trio as idle in that state."""
    assert "viability.location_prompt" not in app._lens_advice(
        {"viability": {"enabled": False, "prompt": "p"}})


# ── required: what a NEW search cannot be created without ─────────────────────

def test_only_the_candidate_description_is_required():
    """One flag, one field, and the restraint is the point: everything else in the catalog has
    a defensible empty state. `resume_file` is deliberately NOT required — getting a resume in
    there means touching the filesystem today, which is its own piece of work."""
    assert [f.dotted for f in ss.FIELDS if f.required] == ["viability.prompt"]


def test_a_required_field_lives_under_a_gate_that_can_be_switched_off():
    """`required` is enforced only while the field's section is gated ON, so a required field
    in a section with no gate would be unconditionally mandatory — which is a different and
    much stronger claim than any field here makes."""
    for f in ss.FIELDS:
        if not f.required:
            continue
        secs = [s for s in ss.SECTIONS if f in s.fields()]
        assert secs and all(s.gate for s in secs), f"{f.dotted} is required under no gate"


def test_the_scoring_model_is_not_a_shipped_default():
    """The whole reason the advice exists. A shipped `[viability].model` would populate the
    key in every search and break the [ai].model cascade — someone who deliberately points
    [ai].model at their best model would silently keep getting the shipped one for the single
    call where capability matters most, and this page would truthfully say "default" while
    hiding that. Pinned here because "just ship a sensible value" is a very reasonable-looking
    change to make later."""
    assert "model" not in load_lens_defaults(_ROOT)["viability"]

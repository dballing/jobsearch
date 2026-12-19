"""Tests for the editable settings page: the pure planner (lib/settings_write.py) and the
POST /settings/save route.

The subject here is almost entirely *refusals*. A settings page that writes the wrong thing
is worse than one that doesn't write at all, and every failure mode in this feature is silent
rather than loud: a masked secret is valid TOML, a CRLF prompt is a valid prompt, pinning an
inherited value produces a config that loads fine and simply stops tracking the shipped
defaults. So each of those gets a test that asserts the bytes on disk, not just the status
code.
"""
import tomllib

import pytest

import app
import config
import settings_schema as ss
import settings_write as sw
from conftest import TEST_SEARCH_ID


def _field(dotted):
    f = ss.field_for(dotted)
    assert f is not None, dotted
    return f


# ── coerce_field ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    (True, True), (False, False), ("true", True), ("off", False), ("1", True),
])
def test_a_switch_accepts_a_checkbox_or_its_string(raw, expected):
    assert sw.coerce_field(_field("basics.auto_ghost"), raw) == (expected, None)


def test_a_switch_rejects_a_word_it_cannot_read():
    value, err = sw.coerce_field(_field("basics.auto_ghost"), "maybe")
    assert value is None and "yes/no" in err


def test_null_means_delete_the_key_for_every_kind():
    # "Reset to default" is deleting the line, because the shipped value lives in a tracked
    # file — so null has to mean the same thing whatever the control was.
    for dotted in ("basics.auto_ghost", "basics.auto_ghost_days", "ai.model",
                   "viability.prompt", "viability.reject_companies", "ai.api_key"):
        assert sw.coerce_field(_field(dotted), None) == (None, None)


def test_a_whole_number_stays_a_whole_number():
    # 180.0 in the file would be a diff nobody asked for on a field nobody typed a decimal in.
    assert sw.coerce_field(_field("basics.auto_ghost_days"), "180") == (180, None)
    assert isinstance(sw.coerce_field(_field("basics.auto_ghost_days"), "180")[0], int)


def test_a_decimal_threshold_stays_a_decimal():
    assert sw.coerce_field(_field("basics.fuzzy_desc_threshold"), "0.82") == (0.82, None)


@pytest.mark.parametrize("raw", ["1.5", "-0.2"])
def test_a_similarity_outside_zero_to_one_is_refused(raw):
    value, err = sw.coerce_field(_field("basics.fuzzy_desc_threshold"), raw)
    assert value is None and ("at most" in err or "at least" in err)


def test_a_ghost_window_below_one_day_is_refused():
    # Zero days would ghost every open application on the next run.
    value, err = sw.coerce_field(_field("basics.auto_ghost_days"), "0")
    assert value is None and "at least 1" in err


def test_nonsense_in_a_number_field_is_refused():
    value, err = sw.coerce_field(_field("basics.auto_ghost_days"), "soon")
    assert value is None and "is not a number" in err


def test_a_choice_must_be_one_of_its_choices():
    assert sw.coerce_field(_field("ai.effort"), "high") == ("high", None)
    value, err = sw.coerce_field(_field("ai.effort"), "extreme")
    assert value is None and "is not one of" in err


def test_a_list_is_one_entry_per_line_with_blanks_dropped():
    value, err = sw.coerce_field(_field("viability.reject_companies"),
                                 "  Acme \n\n Globex\n\n")
    assert (value, err) == (["Acme", "Globex"], None)


def test_an_empty_list_box_deletes_the_key():
    assert sw.coerce_field(_field("viability.reject_companies"), "   \n ") == (None, None)


def test_a_prompt_keeps_its_whitespace_but_loses_its_crlf():
    # The whole point: a browser posts a textarea as CRLF, and viability.prompt feeds
    # prompt_hash — so a save that "changed nothing" would restamp every score in the search.
    value, err = sw.coerce_field(_field("viability.prompt"), "Line one\r\nLine two\r\n")
    assert (value, err) == ("Line one\nLine two\n", None)


def test_a_prompts_trailing_newline_survives():
    # Not cosmetic: encode_toml_value branches on it, and the value a `"""` block yields
    # differs by exactly that newline.
    assert sw.coerce_field(_field("viability.prompt"), "Judge this.\n")[0] == "Judge this.\n"


def test_a_blank_prompt_deletes_the_key():
    assert sw.coerce_field(_field("viability.prompt"), "   \n  ") == (None, None)


def test_text_and_path_are_trimmed():
    assert sw.coerce_field(_field("ai.model"), "  claude-opus-5 ") == ("claude-opus-5", None)
    assert sw.coerce_field(_field("viability.resume_file"), " cv.md ") == ("cv.md", None)


# ── secrets: the destructive case ─────────────────────────────────────────────────────

def test_an_empty_secret_box_changes_nothing():
    # Distinct from None (delete). Every save of every tab posts this for every credential.
    assert sw.coerce_field(_field("ai.api_key"), "")[0] is sw.UNCHANGED
    assert sw.coerce_field(_field("ai.api_key"), "   ")[0] is sw.UNCHANGED
    assert not sw.UNCHANGED          # falsy, so a careless `if value:` can't write it


def test_a_masked_value_posted_back_is_refused():
    value, err = sw.coerce_field(_field("ai.api_key"), ss.mask_secret("sk-ant-api03-NOT-A-REAL-KEY-0000"))
    assert value is None and "masked" in err


def test_any_value_containing_the_mask_character_is_refused():
    # Checked as a substring rather than against this field's own mask, so pasting ANOTHER
    # field's mask — equally destructive, twice as confusing — is caught too.
    value, err = sw.coerce_field(_field("basics.api_token"), "apify_api_••••abcd")
    assert value is None and "masked" in err


def test_a_real_key_is_accepted_and_trimmed():
    assert sw.coerce_field(_field("ai.api_key"), " sk-ant-api03-ALSO-FAKE ") == (
        "sk-ant-api03-ALSO-FAKE", None)


# ── plan_changes ──────────────────────────────────────────────────────────────────────

def test_a_value_the_file_already_says_is_not_written():
    declared = {"basics": {"auto_ghost_days": 90}}
    plan, errors = sw.plan_changes({"basics.auto_ghost_days": "90"}, declared, ss.GLOBAL)
    assert (plan, errors) == ({}, [])


def test_a_value_the_page_merely_displayed_is_not_written():
    # The regression this guards: every unset field renders its inherited or shipped value, so
    # an untouched form posts a dozen of them back. Against the declared dict alone each looks
    # like a new setting, and one save would freeze the install at today's defaults.
    plan, errors = sw.plan_changes({"basics.auto_ghost_days": "180"}, {}, ss.GLOBAL,
                                   {"basics.auto_ghost_days": 180})
    assert (plan, errors) == ({}, [])


def test_changing_a_displayed_value_IS_written():
    plan, errors = sw.plan_changes({"basics.auto_ghost_days": "90"}, {}, ss.GLOBAL,
                                   {"basics.auto_ghost_days": 180})
    assert plan == {("basics", "auto_ghost_days"): 90} and errors == []


def test_deleting_a_key_that_was_never_there_is_not_a_write():
    plan, errors = sw.plan_changes({"basics.auto_ghost_days": None}, {}, ss.GLOBAL)
    assert (plan, errors) == ({}, [])


def test_deleting_a_declared_key_is_planned():
    plan, _ = sw.plan_changes({"basics.auto_ghost_days": None},
                              {"basics": {"auto_ghost_days": 90}}, ss.GLOBAL)
    assert plan == {("basics", "auto_ghost_days"): None}


def test_an_uncatalogued_key_is_refused():
    plan, errors = sw.plan_changes({"basics.nonesuch": "x"}, {}, ss.GLOBAL)
    assert plan == {} and "not a known setting" in errors[0]


def test_a_lens_key_cannot_be_written_into_the_shared_file():
    # The tier split is enforced at load too, but refusing here names the field rather than
    # letting verify_candidate report an unrelated-looking stanza error.
    plan, errors = sw.plan_changes({"viability.enabled": True}, {}, ss.GLOBAL)
    assert plan == {} and "belongs in the lens config" in errors[0]


def test_a_bare_top_level_key_sends_you_to_the_migrator():
    # The deprecated flat shape: the loader still reads `auto_ghost_days` at the top level, so
    # writing it under [basics] would produce a file that disagrees with itself.
    plan, errors = sw.plan_changes({"basics.auto_ghost_days": "90"},
                                   {"auto_ghost_days": 60}, ss.GLOBAL)
    assert plan == {} and "--fixbasics" in errors[0]


def test_a_switch_is_never_equal_to_a_count():
    # Python says True == 1; TOML does not, and a `true` written where a number belongs would
    # load as a bool and break whatever reads it.
    assert not sw._same(True, 1)
    assert not sw._same(1, True)
    assert sw._same(True, True)


def test_a_list_compares_elementwise_regardless_of_tuple_or_list():
    assert sw._same(["a", "b"], ("a", "b"))
    assert not sw._same(["a"], ["a", "b"])


# ── expected_snapshot_keys ────────────────────────────────────────────────────────────

def test_a_basics_key_flattens_but_another_global_stanza_does_not():
    # _flatten_basics lifts [basics] to the top level of `shared`, so the two tiers of global
    # key land in differently-shaped snapshot keys. Getting this wrong makes verify_candidate
    # refuse a legitimate edit (or, worse, accept one it should have caught).
    assert sw.expected_snapshot_keys({("basics", "auto_ghost_days"): 90},
                                     ss.GLOBAL, None) == {"shared.auto_ghost_days"}
    assert sw.expected_snapshot_keys({("ai", "model"): "x"},
                                     ss.GLOBAL, None) == {"shared.ai"}


def test_a_lens_key_keeps_its_stanza_and_gains_the_search_id():
    assert sw.expected_snapshot_keys({("viability", "effort"): "high"},
                                     ss.LENS, "europe") == {"europe.viability.effort"}


# ── rescore_message ───────────────────────────────────────────────────────────────────

def test_the_message_prices_the_rescore_from_a_measured_rate():
    msg = sw.rescore_message("Europe TPM", "europe", 110, 0, 0.0094)
    assert "110 jobs" in msg and "$1.03" in msg and "$0.0094/job" in msg


def test_an_empty_ledger_omits_the_cost_rather_than_guessing():
    # A fabricated rate on a confirmation dialog reads exactly like a measured one.
    msg = sw.rescore_message("Europe TPM", "europe", 110, 0, None)
    assert "$" not in msg and "no recent scoring spend" in msg


def test_the_autoskipped_pile_is_named_with_the_flag_that_reaches_it():
    msg = sw.rescore_message("Europe TPM", "europe", 5, 27559, 0.01)
    assert "27,559 auto-skipped" in msg and "--autoskipped --search europe" in msg


def test_one_job_is_not_1_jobs():
    assert "1 job will" in sw.rescore_message("E", "e", 1, 0, None)


def test_nothing_to_rescore_says_so():
    assert "No jobs" in sw.rescore_message("Europe TPM", "europe", 0, 0, 0.01)


# ── POST /settings/save ───────────────────────────────────────────────────────────────

_SYSTEM = '[basics]\nauto_ghost      = true\nauto_ghost_days = 60    # keep\n\n[ai]\napi_key = "sk-ant-api03-NOT-A-REAL-KEY-0000"\nmodel   = "claude-opus-5"\n'
_LENS = '[viability]\nenabled = true\nprompt  = """\nJudge this job.\n"""\neffort  = "low"\n'


@pytest.fixture
def saveable(config_file, tmp_path, monkeypatch):
    """A loadable two-file config app points at, plus a test client. Returns (canonical, lens).

    `_active_mtime` is reset because `_reload_if_stale` stats the files of the config it
    ALREADY holds — repointing `_config_path` at a brand-new file changes none of those, so
    without this the route would read the suite's ambient config and refuse every save as a
    stale-mtime conflict (which is exactly what it did).
    """
    canonical = config_file(_SYSTEM, lens=_LENS)
    monkeypatch.setattr(app, "_active_config", config.load_config(canonical))
    monkeypatch.setattr(app, "_active_mtime", 0.0)
    return canonical, tmp_path / "searches" / f"{TEST_SEARCH_ID}.toml"


@pytest.fixture
def client():
    app.app.config.update(TESTING=True)
    return app.app.test_client()


def _save(client, path, changes, *, search_id=None, confirm=None, mtime=...):
    body = {"search_id": search_id, "changes": changes, "confirm": confirm or {},
            "mtime": path.stat().st_mtime if mtime is ... else mtime}
    resp = client.post("/settings/save", json=body)
    return resp.status_code, resp.get_json()


def test_a_global_save_writes_exactly_one_line(saveable, client):
    canonical, _lens = saveable
    before = canonical.read_text()
    status, data = _save(client, canonical, {"basics.auto_ghost_days": "90"})
    assert status == 200 and data["changed"] == 1
    after = canonical.read_text()
    assert tomllib.loads(after)["basics"]["auto_ghost_days"] == 90
    # Everything else byte-identical, the EOL comment included — these files are documented
    # by their comments, and a writer that eats them makes the page unusable for real configs.
    changed = [(a, b) for a, b in zip(before.splitlines(), after.splitlines()) if a != b]
    assert len(changed) == 1 and "# keep" in changed[0][1]


def test_a_save_whose_mtime_is_stale_is_refused(saveable, client):
    canonical, _lens = saveable
    before = canonical.read_text()
    status, data = _save(client, canonical, {"basics.auto_ghost_days": "90"}, mtime=1.0)
    assert status == 409 and data["error"] == "stale"
    assert canonical.read_text() == before


def test_a_save_aimed_at_a_search_that_does_not_exist_is_a_404(saveable, client):
    canonical, _lens = saveable
    status, _ = _save(client, canonical, {"viability.effort": "high"}, search_id="nope")
    assert status == 404


def test_the_two_pinned_paths_are_refused_for_now(saveable, client):
    # They bind the open DB handle, its WAL files, the writer lock's identity and the
    # attachments directory. "Where should the data go" is a question, not a config edit.
    canonical, _lens = saveable
    before = canonical.read_text()
    status, data = _save(client, canonical, {"basics.db_path": "/tmp/elsewhere.db"})
    assert status == 400 and data["error"] == "uneditable"
    assert canonical.read_text() == before


def test_a_refused_field_blocks_the_whole_save(saveable, client):
    # One save is one file write; a partial application would leave the user unable to tell
    # which half landed.
    canonical, _lens = saveable
    before = canonical.read_text()
    status, _ = _save(client, canonical,
                      {"basics.auto_ghost_days": "90", "basics.fuzzy_desc_threshold": "5"})
    assert status == 400 and canonical.read_text() == before


def test_resetting_a_setting_removes_its_line(saveable, client):
    canonical, _lens = saveable
    status, data = _save(client, canonical, {"basics.auto_ghost_days": None})
    assert status == 200 and data["changed"] == 1
    assert "auto_ghost_days" not in tomllib.loads(canonical.read_text())["basics"]


def test_a_lens_save_writes_the_lens_file_not_the_canonical(saveable, client):
    # auto_skip rather than effort: effort feeds prompt_hash, so that one would (correctly)
    # stop at the re-score gate and prove nothing about which file gets written.
    canonical, lens = saveable
    before = canonical.read_text()
    status, _ = _save(client, lens, {"viability.auto_skip": True}, search_id=TEST_SEARCH_ID)
    assert status == 200
    assert tomllib.loads(lens.read_text())["viability"]["auto_skip"] is True
    assert canonical.read_text() == before


def test_an_untouched_form_writes_nothing(saveable, client):
    """Save every value the page rendered, unchanged — the single most likely real action."""
    canonical, _lens = saveable
    before = canonical.read_text()
    cfg = config.load_config(canonical)
    # Exactly what the page posts: every box's rendered contents, and "" for a credential —
    # whose box renders EMPTY, because posting its mask back would destroy the key.
    rendered = {r.field.dotted: ("" if r.field.kind == "secret" else r.display)
                for _sec, resolved in app._global_resolved(cfg) for r in resolved}
    status, data = _save(client, canonical, rendered)
    assert status == 200 and data["changed"] == 0
    assert canonical.read_text() == before


def test_a_masked_secret_reaching_the_route_is_refused(saveable, client):
    canonical, _lens = saveable
    before = canonical.read_text()
    status, data = _save(client, canonical,
                         {"ai.api_key": ss.mask_secret("sk-ant-api03-NOT-A-REAL-KEY-0000")})
    assert status == 400 and "masked" in data["message"]
    assert canonical.read_text() == before
    assert tomllib.loads(before)["ai"]["api_key"] == "sk-ant-api03-NOT-A-REAL-KEY-0000"


def test_the_settings_page_never_renders_a_credential(saveable, client):
    canonical, _lens = saveable
    body = client.get("/settings").get_data(as_text=True)
    assert client.get("/settings").status_code == 200
    assert "sk-ant-api03-NOT-A-REAL-KEY-0000" not in body


def test_a_scoring_change_is_gated_on_a_counted_confirmation(saveable, client, jobs_db):
    """A prompt edit stops, states the blast radius, and writes nothing until confirmed."""
    canonical, lens = saveable
    before = lens.read_text()
    status, data = _save(client, lens, {"viability.prompt": "Judge it differently.\n"},
                         search_id=TEST_SEARCH_ID)
    assert status == 409 and data["error"] == "rescore"
    assert data["searches"] == [TEST_SEARCH_ID]
    assert lens.read_text() == before          # refused means nothing written, not "write and warn"

    status, data = _save(client, lens, {"viability.prompt": "Judge it differently.\n"},
                         search_id=TEST_SEARCH_ID, confirm={"rescore": True})
    assert status == 200 and data["rescored"] == [TEST_SEARCH_ID]
    assert tomllib.loads(lens.read_text())["viability"]["prompt"] == "Judge it differently.\n"


def test_a_non_scoring_change_is_not_gated(saveable, client):
    # The gate asks the hash function rather than consulting a list of hash-affecting keys,
    # so the negative case is worth pinning too: a reject list is deliberately NOT hashed.
    canonical, lens = saveable
    status, _ = _save(client, lens, {"viability.reject_companies": "Acme\nGlobex"},
                      search_id=TEST_SEARCH_ID)
    assert status == 200


def test_a_lens_save_writes_the_declared_prompt_not_the_resume_folded_one(
        config_file, client, tmp_path, monkeypatch):
    """The `Search.own` trap, pinned directly.

    `_apply_resume` rewrites `[viability].prompt` in the EFFECTIVE config to fold the whole
    resume in. A save that read from there would write a prompt two to three times the length
    of the one in the file — a 5k-character setting replaced by a 13k-character blob that
    appears verbatim in no file anyone can edit, and a changed scoring hash to go with it.
    """
    (tmp_path / "cv.md").write_text("# CV\n" + "Ten years of things.\n" * 40)
    lens_text = ('[viability]\nenabled = true\nresume_file = "../cv.md"\n'
                 'prompt = """\nJudge this job.\n"""\n')
    canonical = config_file(_SYSTEM, lens=lens_text)
    monkeypatch.setattr(app, "_active_config", config.load_config(canonical))
    monkeypatch.setattr(app, "_active_mtime", 0.0)
    lens = tmp_path / "searches" / f"{TEST_SEARCH_ID}.toml"

    cfg = config.load_config(canonical)
    declared = cfg.searches[0].own["viability"]["prompt"]
    effective = cfg.searches[0].config["viability"]["prompt"]
    assert len(effective) > len(declared) * 2          # the premise this test rests on

    status, _ = _save(client, lens, {"viability.auto_skip": True}, search_id=TEST_SEARCH_ID)
    assert status == 200
    assert tomllib.loads(lens.read_text())["viability"]["prompt"] == declared


# ── a NEW Anthropic key is checked before it's written ────────────────────────────────────
def _anthropic_error(kind, status=None):
    """An instance of the SDK's own exception class, so the route's except clauses are tested
    against the real hierarchy (AuthenticationError IS an APIStatusError; get the order wrong
    and every rejection reads as 'try again').

    Made with `__new__` rather than the constructor, deliberately: the constructor wants an
    HTTP response object from whatever HTTP library this SDK version is built on — `httpx` in
    0.x, `httpx2` in 2.x — and importing either here would tie the test to one SDK major
    version (it did: CI installed 2.x and every one of these failed on `import httpx`). The
    code under test reads only the class and `status_code`."""
    exc = kind.__new__(kind)
    if status is not None:
        exc.status_code = status
    return exc


def _probe_raising(monkeypatch, exc):
    seen = []
    def probe(key):
        seen.append(key)
        if exc is not None:
            raise exc
    monkeypatch.setattr(app, "_anthropic_models_probe", probe)
    return seen


@pytest.mark.parametrize("make, says", [
    (lambda a: _anthropic_error(a.AuthenticationError, 401), "rejected that key"),
    (lambda a: _anthropic_error(a.PermissionDeniedError, 403), "won't let it be used"),
    (lambda a: _anthropic_error(a.APIConnectionError), "network problem"),
    (lambda a: _anthropic_error(a.InternalServerError, 500), "HTTP 500"),
])
def test_each_way_a_key_check_fails_gets_its_own_sentence(monkeypatch, make, says):
    import anthropic
    _probe_raising(monkeypatch, make(anthropic))
    assert says in app._anthropic_key_problem("sk-ant-x")


def test_an_accepted_key_is_no_problem(monkeypatch):
    _probe_raising(monkeypatch, None)
    assert app._anthropic_key_problem("sk-ant-x") is None


@pytest.mark.parametrize("path", ["ai.api_key", "descriptions.api_key"])
def test_a_rejected_new_key_is_not_written(saveable, client, monkeypatch, path):
    import anthropic
    canonical, _lens = saveable
    before = canonical.read_text()
    seen = _probe_raising(monkeypatch, _anthropic_error(anthropic.AuthenticationError, 401))
    status, data = _save(client, canonical, {path: "sk-ant-api03-MISTYPED"})
    assert status == 400 and "rejected that key" in data["message"]
    assert seen == ["sk-ant-api03-MISTYPED"]
    assert canonical.read_text() == before


def test_a_per_search_key_is_checked_too(saveable, client, monkeypatch):
    import anthropic
    _canonical, lens = saveable
    before = lens.read_text()
    _probe_raising(monkeypatch, _anthropic_error(anthropic.AuthenticationError, 401))
    status, _ = _save(client, lens, {"viability.api_key": "sk-ant-api03-MISTYPED"},
                      search_id=TEST_SEARCH_ID)
    assert status == 400 and lens.read_text() == before


def test_an_accepted_new_key_is_written(saveable, client, monkeypatch):
    canonical, _lens = saveable
    seen = _probe_raising(monkeypatch, None)
    status, _ = _save(client, canonical, {"ai.api_key": "sk-ant-api03-NEW-FAKE"})
    assert status == 200 and seen == ["sk-ant-api03-NEW-FAKE"]
    assert tomllib.loads(canonical.read_text())["ai"]["api_key"] == "sk-ant-api03-NEW-FAKE"


def test_only_a_new_key_costs_a_check(saveable, client, monkeypatch):
    """An untouched secret box posts empty (UNCHANGED) on every save of the tab, and a reset
    deletes the key: neither has anything to check, and checking on every save would put a
    network round-trip in front of changing auto_ghost_days."""
    canonical, _lens = saveable
    seen = _probe_raising(monkeypatch, None)
    _save(client, canonical, {"ai.api_key": "", "basics.auto_ghost_days": "90"})
    _save(client, canonical, {"ai.api_key": None})
    assert seen == []


# ── a NEW Apify token is checked, and brings its account's username with it ──────────────
def _apify_says(monkeypatch, answer):
    seen = []
    def fake(token):
        seen.append(token)
        return answer
    monkeypatch.setattr(app, "_apify_username", fake)
    return seen


def test_a_rejected_apify_token_is_not_written(saveable, client, monkeypatch):
    canonical, _lens = saveable
    before = canonical.read_text()
    _apify_says(monkeypatch, (None, "Apify rejected that token. Check you copied it."))
    status, data = _save(client, canonical, {"basics.api_token": "apify_api_MISTYPED"})
    assert status == 400 and "rejected" in data["message"]
    assert "Nothing was saved" in data["message"]
    assert canonical.read_text() == before


def test_an_unreachable_apify_writes_nothing_either(saveable, client, monkeypatch):
    canonical, _lens = saveable
    before = canonical.read_text()
    _apify_says(monkeypatch, (None, "Could not reach Apify (x). That is a network problem, "
                                    "not a problem with the token — nothing has been saved, "
                                    "so just try again."))
    status, data = _save(client, canonical, {"basics.api_token": "apify_api_FINE"})
    assert status == 400 and data["message"].count("saved") == 1   # not said twice
    assert canonical.read_text() == before


def test_a_token_for_another_account_brings_its_username(saveable, client, monkeypatch):
    """Token and username are one fact: ingest addresses tasks as `username~task`, so a new
    account's token beside the old name fetches nothing and says so only in a log."""
    canonical, _lens = saveable
    _apify_says(monkeypatch, ("newaccount", None))
    status, data = _save(client, canonical, {"basics.api_token": "apify_api_NEW"})
    assert status == 200 and data["changed"] == 2
    basics = tomllib.loads(canonical.read_text())["basics"]
    assert basics["api_token"] == "apify_api_NEW" and basics["username"] == "newaccount"
    assert "newaccount" in data["notice"]


def test_apify_wins_over_a_username_typed_in_the_same_save(saveable, client, monkeypatch):
    canonical, _lens = saveable
    _apify_says(monkeypatch, ("realname", None))
    _save(client, canonical, {"basics.api_token": "apify_api_NEW", "basics.username": "typo"})
    assert tomllib.loads(canonical.read_text())["basics"]["username"] == "realname"


def test_a_token_for_the_same_account_changes_only_the_token(saveable, client, monkeypatch):
    canonical, _lens = saveable
    _save(client, canonical, {"basics.username": "same"})
    _apify_says(monkeypatch, ("same", None))
    status, data = _save(client, canonical, {"basics.api_token": "apify_api_ROTATED"})
    assert status == 200 and data["changed"] == 1 and data["notice"] is None


def test_a_token_whose_account_apify_doesnt_name_is_still_saved(saveable, client, monkeypatch):
    canonical, _lens = saveable
    _save(client, canonical, {"basics.username": "kept"})
    _apify_says(monkeypatch, (None, app.APIFY_NO_USERNAME))
    status, data = _save(client, canonical, {"basics.api_token": "apify_api_NEW"})
    assert status == 200
    basics = tomllib.loads(canonical.read_text())["basics"]
    assert basics["api_token"] == "apify_api_NEW" and basics["username"] == "kept"
    assert "left as it was" in data["notice"]


def test_saving_a_token_forgets_the_task_list_read_with_the_old_one(saveable, client,
                                                                    monkeypatch):
    canonical, _lens = saveable
    monkeypatch.setitem(app._apify_memo, "catalog", "the old account's tasks")
    monkeypatch.setitem(app._apify_memo, "loaded_at", 1e12)
    _save(client, canonical, {"basics.api_token": "apify_api_NEW"})
    assert app._apify_memo["catalog"] is None and app._apify_memo["loaded_at"] == 0.0


def test_an_untouched_token_box_costs_no_check(saveable, client, monkeypatch):
    canonical, _lens = saveable
    seen = _apify_says(monkeypatch, ("x", None))
    _save(client, canonical, {"basics.api_token": "", "basics.auto_ghost_days": "90"})
    _save(client, canonical, {"basics.api_token": None})
    assert seen == []


def test_a_username_typed_to_match_the_token_needs_no_notice(saveable, client, monkeypatch):
    """Someone updating both fields correctly has nothing to be told."""
    canonical, _lens = saveable
    _apify_says(monkeypatch, ("both", None))
    status, data = _save(client, canonical,
                         {"basics.api_token": "apify_api_NEW", "basics.username": "both"})
    assert status == 200 and data["notice"] is None
    assert tomllib.loads(canonical.read_text())["basics"]["username"] == "both"

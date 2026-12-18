"""The settings page's two open-ended list editors: employer name corrections
(`[company_aliases]`) and, for a forked install, the job-board list (`[[aggregators]]`).

Neither is a catalogued field, so neither rides the per-tab save: their keys are the user's
own data rather than a fixed vocabulary, there is no form control to dirty-track, and each
row is its own decision. What they share with the save is the stance — a refusal writes
nothing, and the tests assert the bytes rather than the status code.
"""
import html.parser
import pathlib
import tomllib

import pytest

import app
import config
from conftest import TEST_SEARCH_ID


# ── The board-list text helpers (pure) ────────────────────────────────────────────────

_BOARDS = '''# The file's own banner, which belongs to no board.

[[aggregators]]
name = "Haystack"

  [[aggregators.extract]]
  host = "haystackapp.io"
  company_actual = ['<h1>(?P<value>[^<]+)</h1>']

# A note about the bare ones below.

[[aggregators]]
name = "Ladders"      # not yet inspected.

[[aggregators]]
name = "Remote Hunter"
# Worth knowing before you work this one's backlog: every posting is anonymized.
'''


def _spans(text=_BOARDS):
    return config.aggregator_entry_spans(text.splitlines(keepends=True))


def test_every_board_is_found_with_its_pattern_count():
    assert [(n, pc) for n, _a, _b, pc in _spans()] == [
        ("Haystack", 1), ("Ladders", 0), ("Remote Hunter", 0)]


def test_a_name_whose_eol_comment_contains_a_quote_still_parses():
    """The shipped file does exactly this, and the regex path got it wrong.

    `name = "Jobgether"  # … says only "a partner company"` — `_split_eol_comment` re-splits
    on the value's LAST quote, which lands inside the comment and hands back a name with half
    the prose attached. Parsing the span with tomllib is exact instead.
    """
    text = '[[aggregators]]\nname = "Jobgether"  # says only "a partner company" here.\n'
    assert [n for n, *_ in _spans(text)] == ["Jobgether"]


def test_a_boards_pattern_blocks_travel_with_it():
    # The reason this helper exists rather than reusing _toml_segments: that one splits on
    # every header and flattens `aggregators.extract` to the same base name, so it cannot tell
    # a board from one of the board's own pattern blocks.
    out, err = config.remove_aggregator_name(_BOARDS, "Haystack")
    assert err is None
    assert "haystackapp.io" not in out
    assert [a["name"] for a in tomllib.loads(out)["aggregators"]] == ["Ladders", "Remote Hunter"]


def test_removing_a_board_leaves_its_neighbours_patterns_alone():
    out, _ = config.remove_aggregator_name(_BOARDS, "Ladders")
    kept = tomllib.loads(out)["aggregators"]
    assert len(kept[0]["extract"]) == 1 and kept[0]["name"] == "Haystack"


def test_prose_beneath_a_board_goes_with_it_and_the_file_banner_never_does():
    # Prose between two boards is the first board's (the shipped file's note about Remote
    # Hunter's signal-to-noise sits beneath its entry); prose above the FIRST board is the
    # file's and belongs to nobody.
    out, _ = config.remove_aggregator_name(_BOARDS, "Remote Hunter")
    assert "every posting is anonymized" not in out
    assert "belongs to no board" in out


def test_a_group_heading_above_a_board_stays_behind():
    # Deliberate: it describes the group, not the entry, and deleting someone's explanation
    # would be worse than leaving a visible orphan.
    out, _ = config.remove_aggregator_name(_BOARDS, "Ladders")
    assert "A note about the bare ones below." in out


def test_removing_an_unknown_board_changes_nothing():
    out, err = config.remove_aggregator_name(_BOARDS, "Nope")
    assert out == _BOARDS and "isn't on the list" in err


def test_a_board_is_matched_the_way_the_app_matches_board_names():
    """normalize_org, never lower(). One entry covers every respelling, which is the point of
    the rule and why the shipped file says not to chase a feed's spelling changes."""
    for spelling in ("Remote Hunter", "RemoteHunter", "remotehunter", "REMOTE-HUNTER"):
        assert config.find_aggregator_entry(_BOARDS.splitlines(keepends=True), spelling)


def test_adding_a_respelling_of_an_existing_board_is_refused():
    out, err = config.add_aggregator_name(_BOARDS, "remote hunter")
    assert out == _BOARDS and "already on the list" in err and "Remote Hunter" in err


def test_adding_a_board_appends_a_dated_entry():
    out, err = config.add_aggregator_name(_BOARDS, "JobVortex")
    assert err is None
    assert [a["name"] for a in tomllib.loads(out)["aggregators"]][-1] == "JobVortex"
    assert "via the settings page" in out.splitlines()[-1]


def test_adding_an_empty_name_is_refused():
    assert config.add_aggregator_name(_BOARDS, "   ")[1] == "A board name is required."


def test_every_board_in_the_shipped_file_can_be_removed_cleanly():
    """The real file, every board in turn — the fork's whole purpose is deleting one of these."""
    text = (pathlib.Path(config.__file__).resolve().parent.parent
            / "aggregators.toml.DEFAULT").read_text(encoding="utf-8")
    base = {a["name"]: len(a.get("extract") or []) for a in tomllib.loads(text)["aggregators"]}
    for victim in base:
        out, err = config.remove_aggregator_name(text, victim)
        assert err is None, victim
        left = {a["name"]: len(a.get("extract") or []) for a in tomllib.loads(out)["aggregators"]}
        assert left == {k: v for k, v in base.items() if k != victim}, victim


# ── The loader seam ───────────────────────────────────────────────────────────────────

def test_a_candidate_board_list_is_read_instead_of_the_file(lens_config, tmp_path):
    """Threading `candidates` this far is what makes a board edit verify-before-write: the
    file is parsed in exactly one place, and verify_candidate has to reach it."""
    canonical = lens_config()
    (tmp_path / "aggregators.toml").write_text('[[aggregators]]\nname = "OnDisk"\n')
    cfg = config.load_config(canonical, {tmp_path / "aggregators.toml":
                                         '[[aggregators]]\nname = "Candidate"\n'})
    assert [a.name for a in cfg.aggregators] == ["Candidate"]


def test_a_candidate_counts_as_existing_even_before_the_file_does(lens_config, tmp_path):
    # So "fork the list and edit it" can be verified as one change rather than needing the
    # file on disk first.
    canonical = lens_config()
    assert not (tmp_path / "aggregators.toml").exists()
    cfg = config.load_config(canonical, {tmp_path / "aggregators.toml":
                                         '[[aggregators]]\nname = "Fresh"\n'})
    assert [a.name for a in cfg.aggregators] == ["Fresh"]


def test_the_snapshot_carries_the_board_names(lens_config, tmp_path):
    # Without this, expect_changed cannot express "the board list moved", so a config edit
    # that disturbed it would pass verification.
    canonical = lens_config()
    (tmp_path / "aggregators.toml").write_text('[[aggregators]]\nname = "Haystack"\n')
    snap = config.effective_snapshot(config.load_config(canonical))
    assert snap["aggregators"] == ["Haystack"]


# ── remove_company_alias ──────────────────────────────────────────────────────────────

_ALIASES = (
    '[ai]\n'
    'api_key = "sk-not-a-key"\n\n'
    '[company_aliases]\n'
    '"Amazon Web Services (AWS)" = "Amazon"\n'
    '"Sirius XM"                 = "Sirius XM Radio"\n'
    '"SiriusXM"                  = "Sirius XM Radio"\n\n'
    '[[tasks]]\n'
    'name = "x"\n'
)


# The same file without the lens stanza, for the tests that need a config the real loader
# will accept ([[tasks]] in the canonical is a hard error pointing at --splitlenses).
_ALIASES_SYSTEM = _ALIASES.replace('\n[[tasks]]\nname = "x"\n', "")


def _aliases(path):
    return tomllib.loads(path.read_text()).get("company_aliases", {})


def test_removing_an_alias_removes_exactly_that_one(config_file):
    p = config_file(_ALIASES)
    assert app.remove_company_alias("Sirius XM") == (True, None)
    assert _aliases(p) == {"Amazon Web Services (AWS)": "Amazon", "SiriusXM": "Sirius XM Radio"}


def test_removing_an_alias_that_is_not_there_is_a_quiet_no_op(config_file):
    p = config_file(_ALIASES)
    before = p.read_text()
    assert app.remove_company_alias("Nope") == (False, None)
    assert p.read_text() == before


def test_add_then_remove_leaves_the_file_byte_identical(config_file):
    """The round-trip that matters: these files are documented by their comments and their
    column alignment, and an editor that reflows them on every touch is one nobody will use."""
    p = config_file(_ALIASES)
    before = p.read_text()
    assert app.add_company_alias("AWS Elastic", "Amazon") == (True, None)
    assert p.read_text() != before
    assert app.remove_company_alias("AWS Elastic") == (True, None)
    assert p.read_text() == before


def test_removing_the_last_alias_takes_the_empty_table_with_it(config_file):
    # An empty [company_aliases] is valid and harmless, and reads as "there is something
    # here" on a page whose whole job is saying what is configured.
    p = config_file('[ai]\nmodel = "m"\n\n[company_aliases]\n"Only One" = "Thing"\n')
    assert app.remove_company_alias("Only One") == (True, None)
    text = p.read_text()
    assert "company_aliases" not in text
    assert tomllib.loads(text)["ai"]["model"] == "m"


def test_removing_an_alias_leaves_the_rest_of_the_file_alone(config_file):
    p = config_file(_ALIASES)
    app.remove_company_alias("Sirius XM")
    parsed = tomllib.loads(p.read_text())
    assert parsed["ai"]["api_key"] == "sk-not-a-key"
    assert parsed["tasks"][0]["name"] == "x"


def test_a_file_with_no_alias_table_is_not_an_error(config_file):
    p = config_file('[ai]\nmodel = "m"\n')
    before = p.read_text()
    assert app.remove_company_alias("Anything") == (False, None)
    assert p.read_text() == before


# ── The routes ────────────────────────────────────────────────────────────────────────

@pytest.fixture
def client():
    app.app.config.update(TESTING=True)
    return app.app.test_client()


@pytest.fixture
def listed(config_file, tmp_path, monkeypatch):
    """A loadable config with aliases and a FORKED board list. Returns (canonical, boards)."""
    canonical = config_file(_ALIASES_SYSTEM, lens='[viability]\nenabled = false\n')
    boards = tmp_path / "aggregators.toml"
    boards.write_text(_BOARDS, encoding="utf-8")
    monkeypatch.setattr(app, "_active_config", config.load_config(canonical))
    monkeypatch.setattr(app, "_active_mtime", 0.0)
    return canonical, boards


def _post(client, url, **body):
    resp = client.post(url, json=body)
    return resp.status_code, resp.get_json()


def test_the_route_adds_an_alias(listed, client):
    canonical, _boards = listed
    status, data = _post(client, "/settings/alias", action="add",
                         variant="Alphabet Inc.", canonical="Google")
    assert status == 200 and data["changed"] == 1
    assert _aliases(canonical)["Alphabet Inc."] == "Google"


def test_the_route_removes_an_alias(listed, client):
    canonical, _boards = listed
    status, data = _post(client, "/settings/alias", action="remove", variant="SiriusXM")
    assert status == 200
    # The message states the limit of what removal does, because that is the surprising part.
    assert "keep the corrected name" in data["message"]
    assert "SiriusXM" not in _aliases(canonical)


def test_the_route_refuses_an_alias_from_a_name_to_itself(listed, client):
    # What a mis-click on a prefilled form produces, and a no-op the ingest path would apply
    # forever.
    canonical, _boards = listed
    before = canonical.read_text()
    status, _ = _post(client, "/settings/alias", action="add",
                      variant="Acme Corp", canonical="acme  corp")
    assert status == 400 and canonical.read_text() == before


def test_the_route_refuses_repointing_an_alias_that_already_maps_elsewhere(listed, client):
    canonical, _boards = listed
    before = canonical.read_text()
    status, data = _post(client, "/settings/alias", action="add",
                         variant="Sirius XM", canonical="Somebody Else")
    assert status == 409 and "already maps to" in data["message"]
    assert canonical.read_text() == before


@pytest.mark.parametrize("body", [
    {"action": "add", "variant": "", "canonical": "X"},
    {"action": "add", "variant": "X"},
    {"action": "remove", "variant": "  "},
])
def test_the_alias_route_needs_both_names(listed, client, body):
    canonical, _boards = listed
    before = canonical.read_text()
    status, _ = _post(client, "/settings/alias", **body)
    assert status == 400 and canonical.read_text() == before


def test_the_board_route_adds_and_removes_for_a_forked_install(listed, client):
    _canonical, boards = listed
    status, _ = _post(client, "/settings/aggregators", action="add", name="JobVortex")
    assert status == 200
    assert "JobVortex" in [a["name"] for a in tomllib.loads(boards.read_text())["aggregators"]]
    status, data = _post(client, "/settings/aggregators", action="remove", name="Haystack")
    assert status == 200 and "1 extraction rule" in data["message"]
    assert [a["name"] for a in tomllib.loads(boards.read_text())["aggregators"]] == [
        "Ladders", "Remote Hunter", "JobVortex"]


def test_an_unforked_install_is_told_to_fork_first(config_file, client, tmp_path, monkeypatch):
    """A user's file replaces the shipped list WHOLESALE, so editing the shipped one is not a
    thing that exists — and the refusal has to say what forking costs, not just refuse."""
    canonical = config_file(_ALIASES_SYSTEM, lens='[viability]\nenabled = false\n')
    shipped = tmp_path / "aggregators.toml.DEFAULT"
    shipped.write_text('[[aggregators]]\nname = "Haystack"\n', encoding="utf-8")
    monkeypatch.setattr(app, "_active_config", config.load_config(canonical))
    monkeypatch.setattr(app, "_active_mtime", 0.0)
    status, data = _post(client, "/settings/aggregators", action="add", name="X")
    assert status == 409 and "own copy" in data["message"]
    assert shipped.read_text() == '[[aggregators]]\nname = "Haystack"\n'


def test_forking_from_the_page_produces_an_editable_list(config_file, client, tmp_path,
                                                         monkeypatch):
    canonical = config_file(_ALIASES_SYSTEM, lens='[viability]\nenabled = false\n')
    (tmp_path / "aggregators.toml.DEFAULT").write_text(_BOARDS, encoding="utf-8")
    monkeypatch.setattr(app, "_active_config", config.load_config(canonical))
    monkeypatch.setattr(app, "_active_mtime", 0.0)
    status, _ = _post(client, "/settings/aggregators/fork")
    assert status == 200 and (tmp_path / "aggregators.toml").exists()
    monkeypatch.setattr(app, "_active_mtime", 0.0)
    assert _post(client, "/settings/aggregators", action="add", name="JobVortex")[0] == 200


def test_a_duplicate_board_is_refused_with_the_file_untouched(listed, client):
    _canonical, boards = listed
    before = boards.read_text()
    status, data = _post(client, "/settings/aggregators", action="add", name="remote hunter")
    assert status == 400 and "already on the list" in data["message"]
    assert boards.read_text() == before


def test_removing_an_unknown_board_is_refused(listed, client):
    _canonical, boards = listed
    before = boards.read_text()
    assert _post(client, "/settings/aggregators", action="remove", name="Nope")[0] == 400
    assert boards.read_text() == before


def test_a_board_edit_keeps_a_backup(listed, client):
    _canonical, boards = listed
    _post(client, "/settings/aggregators", action="add", name="JobVortex")
    assert (boards.parent / "aggregators.toml.backup").read_text() == _BOARDS


# ── The buttons themselves ───────────────────────────────────────────────────────────────
# CLAUDE.md keeps markup out of the tests, and this is the exception that proves the rule:
# it asserts nothing about presentation, only that a click handler reaches the browser as a
# whole call. `onclick="fn(this, {{ x | tojson }})"` does not — `tojson` emits a literal `"`,
# which ENDS a double-quoted attribute, so the browser received `fn(this,` and the button
# silently did nothing. Three of them shipped that way (Remove on a correction, Remove on a
# board, and Move on a pinned path); every hand-check had counted occurrences in the HTML
# rather than parsing it, which is exactly what a real parser does differently.

class _Handlers(html.parser.HTMLParser):
    """Every `onclick` on the page, as the browser's own tokenizer sees it."""

    def __init__(self):
        super().__init__()
        self.found: list[str] = []

    def handle_starttag(self, tag, attrs):
        if oc := dict(attrs).get("onclick"):
            self.found.append(oc)


def _handlers(client) -> list[str]:
    p = _Handlers()
    p.feed(client.get("/settings").get_data(as_text=True))
    return p.found


def test_every_click_handler_survives_attribute_parsing(listed, client):
    handlers = _handlers(client)
    assert handlers, "no onclick handlers rendered — the page or the fixture changed"
    truncated = [h for h in handlers
                 if h.count("(") != h.count(")") or not h.rstrip().endswith(")")]
    assert truncated == []


def test_the_collection_buttons_carry_their_target_in_data_attributes(listed, client):
    """The positive half: a handler that takes no interpolated argument cannot be truncated
    by one, so the values have to arrive some other way — and they must arrive INTACT, which
    is the part a quote or an ampersand in an employer name would break."""
    # Added through the real writer rather than baked into the fixture, so the characters
    # that break attribute interpolation — `&`, which Jinja escapes, and `"`, which ends the
    # attribute — are carried the whole way: file -> loader -> template -> parser.
    assert _post(client, "/settings/alias", action="add",
                 variant='Prime Video & "MGM" Studios', canonical="Amazon")[0] == 200
    doc = client.get("/settings").get_data(as_text=True)

    class _Buttons(html.parser.HTMLParser):
        def __init__(self):
            super().__init__()
            self.rows: list[dict] = []

        def handle_starttag(self, tag, attrs):
            d = dict(attrs)
            if "removeAlias" in (d.get("onclick") or ""):
                self.rows.append(d)

    p = _Buttons()
    p.feed(doc)
    assert p.rows, "no Remove buttons rendered"
    for d in p.rows:
        assert d["onclick"] == "removeAlias(this)"
        assert d["data-variant"] and d["data-canonical"]
    assert 'Prime Video & "MGM" Studios' in [d["data-variant"] for d in p.rows]

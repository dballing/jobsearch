"""The comment-preserving TOML writer behind the editable settings page.

Why this is line-wise rather than parse-mutate-re-emit: in this project the comments ARE the
documentation, and a round-trip through a plain TOML library deletes every one of them. The
price is a scanner that has to understand the real shapes these files use — a multi-line
``\"\"\"`` prompt full of English prose, and a multi-line array for a reject-list — because a
one-line-at-a-time reader mistakes a sentence inside a prompt for an assignment, and replaces
the first line of a block while orphaning its body below. Both of those were real bugs, found
by round-tripping the repo's own files; `test_every_value_in_a_real_lens_file_round_trips` is
the regression test and the reason the writer is trusted at all.

The safety argument is NOT that this cannot mangle a file. It is that `verify_candidate` runs
the real loader on the result and compares key-for-key before anything is written.
"""
import tomllib
from pathlib import Path

import pytest

import config
from config import (ConfigError, assignment_spans, encode_toml_value, set_keys,
                    verify_candidate, write_config_atomically)

_REPO = Path(__file__).resolve().parent.parent
_Q3 = '"""'          # spelled out so this module's own docstrings stay readable

# A lens file with every shape the writer has to survive: an aligned `=` with an EOL comment,
# a commented-out assignment that is a NOTE rather than a setting, a multi-line array, and a
# prompt whose prose contains something that looks exactly like an assignment.
_LENS = f'''# Scoring for this search.
[viability]
enabled = true
model   = "claude-sonnet-5-5"   # override [ai].model
#auto_skip_confidence = "low"
reject_companies = [
     "Meta",
     "Initech",
 ]
reject_domains = ["join.com"]
prompt  = {_Q3}
I am a program manager. My old config had model = "claude-haiku-4-5" in it.
Second line: enabled = false is a sentence, not a setting.
{_Q3}

[labels]
dc = "DC/DMV"
'''


# ── assignment_spans: which lines is this key ─────────────────────────────────

def test_a_multiline_prompt_is_one_span_covering_the_whole_block():
    spans = {(s, k): (a, b) for s, k, a, b in assignment_spans(_LENS.splitlines(keepends=True))}
    a, b = spans[("viability", "prompt")]
    body = "".join(_LENS.splitlines(keepends=True)[a:b])
    assert body.count(_Q3) == 2, "the span must cover both delimiters"
    assert "Second line" in body


def test_an_assignment_inside_a_prompt_is_not_a_key():
    """The bug a one-line-at-a-time scanner has. `model = "claude-haiku-4-5"` appears inside
    the prompt prose; reading it as a key would make a later edit rewrite a sentence."""
    keys = [(s, k) for s, k, _a, _b in assignment_spans(_LENS.splitlines(keepends=True))]
    assert keys.count(("viability", "model")) == 1
    assert ("viability", "enabled") in keys and keys.count(("viability", "enabled")) == 1


def test_a_commented_out_assignment_is_not_live():
    """`#auto_skip_confidence = "low"` in a real lens file is the user's note about what the
    default is, not a setting. Treating it as live would make "set this key" rewrite a
    comment instead of adding a line."""
    keys = [k for _s, k, _a, _b in assignment_spans(_LENS.splitlines(keepends=True))]
    assert "auto_skip_confidence" not in keys


def test_a_multiline_array_is_one_span():
    spans = {(s, k): (a, b) for s, k, a, b in assignment_spans(_LENS.splitlines(keepends=True))}
    a, b = spans[("viability", "reject_companies")]
    assert b - a == 4, "open bracket, two entries, close bracket"


def test_a_bracket_inside_a_string_does_not_end_the_array():
    """Quote-aware counting. A naive scan stops at the `]` inside the entry and orphans the
    rest of the array below the replacement — a file that no longer parses."""
    text = '[viability]\nreject_companies = [\n  "Foo [Bar]",\n  "Baz",\n]\nenabled = true\n'
    spans = {(s, k): (a, b) for s, k, a, b in assignment_spans(text.splitlines(keepends=True))}
    assert spans[("viability", "reject_companies")] == (1, 5)
    assert ("viability", "enabled") in spans


# ── encode_toml_value ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("value", [
    True, False, 0, 42, -3, 0.85, 1.0, "", "plain", "with spaces",
    'has "quotes"', "has\\backslash", "trailing space ", "#hash", "a = b",
    [], ["one"], ["one", "two", "three"], ["with \"quote\""],
    "multi\nline", "multi\nline\n", "\nleading newline", "ends with quote\"",
    "line\nwith = sign\nand [brackets]",
])
def test_every_encoded_value_round_trips_through_tomllib(value):
    parsed = tomllib.loads(f"[t]\nk = {encode_toml_value(value)}\n")["t"]["k"]
    assert parsed == value, f"{value!r} encoded to {encode_toml_value(value)!r}"


def test_a_triple_quote_inside_a_value_cannot_close_the_block():
    value = f"before {_Q3} after"
    assert tomllib.loads(f"[t]\nk = {encode_toml_value(value)}\n")["t"]["k"] == value


def test_a_multiline_value_uses_a_block_rather_than_an_escaped_one_liner():
    """A 5,000-character prompt emitted as one escaped string is valid TOML and unreadable,
    and these files are still meant to be editable by hand."""
    assert encode_toml_value("a\nb").startswith(_Q3)


def test_a_newline_terminated_block_needs_no_continuation_backslash():
    """Both forms yield the right value, so this is about the TEXT: every prompt in these
    files ends in a newline, and appending a line-continuation `\\` to one would put a stray
    backslash line into a file people still edit by hand. The `\\` is for the other case."""
    assert encode_toml_value("a\nb\n") == f'{_Q3}\na\nb\n{_Q3}'
    assert encode_toml_value("a\nb") == f'{_Q3}\na\nb\\\n{_Q3}'
    # Built outside the f-string: a backslash inside an f-string's braces is 3.12+ syntax, and
    # 3.11 is the supported floor (it wouldn't even collect this file — CI found it).
    encoded = encode_toml_value("a\nb")
    assert tomllib.loads(f"k = {encoded}")["k"] == "a\nb"


def test_a_bool_is_not_encoded_as_an_integer():
    """`isinstance(True, int)` is True in Python, so the bool check must come first — or
    `enabled = true` is written as `enabled = 1` and TOML types it as a number."""
    assert encode_toml_value(True) == "true" and encode_toml_value(1) == "1"


def test_a_short_list_is_inline_and_a_longer_one_is_one_per_line():
    """Matching the style these files already use, so re-writing a list you didn't change
    doesn't collapse six lines into one and show up as a diff nobody asked for."""
    assert encode_toml_value(["only"]) == '["only"]'
    assert "\n" in encode_toml_value(["a", "b"])


# ── set_keys: replace ─────────────────────────────────────────────────────────

def test_replacing_a_value_keeps_its_alignment_and_eol_comment():
    out = set_keys(_LENS, {("viability", "model"): encode_toml_value("claude-opus-5-5")})
    line = next(l for l in out.splitlines() if l.startswith("model"))
    assert line == 'model   = "claude-opus-5-5"   # override [ai].model'


def test_replacing_a_block_replaces_all_of_it():
    out = set_keys(_LENS, {("viability", "prompt"): encode_toml_value("new prompt")})
    assert tomllib.loads(out)["viability"]["prompt"] == "new prompt"
    assert "Second line" not in out, "the old block's body was orphaned below the new value"


def test_replacing_a_multiline_array_replaces_all_of_it():
    out = set_keys(_LENS, {("viability", "reject_companies"): encode_toml_value(["Globex"])})
    assert tomllib.loads(out)["viability"]["reject_companies"] == ["Globex"]
    assert "Initech" not in out


def test_a_comment_above_a_replaced_key_survives():
    out = set_keys(_LENS, {("viability", "enabled"): "false"})
    assert out.splitlines()[0] == "# Scoring for this search."


def test_everything_outside_the_edit_is_byte_identical():
    out = set_keys(_LENS, {("viability", "enabled"): "false"})
    was, now = _LENS.splitlines(), out.splitlines()
    differing = [i for i, (a, b) in enumerate(zip(was, now)) if a != b]
    assert len(was) == len(now) and differing == [3 - 1]   # the `enabled` line only


def test_a_comment_moves_above_when_the_new_value_is_a_block():
    """A comment cannot ride on the opening line of a block — it would become part of the
    string. Moving it up keeps something the user wrote; dropping it would not."""
    out = set_keys(_LENS, {("viability", "model"): encode_toml_value("a\nb")})
    assert tomllib.loads(out)["viability"]["model"] == "a\nb"
    assert "# override [ai].model" in out
    lines = out.splitlines()
    assert lines[lines.index("# override [ai].model") + 1].startswith("model")


# ── set_keys: insert, create, delete ──────────────────────────────────────────

def test_a_new_key_joins_its_siblings_rather_than_landing_past_the_prompt():
    """After the last SINGLE-LINE assignment. In a real lens file the last assignment in
    [viability] is a 48-line prompt block, so "after the last" would drop a new key below a
    wall of prose, nowhere near the short keys it belongs with."""
    out = set_keys(_LENS, {("viability", "auto_skip"): "true"})
    assert tomllib.loads(out)["viability"]["auto_skip"] is True
    lines = out.splitlines()
    assert lines.index("auto_skip = true") > lines.index("enabled = true")
    assert lines.index("auto_skip = true") < lines.index("I am a program manager. My old "
                                                         'config had model = "claude-haiku-4-5" in it.')


def test_a_new_key_lands_after_the_last_short_key_not_after_a_block():
    """The multi-line array and the prompt both come after `reject_domains` in the fixture;
    a new key belongs with the scalars, not between a block and its neighbours."""
    out = set_keys(_LENS, {("viability", "effort"): encode_toml_value("medium")})
    lines = out.splitlines()
    assert lines[lines.index('effort = "medium"') - 1] == 'reject_domains = ["join.com"]'


def test_a_stanza_whose_only_assignment_is_a_block_still_accepts_a_new_key():
    """The fallback. Nothing single-line to sit after, so the new key goes at the end rather
    than nowhere — a silently dropped edit would be the worst outcome here."""
    text = f'[viability]\nprompt  = {_Q3}\nonly a block\n{_Q3}\n'
    out = set_keys(text, {("viability", "enabled"): "true"})
    assert tomllib.loads(out)["viability"] == {"prompt": "only a block\n", "enabled": True}


def test_inserting_does_not_disturb_the_users_commented_note():
    out = set_keys(_LENS, {("viability", "auto_skip_confidence"): encode_toml_value("medium")})
    assert tomllib.loads(out)["viability"]["auto_skip_confidence"] == "medium"
    assert '#auto_skip_confidence = "low"' in out


def test_a_key_in_a_stanza_that_does_not_exist_creates_the_stanza():
    out = set_keys("[basics]\ndb_path = \"jobs.db\"\n", {("ai", "model"): '"m"'})
    assert tomllib.loads(out) == {"basics": {"db_path": "jobs.db"}, "ai": {"model": "m"}}


def test_a_key_in_an_empty_stanza_lands_under_its_header():
    out = set_keys("[basics]\n[ai]\n", {("basics", "db_path"): '"x.db"'})
    assert tomllib.loads(out)["basics"] == {"db_path": "x.db"}


def test_deleting_removes_the_assignment_and_nothing_else():
    out = set_keys(_LENS, {("viability", "model"): None})
    v = tomllib.loads(out)["viability"]
    assert "model" not in v and v["enabled"] is True
    assert "# override [ai].model" not in out, "the EOL comment belonged to that line"


def test_deleting_a_block_removes_the_whole_block():
    out = set_keys(_LENS, {("viability", "prompt"): None})
    assert "prompt" not in tomllib.loads(out)["viability"]
    assert "Second line" not in out


def test_deleting_an_absent_key_is_a_no_op():
    assert set_keys(_LENS, {("viability", "nope"): None}) == _LENS


def test_several_keys_at_once_stay_consistent():
    """Edits are applied highest-line-first so earlier indices stay valid. Applied in file
    order instead, replacing a 40-line prompt with a 2-line one shifts every span below it."""
    out = set_keys(_LENS, {("viability", "enabled"): "false",
                           ("viability", "prompt"): encode_toml_value("short"),
                           ("viability", "reject_domains"): encode_toml_value(["a.com"])})
    v = tomllib.loads(out)["viability"]
    assert (v["enabled"], v["prompt"], v["reject_domains"]) == (False, "short", ["a.com"])


def test_an_array_of_tables_key_is_refused_rather_than_guessed():
    """A lens file has `name` once per [[tasks]] entry. Keying spans by (stanza, key) keeps
    only the LAST, so "set the feed label" would edit whichever entry came last and silently
    leave the others — hence a refusal, with `within=` as the way to mean one entry."""
    text = '[[tasks]]\nname = "a"\n[[tasks]]\nname = "b"\n'
    with pytest.raises(ConfigError, match="array of tables"):
        set_keys(text, {("tasks", "name"): '"c"'})


def test_within_confines_the_edit_to_one_entry():
    text = '[[tasks]]\nname = "a"\n[[tasks]]\nname = "b"\n'
    out = set_keys(text, {("tasks", "name"): '"c"'}, within=(2, 4))
    assert [t["name"] for t in tomllib.loads(out)["tasks"]] == ["a", "c"]


def test_crlf_line_endings_are_preserved():
    text = "[basics]\r\ndb_path = \"a.db\"\r\n"
    out = set_keys(text, {("basics", "uploads_dir"): '"up"'}, nl="\r\n")
    assert "\n" not in out.replace("\r\n", "") and tomllib.loads(out)["basics"]["uploads_dir"] == "up"


# ── against the repo's own files ──────────────────────────────────────────────

@pytest.mark.parametrize("name", ["config.toml.DEFAULT", "search.toml.DEFAULT",
                                  "config.toml.example", "aggregators.toml.DEFAULT"])
def test_every_value_in_a_shipped_file_round_trips(name):
    """Read each value, write it straight back, and require the FILE to come out byte-
    identical. This is the test that found both scanner bugs — the orphaned array tail and a
    multi-line string gaining a newline (which for a prompt means changing the scoring hash).
    """
    orig = (_REPO / name).read_text(encoding="utf-8")
    for stanza, body in tomllib.loads(orig).items():
        if not isinstance(body, dict) or stanza in ("company_aliases", "labels"):
            continue
        for key, value in body.items():
            out = set_keys(orig, {(stanza, key): encode_toml_value(value)})
            assert out == orig, f"{name}: re-writing {stanza}.{key} unchanged altered the file"


def test_every_value_in_a_real_lens_file_round_trips():
    """The same property for the shape that actually bit: a hand-written lens file, with its
    aligned comments, its multi-line array and its long prompt."""
    for stanza, body in tomllib.loads(_LENS).items():
        for key, value in body.items():
            assert set_keys(_LENS, {(stanza, key): encode_toml_value(value)}) == _LENS, \
                f"re-writing {stanza}.{key} unchanged altered the file"


# ── verify_candidate ──────────────────────────────────────────────────────────

def _install(tmp_path) -> Path:
    (tmp_path / "searches").mkdir(exist_ok=True)
    (tmp_path / "searches" / "tpm.toml").write_text(
        '[viability]\nprompt = "p"\n', encoding="utf-8")
    p = tmp_path / "config.toml"
    p.write_text('[basics]\napi_token = "t"\nauto_ghost_days = 60\n\n[[searches]]\n'
                 'search_id = "tpm"\nsearch_config_file = "searches/tpm.toml"\n',
                 encoding="utf-8")
    return p


def test_an_edit_that_changes_only_what_was_declared_is_accepted(tmp_path):
    p = _install(tmp_path)
    cand = set_keys(p.read_text(), {("basics", "auto_ghost_days"): "90"})
    ok, msg = verify_candidate(p, {p: cand}, {"shared.auto_ghost_days"})
    assert ok, msg


def test_an_edit_that_moves_an_undeclared_key_is_refused(tmp_path):
    """The guard that makes a hand-rolled writer safe: a bug that mangled an unrelated key,
    dropped a search or re-ordered a list is caught here rather than discovered later."""
    p = _install(tmp_path)
    cand = set_keys(p.read_text(), {("basics", "auto_ghost_days"): "90"})
    ok, msg = verify_candidate(p, {p: cand}, {"shared.auto_ghost"})
    assert not ok and "auto_ghost_days" in msg


def test_a_semantic_error_is_caught_before_writing(tmp_path):
    """Not just a syntax error — the whole loader runs, so the tier split, the search_id
    charset and a missing resume_file are all refusals rather than a config that won't load."""
    p = _install(tmp_path)
    ok, msg = verify_candidate(p, {p: p.read_text() + '\n[viability]\nprompt = "x"\n'}, set())
    assert not ok and "per-search file" in msg


def test_a_lens_candidate_is_verified_too(tmp_path):
    p = _install(tmp_path)
    lens = tmp_path / "searches" / "tpm.toml"
    ok, msg = verify_candidate(p, {lens: '[ai]\nmodel = "x"\n'}, set())
    assert not ok and "search file holds only" in msg


def test_verify_writes_nothing_whatever_it_decides(tmp_path):
    p = _install(tmp_path)
    lens = tmp_path / "searches" / "tpm.toml"
    before = {f: f.read_text() for f in (p, lens)}
    verify_candidate(p, {p: "garbage ="}, set())
    verify_candidate(p, {lens: '[viability]\nprompt = "other"\n'}, {"tpm.viability.prompt"})
    assert {f: f.read_text() for f in (p, lens)} == before


def test_the_snapshot_ignores_the_resume_folded_prompt(tmp_path):
    """`_apply_resume` rewrites `config["viability"]["prompt"]` to fold the resume in, so a
    snapshot built from `Search.config` would differ between two loads of identical files and
    make every save look like it changed the prompt. The snapshot reads the declared side."""
    p = _install(tmp_path)
    (tmp_path / "searches" / "tpm.toml").write_text(
        '[viability]\nprompt = "p"\nresume_file = "cv.md"\n', encoding="utf-8")
    (tmp_path / "searches" / "cv.md").write_text("Ten years of things.\n", encoding="utf-8")
    snap = config.effective_snapshot(config.load_config(p))
    assert snap["tpm.viability.prompt"] == "p"


# ── write_config_atomically ───────────────────────────────────────────────────

def test_the_previous_file_is_kept_as_a_gitignored_backup(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text("old\n", encoding="utf-8")
    assert write_config_atomically(p, "new\n") is None
    assert p.read_text() == "new\n"
    assert (tmp_path / "config.toml.backup").read_text() == "old\n"


def test_the_backup_suffix_is_one_gitignore_covers():
    """`.backup` is in .gitignore; the obvious `.bak` is NOT — and these files hold API
    tokens, so the difference is whether a credential becomes stageable."""
    ignored = (_REPO / ".gitignore").read_text(encoding="utf-8").split()
    assert "*.backup" in ignored and "*.bak" not in ignored


def test_no_temp_file_is_left_behind(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text("old\n", encoding="utf-8")
    write_config_atomically(p, "new\n")
    assert not list(tmp_path.glob("*.tmp"))


# ── Quoted keys ───────────────────────────────────────────────────────────────────────
# The open-ended maps in this app hold keys with spaces — `"Amazon Web Services (AWS)"` in
# [company_aliases], a feed label in [labels] — and the quoted form is the only way to write
# one. A bare-key-only pattern made those invisible to assignment_spans, so set_keys INSERTED
# a second line for a key that was already there and emitted a file tomllib refuses to parse.
# Silently, because nothing re-read the result. All four directions are pinned.

_QUOTED = '[company_aliases]\n"Sirius XM" = "Sirius XM Radio"\nFoo = 1\n'


def test_a_quoted_key_is_seen_as_an_assignment():
    spans = config.assignment_spans(_QUOTED.splitlines(keepends=True))
    assert ("company_aliases", "Sirius XM", 1, 2) in spans


def test_a_quoted_key_is_reported_by_its_logical_name():
    # Callers name a key the way they'd say it, not the way the file spells it — otherwise
    # every caller has to know whether this particular file used single or double quotes.
    keys = [k for _s, k, _a, _b in config.assignment_spans(_QUOTED.splitlines(keepends=True))]
    assert keys == ["Sirius XM", "Foo"]


def test_updating_a_quoted_key_replaces_it_rather_than_duplicating_it():
    out = config.set_keys(_QUOTED, {("company_aliases", "Sirius XM"): '"SiriusXM Radio"'})
    assert tomllib.loads(out)["company_aliases"] == {"Sirius XM": "SiriusXM Radio", "Foo": 1}
    assert out.count("Sirius XM") == 1


def test_updating_a_quoted_key_keeps_the_files_own_spelling():
    # Re-rendering the key would restyle a line the user didn't ask to restyle.
    out = config.set_keys("[t]\n'single' = 1\n", {("t", "single"): "2"})
    assert out == "[t]\n'single' = 2\n"


def test_deleting_a_quoted_key_removes_its_line():
    out = config.set_keys(_QUOTED, {("company_aliases", "Sirius XM"): None})
    assert tomllib.loads(out)["company_aliases"] == {"Foo": 1}


def test_inserting_a_key_that_needs_quoting_gets_them():
    out = config.set_keys(_QUOTED, {("company_aliases", "Amazon Web Services (AWS)"): '"Amazon"'})
    assert tomllib.loads(out)["company_aliases"]["Amazon Web Services (AWS)"] == "Amazon"
    assert '"Amazon Web Services (AWS)" = "Amazon"' in out


def test_inserting_a_bare_safe_key_stays_bare():
    out = config.set_keys(_QUOTED, {("company_aliases", "Bar"): "2"})
    assert "\nBar = 2\n" in out and '"Bar"' not in out


@pytest.mark.parametrize("key,expected", [
    ("plain", "plain"), ("with-dash_1", "with-dash_1"),
    ("has space", '"has space"'), ("dot.ted", '"dot.ted"'), ("", '""'),
])
def test_render_toml_key_quotes_only_what_it_must(key, expected):
    assert config.render_toml_key(key) == expected


# ── Arrays of tables: editing ONE entry ───────────────────────────────────────────────────
# `[[tasks]]` is the first collection edited per-entry rather than per-key, which is the thing
# `set_keys`'s `within=` was built for. The tests below pin the two properties that make that
# safe: an edit cannot reach outside the entry it was given, and the entry's boundary is
# computed rather than assumed.

_FEEDS = '''[viability]
enabled = true
prompt = """
Some prose that happens to contain a line that looks like a stanza:
[labels]
and a line that looks like an assignment: name = "not a key"
"""

[[tasks]]
name  = "alpha"
label = "dc"

# A note about beta, which sits beneath the entry it describes.
[[tasks]]
name  = "beta"
label = "nyc"
schedule_name = ["one", "two"]

[[tasks]]
name = "gamma"

[labels]
dc = "Washington DC"
'''


def _feeds(text=_FEEDS):
    return config.table_entry_spans(text.splitlines(keepends=True), "tasks")


def test_every_feed_is_found_in_order():
    assert [e.get("name") for e, _a, _b in _feeds()] == ["alpha", "beta", "gamma"]


def test_a_prompt_that_looks_like_a_stanza_is_not_one():
    """The reason `header_lines` goes through `assignment_spans` instead of matching a regex.

    A viability prompt is user-written prose in the same file as `[[tasks]]`, and this one
    contains both a bracketed word on its own line and a `name =` line. Either would cut the
    file up wrongly: the fake `[labels]` would end a span early, and the fake assignment would
    register as a key. Both sit INSIDE a triple-quoted value, which is the one fact that
    settles it.
    """
    assert len(_feeds()) == 3
    heads = config.header_lines(_FEEDS.splitlines(keepends=True))
    assert [name for _i, name, _arr in heads] == ["viability", "tasks", "tasks", "tasks",
                                                  "labels"]


def test_the_last_feeds_span_stops_at_the_label_map():
    """The bound that the aggregator version never needed and this one cannot do without.

    `aggregators.toml` holds nothing after its boards, so "run to the next [[aggregators]] or
    to end of file" was sufficient there. A lens file ends with `[labels]`, so the same rule
    would put the label map inside the last feed — and removing that feed would silently take
    the label names with it.
    """
    _entry, _start, end = _feeds()[-1]
    assert "".join(_FEEDS.splitlines(keepends=True)[end:]).lstrip().startswith("[labels]")
    out, err = config.delete_table_entry(_FEEDS, "tasks", 2)
    assert err is None
    assert tomllib.loads(out)["labels"] == {"dc": "Washington DC"}
    assert [t["name"] for t in tomllib.loads(out)["tasks"]] == ["alpha", "beta"]


def test_a_sub_table_travels_with_its_entry():
    """`[[aggregators.extract]]` belongs inside its board — the same rule, generalised."""
    text = ('[[aggregators]]\nname = "A"\n\n  [[aggregators.extract]]\n  host = "a.com"\n\n'
            '[[aggregators]]\nname = "B"\n')
    out, err = config.delete_table_entry(text, "aggregators", 0)
    assert err is None and "extract" not in out
    assert [a["name"] for a in tomllib.loads(out)["aggregators"]] == ["B"]


def test_editing_the_middle_feed_leaves_its_neighbours_byte_identical():
    out, err = config.set_table_entry(_FEEDS, "tasks", 1, {"label": "ny"})
    assert err is None
    parsed = tomllib.loads(out)["tasks"]
    assert [t["name"] for t in parsed] == ["alpha", "beta", "gamma"]
    assert parsed[1]["label"] == "ny" and parsed[0]["label"] == "dc"
    # The lines of entries 0 and 2, and the prompt, come through untouched.
    assert 'name  = "alpha"' in out and 'name = "gamma"' in out
    assert 'name = "not a key"' in out


def test_a_new_key_lands_inside_the_entry_it_was_given():
    """`within=` has to bound the INSERT, not just the replace.

    Without that, a key absent from entry #2 is inserted after the last assignment of any
    `tasks` entry in the file — which is entry #3 here, so `./ingest.sh` would read it as a
    setting on the wrong feed. Nothing about the resulting file looks wrong.
    """
    out, err = config.set_table_entry(_FEEDS, "tasks", 1, {"fuzzy_dedup": False})
    assert err is None
    parsed = tomllib.loads(out)["tasks"]
    assert parsed[1]["fuzzy_dedup"] is False
    assert "fuzzy_dedup" not in parsed[0] and "fuzzy_dedup" not in parsed[2]


def test_deleting_a_key_keeps_the_entry_boundary_honest():
    """A deletion inside the span moves every line below it, `hi` included.

    Delete one key and add another in the same call: if `hi` isn't adjusted, the insert's
    bound is one line too long and can reach past the entry.
    """
    out, err = config.set_table_entry(_FEEDS, "tasks", 1,
                                      {"label": None, "exclude_ats_duplicates": True})
    assert err is None
    parsed = tomllib.loads(out)["tasks"]
    assert "label" not in parsed[1] and parsed[1]["exclude_ats_duplicates"] is True
    assert parsed[2] == {"name": "gamma"}


def test_a_stale_index_is_refused_rather_than_editing_the_wrong_feed():
    """The guard that makes an index-addressed write safe on a page that may be out of date.

    The page sends the position it rendered AND the name it saw there. A file edited in the
    meantime fails loudly; without this, the write lands on whichever feed now occupies that
    slot — the quietest possible wrong answer.
    """
    out, err = config.set_table_entry(_FEEDS, "tasks", 1, {"label": "x"},
                                      expect_name="alpha")
    assert out == _FEEDS
    assert "not 'alpha'" in err and "reload" in err.lower()
    out, err = config.delete_table_entry(_FEEDS, "tasks", 7, expect_name="beta")
    assert out == _FEEDS and "no entry #8" in err


def test_a_new_entry_joins_its_siblings_not_the_end_of_the_file():
    out = config.append_table_entry(_FEEDS, "tasks",
                                    {"name": "delta", "label": "sf"},
                                    comment="# Added 2026-12-18 via the settings page.")
    parsed = tomllib.loads(out)
    assert [t["name"] for t in parsed["tasks"]] == ["alpha", "beta", "gamma", "delta"]
    # It must land ABOVE [labels], or the label map would end up inside the new entry.
    # `rindex`, because the decoy `[labels]` inside the prompt comes first — which is the
    # fixture doing its job rather than a quirk of the assertion.
    assert out.index('name = "delta"') < out.rindex("[labels]")
    assert parsed["labels"] == {"dc": "Washington DC"}
    assert "# Added 2026-12-18 via the settings page." in out


def test_the_provenance_comment_rides_the_name_line_not_the_header():
    """Above the header it would belong to the PREVIOUS entry's span (prose below an entry
    describes it), so removing the feed before this one would delete this one's note."""
    out = config.append_table_entry("", "tasks", {"name": "solo"}, comment="# why")
    assert 'name = "solo"  # why' in out
    assert "# why" not in out.split("name")[0]


def test_an_array_of_tables_without_within_is_refused_not_guessed():
    """Spelled out because the failure it prevents is invisible: `set_keys` keyed by
    (stanza, key) would keep only the LAST `name`, so "rename the feed" would rename whichever
    entry came last and leave the others alone."""
    with pytest.raises(config.ConfigError) as e:
        config.set_keys(_FEEDS, {("tasks", "name"): '"x"'})
    assert "array of tables" in str(e.value) and "within=" in str(e.value)


# ── An emptied stanza is not content ──────────────────────────────────────────────────────

def test_removing_the_last_key_can_take_the_stanza_with_it():
    text = '[viability]\nenabled = true\n\n[labels]\ndc = "Washington DC"\n'
    gone = config.set_keys(text, {("labels", "dc"): None})
    assert tomllib.loads(gone)["labels"] == {}      # valid, inert, and reads as "something"
    tidied = config.strip_empty_stanza(gone, "labels")
    assert "labels" not in tomllib.loads(tidied)
    assert tidied == '[viability]\nenabled = true\n'


def test_a_stanza_that_still_holds_something_is_left_alone():
    text = '[labels]\ndc = "DC"\nnyc = "NY"\n'
    assert config.strip_empty_stanza(config.set_keys(text, {("labels", "dc"): None}),
                                     "labels") == '[labels]\nnyc = "NY"\n'


def test_stripping_keeps_the_comments_around_it_and_is_a_no_op_when_absent():
    text = '# banner\n\n[labels]\n\n[viability]\nenabled = true\n'
    out = config.strip_empty_stanza(text, "labels")
    assert out == '# banner\n\n[viability]\nenabled = true\n'
    assert config.strip_empty_stanza(out, "labels") == out


def test_deleting_a_multi_line_value_keeps_the_entry_boundary_honest():
    """Why the replace loop adjusts `hi` as it goes, which a one-line deletion cannot show.

    Removing a four-line array shifts everything below it up by four, and the stale `hi` is
    then four lines too generous — far enough to take in the NEXT entry's assignments. The
    insert's "after the last single-line assignment in range" then lands inside that entry, so
    `./ingest.sh` reads the new setting on the wrong feed. The file is valid TOML and nothing
    about it looks wrong.
    """
    text = '''[[tasks]]
name = "alpha"
schedule_name = [
  "one",
  "two",
]

[[tasks]]
name = "beta"
label = "nyc"
'''
    out, err = config.set_table_entry(text, "tasks", 0,
                                     {"schedule_name": None, "fuzzy_dedup": False})
    assert err is None
    first, second = tomllib.loads(out)["tasks"]
    assert first == {"name": "alpha", "fuzzy_dedup": False}
    assert second == {"name": "beta", "label": "nyc"}


def test_a_candidate_stands_in_for_a_file_that_does_not_exist_yet(tmp_path, monkeypatch):
    """What makes verify-before-write possible for a CREATE.

    The loader checks a lens file exists before parsing it. Without the candidate exemption,
    a create could never be verified — the manifest names a file the writer has deliberately
    not written yet — forcing it to either skip verification or write first and check
    afterwards, which is exactly the window the stance exists to close.
    """
    import pathlib, shutil
    repo = pathlib.Path(config.__file__).resolve().parent.parent
    for name in ("config.toml.DEFAULT", "search.toml.DEFAULT", "aggregators.toml.DEFAULT"):
        shutil.copy(repo / name, tmp_path / name)
    (tmp_path / "searches").mkdir()
    (tmp_path / "searches" / "a.toml").write_text('[viability]\nenabled = false\n')
    canonical = tmp_path / "config.toml"
    base = ('[basics]\n[[searches]]\nsearch_id = "a"\nsearch_name = "a"\n'
            'search_config_file = "searches/a.toml"\n')
    canonical.write_text(base)
    new_lens = tmp_path / "searches" / "b.toml"
    candidate = base + config.manifest_entry_text("b", "b", "searches/b.toml")

    ok, why = config.verify_candidate(canonical, {canonical: candidate,
                                                  new_lens: config.new_lens_text("b")},
                                      {"searches"})
    assert ok, why
    assert not new_lens.exists()            # verification wrote nothing

    # And the check still bites when the file is genuinely absent rather than pending.
    ok, why = config.verify_candidate(canonical, {canonical: candidate}, {"searches"})
    assert not ok and "config file not found" in why

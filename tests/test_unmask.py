"""Unmasking an aggregator posting from a pasted URL.

Aggregators (Haystack, Ladders, …) repost under their own name and hide the employer.
The URL that reveals it cannot be discovered automatically — see lib/unmask.py for the
routes that were tried and why each is closed — so the user pastes it and the server does
the parsing. These tests cover that parsing, the host allow-list, and the config that
drives both, entirely offline: the only networked function is fetch_page, and it is stubbed.

tests/fixtures/haystack_job.html is a real saved Haystack page, so the shipped patterns are
exercised against the markup they were written for rather than a hand-made imitation.
"""
import os
import pathlib
import re
import sqlite3

import pytest

import app
import unmask
import viability
from config import (AGGREGATORS_SHIPPED, ConfigError, parse_aggregator_file,
                    parse_aggregators)

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "haystack_job.html"
HAYSTACK_HTML = FIXTURE.read_text(encoding="utf-8")

# The patterns that ship in aggregators.toml.DEFAULT, kept here verbatim so a change to
# either has to be a deliberate change to both.
COMPANIES_LINK = r'<a href="/companies/[^"]*"[^>]*>(?P<value>[^<]+)</a>'
TITLE_AT = r'<title>[^<]*? at (?P<value>[^<|]+?)\s*\|\s*Haystack</title>'


def _aggs(*entries):
    return parse_aggregators(list(entries), "test")


def _haystack(*patterns):
    return _aggs({"name": "Haystack",
                  "extract": [{"host": "haystackapp.io",
                               "company_actual": list(patterns) or [COMPANIES_LINK]}]})


def _rule(*patterns):
    return _haystack(*patterns)[0].extracts[0]


# ── Extraction against the real page ─────────────────────────────────────────────────

def test_shipped_patterns_both_find_the_employer():
    """The two patterns read the employer from different parts of the page (a structural
    link and the <title>). Both must work, because they are each other's fallback."""
    for pat in (COMPANIES_LINK, TITLE_AT):
        res = unmask.extract_fields(HAYSTACK_HTML, _rule(pat))
        assert res["company_actual"].value == "Human Interest"


def test_patterns_that_agree_collapse_to_one_value():
    res = unmask.extract_fields(HAYSTACK_HTML, _rule(COMPANIES_LINK, TITLE_AT))
    field = res["company_actual"]
    assert field.agreed is True
    assert field.value == "Human Interest"
    assert len(field.candidates) == 2        # both ran; the second was not skipped


def test_a_list_falls_through_when_the_first_pattern_misses():
    """The fallback half of a pattern list: a site change that breaks one selector must not
    take the lookup down while another still matches."""
    dead = r'<div class="not-here">(?P<value>[^<]+)</div>'
    res = unmask.extract_fields(HAYSTACK_HTML, _rule(dead, COMPANIES_LINK))
    assert res["company_actual"].value == "Human Interest"
    assert [c.source for c in res["company_actual"].candidates] == ["pattern 2"]


def test_disagreeing_patterns_refuse_to_pick_one():
    """The cross-check half. If one pattern starts matching the wrong element, the caller
    must get both candidates and auto-fill nothing — a silently wrong employer is the
    failure this whole feature is trying to avoid."""
    wrong = r'<title>(?P<value>Apply[^<|]+?) at [^<|]+\|'   # grabs the job title instead
    res = unmask.extract_fields(HAYSTACK_HTML, _rule(COMPANIES_LINK, wrong))
    field = res["company_actual"]
    assert field.agreed is False
    assert field.value is None                      # nothing to pre-fill
    assert len(field.candidates) == 2               # but both are reported for the user
    assert "Human Interest" in [c.value for c in field.candidates]


def test_agreement_ignores_punctuation_and_case():
    """Compared through viability.normalize_org, so formatting differences between two
    sources don't nag the user about a conflict that isn't one."""
    a = unmask.FieldResult(candidates=(unmask.Candidate("Human Interest", "pattern 1"),
                                       unmask.Candidate("human-interest", "pattern 2")))
    assert a.agreed is True
    b = unmask.FieldResult(candidates=(unmask.Candidate("Human Interest", "pattern 1"),
                                       unmask.Candidate("Human Interest, Inc.", "pattern 2")))
    assert b.agreed is False        # a real granularity split still surfaces


def test_captured_value_is_cleaned():
    """Captures come out of raw HTML, so entities and stray tags are routine."""
    html = '<b class="x">  Moody&#39;s   <i>Analytics</i> </b>'
    rule = _rule(r'<b class="x">(?P<value>.*?)</b>')
    assert unmask.extract_fields(html, rule)["company_actual"].value == "Moody's Analytics"


# ── Built-in fallbacks (for a host with no configured pattern) ───────────────────────

def _bare_rule():
    return _aggs({"name": "X", "extract": [{"host": "x.test"}]})[0].extracts[0]


def test_builtin_jsonld_fallback():
    html = ('<script type="application/ld+json">'
            '{"@type":"JobPosting","hiringOrganization":{"name":"Globex"}}</script>')
    res = unmask.extract_fields(html, _bare_rule())
    assert res["company_actual"].value == "Globex"
    assert res["company_actual"].candidates[0].source == "built-in: JSON-LD"


def test_builtin_jsonld_ignores_a_non_jobposting_block():
    """Haystack's own JSON-LD describes Haystack (an Organization), not the posting — taking
    it would name the aggregator we are trying to see past."""
    html = '<script type="application/ld+json">{"@type":"Organization","name":"Haystack"}</script>'
    assert "company_actual" not in unmask.extract_fields(html, _bare_rule())


def test_builtin_jsonld_survives_a_malformed_block():
    html = ('<script type="application/ld+json">{nope</script>'
            '<script type="application/ld+json">'
            '{"@type":"JobPosting","hiringOrganization":{"name":"Globex"}}</script>')
    assert unmask.extract_fields(html, _bare_rule())["company_actual"].value == "Globex"


def test_builtin_title_fallback_on_the_real_page():
    res = unmask.extract_fields(HAYSTACK_HTML, _bare_rule())
    assert res["company_actual"].value == "Human Interest"


def test_builtin_title_takes_the_last_at():
    """Job titles contain " at " far more often than employer names do."""
    html = "<title>Engineer at Scale at Globex | Someboard</title>"
    assert unmask.extract_fields(html, _bare_rule())["company_actual"].value == "Globex"


@pytest.mark.parametrize("html", ["", "<html></html>", "<title>No separator here</title>",
                                  "not html at all", "<title></title>"])
def test_no_candidates_means_no_guess(html):
    assert unmask.extract_fields(html, _bare_rule()) == {}


def test_a_configured_pattern_that_matches_suppresses_the_builtins():
    """The built-ins are a safety net for an unwritten rule, not a vote against one the user
    deliberately wrote — otherwise every Haystack lookup would 'disagree' with its own
    <title> fallback."""
    res = unmask.extract_fields(HAYSTACK_HTML, _rule(COMPANIES_LINK))
    assert [c.source for c in res["company_actual"].candidates] == ["pattern 1"]


# ── Host resolution ──────────────────────────────────────────────────────────────────

def test_exact_host_matches():
    agg, rule = unmask.rule_for_host("https://haystackapp.io/jobs/x", _haystack())
    assert (agg.name, rule.host) == ("Haystack", "haystackapp.io")


def test_parent_block_covers_a_subdomain():
    assert unmask.rule_for_host("https://us.haystackapp.io/jobs/x", _haystack())[1].host \
        == "haystackapp.io"


def test_a_more_specific_block_wins_over_its_parent():
    """An aggregator operating several country sites may need different extraction on each."""
    aggs = _aggs({"name": "Haystack", "extract": [
        {"host": "haystackapp.io", "company_actual": COMPANIES_LINK},
        {"host": "us.haystackapp.io", "company_actual": TITLE_AT},
    ]})
    assert unmask.rule_for_host("https://us.haystackapp.io/j", aggs)[1].host == "us.haystackapp.io"
    assert unmask.rule_for_host("https://haystackapp.io/j", aggs)[1].host == "haystackapp.io"


def test_host_match_is_anchored_at_a_label_boundary():
    """"haystackapp.io" must never catch "nothaystackapp.io" — the same rule, for the same
    reason, as viability.matched_reject_domain."""
    assert unmask.rule_for_host("https://nothaystackapp.io/j", _haystack()) == (None, None)


def test_unknown_host_and_no_aggregators():
    assert unmask.rule_for_host("https://example.com/j", _haystack()) == (None, None)
    assert unmask.rule_for_host("https://haystackapp.io/j", ()) == (None, None)


# ── The URL guard ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("url, expect", [
    ("", "Paste the aggregator URL"),
    ("http://haystackapp.io/jobs/x", "Only https"),
    ("https://example.com/jobs/x", "isn't a configured aggregator"),
    # The likeliest mistake: pasting back the LinkedIn posting, which is exactly the page
    # that does NOT name the employer.
    ("https://www.linkedin.com/jobs/view/4501829374", "isn't a configured aggregator"),
])
def test_refused_urls(url, expect):
    with pytest.raises(unmask.UnmaskError) as exc:
        unmask.fetch_and_extract(url, _haystack())
    assert expect in str(exc.value)


def test_fetch_and_extract_reads_the_page(monkeypatch):
    monkeypatch.setattr(unmask, "fetch_page", lambda url, timeout=None: HAYSTACK_HTML)
    out = unmask.fetch_and_extract("https://haystackapp.io/jobs/x", _haystack())
    assert out["aggregator"] == "Haystack"
    assert out["host"] == "haystackapp.io"
    assert out["fields"]["company_actual"].value == "Human Interest"


# ── Config parsing ───────────────────────────────────────────────────────────────────

def test_name_only_entry_is_valid():
    """Useful on its own: it drives the badge, the filter and the scorer's job-board check
    even for an aggregator we can't (or haven't yet) unmasked."""
    aggs = _aggs({"name": "Jobgether"})
    assert (aggs[0].name, aggs[0].extracts) == ("Jobgether", ())


def test_absent_list_is_fine():
    assert parse_aggregators(None, "t") == ()
    assert parse_aggregators([], "t") == ()


def test_a_lone_extract_table_is_accepted():
    """TOML writes a single sub-table as [aggregators.extract], not [[aggregators.extract]];
    both spellings mean the same thing to a reader, so both are accepted."""
    aggs = _aggs({"name": "X", "extract": {"host": "x.test", "company_actual": COMPANIES_LINK}})
    assert aggs[0].extracts[0].host == "x.test"


def test_host_is_normalized():
    aggs = _aggs({"name": "X", "extract": [{"host": "  HaystackApp.IO.  "}]})
    assert aggs[0].extracts[0].host == "haystackapp.io"


@pytest.mark.parametrize("entry, expect", [
    ({}, "missing a non-empty name"),
    ({"name": "X", "extract": [{"company_actual": COMPANIES_LINK}]}, "missing a non-empty host"),
    ({"name": "X", "extract": [{"host": "x.test", "salary": COMPANIES_LINK}]}, "unknown extract field"),
    ({"name": "X", "extract": [{"host": "x.test", "company_actual": "(unclosed"}]}, "invalid regex"),
    ({"name": "X", "extract": [{"host": "x.test", "company_actual": "(.+)"}]}, "missing the (?P<value>"),
    ({"name": "X", "extract": [{"host": "x.test", "company_actual": []}]}, "non-empty list"),
    ({"name": "X", "extract": [{"host": "a.test"}, {"host": "a.test"}]}, "duplicate extract host"),
])
def test_malformed_config_is_a_loud_error(entry, expect):
    """Caught at load, not at paste time: a rule that can never fire should break startup,
    not go quietly missing until someone wonders why a lookup finds nothing."""
    with pytest.raises(ConfigError) as exc:
        parse_aggregators([entry], "cfg")
    assert expect in str(exc.value)


def test_duplicate_aggregator_name_is_rejected():
    with pytest.raises(ConfigError, match="duplicate aggregator name"):
        parse_aggregators([{"name": "X"}, {"name": "x"}], "cfg")


def test_aggregators_must_be_an_array():
    with pytest.raises(ConfigError, match="array of tables"):
        parse_aggregators({"name": "X"}, "cfg")


def shipped_aggregators():
    """The boards exactly as `aggregators.toml.DEFAULT` ships them.

    Read through the real `parse_aggregator_file`, not a hand-rolled tomllib call, so this
    exercises the same path the app takes — including the stray-key check that catches a
    fork having dragged half of config.toml along with it.
    """
    root = pathlib.Path(__file__).resolve().parent.parent
    return parse_aggregator_file(root / AGGREGATORS_SHIPPED)


def test_shipped_aggregator_file_parses_and_validates():
    """aggregators.toml.DEFAULT is the shared record of which boards are known and how to
    unmask them, and unlike config.toml.example it is READ by every install — a stale
    pattern here is a broken rule handed to everyone on their next pull, not just to new
    users."""
    aggs = shipped_aggregators()
    assert any(a.name == "Haystack" and a.extracts for a in aggs), \
        "the shipped file should carry Haystack's extraction patterns, not just its name"
    # And those shipped patterns must still work on the saved page.
    rule = next(e for a in aggs if a.name == "Haystack" for e in a.extracts)
    assert unmask.extract_fields(HAYSTACK_HTML, rule)["company_actual"].value == "Human Interest"


def test_every_shipped_pattern_compiles_against_the_fixture_safely():
    """A pattern that matches nothing is allowed (sites change); one that explodes is not."""
    for pat in (COMPANIES_LINK, TITLE_AT):
        re.compile(pat, re.S | re.I).search(HAYSTACK_HTML)


# ── The scorer's job-board union ─────────────────────────────────────────────────────

def test_configured_aggregator_counts_as_a_job_board():
    """Without this, unmasking makes a posting score WORSE: the override would render as
    "RealCo (posted via Haystack)", the staffing-arrangement phrasing that
    _SCORING_INPUT_VERSION v11/v15 deliberately removed."""
    assert viability.is_job_board("Haystack") is False            # not in the built-in list
    assert viability.is_job_board("Haystack", ["Haystack"]) is True
    assert viability.is_job_board("haystack.io", ["Haystack"]) is True   # normalized both sides
    assert viability.is_job_board("Ladders") is True              # built-in baseline still works
    assert viability.is_job_board("Acme Corp", ["Haystack"]) is False


def test_job_board_union_changes_what_the_scorer_sees():
    job = {"title": "T", "company": "Haystack", "company_actual": "Human Interest"}
    assert "(posted via Haystack)" in viability.build_score_message(job)
    assert "(posted via" not in viability.build_score_message(job, job_boards=["Haystack"])
    assert "Human Interest" in viability.build_score_message(job, job_boards=["Haystack"])


def test_adding_an_aggregator_does_not_restage_every_score():
    """Mirrors the reject-list rule (tests/test_reject_domains.py): hashing this would mark
    all ~39k jobs stale just to add one aggregator, and it can only affect a job that already
    carries an override — which is already flagged for rescoring."""
    base = {"viability": {"prompt": "p", "enabled": True}}
    with_aggs = {**base, "aggregators": [{"name": "Haystack"}]}
    assert viability.scoring_hash_for_config(base) == viability.scoring_hash_for_config(with_aggs)


# ── The "masked employer" filter ─────────────────────────────────────────────────────

def test_masked_filter_selects_only_un_overridden_aggregator_postings(sample_app_db):
    names = app._masked_company_keys()
    assert names, "the test config configures aggregators"
    where, params = app.build_where("", "all", masked=True, masked_names=names)
    conn = _db()
    rows = {r[0] for r in conn.execute(f"SELECT job_id FROM jobs {where}", params)}
    conn.close()
    # ln_masked is a Haystack posting with no override; cs_mem1 is a Ladders posting that
    # already has company_actual set, so the badge/filter must leave it alone.
    assert "ln_masked" in rows
    assert "cs_mem1" not in rows


def test_masked_filter_with_no_aggregators_matches_nothing():
    """An empty IN () is invalid SQL, and silently dropping the clause would show the whole
    table under a filter the user believes is narrowing it."""
    where, params = app.build_where("", "all", masked=True, masked_names=frozenset())
    assert "1 = 0" in where


def test_masked_filter_is_off_by_default():
    on, _ = app.build_where("", "all", masked=True,
                            masked_names=frozenset({"haystack"}))
    off, _ = app.build_where("", "all")
    # Pin against the clause the filter ACTUALLY emits, taken from the on-case, so this can't
    # go vacuous again if the SQL is rewritten.
    assert "COALESCE(company_actual, company)" in on
    assert "COALESCE(company_actual, company)" not in off


def test_index_renders_with_the_masked_filter(sample_app_db):
    resp = app.app.test_client().get("/?masked=1")
    assert resp.status_code == 200


# ── The route ────────────────────────────────────────────────────────────────────────

def _post(url_value):
    return app.app.test_client().post("/job/ln_masked/unmask", data={"url": url_value})


def test_route_returns_the_employer(sample_app_db, monkeypatch):
    monkeypatch.setattr(unmask, "fetch_page", lambda url, timeout=None: HAYSTACK_HTML)
    resp = _post("https://haystackapp.io/jobs/x")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["aggregator"] == "Haystack"
    assert body["fields"]["company_actual"]["value"] == "Human Interest"
    assert body["fields"]["company_actual"]["agreed"] is True


def test_route_writes_nothing(sample_app_db, monkeypatch):
    """The lookup only reports. Saving stays with /job/<id>/company_actual so a wrong
    extraction costs a glance, not a silent bad override."""
    monkeypatch.setattr(unmask, "fetch_page", lambda url, timeout=None: HAYSTACK_HTML)
    _post("https://haystackapp.io/jobs/x")
    conn = sqlite3.connect(os.environ["JOBSEARCH_DB"])
    row = conn.execute("SELECT company_actual FROM jobs WHERE job_id='ln_masked'").fetchone()
    conn.close()
    assert row[0] is None


def test_route_refuses_a_non_aggregator_host(sample_app_db):
    resp = _post("https://www.linkedin.com/jobs/view/4501829374")
    assert resp.status_code == 400
    assert "isn't a configured aggregator" in resp.get_json()["error"]


def test_route_reports_a_page_that_names_nobody(sample_app_db, monkeypatch):
    monkeypatch.setattr(unmask, "fetch_page", lambda url, timeout=None: "<html>nothing</html>")
    resp = _post("https://haystackapp.io/jobs/x")
    assert resp.status_code == 422
    assert "Nothing recognizable" in resp.get_json()["error"]


def test_route_404s_on_an_unknown_job(sample_app_db):
    resp = app.app.test_client().post("/job/nope/unmask",
                                      data={"url": "https://haystackapp.io/jobs/x"})
    assert resp.status_code == 404


# ── Title extraction ─────────────────────────────────────────────────────────────────
# Haystack retitles roles (a job fed as "Creative Project Manager" is "Senior Creative
# Project Manager" on its own page), and the title is one of the things the scorer reads —
# so the employer is not the only thing worth lifting off these pages.

H1 = r'<h1[^>]*>(?P<value>[^<]+)</h1>'
TITLE_PREFIXED = r'<title[^>]*>[^<]*?Auto Apply:\s*(?P<value>.+)\s+at\s+[^<|]+\|\s*Haystack</title>'


def _haystack_fields(**patterns):
    """An aggregator whose extract block carries exactly the given field patterns."""
    return next(e for a in _aggs({"name": "Haystack",
                                  "extract": [{"host": "haystackapp.io", **patterns}]})
                for e in a.extracts)


def test_title_is_extracted_from_the_real_page():
    rule = _haystack_fields(title_actual=[H1])
    assert unmask.extract_fields(HAYSTACK_HTML, rule)["title_actual"].value == \
        "Senior Technical Program Manager"


def test_both_shipped_title_patterns_agree_on_the_real_page():
    """The two read the title from different parts of the page, so agreement is a genuine
    cross-check rather than one pattern quoted twice."""
    rule = _haystack_fields(title_actual=[H1, TITLE_PREFIXED])
    fr = unmask.extract_fields(HAYSTACK_HTML, rule)["title_actual"]
    assert [c.value for c in fr.candidates] == ["Senior Technical Program Manager"] * 2
    assert fr.agreed and fr.value == "Senior Technical Program Manager"


def test_the_title_pattern_splits_on_the_LAST_at():
    """The greedy `.+` matters: plenty of job titles contain " at ", and splitting on the
    first one would silently truncate the role name."""
    html = '<title>Apply with Auto Apply: Engineer at Scale at Acme Corp | Haystack</title>'
    rule = _haystack_fields(title_actual=[TITLE_PREFIXED])
    assert unmask.extract_fields(html, rule)["title_actual"].value == "Engineer at Scale"


def test_company_and_title_come_back_together():
    """One fetch, every field the config knows how to read — the point of 'extract info'
    rather than 'extract employer'."""
    rule = _haystack_fields(company_actual=[COMPANIES_LINK], title_actual=[H1])
    got = unmask.extract_fields(HAYSTACK_HTML, rule)
    assert {k: v.value for k, v in got.items()} == {
        "company_actual": "Human Interest",
        "title_actual": "Senior Technical Program Manager",
    }


def test_disagreeing_title_patterns_offer_both_and_auto_fill_nothing():
    rule = _haystack_fields(title_actual=[H1, r'<h2[^>]*>(?P<value>[^<]+)</h2>'])
    fr = unmask.extract_fields(HAYSTACK_HTML, rule)["title_actual"]
    assert fr.agreed is False and fr.value is None
    assert {c.value for c in fr.candidates} == {"Senior Technical Program Manager",
                                                "Quick overview"}


def test_jsonld_title_is_the_builtin_fallback():
    """Used only when nothing is configured — a safety net for a site we have no rule for."""
    html = ('<script type="application/ld+json">'
            '{"@type":"JobPosting","title":"Staff Platform Engineer",'
            '"hiringOrganization":{"name":"RealCo"}}</script>')
    rule = _haystack_fields()
    got = unmask.extract_fields(html, rule)
    assert got["title_actual"].value == "Staff Platform Engineer"
    assert got["title_actual"].candidates[0].source == "built-in: JSON-LD"
    assert got["company_actual"].value == "RealCo"


def test_the_page_title_is_NOT_a_builtin_title_source():
    """Deliberate: the <title> head carries whatever chrome the site prepends ("Apply with
    Auto Apply: …"), and a title with a plausible prefix glued on is worse than no
    suggestion — the user has to notice it to reject it. The employer, taken from the other
    side of " at ", is unaffected and still falls back."""
    rule = _haystack_fields()
    got = unmask.extract_fields(HAYSTACK_HTML, rule)
    assert "title_actual" not in got
    assert got["company_actual"].value == "Human Interest"


def test_a_configured_title_pattern_suppresses_the_jsonld_builtin():
    html = ('<script type="application/ld+json">{"@type":"JobPosting",'
            '"title":"Something Else"}</script><h1>Senior Technical Program Manager</h1>')
    rule = _haystack_fields(title_actual=[H1])
    fr = unmask.extract_fields(html, rule)["title_actual"]
    assert fr.value == "Senior Technical Program Manager"
    assert [c.source for c in fr.candidates] == ["pattern 1"]


def test_shipped_file_extracts_the_title_too():
    """A title rule that rots in the shipped file is a broken rule handed out, same as a
    company rule."""
    aggs = shipped_aggregators()
    rule = next(e for a in aggs if a.name == "Haystack" for e in a.extracts)
    assert "title_actual" in rule.patterns
    assert unmask.extract_fields(HAYSTACK_HTML, rule)["title_actual"].value == \
        "Senior Technical Program Manager"


def test_route_returns_every_extracted_field(sample_app_db, monkeypatch):
    monkeypatch.setattr(unmask, "fetch_page", lambda url, timeout=None: HAYSTACK_HTML)
    fields = _post("https://haystackapp.io/jobs/x").get_json()["fields"]
    assert fields["title_actual"]["value"] == "Senior Technical Program Manager"
    assert fields["company_actual"]["value"] == "Human Interest"


# ── Fan-out across aggregator siblings ───────────────────────────────────────────────
# One job arrives through an aggregator several times; every copy hides the same employer
# behind the same name, so finding out who is hiring should clear the whole group's masked
# rows rather than leaving each duplicate to be pasted separately.

def _db():
    """A raw connection with the app's SQL helpers registered.

    build_where's masked clause calls normalize_org() in SQL (so Python and SQLite compare
    aggregator names identically — see app.register_sql_helpers), which means any connection
    its output runs against needs them."""
    conn = sqlite3.connect(os.environ["JOBSEARCH_DB"])
    conn.row_factory = sqlite3.Row
    return app.register_sql_helpers(conn)


def _company_actual(conn, job_id):
    row = conn.execute("SELECT company_actual FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    return row["company_actual"]


def _set_company(job_id, value):
    return app.app.test_client().post(f"/job/{job_id}/company_actual",
                                      data={"company_actual": value})


def test_unmasking_fans_out_to_the_same_aggregators_siblings(sample_app_db):
    assert _set_company("ln_masked", "Human Interest").status_code == 204
    conn = _db()
    try:
        assert _company_actual(conn, "ln_masked") == "Human Interest"
        assert _company_actual(conn, "ln_masked_dupe") == "Human Interest"
    finally:
        conn.close()


def test_the_fanned_out_row_is_flagged_for_rescoring(sample_app_db):
    """A sibling's stored score was computed against "Haystack" as the employer, so it is
    just as stale as the row the user edited."""
    _set_company("ln_masked", "Human Interest")
    conn = _db()
    try:
        rows = conn.execute(
            "SELECT needs_rescored FROM job_search_state WHERE job_id = 'ln_masked_dupe'"
        ).fetchall()
        assert rows and all(r["needs_rescored"] == 1 for r in rows)
    finally:
        conn.close()


def test_the_fanned_out_row_records_where_the_value_came_from(sample_app_db):
    """A value that appeared without the user touching that row has to be explainable from
    its own history."""
    _set_company("ln_masked", "Human Interest")
    conn = _db()
    try:
        hist = conn.execute(
            "SELECT history FROM job_search_state WHERE job_id = 'ln_masked_dupe'"
        ).fetchone()["history"]
    finally:
        conn.close()
    assert "copied from ln_masked" in hist
    assert "Human Interest" in hist


def test_clearing_takes_the_value_back_off_the_siblings(sample_app_db):
    _set_company("ln_masked", "Human Interest")
    assert _set_company("ln_masked", "").status_code == 204
    conn = _db()
    try:
        assert _company_actual(conn, "ln_masked") is None
        assert _company_actual(conn, "ln_masked_dupe") is None
    finally:
        conn.close()


def test_a_siblings_own_answer_is_never_clobbered(sample_app_db):
    """An existing override is somebody's deliberate call — the fan-out fills gaps, it does
    not overwrite decisions."""
    conn = _db()
    try:
        conn.execute("UPDATE jobs SET company_actual = 'Someone Else' "
                     "WHERE job_id = 'ln_masked_dupe'")
        conn.commit()
    finally:
        conn.close()
    _set_company("ln_masked", "Human Interest")
    conn = _db()
    try:
        assert _company_actual(conn, "ln_masked_dupe") == "Someone Else"
    finally:
        conn.close()


def test_clearing_leaves_a_sibling_holding_a_different_value_alone(sample_app_db):
    """Only the rows carrying exactly the value being removed are taken back, so clearing
    can't sweep away an answer that was never this one's."""
    _set_company("ln_masked", "Human Interest")
    conn = _db()
    try:
        conn.execute("UPDATE jobs SET company_actual = 'Someone Else' "
                     "WHERE job_id = 'ln_masked_dupe'")
        conn.commit()
    finally:
        conn.close()
    _set_company("ln_masked", "")
    conn = _db()
    try:
        assert _company_actual(conn, "ln_masked") is None
        assert _company_actual(conn, "ln_masked_dupe") == "Someone Else"
    finally:
        conn.close()


def test_fan_out_does_not_cross_into_a_real_employers_row(sample_app_db):
    """The narrowing that makes this safe: a fuzzy group can hold the employer's own ATS
    posting or a different aggregator's repost, which are distinct postings that merely
    matched. Only rows labelled with the SAME aggregator are near-certainly one listing."""
    conn = _db()
    try:
        # Put a genuine (non-aggregator) posting in the same group.
        conn.execute("INSERT INTO jobs (job_id, title, company, canonical_id, job_url, raw) "
                     "VALUES ('ats_real', 'Staff TPM', 'Human Interest', 'ln_masked', 'u', '{}')")
        conn.commit()
    finally:
        conn.close()
    _set_company("ln_masked", "Human Interest")
    conn = _db()
    try:
        assert _company_actual(conn, "ats_real") is None
    finally:
        conn.close()


def test_fan_out_does_not_cross_between_two_different_aggregators(sample_app_db):
    conn = _db()
    try:
        conn.execute("INSERT INTO jobs (job_id, title, company, canonical_id, job_url, raw) "
                     "VALUES ('ld_dupe', 'Staff TPM', 'Ladders', 'ln_masked', 'u', '{}')")
        conn.commit()
    finally:
        conn.close()
    _set_company("ln_masked", "Human Interest")
    conn = _db()
    try:
        assert _company_actual(conn, "ld_dupe") is None
    finally:
        conn.close()


def test_an_ungrouped_aggregator_posting_fans_out_to_nobody(sample_app_db):
    conn = _db()
    try:
        before = conn.execute(
            "SELECT COUNT(*) c FROM jobs WHERE company_actual IS NOT NULL").fetchone()["c"]
    finally:
        conn.close()
    _set_company("ln_masked_dupe", "Human Interest")   # a member, whose group root is masked
    conn = _db()
    try:
        after = conn.execute(
            "SELECT COUNT(*) c FROM jobs WHERE company_actual IS NOT NULL").fetchone()["c"]
        # Root + member are both Haystack, so this one DOES fan out — upward, to the root.
        assert after == before + 2
        assert _company_actual(conn, "ln_masked") == "Human Interest"
    finally:
        conn.close()


def test_a_non_aggregator_job_still_sets_only_itself(sample_app_db):
    """Fan-out is strictly an aggregator affordance. A correction to a real employer's name
    stays on the row it was typed into — that would be a much broader feature."""
    _set_company("ln_root", "Acme Corporation")
    conn = _db()
    try:
        assert _company_actual(conn, "ln_root") == "Acme Corporation"
        for jid in ("ln_mem1", "ln_mem2"):
            row = conn.execute("SELECT company_actual, company FROM jobs WHERE job_id = ?",
                               (jid,)).fetchone()
            if row:
                assert row["company_actual"] != "Acme Corporation"
    finally:
        conn.close()


def _preview(job_id):
    return app.app.test_client().get(f"/job/{job_id}").get_json()


def test_the_extract_row_outlives_the_unmask(sample_app_db):
    """The two aggregator flags are deliberately different: is_masked_employer retires once
    the employer is known (it drives a to-do badge), but is_aggregator_posting must NOT,
    because the page still carries the better title. Tying the Look-up control to the badge
    would retire it the moment it was first used."""
    before = _preview("ln_masked")
    assert before["is_masked_employer"] is True
    assert before["is_aggregator_posting"] is True

    _set_company("ln_masked", "Human Interest")
    after = _preview("ln_masked")
    assert after["is_masked_employer"] is False
    assert after["is_aggregator_posting"] is True


def test_a_real_employers_posting_is_neither(sample_app_db):
    payload = _preview("ln_root")
    assert payload["is_masked_employer"] is False
    assert payload["is_aggregator_posting"] is False


# ── Applying an extraction ───────────────────────────────────────────────────────────
# One call writes every ticked field, stamps each with where it came from, and promotes
# the posting to its group's canonical — all in one transaction.

URL = "https://haystackapp.io/jobs/x"


def _apply(job_id="ln_masked", url=URL, **fields):
    return app.app.test_client().post(f"/job/{job_id}/extract/apply",
                                      data={"url": url, **fields})


def _canonical_of(conn, job_id):
    return conn.execute("SELECT canonical_id FROM jobs WHERE job_id = ?",
                        (job_id,)).fetchone()["canonical_id"]


def _history(conn, job_id):
    row = conn.execute("SELECT history FROM job_search_state WHERE job_id = ?",
                       (job_id,)).fetchone()
    return row["history"] if row else ""


def test_apply_writes_every_ticked_field(sample_app_db):
    resp = _apply(company_actual="Human Interest", title_actual="Senior TPM")
    assert resp.status_code == 200
    # posting_url too: the page that was applied is the posting behind the listing.
    assert sorted(resp.get_json()["applied"]) == ["company_actual", "posting_url",
                                                  "title_actual"]
    conn = _db()
    try:
        row = conn.execute("SELECT company_actual, title_actual FROM jobs "
                           "WHERE job_id = 'ln_masked'").fetchone()
        assert row["company_actual"] == "Human Interest"
        assert row["title_actual"] == "Senior TPM"
    finally:
        conn.close()


def test_apply_writes_only_what_was_ticked(sample_app_db):
    """An unticked field is simply absent from the form; it must not be cleared."""
    _apply(title_actual="Senior TPM")
    conn = _db()
    try:
        row = conn.execute("SELECT company_actual, title_actual FROM jobs "
                           "WHERE job_id = 'ln_masked'").fetchone()
        assert row["title_actual"] == "Senior TPM"
        assert row["company_actual"] is None
    finally:
        conn.close()


def test_apply_records_where_the_value_came_from(sample_app_db):
    """A machine-read override and a hand-typed one are worth different amounts of trust
    later, and nothing else in the row records which this was."""
    _apply(company_actual="Human Interest", title_actual="Senior TPM")
    conn = _db()
    try:
        hist = _history(conn, "ln_masked")
    finally:
        conn.close()
    # Once per field, and once for the posting link the lookup stored.
    assert hist.count("extracted from haystackapp.io") == 3


def test_a_hand_typed_override_carries_no_extraction_note(sample_app_db):
    """The other half of the distinction: absence of a note is what marks a typed value."""
    _set_company("ln_masked", "Typed By Hand")
    conn = _db()
    try:
        hist = _history(conn, "ln_masked")
    finally:
        conn.close()
    assert "Typed By Hand" in hist
    assert "extracted from" not in hist


def test_a_fanned_out_sibling_records_both_hops(sample_app_db):
    _apply(company_actual="Human Interest")
    conn = _db()
    try:
        hist = _history(conn, "ln_masked_dupe")
    finally:
        conn.close()
    assert "copied from ln_masked" in hist
    assert "extracted from haystackapp.io" in hist


def test_apply_promotes_the_posting_to_its_groups_canonical(sample_app_db):
    """Without this the extraction is invisible in the list: the jobs table shows the ROOT's
    effective title and employer, so a better title on a grouped member changes nothing."""
    conn = _db()
    try:
        assert _canonical_of(conn, "ln_masked_dupe") == "ln_masked"
    finally:
        conn.close()
    resp = _apply(job_id="ln_masked_dupe", title_actual="Senior TPM")
    assert resp.get_json()["promoted"] is True
    conn = _db()
    try:
        assert _canonical_of(conn, "ln_masked_dupe") is None        # now the root
        assert _canonical_of(conn, "ln_masked") == "ln_masked_dupe"  # former root demoted
    finally:
        conn.close()


def test_promoting_an_existing_root_is_a_harmless_no_op(sample_app_db):
    resp = _apply(job_id="ln_masked", title_actual="Senior TPM")
    assert resp.status_code == 200
    assert resp.get_json()["promoted"] is False
    conn = _db()
    try:
        assert _canonical_of(conn, "ln_masked") is None
        assert conn.execute("SELECT title_actual FROM jobs WHERE job_id = 'ln_masked'"
                            ).fetchone()["title_actual"] == "Senior TPM"
    finally:
        conn.close()


def test_apply_that_changes_nothing_does_not_promote(sample_app_db):
    """Re-applying a page that merely confirms what we already have must not reshuffle the
    group around a no-op."""
    _apply(job_id="ln_masked_dupe", title_actual="Senior TPM")
    conn = _db()
    try:
        assert _canonical_of(conn, "ln_masked_dupe") is None
        conn.execute("UPDATE jobs SET canonical_id = 'ln_masked' WHERE job_id='ln_masked_dupe'")
        conn.execute("UPDATE jobs SET canonical_id = NULL WHERE job_id='ln_masked'")
        conn.commit()
    finally:
        conn.close()
    resp = _apply(job_id="ln_masked_dupe", title_actual="Senior TPM")   # same value again
    assert resp.get_json() == {"applied": [], "touched": 0, "promoted": False}
    conn = _db()
    try:
        assert _canonical_of(conn, "ln_masked_dupe") == "ln_masked"     # untouched
    finally:
        conn.close()


def test_apply_refuses_a_url_that_is_not_a_configured_aggregator(sample_app_db):
    """The provenance note has to state something the server established, so the host is
    re-derived from the URL rather than taken on the client's word."""
    resp = _apply(url="https://www.linkedin.com/jobs/view/1", company_actual="Human Interest")
    assert resp.status_code == 400
    conn = _db()
    try:
        assert _company_actual(conn, "ln_masked") is None
    finally:
        conn.close()


def test_apply_404s_on_an_unknown_job(sample_app_db):
    assert _apply(job_id="nope", company_actual="X").status_code == 404


def test_apply_reports_how_far_the_write_reached(sample_app_db):
    """`touched` counts rows, not fields — the employer fan-out means one tick can land on
    several postings, and the UI says so."""
    body = _apply(company_actual="Human Interest").get_json()
    assert body["applied"] == ["company_actual", "posting_url"]
    assert body["touched"] == 2          # ln_masked + its grouped Haystack duplicate


def test_the_applied_fields_mirror_the_servers_own_list(sample_app_db):
    """app.APPLICABLE_FIELDS is what the panel's APPLY map mirrors; if a field is added to
    one it has to be added to the other, or the UI offers a tick that writes nothing."""
    assert set(app.APPLICABLE_FIELDS) == {"company_actual", "title_actual", "application_url"}
    panel = (pathlib.Path(__file__).resolve().parent.parent
             / "lib" / "templates" / "base.html").read_text(encoding="utf-8")
    block = panel[panel.index("const APPLY = {"):]
    block = block[:block.index("};")]
    for field in app.APPLICABLE_FIELDS:
        assert field in block, f"{field} is applicable server-side but absent from the panel"


# ── Chained aggregators (Haystack → Dice → the employer) ─────────────────────────────
# Aggregators point at each other: a Haystack posting's apply link lands on Dice, and only
# the Dice page names DivIHN. Following the chain works — the rule is chosen by the pasted
# URL's host, not by the posting's own employer — but storing a middleman's name as the
# employer must not.
#
# tests/fixtures/dice_job.html is a real saved Dice page (fetched with the same User-Agent
# unmask.fetch_page sends, so the patterns face the markup the app really receives). One
# edit: the employer's public application-routing email in the description was replaced with
# applications@example.invalid, rather than republish a third party's address. No pattern
# reads the description.

DICE_FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "dice_job.html"
DICE_HTML = DICE_FIXTURE.read_text(encoding="utf-8")

DICE_COMPANY = r'data-wa-click="djv-job-company-profile-click"[^>]*>\s*(?P<value>[^<]+?)\s*</a>'
DICE_JSONLD_COMPANY = r'"hiringOrganization"\s*:\s*\{[^}]*?"name"\s*:\s*"(?P<value>[^"]+)"'


def _shipped():
    return shipped_aggregators()


def _shipped_rule(host):
    agg, rule = unmask.rule_for_host(f"https://{host}/x", _shipped())
    return agg, rule


def test_shipped_dice_patterns_read_the_real_page():
    aggs = _shipped()
    agg, rule = unmask.rule_for_host("https://www.dice.com/job-detail/abc", aggs)
    assert agg.name == "Dice"
    assert rule.host == "dice.com"          # the block also covers the www. subdomain
    got = unmask.extract_fields(DICE_HTML, rule, [a.name for a in aggs])
    assert got["company_actual"].value == "DivIHN Integration Inc."
    assert got["title_actual"].value == "Senior Project Manager - Remote"


def test_shipped_dice_patterns_cross_check_each_other():
    """Each field is read twice — once from the rendered page, once from the JSON-LD — so a
    layout change surfaces as a disagreement to resolve rather than a wrong value nobody
    sees."""
    _, rule = _shipped_rule("dice.com")
    for field in ("company_actual", "title_actual"):
        fr = unmask.extract_fields(DICE_HTML, rule)[field]
        assert len(fr.candidates) == 2, f"{field} should be cross-checked, not read once"
        assert fr.agreed


def test_the_dice_company_pattern_skips_the_site_nav_link():
    """The page carries a second /company-profile/ link — the "Company Directory" nav item.
    Anchoring on the job's own data-wa-click hook is what keeps that out of the result."""
    assert "company-profile/browse" in DICE_HTML          # the decoy is really there
    _, rule = _shipped_rule("dice.com")
    assert unmask.extract_fields(DICE_HTML, rule)["company_actual"].value \
        == "DivIHN Integration Inc."


def test_dice_would_also_work_from_its_builtins_alone():
    """Dice emits a proper schema.org JobPosting, so a name-only entry would already extract
    both fields. The shipped patterns exist for the cross-check, not because they're needed —
    worth pinning, since it's the reason a new aggregator is worth adding by name first."""
    bare = next(e for a in _aggs({"name": "Dice",
                                  "extract": [{"host": "dice.com"}]}) for e in a.extracts)
    got = unmask.extract_fields(DICE_HTML, bare)
    assert got["company_actual"].value == "DivIHN Integration Inc."
    assert got["title_actual"].value == "Senior Project Manager - Remote"
    assert all(c.source.startswith("built-in") for c in got["company_actual"].candidates)


def test_a_value_naming_another_aggregator_is_marked_chained():
    html = '<h1>Senior Project Manager</h1><a data-wa-click="djv-job-company-profile-click">Haystack</a>'
    rule = next(e for a in _aggs({"name": "Dice", "extract": [
        {"host": "dice.com", "company_actual": [DICE_COMPANY]}]}) for e in a.extracts)
    fr = unmask.extract_fields(html, rule, ["Haystack", "Dice"])["company_actual"]
    assert fr.chained is True
    assert fr.candidates[0].chained is True


def test_the_chain_check_ignores_case_and_punctuation():
    """Same loose equality as agreement, so "Dice.com" is recognized as the middleman."""
    assert unmask.is_aggregator_name("Dice.com", ["Dice"]) is True
    assert unmask.is_aggregator_name("dice", ["Dice"]) is True
    assert unmask.is_aggregator_name("DivIHN Integration Inc.", ["Dice", "Haystack"]) is False
    assert unmask.is_aggregator_name("", ["Dice"]) is False


def test_a_real_employer_is_not_marked_chained():
    aggs = _shipped()
    _, rule = _shipped_rule("dice.com")
    fr = unmask.extract_fields(DICE_HTML, rule, [a.name for a in aggs])["company_actual"]
    assert fr.chained is False


def test_one_pattern_finding_the_middleman_is_an_ordinary_disagreement():
    """`chained` is all(), not any(): if one pattern found the real employer and another the
    middleman, that is a conflict for the user to resolve, not a dead end."""
    fr = unmask.FieldResult(candidates=(
        unmask.Candidate(value="DivIHN Integration Inc.", source="pattern 1"),
        unmask.Candidate(value="Dice", source="pattern 2", chained=True)))
    assert fr.chained is False
    assert fr.agreed is False          # still a disagreement, so nothing auto-fills
    assert fr.value is None


def test_titles_are_never_chain_checked():
    """Only the employer can be a middleman's name; a job title that reads like one isn't."""
    html = '<h1>Dice</h1>'
    rule = next(e for a in _aggs({"name": "Dice", "extract": [
        {"host": "dice.com", "title_actual": [H1]}]}) for e in a.extracts)
    fr = unmask.extract_fields(html, rule, ["Dice", "Haystack"])["title_actual"]
    assert fr.chained is False and fr.value == "Dice"


# ── The chain, end to end through the routes ─────────────────────────────────────────

DICE_URL = "https://www.dice.com/job-detail/d266d9e1"


def test_a_dice_url_can_be_pasted_onto_a_haystack_posting(sample_app_db, monkeypatch):
    """The whole point of [b]: the rule follows the pasted URL's host, not the posting's own
    employer, so a Haystack job whose apply link lands on Dice just works."""
    monkeypatch.setattr(unmask, "fetch_page", lambda url, timeout=None: DICE_HTML)
    resp = app.app.test_client().post("/job/ln_masked/unmask", data={"url": DICE_URL})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["aggregator"] == "Dice"
    assert body["fields"]["company_actual"]["value"] == "DivIHN Integration Inc."
    assert body["fields"]["company_actual"]["chained"] is False


def test_applying_across_the_chain_records_the_hop(sample_app_db):
    """A Haystack posting citing a Dice URL should not leave a reader wondering why."""
    _apply(url=DICE_URL, company_actual="DivIHN Integration Inc.")
    conn = _db()
    try:
        hist = _history(conn, "ln_masked")
    finally:
        conn.close()
    assert "extracted from dice.com (via Haystack)" in hist


def test_no_hop_is_named_when_the_page_is_the_postings_own_aggregator(sample_app_db):
    _apply(url=URL, company_actual="Human Interest")      # Haystack job, Haystack page
    conn = _db()
    try:
        hist = _history(conn, "ln_masked")
    finally:
        conn.close()
    assert "extracted from haystackapp.io" in hist
    assert "(via" not in hist


def test_storing_one_aggregators_name_as_the_employer_is_refused(sample_app_db):
    """Writing "Dice" onto a Haystack posting re-masks it under a different name instead of
    unmasking it — and the UI is not the guard."""
    resp = _apply(url=DICE_URL, company_actual="Dice")
    assert resp.status_code == 409
    assert "another aggregator" in resp.get_json()["error"]
    conn = _db()
    try:
        assert _company_actual(conn, "ln_masked") is None
    finally:
        conn.close()


def test_the_refusal_writes_nothing_at_all(sample_app_db):
    """Not even the title that came along in the same request — one transaction, all or
    nothing, so a refused chain can't half-apply."""
    resp = _apply(url=DICE_URL, company_actual="Dice", title_actual="Senior Project Manager")
    assert resp.status_code == 409
    conn = _db()
    try:
        row = conn.execute("SELECT company_actual, title_actual FROM jobs "
                           "WHERE job_id = 'ln_masked'").fetchone()
        assert row["company_actual"] is None and row["title_actual"] is None
    finally:
        conn.close()


def test_a_posting_overridden_to_another_aggregator_is_still_masked(sample_app_db):
    """The latent bug the chain exposed: is_masked_employer used to mean "has no override",
    so a job overridden to "Dice" silently lost the badge AND dropped out of the Masked
    filter — the one view meant to surface unfinished work."""
    conn = _db()
    try:
        conn.execute("UPDATE jobs SET company_actual = 'Dice' WHERE job_id = 'ln_masked'")
        conn.commit()
    finally:
        conn.close()
    assert _preview("ln_masked")["is_masked_employer"] is True

    where, params = app.build_where("", "all", masked=True,
                                    masked_names=app._masked_company_keys())
    conn = _db()
    try:
        ids = {r["job_id"] for r in conn.execute(
            f"SELECT job_id FROM jobs {where}", params).fetchall()}
    finally:
        conn.close()
    assert "ln_masked" in ids


def test_an_unmasked_posting_leaves_the_masked_filter(sample_app_db):
    """The other direction still holds: a real employer clears the badge and the filter."""
    _set_company("ln_masked", "Human Interest")
    assert _preview("ln_masked")["is_masked_employer"] is False
    where, params = app.build_where("", "all", masked=True,
                                    masked_names=app._masked_company_keys())
    conn = _db()
    try:
        ids = {r["job_id"] for r in conn.execute(
            f"SELECT job_id FROM jobs {where}", params).fetchall()}
    finally:
        conn.close()
    assert "ln_masked" not in ids


def test_shipped_file_lists_every_board_we_know_about():
    """Compared as normalized KEYS, not literal strings: `name` is a matching key, never a
    display string, so respelling an entry in the shipped file (as RemoteHunter -> "Remote
    Hunter" was) must not break anything. Pinning the literals would make this test fail for a change
    that is by construction a no-op."""
    names = {a.name for a in _shipped()}
    keys = {viability.normalize_org(n) for n in names}
    assert {"haystack", "dice", "jobgether", "ladders", "remotehunter", "talenthop"} <= keys
    assert viability.is_job_board("Dice", names) is True
    # Both spellings of the renamed board resolve against whichever one the example ships.
    for spelling in ("RemoteHunter", "Remote Hunter"):
        assert viability.is_job_board(spelling, names) is True
        assert unmask.is_aggregator_name(spelling, names) is True


# ── A board that respells its own name ───────────────────────────────────────────────
# Observed live: RemoteHunter started arriving as "Remote Hunter" (with a space) on
# 2026-11-24 and kept coming. The scorer never noticed, because is_job_board compares
# through normalize_org — but an exact-match badge would have silently stopped marking every
# new posting from that board, which is the hardest kind of mismatch to spot: one half of
# the system keeps working.

@pytest.mark.parametrize("spelling", ["RemoteHunter", "Remote Hunter", "remote hunter",
                                      "REMOTEHUNTER", "RemoteHunter.com"])
def test_a_respelled_aggregator_is_still_recognized(spelling):
    names = ["RemoteHunter"]
    keys = frozenset(viability.normalize_org(n) for n in names)
    assert viability.normalize_org(spelling) in keys
    assert viability.is_job_board(spelling, names) is True


def test_the_badge_and_the_scorer_agree_on_a_respelled_name(sample_app_db):
    """The two halves must match. They didn't: _masked_company_keys used a plain .lower()
    while is_job_board normalized."""
    conn = _db()
    try:
        conn.execute("UPDATE jobs SET company = 'Remote Hunter' WHERE job_id = 'ln_masked'")
        conn.commit()
    finally:
        conn.close()
    payload = _preview("ln_masked")
    assert payload["is_masked_employer"] is True, "a respelled board must still badge"
    assert payload["is_aggregator_posting"] is True
    assert viability.is_job_board("Remote Hunter",
                                  [a.name for a in app._aggregators()]) is True


def test_the_masked_filter_finds_a_respelled_board(sample_app_db):
    conn = _db()
    try:
        conn.execute("UPDATE jobs SET company = 'Remote Hunter' WHERE job_id = 'ln_masked'")
        conn.commit()
    finally:
        conn.close()
    where, params = app.build_where("", "all", masked=True,
                                    masked_names=app._masked_company_keys())
    conn = _db()
    try:
        ids = {r["job_id"] for r in conn.execute(
            f"SELECT job_id FROM jobs {where}", params).fetchall()}
    finally:
        conn.close()
    assert "ln_masked" in ids


def test_sql_and_python_name_matching_cannot_drift(sample_app_db):
    """The SQL side calls the SAME function as the Python side (app.register_sql_helpers),
    so there is no second implementation to fall out of step."""
    conn = _db()
    try:
        for spelling in ("RemoteHunter", "Remote Hunter", "The Ladders", "Ladders.com"):
            sql = conn.execute("SELECT normalize_org(?)", (spelling,)).fetchone()[0]
            assert sql == viability.normalize_org(spelling), spelling
    finally:
        conn.close()


def test_a_connection_without_the_helpers_fails_loudly(sample_app_db):
    """Rather than silently returning nothing: the masked clause is a filter, and a filter
    that quietly matches zero rows looks exactly like an empty backlog."""
    where, params = app.build_where("", "all", masked=True,
                                    masked_names=app._masked_company_keys())
    bare = sqlite3.connect(os.environ["JOBSEARCH_DB"])
    try:
        with pytest.raises(sqlite3.OperationalError, match="no such function"):
            bare.execute(f"SELECT job_id FROM jobs {where}", params).fetchall()
    finally:
        bare.close()


def test_a_name_only_board_still_spares_the_scorer_the_staffing_phrasing():
    """Why a name-only entry is worth shipping even when nothing can be extracted.

    build_score_message appends "(posted via <board>)" to an overridden employer ONLY when
    the scraped name is NOT a known board -- and an override is exactly what unmasking (or a
    hand edit) creates. So an unconfigured board makes every posting you unmask arrive as
    "RealCo (posted via Board)", the staffing-arrangement phrasing _SCORING_INPUT_VERSION
    v11 and v15 were both spent removing. Measured on the live DB when TalentHop was added:
    169 already-hand-unmasked postings were being scored that way.
    """
    job = {"title": "Technical Program Manager", "company": "TalentHop",
           "company_actual": "Cape", "location": "Remote", "job_description": "x"}
    assert "(posted via TalentHop)" in viability.build_score_message(job), \
        "unconfigured: the bad phrasing"
    configured = viability.build_score_message(job, job_boards=("TalentHop",))
    assert "Cape" in configured
    assert "posted via" not in configured, "configured: the employer alone"


def test_every_shipped_board_counts_as_a_job_board_to_the_scorer():
    """The coupling that makes the above a standing rule rather than a one-off: any name in
    the example must reach is_job_board, or shipping it actively makes scores worse."""
    names = {a.name for a in _shipped()}
    for name in names:
        assert viability.is_job_board(name, names) is True, name


# ── Workog ────────────────────────────────────────────────────────────────────────────
# tests/fixtures/workog_job.html is a real saved Workog page (a Pinterest opening), fetched
# through unmask.fetch_page itself so the patterns face the markup the app receives. It
# carries no personal details: no email addresses, only the site's own analytics tag.

WORKOG_HTML = (pathlib.Path(__file__).parent / "fixtures" / "workog_job.html").read_text(
    encoding="utf-8")


def test_shipped_workog_patterns_read_the_real_page():
    aggs = _shipped()
    agg, rule = unmask.rule_for_host(
        "https://www.workog.com/jobs/pinterest-sr-technical-program-manager-8474066", aggs)
    assert agg.name == "Workog"
    assert rule.host == "workog.com"        # the block also covers a www. subdomain
    got = unmask.extract_fields(WORKOG_HTML, rule, [a.name for a in aggs])
    assert got["company_actual"].value == "Pinterest"
    assert got["title_actual"].value == "Sr. Technical Program Manager"


def test_shipped_workog_patterns_cross_check_each_other():
    """Rendered page and JSON-LD, read once each, agreeing — the Dice arrangement."""
    _, rule = _shipped_rule("workog.com")
    for field in ("company_actual", "title_actual"):
        fr = unmask.extract_fields(WORKOG_HTML, rule)[field]
        assert len(fr.candidates) == 2, f"{field} should be cross-checked, not read once"
        assert fr.agreed


WORKOG_URL = "https://workog.com/jobs/pinterest-sr-technical-program-manager-8474066"
WORKOG_APPLICATION = "https://www.pinterestcareers.com/jobs/?gh_jid=8474066"


def test_the_workog_page_names_the_employers_own_posting():
    """Read off the "Apply on Pinterest's site" button, and shown in the panel exactly as
    it would be stored."""
    aggs = _shipped()
    _, rule = _shipped_rule("workog.com")
    fr = unmask.extract_fields(WORKOG_HTML, rule)["application_url"]
    assert fr.value == WORKOG_APPLICATION
    settled = unmask.settle_application_url(fr, WORKOG_URL, aggs)
    assert settled["value"] == WORKOG_APPLICATION and settled["agreed"]
    assert settled["through"] is None


def test_the_workog_link_is_the_button_not_any_link_in_the_description():
    """The description carries the employer's other links (an accommodation form); plant one
    styled like a link right above the button and the button must still win."""
    i = WORKOG_HTML.index('<p class="apply-row"')
    planted = (WORKOG_HTML[:i] + '<a href="https://forms.example/accommodation">form</a>'
               + WORKOG_HTML[i:])
    _, rule = _shipped_rule("workog.com")
    assert unmask.extract_fields(planted, rule)["application_url"].value == WORKOG_APPLICATION


def test_the_workog_company_pattern_reads_the_label_not_any_company_link():
    """The page links /companies/<employer> from a breadcrumb too, so a pattern on that link
    would also pass on this page. Anchoring on the "Company" fact is what survives the
    breadcrumb changing; prove it by making the breadcrumb lie."""
    decoy = WORKOG_HTML.replace(
        '<p class="muted" data-astro-cid-lodquoee><a href="/companies/pinterest" '
        'data-astro-cid-lodquoee>Pinterest</a>',
        '<p class="muted" data-astro-cid-lodquoee><a href="/companies/acme" '
        'data-astro-cid-lodquoee>Acme</a>')
    assert decoy != WORKOG_HTML, "the breadcrumb markup changed: refresh this test"
    _, rule = _shipped_rule("workog.com")
    assert unmask.extract_fields(decoy, rule)["company_actual"].value == "Pinterest"


def test_the_feeds_lowercase_workog_is_the_shipped_board():
    """The feed spells it "workog"; one shipped entry must cover that for the badge and the
    scorer alike."""
    names = [a.name for a in _shipped()]
    assert unmask.is_aggregator_name("workog", names)
    assert viability.is_job_board("workog", names)


def test_the_workog_jsonld_title_is_the_job_postings_own():
    """Anchored on "@type":"JobPosting" so any other "title" in the page's data can't be read
    in its place. This page happens to have none before it; plant one."""
    i = WORKOG_HTML.index('"@type":"JobPosting"')
    planted = WORKOG_HTML[:i] + '"title":"Something Else",' + WORKOG_HTML[i:]
    _, rule = _shipped_rule("workog.com")
    fr = unmask.extract_fields(planted, rule)["title_actual"]
    assert fr.agreed and fr.value == "Sr. Technical Program Manager"


# ── Swooped ───────────────────────────────────────────────────────────────────────────
# tests/fixtures/swooped_job.html is a real saved Swooped page (a Skydio opening), fetched
# logged out through unmask.fetch_page itself. It carries no personal details: no email
# addresses, and its per-user fields are all empty.

SWOOPED_HTML = (pathlib.Path(__file__).parent / "fixtures" / "swooped_job.html").read_text(
    encoding="utf-8")
SWOOPED_URL = ("https://swooped.co/job-postings/6bda0e45-bf39-449f-8e09-a864cce701b8"
               "?utm_source=linkedin&utm_medium=job_posting&sl=linkedin-job-posting")
SWOOPED_TITLE = "Manager, Program Management - Department of Corrections"


def test_shipped_swooped_patterns_read_the_real_page():
    """The URL as LinkedIn hands it over, tracking parameters and all."""
    aggs = _shipped()
    agg, rule = unmask.rule_for_host(SWOOPED_URL, aggs)
    assert agg.name == "Swooped"
    got = unmask.extract_fields(SWOOPED_HTML, rule, [a.name for a in aggs])
    assert got["company_actual"].value == "Skydio"
    assert got["title_actual"].value == SWOOPED_TITLE


def test_shipped_swooped_patterns_cross_check_each_other():
    """Rendered page and JSON-LD, read once each, agreeing — the Dice arrangement."""
    _, rule = _shipped_rule("swooped.co")
    for field in ("company_actual", "title_actual"):
        fr = unmask.extract_fields(SWOOPED_HTML, rule)[field]
        assert len(fr.candidates) == 2, f"{field} should be cross-checked, not read once"
        assert fr.agreed


def test_the_swooped_company_pattern_reads_the_logo_heading_not_any_heading():
    """The card has no "Company" label, so the pattern keys on the heading right after the
    logo. Any other <h2> earlier in the page must not be read in its place; plant one just
    ahead of the card."""
    i = SWOOPED_HTML.index('<div class="flex items-center gap-3.5">')
    planted = SWOOPED_HTML[:i] + "<h2>About the Role</h2>" + SWOOPED_HTML[i:]
    _, rule = _shipped_rule("swooped.co")
    fr = unmask.extract_fields(planted, rule)["company_actual"]
    assert fr.candidates[0].value == "Skydio"
    assert fr.agreed


def test_the_swooped_company_pattern_is_the_rendered_reading():
    """Make the rendered card lie: the two readings must then DISAGREE, which is what proves
    pattern 1 reads the page and not the JSON-LD a second time."""
    decoy = SWOOPED_HTML.replace('<h2 class="text-xl font-semibold text-gray-900">Skydio</h2>',
                                 '<h2 class="text-xl font-semibold text-gray-900">Acme</h2>')
    assert decoy != SWOOPED_HTML, "the company card markup changed: refresh this test"
    _, rule = _shipped_rule("swooped.co")
    fr = unmask.extract_fields(decoy, rule)["company_actual"]
    assert [c.value for c in fr.candidates] == ["Acme", "Skydio"]
    assert not fr.agreed


def test_swooped_needs_its_patterns_for_the_cross_check():
    """Why the entry ships patterns at all: the built-in <title> reader finds nothing here,
    because the site puts its own name first. A name-only entry would read the employer
    ONCE, from the JSON-LD, with nothing to catch it going wrong."""
    bare = next(e for a in _aggs({"name": "Swooped",
                                  "extract": [{"host": "swooped.co"}]}) for e in a.extracts)
    fr = unmask.extract_fields(SWOOPED_HTML, bare)["company_actual"]
    assert [c.source for c in fr.candidates] == ["built-in: JSON-LD"]
    assert fr.value == "Skydio"


def test_the_feeds_swooped_is_the_shipped_board():
    names = [a.name for a in _shipped()]
    assert unmask.is_aggregator_name("Swooped", names)
    assert viability.is_job_board("Swooped", names)


# ── Archer (hackajob) ─────────────────────────────────────────────────────────────────
# tests/fixtures/archer_job.html is a real saved Archer page (a JPMorganChase opening),
# fetched logged out through unmask.fetch_page itself, with every <script> and <style>
# body emptied: the page embeds the site's own browser keys (error reporting, analytics,
# reCAPTCHA). They are public, but a fixture has no use for them and a scanner would not
# know that. No email addresses, no per-user fields.

ARCHER_HTML = (pathlib.Path(__file__).parent / "fixtures" / "archer_job.html").read_text(
    encoding="utf-8")
ARCHER_URL = ("https://hackajob.com/job/235c686c-ef23-11f1-b4a8-0a05e249917d-market-risk-"
              "technology-data-technical-program-manager?utm_source=LinkedIn&utm_medium=JobAds"
              "&company=jp-morgan&city=london&country=united-kingdom")
ARCHER_TITLE = "Market Risk Technology - Data Technical Program Manager"


def test_shipped_archer_patterns_read_the_real_page():
    """The URL as LinkedIn hands it over. Note its `company=jp-morgan` parameter is NOT
    what is read: that is a slug, and the page's own spelling is the employer's."""
    aggs = _shipped()
    agg, rule = unmask.rule_for_host(ARCHER_URL, aggs)
    assert agg.name == "Archer"
    got = unmask.extract_fields(ARCHER_HTML, rule, [a.name for a in aggs])
    assert got["company_actual"].value == "JPMorganChase"
    assert got["title_actual"].value == ARCHER_TITLE


def test_shipped_archer_patterns_cross_check_each_other():
    """No JSON-LD here, so the two readings are the header and the company card."""
    _, rule = _shipped_rule("hackajob.com")
    for field in ("company_actual", "title_actual"):
        fr = unmask.extract_fields(ARCHER_HTML, rule)[field]
        assert len(fr.candidates) == 2, f"{field} should be cross-checked, not read once"
        assert fr.agreed


def test_the_archer_patterns_read_two_different_places():
    """Make the company card lie: the readings must then DISAGREE, proving the second
    pattern reads the card and not the header a second time. Same for the title."""
    decoy = (ARCHER_HTML
             .replace("<strong data-astro-cid-7gbtgj5v>JPMorganChase</strong>",
                      "<strong data-astro-cid-7gbtgj5v>Acme</strong>")
             .replace(f'class="job-apply-card__title" data-astro-cid-7gbtgj5v>{ARCHER_TITLE}',
                      'class="job-apply-card__title" data-astro-cid-7gbtgj5v>Something Else'))
    assert decoy.count("Acme") == 1 and decoy.count("Something Else") == 1, \
        "the company card markup changed: refresh this test"
    _, rule = _shipped_rule("hackajob.com")
    got = unmask.extract_fields(decoy, rule)
    assert [c.value for c in got["company_actual"].candidates] == ["JPMorganChase", "Acme"]
    assert [c.value for c in got["title_actual"].candidates] == [ARCHER_TITLE, "Something Else"]
    assert not got["company_actual"].agreed and not got["title_actual"].agreed


def test_archer_needs_its_patterns_at_all():
    """Why the entry ships patterns: with no JSON-LD and a page title of the form
    "Apply for <title> | Archer", the built-ins find nothing on this page."""
    bare = next(e for a in _aggs({"name": "Archer",
                                  "extract": [{"host": "hackajob.com"}]}) for e in a.extracts)
    assert unmask.extract_fields(ARCHER_HTML, bare) == {}


def test_the_feeds_archer_and_its_old_name_are_shipped_boards():
    names = [a.name for a in _shipped()]
    for spelled in ("Archer", "ARCHER", "hackajob"):
        assert unmask.is_aggregator_name(spelled, names)
        assert viability.is_job_board(spelled, names)
    # Exact after normalizing, not a prefix: a recruiter with "Archer" in its name is not it.
    assert not unmask.is_aggregator_name("Archer Recruitment", names)

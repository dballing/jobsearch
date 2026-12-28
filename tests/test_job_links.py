"""The two links a LinkedIn listing hides: the POSTING its Apply button opens, and the
APPLICATION itself.

What is pinned here, and why each matters:

* **Cleaning** (unmask.clean_job_link): only utm_* is stripped, and everything else is kept
  byte-for-byte, because a parameter a site needs, removed, stores a link that no longer
  opens the job. A LinkedIn address is refused, since the listing is already stored.
* **The order** (app.deepest_link): application, then posting, then the listing. The
  preview's Apply link and the weekly report both follow it.
* **The route** (POST /job/<id>/links): works on any job, changes only the fields posted,
  checks everything before writing anything, fans out like the employer, and marks nothing
  for re-scoring.
* **The lookup** (POST /job/<id>/extract/apply) stores the page it applied as the posting.
"""
import json
import os
import sqlite3
from contextlib import contextmanager

import pytest
from flask import template_rendered

import app
import unmask
from fixtures.sample_data import _LINKS

ARCHER = ("https://hackajob.com/job/235c-tpm?utm_source=LinkedIn&utm_medium=JobAds"
          "&utm_term=Triage&job_name=tpm&company=jp-morgan&city=london")
HAYSTACK = "https://haystackapp.io/jobs/x"


# ── clean_job_link ────────────────────────────────────────────────────────────────────

def test_only_utm_parameters_are_stripped_and_the_rest_is_kept_verbatim():
    assert (unmask.clean_job_link(ARCHER)
            == "https://hackajob.com/job/235c-tpm?job_name=tpm&company=jp-morgan&city=london")


def test_utm_matching_ignores_case_and_keeps_a_fragment():
    """A single-page app (Workday) routes on the fragment, so it must survive."""
    assert (unmask.clean_job_link("https://x.example/a?UTM_Source=li&id=7#/job/9")
            == "https://x.example/a?id=7#/job/9")


@pytest.mark.parametrize("url", [
    "https://x.example/jobs/a%2Fb?q=one+two&x=%C3%A9",
    # Both of these a parse-and-rebuild would quietly change (the scheme's case, the bare
    # "?"), which is why nothing is rebuilt unless a parameter actually went.
    "HTTPS://Tyrell.example/jobs/a?",
    "https://x.example/jobs/a?#frag",
])
def test_a_link_with_nothing_to_strip_is_returned_exactly_as_pasted(url):
    assert unmask.clean_job_link(url) == url


def test_a_link_that_was_all_tracking_loses_its_question_mark():
    assert unmask.clean_job_link("https://x.example/a?utm_source=li") == "https://x.example/a"


@pytest.mark.parametrize("blank", [None, "", "   "])
def test_an_empty_link_means_none(blank):
    assert unmask.clean_job_link(blank) is None


@pytest.mark.parametrize("url", [
    "https://www.linkedin.com/jobs/view/4505273686",
    "https://linkedin.com/jobs/view/1",
    "https://uk.linkedin.com/jobs/view/1",
    "https://lnkd.in/abc",
])
def test_a_linkedin_address_is_refused(url):
    with pytest.raises(unmask.UnmaskError, match="LinkedIn"):
        unmask.clean_job_link(url)


def test_the_linkedin_check_is_at_a_label_boundary():
    assert unmask.clean_job_link("https://notlinkedin.com/j/1") == "https://notlinkedin.com/j/1"


@pytest.mark.parametrize("url", ["haystackapp.io/jobs/x", "ftp://x.example/a",
                                 "javascript:alert(1)", "https://", "not a link"])
def test_anything_but_a_web_address_is_refused(url):
    """No scheme is guessed for a bare host: a link copied from a browser always has one."""
    with pytest.raises(unmask.UnmaskError, match="web address"):
        unmask.clean_job_link(url)


# ── deepest_link ──────────────────────────────────────────────────────────────────────

LISTING = "https://www.linkedin.com/jobs/view/1"


def test_the_application_comes_first():
    assert app.deepest_link(LISTING, "https://agg.example/p", "https://ats.example/apply") \
        == ("https://ats.example/apply", "Apply at ats.example")


def test_then_the_posting():
    assert app.deepest_link(LISTING, "https://agg.example/p", None) \
        == ("https://agg.example/p", "Apply from the posting at agg.example")


def test_then_the_linkedin_listing_named_as_linkedin():
    assert app.deepest_link(LISTING, None, None) == (LISTING, "Apply on LinkedIn")


def test_a_career_site_listing_is_named_by_its_host():
    """A career-site feed's listing IS the employer's posting, so it isn't 'on LinkedIn'."""
    assert app.deepest_link("https://boards.greenhouse.io/acme/1", None, None) \
        == ("https://boards.greenhouse.io/acme/1", "Apply at boards.greenhouse.io")


def test_no_link_at_all_is_none():
    assert app.deepest_link(None, None, None) is None


# ── aggregator_host ───────────────────────────────────────────────────────────────────

def test_a_link_on_an_aggregators_own_site_is_recognized(sample_app_db):
    aggs = app._aggregators()
    assert unmask.aggregator_host("https://haystackapp.io/redirect/abc?t=1", aggs) \
        == "haystackapp.io"
    assert unmask.aggregator_host("https://ats.example/apply", aggs) is None


# ── POST /job/<id>/links ──────────────────────────────────────────────────────────────

def _db():
    conn = sqlite3.connect(os.environ["JOBSEARCH_DB"])
    conn.row_factory = sqlite3.Row
    return conn


def _links(job_id):
    conn = _db()
    try:
        row = conn.execute("SELECT posting_url, application_url FROM jobs WHERE job_id = ?",
                           (job_id,)).fetchone()
        return (row["posting_url"], row["application_url"])
    finally:
        conn.close()


def _history(job_id):
    conn = _db()
    try:
        return conn.execute("SELECT history FROM job_search_state WHERE job_id = ?",
                            (job_id,)).fetchone()["history"]
    finally:
        conn.close()


def _post(job_id, **fields):
    return app.app.test_client().post(f"/job/{job_id}/links", data=fields)


def test_any_job_can_hold_links_not_only_an_aggregators(sample_app_db):
    """manual_recruiter's employer is a real one; the page behind it is still worth keeping."""
    resp = _post("manual_recruiter", posting_url="https://tyrell.example/jobs/sculptor")
    assert resp.status_code == 200
    assert resp.get_json()["changed"] == ["posting_url"]
    assert _links("manual_recruiter") == ("https://tyrell.example/jobs/sculptor", None)


def test_the_link_is_stored_without_its_tracking(sample_app_db):
    _post("manual_recruiter", posting_url="https://tyrell.example/j?utm_source=li&id=3")
    assert _links("manual_recruiter")[0] == "https://tyrell.example/j?id=3"


def test_only_the_field_posted_changes(sample_app_db):
    """Each panel box saves alone, so saving one must not clear the other."""
    _post("manual_recruiter", application_url="https://tyrell.example/apply")
    _post("manual_recruiter", posting_url="https://tyrell.example/j")
    assert _links("manual_recruiter") == ("https://tyrell.example/j",
                                          "https://tyrell.example/apply")


def test_an_empty_value_clears_the_link(sample_app_db):
    _post("manual_recruiter", posting_url="https://tyrell.example/j")
    assert _post("manual_recruiter", posting_url="").get_json()["changed"] == ["posting_url"]
    assert _links("manual_recruiter") == (None, None)
    events = [e for e in json.loads(_history("manual_recruiter")) if e["event"] == "posting_url"]
    assert [e["to"] for e in events] == ["https://tyrell.example/j", None]
    assert all("note" not in e for e in events)     # typed by hand: no provenance note


def test_a_refusal_writes_nothing_at_all(sample_app_db):
    """Both fields checked before either is written: a bad application link must not leave
    a good posting link half-saved beside it."""
    resp = _post("manual_recruiter", posting_url="https://tyrell.example/j",
                 application_url="https://www.linkedin.com/jobs/view/1")
    assert resp.status_code == 400
    assert resp.get_json()["field"] == "application_url"
    assert _links("manual_recruiter") == (None, None)


def test_nothing_posted_is_refused(sample_app_db):
    assert _post("manual_recruiter").status_code == 400


def test_an_unknown_job_is_404(sample_app_db):
    assert _post("nope", posting_url="https://x.example/").status_code == 404


def test_an_application_link_on_an_aggregator_is_kept_with_a_warning(sample_app_db):
    """Typed by hand it is the user's call, but it is very likely an expiring redirect."""
    resp = _post("manual_recruiter",
                 application_url="https://haystackapp.io/redirect/abc?t=1798488782.sig")
    body = resp.get_json()
    assert resp.status_code == 200
    assert body["warnings"] and "haystackapp.io" in body["warnings"][0]
    assert _links("manual_recruiter")[1] == "https://haystackapp.io/redirect/abc?t=1798488782.sig"


def test_an_ordinary_application_link_carries_no_warning(sample_app_db):
    assert _post("manual_recruiter",
                 application_url="https://tyrell.example/apply").get_json()["warnings"] == []


def test_a_link_fans_out_to_the_same_aggregators_copies(sample_app_db):
    """Two copies of one Haystack listing lead to the same pages, as they hide the same
    employer. The copy's own history says where the value came from."""
    body = _post("ln_masked", posting_url="https://haystackapp.io/jobs/real").get_json()
    assert body["touched"] == 2
    assert _links("ln_masked_dupe")[0] == "https://haystackapp.io/jobs/real"
    assert "copied from ln_masked" in _history("ln_masked_dupe")


def test_the_fan_out_never_overwrites_a_copys_own_link(sample_app_db):
    _post("ln_masked_dupe", posting_url="https://haystackapp.io/jobs/its-own")
    _post("ln_masked", posting_url="https://haystackapp.io/jobs/real")
    assert _links("ln_masked_dupe")[0] == "https://haystackapp.io/jobs/its-own"


def test_clearing_takes_back_only_what_this_job_handed_out(sample_app_db):
    _post("ln_masked", posting_url="https://haystackapp.io/jobs/real")
    _post("ln_masked", posting_url="")
    assert _links("ln_masked_dupe")[0] is None

    _post("ln_masked", posting_url="https://haystackapp.io/jobs/real")
    _post("ln_masked_dupe", posting_url="https://haystackapp.io/jobs/its-own")
    _post("ln_masked", posting_url="")
    assert _links("ln_masked_dupe")[0] == "https://haystackapp.io/jobs/its-own"


def test_a_link_marks_nothing_for_rescoring(sample_app_db):
    """Neither link is in what the scorer sees, so saving one must not bill a re-score."""
    _post("ln_masked", posting_url="https://haystackapp.io/jobs/real",
          application_url="https://ats.example/apply")
    conn = _db()
    try:
        stale = conn.execute("SELECT COUNT(*) FROM job_search_state WHERE needs_rescored = 1 "
                             "AND job_id IN ('ln_masked', 'ln_masked_dupe')").fetchone()[0]
    finally:
        conn.close()
    assert stale == 0


def test_the_fan_out_column_is_never_a_callers_string(sample_app_db):
    """It goes into the SQL text, so it comes from a fixed list."""
    with pytest.raises(ValueError):
        # Refused before the database is touched, so no connection is needed.
        app.aggregator_siblings(None, "ln_masked", column="1; DROP TABLE jobs")


# ── The lookup stores the page it applied ─────────────────────────────────────────────

def _apply(**fields):
    return app.app.test_client().post("/job/ln_masked/extract/apply",
                                      data={"url": HAYSTACK + "?utm_source=linkedin", **fields})


def test_an_applied_lookup_stores_its_page_as_the_posting(sample_app_db):
    _apply(company_actual="Human Interest")
    assert _links("ln_masked")[0] == HAYSTACK
    events = [e for e in json.loads(_history("ln_masked")) if e["event"] == "posting_url"]
    assert [e["note"] for e in events] == ["extracted from haystackapp.io"]


def test_a_lookup_that_changed_nothing_stores_no_link(sample_app_db):
    """A page whose answers were all declined is not established as this job's posting."""
    _apply(company_actual="Human Interest")
    _post("ln_masked", posting_url="")
    body = _apply(company_actual="Human Interest").get_json()
    assert body["applied"] == []
    assert _links("ln_masked")[0] is None


# ── Where the links surface ───────────────────────────────────────────────────────────

def test_the_preview_names_the_deepest_link(sample_app_db):
    body = app.app.test_client().get("/job/ln_root").get_json()
    assert body["posting_url"] == _LINKS["ln_root"]["posting_url"]
    assert body["deepest_link"] == [_LINKS["ln_root"]["application_url"],
                                    "Apply at acme.example"]


def test_a_row_carries_its_links_and_their_hosts(sample_app_db):
    row = app.process_job_row({"posting_url": "https://agg.example/p", "title": "T",
                               "company": "C"})
    assert row["posting_host"] == "agg.example"
    assert row["application_url"] is None and row["application_host"] is None


def test_a_group_takes_each_link_from_the_first_member_that_has_one():
    rows = [{"posting_url": None, "application_url": "https://b.example/apply",
             "application_host": "b.example"},
            {"posting_url": "https://a.example/p", "posting_host": "a.example"}]
    assert app._first_links(rows) == {
        "posting_url": "https://a.example/p", "posting_host": "a.example",
        "application_url": "https://b.example/apply", "application_host": "b.example"}


@contextmanager
def _rendered(flask_app):
    seen = []

    def record(sender, template, context, **extra):
        seen.append(context)

    template_rendered.connect(record, flask_app)
    try:
        yield seen
    finally:
        template_rendered.disconnect(record, flask_app)


def _report_url_for_acme():
    """The URL the weekly report gives the applied-to Acme role (Jun 7-13 week)."""
    with _rendered(app.app) as seen:
        assert app.app.test_client().get("/report/weekly?week=2026-06-10").status_code == 200
    ctx = next(c for c in seen if "report" in c)
    roles = [r for emp in ctx["report"] if emp["company"] == "Acme Corp" for r in emp["roles"]]
    assert len(roles) == 1
    return roles[0]["url"]


def test_the_weekly_report_names_where_you_applied(sample_app_db, eastern_tz):
    """Application, else posting, else the listing: the report is evidence of where an
    application went, and the LinkedIn listing is the least specific answer to that."""
    assert _report_url_for_acme() == _LINKS["ln_root"]["application_url"]
    _post("ln_root", application_url="")
    assert _report_url_for_acme() == _LINKS["ln_root"]["posting_url"]
    _post("ln_root", posting_url="")
    assert _report_url_for_acme() is not None
    assert _report_url_for_acme() not in (_LINKS["ln_root"]["posting_url"],
                                          _LINKS["ln_root"]["application_url"])


# ── An application link read off a page ──────────────────────────────────────────────

def test_a_relative_link_is_read_against_the_page_it_came_from(sample_app_db):
    aggs = app._aggregators()
    assert unmask.resolve_application_url("/apply/9?utm_source=x", "https://ats.example/j/9",
                                          aggs) == "https://ats.example/apply/9"


def test_a_link_through_the_aggregator_is_never_stored_from_a_page(sample_app_db):
    """Haystack's "apply on the company's site" is its own expiring redirect. Read by
    machine, there's no human judgement to defer to, so unlike a pasted one it is refused."""
    with pytest.raises(unmask.ThroughAggregator) as exc:
        unmask.resolve_application_url("/redirect/b4c2?t=1.sig", HAYSTACK, app._aggregators())
    assert exc.value.host == "haystackapp.io"


def _fr(*values):
    return unmask.FieldResult(candidates=tuple(
        unmask.Candidate(value=v, source=f"pattern {i}") for i, v in enumerate(values, 1)))


def test_the_panel_is_told_a_redirect_was_found_rather_than_nothing(sample_app_db):
    """Silence would read as a pattern that stopped matching."""
    out = unmask.settle_application_url(_fr("/redirect/b4c2?t=1.sig"), HAYSTACK,
                                        app._aggregators())
    assert out["through"] == "haystackapp.io"
    assert out["value"] is None and out["candidates"] == []


def test_two_spellings_of_one_address_agree_once_resolved(sample_app_db):
    out = unmask.settle_application_url(
        _fr("/apply/9", "https://ats.example/apply/9?utm_medium=x"),
        "https://ats.example/j/9", app._aggregators())
    assert out["agreed"] and out["value"] == "https://ats.example/apply/9"


def test_a_good_link_beside_a_redirect_is_the_answer(sample_app_db):
    out = unmask.settle_application_url(_fr("/redirect/x", "https://ats.example/apply"),
                                        HAYSTACK, app._aggregators())
    assert out["value"] == "https://ats.example/apply" and out["through"] is None


def test_an_applied_application_link_is_stored_with_where_it_came_from(sample_app_db):
    body = _apply(application_url="https://ats.example/apply/9?utm_source=hs").get_json()
    assert sorted(body["applied"]) == ["application_url", "posting_url"]
    assert _links("ln_masked") == (HAYSTACK, "https://ats.example/apply/9")
    events = [e for e in json.loads(_history("ln_masked")) if e["event"] == "application_url"]
    assert [e["note"] for e in events] == ["extracted from haystackapp.io"]


def test_a_link_alone_does_not_reshuffle_the_group(sample_app_db):
    """Promotion exists so the group FRONTS the better employer/title; a link doesn't."""
    conn = _db()
    try:
        conn.execute("UPDATE jobs SET canonical_id = 'ln_masked_dupe' WHERE job_id = 'ln_masked'")
        conn.execute("UPDATE jobs SET canonical_id = NULL WHERE job_id = 'ln_masked_dupe'")
        conn.commit()
    finally:
        conn.close()
    assert _apply(application_url="https://ats.example/apply").get_json()["promoted"] is False
    conn = _db()
    try:
        assert conn.execute("SELECT canonical_id FROM jobs WHERE job_id = 'ln_masked'"
                            ).fetchone()[0] == "ln_masked_dupe"
    finally:
        conn.close()


def test_a_redirect_is_refused_before_anything_is_written(sample_app_db):
    """The employer ticked beside it must not land either: one transaction, checked first."""
    resp = _apply(company_actual="Human Interest", application_url="/redirect/x?t=1.sig")
    assert resp.status_code == 409
    assert "haystackapp.io" in resp.get_json()["error"]
    conn = _db()
    try:
        assert conn.execute("SELECT company_actual FROM jobs WHERE job_id = 'ln_masked'"
                            ).fetchone()[0] is None
    finally:
        conn.close()
    assert _links("ln_masked") == (None, None)


def test_a_linkedin_application_link_is_refused(sample_app_db):
    resp = _apply(application_url="https://www.linkedin.com/jobs/view/1")
    assert resp.status_code == 400
    assert _links("ln_masked") == (None, None)

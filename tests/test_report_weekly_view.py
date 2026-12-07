"""View-level behavior of /report/weekly: which week it opens on, and the
applications-only default.

The report is evidence of job-search activity for VA unemployment, which shapes both
defaults tested here. It opens on the prior *complete* week because that's the week
being evidenced (the current one is partial by definition), and it lists only
submitted applications because that's the figure the claim turns on — with follow-up
contacts available behind a checkbox, and counted even while hidden so the page can
say what it is leaving out.

Assertions read the render context (via Flask's template_rendered signal) rather than
the HTML, so these pin behavior without freezing markup.
"""
from contextlib import contextmanager
from datetime import datetime

import pytest
from flask import template_rendered

import app

# Sample-fixture weeks (fixed timestamps, see fixtures/sample_data). Chosen by what each
# contains, so the assertions below stay meaningful:
WEEK_MIXED = "2026-06-10"    # Jun 7-13: 2 applications + 1 follow-up, in 3 employers
WEEK_APPS_ONLY = "2026-06-03"  # May 31-Jun 6: applications, no follow-ups at all
WEEK_EMPTY = "2026-06-24"    # Jun 21-27: no activity of either kind


@contextmanager
def rendered_context(flask_app):
    """Capture the context the view handed its template."""
    seen = []

    def record(sender, template, context, **extra):
        seen.append(context)

    template_rendered.connect(record, flask_app)
    try:
        yield seen
    finally:
        template_rendered.disconnect(record, flask_app)


def fetch(query: str) -> dict:
    """GET the report and return its render context, asserting the page rendered."""
    with rendered_context(app.app) as seen:
        resp = app.app.test_client().get(f"/report/weekly{query}")
    assert resp.status_code == 200
    contexts = [c for c in seen if "report" in c]
    assert len(contexts) == 1, f"expected one report render, got {len(contexts)}"
    return contexts[0]


def all_events(ctx) -> list[dict]:
    return [ev for emp in ctx["report"] for role in emp["roles"] for ev in role["events"]]


# --- Which week the report opens on ---------------------------------------------------

def test_bare_url_opens_on_the_prior_complete_week(sample_app_db, eastern_tz):
    """No ?week= must mean last week, not this one. The regression this guards is a
    report that silently covers a partial week — printed, it under-reports the claim."""
    ctx = fetch("")
    now = datetime.now()
    expected_start, expected_end = app._week_bounds(app._default_report_anchor(now))

    assert ctx["week_start_iso"] == f"{expected_start:%Y-%m-%d}"
    assert ctx["is_default_week"] is True
    assert ctx["is_current_week"] is False       # so "Next"/"This week" stay reachable
    assert not (expected_start <= now < expected_end)


def test_explicit_current_week_is_recognised_as_current(sample_app_db, eastern_tz):
    """The Next and This-week buttons disable off is_current_week, so it must still be
    true for the week containing today now that it is no longer the default."""
    ctx = fetch(f"?week={datetime.now():%Y-%m-%d}")
    assert ctx["is_current_week"] is True
    assert ctx["is_default_week"] is False


def test_malformed_week_falls_back_to_the_default_week(sample_app_db, eastern_tz):
    """A hand-mangled URL must not 500 — and must land on the default, not today."""
    ctx = fetch("?week=not-a-date")
    expected_start, _ = app._week_bounds(app._default_report_anchor(datetime.now()))
    assert ctx["week_start_iso"] == f"{expected_start:%Y-%m-%d}"
    assert ctx["is_default_week"] is True


def test_week_range_label_covers_the_shown_week(sample_app_db, eastern_tz):
    """The picker's range label and the week actually queried must not drift apart."""
    ctx = fetch(f"?week={WEEK_MIXED}")
    assert ctx["week_start_iso"] == "2026-06-07"
    assert ctx["week_range_numeric"] == "6/7/2026 – 6/13/2026"


# --- The applications-only default ----------------------------------------------------

def test_default_view_shows_only_applications(sample_app_db, eastern_tz):
    ctx = fetch(f"?week={WEEK_MIXED}")
    assert ctx["show_all"] is False
    events = all_events(ctx)
    assert events, "fixture week should contain applications"
    assert {e["kind"] for e in events} == {"applied"}
    assert ctx["n_responses"] == 0


def test_show_all_includes_follow_up_contacts(sample_app_db, eastern_tz):
    ctx = fetch(f"?week={WEEK_MIXED}&all=1")
    assert ctx["show_all"] is True
    kinds = {e["kind"] for e in all_events(ctx)}
    assert "applied" in kinds
    assert kinds - {"applied"}, "fixture week should contain a follow-up contact"
    assert ctx["n_responses"] >= 1
    assert ctx["n_hidden_responses"] == 0        # nothing is hidden in this mode


def test_a_role_whose_only_activity_was_a_follow_up_drops_out(sample_app_db, eastern_tz):
    """Not just the events: a role contacted but not applied-to in the week leaves the
    report entirely, and its employer with it if that was their only role."""
    default = fetch(f"?week={WEEK_MIXED}")
    everything = fetch(f"?week={WEEK_MIXED}&all=1")

    assert default["n_employers"] < everything["n_employers"]
    default_roles = {(e["company"], r["title"]) for e in default["report"] for r in e["roles"]}
    all_roles = {(e["company"], r["title"]) for e in everything["report"] for r in e["roles"]}
    assert default_roles < all_roles


def test_hidden_follow_ups_are_counted_not_discarded(sample_app_db, eastern_tz):
    """The default withholds real contacts, so the page has to be able to say how many.
    A zero here would mean the omission is silent."""
    default = fetch(f"?week={WEEK_MIXED}")
    everything = fetch(f"?week={WEEK_MIXED}&all=1")

    assert default["n_hidden_responses"] == everything["n_responses"] >= 1


def test_application_count_is_the_same_in_both_modes(sample_app_db, eastern_tz):
    """The filter must only ever remove follow-ups. If an application went missing (or
    appeared) when the box is ticked, one of the two counts is wrong."""
    default = fetch(f"?week={WEEK_MIXED}")
    everything = fetch(f"?week={WEEK_MIXED}&all=1")
    assert default["n_apps"] == everything["n_apps"] >= 1


def test_nothing_is_reported_hidden_when_there_are_no_follow_ups(sample_app_db, eastern_tz):
    """So the "N contacts not shown" line can't appear on a week that has none."""
    ctx = fetch(f"?week={WEEK_APPS_ONLY}")
    assert ctx["n_apps"] >= 1
    assert ctx["n_hidden_responses"] == 0


@pytest.mark.parametrize("query", [f"?week={WEEK_EMPTY}", f"?week={WEEK_EMPTY}&all=1"])
def test_empty_week_renders_in_both_modes(sample_app_db, eastern_tz, query):
    """Exercises the empty-state branch, which differs per mode."""
    ctx = fetch(query)
    assert ctx["report"] == []
    assert ctx["n_apps"] == 0 and ctx["n_responses"] == 0
# --- The unknown-company/title placeholder --------------------------------------------

def _blank_out_identity(company: str) -> None:
    """Strip every name off one sample employer's postings, so the report has to fall back."""
    import os
    import sqlite3
    con = sqlite3.connect(os.environ["JOBSEARCH_DB"])
    con.execute(
        "UPDATE jobs SET company = '', company_actual = NULL, title = '', title_actual = NULL "
        "WHERE company = ?", (company,))
    con.commit()
    con.close()


def test_placeholder_is_published_to_the_template(sample_app_db, eastern_tz):
    """report_weekly.html hides the copy-to-clipboard icons on a placeholder row, which it
    can only do if the view hands it the same value it substitutes. Pinning the context key
    keeps the template's test from quietly becoming a comparison that never matches."""
    assert fetch(f"?week={WEEK_MIXED}")["no_value"] == app.REPORT_PLACEHOLDER


def test_a_posting_with_no_names_falls_back_to_the_placeholder(sample_app_db, eastern_tz):
    """The other half: that the fallback really is REPORT_PLACEHOLDER, for both fields.
    A nameless employer still belongs in the report — it is evidence of a contact — so it
    is rendered, just without a name worth copying into a claim form."""
    _blank_out_identity("Acme Corp")
    ctx = fetch(f"?week={WEEK_MIXED}")

    placeheld = [e for e in ctx["report"] if e["company"] == app.REPORT_PLACEHOLDER]
    assert len(placeheld) == 1, "the nameless employer should still be listed, once"
    assert all(r["title"] == app.REPORT_PLACEHOLDER for r in placeheld[0]["roles"])

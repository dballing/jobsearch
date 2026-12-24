"""The run bar's "N new jobs": rows the jobs LIST gained, not postings the fetch stored.

Built on a scratch database made by the real schema code (`ingest.ensure_schema` +
`app._migrate`), so the query runs against the columns and indexes a real install has.
"""
import sqlite3
from types import SimpleNamespace

import pytest

import app
import ingest

START, END = "2026-12-19T10:00:00Z", "2026-12-19T10:05:00Z"
DURING, BEFORE, AFTER = "2026-12-19 10:02:00", "2026-12-18 09:00:00", "2026-12-19 11:00:00"


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    ingest.ensure_schema(conn)
    app._migrate(conn)
    yield conn
    conn.close()


def job(db, jid, *, root=None, search="a", seen=DURING, status="new"):
    """One posting, a member of `root`'s group when given, held by `search`."""
    db.execute("INSERT OR IGNORE INTO jobs (job_id, title, company, raw, labels, first_seen, "
               "canonical_id) VALUES (?, 't', 'c', '{}', '[]', ?, ?)", (jid, seen, root))
    db.execute("INSERT INTO job_search_state (job_id, search_id, status, first_seen) "
               "VALUES (?, ?, ?, ?)", (jid, search, status, seen))


def counts(db):
    return app._new_rows_between(db, START, END)


def test_each_new_posting_on_its_own_is_a_row(db):
    for i in range(3):
        job(db, f"j{i}")
    assert counts(db) == {"a": 3}


def test_five_reposts_of_one_role_are_one_new_job(db):
    job(db, "root")
    for i in range(4):
        job(db, f"m{i}", root="root")
    assert counts(db) == {"a": 1}


def test_a_repost_joining_a_group_already_on_the_list_is_none(db):
    """The row was there before the fetch; a fifth location under it is not a new job."""
    job(db, "root", seen=BEFORE)
    job(db, "m1", root="root")
    assert counts(db) == {}


def test_an_autoskipped_job_is_not_a_new_one(db):
    job(db, "low", status="autoskipped")
    job(db, "fine")
    assert counts(db) == {"a": 1}


def test_a_group_counts_while_any_member_is_still_new(db):
    """The list hides the autoskipped root and shows its new member, so there IS a row."""
    job(db, "root", status="autoskipped")
    job(db, "m1", root="root")
    assert counts(db) == {"a": 1}
    db.execute("UPDATE job_search_state SET status = 'autoskipped' WHERE job_id = 'm1'")
    assert counts(db) == {}


def test_a_job_new_to_one_search_counts_there_only(db):
    """Membership is per search: a posting another search has held for a day is still a new
    row on the list of the search that matched it just now."""
    job(db, "shared", search="a", seen=BEFORE)
    job(db, "shared", search="b", seen=DURING)
    assert counts(db) == {"b": 1}


def test_a_group_member_held_by_another_search_does_not_make_it_old(db):
    job(db, "root", search="b", seen=BEFORE)
    job(db, "m1", root="root", search="a")
    assert counts(db) == {"a": 1}


def test_jobs_from_a_later_run_are_not_this_ones(db):
    job(db, "later", seen=AFTER)
    assert counts(db) == {}


def test_a_group_only_a_later_run_made_new_again_does_not_count(db):
    """A row born during the run but already skipped by hand, then joined by a new posting in
    a LATER fetch, is that later run's business, not this one's."""
    job(db, "root", status="skipped")
    job(db, "m1", root="root", seen=AFTER)
    assert counts(db) == {}


def _cfg(*searches):
    return SimpleNamespace(searches=[SimpleNamespace(id=i, name=n) for i, n in searches])


def test_the_report_names_the_searches_in_manifest_order(db, monkeypatch):
    job(db, "x1", search="b")
    job(db, "x2", search="b")
    job(db, "y1", search="a")
    job(db, "gone", search="removed")      # a search no longer configured: on no list
    monkeypatch.setattr(app, "current_config",
                        lambda: _cfg(("a", "Alpha"), ("c", "Gamma"), ("b", "Beta")))
    assert app._new_rows_report(db, START, END) == (3, [["Alpha", 1], ["Beta", 2]])


def test_one_search_needs_no_breakdown(db, monkeypatch):
    job(db, "y1", search="a")
    monkeypatch.setattr(app, "current_config", lambda: _cfg(("a", "Alpha")))
    assert app._new_rows_report(db, START, END) == (1, [])


def test_the_canonical_index_exists_however_the_database_was_opened(tmp_path):
    """The bar polls this query every 30 seconds; without the index each member lookup scans
    the jobs table (0.7s on a real 1 GB database). Both startup paths must create it."""
    for opener in ("ingest", "app"):
        path = str(tmp_path / f"{opener}.db")
        if opener == "ingest":
            conn = ingest.open_db(path)
        else:
            conn = sqlite3.connect(path)
            ingest.ensure_schema(conn)
            app._migrate(conn)
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        conn.close()
        assert "idx_jobs_canonical" in names, opener


def test_the_member_lookup_uses_the_index(db):
    plan = " ".join(r[3] for r in db.execute("EXPLAIN QUERY PLAN " + app._NEW_ROWS_SQL,
                                             {"start": START, "end": END}))
    assert "idx_jobs_canonical" in plan

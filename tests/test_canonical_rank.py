"""Which posting speaks for a matched group.

A fuzzy-match group holds several copies of one job and exactly one -- the canonical root --
represents it: the jobs table renders ITS employer, the weekly contact report names ITS
company, and a later repost INHERITS its name. Whichever copy wins the first-seen race
therefore defines the job, which breaks whenever an aggregator reposts faster than the
employer's own feed. The preference order is
manual > real employer > aggregator > reject-listed.
"""
import sqlite3

import pytest

import ingest
import viability
from viability import (CANON_AGGREGATOR, CANON_BLOCKED, CANON_MANUAL, CANON_REAL,
                       canonical_rank)

AGGS = ("Haystack", "Remote Hunter", "Ladders")
REJECTS = viability.build_reject_set({"viability": {"reject_companies": ["Ladders", "Meta"]}})
DOMAINS = viability.build_reject_domain_set({"viability": {"reject_domains": ["join.com"]}})
DESC = ("We are hiring a Staff Engineer to build and operate distributed systems at scale, "
        "owning reliability, capacity and the on-call rotation for core services. ") * 6


def _rank(company, url="https://example.com/x", **kw):
    return canonical_rank({"company": company, "job_url": url, "apply_url": None},
                          aggregator_names=AGGS, reject_set=REJECTS, domain_set=DOMAINS, **kw)


# ── the ranking itself ───────────────────────────────────────────────────────────────

def test_the_four_tiers():
    assert _rank("OpenAI") == CANON_REAL
    assert _rank("Haystack") == CANON_AGGREGATOR
    assert _rank("Meta") == CANON_BLOCKED
    assert _rank("OpenAI", manually_promoted=True) == CANON_MANUAL
    assert CANON_MANUAL < CANON_REAL < CANON_AGGREGATOR < CANON_BLOCKED


def test_a_reject_listed_aggregator_lands_in_the_worse_tier():
    """Ladders is both. Blocked is checked first on purpose: a copy you've said you don't
    want should never be the face of a job you might still take another way."""
    assert _rank("Ladders") == CANON_BLOCKED


def test_a_blocked_domain_also_demotes():
    assert _rank("SomeCo", url="https://join.com/jobs/1") == CANON_BLOCKED


def test_a_manual_promotion_outranks_everything():
    """Otherwise an automatic rule silently undoes a human's choice, and they have no way to
    see why it keeps reverting."""
    assert _rank("Meta", manually_promoted=True) == CANON_MANUAL
    assert _rank("Ladders", manually_promoted=True) == CANON_MANUAL


def test_an_aggregator_name_is_matched_loosely():
    assert _rank("remote hunter") == CANON_AGGREGATOR   # respelling, see normalize_org
    assert _rank("RemoteHunter") == CANON_AGGREGATOR


# ── end to end through ingest ────────────────────────────────────────────────────────

def _item(jid, org, url=None):
    return {"id": jid, "title": "Staff Engineer", "organization": org,
            "locations_derived": ["Remote, United States"], "date_posted": "2026-12-15",
            "url": url or f"https://example.com/job/{jid}", "description_text": DESC,
            "ai_requirements_summary": "Must have 10 years of distributed systems."}


def _db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(ingest.SCHEMA)
    ingest.ensure_job_search_state(db)
    return db


SID = "default"   # the suite's ambient lens; see conftest.TEST_SEARCH_ID


def _ingest(db, *orgs, start=1001, **kw):
    for jid, org in enumerate(orgs, start=start):
        ingest.ingest(db, [_item(jid, org)], "t", actor_type="careersite", formatter=None,
                      aggregator_names=AGGS, reject_set=REJECTS, reject_domain_set=DOMAINS,
                      search_id=kw.pop("search_id", SID), **kw)


def _group(db):
    return {r["job_id"]: (r["company"], r["company_actual"], r["canonical_id"])
            for r in db.execute("SELECT job_id, company, company_actual, canonical_id FROM jobs")}


def test_a_real_posting_takes_over_from_an_aggregator_root():
    """The bug this exists to stop: the aggregator reposts first, so it won the root, and
    the genuine posting arriving next was stamped company_actual='Remote Hunter' -- the real
    job displayed, and reported, under a middleman's name."""
    db = _db()
    _ingest(db, "Remote Hunter", "OpenAI")
    g = _group(db)
    assert g["cs_1002"] == ("OpenAI", None, None), "the real posting should be the root, unstamped"
    assert g["cs_1001"][2] == "cs_1002", "the aggregator should now point at it"
    db.close()


def test_the_demoted_aggregator_is_unmasked_by_the_takeover():
    """The name inheritance still runs -- in the right direction. This is the unmask the
    user would otherwise have to do by hand."""
    db = _db()
    _ingest(db, "Remote Hunter", "OpenAI")
    assert _group(db)["cs_1001"][1] == "OpenAI"
    db.close()


def test_an_aggregator_joining_a_real_root_changes_nothing():
    """The ordinary case must keep working: the repost inherits the real employer's name and
    the root stays put."""
    db = _db()
    _ingest(db, "OpenAI", "Remote Hunter")
    g = _group(db)
    assert g["cs_1001"] == ("OpenAI", None, None)
    assert g["cs_1002"] == ("Remote Hunter", "OpenAI", "cs_1001")
    db.close()


def test_a_real_posting_does_not_displace_another_real_posting():
    """Ties don't promote, so first-seen keeps the root and a cycle causes no churn."""
    db = _db()
    _ingest(db, "OpenAI", "Anthropic")
    g = _group(db)
    assert g["cs_1001"][2] is None, "first-seen stays the root"
    assert g["cs_1002"][2] == "cs_1001"
    db.close()


def test_an_aggregator_takes_over_from_a_reject_listed_root():
    """Middle tier beats bottom tier."""
    db = _db()
    _ingest(db, "Ladders", "Haystack")
    g = _group(db)
    assert g["cs_1002"][2] is None, "the un-blocked aggregator should be the root"
    assert g["cs_1001"][2] == "cs_1002"
    db.close()


def test_a_manually_promoted_root_is_never_displaced():
    db = _db()
    _ingest(db, "Remote Hunter")
    ingest.promote_to_canonical  # the manual path writes "promoted_canonical"
    ingest.append_history(db, "cs_1001",
                          {"ts": "2026-12-16T00:00:00Z", "event": "promoted_canonical",
                           "from_canonical": "x"}, "default")
    db.commit()
    _ingest(db, "OpenAI", start=1002)
    g = _group(db)
    assert g["cs_1001"][2] is None, "a human's choice outranks the automatic rule"
    assert g["cs_1002"][2] == "cs_1001"
    db.close()


def test_an_automatic_promotion_does_not_claim_the_manual_rank():
    """Otherwise the first takeover would freeze the group against any later correction."""
    db = _db()
    _ingest(db, "Ladders", "Haystack")        # Haystack takes over automatically
    assert ingest.was_manually_promoted(db, "cs_1002") is False
    _ingest(db, "OpenAI", start=1003)         # ...and a real posting can still take over
    assert _group(db)["cs_1003"][2] is None
    db.close()


def test_was_manually_promoted_reads_any_lens():
    """History is per-lens but canonical_id is one shared column."""
    db = _db()
    _ingest(db, "Remote Hunter")
    db.execute("INSERT OR IGNORE INTO job_search_state (job_id, search_id, status) "
               "VALUES ('cs_1001', 'other_lens', 'new')")
    ingest.append_history(db, "cs_1001",
                          {"ts": "2026-12-16T00:00:00Z", "event": "promoted_canonical"},
                          "other_lens")
    db.commit()
    assert ingest.was_manually_promoted(db, "cs_1001") is True
    db.close()


def test_takeover_is_counted_in_the_run_summary():
    db = _db()
    ingest.ingest(db, [_item(1001, "Remote Hunter")], "t", actor_type="careersite",
                  formatter=None, aggregator_names=AGGS, reject_set=REJECTS,
                  reject_domain_set=DOMAINS,
                  search_id=SID)
    res = ingest.ingest(db, [_item(1002, "OpenAI")], "t", actor_type="careersite",
                        formatter=None, aggregator_names=AGGS, reject_set=REJECTS,
                        reject_domain_set=DOMAINS,
                  search_id=SID)
    assert res["canonical_takeovers"] == 1
    db.close()


def test_the_builtin_job_boards_rank_without_being_configured():
    """`is_job_board` unions the config list with viability._KNOWN_JOB_BOARDS, so a board we
    ship knowledge of is ranked even by a caller that passes no aggregator_names -- which is
    what makes this protect an installation that never wrote an [[aggregators]] block."""
    db = _db()
    for jid, org in ((1001, "Remote Hunter"), (1002, "OpenAI")):
        ingest.ingest(db, [_item(jid, org)], "t", actor_type="careersite", formatter=None, search_id=SID)
    g = _group(db)
    assert g["cs_1002"][2] is None, "the real employer should still take the root"
    assert g["cs_1001"][1] == "OpenAI", "and the demoted board still gets unmasked"
    db.close()


def test_an_unknown_board_is_indistinguishable_from_an_employer():
    """The flip side, and the reason config matters: a board nobody has named looks exactly
    like a real employer, so first-seen keeps the root and the real posting inherits ITS
    name -- the pre-existing behaviour this feature only narrows."""
    db = _db()
    for jid, org in ((1001, "Obscure Reposter LLC"), (1002, "OpenAI")):
        ingest.ingest(db, [_item(jid, org)], "t", actor_type="careersite", formatter=None, search_id=SID)
    g = _group(db)
    assert g["cs_1001"][2] is None
    assert g["cs_1002"][1] == "Obscure Reposter LLC"
    db.close()


# ── the relink path ──────────────────────────────────────────────────────────────────

def test_a_posting_already_stored_takes_over_when_it_later_joins():
    """The other join site. A job stored while nothing matched it sits unlinked; a later
    cycle finds it a group. Built by ingesting BOTH with dedup off -- so neither is linked
    to the other -- then re-ingesting the real one through a normal cycle."""
    db = _db()
    for jid, org in ((1001, "Remote Hunter"), (1002, "OpenAI")):
        ingest.ingest(db, [_item(jid, org)], "t", actor_type="careersite", formatter=None,
                      fuzzy_dedup=False,
                  search_id=SID)
    assert all(v[2] is None for v in _group(db).values()), "precondition: two unlinked roots"
    _ingest(db, "OpenAI", start=1002)
    g = _group(db)
    assert g["cs_1002"][2] is None, "the real posting should be the root"
    assert g["cs_1001"][2] == "cs_1002", "the aggregator should point at it"
    assert g["cs_1002"][1] is None, "and must not be stamped with the aggregator's name"
    db.close()


def test_the_relink_takeover_also_unmasks_the_demoted_root():
    db = _db()
    for jid, org in ((1001, "Remote Hunter"), (1002, "OpenAI")):
        ingest.ingest(db, [_item(jid, org)], "t", actor_type="careersite", formatter=None,
                      fuzzy_dedup=False,
                  search_id=SID)
    _ingest(db, "OpenAI", start=1002)
    assert _group(db)["cs_1001"][1] == "OpenAI"
    db.close()


def test_the_relink_path_leaves_an_ordinary_join_alone():
    """An aggregator relinking onto a real root must not re-root anything."""
    db = _db()
    for jid, org in ((1001, "OpenAI"), (1002, "Remote Hunter")):
        ingest.ingest(db, [_item(jid, org)], "t", actor_type="careersite", formatter=None,
                      fuzzy_dedup=False,
                  search_id=SID)
    _ingest(db, "Remote Hunter", start=1002)
    g = _group(db)
    assert g["cs_1001"][2] is None, "the real employer keeps the root"
    assert g["cs_1002"][2] == "cs_1001"
    db.close()


def test_a_job_is_never_its_own_canonical():
    """Pre-existing bug the relink takeover tripped over: a job's own GROUP MEMBER matches it
    and resolves back to it, so the relink path stored canonical_id = job_id. 1307 such rows
    exist in the live DB. Re-ingesting a root with members must leave it a root."""
    db = _db()
    _ingest(db, "OpenAI", "OpenAI Inc")          # cs_1002 joins cs_1001
    assert _group(db)["cs_1002"][2] == "cs_1001", "precondition: a real group"
    _ingest(db, "OpenAI", start=1001)            # re-ingest the ROOT -> relink path
    g = _group(db)
    assert g["cs_1001"][2] is None, f"the root must stay a root, not self-loop: {g}"
    assert not list(db.execute("SELECT 1 FROM jobs WHERE canonical_id = job_id"))
    db.close()


def test_find_canonical_does_not_offer_the_job_itself():
    """The same guarantee at the unit level, where the self-match originates."""
    db = _db()
    _ingest(db, "OpenAI", "OpenAI Inc")
    matches = ingest.find_canonical(db, "cs_1001", "Staff Engineer", "OpenAI", DESC, 0.9,
                                    search_id="default")
    assert "cs_1001" not in [m["job_id"] for m in matches]
    db.close()


def test_no_chain_is_left_behind_by_a_takeover():
    """The invariant promote_to_canonical exists to keep: roots are NULL, members point
    straight at a root, never at another member."""
    db = _db()
    _ingest(db, "Remote Hunter", "Haystack", "OpenAI")
    rows = {r["job_id"]: r["canonical_id"] for r in
            db.execute("SELECT job_id, canonical_id FROM jobs")}
    roots = [j for j, c in rows.items() if c is None]
    assert roots == ["cs_1003"], f"one root, the real employer: {rows}"
    assert all(rows[m] in roots for m in rows if rows[m] is not None), f"chain found: {rows}"
    db.close()


def test_a_takeover_is_visible_in_the_run_log():
    """A silent re-rooting is indistinguishable from the bug it fixes when reading a cron log."""
    from collections import Counter
    assert "re-rooted" in ingest._sideops(Counter({"canonical_takeovers": 2}))
    assert "re-rooted" not in ingest._sideops(Counter({"relinked": 1}))


# ── the advice config.toml.example now gives ─────────────────────────────────────────

def test_an_aggregator_name_is_loose_but_a_reject_entry_is_exact():
    """config.toml.example tells the reader to put BOTH spellings in reject_companies while
    one [[aggregators]] entry covers every respelling. If that asymmetry ever went away the
    advice would be actively misleading, so pin it rather than the prose."""
    assert viability.is_job_board("RemoteHunter", ("Remote Hunter",)), "aggregator: loose"
    one = viability.build_reject_set({"viability": {"reject_companies": ["Remote Hunter"]}})
    assert viability.is_rejected_company("Remote Hunter", one)
    assert not viability.is_rejected_company("RemoteHunter", one), "reject: exact, whole-field"
    both = viability.build_reject_set(
        {"viability": {"reject_companies": ["Remote Hunter", "RemoteHunter"]}})
    assert all(viability.is_rejected_company(s, both) for s in ("Remote Hunter", "RemoteHunter"))


def test_rejecting_a_board_does_not_demote_the_employers_own_posting():
    """The example promises a reject is decided per POSTING, so the underlying job still
    arrives from elsewhere. The group-level half of that promise: the rejected copy ranks
    worst, so the listing fronts the employer's own row."""
    db = _db()
    _ingest(db, "Ladders", "OpenAI")      # Ladders is reject-listed in REJECTS
    g = _group(db)
    assert g["cs_1002"][2] is None, "the employer's own posting heads the group"
    assert g["cs_1001"][2] == "cs_1002"
    db.close()

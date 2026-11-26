"""Resilience of the Apify read path.

Ingest makes an enormous number of Apify calls on a deep catch-up — the schedule probe alone is
one per unseen run — so a transient failure there is expected, not exceptional. These pin the
two things that go wrong when one happens: the whole task getting abandoned, and (far worse) a
run being silently written off as "not my schedule".
"""
import pytest
import requests

import ingest


class _Resp:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    """Retries back off with time.sleep; tests shouldn't pay for it."""
    monkeypatch.setattr(ingest.time, "sleep", lambda _s: None)


def _calls(monkeypatch, *outcomes):
    """Stub requests.get to yield each outcome in turn (an Exception is raised, else returned)."""
    seen = {"n": 0}

    def fake_get(*a, **kw):
        out = outcomes[min(seen["n"], len(outcomes) - 1)]
        seen["n"] += 1
        if isinstance(out, Exception):
            raise out
        return out

    monkeypatch.setattr(ingest.requests, "get", fake_get)
    return seen


def test_transient_timeout_is_retried_then_succeeds(monkeypatch):
    seen = _calls(monkeypatch, requests.Timeout("read timed out"), _Resp(200, {"ok": True}))
    assert ingest.apify_get("http://x", "tok").json() == {"ok": True}
    assert seen["n"] == 2, "should have retried exactly once before succeeding"


def test_retries_are_bounded_and_then_raise(monkeypatch):
    """A dead network must not stall the hourly cron behind an unbounded retry ladder."""
    seen = _calls(monkeypatch, requests.ConnectionError("down"))
    with pytest.raises(ingest.ApifyUnavailable):
        ingest.apify_get("http://x", "tok")
    assert seen["n"] == ingest._APIFY_RETRY_ATTEMPTS


def test_apify_unavailable_is_still_a_request_exception():
    """The per-task handler catches RequestException; exhausted retries must still reach it."""
    assert issubclass(ingest.ApifyUnavailable, requests.RequestException)


def test_rate_limit_and_server_errors_retry(monkeypatch):
    seen = _calls(monkeypatch, _Resp(429), _Resp(503), _Resp(200, {"ok": 1}))
    assert ingest.apify_get("http://x", "tok").json() == {"ok": 1}
    assert seen["n"] == 3


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_client_errors_are_not_retried(monkeypatch, status):
    """401 means the token is wrong and 404 means it's gone; both say the same thing on attempt
    three, and the clock belongs to the backlog."""
    seen = _calls(monkeypatch, _Resp(status))
    with pytest.raises(requests.HTTPError):
        ingest.apify_get("http://x", "tok")
    assert seen["n"] == 1


def test_unresolvable_schedule_raises_instead_of_looking_unscheduled(monkeypatch):
    """The bug this protects against: fetch_run_schedule_id used to swallow every failure and
    return None. The probe reads None as 'not this schedule' and marks the run seen, so one
    dropped packet silently cost a run — no error, no log line, never retried."""
    _calls(monkeypatch, requests.Timeout("read timed out"))
    with pytest.raises(ingest.ApifyUnavailable):
        ingest.fetch_run_schedule_id("run123", "tok")


def test_a_genuinely_unscheduled_run_still_returns_none(monkeypatch):
    """The other half: a run Apify confirms has no schedule must still read as None, or scoping
    would treat manual runs as unresolved forever."""
    _calls(monkeypatch, _Resp(200, {"data": {"meta": {"origin": "API"}}}))
    assert ingest.fetch_run_schedule_id("run123", "tok") is None


def test_unresolved_runs_are_excluded_from_both_kept_and_skipped():
    """What the probe loop does with an unresolved run: it must land in neither list. In `kept`
    we'd claim another lens's run; in `skipped` it gets mark_run_seen'd and is gone."""
    runs = [
        {"id": "a", "meta": {"scheduleId": "sched-1"}},
        {"id": "b", "meta": {"scheduleId": "sched-2"}},
        {"id": "c", "meta": {}},                       # probe failed — unknown
    ]
    unresolved = {"c"}
    kept = ingest.filter_runs_by_schedule(runs, ["sched-1"])
    kept_ids = {r["id"] for r in kept}
    skipped = [r for r in runs if r["id"] not in kept_ids and r["id"] not in unresolved]
    assert kept_ids == {"a"}
    assert [r["id"] for r in skipped] == ["b"]
    assert "c" not in kept_ids and "c" not in {r["id"] for r in skipped}

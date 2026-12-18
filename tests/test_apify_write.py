"""The Apify writer and the detail reads, offline.

The writer's one network seam is `apify_write._send`; every test replaces it. The request
SHAPES asserted here are the ones confirmed against the live API with throwaway objects
(see the module docstring), so a test failing here is a shape drifting from what works.
"""
import json

import pytest
import requests

import apify_catalog
import apify_write as aw


class _Resp:
    def __init__(self, status, payload=None):
        self.status_code = status
        self._payload = payload
        self.content = b"x" if payload is not None else b""

    def json(self):
        return self._payload


@pytest.fixture
def sent(monkeypatch):
    """Record every write; answer from a queue of (status, payload) or exceptions."""
    calls, answers = [], []

    def fake(method, url, json=None, timeout=None, headers=None):
        calls.append({"method": method, "url": url, "json": json,
                      "auth": (headers or {}).get("Authorization")})
        answer = answers.pop(0) if answers else (200, {"data": {}})
        if isinstance(answer, Exception):
            raise answer
        return _Resp(*answer)

    monkeypatch.setattr(aw, "_send", fake)
    return calls, answers


def test_creating_a_task_posts_the_payload_and_returns_the_task(sent):
    calls, answers = sent
    answers.append((201, {"data": {"id": "T1", "name": "tpm"}}))
    assert aw.create_task({"name": "tpm", "actId": "a"}, "tok") == {"id": "T1", "name": "tpm"}
    assert calls == [{"method": "POST", "url": f"{aw.APIFY_BASE}/actor-tasks",
                      "json": {"name": "tpm", "actId": "a"}, "auth": "Bearer tok"}]


def test_a_task_edit_sends_the_COMPLETE_input_to_the_task_itself():
    """The `…/input` endpoint can't remove a key (null is a 400, verified live); a PUT of the
    task with `input` replaces it. Renaming a deprecated field depends on exactly this."""
    import inspect
    src = inspect.getsource(aw.replace_task_input)
    assert '"PUT", f"actor-tasks/{task_id}"' in src and '{"input": new_input}' in src


def test_a_schedule_edit_sends_every_action(sent):
    calls, _ = sent
    actions = [{"id": "a1"}, {"id": "a2"}]
    aw.replace_schedule_actions("S1", actions, "tok")
    assert calls[0]["method"] == "PUT" and calls[0]["json"] == {"actions": actions}


@pytest.mark.parametrize("exc", [requests.Timeout("slow"), requests.ConnectionError("gone")])
def test_a_lost_write_is_ambiguous_and_never_retried(sent, exc):
    """A POST that timed out may have created the task; retrying would create a second."""
    calls, answers = sent
    answers.append(exc)
    with pytest.raises(aw.ApifyWriteError) as err:
        aw.create_task({"name": "tpm"}, "tok")
    assert err.value.ambiguous and len(calls) == 1


@pytest.mark.parametrize("status,needle", [
    (401, "rejected the token"),
    (403, "isn't allowed"),
    (404, "couldn't find"),
])
def test_refusals_say_what_kind_of_problem_it_is(sent, status, needle):
    _calls, answers = sent
    answers.append((status, {"error": {"message": "nope"}}))
    with pytest.raises(aw.ApifyWriteError) as err:
        aw.create_schedule({"name": "s"}, "tok")
    assert needle in err.value.message and not err.value.ambiguous
    assert err.value.status == status


def test_apifys_own_reason_is_passed_through(sent):
    """The live 409 for a taken name reads well on its own; rewording it would lose the name."""
    _calls, answers = sent
    answers.append((409, {"error": {"type": "actor-task-name-not-unique",
                                    "message": 'Some other Actor task already has this name ("tpm").'}}))
    with pytest.raises(aw.ApifyWriteError) as err:
        aw.create_task({"name": "tpm"}, "tok")
    assert 'already has this name ("tpm")' in err.value.message


# ── Details ───────────────────────────────────────────────────────────────────────────────

def _catalog():
    return apify_catalog.Catalog(
        tasks=apify_catalog.parse_tasks([{"id": "T1", "name": "a"}, {"id": "T2", "name": "b"}]),
        schedules=apify_catalog.parse_schedules([{"id": "S1", "name": "s"}]),
        fetched_at=0)


def test_details_skip_a_task_deleted_since_the_list_was_cached(tmp_path):
    """Seen on the real account: the 24h list still named two tasks that had been deleted."""
    got = {"actor-tasks/T1": {"id": "T1"}, "actor-tasks/T2": None, "schedules/S1": {"id": "S1"}}
    d = apify_catalog.load_details("tok", _catalog(), cache_path=str(tmp_path / "d.json"),
                                   now=100, get=got.__getitem__)
    assert d.tasks == {"T1": {"id": "T1"}} and d.schedules == {"S1": {"id": "S1"}}


def test_details_are_cached_and_a_failure_falls_back_to_the_cache(tmp_path):
    path = str(tmp_path / "d.json")
    apify_catalog.load_details("tok", _catalog(), cache_path=path, now=100,
                               get=lambda p: {"id": p})
    fresh = apify_catalog.load_details("tok", _catalog(), cache_path=path, now=200,
                                       get=lambda p: pytest.fail("cache was fresh"))
    assert fresh.fetched_at == 100

    def boom(_p):
        raise RuntimeError("apify down")
    stale = apify_catalog.load_details("tok", _catalog(), cache_path=path,
                                       now=100 + apify_catalog.CACHE_TTL_SECONDS + 1, get=boom)
    assert stale is not None and stale.fetched_at == 100


def test_no_details_without_a_token_or_a_list():
    assert apify_catalog.load_details(None, _catalog(), get=pytest.fail) is None
    assert apify_catalog.load_details("tok", None, get=pytest.fail) is None


def test_invalidating_drops_both_the_list_and_the_details(tmp_path):
    lst = apify_catalog.cache_path_for("tok", str(tmp_path))
    det = apify_catalog.details_path_for("tok", str(tmp_path))
    for p in (lst, det):
        with open(p, "w") as fh:
            json.dump({}, fh)
    apify_catalog.invalidate_cache("tok", str(tmp_path))
    assert not any((tmp_path / p).exists() for p in (lst, det))

"""The only module that WRITES to Apify. Everything else in the app reads.

Each request shape here was confirmed against the live API with throwaway objects (2026-12-18)
rather than taken from the reference, because the reference contradicts itself:

* A schedule action is ``{"type": "RUN_ACTOR_TASK", "actorTaskId": …, "input": {…}}`` — the
  shape real schedules return. The documented request schema (`RUN_ACTOR` + `runInput`) is not
  what the API stores for a task.
* ``PUT /schedules/{id}`` with ``actions`` REPLACES the array wholesale (one action sent, one
  left), keeping the ids of the actions sent back. So an edit must send every action.
* A key cannot be removed through ``PUT /actor-tasks/{id}/input`` — a null value is a 400. But
  ``PUT /actor-tasks/{id}`` with an ``input`` object REPLACES the input, so the way to rename a
  deprecated field is to send the complete patched input there.
* A taken task name is a 409 ``actor-task-name-not-unique`` with a readable message.

**No write is retried.** `ingest.apify_get` retries because a read is idempotent; a POST that
timed out may well have succeeded, and retrying it creates a duplicate task or schedule on
someone's account. A timeout or a dropped connection is therefore reported as AMBIGUOUS, and the
caller re-reads to say which way it went.

Reads go through `ingest.apify_get` so they keep its one retry policy.
"""
from __future__ import annotations

import requests

APIFY_BASE = "https://api.apify.com/v2"
_TIMEOUT = 30

# The single HTTP seam for writes, so tests stub one name rather than `requests` wholesale.
_send = requests.request


class ApifyWriteError(Exception):
    """A write that failed, in words. ``ambiguous`` means it may have happened anyway."""

    def __init__(self, message: str, *, status: "int | None" = None, ambiguous: bool = False):
        super().__init__(message)
        self.message = message
        self.status = status
        self.ambiguous = ambiguous


def _describe(status: int, body: object, what: str) -> str:
    """One sentence for a failed request.

    401 and 403 are worded differently on purpose — the `_apify_username` lesson: a token Apify
    doesn't accept and a token that lacks a permission (a scoped token without "Run" on the
    actor, or "Create" on schedules) need different fixes, and calling both "rejected" would
    have someone re-pasting a token that was fine."""
    err = (body or {}).get("error") if isinstance(body, dict) else None
    detail = (err or {}).get("message") if isinstance(err, dict) else None
    if status == 401:
        return f"Apify rejected the token while trying to {what}. Check it on the shared tab."
    if status == 403:
        return (f"The token isn't allowed to {what}. A scoped token needs “Run” on the actor "
                f"and “Create” on schedules — or use an unscoped personal token."
                + (f" (Apify: {detail})" if detail else ""))
    if status == 404:
        return f"Apify couldn't find it while trying to {what} — it may have been deleted."
    return (f"Apify refused to {what}: {detail}" if detail else
            f"Apify answered HTTP {status} while trying to {what}.")


def _write(method: str, path: str, token: str, body: "dict | None", what: str) -> "dict | None":
    try:
        resp = _send(method, f"{APIFY_BASE}/{path}", json=body, timeout=_TIMEOUT,
                     headers={"Authorization": f"Bearer {token}"})
    except (requests.ConnectionError, requests.Timeout) as e:
        raise ApifyWriteError(
            f"Lost contact with Apify while trying to {what} ({type(e).__name__}); it may or "
            f"may not have happened.", ambiguous=True) from e
    try:
        data = resp.json() if resp.content else None
    except ValueError:
        data = None
    if resp.status_code >= 300:
        raise ApifyWriteError(_describe(resp.status_code, data, what), status=resp.status_code)
    return (data or {}).get("data") if isinstance(data, dict) else None


def create_task(payload: dict, token: str) -> dict:
    return _write("POST", "actor-tasks", token, payload,
                  f"create the task {payload.get('name')!r}")


def create_schedule(payload: dict, token: str) -> dict:
    return _write("POST", "schedules", token, payload,
                  f"create the schedule {payload.get('name')!r}")


def delete_task(task_id: str, token: str) -> None:
    """Rollback only: undoing a task this request created a moment ago."""
    _write("DELETE", f"actor-tasks/{task_id}", token, None, "remove the half-created task")


def replace_task_input(task_id: str, new_input: dict, token: str, name: str = "") -> dict:
    """Send a task's COMPLETE input — the only way a key can be removed (see the docstring)."""
    return _write("PUT", f"actor-tasks/{task_id}", token, {"input": new_input},
                  f"update the task {name or task_id!r}")


def replace_schedule_actions(schedule_id: str, actions: list, token: str,
                             name: str = "") -> dict:
    """Send a schedule's COMPLETE action list. The API replaces the array, so an action left
    out here is a region deleted on the account."""
    return _write("PUT", f"schedules/{schedule_id}", token, {"actions": actions},
                  f"update the schedule {name or schedule_id!r}")


def get_task(task_id: str, token: str) -> "dict | None":
    return _read(f"actor-tasks/{task_id}", token)


def get_schedule(schedule_id: str, token: str) -> "dict | None":
    return _read(f"schedules/{schedule_id}", token)


def _read(path: str, token: str) -> "dict | None":
    """A detail read, or None when the object is gone (404). Other failures raise."""
    from ingest import apify_get, ApifyUnavailable
    try:
        return (apify_get(f"{APIFY_BASE}/{path}", token, timeout=15).json() or {}).get("data")
    except requests.HTTPError as e:
        status = e.response.status_code if e.response is not None else None
        if status == 404:
            return None
        raise ApifyWriteError(_describe(status or 0, None, "read it back"), status=status) from e
    except ApifyUnavailable as e:
        raise ApifyWriteError(f"Couldn't reach Apify to read it back ({e}).",
                              ambiguous=True) from e

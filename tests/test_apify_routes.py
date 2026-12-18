"""The Apify tab's routes: `GET /settings/apify`, `POST /settings/apify/adopt`, `POST …/create`.

These are the only routes that change something OUTSIDE this machine, so the guards are what
is under test, each against what reached the (fake) account rather than the status code alone:

- the two-call protocol — no write of any kind without `confirm`;
- adopt's `modifiedAt` round-trip, its backup written BEFORE the change, a PUT that keeps every
  action and key it was not asked to touch, and an outcome reported from a RE-READ;
- create's order (task → schedule → feed), the rollback delete when the schedule fails, and the
  feed being fail-soft once the Apify half exists.

The account is `fixtures/apify_account.json` (a real one, de-identified), held by `FakeApify`,
which stands in for `apify_write`'s functions and `apify_catalog`'s readers. The HTTP layer
underneath — no retries on a write, 401 vs 403 — is `test_apify_write.py`'s subject.
"""
import copy
import json
import tomllib
from pathlib import Path

import pytest

import app
import apify_catalog
import apify_write
import config
from conftest import TEST_SEARCH_ID


_FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "apify_account.json").read_text())

_SYSTEM = ('[basics]\napi_token = "apify_api_NOT-A-REAL-TOKEN"\n'
           'username = "someone"\n')
_LENS = '[viability]\nenabled = false\n'

_EDITED = "2026-12-18T12:00:00.000Z"      # what a write stamps, so a re-read can tell


class FakeApify:
    """The account. Writes change it (and its `modifiedAt`), as the real one would."""

    def __init__(self):
        self.tasks = {t["id"]: copy.deepcopy(t) for t in _FIXTURE["tasks"]}
        self.schedules = {s["id"]: copy.deepcopy(s) for s in _FIXTURE["schedules"]}
        self.calls: list[tuple] = []
        self.fail: dict[str, Exception] = {}
        self.ignore_writes = False         # Apify says 200 and changes nothing
        self.at_write: list = []           # whatever a test wants sampled at PUT time
        self.sample = None
        self.invalidated = 0

    def _call(self, name, *args):
        self.calls.append((name, *args))
        if name in self.fail:
            raise self.fail[name]

    def writes(self):
        return [c for c in self.calls if not c[0].startswith("get_")]

    # ── apify_write ──
    def get_task(self, task_id, token):
        self._call("get_task", task_id)
        return copy.deepcopy(self.tasks.get(task_id))

    def get_schedule(self, schedule_id, token):
        self._call("get_schedule", schedule_id)
        return copy.deepcopy(self.schedules.get(schedule_id))

    def replace_task_input(self, task_id, new_input, token, name=""):
        if self.sample:
            self.at_write.append(self.sample())
        self._call("replace_task_input", task_id, copy.deepcopy(new_input))
        if not self.ignore_writes:
            self.tasks[task_id].update(input=copy.deepcopy(new_input), modifiedAt=_EDITED)

    def replace_schedule_actions(self, schedule_id, actions, token, name=""):
        if self.sample:
            self.at_write.append(self.sample())
        self._call("replace_schedule_actions", schedule_id, copy.deepcopy(actions))
        if not self.ignore_writes:
            self.schedules[schedule_id].update(actions=copy.deepcopy(actions),
                                               modifiedAt=_EDITED)

    def create_task(self, payload, token):
        self._call("create_task", copy.deepcopy(payload))
        task = dict(copy.deepcopy(payload), id="newtask", modifiedAt=_EDITED)
        self.tasks["newtask"] = task
        return task

    def create_schedule(self, payload, token):
        self._call("create_schedule", copy.deepcopy(payload))
        sched = dict(copy.deepcopy(payload), id="newsched", modifiedAt=_EDITED)
        self.schedules["newsched"] = sched
        return sched

    def delete_task(self, task_id, token):
        self._call("delete_task", task_id)
        self.tasks.pop(task_id, None)

    # ── apify_catalog ──
    def catalog(self):
        return apify_catalog.Catalog(
            tasks=apify_catalog.parse_tasks(list(self.tasks.values())),
            schedules=apify_catalog.parse_schedules(list(self.schedules.values())),
            fetched_at=1.0)

    def details(self):
        return apify_catalog.Details(tasks=copy.deepcopy(self.tasks),
                                     schedules=copy.deepcopy(self.schedules), fetched_at=1.0)


@pytest.fixture
def client():
    app.app.config.update(TESTING=True)
    return app.app.test_client()


@pytest.fixture
def lens(config_file, tmp_path, monkeypatch):
    """A loadable config with a token, and the lens file the create route may add a feed to."""
    canonical = config_file(_SYSTEM, lens=_LENS)
    monkeypatch.setattr(app, "_active_config", config.load_config(canonical))
    monkeypatch.setattr(app, "_active_mtime", 0.0)
    return tmp_path / "searches" / f"{TEST_SEARCH_ID}.toml"


@pytest.fixture
def account(monkeypatch, tmp_path, lens):
    fake = FakeApify()
    for name in ("get_task", "get_schedule", "replace_task_input", "replace_schedule_actions",
                 "create_task", "create_schedule", "delete_task"):
        monkeypatch.setattr(apify_write, name, getattr(fake, name))
    monkeypatch.setattr(apify_catalog, "load_catalog", lambda token, **kw: fake.catalog())
    monkeypatch.setattr(apify_catalog, "load_details", lambda token, catalog, **kw: fake.details())

    def invalidate(token, directory=None):
        fake.invalidated += 1
    monkeypatch.setattr(apify_catalog, "invalidate_cache", invalidate)
    monkeypatch.setattr(app, "APIFY_BACKUP_DIR", tmp_path / "apify-backups")
    return fake


def _post(client, url, **body):
    resp = client.post(url, json=body)
    return resp.status_code, resp.get_json()


def _adopt(client, fake, what, oid, codes="all", modified_at=None, confirm=False):
    store = fake.tasks if what == "task" else fake.schedules
    body = {"object": what, "id": oid, "codes": codes,
            "modified_at": modified_at or store[oid]["modifiedAt"]}
    if confirm:
        body["confirm"] = True
    return _post(client, "/settings/apify/adopt", **body)


def _backups(tmp_path):
    d = tmp_path / "apify-backups"
    return sorted(d.iterdir()) if d.exists() else []


# ── The tab ────────────────────────────────────────────────────────────────────────────────

def test_the_tab_renders_the_account(client, account):
    resp = client.get("/settings/apify")
    assert resp.status_code == 200
    assert account.writes() == []


def test_re_reading_drops_the_cache(client, account):
    client.get("/settings/apify")
    assert account.invalidated == 0
    client.get("/settings/apify?refresh=1")
    assert account.invalidated == 1


def test_the_tab_renders_without_a_token(client, config_file, monkeypatch):
    canonical = config_file('[basics]\nusername = "someone"\n', lens=_LENS)
    monkeypatch.setattr(app, "_active_config", config.load_config(canonical))
    monkeypatch.setattr(app, "_active_mtime", 0.0)
    assert client.get("/settings/apify").status_code == 200


# ── Adopt ──────────────────────────────────────────────────────────────────────────────────

def test_adopt_without_confirm_returns_the_plan_and_writes_nothing(client, account, tmp_path):
    status, data = _adopt(client, account, "schedule", "sched-tpm-usa")
    assert status == 200 and data["plan"] and data["name"] == "job-search-schedule-tpm-usa"
    assert account.writes() == []
    assert _backups(tmp_path) == []


def test_adopt_refuses_an_object_edited_since_the_page_loaded(client, account, tmp_path):
    status, data = _adopt(client, account, "schedule", "sched-tpm-usa",
                          modified_at="2020-01-01T00:00:00.000Z", confirm=True)
    assert status == 409 and data["error"] == "stale"
    assert account.writes() == []
    assert _backups(tmp_path) == []
    assert account.invalidated == 1        # so the reload the message asks for sees the edit


def test_adopt_backs_up_the_object_BEFORE_changing_it(client, account, tmp_path):
    before = copy.deepcopy(account.schedules["sched-tpm-usa"])
    account.sample = lambda: [json.loads(p.read_text()) for p in _backups(tmp_path)]
    status, data = _adopt(client, account, "schedule", "sched-tpm-usa", confirm=True)
    assert status == 200, data
    assert account.at_write == [[before]]
    assert data["backup"] == str(_backups(tmp_path)[0])


def test_a_schedule_fix_keeps_every_action_and_key_it_was_not_asked_to_touch(client, account):
    before = copy.deepcopy(account.schedules["sched-tpm-usa"]["actions"])
    _adopt(client, account, "schedule", "sched-tpm-usa", confirm=True)
    [(_name, sid, sent)] = account.writes()
    assert sid == "sched-tpm-usa"
    assert [a["id"] for a in sent] == [a["id"] for a in before]
    for old, new in zip(before, sent):
        assert {k: v for k, v in new.items() if k != "input"} == \
               {k: v for k, v in old.items() if k != "input"}
        # Only the window was added; the region's own keys are exactly as they were.
        assert new["input"] == dict(old["input"], timeRange="1h")


def test_a_task_fix_renames_the_deprecated_field_and_keeps_the_rest(client, account):
    before = copy.deepcopy(account.tasks["task03"]["input"])
    assert "EmploymentTypeFilter" in before and "aiEmploymentTypeFilter" not in before
    status, data = _adopt(client, account, "task", "task03",
                          codes=["deprecated:EmploymentTypeFilter"], confirm=True)
    assert status == 200, data
    [(_name, tid, sent)] = account.writes()
    assert tid == "task03"
    assert "EmploymentTypeFilter" not in sent
    assert sent["aiEmploymentTypeFilter"]
    untouched = set(before) - {"EmploymentTypeFilter"}
    assert {k: sent[k] for k in untouched} == {k: before[k] for k in untouched}


def test_only_the_named_finding_is_applied(client, account):
    _adopt(client, account, "task", "task03", codes=["deprecated:aiHasSalary"], confirm=True)
    [(_name, _tid, sent)] = account.writes()
    assert "aiHasSalary" not in sent
    assert "EmploymentTypeFilter" in sent          # not asked for, so still there


def test_findings_are_rederived_on_the_server_not_trusted_from_the_page(client, account):
    status, data = _adopt(client, account, "task", "task03", codes=["descriptionType"],
                          confirm=True)
    assert status == 409 and data["error"] == "nothing"
    assert account.writes() == []


def test_adopt_reports_the_outcome_from_a_re_read(client, account):
    """Apify answering 200 is not the claim; "the finding is gone" is. A write that was
    accepted and didn't stick must say so."""
    account.ignore_writes = True
    status, data = _adopt(client, account, "schedule", "sched-tpm-usa", confirm=True)
    assert status == 200
    assert data["ok"] is False and data["remaining"] == ["window"]
    assert account.calls[-1] == ("get_schedule", "sched-tpm-usa")

    account.ignore_writes = False
    account.schedules["sched-tpm-usa"]["modifiedAt"] = _FIXTURE["schedules"][4]["modifiedAt"]
    _status, data = _adopt(client, account, "schedule", "sched-tpm-usa", confirm=True)
    assert data["ok"] is True and data["remaining"] == []


def test_a_lost_adopt_write_is_ambiguous_and_names_the_backup(client, account, tmp_path):
    account.fail["replace_schedule_actions"] = apify_write.ApifyWriteError(
        "Apify didn't answer.", ambiguous=True)
    status, data = _adopt(client, account, "schedule", "sched-tpm-usa", confirm=True)
    assert status == 502 and data["ambiguous"] is True
    assert "Reload the tab" in data["message"]
    assert str(_backups(tmp_path)[0]) in data["message"]
    assert account.invalidated == 1


def test_adopting_something_already_gone_is_a_404(client, account):
    stamp = account.schedules["sched-tpm-usa"]["modifiedAt"]
    del account.schedules["sched-tpm-usa"]
    status, data = _adopt(client, account, "schedule", "sched-tpm-usa", modified_at=stamp,
                          confirm=True)
    assert status == 404 and data["error"] == "gone"
    assert account.writes() == []


def test_a_successful_adopt_drops_the_cache(client, account):
    _adopt(client, account, "schedule", "sched-tpm-usa", confirm=True)
    assert account.invalidated == 1


# ── Create ─────────────────────────────────────────────────────────────────────────────────

def _create(client, confirm=False, **over):
    body = {"kind": "linkedin", "task_name": "new-tpm", "cadence": "12h", "enabled": False,
            "task": {"titleSearch": ["Program Manager"]},
            "regions": [{"label": "dc", "locations": ["Virginia, United States"]},
                        {"label": "tx", "locations": ["Texas, United States"]}],
            "search_id": TEST_SEARCH_ID}
    body.update(over)
    if confirm:
        body["confirm"] = True
    return _post(client, "/settings/apify/create", **body)


def test_create_without_confirm_returns_the_plan_and_writes_nothing(client, account, lens):
    before = lens.read_text()
    status, data = _create(client)
    assert status == 200 and data["plan"]
    # limit 500 × 2 runs a day × 2 regions — a job count, never dollars.
    assert data["ceiling"] == 2000
    assert account.writes() == []
    assert lens.read_text() == before


def test_create_refuses_a_name_the_account_already_has(client, account):
    status, data = _create(client, task_name="linkedin-tpm", confirm=True)
    assert status == 400 and "linkedin-tpm" in data["message"]
    assert account.writes() == []


def test_create_refuses_when_the_account_cannot_be_listed(client, account, monkeypatch):
    monkeypatch.setattr(apify_catalog, "load_catalog", lambda token, **kw: None)
    status, _data = _create(client, confirm=True)
    assert status == 502
    assert account.writes() == []


def test_create_makes_the_task_then_the_schedule_then_the_feed(client, account, lens):
    status, data = _create(client, confirm=True)
    assert status == 200 and data["ok"], data
    assert [c[0] for c in account.writes()] == ["create_task", "create_schedule"]
    task_payload = account.writes()[0][1]
    assert task_payload["input"]["descriptionType"] == "text"
    assert "EmploymentTypeFilter" not in task_payload["input"]
    sched = account.writes()[1][1]
    assert sched["name"] == "new-tpm-schedule" and sched["isEnabled"] is False
    assert {a["actorTaskId"] for a in sched["actions"]} == {"newtask"}
    # The window rides on each region's action, from the cadence (twice a day → 24h).
    assert [(a["input"]["_jobsearch_label"], a["input"]["timeRange"])
            for a in sched["actions"]] == [("dc", "24h"), ("tx", "24h")]
    [feed] = tomllib.loads(lens.read_text())["tasks"]
    # LinkedIn is written as NO actor line — the file convention, "absent = linkedin".
    assert feed["name"] == "new-tpm" and feed.get("actor", "linkedin") == "linkedin"
    assert feed["label_from_input"] == "_jobsearch_label"
    assert feed["schedule_name"] in ("new-tpm-schedule", ["new-tpm-schedule"])
    assert account.invalidated >= 1


def test_create_without_a_search_adds_no_feed(client, account, lens):
    before = lens.read_text()
    status, data = _create(client, search_id="", confirm=True)
    assert status == 200 and data["ok"]
    assert lens.read_text() == before


def test_a_failed_schedule_removes_the_task_again(client, account):
    account.fail["create_schedule"] = apify_write.ApifyWriteError("Apify refused.", status=400)
    status, data = _create(client, confirm=True)
    assert status == 502
    assert [c[0] for c in account.writes()] == ["create_task", "create_schedule", "delete_task"]
    assert account.writes()[-1][1] == "newtask"
    assert "removed again" in data["message"]
    assert "newtask" not in account.tasks


def test_a_task_that_cannot_be_removed_again_is_named(client, account):
    account.fail["create_schedule"] = apify_write.ApifyWriteError("Apify refused.", status=400)
    account.fail["delete_task"] = apify_write.ApifyWriteError("Nope.", status=500)
    status, data = _create(client, confirm=True)
    assert status == 502
    assert "'new-tpm'" in data["message"] and "could not be removed" in data["message"]


def test_a_lost_task_write_creates_no_schedule_and_says_it_may_exist(client, account):
    account.fail["create_task"] = apify_write.ApifyWriteError(
        "Apify didn't answer.", ambiguous=True)
    status, data = _create(client, confirm=True)
    assert status == 502 and data["ambiguous"] is True
    assert [c[0] for c in account.writes()] == ["create_task"]
    assert "whether the task exists" in data["message"]


def test_a_feed_that_cannot_be_added_is_fail_soft(client, account, lens, monkeypatch):
    """The task and schedule exist by then, and (unless disabled) are running; calling the
    whole thing a failure would be wrong about the half that happened."""
    monkeypatch.setattr(app, "_append_feed", lambda *a, **kw: (500, "The disk is full."))
    before = lens.read_text()
    status, data = _create(client, confirm=True)
    assert status == 200 and data["ok"]
    assert [c[0] for c in account.writes()] == ["create_task", "create_schedule"]
    assert "The disk is full." in data["message"]
    assert "new-tpm-schedule" in data["message"]       # enough to add it by hand
    assert lens.read_text() == before


def test_a_feed_the_search_already_has_is_refused_before_anything_is_created(
        client, account, lens, monkeypatch):
    """Found by the fail-soft test: `_append_feed` leaves duplicates to its caller, so without
    this the task and schedule would be created and then left running, read by nothing."""
    lens.write_text(_LENS + '\n[[tasks]]\nname = "new-tpm"\n')
    monkeypatch.setattr(app, "_active_config",
                        config.load_config(lens.parent.parent / "config.toml"))
    before = lens.read_text()
    status, data = _create(client, confirm=True)
    assert status == 400 and "already has a feed" in data["message"]
    assert account.writes() == []
    assert lens.read_text() == before


@pytest.mark.parametrize("over, needle", [
    ({"kind": ""}, "kind"),
    ({"cadence": "1h"}, "how often"),
    ({"regions": [{"label": "dc"}, {"label": "dc", "locations": ["Texas"]}]}, "labelled"),
    ({"task": {}}, "at least one"),
    ({"search_id": "nope"}, "No such search"),
])
def test_create_refuses_an_incomplete_form(client, account, over, needle):
    status, data = _create(client, confirm=True, **over)
    assert status == 400 and needle in data["message"]
    assert account.writes() == []


def test_create_needs_a_token(client, config_file, monkeypatch):
    canonical = config_file('[basics]\nusername = "someone"\n', lens=_LENS)
    monkeypatch.setattr(app, "_active_config", config.load_config(canonical))
    monkeypatch.setattr(app, "_active_mtime", 0.0)
    status, data = _create(client, confirm=True)
    assert status == 400 and data["error"] == "no_token"

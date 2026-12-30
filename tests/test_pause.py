"""The global pause: recordings are accepted and wait, nothing is marked, paid or lost."""

import threading

import pytest
from sqlalchemy import select

from speaking_reviewer import runtime, worker
from speaking_reviewer.api.assessments import DEFAULT_NOTICE
from speaking_reviewer.config import get_settings
from speaking_reviewer.models import Assessment, AssessmentStatus, SettingVersion, UsageEntry
from speaking_reviewer.pipeline import AssessmentPipeline
from speaking_reviewer.storage import get_storage
from tests.conftest import ADMIN
from tests.test_pipeline import FakeFeedback, FakeProvider, submit

STATE, MESSAGE = "service.state", "service.message"
TEXT = "بنحدّث الخدمة، ونرجع الساعة 6."


def patch(client, version, changes):
    body = {"version": version, "changed_by": "ops", "changes": changes}
    return client.patch("/admin/settings", json=body, headers=ADMIN)


def answer(client, tenant, job_id):
    return client.get(f"/v1/assessments/{job_id}", headers=tenant["headers"]).json()


def work(rounds=4):
    """A worker's own loop, a few times round."""
    stop, left = threading.Event(), [rounds]
    pipeline = AssessmentPipeline(FakeProvider(), get_storage(), FakeFeedback(), settings=runtime.current)
    asked = []

    def counted(job):
        asked.append(job.attempt_id)
        return pipeline(job)

    def wait(_=None):
        left[0] -= 1
        if left[0] <= 0:
            stop.set()

    stop.wait = wait  # it idles after each round without work
    worker.run(counted, stop)
    return asked


def test_paused_recordings_are_accepted_wait_with_the_message_and_go_on_in_order(client, tenant, db):
    assert patch(client, 0, {STATE: "paused", MESSAGE: TEXT}).status_code == 200
    ids = []
    for n in range(3):
        r = submit(client, tenant, attempt=f"a{n}")
        assert (r.status_code, r.json()["status"], r.json()["notice"]) == (202, "queued", TEXT)
        ids.append(r.json()["id"])
    assert submit(client, tenant, attempt="a0").json()["notice"] == TEXT  # the same request again
    assert work() == []
    assert client.get("/admin/providers", headers=ADMIN).json()["service_state"] == "paused"
    assert set(db.scalars(select(Assessment.status))) == {AssessmentStatus.QUEUED}
    assert db.scalars(select(UsageEntry)).all() == []

    assert patch(client, 1, {STATE: "on"}).status_code == 200
    assert answer(client, tenant, ids[0])["notice"] is None
    assert work() == ["a0", "a1", "a2"]
    assert {answer(client, tenant, i)["status"] for i in ids} == {"done"}
    assert client.get("/admin/providers", headers=ADMIN).json()["service_state"] == "on"


def test_a_finished_result_has_no_notice(client, tenant):
    job = submit(client, tenant).json()["id"]
    work()
    patch(client, 0, {STATE: "paused", MESSAGE: TEXT})
    body = answer(client, tenant, job)
    assert (body["status"], body["notice"]) == ("done", None)


def test_a_pause_needs_a_message_and_keeps_it(client):
    refused = {"errors": {MESSAGE: "required"}}
    assert patch(client, 0, {STATE: "paused"}).json() == refused
    assert patch(client, 0, {MESSAGE: TEXT}).status_code == 200  # may be written before
    assert patch(client, 1, {STATE: "paused"}).status_code == 200
    r = patch(client, 2, {MESSAGE: None})
    assert (r.status_code, r.json()) == (422, refused)
    assert patch(client, 2, {MESSAGE: None, STATE: None}).status_code == 200


@pytest.mark.parametrize(
    ("name", "value", "code"),
    [
        (STATE, "off", "not_a_choice"),
        (STATE, True, "wrong_type"),
        (MESSAGE, "  ", "required"),
        (MESSAGE, "ا" * 201, "too_long"),
        (MESSAGE, "Back at six", "not_arabic"),
        (MESSAGE, "سطر\nتاني", "wrong_type"),
        (MESSAGE, 5, "wrong_type"),
    ],
)
def test_wrong_values(client, name, value, code):
    r = patch(client, 0, {name: value})
    assert (r.status_code, r.json()) == (422, {"errors": {name: code}})


def test_a_state_that_cannot_be_read_pauses_a_new_process(client, tenant, db):
    db.add(SettingVersion(version=1, changed_by="x", changes=[], overrides={STATE: "half"}))
    db.commit()
    assert submit(client, tenant).json()["notice"] == DEFAULT_NOTICE
    assert work() == []
    shown = client.get("/admin/settings", headers=ADMIN).json()["settings"][STATE]
    assert (shown["value"], shown["problem"]) == ("paused", "not_a_choice")
    assert patch(client, 1, {STATE: "on"}).status_code == 200
    assert work() == ["att-1"]


def test_a_pause_from_the_env_without_a_message_blocks_only_its_own_settings(client, tenant, monkeypatch):
    monkeypatch.setenv("AISR_SERVICE_STATE", "paused")
    get_settings.cache_clear()
    assert submit(client, tenant).json()["notice"] == DEFAULT_NOTICE
    assert patch(client, 0, {"feedback.explained_words": 5}).status_code == 200
    assert patch(client, 1, {STATE: "paused"}).json() == {"errors": {MESSAGE: "required"}}
    assert patch(client, 1, {STATE: "on"}).status_code == 200

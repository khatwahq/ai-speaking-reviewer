"""The limits the panel can change: recordings at the same time, the feedback's length, words with their own note."""

import json
import threading
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from speaking_reviewer import jobs, runtime
from speaking_reviewer.db import get_session
from speaking_reviewer.feedback import FeedbackInput, FeedbackResult, WordError, voice
from speaking_reviewer.feedback.prompt import build_user_message
from speaking_reviewer.models import Assessment, AssessmentStatus
from speaking_reviewer.pipeline import AssessmentPipeline
from speaking_reviewer.storage import get_storage
from tests.conftest import ADMIN
from tests.feedback.replies import reply
from tests.test_pipeline import FakeProvider, submit


def patch(client, version, changes):
    body = {"version": version, "changed_by": "owner", "changes": changes}
    return client.patch("/admin/settings", json=body, headers=ADMIN)


def test_never_more_than_the_limit_at_the_same_time(client, tenant, db):
    for n in range(6):
        submit(client, tenant, attempt=f"a{n}")
    start, claimed = threading.Barrier(6), []

    def worker():
        sessions = get_session()
        session = next(sessions)
        start.wait()
        if job := jobs.claim_next(session, limit=2):
            claimed.append(job.attempt_id)
        sessions.close()

    threads = [threading.Thread(target=worker) for _ in range(6)]
    [t.start() for t in threads]
    [t.join(20) for t in threads]
    assert len(claimed) == 2 and jobs.claim_next(db, limit=2) is None
    assert jobs.claim_next(db, limit=3) is not None


def test_a_dead_workers_place_is_free_again_after_its_lease(client, tenant, db):
    submit(client, tenant, attempt="a")
    submit(client, tenant, attempt="b")
    assert jobs.claim_next(db, limit=1).attempt_id == "a"
    assert jobs.claim_next(db, limit=1) is None
    db.execute(update(Assessment).values(locked_at=datetime.now(UTC) - jobs.LEASE - timedelta(seconds=1)))
    db.commit()
    assert jobs.claim_next(db, limit=1) is not None


def test_an_old_dead_recording_on_the_way_does_not_open_the_door(client, tenant, db):
    """Giving one up commits, which gives the lock back: the next look must ask again."""
    old = datetime.now(UTC) - jobs.LEASE - timedelta(seconds=1)
    submit(client, tenant, attempt="dead")
    db.execute(update(Assessment).values(status=AssessmentStatus.PROCESSING, runs=jobs.MAX_RUNS, locked_at=old))
    db.commit()
    submit(client, tenant, attempt="new")
    assert jobs.claim_next(db, limit=1).attempt_id == "new"
    states = dict(db.execute(select(Assessment.attempt_id, Assessment.status)).all())
    assert states == {"dead": AssessmentStatus.FAILED, "new": AssessmentStatus.PROCESSING}


def test_the_feedback_limits_reach_the_text(client, tenant, db):
    seen = []

    class Client:
        name, model = "anthropic", "m"

        def generate(self, data):
            seen.append(json.loads(build_user_message(data))["word_errors"])
            long = ("السرعة مناسبة جدًا للنص ده وده بيساعد اللي بيسمعك.", "وصلت لآخر الجملة من غير ما تقف في النص.")
            fixes = ("كرّر النص بصوت عالي مرتين كل يوم قبل ما تسجّل تاني.", "اسمع الجملة الأول وبعدين قولها على مهلك.")
            return FeedbackResult(reply(strengths=long, fixes=fixes), "anthropic")

    def text(attempt):
        job = submit(client, tenant, attempt=attempt).json()["id"]
        worker = AssessmentPipeline(FakeProvider(), get_storage(), Client(), settings=runtime.current)
        assert jobs.run_once(db, worker)
        return client.get(f"/v1/assessments/{job}", headers=tenant["headers"]).json()["evaluation"]

    before = text("a")
    assert patch(client, 0, {"feedback.max_characters": 420, "feedback.explained_words": 0}).status_code == 200
    assert len(text("b")) <= 420 and len(before) <= 480
    assert seen[-1] == []


@pytest.mark.parametrize("most", [420, 480])
def test_the_shortest_setting_still_holds_the_longest_single_parts(most):
    data = FeedbackInput(95, 90, 95, "a", "a", [], max_characters=most)
    full = voice.Reply("م" * voice.SUMMARY_MAX, ["ق" * voice.STRENGTH_MAX] * 2, ["ف" * voice.FIX_MAX] * 2)
    assert len(voice.compose(full, data)) <= most


def test_only_the_first_wrong_words_get_a_note_from_the_ai():
    errors = [WordError(f"w{i}", "omission", 0) for i in range(5)]
    data = FeedbackInput(80, 80, 80, "a", "a", errors, explained_words=2)
    assert [i for i, _ in voice.sent_errors(data)] == [0, 1]


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("service.concurrency", 0),
        ("service.concurrency", 21),
        ("feedback.max_characters", 419),
        ("feedback.max_characters", 481),
        ("feedback.explained_words", 11),
        ("feedback.explained_words", -1),
    ],
)
def test_out_of_range(client, name, value):
    r = patch(client, 0, {name: value})
    assert (r.status_code, r.json()) == (422, {"errors": {name: "out_of_range"}})

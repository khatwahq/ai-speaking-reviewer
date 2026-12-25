"""Calls we paid for and charged to no client: in the provider's total, never in a client's cost."""

import json
from datetime import UTC, datetime, timedelta

import anthropic
import httpx
import httpx2
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from speaking_reviewer import jobs, uncharged, worker
from speaking_reviewer.feedback import FeedbackInput
from speaking_reviewer.feedback.anthropic_client import AnthropicFeedbackClient
from speaking_reviewer.feedback.deepseek import DeepSeekFeedbackClient, FeedbackError
from speaking_reviewer.feedback.service import FeedbackChain
from speaking_reviewer.models import Assessment, AssessmentStatus, UnchargedSpend, UsageEntry
from speaking_reviewer.pipeline import AssessmentPipeline
from speaking_reviewer.storage import get_storage
from tests.conftest import ADMIN
from tests.feedback.replies import reply
from tests.test_pipeline import FakeFeedback, azure, submit

DATA = FeedbackInput(accuracy=80, fluency=80, completeness=80, transcript="a", reference_text="a")


def _rows(db):
    db.rollback()
    return sorted((u.provider, u.kind, u.micro_usd) for u in db.scalars(select(UnchargedSpend)))


def _spend(client):
    today = datetime.now(UTC).date()
    params = {"from": str(today - timedelta(days=1)), "to": str(today + timedelta(days=1))}
    report = client.get("/admin/reports/provider-spend", params=params, headers=ADMIN).json()
    costs = client.get("/admin/reports/costs", headers=ADMIN).json()["totals"]["cost_micro_usd"]
    return report, {p["id"]: p for p in report["providers"]}, costs


def _claude(content, category):
    usage = {"input_tokens": 1000, "output_tokens": 100}
    message = {"id": "m", "type": "message", "role": "assistant", "model": "claude-haiku-5-5", "usage": usage}
    details = {"type": "refusal", "category": category, "explanation": None}
    message |= {"content": content, "stop_reason": "refusal", "stop_details": details}
    http = anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json=message)))
    return AnthropicFeedbackClient("x", sdk=anthropic.Anthropic(api_key="x", max_retries=0, http_client=http))


SOME = [{"type": "text", "text": "partial"}]


@pytest.mark.parametrize(
    ("content", "category", "cost"),
    [
        ([], "cyber", 0),
        ([], "general_harms", 0),
        ([], None, 0),
        ([], "bio", 150),
        ([], "reasoning_extraction", 150),
        (SOME, "cyber", 150),
        (SOME, None, 150),
    ],
)
def test_a_refusal_costs_what_anthropic_bills_for_it(content, category, cost):
    with pytest.raises(FeedbackError) as ei:
        _claude(content, category).generate(DATA)
    assert (ei.value.code, ei.value.cost_micro_usd) == ("refused", cost)


def test_a_paid_refusal_is_recorded_and_the_next_provider_is_the_one_charged(client, tenant, db):
    submit(client, tenant)
    chain = FeedbackChain([_claude(SOME, "bio"), FakeFeedback()], lost=uncharged.record)
    jobs.run_once(db, AssessmentPipeline(azure(), get_storage(), chain, lost=uncharged.record))
    entry = db.scalars(select(UsageEntry)).one()
    assert (entry.feedback_provider, entry.feedback_cost_micro_usd) == ("deepseek", 7)
    assert _rows(db) == [("anthropic", "failed_call", 150)]
    report, by_id, costs = _spend(client)
    assert (by_id["anthropic"]["total_micro_usd"], by_id["anthropic"]["uncharged_micro_usd"]) == (150, 150)
    assert [d["micro_usd"] for d in by_id["anthropic"]["days"]] == [150]
    assert by_id["azure_speech"]["uncharged_micro_usd"] == 0
    assert costs == entry.cost_micro_usd  # the client's cost does not carry it
    assert report["total_micro_usd"] == costs + 150 and report["unsplit_total_micro_usd"] == 0


@pytest.mark.parametrize("reply", [{"RecognitionStatus": "NoMatch"}, {"RecognitionStatus": "Success"}, ["odd"]])
def test_an_unusable_azure_answer_was_paid_for(client, tenant, db, reply):
    submit(client, tenant)
    provider = azure(lambda _: httpx.Response(200, json=reply))
    jobs.run_once(db, AssessmentPipeline(provider, get_storage(), FakeFeedback(), lost=uncharged.record))
    ((name, kind, cost),) = _rows(db)
    assert (name, kind) == ("azure_speech", "failed_call") and cost > 250  # about a second of audio at $1 an hour
    assert db.scalars(select(UsageEntry)).all() == []


def _odd(best=None, word=None, **top):
    """A normal answer with one odd field."""
    scores = {"AccuracyScore": 80, "FluencyScore": 80, "CompletenessScore": 80}
    words = [{"Word": "a", "AccuracyScore": 80, "ErrorType": "None", "Phonemes": []} | (word or {})]
    return {"RecognitionStatus": "Success", "NBest": [scores | {"Display": "a", "Words": words} | (best or {})]} | top


@pytest.mark.parametrize(
    "reply",
    [
        _odd({"AccuracyScore": "high"}),
        _odd({"AccuracyScore": None}),
        _odd({"FluencyScore": float("nan")}),
        _odd({"PronScore": float("inf")}),
        _odd({"Words": "a"}),
        _odd({"AccuracyScore": False}),
        _odd({"CompletenessScore": None, "Words": []}),
        _odd(word={"Phonemes": ["a"]}),
        _odd(NBest=["text"]),
        _odd(NBest=[{"Display": "a"}]),  # no scores at all: never shown to the student as 0
    ],
)
def test_an_odd_field_is_counted_and_the_attempt_is_tried_again(client, tenant, db, reply):
    submit(client, tenant)
    provider = azure(lambda _: httpx.Response(200, content=json.dumps(reply)))
    pipeline = AssessmentPipeline(provider, get_storage(), FakeFeedback(), lost=uncharged.record)
    now = datetime.now(UTC)
    jobs.run_once(db, pipeline, now)
    assert db.scalars(select(Assessment)).one().status == AssessmentStatus.QUEUED
    for i in range(1, jobs.MAX_RUNS):
        jobs.run_once(db, pipeline, now + timedelta(hours=i))
    db.rollback()
    job = db.scalars(select(Assessment)).one()
    assert (job.status, job.result) == (AssessmentStatus.FAILED, None)  # a failure, never a false score
    assert [(p, k) for p, k, _ in _rows(db)] == [("azure_speech", "failed_call")] * jobs.MAX_RUNS
    assert db.scalars(select(UsageEntry)).all() == []


@pytest.mark.parametrize(
    "reply",
    [_odd({"Words": None}), _odd(word={"ErrorType": None}), _odd(word={"Phonemes": None, "Word": None})]
    + [_odd(word={"AccuracyScore": odd}) for odd in ("high", float("nan"), True)]
    + [_odd(word={"Phonemes": [{"Phoneme": "a", "AccuracyScore": float("nan")}]})],
)
def test_a_missing_detail_does_not_cost_the_student_the_result(client, tenant, db, reply):
    submit(client, tenant)
    provider = azure(lambda _: httpx.Response(200, content=json.dumps(reply)))
    jobs.run_once(db, AssessmentPipeline(provider, get_storage(), FakeFeedback(), lost=uncharged.record))
    assert db.scalars(select(Assessment)).one().result["scores"]["accuracy"] == 80
    assert _rows(db) == []


def test_a_missing_completeness_is_the_share_of_words_that_were_read(client, tenant, db):
    submit(client, tenant)
    kinds = ["None", "Mispronunciation", "Omission", "Insertion", "None"]
    words = [{"Word": "a", "AccuracyScore": 80, "ErrorType": k} for k in kinds]
    provider = azure(lambda _: httpx.Response(200, json=_odd({"CompletenessScore": None, "Words": words})))
    jobs.run_once(db, AssessmentPipeline(provider, get_storage(), FakeFeedback()))
    assert db.scalars(select(Assessment)).one().result["scores"]["completeness"] == 75


def test_negative_token_counts_do_not_cost_the_result(client, tenant, db):
    usage = {"prompt_cache_hit_tokens": -5, "prompt_cache_miss_tokens": 10, "completion_tokens": -1}
    body = {"choices": [{"message": {"content": reply()}}], "usage": usage}
    deepseek = DeepSeekFeedbackClient("k", transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body)))
    submit(client, tenant)
    jobs.run_once(db, AssessmentPipeline(azure(), get_storage(), deepseek))
    entry = db.scalars(select(UsageEntry)).one()
    assert (entry.feedback_tokens_cached, entry.feedback_tokens_in, entry.feedback_tokens_out) == (0, 10, 0)


def test_a_dead_database_while_charging_leaves_the_amounts_in_the_log(client, tenant, db, monkeypatch, caplog):
    submit(client, tenant)
    scalar = db.scalar

    def broken(*args, **kwargs):
        monkeypatch.setattr(db, "scalar", dead)
        raise RuntimeError("gone")

    def dead(*args, **kwargs):
        raise RuntimeError("still gone")

    monkeypatch.setattr(jobs.ledger, "charge", broken)
    assert jobs.run_once(db, AssessmentPipeline(azure(), get_storage(), FakeFeedback()))
    monkeypatch.setattr(db, "scalar", scalar)
    assert "7 of deepseek are in no record" in caplog.text and "micro-USD of azure" in caplog.text
    assert db.scalars(select(Assessment)).one().status == AssessmentStatus.PROCESSING  # the lease brings it back


def test_a_commit_whose_answer_was_lost_is_not_counted_twice(client, tenant, db, monkeypatch):
    submit(client, tenant)
    commit, seen = db.commit, []

    def lossy():
        charging = any(isinstance(o, UsageEntry) for o in db.new) or db.info.pop("charging", False)
        commit()
        if charging and not seen:
            seen.append(1)
            raise RuntimeError("connection lost")

    charge = jobs.ledger.charge

    def marked(*args, **kwargs):
        db.info["charging"] = True
        return charge(*args, **kwargs)

    monkeypatch.setattr(jobs.ledger, "charge", marked)
    monkeypatch.setattr(db, "commit", lossy)
    jobs.run_once(db, AssessmentPipeline(azure(), get_storage(), FakeFeedback()))
    assert seen and _rows(db) == [] and len(db.scalars(select(UsageEntry)).all()) == 1
    assert db.scalars(select(Assessment)).one().status == AssessmentStatus.DONE


@pytest.mark.parametrize("status", [401, 429, 500, 400])
def test_a_call_azure_did_not_answer_costs_nothing(client, tenant, db, status):
    submit(client, tenant)
    provider = azure(lambda _: httpx.Response(status, json={}))
    jobs.run_once(db, AssessmentPipeline(provider, get_storage(), FakeFeedback(), lost=uncharged.record))
    assert _rows(db) == []


def test_a_late_result_is_recorded_once_and_the_kept_one_is_charged(client, tenant, db):
    submit(client, tenant)
    pipeline = AssessmentPipeline(azure(), get_storage(), FakeFeedback(), lost=uncharged.record)
    start = datetime.now(UTC)
    later = start + jobs.LEASE + timedelta(seconds=1)

    def slow(job):  # another worker takes the job over and finishes it first
        sessions = worker.get_session()
        assert jobs.run_once(next(sessions), pipeline, later)
        sessions.close()
        return pipeline(job)

    jobs.run_once(db, slow, start)
    entry = db.scalars(select(UsageEntry)).one()
    assert _rows(db) == [
        ("azure_speech", "dropped_result", entry.speech_cost_micro_usd),
        ("deepseek", "dropped_result", 7),
    ]


def test_a_failed_charge_records_what_was_paid(client, tenant, db, monkeypatch):
    submit(client, tenant)

    def broken(*args, **kwargs):
        raise RuntimeError("ledger down")

    monkeypatch.setattr(jobs.ledger, "charge", broken)
    jobs.run_once(db, AssessmentPipeline(azure(), get_storage(), FakeFeedback()))
    assert [(p, k) for p, k, _ in _rows(db)] == [("azure_speech", "dropped_result"), ("deepseek", "dropped_result")]


def test_a_normal_attempt_records_nothing_here(client, tenant, db):
    submit(client, tenant)
    jobs.run_once(db, AssessmentPipeline(azure(), get_storage(), FakeFeedback(), lost=uncharged.record))
    assert _rows(db) == [] and len(db.scalars(select(UsageEntry)).all()) == 1


def test_recording_never_raises_and_the_rows_are_append_only(db, monkeypatch):
    uncharged.record("anthropic", "failed_call", 5)
    for sql in ("UPDATE uncharged_spend SET micro_usd = 1", "DELETE FROM uncharged_spend", "TRUNCATE uncharged_spend"):
        with pytest.raises(DBAPIError, match="append-only"):
            db.execute(text(sql))
        db.rollback()

    def down():
        raise RuntimeError("database down")
        yield

    monkeypatch.setattr(uncharged, "get_session", down)
    uncharged.record("anthropic", "failed_call", 5)

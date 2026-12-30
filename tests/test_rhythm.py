"""Pauses against punctuation, from the word times that come with every score."""

import httpx
import pytest

from speaking_reviewer import jobs, rhythm
from speaking_reviewer.pipeline import AssessmentPipeline
from speaking_reviewer.providers import WordResult
from speaking_reviewer.storage import get_storage
from tests.providers.test_azure import provider as azure_provider
from tests.providers.test_azure import run
from tests.test_pipeline import SPEECH, FakeFeedback, azure, submit


def words(*spec):
    """(word, gap after it in ms[, error type]): each word takes 300 ms."""
    out, at = [], 0
    for word, gap, *kind in spec:
        out.append(WordResult(word, 90, kind[0] if kind else "None", start_ms=at, duration_ms=300))
        at += 300 + gap
    return tuple(out)


def seen(result):
    return [(i["mark"], i["status"]) for i in result["rhythm"]]


def test_punctuation_says_where_a_pause_belongs():
    r = rhythm.assess("Yes, I can. Now go.", words(("yes", 250), ("i", 500), ("can", 50), ("now", 0), ("go", 0)))
    assert seen(r) == [
        ("short_pause", "matched"),
        (None, "unexpected"),
        ("end", "missed"),
        (None, "matched"),
        ("end", None),  # the last word
    ]
    assert r["rhythm_score"] == 50 and r["rhythm_version"] == 1
    assert [i["pause_ms"] for i in r["rhythm"]] == [250, 500, 50, 0, None]


@pytest.mark.parametrize(("gap", "status"), [(199, "missed"), (200, "matched"), (2000, "matched")])
def test_an_expected_pause(gap, status):
    assert rhythm.assess("a, b", words(("a", gap), ("b", 0)))["rhythm"][0]["status"] == status


@pytest.mark.parametrize(("gap", "status"), [(399, "matched"), (400, "unexpected")])
def test_an_unexpected_pause(gap, status):
    assert rhythm.assess("a b", words(("a", gap), ("b", 0)))["rhythm"][0]["status"] == status


def test_abbreviations_numbers_and_dashes():
    said = words(("mr", 0), ("lee", 0), ("am", 0), ("3", 0), ("may", 0), ("so", 0), ("ok", 0))
    r = rhythm.assess('Mr. Lee am 3. May - so "ok."', said)
    assert [i["mark"] for i in r["rhythm"]] == [None, None, None, None, "short_pause", None, "end"]


@pytest.mark.parametrize("word", ["1990.", "3.", "2.5.", "U.S.", "a.m.", "J.", "etc.", "Mr.", '"etc."'])
@pytest.mark.parametrize("pause", [0, 900])
def test_a_full_stop_that_may_not_end_a_sentence_is_never_held_against_the_student(word, pause):
    r = rhythm.assess(f"so {word} Then", words(("so", 0), ("x", pause), ("then", 0)))
    assert (r["rhythm"][1]["mark"], r["rhythm"][1]["status"], r["rhythm"][1]["pause_ms"]) == (None, None, pause)
    assert r["rhythm_score"] == 100  # only the place before it counts


@pytest.mark.parametrize("word", ["1990?", "ok.", "3.5", "a.m.,"])
def test_what_is_clear_stays_judged(word):
    r = rhythm.assess(f"{word} then", words(("x", 900), ("then", 0)))
    assert r["rhythm"][0]["status"] == ("unexpected" if word == "3.5" else "matched")


def test_what_cannot_be_judged_is_not_a_mistake():
    r = rhythm.assess(
        "a b c d", words(("a", 900), ("um", 900, "Insertion"), ("b", 900), ("c", 0, "Omission"), ("d", 0))
    )
    assert [i["status"] for i in r["rhythm"]] == [None, None, None, None] and r["rhythm_score"] is None


@pytest.mark.parametrize(
    "heard",
    [
        words(("well", 0), ("known", 0), ("fact", 0)),  # the provider split a word: the numbering would slip
        (WordResult("well-known", 90, "None"), WordResult("fact", 90, "None")),  # no times
        (),
    ],
)
def test_nothing_is_said_when_we_cannot_tell(heard):
    assert rhythm.assess("well-known fact", heard) is None


def answer(**word):
    scores = {"AccuracyScore": 80, "FluencyScore": 80, "CompletenessScore": 100}
    first = {"Word": "red", "AccuracyScore": 80, "Offset": 1_000_000, "Duration": 3_000_000} | word
    second = {"Word": "fox", "AccuracyScore": 80, "Offset": 11_000_000, "Duration": 3_000_000}
    return {"RecognitionStatus": "Success", "NBest": [scores | {"Words": [first, second]}]}


def test_azure_times_are_read_and_odd_ones_cost_nothing():
    parsed = run(lambda _: httpx.Response(200, json=answer())).words
    assert [(w.start_ms, w.duration_ms) for w in parsed] == [(100, 300), (1100, 300)]
    odd = run(lambda _: httpx.Response(200, json=answer(Offset="x", Duration=-1, Feedback="x"))).words
    assert (odd[0].start_ms, odd[0].duration_ms, odd[0].heard_break) == (None, None, None)


def test_the_result_has_the_pauses_and_the_scores_stay(client, tenant, db):
    job = submit(client, tenant).json()["id"]
    handler = lambda _: httpx.Response(200, json=answer())  # noqa: E731
    before = client.get(f"/v1/assessments/{job}", headers=tenant["headers"]).json()
    assert (before["rhythm_version"], before["rhythm"]) == (None, None)
    # "the red fox" has three words and Azure heard two: nothing can be said, and the result is whole
    assert jobs.run_once(db, AssessmentPipeline(azure(handler), get_storage(), FakeFeedback()))
    body = client.get(f"/v1/assessments/{job}", headers=tenant["headers"]).json()
    assert body["status"] == "done" and body["rhythm"] is None and body["scores"]["fluency"] == 80

    data = {"student_ref": "s", "attempt_id": "two", "reference_text": "Red fox."}
    audio = {"audio": ("a.wav", SPEECH, "audio/wav")}
    job = client.post("/v1/assessments", data=data, files=audio, headers=tenant["headers"]).json()["id"]
    assert jobs.run_once(db, AssessmentPipeline(azure(handler), get_storage(), FakeFeedback()))
    body = client.get(f"/v1/assessments/{job}", headers=tenant["headers"]).json()
    assert (body["rhythm_version"], body["rhythm_score"]) == (1, 0)
    assert body["rhythm"][0] == {"index": 0, "mark": None, "status": "unexpected", "pause_ms": 700, "azure_break": None}
    assert body["scores"]["fluency"] == 80


@pytest.mark.parametrize(
    ("verdict", "expected"),
    [
        ({"UnexpectedBreak": {"Confidence": 0.9}}, "unexpected"),
        ({"MissingBreak": {"Confidence": 1.0}}, "missing"),
        ({"MissingBreak": {"Confidence": 0.5}}, None),
        ({}, None),
    ],
)
def test_azures_own_verdict_only_with_prosody(verdict, expected):
    body = answer(Feedback={"Prosody": {"Break": verdict}})
    body["NBest"][0]["ProsodyScore"] = 80
    provider = azure_provider(lambda _: httpx.Response(200, json=body))
    assert provider.assess(SPEECH, "wav", "Red fox.", "en-US", prosody=True).words[0].heard_break == expected
    assert provider.assess(SPEECH, "wav", "Red fox.", "en-US").words[0].heard_break is None

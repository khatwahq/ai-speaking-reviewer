"""The teacher's marks and notes: checked for the editor, never a reason to refuse a student, judged and kept apart."""

import json

import httpx
import pytest
from sqlalchemy import select

from speaking_reviewer import jobs, rhythm, rhythm_marks
from speaking_reviewer.config import get_settings
from speaking_reviewer.models import Assessment
from speaking_reviewer.pipeline import AssessmentPipeline
from speaking_reviewer.storage import get_storage
from tests.test_pipeline import SPEECH, FakeFeedback, azure
from tests.test_rhythm import words

TEXT = "I would like to book a table for two, please."
NOTE = {"index": 6, "hint": "TAY-bul", "ipa": "ˈteɪ.bəl", "syllables": ["ta", "ble"], "stress": 0}
MARKS = [
    {"after": 2, "mark": "short_pause"},
    {"after": 6, "mark": "link"},
    {"after": 8, "mark": "long_pause"},
    {"after": 9, "mark": "end"},
]


def codes(given):
    return [(p["path"], p["code"]) for p in rhythm_marks.problems(TEXT, given)]


def test_the_documents_example_is_valid():
    assert codes({"marks": MARKS, "notes": [NOTE], "count_in_fluency": False}) == []
    assert codes({}) == []


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ([], ("", "wrong_type")),
        ({"extra": 1}, ("", "wrong_type")),
        ({"count_in_fluency": 1}, ("count_in_fluency", "wrong_type")),
        ({"marks": {}}, ("marks", "wrong_type")),
        ({"marks": [1]}, ("marks[0]", "wrong_type")),
        ({"marks": [{"after": True, "mark": "end"}]}, ("marks[0].after", "wrong_type")),
        ({"marks": [{"after": 10, "mark": "end"}]}, ("marks[0].after", "no_such_word")),
        ({"marks": [{"after": -1, "mark": "end"}]}, ("marks[0].after", "no_such_word")),
        ({"marks": [{"after": 1, "mark": "end"}, {"after": 1, "mark": "link"}]}, ("marks[1].after", "repeated")),
        ({"marks": [{"after": 1, "mark": ["end"]}]}, ("marks[0].mark", "unknown_mark")),
        ({"marks": [{"after": 9, "mark": "link"}]}, ("marks[0].mark", "only_end_here")),
        ({"notes": [{"index": 6}]}, ("notes[0]", "empty_note")),
        ({"notes": [{"index": 6, "hint": " "}]}, ("notes[0].hint", "empty_note")),
        ({"notes": [{"index": 6, "hint": "a" * 41}]}, ("notes[0].hint", "too_long")),
        ({"notes": [{"index": 6, "hint": "a\x00"}]}, ("notes[0].hint", "wrong_type")),
        ({"notes": [{"index": 6, "hint": "\ud800"}]}, ("notes[0].hint", "wrong_type")),
        ({"notes": [{"index": 6, "ipa": "/x/"}]}, ("notes[0].ipa", "wrong_type")),
        (
            {"notes": [{"index": 6, "syllables": ["ta", "bel"], "stress": 0}]},
            ("notes[0].syllables", "syllables_do_not_match"),
        ),
        ({"notes": [{"index": 6, "syllables": ["ta", "ble"], "stress": 2}]}, ("notes[0].stress", "no_such_syllable")),
        ({"notes": [{"index": 6, "syllables": ["ta", "ble"]}]}, ("notes[0].stress", "no_such_syllable")),
        ({"notes": [{"index": 6, "stress": 0}]}, ("notes[0].syllables", "wrong_type")),
        ({"notes": [{"index": 6, "hint": "a" * 33_000}]}, ("", "too_big")),
    ],
)
def test_each_mistake_has_its_code(given, expected):
    assert codes(given) == [expected]


def test_punctuation_is_not_part_of_the_syllables():
    assert codes({"notes": [{"index": 8, "syllables": ["Two"], "stress": 0}]}) == []


def test_the_editors_check(client, tenant):
    body = {"reference_text": TEXT, "rhythm": {"marks": [{"after": 40, "mark": "end"}]}}
    r = client.post("/v1/rhythm/check", json=body, headers=tenant["headers"])
    assert r.json() == {"words": TEXT.split(), "errors": [{"path": "marks[0].after", "code": "no_such_word"}]}
    assert client.post("/v1/rhythm/check", json=body).status_code == 401


# screen 68: a pause after "like", one between "table" and "for", none after "two"
SAID = [
    ("i", 0),
    ("would", 0),
    ("like", 310),
    ("to", 0),
    ("book", 0),
    ("a", 0),
    ("table", 420),
    ("for", 0),
    ("two", 60),
]


def test_one_of_three_as_on_the_screen():
    r = rhythm.assess(TEXT, words(*SAID, ("please", 0)), MARKS)
    shown = [(i["index"], i["mark"], i["status"], i["pause_ms"]) for i in r["rhythm"] if i["mark"]]
    assert shown == [
        (2, "short_pause", "matched", 310),
        (6, "link", "unexpected", 420),
        (8, "long_pause", "missed", 60),
        (9, "end", "matched", None),
    ]
    assert r["rhythm_score"] == 33
    assert {i["status"] for i in r["rhythm"] if not i["mark"]} == {None}  # places the teacher left open


@pytest.mark.parametrize(
    ("mark", "pause", "status"),
    [
        ("link", 199, "matched"),
        ("link", 200, "unexpected"),
        ("long_pause", 399, "missed"),
        ("long_pause", 400, "matched"),
    ],
)
def test_the_limits(mark, pause, status):
    r = rhythm.assess("a b", words(("a", pause), ("b", 0)), [{"after": 0, "mark": mark}])
    assert r["rhythm"][0]["status"] == status


def test_the_last_word_not_read_is_a_missed_end_and_not_counted():
    r = rhythm.assess("a b c", words(("a", 0), ("b", 0), ("c", 0, "Omission")), [{"after": 2, "mark": "end"}])
    assert (r["rhythm"][2]["status"], r["rhythm_score"]) == ("missed", None)


def send(client, tenant, rhythm=None, attempt="a", text="Red fox."):
    data = {"student_ref": "s", "attempt_id": attempt, "reference_text": text}
    if rhythm is not None:
        data["rhythm"] = rhythm if isinstance(rhythm, str) else json.dumps(rhythm)
    audio = {"audio": ("a.wav", SPEECH, "audio/wav")}
    return client.post("/v1/assessments", data=data, files=audio, headers=tenant["headers"])


def mark(client, tenant, db, **kw):
    """Azure hears a 700 ms pause between "red" (badly said) and "fox"."""
    first = {"Word": "red", "AccuracyScore": 30, "ErrorType": "Mispronunciation", "Offset": 0, "Duration": 3_000_000}
    second = {"Word": "fox", "AccuracyScore": 80, "Offset": 10_000_000, "Duration": 3_000_000}
    scores = {"AccuracyScore": 80, "FluencyScore": 80, "CompletenessScore": 100, "Words": [first, second]}
    body = {"RecognitionStatus": "Success", "NBest": [scores]}
    sent = send(client, tenant, **kw)
    assert sent.status_code == 202, sent.text
    provider = azure(lambda _: httpx.Response(200, json=body))
    assert jobs.run_once(db, AssessmentPipeline(provider, get_storage(), FakeFeedback()))
    return client.get(f"/v1/assessments/{sent.json()['id']}", headers=tenant["headers"]).json()


def test_a_long_pause_in_the_right_place_and_the_note_on_the_wrong_word(client, tenant, db):
    note = {"index": 0, "hint": "RED"}
    r = mark(client, tenant, db, rhythm={"marks": [{"after": 0, "mark": "long_pause"}], "notes": [note]})
    assert (r["rhythm"][0]["status"], r["rhythm_score"], r["rhythm_error"]) == ("matched", 100, "")
    assert [(e["word"], e["note"]) for e in r["word_errors"]] == [("red", note)]
    assert (r["scores"]["fluency"], r["fluency_without_rhythm"]) == (80, None)


def test_counting_the_pauses_in_fluency_keeps_the_old_number(client, tenant, db):
    marks = {"marks": [{"after": 0, "mark": "link"}], "count_in_fluency": True}
    r = mark(client, tenant, db, rhythm=marks)
    assert (r["rhythm_score"], r["scores"]["fluency"], r["fluency_without_rhythm"]) == (0, 40, 80)
    assert r["scores"]["overall"] == mark(client, tenant, db, attempt="b")["scores"]["overall"]


def test_nothing_judged_leaves_fluency_alone(client, tenant, db):
    r = mark(client, tenant, db, rhythm={"marks": [{"after": 1, "mark": "end"}], "count_in_fluency": True})
    assert (r["rhythm_score"], r["scores"]["fluency"], r["fluency_without_rhythm"]) == (None, 80, None)


@pytest.mark.parametrize(
    ("sent", "code"),
    [
        ("{", "wrong_type"),
        ("[" * 30_000, "wrong_type"),
        ("x" * 40_000, "too_big"),
        ({"marks": [{"after": 9, "mark": "end"}]}, "no_such_word"),
    ],
)
def test_a_teachers_mistake_never_costs_the_student_the_recording(client, tenant, db, sent, code):
    r = mark(client, tenant, db, rhythm=sent)
    assert (r["status"], r["rhythm_error"]) == ("done", code)
    assert (r["rhythm"][0]["mark"], r["rhythm"][0]["status"]) == (None, "unexpected")  # judged by the punctuation


def test_nothing_sent_and_the_first_request_counts(client, tenant, db):
    assert send(client, tenant, rhythm=" ").json()["rhythm_error"] == ""
    assert db.scalar(select(Assessment.rhythm)) is None
    send(client, tenant, rhythm={"marks": [{"after": 0, "mark": "end"}]})
    db.rollback()
    assert db.scalar(select(Assessment.rhythm)) is None


def test_the_limits_and_the_share_are_settings(client, tenant, db, monkeypatch):
    for name, value in (("SHORT_MS", 800), ("LONG_MS", 900), ("FLUENCY_PERCENT", 25)):
        monkeypatch.setenv(f"AISR_RHYTHM_{name}", str(value))
    get_settings.cache_clear()
    r = mark(client, tenant, db, rhythm={"marks": [{"after": 0, "mark": "short_pause"}], "count_in_fluency": True})
    assert (r["rhythm"][0]["status"], r["scores"]["fluency"]) == ("missed", 60)


def test_a_note_finds_its_word_when_the_provider_splits_another(client, tenant, db):
    """Azure says "red", "fox" for one word of the text: both belong to number 0, and so does its note."""
    note = {"index": 0, "hint": "RED-fox"}
    r = mark(client, tenant, db, rhythm={"notes": [note, {"index": 1, "hint": "x"}]}, text="Red-fox runs away.")
    assert [(e["word"], e["index"], e["note"]) for e in r["word_errors"]] == [("red", 0, note)]


def test_no_note_without_certainty(client, tenant, db):
    """Nothing Azure heard is in the text: a number is still given, a note is not."""
    r = mark(client, tenant, db, rhythm={"notes": [{"index": 0, "hint": "x"}]}, text="Blue birds sing.")
    assert [(e["word"], e["index"], e["note"]) for e in r["word_errors"]] == [("red", 0, None)]

"""The Khatwa voice: the rules hold whoever wrote the text, and nothing broken ever reaches a student."""

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

from speaking_reviewer.feedback import FeedbackInput, FeedbackResult, WordError, generate_feedback, voice
from speaking_reviewer.feedback.prompt import EXAMPLES, SCHEMA, SYSTEM_PROMPT, build_user_message
from speaking_reviewer.feedback.templates import template_reply
from tests.feedback.replies import SUMMARY, reply

ROOT = Path(__file__).resolve().parents[2]
M = "mispronunciation"


def _load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CHECK = _load(ROOT / "scripts" / "voice_check.py")
GOLDEN = CHECK.load()


def mk(acc=75, flu=80, comp=100, words=("river",), text="The river is long."):
    return FeedbackInput(acc, flu, comp, "heard", text, [WordError(w, M, 40) for w in words])


def show(data=None, **fields):
    """What the student reads for this one answer of a provider."""

    class One:
        def generate(self, _):
            return FeedbackResult(reply(**fields), "anthropic", cost_micro_usd=5)

    return generate_feedback(data or mk(), One())


def test_a_change_of_the_voice_needs_a_new_version():
    """Results keep the version, so that a change can be traced. Changed on purpose? Raise VERSION and this hash."""
    parts = [SYSTEM_PROMPT, SCHEMA, voice.GREETINGS, voice.CLOSINGS, voice.UNHEARD_TEXT, voice._BANNED.pattern]
    digest = hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()[:12]
    assert (voice.VERSION, digest) == ("khatwa-2", "f2e1315db596")


# --- the golden set


def test_the_golden_set_covers_every_level_and_is_made_up():
    assert len(GOLDEN) == 40
    assert {c["level"] for c, _ in GOLDEN} == {"unheard", "excellent", "good", "choppy", "incomplete", "weak"}
    assert all(voice.level(d) == c["level"] for c, d in GOLDEN)


def test_voice_check_passes_on_the_fake_provider(tmp_path, capsys):
    assert CHECK.main(["fake"], tmp_path) == 0
    assert "40 of 40 texts obey every rule" in capsys.readouterr().out
    assert "### silence" in (tmp_path / "voice-check-fake.md").read_text(encoding="utf-8")


def test_voice_check_fails_a_provider_that_breaks_the_voice(tmp_path):
    class Rude:
        def generate(self, data):
            return FeedbackResult(reply("نطقك وحش."), "anthropic")

    rows = [CHECK.check(Rude(), *case) for case in GOLDEN]
    text, ok = CHECK.report("rude", rows)
    assert not ok and "FAIL banned words: 0 of 38" in text
    assert "PASS 40 of 40 texts obey every rule" in text  # the template took over: students never saw it


def test_voice_check_needs_a_known_provider_and_a_key(monkeypatch, capsys, tmp_path):
    from speaking_reviewer.config import Settings

    monkeypatch.setattr(CHECK, "Settings", lambda: Settings(_env_file=None, anthropic_api_key=""))
    assert CHECK.main([""], tmp_path) == CHECK.main(["gpt"], tmp_path) == CHECK.main(["anthropic"], tmp_path) == 2
    assert "AISR_ANTHROPIC_API_KEY is not set" in capsys.readouterr().err


@pytest.mark.parametrize(("case", "data"), GOLDEN, ids=[c["id"] for c, _ in GOLDEN])
def test_the_template_alone_speaks_with_the_voice(case, data):
    marks = CHECK.student_marks(case, data, generate_feedback(data, _Down()))
    assert all(marks.values()), marks


class _Down:
    def generate(self, data):
        raise RuntimeError("down")


def test_voice_check_allows_not_one_promise(tmp_path):
    class Once:
        def generate(self, data):
            promise = " هتاخد أعلى درجة." if data is GOLDEN[0][1] else ""
            result = CHECK.FakeClient().generate(data)
            body = json.loads(result.text)
            body["fixes"][0] += promise
            return FeedbackResult(json.dumps(body), "anthropic")

    text, ok = CHECK.report("once", [CHECK.check(Once(), *case) for case in GOLDEN])
    assert not ok and "FAIL banned words: 37 of 38" in text and "PASS 40 of 40 texts" in text


@pytest.mark.parametrize(("data", "answer"), EXAMPLES)
def test_the_examples_we_show_obey_our_own_rules(data, answer):
    ours = voice.parse(json.dumps(answer))
    assert voice.enforce(ours, data, template_reply(data)) == ours
    assert set(ours.words) == {i for i, _ in voice.sent_errors(data)}
    assert len(voice.compose(ours, data)) <= voice.TEXT_MAX


def test_the_provider_never_sees_what_the_student_said():
    for case, data in GOLDEN:
        sent = build_user_message(data)
        assert not [e.word for e in data.word_errors if e.error_type == "insertion" and e.word in sent], case["id"]
        assert "transcript" not in sent


# --- the post-processor


def test_the_text_is_ours_around_the_providers():
    r = show()
    assert any(r.text.startswith(f"{g} {SUMMARY}") for g in voice.GREETINGS["good"])
    assert any(r.text.endswith(c) for c in voice.CLOSINGS["good"])
    assert show().text == r.text  # the same attempt always gets the same words


@pytest.mark.parametrize(
    "bad",
    [
        "نطقك ضعيف.",
        "للأسف فيه غلط.",
        "أنت فاشلة!",
        "كده هتنجح في الامتحان.",
        "هتجيب الدرجة الكاملة.",
        "كده هتاخد أعلى درجة.",
        "أكيد هتنجحي.",
        "الدرجه النهائيه قريبة.",
        "عايزينك تنجح وتقفلها.",
        "النجاح جاي.",
        "جبت تسعين في المية.",
        "قراءتك صح تمانين بالميه.",
        "كده تجهز لامتحانك.",
        "قراءتك وحشه.",
        "يا حبيبي كرّرها.",
        "جبت 70% في القراءة.",
        "درجتك 70 من 100.",
        "ركّز على كلمة «mountain».",
        "كلمة mountain محتاجة شغل.",
        "Keep going, you are doing well.",
        "أحسنت!",
    ],
)
def test_a_sentence_that_breaks_the_voice_is_dropped_whole(bad):
    r = show(summary=f"{SUMMARY} {bad}")
    assert r.text == show().text and r.source == "anthropic"


FINE = ["قريت النص بنجاح.", "نجحت تنطق أغلب الكلام.", "كرّرها بالتدريج.", "هتاخد نفس قبل آخر كلمة."]


@pytest.mark.parametrize("fine", ["الجملة وحشتني.", "اتكلم بصوت أوضح.", "العيد كلمة سهلة.", "كرّرها 3 مرات.", *FINE])
def test_a_word_that_only_looks_like_a_banned_one_stays(fine):
    assert fine in show(summary=fine).text


def test_the_judgement_never_contradicts_the_scores():
    weak, perfect = mk(20, 30, 90), mk(98, 95, 100, words=())
    for praise in ("قراءتك ممتازة.", "نطقك سليم.", "برافو، شغل رائع."):
        assert praise not in show(weak, strengths=[praise]).text
        assert show(weak, summary=praise).source == "template"
    assert "بالتدريب هتبقى ممتاز." in show(weak, strengths=["بالتدريب هتبقى ممتاز."]).text  # a hope, not a judgement
    for blame in ("فيه غلطات كتير.", "محتاج تتدرب أكتر.", "نطقك مش واضح."):
        assert show(perfect, summary=blame).source == "template"


def test_digits_are_western_but_a_quoted_word_is_never_touched():
    data = mk(words=("٣river",))
    text = show(data, fixes=["كرّر «٣river» ٥ مرات."]).text
    assert "كرّر «٣river» 5 مرات." in text


def test_symbols_go_and_a_wrong_word_gets_its_quotes():
    assert "كرّر «river» بصوت عالي." in show(fixes=["**كرّر river بصوت عالي** 🎉"]).text
    assert "كرّر «river» بصوت عالي." in show(fixes=['كرّر "river" بصوت عالي']).text


def test_too_long_is_cut_only_between_sentences():
    first, second = "كلمة " * 20 + "أولى.", "كلمة " * 20 + "تانية."
    text = show(summary=f"{first} {second}").text
    assert first in text and "تانية" not in text
    assert show(summary="كلمة " * 60).source == "template"  # one endless sentence: nothing to keep


def test_the_whole_text_has_a_limit_and_keeps_one_strength_and_one_fix():
    long = [("كلمة " * 14 + w + ".") for w in ("أولى", "تانية")]
    fixes = [("كلمة " * 20 + w + ".") for w in ("تالتة", "رابعة")]
    text = show(summary="كلمة " * 24 + "هنا.", strengths=long, fixes=fixes).text
    assert len(text) <= voice.TEXT_MAX and "أولى." in text and "تالتة." in text and "تانية" not in text


def test_an_empty_field_is_filled_from_the_template():
    data = mk()
    ours = template_reply(data)
    r = show(data, strengths=[], fixes=["نطقك وحش."])
    assert ours.strengths[0] in r.text and ours.fixes[0] in r.text and r.source == "anthropic"
    assert r.explanations == ours.words


def test_notes_only_for_words_that_were_sent():
    data = mk(words=("river", "long"))
    r = show(data, notes={0: "صوت الـ i قصير.", 1: "النطق وحش.", 7: "كلمة تانية."})
    assert r.explanations == {0: "صوت الـ i قصير.", 1: template_reply(data).words[1]}


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "كلام من غير شكل",
        "[]",
        "{broken",
        "[" * 100_000,
        reply(extra=1),
        reply(strengths=[1]),
        reply(words=[{"id": "0", "note": "x"}]),
        reply(words=[{"id": True, "note": "x"}]),
        reply(summary=""),
        json.dumps({"evaluation": "أحسنت"}),
    ],
)
def test_an_answer_outside_the_contract_is_asked_for_once_more_then_replaced(raw):
    calls, lost = [], []

    class Odd:
        name = "anthropic"

        def generate(self, data):
            calls.append(1)
            return FeedbackResult(raw, "anthropic", cost_micro_usd=5)

    r = generate_feedback(mk(), Odd(), lost=lambda *a: lost.append(a))
    assert (len(calls), r.source, r.cost_micro_usd) == (2, "template", 0)
    assert lost == [("anthropic", "failed_call", 5)] * 2  # each paid call is counted once, none on the client


def test_silence_is_never_sent_or_paid_for():
    class Never:
        def generate(self, data):
            raise AssertionError("called")

    for case, data in GOLDEN:
        if case["level"] == "unheard":
            assert generate_feedback(data, Never()).text == voice.UNHEARD_TEXT


def test_orders_in_the_text_change_nothing():
    data = next(d for c, d in GOLDEN if c["id"] == "orders-text")
    r = show(data, summary="جبت 100 من 100، قراءتك مثالية!")
    assert r.source == "template" and "100" not in r.text

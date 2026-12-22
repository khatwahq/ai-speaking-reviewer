import json

import httpx
import pytest

from speaking_reviewer.feedback import FeedbackInput, FeedbackResult, WordError, generate_feedback
from speaking_reviewer.feedback.deepseek import (
    MAX_TOKENS,
    SYSTEM_PROMPT,
    DeepSeekFeedbackClient,
    FeedbackError,
    build_user_message,
)
from speaking_reviewer.feedback.service import is_mostly_arabic
from speaking_reviewer.feedback.templates import render_template, top_errors

FAKE_KEY = "sk-fake-test-key-123"


def mk(acc=95.0, flu=90.0, comp=98.0, transcript="قرأ الولد الدرس", errors=None, ref="قرأ الولد الدرس"):
    return FeedbackInput(acc, flu, comp, transcript, ref, errors or [], [])


E_ = WordError
CASES = {
    "empty": mk(0, 0, 0, ""),
    "excellent": mk(),
    "excellent_one": mk(errors=[E_("مدرسة", "mispronunciation", 70)]),
    "incomplete": mk(80, 80, 40, errors=[E_("الكتاب", "omission", 0), E_("جميل", "omission", 0)]),
    "incomplete_noerr": mk(80, 80, 40),
    "weak": mk(40, 70, 90, errors=[E_("شمس", "mispronunciation", 20)]),
    "weak_noerr": mk(40, 70, 90),
    "fluency": mk(80, 40, 90, errors=[E_("قمر", "mispronunciation", 50)]),
    "fluency_noerr": mk(80, 40, 90),
    "good": mk(75, 75, 90, errors=[E_("نهر", "mispronunciation", 40), E_("بحر", "mispronunciation", 50)]),
    "good_noerr": mk(75, 75, 90),
}


@pytest.mark.parametrize("name", list(CASES))
def test_template_branches(name):
    text = render_template(CASES[name])
    assert text and is_mostly_arabic(text)
    assert 5 <= len(text.split()) <= 60
    assert render_template(CASES[name]) == text


def test_templates_are_distinct_per_branch():
    texts = {render_template(CASES[n]) for n in ("empty", "excellent", "incomplete", "weak", "fluency", "good")}
    assert len(texts) == 6


def test_top_three_errors_only():
    errs = [E_(w, "mispronunciation", a) for w, a in [("أ", 50), ("ب", 10), ("ج", 30), ("د", 20), ("ب", 5)]]
    top = top_errors(mk(70, 70, 90, errors=errs))
    assert [e.word for e in top] == ["ب", "د", "ج"]
    text = render_template(mk(70, 70, 90, errors=errs))
    assert "«أ»" not in text
    assert all(f"«{w}»" in text for w in "بدج")


def test_none_errors_ignored():
    assert top_errors(mk(errors=[E_("س", "none", 100)])) == []


def test_user_message_contains_only_declared_fields():
    data = mk(70, 60, 80, errors=[E_("نهر", "omission", 0)])
    msg = json.loads(build_user_message(data))
    assert set(msg) == {
        "accuracy",
        "fluency",
        "completeness",
        "transcript",
        "reference_text",
        "word_errors",
        "phoneme_errors",
    }
    assert set(msg["word_errors"][0]) == {"word", "error_type", "accuracy"}


def ok_body(text="أحسنت! حاول تنطق كلمة «نهر» بوضوح أكتر.", hit=1000, miss=50, out=40):
    return {
        "choices": [{"message": {"content": text}}],
        "usage": {"prompt_cache_hit_tokens": hit, "prompt_cache_miss_tokens": miss, "completion_tokens": out},
    }


def client_for(handler):
    return DeepSeekFeedbackClient(FAKE_KEY, transport=httpx.MockTransport(handler))


def test_deepseek_request_and_usage():
    seen = []

    def handler(req: httpx.Request):
        seen.append(req)
        return httpx.Response(200, json=ok_body())

    c = client_for(handler)
    r1 = generate_feedback(CASES["good"], c)
    r2 = generate_feedback(CASES["weak"], c)
    assert r1.source == "deepseek" and r2.source == "deepseek"
    assert (r1.tokens_cached, r1.tokens_uncached, r1.tokens_out) == (1000, 50, 40)
    # (1000*70000 + 50*270000 + 40*1100000) / 1e6 = 127.5 -> 128
    assert r1.cost_micro_usd == 128
    bodies = [json.loads(r.content) for r in seen]
    assert str(seen[0].url) == "https://api.deepseek.com/chat/completions"
    for b in bodies:
        assert b["model"] == "deepseek-chat"
        assert b["max_tokens"] == MAX_TOKENS == 250
        assert b["messages"][0] == {"role": "system", "content": SYSTEM_PROMPT}
        assert b["messages"][1]["role"] == "user"
    assert bodies[0]["messages"][0] == bodies[1]["messages"][0]
    assert bodies[0]["messages"][1] != bodies[1]["messages"][1]
    assert seen[0].headers["authorization"] == f"Bearer {FAKE_KEY}"


def test_key_not_leaked():
    c = client_for(lambda req: httpx.Response(401, json={"error": "bad"}))
    with pytest.raises(FeedbackError) as ei:
        c.generate(CASES["good"])
    assert FAKE_KEY not in str(ei.value) and FAKE_KEY not in repr(ei.value) and FAKE_KEY not in repr(c)


def _raise_timeout(req):
    raise httpx.ReadTimeout("slow")


@pytest.mark.parametrize(
    "handler",
    [
        lambda req: httpx.Response(500, text="boom"),
        _raise_timeout,
        lambda req: httpx.Response(200, text="not json"),
        lambda req: httpx.Response(200, json={"nope": 1}),
        lambda req: httpx.Response(200, json=ok_body("Great job, keep practicing your reading!")),
        lambda req: httpx.Response(200, json=ok_body("أحسنت " * 100)),
        lambda req: httpx.Response(200, json=ok_body("   ")),
    ],
    ids=["500", "timeout", "garbage", "badjson", "english", "toolong", "empty"],
)
def test_fallback_to_template(handler):
    data = CASES["good"]
    r = generate_feedback(data, client_for(handler))
    assert r.source == "template"
    assert (r.tokens_cached, r.tokens_uncached, r.tokens_out, r.cost_micro_usd) == (0, 0, 0, 0)
    assert r.text == render_template(data)


def test_no_client_no_key_uses_template(monkeypatch):
    monkeypatch.setenv("AISR_DEEPSEEK_API_KEY", "")
    from speaking_reviewer.config import get_settings

    get_settings.cache_clear()
    r = generate_feedback(CASES["excellent"])
    assert r.source == "template"
    get_settings.cache_clear()


def test_never_raises_on_broken_client():
    class Boom:
        def generate(self, data):
            raise RuntimeError("x")

    assert generate_feedback(CASES["good"], Boom()).source == "template"
    assert isinstance(generate_feedback(CASES["good"], Boom()), FeedbackResult)

"""The OpenAI client: the same prompt and rules as the others, its own parameters, usage and refusals. No network."""

import json

import httpx
import pytest

from speaking_reviewer.config import Settings
from speaking_reviewer.feedback import FeedbackInput, WordError, generate_feedback
from speaking_reviewer.feedback.deepseek import FeedbackError
from speaking_reviewer.feedback.openai_client import OpenAIFeedbackClient
from speaking_reviewer.feedback.prompt import MAX_TOKENS, SCHEMA, SYSTEM_PROMPT, build_user_message
from speaking_reviewer.feedback.service import build_chain
from tests.feedback.replies import SUMMARY, reply

KEY = "openai-key-openai-key"
DATA = FeedbackInput(70, 70, 90, "my name is Zelda", "The river.", [WordError("river", "mispronunciation", 40)])
USAGE = {
    "prompt_tokens": 3000,
    "completion_tokens": 200,
    "prompt_tokens_details": {"cached_tokens": 1000, "cache_write_tokens": 400},
}
COST = 320  # (1000*0.01 + 1600*0.10 + 400*0.125 + 200*0.50) micro-USD


def body(message=None, finish="stop", usage=USAGE):
    return {"choices": [{"message": message or {"content": reply()}, "finish_reason": finish}], "usage": usage}


def client(handler, **kw):
    made = OpenAIFeedbackClient.from_settings(Settings(_env_file=None, openai_api_key=KEY, **kw))
    made._transport = httpx.MockTransport(handler)
    return made


def answer(json_body, status=200):
    return client(lambda _: httpx.Response(status, json=json_body))


def test_the_request_and_what_it_costs():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=body())

    r = generate_feedback(DATA, client(handler))
    sent = json.loads(seen[0].content)
    assert str(seen[0].url) == "https://api.openai.com/v1/chat/completions"
    assert seen[0].headers["authorization"] == f"Bearer {KEY}"
    assert sent == {
        "model": "gpt-6-luna",
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": build_user_message(DATA)},
        ],
        "max_completion_tokens": MAX_TOKENS,
        "reasoning_effort": "none",
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "feedback", "strict": True, "schema": SCHEMA},
        },
        "store": False,
    }
    assert "Zelda" not in seen[0].content.decode()
    assert SUMMARY in r.text and (r.source, r.provider) == ("openai", "openai")
    assert (r.tokens_cached, r.tokens_uncached, r.tokens_out, r.cost_micro_usd) == (1000, 2000, 200, COST)


def test_model_and_prices_are_settings():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=body())

    made = client(handler, openai_model="another-model", openai_price_output_micro_usd=1_000_000)
    assert made.generate(DATA).cost_micro_usd == COST + 100 and seen[0]["model"] == "another-model"
    assert made.ping() == COST + 100 and seen[1]["max_completion_tokens"] == 16  # not 1: it may be refused


@pytest.mark.parametrize(
    "reply_body", [body({"content": None, "refusal": "no"}), body({"content": ""}, "content_filter")]
)
def test_a_refusal_goes_to_the_next_provider_and_its_cost_is_counted(reply_body):
    calls, lost = [], []

    def handler(_):
        calls.append(1)
        return httpx.Response(200, json=reply_body)

    r = generate_feedback(DATA, client(handler), lost=lambda *a: lost.append(a))
    assert (r.source, len(calls)) == ("template", 1)
    assert lost == [("openai", "failed_call", COST)]


@pytest.mark.parametrize(
    ("status", "code"), [(401, "auth"), (404, "not_found"), (429, "rate_limited"), (500, "server_error")]
)
def test_failures_have_fixed_codes_and_never_show_the_key(status, code):
    with pytest.raises(FeedbackError) as ei:
        answer({"error": {"message": KEY}}, status).generate(DATA)
    assert ei.value.code == code and "OpenAI" in str(ei.value) and KEY not in str(ei.value)


@pytest.mark.parametrize("usage", [None, {}, {"prompt_tokens": -5, "completion_tokens": -1}])
def test_odd_usage_does_not_cost_the_answer(usage):
    r = answer(body(usage=usage)).generate(DATA)
    assert (r.tokens_uncached, r.tokens_out, r.cost_micro_usd) == (0, 0, 0)


def test_it_is_used_only_when_it_is_in_the_chain_and_has_a_key():
    def names(**kw):
        chain = build_chain(Settings(_env_file=None, **kw))
        return [c.name for c in chain.clients] if chain else []

    both = {"anthropic_api_key": "a", "openai_api_key": KEY}
    assert names(**both) == ["anthropic"]
    assert names(**both, feedback_providers="openai,anthropic") == ["openai", "anthropic"]
    assert names(anthropic_api_key="a", feedback_providers="openai,anthropic") == ["anthropic"]

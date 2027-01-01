"""Anthropic client, the provider chain and the generic ledger columns. No network: a fake transport / fake clients."""

import json

import anthropic
import httpx2
import pytest

from speaking_reviewer.config import Settings
from speaking_reviewer.feedback import FeedbackInput, FeedbackResult, WordError, generate_feedback
from speaking_reviewer.feedback.anthropic_client import AnthropicFeedbackClient
from speaking_reviewer.feedback.deepseek import SYSTEM_PROMPT, FeedbackError, build_user_message
from speaking_reviewer.feedback.prompt import MAX_TOKENS, SCHEMA
from speaking_reviewer.feedback.service import FeedbackChain, build_chain
from tests.feedback.replies import reply

KEY = "sk-ant-fake-test-key"
DATA = FeedbackInput(70, 60, 90, "my name is Zelda", "The river.", [WordError("river", "mispronunciation", 40)], [])
GOOD = reply()


def message(text=GOOD, stop="end_turn", fresh=50, read=0, write=0, out=40):
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-5-5",
        "content": [{"type": "text", "text": text}],
        "stop_reason": stop,
        "usage": {
            "input_tokens": fresh,
            "cache_read_input_tokens": read,
            "cache_creation_input_tokens": write,
            "output_tokens": out,
        },
    }


def client_for(handler):
    sdk = anthropic.Anthropic(
        api_key=KEY, max_retries=0, http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handler))
    )
    return AnthropicFeedbackClient(KEY, sdk=sdk)


def test_request_shape_privacy_and_cost():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx2.Response(200, json=message())

    r = client_for(handler).generate(DATA)
    body = json.loads(seen[0].content)
    assert str(seen[0].url) == "https://api.anthropic.com/v1/messages"
    assert body["model"] == "claude-haiku-5-5" and body["max_tokens"] == MAX_TOKENS
    assert body["thinking"] == {"type": "disabled"} and body["output_config"] == {
        "effort": "low",
        "format": {"type": "json_schema", "schema": SCHEMA},
    }
    assert "temperature" not in body and "tool_choice" not in body
    # the constant prompt is the system block and is marked cacheable
    assert body["system"] == [{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}]
    # the same privacy rule as DeepSeek: the transcript and spoken extras never leave the service
    assert body["messages"] == [{"role": "user", "content": build_user_message(DATA)}]
    assert "Zelda" not in seen[0].content.decode()
    # Realistic: our system prompt is around the 512-token minimum a model caches, so often there is no cache read.
    # (50*100000 + 40*500000) / 1e6 = 25
    assert (r.source, r.provider, r.text) == ("anthropic", "anthropic", GOOD)
    assert (r.tokens_cached, r.tokens_uncached, r.tokens_out, r.cost_micro_usd) == (0, 50, 40, 25)


def test_cache_read_is_billed_at_the_cache_rate_when_the_api_reports_one():
    r = client_for(lambda req: httpx2.Response(200, json=message(read=1000))).generate(DATA)
    # (1000*10000 + 50*100000 + 40*500000) / 1e6 = 35
    assert (r.tokens_cached, r.cost_micro_usd) == (1000, 35)


def test_cache_write_is_billed_at_its_own_rate():
    r = client_for(lambda req: httpx2.Response(200, json=message(fresh=10, read=0, write=400, out=0))).generate(DATA)
    # 10 fresh + 400 written: 410 uncached tokens; (10*100000 + 400*125000) / 1e6 = 51
    assert (r.tokens_uncached, r.cost_micro_usd) == (410, 51)


def test_key_not_leaked():
    c = client_for(
        lambda req: httpx2.Response(
            401, json={"type": "error", "error": {"type": "authentication_error", "message": "bad"}}
        )
    )
    with pytest.raises(FeedbackError) as ei:
        c.generate(DATA)
    assert KEY not in str(ei.value) and KEY not in repr(ei.value) and KEY not in repr(c)


@pytest.mark.parametrize(
    "handler",
    [
        lambda req: httpx2.Response(500, text="boom"),
        lambda req: httpx2.Response(
            429, json={"type": "error", "error": {"type": "rate_limit_error", "message": "slow"}}
        ),
        lambda req: httpx2.Response(200, text="not json"),
        lambda req: httpx2.Response(200, json=message(stop="refusal")),
    ],
    ids=["500", "429", "garbage", "refusal"],
)
def test_failures_raise_feedback_error(handler):
    with pytest.raises(FeedbackError):
        client_for(handler).generate(DATA)


class Fake:
    def __init__(self, result=None, boom=False):
        self.result, self.boom, self.calls = result, boom, 0

    def generate(self, data):
        self.calls += 1
        if self.boom:
            raise FeedbackError("down")
        return self.result


def paid(source):
    return FeedbackResult(GOOD, source, 100, 20, 30, 5, source)


def test_chain_falls_through_and_charges_only_the_answering_provider():
    a, d = Fake(boom=True), Fake(paid("deepseek"))
    r = generate_feedback(DATA, FeedbackChain([a, d]))
    assert (a.calls, d.calls) == (1, 1)
    assert (r.source, r.provider, r.cost_micro_usd) == ("deepseek", "deepseek", 5)  # one provider's usage, never two


def test_first_answer_wins_and_later_providers_are_not_called():
    a, d = Fake(paid("anthropic")), Fake(paid("deepseek"))
    r = generate_feedback(DATA, FeedbackChain([a, d]))
    assert (r.source, d.calls) == ("anthropic", 0)


def test_all_providers_down_gives_the_template_free():
    r = generate_feedback(DATA, FeedbackChain([Fake(boom=True), Fake(boom=True)]))
    assert (r.source, r.cost_micro_usd, r.tokens_out) == ("template", 0, 0)


def test_an_unusable_answer_is_asked_for_once_more_then_the_next_provider_answers():
    odd, d, lost = Fake(FeedbackResult("Great job!", "anthropic", 100, 20, 30, 5)), Fake(paid("deepseek")), []
    odd.name = "anthropic"
    r = generate_feedback(DATA, FeedbackChain([odd, d], lost=lambda *a: lost.append(a)))
    assert (odd.calls, d.calls, r.provider, r.cost_micro_usd) == (2, 1, "deepseek", 5)  # charged for one answer
    assert lost == [("anthropic", "failed_call", 5)] * 2  # the two others are counted, on nobody's bill


def settings(**kw):
    return Settings(_env_file=None, admin_key="a", key_pepper="p", **kw)


def test_build_chain_follows_the_configured_order_and_skips_missing_keys():
    s = settings(anthropic_api_key=KEY, deepseek_api_key="sk-ds")
    assert [type(c).__name__ for c in build_chain(s).clients] == ["AnthropicFeedbackClient", "DeepSeekFeedbackClient"]
    s = settings(anthropic_api_key=KEY, deepseek_api_key="sk-ds", feedback_providers="deepseek,anthropic,template")
    assert [type(c).__name__ for c in build_chain(s).clients] == ["DeepSeekFeedbackClient", "AnthropicFeedbackClient"]
    assert [type(c).__name__ for c in build_chain(settings(deepseek_api_key="sk-ds")).clients] == [
        "DeepSeekFeedbackClient"
    ]
    assert build_chain(settings()) is None  # no keys: template only
    assert build_chain(settings(anthropic_api_key=KEY, feedback_providers="template")) is None


def test_unknown_provider_stops_startup():
    with pytest.raises(RuntimeError, match="unknown provider gpt"):
        settings(feedback_providers="anthropic,gpt").require_secrets()


def test_default_model_and_prices():
    s = settings(anthropic_api_key=KEY)
    c = AnthropicFeedbackClient.from_settings(s)
    assert c.model == "claude-haiku-5-5" and c._prices == (100_000, 500_000, 10_000, 125_000)


TWO = FeedbackInput(
    70, 60, 90, "t", "The river.", [WordError("river", "mispronunciation", 40), WordError("um", "insertion", 0)], []
)


def test_template_fallback_has_generic_explanations():
    r = generate_feedback(TWO, FeedbackChain([Fake(boom=True)]))
    assert r.source == "template" and set(r.explanations) == {0, 1}


def test_timeout_is_set_and_a_timeout_falls_through_to_the_next_provider():
    def slow(req):
        raise httpx2.ReadTimeout("slow", request=req)

    claude = client_for(slow)
    assert AnthropicFeedbackClient(KEY)._sdk.timeout == 8.0 and AnthropicFeedbackClient(KEY)._sdk.max_retries == 0
    with pytest.raises(FeedbackError, match="Timeout"):
        claude.generate(DATA)
    ds = Fake(paid("deepseek"))
    r = generate_feedback(DATA, FeedbackChain([claude, ds]))
    assert (r.source, ds.calls) == ("deepseek", 1)


@pytest.mark.parametrize("status", [400, 401, 404])
def test_a_rejected_request_logs_loudly_and_names_the_cause(status, caplog):
    body = {"type": "error", "error": {"type": "invalid_request_error", "message": "thinking not allowed"}}
    with caplog.at_level("WARNING"):
        r = generate_feedback(DATA, FeedbackChain([client_for(lambda req: httpx2.Response(status, json=body))]))
    assert r.source == "template"
    crit = [x.getMessage() for x in caplog.records if x.levelname == "CRITICAL"]
    assert crit and "OPS_ALERT anthropic feedback request rejected" in crit[0] and str(status) in crit[0]
    assert any(f"Anthropic HTTP {status}" in x.getMessage() for x in caplog.records)  # the chain log shows the cause
    assert KEY not in caplog.text


def test_a_server_error_is_only_a_warning(caplog):
    with caplog.at_level("WARNING"):
        generate_feedback(DATA, FeedbackChain([client_for(lambda req: httpx2.Response(500, text="boom"))]))
    assert not [x for x in caplog.records if x.levelname == "CRITICAL"]


def test_a_reply_cut_at_max_tokens_is_logged_and_falls_back(caplog):
    cut = message(text='{"summary": "الجملة', stop="max_tokens")
    with caplog.at_level("WARNING"):
        r = generate_feedback(TWO, FeedbackChain([client_for(lambda req: httpx2.Response(200, json=cut))]))
    assert r.source == "template"
    assert any("cut at max_tokens" in x.getMessage() for x in caplog.records)


def test_alert_includes_the_anthropic_message_but_not_the_key(caplog):
    body = {"type": "error", "error": {"type": "invalid_request_error", "message": "thinking is not supported here"}}
    with caplog.at_level("WARNING"):
        generate_feedback(DATA, FeedbackChain([client_for(lambda req: httpx2.Response(400, json=body))]))
    alert = next(x.getMessage() for x in caplog.records if x.levelname == "CRITICAL")
    assert "thinking is not supported here" in alert and KEY not in alert


def test_more_providers_never_make_a_recording_wait_longer():
    """48 s for all tries together: with more, a slow evening would look like a stuck worker to the healthcheck."""
    two = {"anthropic_api_key": KEY, "deepseek_api_key": "sk-ds", "feedback_timeout_seconds": 12}
    chain = "anthropic,deepseek,openai,template"

    def waits(**kw):
        anthropic, *others = build_chain(Settings(_env_file=None, **kw)).clients
        return [anthropic._sdk.timeout, *(c._timeout for c in others)]

    assert waits(**two) == [12, 12]
    assert waits(**two, feedback_providers=chain) == [12, 12]  # OpenAI without a key takes no time
    three = two | {"feedback_providers": chain, "openai_api_key": "sk-oa"}
    assert waits(**three) == [8, 8, 8]
    assert waits(**three | {"feedback_timeout_seconds": 5}) == [5, 5, 5]

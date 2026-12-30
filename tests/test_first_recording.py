"""deploy/first_recording.py: on the launch day each failure must name its own fix, and a key must never be shown."""

import importlib.util
import json
from pathlib import Path

import httpx
import pytest

from speaking_reviewer.config import Settings
from speaking_reviewer.feedback import FeedbackResult
from speaking_reviewer.feedback.deepseek import FeedbackError
from tests.feedback.replies import SUMMARY, reply
from tests.providers.helpers import make_wav
from tests.test_pipeline import SPEECH

PATH = Path(__file__).parents[1] / "deploy/first_recording.py"
SPEC = importlib.util.spec_from_file_location("first_recording", PATH)
FIRST = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(FIRST)

KEY = "the-azure-value"
WORD = {"Word": "the", "AccuracyScore": 90.0, "ErrorType": "None"}
SCORES = {"AccuracyScore": 90.0, "FluencyScore": 80.0, "CompletenessScore": 100.0, "Display": "The.", "Words": [WORD]}
GOOD = {"RecognitionStatus": "Success", "NBest": [SCORES]}


def settings(**kw):
    base = {"azure_speech_region": "southafricanorth", "azure_speech_key": KEY, "anthropic_api_key": "the-claude-value"}
    return Settings(_env_file=None, **base | kw)


def azure(scoring=(200, GOOD), regions=("southafricanorth",), plain=200):
    """`regions`: where the key is known. `plain`: the answer without the pronunciation header."""

    def handler(request):
        if "issueToken" in request.url.path:
            return httpx.Response(200 if request.url.host.split(".")[0] in regions else 401, text="a token")
        if "Pronunciation-Assessment" not in request.headers:
            return httpx.Response(plain, json={})
        if isinstance(scoring, Exception):
            raise scoring
        return httpx.Response(scoring[0], json=scoring[1])

    return httpx.MockTransport(handler)


class Claude:
    def __init__(self, error=None, text=None):
        self.error, self.text = error, text or reply()

    def generate(self, data):
        if self.error:
            raise self.error
        return FeedbackResult(self.text, "anthropic", cost_micro_usd=3)


def attempt(transport=None, claude=None, wav=SPEECH, **kw):
    said = []
    ok = FIRST.run(settings(**kw), wav, "the", transport or azure(), claude or Claude(), said.append)
    text = "\n".join(said)
    assert KEY not in text and "the-claude-value" not in text and "a token" not in text
    return ok, text


def test_all_five_steps_and_the_raw_answer():
    ok, text = attempt()
    assert ok and text.count(": ok") == 5 and "ALL OK" in text and SUMMARY in text
    assert "accuracy 90, fluency 80, completeness 100" in text
    assert json.loads(text.rsplit("\n", 1)[1]) == GOOD


def test_a_key_in_an_answer_is_hidden():
    assert "***" in attempt(azure((400, {"error": f"bad {KEY}"})))[1]


@pytest.mark.parametrize(
    ("kw", "fix"),
    [
        ({"azure_speech_key": ""}, "empty in deploy/.env: AISR_AZURE_SPEECH_KEY."),
        ({"azure_speech_tier": "F0"}, "empty in deploy/.env: AISR_AZURE_SPEECH_KEY_FREE."),
        ({"anthropic_api_key": '"x"'}, "AISR_ANTHROPIC_API_KEY has a space or a quotation mark"),
        ({"wav": make_wav(rate=44100)}, "Make it again"),
        ({"wav": b"no wav"}, "Make it again"),
        ({"transport": azure(regions=("westeurope",))}, "Set AISR_AZURE_SPEECH_REGION=westeurope"),
        ({"transport": azure(regions=())}, "Azure does not know AISR_AZURE_SPEECH_KEY"),
        ({"transport": azure((403, {}))}, "this tier does not allow it"),
        ({"transport": azure((403, {}), plain=403)}, "quota is used up"),
        ({"transport": azure((429, {}))}, "Azure takes no more calls now"),
        ({"transport": azure((400, {}))}, "needs a fix by us"),
        ({"transport": azure((404, {}))}, "AISR_AZURE_SPEECH_ENDPOINT"),
        ({"transport": azure((503, {}))}, "trouble at Azure"),
        ({"transport": azure(httpx.ReadTimeout("x"))}, "AISR_AZURE_TIMEOUT_SECONDS"),
        ({"transport": azure((200, {"RecognitionStatus": "NoMatch"}))}, "Azure heard no speech"),
        ({"transport": azure((200, {"RecognitionStatus": "Success", "NBest": [{}]}))}, "not as we expect"),
        ({"claude": Claude(FeedbackError("x", "auth"))}, "wrong Anthropic key"),
        ({"claude": Claude(FeedbackError("x", "timeout"))}, "AISR_FEEDBACK_TIMEOUT_SECONDS"),
        ({"claude": Claude(FeedbackError("x", "not_found"))}, "AISR_ANTHROPIC_MODEL"),
        ({"claude": Claude(text="Great job!")}, "the text breaks our rules"),
    ],
)
def test_each_failure_names_its_fix(kw, fix):
    ok, text = attempt(**kw)
    assert not ok and text.count("FAILED\n") == 1 and fix in text and "NOT READY" in text


def test_the_free_tier_is_diagnosed_by_azures_own_answer():
    """Behind the free tier every refusal looks like "wait"; the test must say what Azure said."""
    free = {"azure_speech_tier": "F0", "azure_speech_key_free": KEY, "azure_speech_key": ""}
    assert attempt(**free)[0]
    assert "this tier does not allow it" in attempt(azure((403, {})), **free)[1]


def test_low_scores_are_pointed_out():
    low = {"RecognitionStatus": "Success", "NBest": [SCORES | {"CompletenessScore": 10.0}]}
    ok, text = attempt(azure((200, low)))
    assert ok and "is the text exactly what was said" in text


def test_it_needs_nothing_that_v1_0_1_does_not_have():
    used = {
        line.split(" import ")[0].split()[1] for line in PATH.read_text().split("\n") if line.startswith("from speak")
    }
    later = {"runtime", "rhythm", "rhythm_marks", "word_times"}
    assert not {name.rsplit(".", 1)[-1] for name in used} & later


def test_a_second_question_without_an_answer_is_no_crash():
    def handler(request):
        if "issueToken" in request.url.path:
            return httpx.Response(200)
        if "Pronunciation-Assessment" in request.headers:
            return httpx.Response(403, json={})
        raise httpx.ReadTimeout("slow")

    ok, text = attempt(httpx.MockTransport(handler))
    assert not ok and "asking Azure again failed (ReadTimeout)" in text

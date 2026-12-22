import base64
import json

import httpx
import pytest

from speaking_reviewer.providers.azure import AzurePronunciationProvider, estimate_cost_micro_usd
from speaking_reviewer.providers.base import ProviderPermanentError, ProviderTransientError

from .helpers import make_wav

KEY = "fake-key-do-not-leak-0000"

AZURE_OK = {
    "RecognitionStatus": "Success",
    "Offset": 100000,
    "Duration": 20000000,
    "DisplayText": "Good morning.",
    "SNR": 40.0,
    "NBest": [
        {
            "Confidence": 0.95,
            "Lexical": "good morning",
            "ITN": "good morning",
            "MaskedITN": "good morning",
            "Display": "Good morning.",
            "PronunciationAssessment": {
                "AccuracyScore": 88.0,
                "FluencyScore": 92.0,
                "CompletenessScore": 100.0,
                "PronScore": 90.1,
            },
            "Words": [
                {
                    "Word": "good",
                    "Offset": 100000,
                    "Duration": 5000000,
                    "PronunciationAssessment": {"AccuracyScore": 95.0, "ErrorType": "None"},
                    "Phonemes": [
                        {"Phoneme": "g", "PronunciationAssessment": {"AccuracyScore": 98.0}},
                        {"Phoneme": "uh", "PronunciationAssessment": {"AccuracyScore": 90.0}},
                        {"Phoneme": "d", "PronunciationAssessment": {"AccuracyScore": 97.0}},
                    ],
                },
                {
                    "Word": "morning",
                    "Offset": 6000000,
                    "Duration": 9000000,
                    "PronunciationAssessment": {"AccuracyScore": 55.0, "ErrorType": "Mispronunciation"},
                    "Phonemes": [
                        {"Phoneme": "m", "PronunciationAssessment": {"AccuracyScore": 90.0}},
                        {"Phoneme": "ao", "PronunciationAssessment": {"AccuracyScore": 30.0}},
                    ],
                },
            ],
        }
    ],
}


def provider(handler):
    return AzurePronunciationProvider(KEY, "westeurope", transport=httpx.MockTransport(handler))


def run(handler):
    return provider(handler).assess(make_wav(), "wav", "good morning", "en-US")


def test_success_parsing_and_request():
    seen = {}

    def handler(request: httpx.Request):
        seen["req"] = request
        return httpx.Response(200, json=AZURE_OK)

    wav = make_wav(lead_ms=0, tone_ms=2000, trail_ms=0)
    r = provider(handler).assess(wav, "wav", "good morning", "en-US")
    assert (r.accuracy, r.fluency, r.completeness, r.prosody) == (88.0, 92.0, 100.0, None)
    assert r.transcript == "Good morning."
    assert r.provider == "azure" and r.audio_ms == 2000
    assert r.raw_cost_micro_usd == estimate_cost_micro_usd(2000) == 733
    assert [(w.word, w.accuracy, w.error_type) for w in r.words] == [
        ("good", 95.0, "None"),
        ("morning", 55.0, "Mispronunciation"),
    ]
    assert [(p.phoneme, p.accuracy) for p in r.words[1].phoneme_errors] == [("ao", 30.0)]
    assert r.words[0].phoneme_errors == ()

    req = seen["req"]
    assert str(req.url).startswith(
        "https://westeurope.stt.speech.microsoft.com/speech/recognition/conversation/cognitiveservices/v1"
    )
    assert req.url.params["language"] == "en-US"
    assert req.headers["Ocp-Apim-Subscription-Key"] == KEY
    cfg = json.loads(base64.b64decode(req.headers["Pronunciation-Assessment"]))
    assert cfg["ReferenceText"] == "good morning"
    assert cfg["GradingSystem"] == "HundredMark" and cfg["Granularity"] == "Phoneme" and cfg["EnableMiscue"] is True
    assert "EnableProsodyAssessment" not in cfg
    assert req.content == wav


@pytest.mark.parametrize("status", [429, 500, 502, 503])
def test_transient_statuses(status):
    with pytest.raises(ProviderTransientError):
        run(lambda r: httpx.Response(status))


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_permanent_statuses(status):
    with pytest.raises(ProviderPermanentError):
        run(lambda r: httpx.Response(status, text="denied"))


def test_timeout_and_transport_error_are_transient():
    def timeout(r):
        raise httpx.ReadTimeout("slow", request=r)

    def conn(r):
        raise httpx.ConnectError("down", request=r)

    for h in (timeout, conn):
        with pytest.raises(ProviderTransientError):
            run(h)


def test_no_match_is_permanent():
    with pytest.raises(ProviderPermanentError, match="NoMatch"):
        run(lambda r: httpx.Response(200, json={"RecognitionStatus": "NoMatch"}))


def test_key_not_leaked():
    p = provider(lambda r: httpx.Response(401, text=f"bad key {KEY}"))
    assert KEY not in repr(p) and KEY not in str(p)
    with pytest.raises(ProviderPermanentError) as ei:
        p.assess(make_wav(), "wav", "x", "en-US")
    assert KEY not in str(ei.value) and KEY not in repr(ei.value)

    def boom(r):
        raise httpx.ConnectError(f"cannot reach with {KEY}", request=r)

    with pytest.raises(ProviderTransientError) as ei:
        provider(boom).assess(make_wav(), "wav", "x", "en-US")
    assert KEY not in str(ei.value) and ei.value.__cause__ is None


def test_unsupported_format_and_missing_config():
    with pytest.raises(ProviderPermanentError):
        provider(lambda r: httpx.Response(200)).assess(b"x", "mp3", "x", "en-US")
    with pytest.raises(ProviderPermanentError):
        AzurePronunciationProvider("", "")

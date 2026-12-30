"""Azure Speech Pronunciation Assessment via the short-audio REST endpoint."""

import base64
import io
import json
import logging
import math
import wave

import httpx

from speaking_reviewer.health import http_code
from speaking_reviewer.providers.audio import AudioError, decode_header, prepare_audio
from speaking_reviewer.providers.base import (
    AssessmentResult,
    PhonemeResult,
    ProviderAuthError,
    ProviderError,
    ProviderNoSpeechError,
    ProviderPermanentError,
    ProviderTransientError,
    ProviderWaitError,
    WordResult,
)

log = logging.getLogger(__name__)

# Standard real-time speech-to-text, region South Africa North: $1.00 per audio hour (owner, 24 Dec). Pronunciation
# assessment is billed as standard speech-to-text. The prosody add-on costs $0.30/h more and is requested only for
# tenants that have it turned on (prosody_enabled, off by default).
MICRO_USD_PER_HOUR = 1_000_000
PROSODY_EXTRA_MICRO_USD_PER_HOUR = 300_000
MAX_WAIT_SECONDS = 900  # however long a 429 asks us to stay away


def estimate_cost_micro_usd(
    audio_ms: int,
    prosody: bool = False,
    prices: tuple[int, int] = (MICRO_USD_PER_HOUR, PROSODY_EXTRA_MICRO_USD_PER_HOUR),
) -> int:
    rate = prices[0] + (prices[1] if prosody else 0)
    return round(audio_ms * rate / 3_600_000)


def _number(value) -> float:
    """A finite number, or an error: a missing or odd score must never reach the student as a real one."""
    number = float(value)
    if isinstance(value, bool) or not math.isfinite(number):
        raise ValueError("score")
    return number


def _detail(value) -> float:
    """The score of one word or sound: an odd one counts as 0 and does not cost the student the whole result."""
    try:
        return _number(value)
    except (TypeError, ValueError):
        return 0.0


def _usable(value) -> bool:
    try:
        return _number(value) is not None
    except (OverflowError, TypeError, ValueError):
        return False


def _score(name: str, *places: dict):
    """The first place with a usable value: Microsoft's samples disagree on where each score sits, also within one
    answer. None when no place has one."""
    return next((p[name] for p in places if _usable(p.get(name))), None)


BREAK_CONFIDENCE = 0.75  # Microsoft's suggested threshold for its two pause verdicts


def _ms(ticks) -> int | None:
    """Azure counts in units of 100 nanoseconds."""
    return int(ticks) // 10_000 if _usable(ticks) and float(ticks) >= 0 else None


def _break(word: dict) -> str | None:
    try:
        found = word["Feedback"]["Prosody"]["Break"]
        for name, verdict in (("UnexpectedBreak", "unexpected"), ("MissingBreak", "missing")):
            if name in found and _detail(found[name].get("Confidence")) > BREAK_CONFIDENCE:
                return verdict
    except (AttributeError, KeyError, TypeError):
        pass  # no verdict is not a fault: the word keeps its scores
    return None


class AzurePronunciationProvider:
    name = "azure"

    def __init__(
        self,
        key: str,
        region: str,
        *,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
        prices: tuple[int, int] = (MICRO_USD_PER_HOUR, PROSODY_EXTRA_MICRO_USD_PER_HOUR),
        endpoint: str = "",
    ) -> None:
        if not key or not region:
            raise ProviderPermanentError("azure speech key/region not configured")
        self._key = key
        self.region = region
        self.timeout = timeout
        self._transport = transport
        self.prices = prices
        self.endpoint = endpoint

    def __repr__(self) -> str:
        return f"AzurePronunciationProvider(region={self.region!r})"

    @property
    def url(self) -> str:
        if self.endpoint:
            return self.endpoint
        return f"https://{self.region}.stt.speech.microsoft.com/speech/recognition/conversation/cognitiveservices/v1"

    def assess(
        self, audio: bytes, audio_format: str, reference_text: str, language: str, *, prosody: bool = False
    ) -> AssessmentResult:
        if audio_format.lower() != "wav":
            raise ProviderPermanentError(f"unsupported audio format: {audio_format}")
        try:
            # Only the trimmed clip is sent, so it is also what gets billed.
            clip, clip_ms = prepare_audio(audio)
        except AudioError as exc:
            raise ProviderPermanentError(f"invalid audio: {exc}") from None
        try:
            data = self._post(clip, reference_text, language, prosody)
            try:
                return self._parse(data, clip_ms, prosody)
            except (ArithmeticError, AttributeError, LookupError, TypeError, ValueError):
                raise ProviderTransientError("azure returned an unexpected reply", "bad_reply") from None
        except ProviderError as exc:
            if exc.code in (None, "bad_reply"):  # Azure answered (HTTP 200): it bills the audio sent, used or not
                exc.cost_micro_usd = estimate_cost_micro_usd(clip_ms, prosody, self.prices)
            raise

    def ping(self) -> int:
        """The smallest real call: one second of silence, with the same key, region and settings. Returns its cost."""
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16_000)
            w.writeframes(bytes(32_000))
        self._post(buf.getvalue(), "hello", "en-US")  # any answer proves it; "nothing recognised" is expected
        return estimate_cost_micro_usd(1000, prices=self.prices)

    def _post(self, clip: bytes, reference_text: str, language: str, prosody: bool = False) -> dict:
        info = decode_header(clip)
        config = {
            "ReferenceText": reference_text,
            "GradingSystem": "HundredMark",
            "Granularity": "Phoneme",
            "Dimension": "Comprehensive",
            "EnableMiscue": True,
        }
        if prosody:
            config["EnableProsodyAssessment"] = "True"  # a string, as in Microsoft's example
        headers = {
            "Ocp-Apim-Subscription-Key": self._key,
            "Pronunciation-Assessment": base64.b64encode(json.dumps(config).encode()).decode(),
            "Content-Type": f"audio/wav; codecs=audio/pcm; samplerate={info.sample_rate}",
            "Accept": "application/json",
        }
        try:
            with httpx.Client(timeout=self.timeout, transport=self._transport) as client:
                resp = client.post(
                    self.url, params={"language": language, "format": "detailed"}, headers=headers, content=clip
                )
        except httpx.TimeoutException:
            raise ProviderTransientError("azure request timed out", "timeout") from None
        except httpx.TransportError as exc:
            raise ProviderTransientError(f"azure transport error: {type(exc).__name__}", "network") from None

        status = resp.status_code
        if status == 429:  # too many at once (an exam day): the recording waits its turn, whatever the tier
            asked = resp.headers.get("Retry-After", "")
            seconds = int(asked) if asked.isascii() and asked.isdigit() and len(asked) < 9 else 0
            raise ProviderWaitError("azure returned HTTP 429", "rate_limited", min(max(seconds, 60), MAX_WAIT_SECONDS))
        if status >= 500:
            raise ProviderTransientError(f"azure returned HTTP {status}", http_code(status))
        if status in (401, 403):
            # A bad or rotated key is our fault, not the attempt's: keep it retryable and tell operations.
            log.critical("OPS_ALERT azure speech auth failed: HTTP %s, region %s", status, self.region)
            raise ProviderAuthError(f"azure returned HTTP {status}", "auth")
        if status >= 400:
            raise ProviderPermanentError(f"azure returned HTTP {status}", http_code(status))
        try:
            data = resp.json()
        except ValueError:
            raise ProviderTransientError("azure returned invalid JSON", "bad_reply") from None
        if not isinstance(data, dict):
            raise ProviderTransientError("azure returned an unexpected reply", "bad_reply")
        return data

    def _parse(self, data: dict, audio_ms: int, prosody: bool = False) -> AssessmentResult:
        status = data.get("RecognitionStatus")
        if status != "Success":
            if status in ("InitialSilenceTimeout", "NoMatch", "BabbleTimeout"):
                raise ProviderNoSpeechError(f"azure could not recognize speech: {status}")
            raise ProviderPermanentError(f"azure recognition failed: {status}", "bad_reply")
        nbest = data.get("NBest") or []
        if not nbest:
            raise ProviderPermanentError("azure response has no NBest")
        best = nbest[0]
        places = (best.get("PronunciationAssessment") or {}, best)
        overall = _score("PronScore", *places)
        prosody_score = _score("ProsodyScore", *places) if prosody else None  # paid for even if Azure gave none
        words = []
        listed = best.get("Words") or []
        if not isinstance(listed, list) or (listed and not any(isinstance(w, dict) for w in listed)):
            raise TypeError("Words")  # showing no wrong word would be a guess
        for w in listed:
            if not isinstance(w, dict):
                continue  # an odd entry must not cost the whole result, and a paid call at every retry
            nested = w.get("PronunciationAssessment") or {}  # flat in the REST API, nested in the SDK's JSON
            phonemes = tuple(
                PhonemeResult(
                    str(p.get("Phoneme") or ""),
                    _detail(_score("AccuracyScore", p.get("PronunciationAssessment") or {}, p)),
                )
                for p in w.get("Phonemes") or []
            )
            words.append(
                WordResult(
                    word=str(w.get("Word") or ""),
                    accuracy=_detail(_score("AccuracyScore", nested, w)),  # an omitted word may have none
                    error_type=str(nested.get("ErrorType") or w.get("ErrorType") or "None"),
                    phonemes=phonemes,
                    start_ms=_ms(w.get("Offset")),
                    duration_ms=_ms(w.get("Duration")),
                    heard_break=_break(w) if prosody else None,
                )
            )
        completeness = _score("CompletenessScore", *places)
        if completeness is None:  # Microsoft may leave it out; it is the share of the text's words that were read
            read = [w.error_type.lower() != "omission" for w in words if w.error_type.lower() != "insertion"]
            completeness = 100 * sum(read) / len(read)  # no words either: a bad answer
        return AssessmentResult(
            accuracy=_number(_score("AccuracyScore", *places)),
            fluency=_number(_score("FluencyScore", *places)),
            completeness=_number(completeness),
            overall=None if overall is None else _number(overall),
            transcript=str(best.get("Display") or data.get("DisplayText") or ""),
            words=tuple(words),
            audio_ms=audio_ms,
            provider=self.name,
            raw_cost_micro_usd=estimate_cost_micro_usd(audio_ms, prosody, self.prices),
            prosody=None if prosody_score is None else _number(prosody_score),
        )

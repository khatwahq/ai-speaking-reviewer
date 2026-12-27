"""Azure Speech Pronunciation Assessment via the short-audio REST endpoint."""

import base64
import io
import json
import logging
import wave

import httpx

from speaking_reviewer.health import http_code
from speaking_reviewer.providers.audio import AudioError, decode_header, prepare_audio
from speaking_reviewer.providers.base import (
    AssessmentResult,
    PhonemeResult,
    ProviderAuthError,
    ProviderError,
    ProviderPermanentError,
    ProviderTransientError,
    WordResult,
)

log = logging.getLogger(__name__)

# Standard real-time speech-to-text, region South Africa North: $1.00 per audio hour (owner, 24 Dec). Pronunciation
# assessment is billed as standard speech-to-text. The prosody add-on costs $0.30/h more and is requested only for
# tenants that have it turned on (prosody_enabled, off by default).
MICRO_USD_PER_HOUR = 1_000_000
PROSODY_EXTRA_MICRO_USD_PER_HOUR = 300_000


def estimate_cost_micro_usd(audio_ms: int, prosody: bool = False) -> int:
    rate = MICRO_USD_PER_HOUR + (PROSODY_EXTRA_MICRO_USD_PER_HOUR if prosody else 0)
    return round(audio_ms * rate / 3_600_000)


class AzurePronunciationProvider:
    name = "azure"

    def __init__(
        self,
        key: str,
        region: str,
        *,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not key or not region:
            raise ProviderPermanentError("azure speech key/region not configured")
        self._key = key
        self.region = region
        self.timeout = timeout
        self._transport = transport

    def __repr__(self) -> str:
        return f"AzurePronunciationProvider(region={self.region!r})"

    @property
    def url(self) -> str:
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
            return self._parse(self._post(clip, reference_text, language, prosody), clip_ms, prosody)
        except ProviderError as exc:
            if exc.code in (None, "bad_reply"):  # Azure answered (HTTP 200): it bills the audio sent, used or not
                exc.cost_micro_usd = estimate_cost_micro_usd(clip_ms, prosody)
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
        return estimate_cost_micro_usd(1000)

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
        if status == 429 or status >= 500:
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
                raise ProviderPermanentError(f"azure could not recognize speech: {status}")
            raise ProviderPermanentError(f"azure recognition failed: {status}", "bad_reply")
        nbest = data.get("NBest") or []
        if not nbest:
            raise ProviderPermanentError("azure response has no NBest")
        best = nbest[0]
        pa = best.get("PronunciationAssessment") or best  # scores sit at NBest level in some API versions
        # Microsoft's samples disagree on where it sits; the add-on is paid for even if Azure gave no score.
        prosody_score = pa.get("ProsodyScore", best.get("ProsodyScore")) if prosody else None
        words = []
        for w in best.get("Words", []):
            wpa = w.get("PronunciationAssessment") or w  # flat in the REST API, nested in the SDK's JSON
            phonemes = tuple(
                PhonemeResult(
                    p.get("Phoneme", ""), float((p.get("PronunciationAssessment") or p).get("AccuracyScore", 0))
                )
                for p in w.get("Phonemes", [])
            )
            words.append(
                WordResult(
                    word=w.get("Word", ""),
                    accuracy=float(wpa.get("AccuracyScore", 0)),
                    error_type=wpa.get("ErrorType", "None"),
                    phonemes=phonemes,
                )
            )
        return AssessmentResult(
            accuracy=float(pa.get("AccuracyScore", 0)),
            fluency=float(pa.get("FluencyScore", 0)),
            completeness=float(pa.get("CompletenessScore", 0)),
            overall=None if pa.get("PronScore") is None else float(pa["PronScore"]),
            transcript=best.get("Display") or data.get("DisplayText", ""),
            words=tuple(words),
            audio_ms=audio_ms,
            provider=self.name,
            raw_cost_micro_usd=estimate_cost_micro_usd(audio_ms, prosody),
            prosody=None if prosody_score is None else float(prosody_score),
        )

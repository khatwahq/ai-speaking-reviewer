"""Azure Speech Pronunciation Assessment via the short-audio REST endpoint."""

import base64
import json
import logging

import httpx

from speaking_reviewer.providers.audio import AudioError, decode_header, prepare_audio
from speaking_reviewer.providers.base import (
    AssessmentResult,
    PhonemeResult,
    ProviderAuthError,
    ProviderPermanentError,
    ProviderTransientError,
    WordResult,
)

log = logging.getLogger(__name__)

# Standard real-time speech-to-text, region South Africa North: $1.00 per audio hour (owner, 24 Dec). Pronunciation
# assessment is billed as standard speech-to-text. The prosody add-on (+$0.30/h) is NOT used: EnableProsodyAssessment is
# never sent, and turning it on needs the owner's approval (cost).
USD_PER_AUDIO_HOUR = 1.00
MICRO_USD_PER_MS = USD_PER_AUDIO_HOUR * 1_000_000 / 3_600_000  # ~0.2778


def estimate_cost_micro_usd(audio_ms: int) -> int:
    return round(audio_ms * MICRO_USD_PER_MS)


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

    def assess(self, audio: bytes, audio_format: str, reference_text: str, language: str) -> AssessmentResult:
        if audio_format.lower() != "wav":
            raise ProviderPermanentError(f"unsupported audio format: {audio_format}")
        try:
            # Only the trimmed clip is sent, so it is also what gets billed.
            clip, clip_ms = prepare_audio(audio)
        except AudioError as exc:
            raise ProviderPermanentError(f"invalid audio: {exc}") from None
        info = decode_header(clip)
        config = {
            "ReferenceText": reference_text,
            "GradingSystem": "HundredMark",
            "Granularity": "Phoneme",
            "Dimension": "Comprehensive",
            "EnableMiscue": True,
        }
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
            raise ProviderTransientError("azure request timed out") from None
        except httpx.TransportError as exc:
            raise ProviderTransientError(f"azure transport error: {type(exc).__name__}") from None

        status = resp.status_code
        if status == 429 or status >= 500:
            raise ProviderTransientError(f"azure returned HTTP {status}")
        if status in (401, 403):
            # A bad or rotated key is our fault, not the attempt's: keep it retryable and tell operations.
            log.critical("OPS_ALERT azure speech auth failed: HTTP %s, region %s", status, self.region)
            raise ProviderAuthError(f"azure returned HTTP {status}")
        if status >= 400:
            raise ProviderPermanentError(f"azure returned HTTP {status}")
        try:
            data = resp.json()
        except ValueError:
            raise ProviderTransientError("azure returned invalid JSON") from None
        return self._parse(data, clip_ms)

    def _parse(self, data: dict, audio_ms: int) -> AssessmentResult:
        status = data.get("RecognitionStatus")
        if status != "Success":
            if status in ("InitialSilenceTimeout", "NoMatch", "BabbleTimeout"):
                raise ProviderPermanentError(f"azure could not recognize speech: {status}")
            raise ProviderPermanentError(f"azure recognition failed: {status}")
        nbest = data.get("NBest") or []
        if not nbest:
            raise ProviderPermanentError("azure response has no NBest")
        best = nbest[0]
        pa = best.get("PronunciationAssessment") or best  # scores sit at NBest level in some API versions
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
            raw_cost_micro_usd=estimate_cost_micro_usd(audio_ms),
        )

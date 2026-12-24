from speaking_reviewer.providers.base import (
    AssessmentResult,
    ProviderPermanentError,
    WordResult,
)


class StubProvider:
    """Slot for a future in-house engine."""

    name = "stub"

    def assess(
        self, audio: bytes, audio_format: str, reference_text: str, language: str, *, prosody: bool = False
    ) -> AssessmentResult:
        raise ProviderPermanentError("own engine not available")


class FakeProvider:
    """Deterministic provider for tests. Every reference word gets `accuracy`; calls are recorded."""

    name = "fake"

    def __init__(
        self,
        accuracy: float = 90.0,
        fluency: float = 85.0,
        completeness: float = 100.0,
        audio_ms: int = 1000,
        error: Exception | None = None,
    ) -> None:
        self.accuracy = accuracy
        self.fluency = fluency
        self.completeness = completeness
        self.audio_ms = audio_ms
        self.error = error
        self.calls: list[tuple[int, str, str]] = []

    def assess(
        self, audio: bytes, audio_format: str, reference_text: str, language: str, *, prosody: bool = False
    ) -> AssessmentResult:
        self.calls.append((len(audio), reference_text, language))
        if self.error is not None:
            raise self.error
        words = tuple(WordResult(w, self.accuracy, "None") for w in reference_text.split())
        return AssessmentResult(
            accuracy=self.accuracy,
            fluency=self.fluency,
            completeness=self.completeness,
            transcript=reference_text,
            words=words,
            audio_ms=self.audio_ms,
            provider=self.name,
            raw_cost_micro_usd=0,
            prosody=self.accuracy if prosody else None,
        )

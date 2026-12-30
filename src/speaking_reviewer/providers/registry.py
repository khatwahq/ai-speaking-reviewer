from speaking_reviewer.config import Settings, get_settings
from speaking_reviewer.providers.azure import AzurePronunciationProvider
from speaking_reviewer.providers.azure_free import MS_PER_MIN, AzureFreeTier
from speaking_reviewer.providers.base import Provider, ProviderPermanentError
from speaking_reviewer.providers.stub import StubProvider


def azure_provider(s: Settings, timeout: float | None = None) -> AzurePronunciationProvider | AzureFreeTier:
    """The tier's provider. A key that the tier needs and does not have stops the worker at startup."""

    def build(key: str) -> AzurePronunciationProvider:
        return AzurePronunciationProvider(
            key, s.azure_speech_region, timeout=timeout or s.azure_timeout_seconds, endpoint=s.azure_speech_endpoint
        )

    if s.azure_speech_tier == "S0":
        return build(s.azure_speech_key)
    paid = build(s.azure_speech_key) if s.azure_speech_tier == "auto" else None
    return AzureFreeTier(build(s.azure_speech_key_free), paid, s.azure_free_guard_minutes * MS_PER_MIN)


def get_provider(name: str | None = None, settings: Settings | None = None) -> Provider:
    settings = settings or get_settings()
    name = (name or settings.provider).lower()
    if name == "azure":
        return azure_provider(settings)
    if name == "stub":
        return StubProvider()
    raise ProviderPermanentError(f"unknown provider: {name}")

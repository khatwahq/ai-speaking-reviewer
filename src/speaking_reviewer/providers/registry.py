from speaking_reviewer.config import Settings, get_settings
from speaking_reviewer.providers.azure import AzurePronunciationProvider
from speaking_reviewer.providers.base import Provider, ProviderPermanentError
from speaking_reviewer.providers.stub import StubProvider


def get_provider(name: str | None = None, settings: Settings | None = None) -> Provider:
    settings = settings or get_settings()
    name = (name or settings.provider).lower()
    if name == "azure":
        return AzurePronunciationProvider(settings.azure_speech_key, settings.azure_speech_region)
    if name == "stub":
        return StubProvider()
    raise ProviderPermanentError(f"unknown provider: {name}")

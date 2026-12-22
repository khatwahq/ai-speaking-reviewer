import pytest

from speaking_reviewer.config import Settings
from speaking_reviewer.providers import get_provider
from speaking_reviewer.providers.azure import AzurePronunciationProvider
from speaking_reviewer.providers.base import Provider, ProviderPermanentError
from speaking_reviewer.providers.stub import FakeProvider, StubProvider


def test_default_is_azure():
    s = Settings(_env_file=None, azure_speech_key="fake-key", azure_speech_region="westeurope")
    p = get_provider(settings=s)
    assert isinstance(p, AzurePronunciationProvider)
    assert s.provider == "azure"


def test_stub_selected_by_setting_and_name():
    s = Settings(_env_file=None, provider="stub")
    assert isinstance(get_provider(settings=s), StubProvider)
    assert isinstance(get_provider("stub", settings=s), StubProvider)


def test_unknown_and_unconfigured():
    s = Settings(_env_file=None)
    with pytest.raises(ProviderPermanentError):
        get_provider("nope", settings=s)
    with pytest.raises(ProviderPermanentError):
        get_provider("azure", settings=s)  # no key/region


def test_stub_and_fake():
    with pytest.raises(ProviderPermanentError, match="own engine not available"):
        StubProvider().assess(b"", "wav", "hi", "en-US")
    f = FakeProvider(accuracy=70)
    r = f.assess(b"abc", "wav", "hello world", "en-US")
    assert r.accuracy == 70 and [w.word for w in r.words] == ["hello", "world"]
    assert isinstance(f, Provider)

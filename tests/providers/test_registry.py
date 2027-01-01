import pytest
from pydantic import ValidationError

from speaking_reviewer.config import Settings
from speaking_reviewer.feedback.anthropic_client import AnthropicFeedbackClient
from speaking_reviewer.feedback.deepseek import DeepSeekFeedbackClient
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


def test_the_address_and_the_waits_can_be_changed_without_new_code():
    base = {"azure_speech_key": "k", "azure_speech_region": "westeurope"}
    base |= {"anthropic_api_key": "a", "deepseek_api_key": "d"}
    p = get_provider(settings=Settings(_env_file=None, **base))
    assert p.url.startswith("https://westeurope.stt.speech.microsoft.com/speech/recognition/") and p.timeout == 30
    address = "https://my-speech.cognitiveservices.azure.com/stt/v1"
    base |= {"azure_speech_endpoint": address, "azure_timeout_seconds": 40, "feedback_timeout_seconds": 12}
    changed = Settings(_env_file=None, **base)
    p = get_provider(settings=changed)
    assert (p.url, p.timeout) == (address, 40)
    assert AnthropicFeedbackClient.from_settings(changed)._sdk.timeout == 12
    assert DeepSeekFeedbackClient.from_settings(changed)._timeout == 12


@pytest.mark.parametrize(
    "address",
    [
        "http://x.azure.com/",
        "https://x.azure.com.evil.example/",
        "https://evilazure.com/",
        "x.azure.com",
        "https://x.cloudapp.azure.com/",
        "https://x.westeurope.cloudapp.azure.com/",
        "https://x.blob.core.windows.net/",
        "https://u@x.stt.speech.microsoft.com/",
        "https://x.stt.speech.microsoft.com:8443/",
        "https://x.stt.speech.microsoft.com.evil.example/",
    ],
)
def test_the_key_goes_to_microsoft_only(address):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, azure_speech_endpoint=address)


@pytest.mark.parametrize("wrong", [{"azure_timeout_seconds": 41}, {"feedback_timeout_seconds": 13}])
def test_a_wait_that_would_outlast_the_lease_is_refused(wrong):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **wrong)

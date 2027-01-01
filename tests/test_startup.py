import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from speaking_reviewer import worker
from speaking_reviewer.config import Settings, get_settings
from speaking_reviewer.main import app


@pytest.mark.parametrize("missing", ["AISR_ADMIN_KEY", "AISR_KEY_PEPPER"])
def test_api_refuses_to_start_without_its_secrets(monkeypatch, missing):
    monkeypatch.setenv(missing, "")
    get_settings.cache_clear()
    with pytest.raises(RuntimeError, match=missing), TestClient(app):
        pass
    get_settings.cache_clear()


def test_error_names_the_setting_but_never_a_value():
    with pytest.raises(RuntimeError) as exc:
        Settings(admin_key="", key_pepper="a-real-looking-secret-value").require_secrets()
    assert "AISR_ADMIN_KEY" in str(exc.value) and "a-real-looking-secret-value" not in str(exc.value)


def test_api_starts_with_its_secrets(client):
    with TestClient(app) as c:
        assert c.get("/healthz").json() == {"status": "ok"}


def test_worker_refuses_to_start_without_secrets(monkeypatch):
    monkeypatch.setenv("AISR_KEY_PEPPER", "")
    get_settings.cache_clear()
    with pytest.raises(RuntimeError, match="AISR_KEY_PEPPER"):
        worker.main()
    get_settings.cache_clear()


def test_worker_touches_its_heartbeat_file(monkeypatch, tmp_path):
    beat = tmp_path / "beat"
    monkeypatch.setenv("AISR_HEARTBEAT_FILE", str(beat))
    get_settings.cache_clear()
    stop = threading.Event()
    stop.set()  # the loop body must not run once stopped
    worker.run(lambda job: None, stop)
    assert not beat.exists()
    stop = threading.Event()
    monkeypatch.setattr(worker.jobs, "run_once", lambda db, pipeline, limit: (stop.set(), False)[1])
    worker.run(lambda job: None, stop)
    assert beat.exists()
    get_settings.cache_clear()


@pytest.mark.parametrize(
    "name",
    [
        "admin_key",
        "key_pepper",
        "azure_speech_key",
        "azure_speech_key_free",
        "anthropic_api_key",
        "anthropic_admin_key",
        "deepseek_api_key",
        "openai_api_key",
    ],
)
def test_a_template_comment_is_not_accepted_as_a_key(name):
    values = {"admin_key": "a", "key_pepper": "p", name: "# typed by the owner"}
    with pytest.raises(RuntimeError, match="AISR_" + name.upper()) as error:
        Settings(_env_file=None, **values).require_secrets()
    assert "typed by" not in str(error.value)


def test_the_env_template_has_no_comment_after_a_value():
    template = (Path(__file__).parents[1] / "deploy/env.example").read_text()
    lines = [line for line in template.splitlines() if line and not line.startswith("#")]
    assert lines and not [line for line in lines if "#" in line]

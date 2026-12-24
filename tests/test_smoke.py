import json

import httpx
import pytest

from speaking_reviewer import smoke

WAV = b"RIFF" + b"\x00" * 40


def client_for(handler):
    return httpx.Client(base_url="https://ai.test", transport=httpx.MockTransport(handler), headers={"X-Api-Key": "k"})


def standing(used):
    return httpx.Response(200, json={"tenant_used_ms": used})


def test_a_finished_assessment_is_ok_and_reports_the_billed_time():
    seen = {"quota": 0, "polls": 0, "form": b""}

    def handler(request):
        if request.url.path == "/v1/quota":
            seen["quota"] += 1
            return standing(0 if seen["quota"] == 1 else 1400)
        if request.method == "POST":
            seen["form"] = request.content
            return httpx.Response(202, json={"id": "j1", "status": "queued", "locale": "fr-FR"})
        seen["polls"] += 1
        if seen["polls"] < 2:
            return httpx.Response(200, json={"id": "j1", "status": "under_review", "locale": "fr-FR"})
        return httpx.Response(
            200,
            json={
                "id": "j1",
                "status": "done",
                "locale": "fr-FR",
                "scores": {"overall": 80},
                "word_errors": [{"word": "a"}],
                "evaluation": "أحسنت",
                "billed_seconds": 1.4,
            },
        )

    out = smoke.run(client_for(handler), WAV, "Bonjour", "fr-FR", sleep=lambda s: None)
    assert out["ok"] and out["status"] == "done" and out["locale"] == "fr-FR"
    assert out["billed_seconds"] == 1.4 and out["quota_used_seconds"] == 1.4 and out["word_errors"] == 1
    assert b'name="locale"' in seen["form"] and b"fr-FR" in seen["form"] and b"smoke-" in seen["form"]
    assert json.dumps(out, ensure_ascii=False)  # printable


def test_a_failed_assessment_is_not_ok():
    def handler(request):
        if request.url.path == "/v1/quota":
            return standing(0)
        if request.method == "POST":
            return httpx.Response(202, json={"id": "j", "status": "queued", "locale": "en-US"})
        return httpx.Response(200, json={"id": "j", "status": "failed", "error": "azure speech auth failed"})

    out = smoke.run(client_for(handler), WAV, "x", "en-US", sleep=lambda s: None)
    assert not out["ok"] and out["status"] == "failed" and "auth failed" in out["error"]


def test_a_refused_submit_reports_the_reason():
    def handler(request):
        if request.url.path == "/v1/quota":
            return standing(0)
        return httpx.Response(422, json={"detail": "unsupported_locale"})

    out = smoke.run(client_for(handler), WAV, "x", "xx-XX", sleep=lambda s: None)
    assert out == {"ok": False, "stage": "submit", "http_status": 422, "detail": "unsupported_locale"}


def test_a_stuck_job_times_out_with_a_hint():
    def handler(request):
        if request.url.path == "/v1/quota":
            return standing(0)
        if request.method == "POST":
            return httpx.Response(202, json={"id": "j", "status": "queued", "locale": "en-US"})
        return httpx.Response(200, json={"id": "j", "status": "queued", "locale": "en-US"})

    out = smoke.run(client_for(handler), WAV, "x", "en-US", wait=4, poll=2, sleep=lambda s: None)
    assert not out["ok"] and out["status"] == "queued" and "worker" in out["stage"]


def test_the_key_comes_from_the_environment_only(monkeypatch, capsys, tmp_path):
    monkeypatch.delenv("AISR_SMOKE_API_KEY", raising=False)
    wav = tmp_path / "a.wav"
    wav.write_bytes(WAV)
    assert smoke.main(["--url", "https://ai.test", "--wav", str(wav), "--text", "x"]) == 2
    assert "AISR_SMOKE_API_KEY" in capsys.readouterr().err
    with pytest.raises(SystemExit):  # the key is not an option
        smoke.main(["--url", "https://ai.test", "--wav", str(wav), "--text", "x", "--key", "k"])

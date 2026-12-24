import httpx
import pytest

from speaking_reviewer import loadtest
from tests.providers.helpers import make_wav


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(loadtest, "POLL_SECONDS", 0.01)


def _client(final="done", submit=202, poll=None):
    polls = {}

    def handler(req):
        if req.method == "POST":
            return httpx.Response(submit, json={"id": str(len(polls)), "status": "queued"})
        n = polls[req.url.path] = polls.get(req.url.path, 0) + 1
        if poll and n == 1:
            return httpx.Response(poll)
        done = {"status": final, "billed_seconds": 2.0, "error": "x" if final == "failed" else ""}
        return httpx.Response(200, json={"id": req.url.path.rsplit("/", 1)[1], **done})

    return httpx.Client(base_url="https://x", transport=httpx.MockTransport(handler))


def _run(client, students=5, wait=5.0, target=60.0):
    return loadtest.run(client, b"wav", "hi", "en-US", students, 0.0, wait, target)


def test_a_class_that_finishes():
    r = _run(_client())
    assert r["ok"] and r["outcomes"] == {"done": 5} and r["billed_seconds"] == 10.0 and r["problems"] == {}
    assert r["wait_seconds"]["longest"] >= r["wait_seconds"]["median"] >= 0


def test_a_hiccup_while_polling_is_not_a_failure():
    assert _run(_client(poll=502))["ok"]


def test_failures_refusals_and_slowness_are_not_ok():
    assert _run(_client(final="failed"))["problems"] == {"x": 5}
    refused = _run(_client(submit=429))
    assert refused["outcomes"] == {"refused": 5} and refused["problems"] == {"HTTP 429": 5} and not refused["ok"]
    late = _run(_client(final="queued"), wait=0.05)
    assert late["outcomes"] == {"unfinished": 5} and not late["ok"]
    assert not _run(_client(), target=-1.0)["ok"]


def test_percentile_is_a_measured_value():
    assert loadtest.percentile([], 0.95) is None
    assert loadtest.percentile([float(n) for n in range(1, 31)], 0.95) == 29.0
    assert loadtest.percentile([3.0, 1.0], 0.5) == 1.0


def test_it_sends_nothing_without_yes_or_a_key(tmp_path, monkeypatch, capsys):
    def never(*a, **k):
        raise AssertionError("a request was made")

    monkeypatch.setattr(loadtest, "run", never)
    wav = tmp_path / "a.wav"
    wav.write_bytes(make_wav())
    args = ["--url", "https://x", "--wav", str(wav), "--text", "hi"]
    monkeypatch.delenv("AISR_SMOKE_API_KEY", raising=False)
    assert loadtest.main(args) == 2 and "environment only" in capsys.readouterr().err
    monkeypatch.setenv("AISR_SMOKE_API_KEY", "aisr_secret")
    assert loadtest.main(args) == 2
    err = capsys.readouterr().err
    assert "30 students, 1.0 minutes" in err and "nothing was sent" in err and "aisr_secret" not in err

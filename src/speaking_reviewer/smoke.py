"""One real recording through the PUBLIC API, to prove a deployed stack end to end (and the first real provider call).

    AISR_SMOKE_API_KEY=<tenant key> python -m speaking_reviewer.smoke --url https://ai.example.com \\
        --wav sample.wav --text "Bonjour tout le monde" --locale fr-FR

The tenant key is read from the environment only (never from an argument, so it stays out of shell history and
process lists) and is never printed. The recording must be a 16 kHz mono PCM16 WAV of at most 30 s. It submits one
assessment with a fresh `attempt_id`, polls until it is done or failed, and prints a short summary. Exit code 0 only
when it finished `done`. It spends real minutes of the tenant's quota and real provider money: one short clip is enough.
"""

import argparse
import json
import os
import sys
import time
import uuid
from typing import Any

import httpx

POLL_SECONDS = 2.0
WAIT_SECONDS = 120.0


def _ms(body: dict[str, Any], key: str) -> int | None:
    return body.get(key) if isinstance(body.get(key), int) else None


def run(
    client: httpx.Client,
    wav: bytes,
    text: str,
    locale: str,
    student_ref: str = "smoke-test",
    wait: float = WAIT_SECONDS,
    poll: float = POLL_SECONDS,
    sleep=time.sleep,
) -> dict[str, Any]:
    """Submit and follow one assessment. Returns the summary dict; `ok` is True only for a finished `done`."""
    attempt_id = f"smoke-{uuid.uuid4()}"
    before = client.get("/v1/quota")
    before.raise_for_status()
    sent = client.post(
        "/v1/assessments",
        data={"student_ref": student_ref, "attempt_id": attempt_id, "reference_text": text, "locale": locale},
        files={"audio": ("smoke.wav", wav, "audio/wav")},
    )
    if sent.status_code != 202:
        return {"ok": False, "stage": "submit", "http_status": sent.status_code, "detail": _detail(sent)}
    job = sent.json()
    waited = 0.0
    while job.get("status") in ("queued", "under_review") and waited < wait:
        sleep(poll)
        waited += poll
        got = client.get(f"/v1/assessments/{job['id']}")
        got.raise_for_status()
        job = got.json()
    after = client.get("/v1/quota")
    after.raise_for_status()
    used = (_ms(after.json(), "tenant_used_ms") or 0) - (_ms(before.json(), "tenant_used_ms") or 0)
    summary = {
        "ok": job.get("status") == "done",
        "status": job.get("status"),
        "locale": job.get("locale"),
        "attempt_id": attempt_id,
        "scores": job.get("scores"),
        "word_errors": len(job.get("word_errors") or []),
        "evaluation": job.get("evaluation"),
        "billed_seconds": job.get("billed_seconds"),
        "quota_used_seconds": used / 1000,
        "waited_seconds": waited,
        "error": job.get("error", ""),
    }
    if job.get("status") in ("queued", "under_review"):
        summary["stage"] = "timeout: the worker did not finish in time (is it running? `docker compose logs worker`)"
    return summary


def _detail(resp: httpx.Response) -> Any:
    try:
        return resp.json().get("detail")
    except Exception:
        return resp.text[:200]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Submit one recording through the public API and print the result.")
    parser.add_argument("--url", required=True, help="API base URL, e.g. https://ai.example.com")
    parser.add_argument("--wav", required=True, help="16 kHz mono PCM16 WAV, at most 30 s")
    parser.add_argument("--text", required=True, help="the reference text the student reads")
    parser.add_argument("--locale", default="en-US", help="BCP-47 locale, see GET /v1/locales (default en-US)")
    parser.add_argument("--student", default="smoke-test", help="student_ref to charge (default smoke-test)")
    parser.add_argument("--wait", type=float, default=WAIT_SECONDS, help="seconds to wait for the result")
    args = parser.parse_args(argv)
    key = os.environ.get("AISR_SMOKE_API_KEY", "")
    if not key:
        print("set AISR_SMOKE_API_KEY to the tenant's API key (environment only)", file=sys.stderr)
        return 2
    with open(args.wav, "rb") as handle:
        wav = handle.read()
    with httpx.Client(base_url=args.url.rstrip("/"), headers={"X-Api-Key": key}, timeout=30.0) as client:
        summary = run(client, wav, args.text, args.locale, args.student, args.wait)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

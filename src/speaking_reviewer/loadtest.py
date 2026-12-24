"""A class submitting together, through the PUBLIC API: how long does the last student wait, and does anything fail?

    AISR_SMOKE_API_KEY=<TEST tenant key> python -m speaking_reviewer.loadtest --url https://ai.example.com \\
        --wav sample.wav --text "The boy read the lesson." --students 30 --yes

Each student submits once, spread over --spread seconds. It spends real quota minutes and provider money, so it first
prints an estimate and stops unless --yes is given. Use a TEST tenant: the usage stays in that tenant's ledger for good.
The key is read from the environment only and never printed. Exit code 0 only when every attempt finished `done` and
95% of the students waited no longer than --target seconds.
"""

import argparse
import io
import json
import math
import os
import sys
import time
import uuid
import wave
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

import httpx

MAX_STUDENTS = 200
POLL_SECONDS = 2.0
USD_PER_AUDIO_HOUR = 1.30  # Azure with prosody on: the dearer case, so the estimate is never too low
USD_PER_COMMENT = 0.0006  # Claude Haiku 5.5 with a reply at the token limit
OPEN = ("queued", "under_review")


@dataclass
class Attempt:
    outcome: str = "unfinished"  # done / failed / refused / error / unfinished
    detail: str = ""
    submit_seconds: float | None = None
    wait_seconds: float | None = None  # from the student's click to the finished result
    finished_at: float | None = None
    billed_seconds: float = 0.0


def percentile(values: list[float], share: float) -> float | None:
    """Nearest rank: a value that was really measured."""
    if not values:
        return None
    return round(sorted(values)[math.ceil(share * len(values)) - 1], 1)


def one_student(
    client: httpx.Client,
    wav: bytes,
    text: str,
    locale: str,
    ref: str,
    deadline: float,
    clock=time.monotonic,
    sleep=time.sleep,
) -> Attempt:
    out = Attempt()
    start = clock()
    try:
        sent = client.post(
            "/v1/assessments",
            data={"student_ref": ref, "attempt_id": ref, "reference_text": text, "locale": locale},
            files={"audio": ("load.wav", wav, "audio/wav")},
        )
        out.submit_seconds = clock() - start
        if sent.status_code != 202:
            out.outcome, out.detail = "refused", f"HTTP {sent.status_code}"
            return out
        job = sent.json()
        while job["status"] in OPEN and clock() < deadline:
            sleep(POLL_SECONDS)
            got = client.get(f"/v1/assessments/{job['id']}")
            if got.status_code == 429 or got.status_code >= 500:
                continue  # a hiccup while polling is not the attempt's failure; the deadline still ends it
            got.raise_for_status()
            job = got.json()
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        out.outcome, out.detail = "error", type(exc).__name__
        return out
    if job["status"] in OPEN:
        return out
    out.outcome = job["status"]
    out.detail = "" if job["status"] == "done" else str(job.get("error", ""))[:120]
    out.finished_at = clock()
    out.wait_seconds = out.finished_at - start
    out.billed_seconds = float(job.get("billed_seconds") or 0)
    return out


def run(
    client: httpx.Client, wav: bytes, text: str, locale: str, students: int, spread: float, wait: float, target: float
) -> dict[str, Any]:
    name = f"load-{uuid.uuid4().hex[:8]}"
    begin = time.monotonic()

    def student(n: int) -> Attempt:
        time.sleep(max(0.0, begin + spread * n / students - time.monotonic()))
        return one_student(client, wav, text, locale, f"{name}-{n:03d}", begin + spread + wait)

    with ThreadPoolExecutor(max_workers=students) as pool:
        attempts = list(pool.map(student, range(students)))
    waits = [a.wait_seconds for a in attempts if a.wait_seconds is not None and a.outcome == "done"]
    ends = [a.finished_at for a in attempts if a.finished_at is not None]
    p95 = percentile(waits, 0.95)
    outcomes = Counter(a.outcome for a in attempts)
    submits = [a.submit_seconds for a in attempts if a.submit_seconds is not None]
    took = max(ends) - begin if ends else None
    return {
        "ok": outcomes["done"] == students and p95 is not None and p95 <= target,
        "run": name,
        "students": students,
        "outcomes": dict(outcomes),
        "problems": dict(Counter(a.detail for a in attempts if a.detail)),
        "submit_seconds": {"median": percentile(submits, 0.5), "p95": percentile(submits, 0.95)},
        "wait_seconds": {"median": percentile(waits, 0.5), "p95": p95, "longest": percentile(waits, 1.0)},
        "target_seconds": target,
        "all_finished_after_seconds": None if took is None else round(took, 1),
        "attempts_per_minute": None if not took else round(60 * len(ends) / took, 1),
        "billed_seconds": round(sum(a.billed_seconds for a in attempts), 1),
    }


def clip_seconds(wav: bytes) -> float:
    with wave.open(io.BytesIO(wav)) as w:
        return w.getnframes() / w.getframerate()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="A class submitting together through the public API.")
    p.add_argument("--url", required=True, help="API base URL, e.g. https://ai.example.com")
    p.add_argument("--wav", required=True, help="16 kHz mono PCM16 WAV, at most 30 s")
    p.add_argument("--text", required=True, help="the reference text of the recording")
    p.add_argument("--locale", default="en-US")
    p.add_argument("--students", type=int, default=30, choices=range(1, MAX_STUDENTS + 1), metavar=f"1-{MAX_STUDENTS}")
    p.add_argument("--spread", type=float, default=60.0, help="seconds over which the class submits (default 60)")
    p.add_argument("--wait", type=float, default=600.0, help="seconds to wait after the last submission (default 600)")
    p.add_argument("--target", type=float, default=120.0, help="acceptable wait for 95%% of the students (default 120)")
    p.add_argument("--yes", action="store_true", help="really run it: spends quota and provider money")
    args = p.parse_args(argv)
    key = os.environ.get("AISR_SMOKE_API_KEY", "")
    if not key:
        print("set AISR_SMOKE_API_KEY to a TEST tenant's API key (environment only)", file=sys.stderr)
        return 2
    with open(args.wav, "rb") as handle:
        wav = handle.read()
    audio = clip_seconds(wav) * args.students
    usd = audio / 3600 * USD_PER_AUDIO_HOUR + args.students * USD_PER_COMMENT
    print(
        f"{args.students} students, {audio / 60:.1f} minutes of quota, at most about ${usd:.2f} of provider cost",
        file=sys.stderr,
    )
    if not args.yes:
        print("nothing was sent: add --yes to run it", file=sys.stderr)
        return 2
    limits = httpx.Limits(max_connections=args.students)
    headers = {"X-Api-Key": key}
    with httpx.Client(base_url=args.url.rstrip("/"), headers=headers, timeout=60.0, limits=limits) as client:
        report = run(client, wav, args.text, args.locale, args.students, args.spread, args.wait, args.target)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

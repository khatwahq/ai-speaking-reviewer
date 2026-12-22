# AI Speaking Reviewer

A Khatwa AI product. Independent multi-tenant speaking-assessment service (own API, Postgres, queue, audio storage). The Khatwa LMS and the
Control Plane are API customers only. 

## Develop
```
python3.13 -m venv .venv && .venv/bin/pip install --require-hashes -r requirements/dev.txt
export AISR_TEST_DATABASE_URL=postgresql+psycopg://USER:PASS@localhost:5432/speaking_reviewer_test   # throwaway DB, wiped by tests
.venv/bin/ruff check . && .venv/bin/ruff format --check . && .venv/bin/pytest
```
Config comes from `AISR_*` env vars (see `.env.example`). No secrets in the repo; tests never call real providers.

## Deploy
The service refuses request bodies over `AISR_MAX_UPLOAD_BYTES` (2 MiB) plus 64 KiB of form data. Set the same limit on the
reverse proxy in front of it (nginx: `client_max_body_size 2200k;`) so oversized uploads stop there.

## API
The tenant API (header `X-Api-Key`) is described in [docs/API.md](docs/API.md); its OpenAPI schema is
[docs/openapi.json](docs/openapi.json). After changing a `/v1` route run `PYTHONPATH=src python -m
speaking_reviewer.openapi_export` (a test fails while the file is stale).

## Worker
`python -m speaking_reviewer.worker` processes the queue (API and worker need the same database and `AISR_AUDIO_DIR`).
Run one or more. SIGTERM lets the job in hand finish. It refuses to start without the provider settings; a rejected
provider key retries every 5 minutes without failing jobs.

## Audio
Assessment input is WAV PCM16, 16 kHz, mono (plain or WAVE_FORMAT_EXTENSIBLE header); clients must record or convert
to that. Silence is trimmed before the provider call and the trimmed length is what gets billed.

## Money and time
Durations are integer milliseconds; costs are integer micro-USD. One charge per assessed attempt (idempotency key);
limits are hard at tenant and student level; the billing cycle starts on each tenant's own day (1-31;
a month without that day starts its cycle on its last day).

## Pull requests
Free plan: no branch protection on private repos. Convention: merge only with green CI and Supervisor review.

# Khatwa AI

Independent multi-tenant speaking-assessment service (own API, Postgres, queue, audio storage). The Khatwa LMS and the
Control Plane are API customers only. Design and decisions: see the owner spec in the platform repo (`wt/AI_SPEAKING_V1_SPEC.md`).

## Develop
```
python3.13 -m venv .venv && .venv/bin/pip install --require-hashes -r requirements/dev.txt
export KHATWA_AI_TEST_DATABASE_URL=postgresql+psycopg://USER:PASS@localhost:5432/khatwa_ai_test   # throwaway DB, wiped by tests
.venv/bin/ruff check . && .venv/bin/ruff format --check . && .venv/bin/pytest
```
Config comes from `KHATWA_AI_*` env vars (see `.env.example`). No secrets in the repo; tests never call real providers.

## Money and time
Durations are integer milliseconds; costs are integer micro-USD. One charge per assessed attempt (idempotency key);
limits are hard at tenant and student level; the billing cycle starts on each tenant's own day (1-28).

## Pull requests
Free plan: no branch protection on private repos. Convention: merge only with green CI and Supervisor review.

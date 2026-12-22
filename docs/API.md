# AI Speaking Reviewer: API contract (v1)

Machine-readable: [`openapi.json`](openapi.json) (generated from the code; a test fails if it is stale).
Two audiences: the **LMS** (tenant API, `/v1/...`) and the **Control Plane** (admin API, `/admin/...`).

## Conventions
- Auth. LMS: header `X-Api-Key: aisr_...` (header names are case-insensitive). Control Plane: header `X-Admin-Key`.
  Keys are shown once on creation and stored only as an HMAC hash; revoke from `/admin/tenants/{id}/keys/{key}`.
- Durations are **milliseconds** (`*_ms`) in quota objects and **seconds** (`billed_seconds`) in results. Money is integer
  **USD cents** (`price_usd_cents`). Student ids (`student_ref`) are opaque LMS ids, never names or e-mail addresses.
- Billing cycle: starts on the tenant's own day (1-31; in shorter months it renews on the last day). Unused minutes do
  not roll over; approved extra minutes count for the cycle in which they are approved.
- Errors: JSON `{"detail": "..."}`. 401 bad/missing key, 403 tenant suspended, 404 not found (also for another
  tenant's object), 413/415/422 bad upload, 429 quota (see below).

## Submitting an attempt
`POST /v1/assessments` (multipart/form-data) -> `202`

| field | |
|---|---|
| `audio` | WAV, **PCM 16-bit, 16 kHz, mono**, max 30 s after silence trim (32 s raw), max 2 MB. Anything else: `415`/`422` at once, nothing stored, no quota held |
| `student_ref` | opaque id, `[A-Za-z0-9_.:-]{1,128}` |
| `attempt_id` | the LMS attempt id, same charset. **Idempotency key**: sending the same `attempt_id` again returns the same job and never stores or charges twice |
| `reference_text` | what the student should read (1-2000 chars) |
| `language` | optional, default `en-US` |
| `criteria` | optional JSON object, kept with the job (the LMS maps scores to the teacher's points) |

`429` with `detail` = `student_quota_exceeded` (the student has no minutes left: disable Speaking for them until the
cycle renews), `tenant_quota_exceeded` (the whole pool is used) or `tenant_suspended`. An attempt that was already
accepted is **always finished and charged**, even if it pushes usage past a limit (flagged `over_limit` in the ledger);
only NEW attempts are refused.

## Result
`GET /v1/assessments/{id}` -> `200`

```json
{
  "id": "uuid", "attempt_id": "att-1",
  "status": "queued | under_review | done | failed",
  "scores": {"accuracy": 82.0, "fluency": 74.5, "completeness": 100.0, "overall": 85.5},
  "word_errors": [{"word": "boy", "type": "mispronunciation", "index": 1}],
  "evaluation": "short Arabic text for the student",
  "transcript": "what the engine heard (for the LMS; never sent to DeepSeek)",
  "billed_seconds": 8.4,
  "error": ""
}
```
- `queued`: waiting. `under_review`: processing or waiting for an automatic retry (provider slow/down): show "under
  review, result in a few minutes". `done`: all result fields are set. `failed`: gave up; **never charged**; `error`
  explains. Result fields are `null` until `done`. Poll with a back-off (a few seconds).
- Scores are 0-100. `overall` is the mean of the three criteria; prosody is not part of V1. `word_errors[].type` is
  `mispronunciation | omission | insertion`; `index` is the word's position in the reference text.
- `billed_seconds` is the assessed (silence-trimmed) audio, i.e. what was charged.

`GET /v1/assessments/{id}/audio` -> the recording (`audio/wav`, `Cache-Control: no-store`) for the teacher. Tenant-scoped;
every read is logged. Recordings are kept on the Khatwa AI server.

## Quotas (the service is the source of truth)
| call | purpose |
|---|---|
| `GET /v1/quota` | tenant pool for the current cycle (limit / used / remaining) |
| `GET /v1/students/{ref}/quota` | one student's limit / used / remaining + the pool |
| `POST /v1/students/quota` `{"student_refs": [...]}` (max 1000) | the same for many students in one call (class list); unknown students show the default allowance and 0 used |
| `PUT /v1/default-allowance` `{"minutes": n}` | the teacher's default minutes per student (students without an override follow it) |
| `PUT /v1/students/{ref}/limit` `{"minutes": n}` | set one student's absolute limit |
| `POST /v1/students/{ref}/extra` `{"minutes": n}` | add minutes on top of the student's current limit |
| `GET /v1/packs` | extra-minute packs offered to this tenant with prices (set by the Control Plane; global defaults if none) |
| `POST /v1/extra-requests` `{"minutes": n, "note": ""}` / `GET /v1/extra-requests` | ask for more minutes; stays `pending` until the Control Plane approves. Nothing is charged automatically |

Quota objects: `cycle_start`, `tenant_limit_ms`, `tenant_used_ms`, `tenant_remaining_ms` and, for a student,
`student_limit_ms`, `student_used_ms`, `student_remaining_ms`. Attempts in flight are counted against the limits when
a new attempt is submitted.

## Control Plane (admin API, `X-Admin-Key`)
Tenants `POST/GET /admin/tenants`, `GET/PATCH /admin/tenants/{id}` (name, status `active|suspended`, `cycle_day`,
`pool_minutes`, `default_student_minutes`); keys `POST/GET /admin/tenants/{id}/keys`, `DELETE .../keys/{key_id}`;
`GET /admin/tenants/{id}/standing`; `GET /admin/tenants/{id}/usage` (this cycle: attempts, billed ms, DeepSeek tokens
cached/uncached/out, cost in micro-USD, storage bytes); packs `PUT /admin/tenants/{id}/packs`
(`{"packs":[{"minutes":1000,"price_usd_cents":3000}]}`, empty list = defaults); extra minutes `GET /admin/extra-requests?status=pending`,
`POST /admin/extra-requests/{id}/approve|reject`.

## Worker
`python -m speaking_reviewer.worker` runs the queue (trim -> provider -> feedback -> charge). Several workers can run at
once. A provider credential failure keeps jobs waiting (retried every 5 min, not counted against the retry limit) and is
logged at ERROR level for operations; other temporary failures retry with back-off up to 5 runs.

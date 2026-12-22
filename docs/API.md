# AI Speaking Reviewer: tenant API

For API customers (the LMS). The machine-readable schema is [openapi.json](openapi.json).

## Basics
- Header `X-Api-Key: <key>` on every call. One key belongs to one tenant; it only ever sees that tenant's data.
- `student_ref` is your own opaque student id (`A-Z a-z 0-9 _ . : -`, 1 to 128). Never send a name, phone or email.
- Durations are integer milliseconds (`*_ms`); request bodies take whole minutes.
- Errors are `{"detail": ...}`: 401 missing, wrong or revoked key; 403 tenant suspended; 404 not found (also for
  another tenant's data); 413 too large (over 2 MB, or a recording longer than 32 s before the silence is trimmed); 415 unsupported audio; 422 invalid input; 429 out of minutes.

## Assessments
### `POST /v1/assessments` (multipart) -> 202
Fields: `audio` (WAV PCM16, 16 kHz, mono, at most 2 MiB), `student_ref`, `attempt_id` (your idempotency key: sending it
again returns the same job and charges nothing), `reference_text` (1 to 2000), `language` (default `en-US`),
`criteria` (a JSON object as a string).

429 `detail`: `tenant_quota_exceeded` or `student_quota_exceeded`.

### `GET /v1/assessments/{id}`
`{id, attempt_id, status, result, error}`. `status`:
- `queued`: waiting.
- `under_review`: a run has started and the result is not ready yet (including provider retries).
- `done`: `result` is set.
- `failed`: given up; `error` says why. Never charged.

`result` when `done` (the fixed contract):

| Field | Content |
| --- | --- |
| `scores` | `{accuracy, fluency, completeness, overall}`, each 0 to 100 |
| `word_errors` | list of `{word, type, index}` |
| `evaluation` | short Arabic text for the student |
| `transcript` | what was heard; returned to you only, never sent to the text model |
| `billed_seconds` | the assessed (silence-trimmed) duration that was charged |

### `GET /v1/assessments/{id}/audio`
The recording, streamed as `audio/wav` (`Cache-Control: private, no-store`; range requests work). Every request is
logged. It needs the API key, so proxy it through your server and apply your own staff-only check; never give the key
to a browser.

## Quotas
The service is the source of truth. A cycle starts on the tenant's own day (1 to 31; a month without that day starts on
its last day). Nothing rolls over.

Two limits apply to every new attempt, and both must have room:
1. **Tenant pool** = the monthly pool set by Khatwa plus the extra-minute requests Khatwa approved for this cycle.
2. **Student limit** = the student's allowance (their own if set, otherwise the default) plus their extra minutes for
   this cycle.

**Nothing on this API changes the tenant pool.** Raising a default, an allowance or a student's extra only lets students
take a larger share of the same pool; the sum of student limits may exceed it. More pool minutes need an extra request
that Khatwa approves. Khatwa's admin can also change the default allowance; the last write wins.

Attempts still being processed hold 30 s each against both limits, so a 429 can arrive while `*_remaining_ms` is still
above zero. An accepted attempt is always finished and charged, even if it ends slightly past a limit.

| Call | Body | Answer |
| --- | --- | --- |
| `GET /v1/quota` | | tenant standing |
| `GET /v1/students/{ref}/quota` | | standing |
| `GET /v1/students/quota?refs=u1,u2` | | tenant standing fields plus `results[]`; 1 to 200 refs |
| `GET /v1/default-student-limit` | | `{minutes, default_student_ms}` |
| `PUT /v1/default-student-limit` | `{minutes}` (1 or more) | same; applies to students with no allowance of their own |
| `PUT /v1/students/{ref}/limit` | `{minutes}` (1 or more) | standing; the student's own monthly allowance, kept across cycles |
| `PUT /v1/students/{ref}/extra-minutes` | `{minutes}` (0 removes) | standing; extra for the current cycle only. Sets the total, so repeating it adds nothing |
| `POST /v1/extra-requests` | `{minutes, note}` | 201, a `pending` request for more pool minutes |
| `GET /v1/extra-requests` | | your requests and their status |

Standing: `{cycle_start, tenant_limit_ms, tenant_used_ms, tenant_remaining_ms, student_limit_ms, student_used_ms,
student_remaining_ms, student_extra_ms}` (the student fields are `null` on `GET /v1/quota`). `student_limit_ms` already
includes `student_extra_ms`.

# AI Speaking Reviewer: tenant API

For API customers (the LMS). The machine-readable schema is [openapi.json](openapi.json). Every JSON example on this page is
checked against the service by a test, field by field, so an example shows exactly the answer you get.

## Basics
- Header `X-Api-Key: <key>` on every call. One key belongs to one tenant; it only ever sees that tenant's data.
- `student_ref` is your own opaque student id (`A-Z a-z 0-9 _ . : -`, 1 to 128). Never send a name, phone or email.
- Durations are integer milliseconds (`*_ms`); request bodies take whole minutes.
- Errors are `{"detail": ...}`: 401 missing, wrong or revoked key; 403 tenant suspended; 404 not found (also for
  another tenant's data); 413 too large (over 2 MB, or a recording longer than 32 s before the silence is trimmed); 415 unsupported audio; 422 invalid input; 429 out of minutes.

## Assessments
### `POST /v1/assessments` (multipart) -> 202
Fields: `audio` (WAV PCM16, 16 kHz, mono, at most 2 MiB), `student_ref`, `attempt_id` (your idempotency key: sending it
again returns the same job and charges nothing), `reference_text` (1 to 2000 characters, with at least one letter or digit, else 422), `locale` (the language the question is assessed in; default `en-US`; see below),
`criteria` (a JSON object as a string), `rhythm` (optional: the teacher's marks and word notes as a JSON string, see [PRONUNCIATION.md](PRONUNCIATION.md)).
Marks that are not valid never refuse a recording: it is marked without them and `rhythm_error` says why. Check them with
`POST /v1/rhythm/check` before the teacher saves.

**Locale.** `locale` is a BCP-47 code from `GET /v1/locales` (the 33 locales Azure supports for pronunciation
assessment: English, French, German, Spanish and more). It is matched case-insensitively and stored in its canonical
form (`fr-fr` becomes `fr-FR`). A bare language code means its main locale (`en` is `en-US`, `fr` is `fr-FR`, `de` is `de-DE`, `es` is `es-ES`, `ar` is
`ar-EG`, `pt` is `pt-BR`, `zh` is `zh-CN`; `GET /v1/locales` lists the full set). Anything else is `422` with `detail: "unsupported_locale"` and nothing is queued or
counted against quota. Choose it per question. The audio is recognised and scored in that language, and the Arabic
feedback is written by a teacher of that language. The response and the later `GET` carry `locale`. The old field name
`language` is still accepted (deprecated); if both are sent they must agree. Retrying an `attempt_id` with a different locale is `409` (`attempt_id reused with a
different request`); a retry with the same locale, or one that omits it, returns the same job. Billing does not depend on the locale.

409: `attempt_id` was already used with a different locale.

429 `detail`: `tenant_quota_exceeded` or `student_quota_exceeded`.

### `GET /v1/locales`
The allowlist for a dropdown (shortened here to one entry):

<!-- answer: GET /v1/locales 200 -->
```json
{"default": "en-US", "locales": [{"locale": "fr-FR", "language": "French", "label": "French (France)"}]}
```

The academy's languages (en-US, en-GB, fr-FR, de-DE, es-ES) come first.

### `GET /v1/assessments/{id}`
The answer is **one flat object**: `scores`, `word_errors` and the other result fields are at the top level, beside `status`.
There is no `result` wrapper. `POST /v1/assessments` answers with the same object, still `queued`. When it is done:

<!-- answer: GET /v1/assessments/{assessment_id} 200 -->
```json
{
  "id": "0b8f6c1e-2f0a-4c39-9d57-6a1f3f1f7a11",
  "attempt_id": "lms-attempt-481",
  "status": "done",
  "locale": "en-US",
  "scores": {"accuracy": 70, "fluency": 80, "completeness": 67, "overall": 73, "prosody": null},
  "word_errors": [
    {"word": "fox", "type": "mispronunciation", "index": 2, "explanation": "النطق مش واضح كفاية، اسمعها تاني وكرّرها بالراحة.", "note": null}
  ],
  "evaluation": "أحسنت! راجع نطق كلمة «fox» وكرّرها بصوت عالي.",
  "transcript": "The red fax.",
  "billed_seconds": 1.4,
  "error": "",
  "notice": null,
  "rhythm_version": 1,
  "rhythm_score": 50,
  "rhythm": [
    {"index": 0, "mark": null, "status": "matched", "pause_ms": 30, "azure_break": null},
    {"index": 1, "mark": null, "status": "unexpected", "pause_ms": 620, "azure_break": null},
    {"index": 2, "mark": "end", "status": null, "pause_ms": null, "azure_break": null}
  ],
  "rhythm_error": "",
  "fluency_without_rhythm": null
}
```

Before that (here just submitted):

<!-- answer: POST /v1/assessments 202 -->
```json
{
  "id": "0b8f6c1e-2f0a-4c39-9d57-6a1f3f1f7a11",
  "attempt_id": "lms-attempt-481",
  "status": "queued",
  "locale": "en-US",
  "scores": null,
  "word_errors": [],
  "evaluation": null,
  "transcript": null,
  "billed_seconds": null,
  "error": "",
  "notice": null,
  "rhythm_version": null,
  "rhythm_score": null,
  "rhythm": null,
  "rhythm_error": "",
  "fluency_without_rhythm": null
}
```

`status`:
- `queued`: waiting.
- `under_review`: a run has started and the result is not ready yet (including provider retries).
- `done`: `scores`, `evaluation`, `transcript` and `billed_seconds` are set. `word_errors` may still be an empty list: no wrong word.
- `failed`: given up; `error` says why and the result fields stay `null`. Never charged.

**`scores: null` means "no score", never 0.** Show a score only when `status` is `done`.

| Field | Content |
| --- | --- |
| `scores` | `{accuracy, fluency, completeness, overall, prosody}`, each 0 to 100. `prosody` (intonation, stress, rhythm) is `null` unless Khatwa turned it on for your account and the locale is `en-US`; when it is scored, `overall` counts it too, so do not compare `overall` before and after the switch |
| `word_errors` | list of `{word, type, index, explanation, note}`; `index` is the word of `reference_text`, counted from 0 between white space (`well-known` is one word, also when two pieces of it are listed); `explanation` is one short Egyptian-Arabic sentence (at most 90 characters) saying what is wrong with the word and how to fix it, written in the same AI call as `evaluation` (a fixed sentence per error type when the AI is unavailable); absent (`null`) on results made before it existed |
| `evaluation` | short Egyptian-Arabic text for the student, at most 480 characters, the same voice whichever AI wrote it ([KHATWA_VOICE.md](KHATWA_VOICE.md)) |
| `transcript` | what was heard; returned to you only, never sent to the text model |
| `notice` | `null`, or one Arabic sentence for the student while Khatwa has paused the service: the recording is safe and waits. It can stand beside `queued` and `under_review`; show it instead of your own "under review" text |
| `rhythm_version` | `1` when `rhythm` is given, else `null` |
| `rhythm` | the student's pauses, one item per word of the text, numbered as in `word_errors`: `{index, mark, status, pause_ms, azure_break}`. `mark` is the pause the punctuation expects after the word (`short_pause` after `, ; :` or a dash, `end` after `. ! ?`, else `null`). `status`: `matched` = as expected; `missed` = expected, but under 200 ms; `unexpected` = 400 ms or more where none was expected; `null` = cannot say (the last word, a word beside it not read, something said in between, or a full stop that may not end a sentence: after a number, an initial or an abbreviation such as `U.S.`). `pause_ms` is the silence after the word. `azure_break` (`unexpected`, `missing`) is Azure's own verdict and only there with prosody. The whole list is `null` when the words could not be matched to the text, and on older results. **The limits are a first guess: do not show a student a mistake from them before real recordings have confirmed them** |
| `rhythm`, with a teacher's marks | they replace the punctuation: `mark` is the teacher's (`short_pause`, `long_pause`, `link`, `end`) or `null`, and only marked places are judged. `long_pause` needs 400 ms, `link` is `unexpected` from 200 ms on. The last word's `end` is `matched` when the word was read; it is shown and never counted |
| `rhythm_score` | 0 to 100: the share of judged places that are `matched` (the last word is never counted), or `null` |
| `rhythm_error` | empty, or why the teacher's marks were not used (a code of `POST /v1/rhythm/check`) |
| `fluency_without_rhythm` | `null`, or the fluency before the pauses were counted in. Only when the teacher sent `count_in_fluency: true` and something could be judged; `scores.fluency` is then half fluency, half `rhythm_score`. `overall` never changes |
| `word_errors[].note` | the teacher's note on that word, as it was sent, or `null`; also `null` when it is not certain which word of the text was meant |
| `billed_seconds` | the assessed (silence-trimmed) duration that was charged |

### `POST /v1/rhythm/check`
Body `{reference_text, rhythm}`, with `rhythm` as an object. For the teacher's editor: free, calls nobody, stores nothing.

<!-- answer: POST /v1/rhythm/check 200 -->
```json
{
  "words": ["I", "would", "like", "two,", "please."],
  "errors": [{"path": "marks[0].after", "code": "no_such_word"}]
}
```

`words` are numbered from 0; every `index` and `after` means these. `errors` is empty when the marks can be saved. Codes:
`no_such_word`, `repeated`, `unknown_mark`, `only_end_here` (after the last word only `end`), `empty_note`, `too_long`,
`syllables_do_not_match`, `no_such_syllable`, `wrong_type`, `too_big` (over 32 KiB).

### `GET /v1/assessments/{id}/audio`
The recording, streamed as `audio/wav` (`Cache-Control: private, no-store`; range requests work). Every request is
logged. It needs the API key, so proxy it through your server and apply your own staff-only check; never give the key
to a browser.

## A teacher's recording
Finds when each word of a text starts and ends, so that the LMS can play one word from its own copy. No scores and no
feedback text. The design is in [PRONUNCIATION.md](PRONUNCIATION.md).

### `POST /v1/references` (multipart) -> 202
Fields: `audio` (as for an assessment; more than 30 s of speech is refused at once with 413), `reference_id` (your
idempotency key, the same characters as `attempt_id`), `reference_text` (as for an assessment), `locale` (as for an
assessment; `en-US` when left out).

The same `reference_id` with the same text, locale and file returns the same object and charges nothing. With another
text, locale or file it is 409: a new recording or a changed text needs a new `reference_id`.

429 `detail`: `tenant_quota_exceeded`, or `too_many_references`: 10 of your recordings are being
worked on or failed within the last hour for what is in them (nobody is charged for those, so they are limited). `Retry-After`
says how many seconds to wait. The seconds of speech come from the tenant pool and from no student; while it is
processed it holds 30 s of the pool, like an attempt. A failed recording is never charged.

<!-- answer: POST /v1/references 202 -->
```json
{
  "id": "5d3c1c0e-6a53-4a55-9a0e-0d6f0a1f2b33",
  "reference_id": "q-812-v3",
  "status": "queued",
  "locale": "en-US",
  "duration_ms": 1600,
  "words": [
    {"index": 0, "word": "I", "start_ms": null, "end_ms": null},
    {"index": 1, "word": "would", "start_ms": null, "end_ms": null},
    {"index": 2, "word": "like", "start_ms": null, "end_ms": null}
  ],
  "error": ""
}
```

### `GET /v1/references/{id}`
The same object, here when it is done:

<!-- answer: GET /v1/references/{id} 200 -->
```json
{
  "id": "5d3c1c0e-6a53-4a55-9a0e-0d6f0a1f2b33",
  "reference_id": "q-812-v3",
  "status": "done",
  "locale": "en-US",
  "duration_ms": 1600,
  "words": [
    {"index": 0, "word": "I", "start_ms": 240, "end_ms": 380},
    {"index": 1, "word": "would", "start_ms": 390, "end_ms": 610},
    {"index": 2, "word": "like", "start_ms": 620, "end_ms": 900}
  ],
  "error": ""
}
```

- `status`: `queued`, `done` or `failed`. Students' recordings go first, so on a busy day it can stay `queued` for a while;
  it also waits, and does not fail, while Khatwa has paused the service.
- `words`: always one entry per word of the text (the pieces between white space that have a letter or a digit, from 0).
  The times are `null` until `status` is `done`. After that, `null` means that the word was not found, or that it could not
  be told apart with certainty: hide its play button.
- `duration_ms` and the times are in the file you sent, the silence at its start included.
- `error` of a `failed` one: `no_speech`; `does_not_match` (fewer than half of the text was heard: probably another
  sentence); `not_available` (given up). **Every failed recording needs a new `reference_id`**, also when the same file is sent
  again: the old one keeps its answer.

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
| `PUT /v1/default-student-limit` | `{minutes}` (1 or more) | same; applies to students with no allowance of their own. Each change is kept in the settings history |
| `PUT /v1/students/{ref}/limit` | `{minutes}` (1 or more) | standing; the student's own monthly allowance, kept across cycles |
| `PUT /v1/students/{ref}/extra-minutes` | `{minutes}` (0 removes) | standing; extra for the current cycle only. Sets the total, so repeating it adds nothing |
| `GET /v1/packs` | | `{version, currency, packs:[{id, minutes, price_minor}]}`: the extra-minute packs Khatwa offers this tenant, with prices in minor units (cents) of `currency` (USD). Empty `packs` until the Control Plane sets them |
| `POST /v1/extra-requests` | `{pack_id, note}` or `{minutes, note}`; optional header `Idempotency-Key` | 201, a `pending` request for more pool minutes. With `pack_id` the minutes and the price come from the tenant's pack (`422` for an unknown pack, or `minutes` that does not match it); the price is stored on the request. Nothing is charged automatically: Khatwa approves and invoices outside this service |
| `GET /v1/extra-requests` | | your requests and their status (`pending`, `approved`, `rejected`) |

**Idempotency-Key** (extra requests): send the same key and the same body again (a double click, a retry after a
timeout) and you get the original request back, not a second one. The same key with a different body is `409`
(`idempotency key reused with a different request`). Keys are per tenant, 1-128 characters.

### Examples of the answers
**Standing.** The student fields are `null` on `GET /v1/quota`. `student_limit_ms` already includes `student_extra_ms`.

<!-- answer: GET /v1/quota 200 -->
```json
{
  "cycle_start": "2027-01-01",
  "tenant_limit_ms": 1200000000,
  "tenant_used_ms": 84000,
  "tenant_remaining_ms": 1199916000,
  "student_limit_ms": null,
  "student_used_ms": null,
  "student_remaining_ms": null,
  "student_extra_ms": null
}
```

<!-- answer: GET /v1/students/{student_ref}/quota 200 -->
```json
{
  "cycle_start": "2027-01-01",
  "tenant_limit_ms": 1200000000,
  "tenant_used_ms": 84000,
  "tenant_remaining_ms": 1199916000,
  "student_limit_ms": 1500000,
  "student_used_ms": 42000,
  "student_remaining_ms": 1458000,
  "student_extra_ms": 300000
}
```

The two `PUT /v1/students/{ref}/...` calls answer with the same object. Many students at once:

<!-- answer: GET /v1/students/quota 200 -->
```json
{
  "cycle_start": "2027-01-01",
  "tenant_limit_ms": 1200000000,
  "tenant_used_ms": 84000,
  "tenant_remaining_ms": 1199916000,
  "results": [
    {
      "student_ref": "u1",
      "student_limit_ms": 1200000,
      "student_used_ms": 42000,
      "student_remaining_ms": 1158000,
      "student_extra_ms": 0
    }
  ]
}
```

**Default allowance** (the same for `GET` and `PUT`):

<!-- answer: GET /v1/default-student-limit 200 -->
```json
{"minutes": 20, "default_student_ms": 1200000}
```

**Packs.** An object, not a list. `price_minor` is in cents: 3000 is 30.00 USD.

<!-- answer: GET /v1/packs 200 -->
```json
{"version": 1, "currency": "USD", "packs": [{"id": "extra-1000", "minutes": 1000, "price_minor": 3000}]}
```

**Extra requests.** You send `minutes`; the answer has **`ms`** (1000 minutes is 60000000). `POST` answers with one request:

<!-- answer: POST /v1/extra-requests 201 -->
```json
{
  "id": "7f1f1a52-5a0c-4f0e-8f0b-0f3f5b1f2c33",
  "tenant_id": "3c1b2f7e-90a5-4d55-a0d6-0a8c9f0f4e21",
  "ms": 60000000,
  "status": "pending",
  "note": "exam month",
  "cycle_start": null,
  "created_at": "2027-01-10T09:30:00Z",
  "decided_at": null,
  "pack_id": "extra-1000",
  "price_minor": 3000,
  "currency": "USD"
}
```

`GET /v1/extra-requests` is a plain list of the same objects. `cycle_start` and `decided_at` are set once Khatwa decides;
`pack_id`, `price_minor` and `currency` are `null` for a request made with `minutes`.

## Control Plane (admin API, header `X-Admin-Key`)
Not for the LMS. The Control Plane manages tenants, prices and approvals; the service stays the source of truth for
quotas and usage.

| Call | Body / query | Answer |
| --- | --- | --- |
| `POST/GET /admin/tenants`, `GET/PATCH /admin/tenants/{id}` | name, status (`active`/`suspended`), `cycle_day` 1-31, `pool_minutes`, `default_student_minutes`, `prosody_enabled` (true/false, default false), `changed_by` | the tenant. `prosody_enabled` is a paid Azure add-on (+$0.30 per audio hour): it applies to `en-US` attempts submitted after the change; other locales are assessed without it at the normal rate. **`changed_by`** (your user reference, max 128) is required with **every** `PATCH`, and to create a tenant with prosody on: 422 without it. Each field that really changes is kept as old value, new value, time and `changed_by`; the database refuses to edit or delete that history |
| `POST/GET /admin/tenants/{id}/keys`, `DELETE .../keys/{key_id}` | `POST` takes `{label}` and an optional header `Idempotency-Key` | API keys; the plain key is shown once, only its hash is stored. A repeat of a `POST` with the same `Idempotency-Key` and label answers `200` with the key's metadata and **never the key value**; the same key with a different label is `409`. So a retried request cannot mint a second key, and a lost response needs a new `Idempotency-Key` (or a revoke and re-create) |
| `GET /admin/tenants/{id}/standing`, `GET /admin/tenants/{id}/usage` | | pool standing; this cycle's attempts (students' only; the sums include teachers' recordings), billed ms, feedback tokens (in / cached / out, all providers; the older `deepseek_*` fields are DeepSeek only), cost, storage |
| `GET /admin/tenants/{id}/packs` | | `{version, currency, packs}` |
| `PUT /admin/tenants/{id}/packs` | `{version, currency, packs:[{id, minutes, price_minor}]}` (max 20, unique ids) | the new list. `version` is the version being replaced (0 for the first write); a stale one is `409` (`stale version: current is N`), so two admins cannot overwrite each other |
| `GET /admin/extra-requests` | `status`, `tenant_id`, `limit` (1-200), `cursor` | oldest first; with `limit` or `cursor` one page and an `X-Next-Cursor` header while more follow |
| `GET /admin/extra-requests/{id}` | | one request, with `decided_by` |
| `POST /admin/extra-requests/{id}/approve` and `/reject` | optional `{decided_by, expected_cycle_start}` | the decided request. Repeating the same decision answers with the unchanged record; the opposite decision on a decided request is `409` (`already approved` / `already rejected`). Approval counts for the tenant's current cycle only (no rollover); `expected_cycle_start` makes it `409` if the cycle moved on |
| `POST /admin/tenants/{id}/grants` | `{minutes, reason, idempotency_key, decided_by?, expected_cycle_start?}` | 201 (200 on a repeat): free minutes added to the current cycle without a request. The same `idempotency_key` with a different body is `409` |
| `GET /admin/reports/usage?from=&to=&tenant_id=` | dates (max 400 days) | one row per tenant and cycle starting in the range (attempts, billed ms, pool, added minutes, tokens, cost), plus totals. Teachers' recordings are in the minutes and costs, not in `attempts` |
| `GET /admin/reports/costs?from=&to=&tz=` | dates, both optional (none = lifetime); `tz` default `Africa/Cairo` | what the attempts cost us, by the day they were charged (both days included, in `tz`). One row per tenant plus totals: `attempts`, `billed_ms`, `speech_micro_usd`, `feedback` (list of `{provider, micro_usd}`), `unsplit_micro_usd`, `cost_micro_usd`. Teachers' recordings are in the minutes and costs, not in `attempts`; `references` (`{count, billed_ms, cost_micro_usd}`) is their part of those sums. **For an average per attempt, take it off first:** `(cost_micro_usd - references.cost_micro_usd) / attempts`. A period can have cost and no attempt. The parts always add up to `cost_micro_usd`; `unsplit_micro_usd` is cost recorded before the split existed |
| `GET /admin/reports/provider-spend?from=&to=&tz=` | dates, both required, both included, at most 62 days; `tz` default `Africa/Cairo` | what we spent at each provider: `{as_of, from, to, tz, currency, total_micro_usd, unsplit_total_micro_usd, providers: [{id, total_micro_usd, uncharged_micro_usd, first_day, days: [{day, micro_usd}], balance}]}`. The three providers `azure_speech`, `anthropic`, `deepseek` are always there; `openai` once its key is set, it is in the feedback order in use or it has spend. The totals are **lifetime** and never go down (the records are append-only), so the spend between two readings is the difference of two totals. `days` lists only days with spend in `[from, to]`; a day starts and ends in `tz`. The provider totals plus `unsplit_total_micro_usd` (cost with no known provider) equal `total_micro_usd`. Amounts are whole micro-USD ($1 = 1,000,000). `uncharged_micro_usd` is the part of the total (also in `days`) that no client was charged for: connection tests, answers we paid for and could not use, and results dropped because another worker finished first or the database refused them. A server that is killed between the paid call and our record leaves no trace here. It is in no client's cost and not in `/admin/reports/costs`. **Expect a small difference from the provider's own balance:** these are our estimates from list prices; DeepSeek is always counted at its peak rate, so its real off-peak spend is half; a call that timed out is not counted, because we cannot know whether it was billed. `balance` is `{amount, currency, read_at}`: the last reading of the provider's own balance, about once an hour. `amount` is a plain decimal string (it can be negative), `currency` is `USD` or `CNY`. An account with both shows one: the one that holds money, dollars first, so `currency` can change between readings; never compare two amounts without it. When a reading fails, the last one stays, so look at `read_at`. Only `deepseek` has it (with a key): Anthropic documents no balance endpoint and Azure is postpaid, so theirs is always null |
| `GET /admin/reports/activity?from=&to=&tz=` | as `provider-spend` | how many students used Speaking: `{as_of, from, to, tz, tenants: [{tenant_id, slug, total, last_30d, days: [{day, students, attempts, billed_ms}]}]}`. `total` (lifetime) and `last_30d` (the 30 days ending with `to`) are `{students, attempts, billed_ms}`. `students` is **distinct** students, so days cannot be added up to a month. Counts only: no student id or name. Charged attempts only, by the day they were charged; teachers' recordings are left out, their minutes too. Every tenant is listed, also with zeros `total` is lifetime: days after `to` are in it. A recording that had to wait counts on the day it was marked and charged, not the day it was sent |
| `GET /admin/providers` | | `{service_state, providers: [{id, configured, key_last4, role, region, model, prosody, price_micro_usd_per_hour, prosody_extra_micro_usd_per_hour, prosody_locales, tier, tier_setting, free_cap_ms, free_guard_ms, free_used_ms, throttled_24h, free_error_code, free_error_at, last_ok_at, last_error_at, last_error_code, throttled_since, waiting, waiting_since}]}` for `azure_speech`, `anthropic`, `deepseek`, and `openai` once its key is set or it is in the feedback order in use (the panel's, else `.env`). Never a key or any part of one: `key_last4` is always null (the field stays for older panels). `prosody` is always null (it is a choice per tenant); the prices are our estimates and, like `prosody_locales`, only on `azure_speech`. `role` is `primary`, `fallback` or `off` (not used by the current settings). **Azure tier:** `tier` is the one in use now (`F0` free, `S0` paid) and `tier_setting` the configured rule (`F0`, `S0`, `auto`); only on `azure_speech`. With a free tier set up, `free_used_ms` is the audio reserved on it this calendar month in **UTC** (Microsoft does not document its own reset), `free_guard_ms` is where we stop (`auto` goes to S0, `F0` makes recordings wait), `free_cap_ms` is Microsoft's allowance, `throttled_24h` counts its 429 answers in the last 24 hours, and `free_error_code` / `free_error_at` say why its last call failed (null again once one works); else they are null. **Warn on `free_error_code`:** with `auto`, a wrong free key sends everything to the paid tier and `last_error_code` stays quiet. The times come from real attempts and from connection tests; an error is kept after a later success, so compare the two times. `last_error_code` is one of `timeout`, `network`, `auth`, `no_credit`, `not_found`, `rate_limited`, `server_error`, `rejected`, `bad_reply`, `refused`, `error`. `throttled_since` is set while the speech provider answers 429: recordings wait (none fails), one call at a time tries again, and it is null once it answers anything else, an error included. `waiting` (only on `azure_speech`) counts the recordings (students' and teachers') whose last try Azure could not take: no free minutes left, a 429 or a refused key; `waiting_since` is when the oldest came in. Watch it with a free tier: `free_used_ms` stays just under the guard while recordings wait. |
| `GET /admin/providers/balances` | | what the providers themselves say: `{providers: [{id, billing, balance, granted, topped_up, reported_costs}]}` for the same providers. `billing` is `prepaid` or `postpaid` (Azure). `balance` is the same object as in `provider-spend`; `granted` (free credit) and `topped_up` are its two parts, only on `deepseek`. `reported_costs` is Anthropic's own cost report, read once a day when the server has an Admin key, else empty: `[{month, amount, currency, data_until, read_at}]` for this UTC month and the last one, in dollars as a decimal string. It covers the **whole Anthropic organization**, not only this service, and can change until about 7 days after the month: use it to check our ledger, not as a balance |
| `GET /admin/settings` | | what the panel can change while the service runs ([RUNTIME_SETTINGS.md](RUNTIME_SETTINGS.md)): `{version, changed_at, changed_by, settings: {name: {value, default, source, problem, owner_only, type, unit, min, max, choices}}}`. `version` 0 = nothing was ever changed; `source` is `panel` or `env`; `problem` is null unless the stored value cannot be used. `openai` is always a choice and its settings are always listed, also before it has a key |
| `PATCH /admin/settings` | `{version, changed_by, changes: {name: value}, check_answer?}` | the same object with the new version; `null` as a value goes back to `.env`. All of `changes` are saved or none. `version` is the one you read: 409 `{code: "stale_version", settings: []}` when someone was faster. 409 `{code: "provider_not_configured", settings: [names]}` = a provider without a key. 409 `model_not_working` = the new model did not answer one smallest real call; with `check_answer: true` it must write one whole feedback instead, and 409 `answer_not_usable` = that broke our rules; 429 `too_many_checks` = 5 new models tried within an hour (same shape). A new model needs all prices of its provider in the same request (422 `required`). 422 `{errors: {name: code}}`: `unknown_setting`, `wrong_type`, `out_of_range`, `too_long`, `not_arabic`, `required`, `not_a_choice`, `repeated`. Sending what is already set changes nothing and makes no version |
| `GET /admin/settings/history?before=&limit=` | | `{changes: [{version, changed_at, changed_by, changes: [{name, before, after}]}]}`, newest first (50, at most 200); `before` = the last version you have; null in `before` or `after` = the `.env` default |
| `POST /admin/providers/{id}/test` | | `{ok, code, checked_at}` after one smallest real call with the same key, model and parameters as real attempts. 409 without a key, 429 within a minute of the last test. Costs a fraction of a cent, charged to no tenant and not in the cost report; it is in `provider-spend`. `code` can also be `waiting`: Azure's free tier has no free place or minutes now, so nothing was asked and no error is recorded. A test that works also makes the service read that provider's balance again within about 5 minutes, even if it was waiting after an error (a repaired key, for example) |

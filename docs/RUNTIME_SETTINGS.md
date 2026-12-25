# Running Khatwa AI from the Control Plane

**A proposal, not built yet** (owner's request, 25 Dec). Everything except secrets becomes a setting the panel changes
while the service runs. `.env` holds the secrets, the server's own facts, and the **defaults** used until someone changes
a setting. Names assume that PRs #28 to #35 and the OpenAI adapter are merged.

## The settings
"Owner" and "ops" are panel roles. The panel enforces them: this service sees one admin caller and stores who it was.

### Service

| Setting | Today | Who | Effect | Accepted values |
| --- | --- | --- | --- | --- |
| `service.state` | does not exist | owner, ops | `paused`: recordings are accepted and wait, nothing is marked or paid (see "Pause") | `on`, `paused` |
| `service.message` | does not exist | owner, ops | the text students see during a pause | 1 to 200 characters, mostly Arabic; required to pause |
| `service.concurrency` | the number of workers, `AISR_WORKERS` (3) | ops | recordings sent to Azure at the same time, over all workers; always 1 on F0 | 1 to 20; above the number of running workers it changes nothing, and the panel says so |
| `recording.max_seconds` | fixed in code: 30 | owner | longer recordings are refused (413) | 5 to 30. Not above 30: that is the most the way we call Azure accepts. The LMS recorder has its own limit and must read this one first |

### Azure

| Setting | Today | Who | Effect | Accepted values |
| --- | --- | --- | --- | --- |
| `azure.tier` | `AISR_AZURE_SPEECH_TIER` (`S0`) | owner | which key is used: `F0` free, `S0` paid, `auto` free first and then paid | refused (409 `provider_not_configured`) when a key it needs is missing |
| `azure.free_guard_minutes` | `AISR_AZURE_FREE_GUARD_MINUTES` (280) | owner | where the free tier stops each month | 1 to 300; more than Microsoft's 300 is refused |
| `azure.price_per_hour` | fixed in code: $1.00 | owner | our cost estimate | above $0, up to $20 |
| `azure.prosody_extra_per_hour` | fixed in code: $0.30 | owner | our cost estimate for prosody | above $0, up to $20 |

The free-minutes counter is a reading, not a setting: `free_used_ms` in `GET /admin/providers`. Nobody can reset it, or
the guard would mean nothing.

### Feedback

| Setting | Today | Who | Effect | Accepted values |
| --- | --- | --- | --- | --- |
| `feedback.chain` | `AISR_FEEDBACK_PROVIDERS` | owner, ops | the order the AI providers are tried in; our template is always last and not in the list | 1 to 3 of `anthropic`, `deepseek`, `openai`, each once; one without a key is refused |
| `feedback.<provider>.model` | `AISR_<PROVIDER>_MODEL` | owner | the model asked | must answer one smallest real call when saved (409 `model_not_working`), and comes **together with its prices** |
| `feedback.<provider>.prices` | `AISR_<PROVIDER>_PRICE_*` | owner | our cost estimate, per million tokens: input, output, cached input, and cache write where the provider has one | each above $0, up to $100 |
| `feedback.max_characters` | fixed in code: 480 | owner | the longest text a student reads | 420 to 480; under 420 one strength and one step to fix no longer fit |
| `feedback.explained_words` | fixed in code: 10 | owner | wrong words that get their own note from the AI; the others get our fixed sentence | 0 to 10 |

**Not offered: the feedback's language.** Every rule, example and check of the voice is written for Egyptian Arabic.
Another language is a second voice with its own prompt, templates and golden set, not a switch.

### Per client
Already in the panel and unchanged: on/off, minutes, students' share, prosody.

## What stays in `.env`

| What | Why |
| --- | --- |
| Azure (F0, S0), Anthropic, Anthropic Admin, DeepSeek and OpenAI keys | secrets. The panel shows `configured` or `missing` and "Test connection", never a value. (`GET /admin/providers` also gives the last 4 characters today: see question 3) |
| `AISR_ADMIN_KEY`, `AISR_KEY_PEPPER`, `POSTGRES_PASSWORD` | secrets; they open the door the panel itself comes through |
| `AISR_AZURE_SPEECH_REGION`, provider addresses | they belong to the key: a wrong one sends the key to the wrong place |
| `AISR_IMAGE`, `AISR_DOMAIN`, `AISR_ADMIN_IPS`, `AISR_WORKERS`, paths, upload size | facts about the server; a running program cannot change them |

Fixed in code on purpose: the number of tries, the waits between them, the leases and the timeouts. They depend on each
other, and a wrong mix loses recordings.

## How a change works
- **When:** a worker reads the settings when it starts to mark a recording, and keeps them, prices included, until that
  recording is done. Waiting recordings use the new ones. The API reads them on each request. No restart, no cache.
- **Ledger:** each row keeps the cost as it was computed, and old rows never change. New: each row also gets the
  **model** and the **settings version**, so the price used can always be found. (Today it stores the provider, not the
  model.)
- **Two people at once:** a change names the version it was based on. If someone was faster: 409 `stale_version`, nothing
  is saved, and the panel shows the new values.
- **An older panel** sends only what it changes, so it cannot erase a setting it does not know.
- **Back to the default:** `null` for a setting removes the change and uses `.env` again. The panel shows for each
  setting whether its value comes from the panel or from `.env`.
- **All or nothing:** several settings in one request are saved together, or none is.
- **History:** append-only: who (the panel's opaque user id), when, the version, and each value before and after. No
  secret can be in it, because no secret is a setting.

## When something is wrong
- **The panel is away or its key is wrong:** nothing changes, the service goes on.
- **The database is away for a moment:** no recording can be marked then anyway (the queue is in it). When it is back,
  the settings are read again.
- **A stored value is not valid** (edited by hand, or a rollback to older code): the process keeps the last good value,
  raises an `OPS_ALERT`, and `GET` names the setting with its problem. Only a process that has just started has no last
  good value; it uses `.env`, with the same alert. For `service.state` it then starts **paused**, so nothing is paid by
  mistake.
- **A key is removed after its provider was chosen:** the provider is skipped, as today, and shown as `missing`.
- **The tier does not fit the key:** Microsoft documents no way to ask a key for its tier. A free key in the paid place
  gets 429 answers: recordings wait, `throttled_since` and `waiting` show it, none is lost.

## Pause
For a wrong price, a provider's outage or a bill that runs away.
- Recordings are **accepted and kept**, so an exam's Speaking question can always be answered. They stay `queued`.
- Their minutes stay held, as for every waiting recording, and are charged only once marked.
- One being marked at that moment finishes.
- The LMS gets `notice: "<message>"` beside `status`. Until it shows it, students see what they see today for a waiting
  recording. **This needs a small LMS change.**
- Nothing expires, fails or becomes 0 because of a pause. When it ends, the oldest are marked first.

## API (for the panel)

| Route | |
| --- | --- |
| `GET /admin/settings` | `{version, changed_at, changed_by, settings: {name: {value, default, source: "panel" or "env", problem}}}`. Version 0 = nothing was ever changed |
| `PATCH /admin/settings` | `{version, changed_by, changes: {name: value or null}}` gives the same object with the new version. 409 `stale_version`, `provider_not_configured`, `model_not_working`; 422 names each setting that is not valid |
| `GET /admin/settings/history?before=&limit=` | `{changes: [{version, changed_at, changed_by, changes: [{name, before, after}]}]}`, newest first |

This replaces the separate `/admin/feedback-chain`: the same rules, with the chain as one setting.

## Questions for the review
1. **The signed panel token.** The admin routes, those of #26 and #27 included, check one shared key (`X-Admin-Key`) and the panel's
   IP address; `changed_by` is what the panel says. There is no signed token in this service. Is that enough for
   settings that cost money, or should the panel sign each change? Signing is a change on both sides, so I would do it
   as its own PR for all admin routes. My advice: launch with today's key.
2. **During a pause, accept or refuse new recordings?** My advice is to accept, as written above. Refusing keeps the
   queue short but breaks an exam that is running.
3. **The last 4 characters of a key.** This document says "configured or missing" only, and `GET /admin/providers`
   still sends them. Remove them? They help to tell two keys apart; they are also part of a secret.
4. **What January needs.** I would build in this order: the chain, models and prices, then the tier and guard, then the
   pause (with the LMS notice), then the rest. The first two need nothing from the LMS.

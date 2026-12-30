# Running Khatwa AI from the Control Plane

Works today, except one thing: `recording.max_seconds` waits until the LMS reads it (lowering it now would refuse a
recording the student has just made). Everything but secrets is a setting the panel changes while the service runs. `.env` holds the secrets, the server's own facts, and the **defaults** used until someone changes
a setting.

## The settings
"Owner" and "ops" are panel roles. The panel enforces them: this service sees one admin caller and stores who it was. It
marks each owner-only setting in its answer (`owner_only`), so the panel needs no list of its own. **The mark is all this
service does: whoever holds the admin key can change every setting, so the panel must refuse everyone but an owner.**
Prices are shown here in dollars; the API sends whole micro-dollars, like the rest of it.

### Service

| Setting | Today | Who | Effect | Accepted values |
| --- | --- | --- | --- | --- |
| `service.state` | `AISR_SERVICE_STATE` (`on`) | owner, ops | `paused`: recordings are accepted and wait, nothing is marked or paid (see "Pause") | `on`, `paused` |
| `service.message` | `AISR_SERVICE_MESSAGE` | owner, ops | the text students see during a pause | 1 to 200 characters, mostly Arabic; required to pause |
| `service.concurrency` | `AISR_SERVICE_CONCURRENCY` (20); never more than the workers, `AISR_WORKERS` (3) | ops | recordings marked at the same time, over all workers; always 1 on F0 | 1 to 20; above the number of running workers it changes nothing |
| `recording.max_seconds` | fixed in code: 30 | owner | longer recordings are refused (413) | 5 to 30. Not above 30: that is the most the way we call Azure accepts. The LMS recorder has its own limit and must read this one first |

### Azure

| Setting | Today | Who | Effect | Accepted values |
| --- | --- | --- | --- | --- |
| `azure.tier` | `AISR_AZURE_SPEECH_TIER` (`S0`) | owner | which key is used: `F0` free, `S0` paid, `auto` free first and then paid | refused (409 `provider_not_configured`) when a key it needs is missing. If the key goes missing later, recordings wait and `OPS_ALERT` says so; none fails |
| `azure.free_guard_minutes` | `AISR_AZURE_FREE_GUARD_MINUTES` (280) | owner | where the free tier stops each month | 1 to 300; more than Microsoft's 300 is refused |
| `azure.price_per_hour` | fixed in code: $1.00 | owner | our cost estimate | above $0, up to $20 |
| `azure.prosody_extra_per_hour` | fixed in code: $0.30 | owner | our cost estimate for prosody | above $0, up to $20 |

The free-minutes counter is a reading, not a setting: `free_used_ms` in `GET /admin/providers`. Nobody can reset it, or
the guard would mean nothing.

### Feedback

| Setting | Today | Who | Effect | Accepted values |
| --- | --- | --- | --- | --- |
| `feedback.chain` | `AISR_FEEDBACK_PROVIDERS` | owner, ops | the order the AI providers are tried in; our template is always last and not in the list | 0 to 3 of `anthropic`, `deepseek`, `openai`, each once; one without a key is refused. An empty list means only our template: scores go on, no AI is paid. It is the way out when every provider is down or too expensive |
| `feedback.<provider>.model` | `AISR_<PROVIDER>_MODEL` | owner | the model asked | must answer one smallest real call when saved (see "Checking a model"), and comes **together with its prices**: a new model without all of that provider's prices in the same request is refused (422 `required`) |
| `feedback.<provider>.price_input`, `.price_output`, `.price_cached_input`, and `.price_cache_write` (Anthropic and OpenAI) | `AISR_<PROVIDER>_PRICE_*` | owner | our cost estimate, in micro-dollars per million tokens | 1 to 100,000,000 ($100) |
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
- **Recordings already accepted:**
  - `recording.max_seconds` is checked only when a recording arrives. A longer one that is already waiting is still marked.
  - A guard set below the minutes already used stops free calls at once. A guard that is raised, or a change to `S0`,
    lets waiting recordings go on at their next try, at most 5 minutes later (15 if Azure itself asked for a longer wait).
  - A second try uses the settings of that moment, which may be another model or provider. Paid calls of the first try
    stay counted at the provider that got them, at the price of that moment.
- **One text per recording:** the result, its feedback and its ledger row are saved together, once. A pause, a changed
  order or a second worker cannot write a second one.
- **Ledger:** each row keeps the cost as it was computed, and old rows never change. New: each row also gets the
  **model** and the **settings version**, so the price used can always be found. Rows from before have neither.
- **Two people at once:** a change names the version it was based on. If someone was faster: 409 `stale_version`, nothing
  is saved, and the panel shows the new values.
- **An older panel** sends only what it changes, so it cannot erase a setting it does not know.
- **Back to the default:** `null` for a setting removes the change and uses `.env` again. The panel shows for each
  setting whether its value comes from the panel or from `.env`.
- **All or nothing:** several settings in one request are saved together, or none is.
- **History:** append-only: who (the panel's opaque user id), when, the version, and each value before and after. No
  secret can be in it, because no secret is a setting.

### Checking a model
Saving a new model sends one smallest real call. It costs a tiny amount, which is counted at the provider as uncharged.
At most 5 such checks an hour per provider; more get 429 `too_many_checks`. The call must work: while the provider is
down no new model can be saved (409 `model_not_working`), and the old one stays. Putting a provider in or out of the
order needs no call.

That call only proves the name, the key and the parameters. With `check_answer: true` in the request, the new model writes one
whole feedback on a made-up reading instead, and its answer must obey the voice rules (409 `answer_not_usable`). It
costs a fraction of a cent. It is one answer: before a model goes live, still run `make voice-check`.

## When something is wrong
- **The database was restored from a backup:** the settings are the older ones too, and nothing in this service can know
  it. The panel keeps the highest version it has seen; when it gets a lower one, it warns the owners and shows the
  difference.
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
- Nothing expires, fails or becomes 0 because of a pause. When it ends, waiting recordings are marked first come, first
  served; those that had been tried before may come a few minutes later.

**What could end a waiting recording, checked in both programs on 25 Dec.** Each line gets a test in the settings PR, or
in the LMS where it is the LMS's part.

| | Today |
| --- | --- |
| This service deletes audio | never; it has no clean-up at all |
| Age of a recording | no limit; waiting does not use up its 5 tries |
| The LMS stops asking | never; it asks about waiting recordings again and again |
| The LMS deletes the audio | only of finished recordings: marked ones at once, failed ones after 7 days |
| Held minutes | **every waiting recording holds minutes, so in a long pause a student or a client can reach the limit, and new recordings are then refused** (429, as always at the limit) |
| The client's month ends | **the minutes belong to the month in which a recording is marked**, not sent; see question 5 |

## API (for the panel)

| Route | |
| --- | --- |
| `GET /admin/settings` | `{version, changed_at, changed_by, settings: {name: {value, default, source: "panel" or "env", problem, owner_only, type, unit, min, max, choices}}}`. Version 0 = nothing was ever changed. With the type and the limits in the answer, the panel can show a setting it does not know yet |
| `PATCH /admin/settings` | `{version, changed_by, changes: {name: value or null}}` gives the same object with the new version. Errors: see below |
| `GET /admin/settings/history?before=&limit=` | `{changes: [{version, changed_at, changed_by, changes: [{name, before, after}]}]}`, newest first. Kept forever; it is the only place with the old and new values |

**Errors of `PATCH`**, always with nothing saved:

| Status | Body | Codes |
| --- | --- | --- |
| 409 | `{code, settings: [names]}` | `stale_version` (no names), `provider_not_configured`, `model_not_working`, `answer_not_usable` |
| 422 | `{errors: {name: code}}` | `unknown_setting`, `wrong_type`, `out_of_range`, `not_a_choice`, `repeated`, `too_long`, `not_arabic`, `required` |
| 429 | `{code, settings: [names]}` | `too_many_checks` |

**Time:** an answer takes at most 15 s, also with a model check. If the panel gives up earlier, the change may still have
been saved: it reads `GET` again and compares the version.

`GET /admin/providers` also gets `service_state`, so the panel does not raise its "recordings wait" alert in a pause.

`openai` is always a choice here, and its model and prices are always listed. `GET /admin/providers` and the balances
show it only once its key is set or it is in the order in use, because an older panel refuses a list with an id it does
not know. The spend report does the same, and also shows it while it has spend.

This replaces the separate `/admin/feedback-chain`: the same rules, with the chain as one setting.

## Questions for the review
1. **The signed panel token.** The admin routes, those of #26 and #27 included, check one shared key (`X-Admin-Key`) and the panel's
   IP address; `changed_by` is what the panel says. There is no signed token in this service. Is that enough for
   settings that cost money, or should the panel sign each change? Signing is a change on both sides, so I would do it
   as its own PR for all admin routes. My advice: launch with today's key.
2. **During a pause, accept or refuse new recordings?** My advice is to accept, as written above. Refusing keeps the
   queue short but breaks an exam that is running.
3. **The last 4 characters of a key.** This document says "configured or missing" only, and `GET /admin/providers`
   still sends them. Remove them? They help to tell two keys apart; they are also part of a secret. My advice: remove
   them. "Test connection" shows whether the key works. (A "configured since" date is not known: `.env` has none.)
4. **What January needs.** I would build in this order: the chain (an empty one allowed), models and prices, then the tier and guard, then the
   pause (with the LMS notice), then the rest. The first two need nothing from the LMS.
5. **A pause over the end of a client's month.** A recording sent on the last day and marked after the renewal uses the
   new month's minutes. My advice: keep it. A closed month's report then never changes, and the amounts are small. The
   other way, charging the month it was sent, is fairer to the student but changes reports that were already read.

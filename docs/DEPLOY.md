# Deploying the AI Speaking Reviewer (dedicated VPS)

This is the background and reference. **The commands to run, in order, are in [GO_LIVE_RUNBOOK.md](GO_LIVE_RUNBOOK.md).** Separate VPS, separate from
the panel host and from client servers.

## Pieces
`api` (uvicorn), `worker` (queue), `db` (Postgres 17), `migrate` (runs Alembic once per start). One image
(`Dockerfile`), stack in `deploy/compose.prod.yml`. Audio lives in the `audio` volume, data in `pgdata`.

## First start
1. Build and publish the image through the release pipeline; pin it by digest in `AISR_IMAGE`.
2. `bash deploy/init-env.sh` creates `deploy/.env` (mode 600) with fresh random secrets; it never touches an existing one. The owner types
   the Azure and Anthropic (and optionally DeepSeek) keys himself. Set an Azure budget alert.
3. `docker compose -f deploy/compose.prod.yml --env-file deploy/.env up -d`.
4. The `proxy` service (Caddy) gets the TLS certificate for `AISR_DOMAIN` by itself once the DNS record points here, caps
   request bodies at 2200 KiB (the API accepts 2 MiB of audio plus form overhead), sets HSTS and request timeouts, and answers `/admin/*` with 403 to every address not listed in `AISR_ADMIN_IPS` (the Control
   Plane). `/healthz` is the liveness probe. The API itself is not published.
   The `/admin` allow-list works on the client address Caddy sees. Docker keeps it for IPv4 (the normal case: use an IPv4
   address in `AISR_ADMIN_IPS` and an IPv4 `A` record). IPv6 traffic through Docker's userland proxy may arrive with a
   Docker-internal address instead; then the Control Plane would be refused (403, the safe way to fail). Either don't publish
   an AAAA record, or turn the userland proxy off (`"userland-proxy": false` in Docker's `daemon.json`; editing that file
   is a root step on the host and restarts Docker, so it is the owner's step, not part of a normal update). Check once after
   the first start: from the Control Plane host `GET /admin/tenants` must answer 401/200, from anywhere else 403.
5. Create the first tenant from the Control Plane (or `POST /admin/tenants` with the admin key), then its API key.

## First real call (smoke test)
After the stack is up and a test tenant has an API key, prove it end to end with ONE short real recording (16 kHz mono
WAV, at most 30 s). The key goes in the environment only; it spends a few seconds of that tenant's quota and a little
provider money:

```
docker compose -f deploy/compose.prod.yml --env-file deploy/.env run --rm -e AISR_SMOKE_API_KEY api \
  python -m speaking_reviewer.smoke --url https://$AISR_DOMAIN --wav /path/in/container/sample.wav \
  --text "Bonjour tout le monde" --locale fr-FR
```

(Mount or copy the WAV into the container first, or run the tool from any machine that has Python and `httpx` and can
reach the API.) It prints the scores, the Arabic evaluation, `billed_seconds`, the locale and how much quota was used, and
exits 0 only when the assessment finished `done`. Repeat once per locale the academy uses. For a whole class at once use
`python -m speaking_reviewer.loadtest` (step 7 of the runbook): it tells you whether to add workers (several are safe, the
queue locks each job).

## Never delete the data
The database (`pgdata`) holds the usage ledger, which is the billing and research record, and the `audio` volume holds the
recordings. **Never** run `docker compose down -v`, `docker volume rm`, or `docker system prune --volumes` on this host.
Nothing in the service deletes usage, results or recordings, and no cleanup or retention job may be added without the
Supervisor's approval. The database itself refuses to edit or delete usage rows and the settings history (a trigger); a future
migration that must rewrite one has to switch that off on purpose, with the same approval. Plain `docker compose down` (no `-v`) and `up -d` are safe.

## Azure region and cost
Region: `AISR_AZURE_SPEECH_REGION=southafricanorth` (South Africa North). Cost is estimated at **$1.00 per audio hour**
(standard real-time speech-to-text; pronunciation assessment is billed the same). The **prosody add-on (+$0.30/h) is
OFF by default** and is a setting per tenant: the Control Plane turns it on with `prosody_enabled` (see API.md), and only
that tenant's en-US attempts then cost **$1.30 per audio hour**. There is no server-wide switch.
Microsoft's pages list South Africa North with real-time transcription and no regional exclusion for pronunciation
assessment, but do not confirm it by name: the first real call (smoke tool) is the proof, for each locale used.

## Azure free tier (F0)
For uploading content and light testing only: 5 free audio hours a month and **one call at a time**, both fixed by
Microsoft. A class that finishes an exam together would wait in one line, so be on S0 before real students start.

| `AISR_AZURE_SPEECH_TIER` | Keys needed | At the guard, or when Azure refuses the free key |
| --- | --- | --- |
| `S0` (default) | `AISR_AZURE_SPEECH_KEY` | not used |
| `F0` | `AISR_AZURE_SPEECH_KEY_FREE` | recordings wait (`queued`), are never failed or scored 0, and are marked after the change to S0 or in the new month |
| `auto` | both | the paid key takes over by itself; the worker logs `azure: now using tier S0` once |

- The panel can change the tier, the guard and our price estimates while the service runs; its choice wins over `.env`
  (`GET /admin/settings` shows both). The keys are only in `.env`, and a new key needs `up -d`.
- The guard is `AISR_AZURE_FREE_GUARD_MINUTES` (280) of `AISR_AZURE_FREE_CAP_MINUTES` (300). Minutes are reserved in the
  database before each call, over all workers, and kept in `azure_free_usage` (append-only).
- Free attempts cost us 0 in the ledger. The client's minutes are counted as always.
- Not documented by Microsoft, so **check with the first real calls**: that pronunciation assessment works on F0, and when
  the free month starts again (we count the UTC calendar month).

## Feedback providers (the Arabic comment on each result)
`AISR_FEEDBACK_PROVIDERS` is the order to try, default `anthropic,deepseek,template`. **The panel can change the order while the service runs; its choice then wins over this line** (`GET /admin/settings` shows both). The first provider that answers
wins; a timeout (8 s) or error falls through to the next, and `template` (fixed Arabic text, free, no network) ends every
chain, so a student always gets a comment. A provider without a key is skipped. A typo in the list stops the service at
startup. Only the provider that answered is charged to the ledger, so an attempt is never billed twice. Claude Haiku 5.5
is `AISR_ANTHROPIC_MODEL=claude-haiku-5-5` ($0.10 / $0.50 per MTok in/out); its prices are settings
(`AISR_ANTHROPIC_PRICE_*_MICRO_USD`) so a price change needs no code. The prompt is the same for every provider and never
carries the transcript. The same call also writes the one-line Arabic note under each wrong word
(`word_errors[].explanation`). An answer that breaks our rules is asked for once more, then the next provider is tried;
paid answers that were not used are counted at the provider and charged to nobody.
OpenAI (`openai`, model `gpt-6-luna`, prices in `AISR_OPENAI_PRICE_*_MICRO_USD`) is a third choice: it needs its key and a
place in the order, here or on the panel, which can also change its model and prices. **Deploy the panel with Control Plane #339 and #342 first:** an older panel shows every provider as unknown once
`openai` is in the answer, which happens as soon as its key is set or it is in the order in use. Without
#342 it also refuses a cost report with `openai` in it and then hides all the AI money.
**Before a new provider or model goes live**, run `make voice-check PROVIDER=...` with its key in the environment and read
the texts it writes: see [KHATWA_VOICE.md](KHATWA_VOICE.md).

**Alert to watch:** `docker compose logs worker | grep OPS_ALERT`. `azure_speech has answered 429 for ... minutes` comes every 30 minutes while Azure takes no more calls: recordings wait and none fails, so check the resource's quota. `CRITICAL OPS_ALERT anthropic feedback request
rejected: HTTP 4xx ...: <Anthropic's message>` means Anthropic refuses every request (bad key, wrong model name, an
unsupported parameter, no credit). Students still get the next provider or the template, but fix it: it repeats on every
attempt. A 5xx or timeout is only a warning. A reply cut at max_tokens logs a warning and counts as an answer that breaks our rules.

## Operating notes
- `OPS_ALERT setting ... cannot be used`: a setting stored by the panel is not valid for this version (after a rollback, or edited by hand).
  The service goes on with the last good value, after a restart with `.env`. Set it again on the panel.
- Startup fails fast: the API and the worker refuse to start when `AISR_ADMIN_KEY` or `AISR_KEY_PEPPER` is empty, or when any
  key holds a `# comment` (Docker Compose reads `KEY=   # text` as the value `# text`). The error names the setting, never a value. `api` and `worker` have container healthchecks (`/healthz`; the worker
  touches a heartbeat file every few seconds), and `docker compose ps` shows `unhealthy` for a stuck one. The worker has a
  60 s stop grace period so a job in hand finishes on `docker compose stop`.
- A provider key problem does not fail students' attempts: jobs wait and retry every 5 minutes (find it with `docker compose logs worker | grep OPS_ALERT`: `CRITICAL OPS_ALERT azure speech auth failed: HTTP 401, region ...`).
  Fix the key in `.env` and restart the worker.
- Scale throughput with `AISR_WORKERS` in `deploy/.env` and `up -d` (SKIP LOCKED keeps workers apart). Don't use `--scale`: the
  next plain `up -d` would undo it.
- `deploy/backup.sh DIRECTORY` dumps the database and copies new recordings; it never deletes an old backup. Step 8 of the
  runbook tests a restore.
- Changing `AISR_KEY_PEPPER` invalidates all tenant API keys. Rotate an API key by creating a new one, switching the LMS,
  then revoking the old one.
- Open decisions (owner and his lawyer): how long students' recordings are kept, how long teachers' recordings are kept (also those
  of a question that was changed or deleted), and the recording-consent text. Until then everything is kept.

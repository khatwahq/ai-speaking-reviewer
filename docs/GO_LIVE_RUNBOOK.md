# Go-live runbook: from an empty server to the first real class

Run the steps in order; each says who does it and what you must see before the next one. Background and reasons are in
[DEPLOY.md](DEPLOY.md). **Owner** = types keys and decides. **Ops** = has SSH to the server.

Rules for the whole run:
- Never put a key in chat, in a ticket or on a command line. Keys are typed into `deploy/.env` or read with `read -rs`.
- Never run `docker compose down -v`, `docker volume rm` or `docker system prune --volumes` here: they delete the ledger.
- Stop at the first result that differs from "you must see".

## 0. Before you start (owner)
- [ ] Azure Speech resource, tier **S0**, region **South Africa North**, with a monthly budget alert.
- [ ] Anthropic API key (DeepSeek and OpenAI keys optional). Before an OpenAI key is typed in: the panel with Control
      Plane #339 and #342 are deployed, and `make voice-check PROVIDER=openai` passed and its texts were read by an Egyptian.
- [ ] VPS: Ubuntu 24.04, 2 vCPU, 4 GB RAM, 100 GB disk. DNS `A` record for the AI domain to its IPv4, no `AAAA`, "DNS only".
- [ ] The Control Plane on its server already sends `changed_by` with every tenant edit. **Always deploy the panel first, then this
      service**; the other way round, the panel's edits of minutes, cycle day and status get a 422.
- [ ] Decision: whether the image package stays private (recommended).

## 1. The image to run
**For the first start: `v1.0.2`, already published;** its line is in part 3 of [DEPLOY_1JAN.md](DEPLOY_1JAN.md). For a later version the
owner tags a commit that is on `main` with green CI. The *Release image* workflow then prints
`Image to run: ghcr.io/khatwahq/ai-speaking-reviewer@sha256:...` in its summary. **Copy that line.** Never tag a version twice.

## 2. Files on the server (ops)
Docker with Compose is installed, the firewall allows 80, 443 and SSH only. As the unprivileged user, in `~/ai`, copy the
repository's `deploy/` directory and nothing else. If the package is private, log in with a token that can only read
packages: `docker login ghcr.io -u <user>` (paste the token at `Password:`; nothing shows on the screen).

```
cd ~/ai && bash deploy/init-env.sh
nano deploy/.env      # AISR_IMAGE, AISR_DOMAIN, AISR_ADMIN_IPS (the Control Plane's IPv4)
```
Then the **owner** types the Azure and Anthropic keys into the same file himself.
You must see: `stat -c %a deploy/.env` prints `600`. Keep an offline copy of `AISR_ADMIN_KEY` and `AISR_KEY_PEPPER` in
the password manager: losing the pepper invalidates every client's key.

For the rest of this page:
```
alias aic='docker compose -f ~/ai/deploy/compose.prod.yml --env-file ~/ai/deploy/.env'
```

## 3. Start (ops)
```
aic config --quiet && aic pull && aic up -d && sleep 40 && aic ps -a
```
You must see: `api`, `db` and the three `worker` containers `healthy`, `proxy` running, `migrate` exited (0). Otherwise `aic logs api worker`.

## 4. Check the door (ops)
```
curl -s https://AI_DOMAIN/healthz                                   # {"status":"ok"}, no certificate warning
curl -s -o /dev/null -w '%{http_code}\n' https://AI_DOMAIN/admin/tenants    # from anywhere: 403
curl -s -o /dev/null -w '%{http_code}\n' https://AI_DOMAIN/admin/tenants    # from the Control Plane host: 401
```
403 from the Control Plane host means its address is not in `AISR_ADMIN_IPS`. **401 from anywhere else means the allow-list
is not working: stop.**

## 5. Test tenant and provider keys (ops, on the Control Plane host)
Use the panel if its AI screen is live, otherwise:
```
AI=https://AI_DOMAIN; read -rs ADMIN; export ADMIN      # paste AISR_ADMIN_KEY, Enter
api() { printf 'header = "X-Admin-Key: %s"\n' "$ADMIN" | curl -sS -K - -H 'Content-Type: application/json' "$@"; }
api $AI/admin/providers
api -X POST $AI/admin/providers/azure_speech/test
api -X POST $AI/admin/providers/anthropic/test
api $AI/admin/tenants -d '{"slug":"internal-test","name":"Internal test","pool_minutes":120}'       # note the "id"
api $AI/admin/tenants/TENANT_ID/keys -d '{"label":"go-live test"}'                                   # shown ONCE
```
You must see: both tests `{"ok":true,...}`. They are the first real provider calls and cost a fraction of a cent.
`auth` = wrong key; `not_found` = wrong region or model; `no_credit` = top up; `rejected` = call the AI session.
Always test with this tenant, never with a client's: usage stays in the ledger for good.

## 6. One real recording per language (ops)
Put 16 kHz mono WAV files (at most 30 s, a person reading a known text) in `~/ai/samples`, readable by everyone.
To convert a phone recording: `ffmpeg -i in.m4a -ac 1 -ar 16000 -c:a pcm_s16le out.wav`.
```
read -rs AISR_SMOKE_API_KEY; export AISR_SMOKE_API_KEY      # paste the TEST tenant's key, Enter
tool() { aic run --rm --no-deps -T -v ~/ai/samples:/samples:ro -e AISR_SMOKE_API_KEY api python -m "$@"; }
tool speaking_reviewer.smoke --url https://AI_DOMAIN --wav /samples/en.wav --text "THE TEXT" --locale en-US
```
You must see: `"ok": true`, believable scores, Arabic text, `billed_seconds` close to the length of the speech. Repeat for each
locale the academy uses, and let a teacher read each Arabic result.

## 7. A whole class at once (ops)
```
tool speaking_reviewer.loadtest --url https://AI_DOMAIN --wav /samples/en.wav --text "THE TEXT" --students 30
```
It prints the highest likely cost and stops. Add `--yes` to run it (30 clips of 20 s: about 10 quota minutes and $0.25).
You must see: `"ok": true`. If `wait_seconds` is too long, raise `AISR_WORKERS` in `deploy/.env`, run `aic up -d` and repeat.
If `problems` shows `HTTP 429` the test tenant is out of minutes; if attempts end `failed`, read `aic logs worker`.

Measured on 24 Dec in a rehearsal of this stack on a developer machine, 30 students within 60 s, with **simulated** providers
that take 6 s per attempt (3 s scoring + 3 s feedback). The real providers' speed is not known yet; this test measures it.

| Workers | Half of the students waited under | 95% under | Longest |
|---|---|---|---|
| 1 | 65 s | 122 s | 126 s |
| 2 | 23 s | 37 s | 37 s |
| **3** (the default) | 8 s | 10 s | 10 s |

## 8. Backup and restore (ops)
```
sudo install -d -o "$USER" -m 700 /var/backups/aisr
bash ~/ai/deploy/backup.sh /var/backups/aisr
```
You must see: `backup ok: ...`. Now prove it restores, into a throwaway database that touches nothing:
```
docker run -d --rm --name aisr-restore -e POSTGRES_PASSWORD=x "$(aic config --images db | grep postgres)"
sleep 10
f=$(ls -t /var/backups/aisr/db/*.dump | head -1)
docker exec aisr-restore psql -qU postgres -c 'CREATE ROLE aisr'
docker exec -i aisr-restore pg_restore -U postgres -d postgres --exit-on-error < "$f"
q='SELECT count(*), coalesce(sum(cost_micro_usd),0) FROM usage_ledger'
docker exec aisr-restore psql -tAU postgres -c "$q"; aic exec -T db psql -tAU aisr -c "$q"
docker stop aisr-restore
```
You must see: the same two numbers twice (if students are active, the live count may already be higher). Then schedule it every night (`crontab -e`):
`30 2 * * * bash $HOME/ai/deploy/backup.sh /var/backups/aisr >> $HOME/ai/backup.log 2>&1`
The script never deletes old backups. The copy is on the same server, so it does not survive losing the server.

If you ever restore an **older** database for real, the lifetime spend goes back too: do «طابق الرصيد» again for every
provider on the panel.

## 9. Survive a restart, and tell a human (ops)
- `sudo reboot`; after two minutes `aic ps` must show everything healthy again, with the same number of workers.
- Uptime check on `https://AI_DOMAIN/healthz`; disk alarm at 80%; and a check that sends `aic logs --since 10m worker | grep OPS_ALERT`
  to a person. Without that last one nobody learns that a provider key was refused.

## 10. Hand over (ops, then the owner)
1. Suspend the test tenant: `api -X PATCH $AI/admin/tenants/TENANT_ID -d '{"status":"suspended","changed_by":"YOUR NAME"}'`. Do not try to delete it.
2. Create the client's tenant from the panel: cycle day = activation day, 20,000 minutes, 20 minutes per student. Its key goes
   into the LMS server's settings, never by e-mail.
3. One attempt through the LMS by a test student, seen by staff.
4. **Owner:** go or no-go.

## Move from Azure's free tier (F0) to S0 (owner, before real students start)
1. Create a **second** Speech resource, tier **S0**, in the same region, with a budget alert. Do not upgrade the F0 one:
   Microsoft says that can take several hours to apply.
2. The owner types its key into `AISR_AZURE_SPEECH_KEY` and sets `AISR_AZURE_SPEECH_TIER=S0` (or `auto` to use the free
   minutes first).
3. `aic up -d` restarts the service with the new settings.
4. On the panel, test the Azure connection and check that the tier in use is right. Recordings that were waiting are
   marked within about 5 minutes.

With only the free key, the setting must be `F0`: `auto` needs both keys and the workers refuse to start without them.
With `F0` alone, recordings are still accepted after the free minutes run out, and they may wait until the next month.

## Update or roll back
**Once, before the version that brings migrations `0015` and `0016`:** count impossible costs. One such row stops the
update (cleanly), so if the number is not 0, send it to the AI session first:
```
q='SELECT count(*) FROM usage_ledger WHERE LEAST(cost_micro_usd, speech_cost_micro_usd, feedback_cost_micro_usd,
deepseek_tokens_cached, deepseek_tokens_uncached, deepseek_tokens_out,
feedback_tokens_in, feedback_tokens_cached, feedback_tokens_out) < 0'
aic exec -T db psql -tAU aisr -c "$q"
```

Take a backup (step 8), put the new digest in `AISR_IMAGE`, then `aic pull && aic up -d`. Attempts wait in the queue
meanwhile. To go back, put the old digest in and repeat. **If the new version changed the database** (new files in
`alembic/versions`), a plain `aic up -d` does not start the old one: its migrate step stops at a database it does not know. Then use
`aic pull && aic up -d --no-deps api worker`, but ask the AI session first whether the old version works with it.
From `v1.2.0` back to `v1.0.1` it does (rehearsed on 30 Dec); `v1.0.2` has the same database as `v1.0.1`.

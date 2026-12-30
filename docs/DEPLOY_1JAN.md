# 1 January: bring the AI service up on a new server

For the owner. Do the parts in order; each ends with what you must see. **Stop at the first result that differs** and send
it to the Supervisor (never a key). Parts 1 to 6 touch no student and can be done days early. Part 7 is the launch.

This page is for the first start. Reasons and later work (updates, restore test, load test) are in
[GO_LIVE_RUNBOOK.md](GO_LIVE_RUNBOOK.md) and [DEPLOY.md](DEPLOY.md).

**Rules**
- A key is only ever typed into a file on a server with `nano`, or at a hidden prompt. Never in chat, e-mail or a ticket.
- Never run `docker compose down -v`, `docker volume rm` or `docker system prune --volumes`: they delete the usage ledger.

**Replace these words everywhere**

| Word | Meaning |
| --- | --- |
| `SERVER_IP` | the new server's IPv4 address |
| `AI_DOMAIN` | the service's name, `ai.<your domain>` |
| `CLIENT` | the client's folder name on his own server |

Where a command runs: **[Mac]**, **[AI root]** or **[AI user]** (the new server), **[Panel]** or **[Client]** (those servers, in a root shell).

## 0. Must be true first
Tick all of A before part 3, and all of B before part 7.

**A. For the AI service**
- [ ] The panel in production is at Control Plane #283 or later. An older one gets an error on every edit of a client's minutes.
- [ ] You decided to publish the first version (part 3).

**B. For the client's students**
- [ ] Client platform release **v1.4.0 or later** is on his server: v1.3.1 has no Speaking code at all.
- [ ] The panel in production has Control Plane #344. Before it, the panel refuses `ai_speaking` for every client ("Not
      released yet").
- [ ] Both new designs (student and staff) are on for this client; Speaking needs their screens.
- [ ] The consent text for recordings is decided (some students are minors).
- [ ] **You decided about F0.** It gives about 280 minutes a month **for all clients together** and marks one recording
      at a time. When they are used up, recordings wait until the next month or until you move to S0; none is lost or
      scored 0. That is enough for testing, not for a class. Have an S0 key ready before real exams.

## 1. Buy and create (browser)

| What | Choose |
| --- | --- |
| Server | a new VPS only for this: Ubuntu 24.04, **2 vCPU, 4 GB RAM, 100 GB disk**, x86 (not ARM), with a public IPv4. Put your SSH public key on it when ordering |
| Azure | a **Speech** resource, tier **F0**, region **South Africa North**. Keep its "Keys and Endpoint" page open |
| Anthropic | an API key in the company's Console, with credit |
| DeepSeek | optional: a key and a small balance |
| DNS | an **A record** `ai` with `SERVER_IP`. No AAAA record. In Cloudflare: "DNS only" (grey cloud) |

**[Mac]** a few minutes later:
```sh
dig +short A AI_DOMAIN
dig +short AAAA AI_DOMAIN
```
You must see: `SERVER_IP`, and nothing from the second command.

## 2. Prepare the server
**[Mac]**
```sh
ssh root@SERVER_IP
```
**[AI root]** updates and Docker:
```sh
apt-get update && apt-get -y upgrade
apt-get install -y ca-certificates curl ufw
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" > /etc/apt/sources.list.d/docker.list
apt-get update
apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
docker compose version
uname -m
```
You must see: `Docker Compose version v2.24` or higher (v5 is fine), and `x86_64`.

**[AI root]** the firewall, a user without root for the service, and the backup folder:
```sh
ufw default deny incoming && ufw default allow outgoing
ufw allow 22/tcp && ufw allow 80/tcp && ufw allow 443/tcp
ufw --force enable
adduser --disabled-password --gecos "" ai
usermod -aG docker ai
install -d -o ai -g ai -m 700 /home/ai/.ssh /home/ai/ai /var/backups/aisr
install -o ai -g ai -m 600 /root/.ssh/authorized_keys /home/ai/.ssh/authorized_keys
ufw status
```
You must see: `Status: active` with 22, 80 and 443. If your SSH port is not 22, allow yours first.

**[Mac]** in a **second** window, keep the first one open:
```sh
ssh ai@SERVER_IP 'docker ps'
```
You must see: one line starting with `CONTAINER ID`, and no password question. Only then, **[AI root]**, switch passwords off:
```sh
printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin prohibit-password\n' > /etc/ssh/sshd_config.d/00-keys-only.conf
sshd -t && systemctl reload ssh
sshd -T | grep -E '^(passwordauthentication|permitrootlogin) '
```
You must see: `passwordauthentication no` and `permitrootlogin without-password`. Test the second window's command once more before you
close the first. If it fails: `rm /etc/ssh/sshd_config.d/00-keys-only.conf && systemctl reload ssh`.

## 3. Publish the first version
**[Mac]** in a clone of this repository:
```sh
git switch main && git pull --ff-only
git log -1 --format='%H %s'
```
You must see: the commit the Supervisor gave you, with green CI. Then:
```sh
git tag -a v1.0.0 -m v1.0.0 && git push origin v1.0.0
sleep 15
gh run watch "$(gh run list -R khatwahq/ai-speaking-reviewer --workflow release.yml --limit 1 --json databaseId --jq '.[0].databaseId')" -R khatwahq/ai-speaking-reviewer
```
You must see: a green run. Open it on GitHub and copy the line **Image to run**: `ghcr.io/khatwahq/ai-speaking-reviewer@sha256:...`
This workflow has never run before. If it fails, stop and send its link; do not tag again.

## 4. Install the files and type the keys
**[Mac]**
```sh
ssh ai@SERVER_IP
```
**[AI user]**
```sh
cd ~/ai
curl -fsSL https://github.com/khatwahq/ai-speaking-reviewer/archive/refs/tags/v1.0.0.tar.gz | tar -xz --strip-components=1 --wildcards '*/deploy/*'
bash deploy/init-env.sh
nano deploy/.env
```
You must see: `deploy/.env created.` In `nano`, fill in only these names (Ctrl-O, Enter saves; Ctrl-X leaves). Write
nothing else on a line, no spaces and no comments.

| Name | What to type |
| --- | --- |
| `AISR_IMAGE` | the "Image to run" from part 3, with `@sha256:...` |
| `AISR_DOMAIN` | `AI_DOMAIN`, without `https://` |
| `AISR_ADMIN_IPS` | the panel server's public IPv4. **[Panel]** `curl -4 -s https://api.ipify.org; echo` prints it |
| `AISR_AZURE_SPEECH_TIER` | `F0` (it says `S0`: change it) |
| `AISR_AZURE_SPEECH_KEY_FREE` | the F0 resource's KEY 1. **Not** in `AISR_AZURE_SPEECH_KEY`, which is for S0 and stays empty |
| `AISR_AZURE_SPEECH_REGION` | `southafricanorth` (already there; it must be the resource's region) |
| `AISR_ANTHROPIC_API_KEY` | the Anthropic key |
| `AISR_DEEPSEEK_API_KEY` | optional; may stay empty |

Leave `POSTGRES_PASSWORD`, `AISR_ADMIN_KEY` and `AISR_KEY_PEPPER` as they are: the script made them on the server.

**[AI user]** check the names, without showing any value:
```sh
stat -c %a deploy/.env
awk -F= '/^[A-Z]/ {print ($2 == "" ? "EMPTY" : "set  "), $1}' deploy/.env
```
You must see: `600`, and `EMPTY` only for `AISR_AZURE_SPEECH_KEY`, `AISR_ANTHROPIC_ADMIN_KEY` and, if you skip it,
`AISR_DEEPSEEK_API_KEY`.

**[AI user]** save two values in your password manager now; nobody may be watching the screen:
```sh
grep -E '^AISR_(ADMIN_KEY|KEY_PEPPER)=' deploy/.env
clear
```
The first connects the panel (part 6). Losing the second makes every client's key useless.

## 5. Start and check
**[AI user]**
```sh
echo "alias aic='docker compose -f ~/ai/deploy/compose.prod.yml --env-file ~/ai/deploy/.env'" >> ~/.bashrc
source ~/.bashrc
aic config --quiet && aic pull
```
You must see: no error. If `pull` answers `denied` or `unauthorized`, the image is private: make a GitHub token that can only
**read packages**, run `docker login ghcr.io -u YOUR_GITHUB_NAME --password-stdin`, paste the token, press Enter and Ctrl-D, and pull again.
```sh
aic up -d && sleep 60 && aic ps -a
```
You must see: `db`, `api` and three `worker` lines `healthy`, `proxy` `Up`, `migrate` `Exited (0)`. If not:
`aic logs --tail 50 migrate api worker`. The error names the setting, never its value.

**[Mac]** the door, from outside:
```sh
curl -s https://AI_DOMAIN/healthz; echo
curl -s -o /dev/null -w '%{http_code}\n' https://AI_DOMAIN/admin/tenants
```
You must see: `{"status":"ok"}`, then **`403`**. If the second is `401`, everyone can reach the admin door: run `aic stop proxy` and
stop. If the first fails on the certificate, check DNS (part 1) and `aic logs --tail 50 proxy`.

**[Panel]** the same door, from the panel's server:
```sh
curl -4 -s -o /dev/null -w '%{http_code}\n' https://AI_DOMAIN/admin/tenants
```
You must see: **`401`**. `403` means `AISR_ADMIN_IPS` is not this server's address: correct it in `deploy/.env`, then **[AI user]** `aic up -d`.

**[AI user]** the nightly backup:
```sh
bash ~/ai/deploy/backup.sh /var/backups/aisr
( crontab -l 2>/dev/null; echo '30 2 * * * bash $HOME/ai/deploy/backup.sh /var/backups/aisr >> $HOME/ai/backup.log 2>&1' ) | crontab -
crontab -l
```
You must see: `backup ok: ...`, then the line once. These copies are on the same server and do not survive losing it. Before
real students, do the restore test in step 8 of the runbook.

**[AI root]** once, prove that it survives a restart: `reboot`, wait two minutes, then **[AI user]** `aic ps`. You must
see everything healthy again.

## 6. Connect the panel
**[Panel]**
```sh
cd /opt/control-plane
C="docker compose -f deploy/compose.prod.yml"
if grep -q '^PANEL_MODE=proxy$' deploy/.env; then C="$C -f deploy/compose.proxy.yml"; fi
echo "$C"
$C ps --format 'table {{.Service}}\t{{.Status}}'
```
You must see: the running panel. **An empty table means the wrong stack: stop here.** Then `nano deploy/.env` and set:

| Name | What to type |
| --- | --- |
| `AI_REVIEWER_BASE_URL` | `https://AI_DOMAIN`, nothing after it |
| `AI_REVIEWER_ADMIN_KEY` | the `AISR_ADMIN_KEY` from your password manager |

```sh
deploy/scripts/check-env.sh && $C up -d --no-deps backend
sleep 40; $C ps backend
```
You must see: `OK: ... is complete.` and `backend` healthy. The panel is away for a few seconds.

Then in the panel, on the AI screens (the clicks are in the panel's own guide, `docs/KHATWA_AI_FIRST_CLIENT.md`):
1. **Test connection** for Azure and for Anthropic. Both must be OK. **These are the first real calls ever made.** `auth`: wrong key;
   `not_found`: wrong region or model; `no_credit`: top up; anything else: send the code to the Supervisor.
2. Create an **internal test client** with 60 minutes and issue its key.
3. The hourly usage history: step 16b of the panel's `deploy/RUNBOOK.md`. On a shared server its commands also need the second
   `-f` file, as above. What is not read before a client's month ends is lost.

### The first real recording: one command
No real call was ever made before this. The test makes the same calls as a student's recording, step by step, and says what
to do when one fails. It charges no client and costs under a cent. It never shows a key.

**[Mac]** makes the recording itself and copies it. The text must be exactly what is said:
```sh
say -o en.wav --data-format=LEI16@16000 "She sells fresh bread every morning."
ssh ai@SERVER_IP 'mkdir -p ~/ai/samples && chmod 755 ~/ai/samples'
scp en.wav ai@SERVER_IP:ai/samples/en.wav
```
**[AI user]** once, get the test; then the one command:
```sh
curl -fsSL https://raw.githubusercontent.com/khatwahq/ai-speaking-reviewer/main/deploy/first_recording.py -o ~/ai/deploy/first_recording.py
chmod 644 ~/ai/samples/en.wav ~/ai/deploy/first_recording.py
```
```sh
aic run --rm --no-deps -T -v ~/ai/samples:/samples:ro -v ~/ai/deploy/first_recording.py:/first.py:ro api python /first.py /samples/en.wav "She sells fresh bread every morning." | tee ~/ai/first-recording.txt
```
You must see (the numbers and the Arabic will differ):
```
1. Settings: ok (tier F0, region southafricanorth, model claude-haiku-5-5)
2. Recording: ok (16000 Hz, 1 channel, 1.7 s of speech)
3. Azure key and region: ok (Azure knows the key in this region)
4. Azure scores the recording: ok (1.2 s)
   heard: She sells fresh bread every morning.
   accuracy 93, fluency 96, completeness 100
5. Claude writes the feedback: ok (2.1 s)
   (the Arabic text a student would read)

ALL OK
```
Below that stands Azure's raw answer. **Send the whole file `~/ai/first-recording.txt` to the AI session, also when all is
ok:** it shows for the first time what Azure really answers. There is no key in it.

**When a line says FAILED,** do what it says and run the same command again:

| Step | It says | Meaning | Fix |
| --- | --- | --- | --- |
| 1 | empty, or a space or quotation mark | a name in `deploy/.env` is not typed right | `nano ~/ai/deploy/.env`, then `aic up -d` |
| 2 | Make it again | not 16 kHz mono WAV | the `say` line above, or `ffmpeg` below |
| 3 | good key, but of region ... | the Speech resource is in another region | `AISR_AZURE_SPEECH_REGION` as it says, then `aic up -d` |
| 3 | Azure does not know the key | wrong or cut key | copy KEY 1 again |
| 4 | **this tier does not allow it** | F0 has no pronunciation scoring | the S0 key: part 9. Have it ready before you start |
| 4 | quota used up, or no more calls | F0's limit | wait a minute, then the S0 key |
| 4 | needs a fix by us (HTTP 400, or not as we expect) | our request or our reading of the answer is wrong | send the file. This needs new code: about an hour |
| 4 | no answer, or HTTP 404 | too slow, or another address | "Fixes without new code" |
| 5 | wrong key, no credit | the Anthropic account | new key, or top up in the Console |
| 5 | refuses the request, model ... | the model's name | `AISR_ANTHROPIC_MODEL` from the list it prints, then `aic up -d` |
| 5 | took too long | Claude is slow today | run it again, then "Fixes without new code" |

A failure in step 5 does not stop the launch: students get scores and our fixed text. A failure in steps 1 to 4 does.

**Fixes without new code.** In `deploy/.env`, then `aic up -d`:

| Name | When | Value | From version |
| --- | --- | --- | --- |
| `AISR_ANTHROPIC_MODEL` | Anthropic does not know the model | a name step 5 lists. If its price differs, tell the AI session | `v1.0.1` |
| `AISR_FEEDBACK_PROVIDERS` | Claude does not work at all | `template` (our text only) or `deepseek,template` with its key | `v1.0.1` |
| `AISR_AZURE_TIMEOUT_SECONDS` | Azure answers after more than 30 s | up to `60` | `v1.0.2` |
| `AISR_FEEDBACK_TIMEOUT_SECONDS` | Claude answers after more than 8 s | up to `20` | `v1.0.2` |
| `AISR_AZURE_SPEECH_ENDPOINT` | HTTP 404 in step 4 | the whole address, given by the AI session; Microsoft's only | `v1.0.2` |

**Then a real voice, through the front door.** On a phone, read one English sentence aloud for 5 to 20 seconds. **[Mac]**
(`brew install ffmpeg` once), then copy it as above:
```sh
ffmpeg -y -i RECORDING.m4a -ac 1 -ar 16000 -c:a pcm_s16le en.wav
```
**[AI user]** paste the **test client's** key at the hidden prompt, then Enter:
```sh
chmod 644 ~/ai/samples/en.wav
read -rs AISR_SMOKE_API_KEY; export AISR_SMOKE_API_KEY
aic run --rm --no-deps -T -v ~/ai/samples:/samples:ro -e AISR_SMOKE_API_KEY api python -m speaking_reviewer.smoke --url https://AI_DOMAIN --wav /samples/en.wav --text "THE SENTENCE YOU READ" --locale en-US
unset AISR_SMOKE_API_KEY
```
You must see: `"ok": true`, believable scores and an Arabic text that a teacher finds right. `tenant_quota_exceeded`: the test
client has no minutes. `invalid api key` or 401: paste the key again. `timeout: the worker did not finish`: `aic logs --tail 50 worker`.
Suspend the test client in the panel afterwards.

## 7. Connect the client's platform
Only when all of part 0 B is true. Do it when no exam is running: his site is away for up to a minute.

1. In the panel, set the client up: minutes, minutes per student, the day his month starts. **Issue his key.** It is shown once.
2. **[Client]** `nano /opt/edtech/CLIENT/backend/.env.prod`, and set (add the lines if they are not there):

   | Name | What to type |
   | --- | --- |
   | `AISR_URL` | `https://AI_DOMAIN` |
   | `AISR_API_KEY` | the key from step 1 |

3. **[Client]** use the new settings:
   ```sh
   cd /opt/edtech/CLIENT
   export PLATFORM_VERSION=$(cat .deploy/current_version); echo "$PLATFORM_VERSION"
   D="docker compose -f docker-compose.prod.yml"
   $D up -d --no-deps --no-build --pull never django worker
   sleep 60; $D ps --format 'table {{.Service}}\t{{.Status}}'
   $D exec -T django python manage.py shell -c 'from speaking.client import get_client; q = get_client().quota(); print("CONNECTED, minutes left:", q["tenant_remaining_ms"] // 60000)'
   ```
   You must see: a version newer than v1.3.1, `django` and `worker` healthy, and `CONNECTED, minutes left:` with the client's minutes.
4. **[Client]** the job that fetches results and sends again what could not be sent. **Without it, a recording made while
   the AI service was away stays "under review" until someone happens to open it.**
   ```sh
   cat > /etc/cron.d/lms-speaking <<'EOF'
   */2 * * * * root cd /opt/edtech/CLIENT && PLATFORM_VERSION=$(cat .deploy/current_version) flock -n /run/lms-speaking.lock docker compose -f docker-compose.prod.yml exec -T django python manage.py sync_speaking >> /var/log/lms-speaking.log 2>&1
   EOF
   chmod 644 /etc/cron.d/lms-speaking
   sleep 130; tail -2 /var/log/lms-speaking.log
   ```
   You must see: `ai_speaking is off: nothing to do.` until step 5, and `checked ..., updated ..., re-sent ...` after it.
5. In the panel, turn **`ai_speaking`** on for the client. A teacher sees the Speaking question type within a minute or two.
6. A test student records one answer in a hidden test exam, and a teacher opens the result. **Then** decide: go or no-go.

## 8. The first days
**[AI user]**, morning and evening:
```sh
aic ps
aic logs --since 24h worker | grep OPS_ALERT
df -h /
```
You must see: all healthy, **no** `OPS_ALERT`, the disk under 80%. Nobody is told automatically yet: this check is the alarm.
Also set an uptime check on `https://AI_DOMAIN/healthz`. In the panel, look at the free minutes and at recordings that wait.

| `OPS_ALERT` says | Do |
| --- | --- |
| `azure speech auth failed` | the key or region is wrong. Correct `deploy/.env`, then `aic up -d`. Waiting recordings go on by themselves |
| `azure_speech has answered 429` | Azure takes no more calls: the F0 limit. Wait, or move to S0 (part 9) |
| `anthropic feedback request rejected` | key or credit. Students still get DeepSeek's text or our fixed one |

## 9. From F0 to S0
Create a **second** Speech resource, tier **S0**, same region, with a monthly budget alert in Azure. **[AI user]** `nano ~/ai/deploy/.env`:
its key into `AISR_AZURE_SPEECH_KEY`, and `AISR_AZURE_SPEECH_TIER` to `S0` (or `auto`: free minutes first, then paid). Then:
```sh
aic up -d
```
Test the connection in the panel. Waiting recordings are marked within about 5 minutes. From here on every minute costs money.

## 10. Going back
Take the first line that is enough. None of them deletes a recording or a mark. A recording is refused only when the
student's or the client's minutes are used up.

| Problem | Do | What students see |
| --- | --- | --- |
| Wrong scores, or a bill that runs away | **[AI user]** `aic stop worker`. Go on with `aic up -d` | recordings are accepted and wait "under review". Each holds some of the student's minutes, so a long stop can use them up |
| The AI server is broken | nothing at once: the client's platform keeps recordings and sends them again every 2 minutes. Repair, then `aic up -d` | "under review" |
| Speaking must disappear | turn `ai_speaking` off in the panel. Not during an exam | no Speaking questions; everything else works. Waiting results are not fetched until it is on again |
| A new version is bad | **[AI user]** put the previous `@sha256:...` into `AISR_IMAGE`, then `aic pull && aic up -d`. **Ask first** if the new version changed the database. The first version has nothing before it: use a line above | a short wait |
| The panel misbehaves after part 6 | **[Panel]** empty both `AI_REVIEWER_...` values and run part 6's last command again. Students are not affected | nothing |
| A key was seen by someone | make a new one at the provider, type it in, `aic up -d`, then delete the old one. A client's key: issue a new one in the panel, repeat part 7 steps 2 and 3, then revoke the old one | nothing |

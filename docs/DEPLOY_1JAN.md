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
- [ ] Pull requests #28 to #34 of this repository are merged. **Without #31 the free Azure tier (F0) does not exist.**
- [ ] The panel in production is at Control Plane #283 or later. An older one gets an error on every edit of a client's minutes.
- [ ] You decided to publish the first version (part 3).

**B. For the client's students**
- [ ] A client platform release **newer than v1.3.1** is on his server: v1.3.1 has no Speaking code at all.
- [ ] The panel can turn `ai_speaking` on. **Today it refuses for every client** ("Not released yet"), and this needs a
      change in the client platform and in the panel.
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
You must see: `600`, and `EMPTY` only for `AISR_AZURE_SPEECH_KEY`, `AISR_ANTHROPIC_ADMIN_KEY` and, if you skip it, `AISR_DEEPSEEK_API_KEY`.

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

**One real recording.** On a phone, read one English sentence aloud for 5 to 20 seconds. **[Mac]** (`brew install ffmpeg` once):
```sh
ffmpeg -i RECORDING.m4a -ac 1 -ar 16000 -c:a pcm_s16le en.wav
ssh ai@SERVER_IP 'mkdir -p ~/ai/samples && chmod 755 ~/ai/samples'
scp en.wav ai@SERVER_IP:ai/samples/en.wav
```
**[AI user]** paste the **test client's** key at the hidden prompt, then Enter:
```sh
chmod 644 ~/ai/samples/en.wav
read -rs AISR_SMOKE_API_KEY; export AISR_SMOKE_API_KEY
aic run --rm --no-deps -T -v ~/ai/samples:/samples:ro -e AISR_SMOKE_API_KEY api python -m speaking_reviewer.smoke --url https://AI_DOMAIN --wav /samples/en.wav --text "THE SENTENCE YOU READ" --locale en-US
unset AISR_SMOKE_API_KEY
```
You must see: `"ok": true`, believable scores and an Arabic text that a teacher finds right. Microsoft does not say that
this kind of scoring works on F0: **this is the proof.** If it fails, stop; the launch then needs an S0 key (part 9).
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

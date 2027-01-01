#!/usr/bin/env bash
# The first deployment, rehearsed: builds the image and runs the production stack as docs/DEPLOY_1JAN.md does, with
# simulated providers. No key, no real call. It makes its own copy of deploy/, but it uses the stack's real project name
# and DELETES its volumes at the end, so it runs in CI only.
set -euo pipefail
[ "${CI:-}" = true ] || { echo "CI only: it deletes the volumes of the stack 'ai-speaking-reviewer'" >&2; exit 1; }
cd "$(dirname "${BASH_SOURCE[0]}")/.."
root=$PWD
work=$(mktemp -d)
step() { printf '\n== %s\n' "$*"; }
same() { [ "$1" = "$2" ] || { echo "expected '$2', got '$1'" >&2; exit 1; }; echo "ok: $2"; }

step "Build the image"
docker build --quiet -t aisr:rehearsal .

step "Settings as the owner types them"
docker run --rm --entrypoint tar aisr:rehearsal -C /app -c deploy | tar -x -C "$work" # as the owner does
diff -r deploy "$work/deploy" && echo "ok: deploy/ in the image is this one"
# GitHub's runners sometimes already have something on 443: publish on spare ports here. The server uses 80 and 443.
grep -q 'ports: \["80:80", "443:443"\]' "$work/deploy/compose.prod.yml" || { echo "the proxy's ports changed: update this script" >&2; exit 1; }
sed -i 's|ports: \["80:80", "443:443"\]|ports: ["18080:80", "18443:443"]|' "$work/deploy/compose.prod.yml"
echo "listening on 80/443 before the start (normally nothing):"
sudo ss -ltnp '( sport = :80 or sport = :443 )' | tail -n +2
bash "$work/deploy/init-env.sh"
env="$work/deploy/.env"
same "$(stat -c %a "$env")" 600
put() { grep -q "^$1=" "$env" || { echo "$1 is not in the template" >&2; exit 1; }; sed -i "s|^$1=.*|$1=$2|" "$env"; }
put AISR_IMAGE aisr:rehearsal
put AISR_DOMAIN localhost # Caddy signs this name itself, so curl -k
put AISR_ADMIN_IPS 192.0.2.1
put AISR_AZURE_SPEECH_TIER F0
put AISR_AZURE_SPEECH_KEY_FREE fake
aic() { docker compose -f "$work/deploy/compose.prod.yml" --env-file "$env" "$@"; }
finish() {
  code=$?
  [ "$code" = 0 ] || { aic ps -a; aic logs --tail 60; }
  aic down -v --timeout 5 >/dev/null 2>&1 || true
  exit "$code"
}
trap finish EXIT

step "Start: everything healthy, with the F0 settings"
aic config --quiet
aic up -d --wait --wait-timeout 180 db api worker proxy
same "$(aic ps -a --format '{{.Service}} {{.ExitCode}}' migrate)" "migrate 0"
same "$(aic ps --format '{{.Health}}' worker | sort | uniq -c | xargs)" "3 healthy"

step "The door"
site=https://localhost:18443
code() { curl -sk -o /dev/null -w '%{http_code}' "$@"; }
for _ in $(seq 20); do [ "$(code $site/healthz)" = 200 ] && break; sleep 1; done
same "$(curl -sk $site/healthz)" '{"status":"ok"}'
same "$(code $site/admin/tenants)" 403
same "$(code $site/v1/quota)" 401
put AISR_ADMIN_IPS "172.16.0.0/12 192.168.0.0/16 10.0.0.0/8" # this host, as the proxy sees it
aic up -d --wait --wait-timeout 60 proxy
for _ in $(seq 20); do [ "$(code $site/admin/tenants)" = 401 ] && break; sleep 1; done
same "$(code $site/admin/tenants)" 401

step "A client, a key and one recording"
admin=$(sed -n 's/^AISR_ADMIN_KEY=//p' "$env")
api() { curl -skf -H "X-Admin-Key: $admin" -H 'Content-Type: application/json' "$@"; }
field() { python3 -c 'import json, sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
tenant=$(api $site/admin/tenants -d '{"slug":"rehearsal","name":"Rehearsal","pool_minutes":10}' | field id)
AISR_SMOKE_API_KEY=$(api "$site/admin/tenants/$tenant/keys" -d '{"label":"rehearsal"}' | field key)
export AISR_SMOKE_API_KEY
aic stop worker # they would ask the real Azure with the fake key
aic run -d --no-deps -T -v "$root/scripts:/sim:ro" -e PYTHONPATH=/app/src worker python /sim/sim_worker.py >/dev/null
mkdir "$work/samples"
python3 - "$work/samples/tone.wav" <<'PY'
import math, struct, sys, wave
with wave.open(sys.argv[1], "wb") as w:
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
    w.writeframes(b"".join(struct.pack("<h", int(9000 * math.sin(i / 6))) for i in range(48000)))
PY
chmod -R a+rX "$work/samples"
aic run --rm --no-deps -T -v "$work/samples:/samples:ro" -e AISR_SMOKE_API_KEY api \
  python -m speaking_reviewer.smoke --url http://api:8000 --wav /samples/tone.wav --text "a short sentence" --locale en-US

step "The first recording test starts in this image"
code=0
aic run --rm --no-deps -T api python deploy/first_recording.py >/dev/null 2>&1 || code=$?
same "$code" 2 # it asks for its two arguments: everything it imports is there

step "Backup, and the backup restores"
for _ in 1 2; do # the second night copies nothing twice and still may read what the first one wrote
  said=$(bash "$work/deploy/backup.sh" "$work/backup")
  same "${said##*, }" "1 recordings"
  sleep 1 # the dumps are named by the second
done
recording=$(find "$work/backup/audio" -type f)
cat "$recording" >/dev/null
same "$(stat -c '%U %a' "$recording")" "$(id -un) 600"
docker run -d --rm --name aisr-restore -e POSTGRES_PASSWORD=x "$(aic config --images db | grep postgres)" >/dev/null
for _ in $(seq 30); do docker exec aisr-restore psql -h 127.0.0.1 -U postgres -c 'SELECT 1' >/dev/null 2>&1 && break; sleep 1; done
docker exec aisr-restore psql -qU postgres -c 'CREATE ROLE aisr'
docker exec -i aisr-restore pg_restore -U postgres -d postgres --exit-on-error < "$(ls -t "$work"/backup/db/*.dump | head -1)"
q='SELECT count(*), sum(billed_ms) FROM usage_ledger'
restored=$(docker exec aisr-restore psql -tAU postgres -c "$q")
docker stop aisr-restore >/dev/null
same "$restored" "$(aic exec -T db psql -tAU aisr -c "$q")"
same "${restored%%|*}" 1

step "Stop and start again: nothing is lost"
aic down --timeout 5
aic up -d --wait --wait-timeout 180 db api worker proxy
same "$(aic exec -T db psql -tAU aisr -c "$q")" "$restored"
echo; echo "REHEARSAL OK"

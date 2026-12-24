#!/usr/bin/env bash
# Backs up the database and the recordings to a directory on this host. It never deletes anything, old backups included.
#   bash deploy/backup.sh /var/backups/aisr
# Dumps are kept one per run; recordings never change, so only new ones are copied into one mirror.
set -euo pipefail
dest=${1:?usage: backup.sh DIRECTORY}
umask 077
mkdir -p "$dest/db" "$dest/audio"
dest=$(cd "$dest" && pwd) # before the cd below: a relative DIRECTORY means relative to where the caller is
cd "$(dirname "${BASH_SOURCE[0]}")"
compose() { docker compose -f compose.prod.yml --env-file .env "$@"; }
file="$dest/db/aisr-$(date -u +%Y%m%dT%H%M%SZ).dump"
# The database first: every recording it mentions is then already on disk when the copy starts.
compose exec -T db pg_dump -U aisr -d aisr --format=custom > "$file.part"
compose exec -T db pg_restore --list < "$file.part" > /dev/null
mv "$file.part" "$file"
compose run --rm --no-deps -T --user 0 -v "$dest/audio:/backup" worker cp -au /data/audio/. /backup/
echo "backup ok: $file ($(wc -c < "$file" | tr -d ' ') bytes), $(find "$dest/audio" -type f | wc -l | tr -d ' ') recordings"

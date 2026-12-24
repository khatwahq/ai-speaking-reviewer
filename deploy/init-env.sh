#!/usr/bin/env bash
# Creates deploy/.env from env.example with fresh random secrets. Refuses to touch an existing .env. Prints no secret.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
[ ! -e .env ] || { echo "deploy/.env already exists: not touched" >&2; exit 1; }
umask 077
tmp=$(mktemp .env.XXXXXX)
trap 'rm -f "$tmp"' EXIT
while IFS= read -r line; do
  case "$line" in
    POSTGRES_PASSWORD= | AISR_ADMIN_KEY= | AISR_KEY_PEPPER=)
      value=$(openssl rand -hex 32)
      [ "${#value}" -eq 64 ] || { echo "openssl gave no random value" >&2; exit 1; }
      printf '%s%s\n' "$line" "$value"
      ;;
    *) printf '%s\n' "$line" ;;
  esac
done < env.example > "$tmp"
mv "$tmp" .env
trap - EXIT
echo "deploy/.env created. Still to fill in: AISR_IMAGE, AISR_DOMAIN, AISR_ADMIN_IPS and the provider keys."

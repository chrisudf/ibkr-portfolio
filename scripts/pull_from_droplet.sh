#!/usr/bin/env bash
# Read-only pull of the live account files from the droplet into uploads/.
# Only runs `cat` inside the app container; never touches IBKR Flex quota.
# See scripts/README.md section 2 for why this beats pressing "刷新 IBKR" locally.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# The server address is not written here (the repo is public). It comes from
# the environment, or from the gitignored scripts/sync.env — read as one
# line, not sourced, so nothing else in that file runs or leaks into ssh.
HOST="${DROPLET_HOST:-}"
if [ -z "$HOST" ] && [ -f "$ROOT/scripts/sync.env" ]; then
  HOST="$(sed -n -E 's/^[[:space:]]*DROPLET_HOST=["'\'']?([^"'\''[:space:]]+)["'\'']?[[:space:]]*$/\1/p' \
            "$ROOT/scripts/sync.env" | tail -n 1)"
fi
if [ -z "$HOST" ]; then
  echo "set DROPLET_HOST=user@host (environment or scripts/sync.env); the droplet has no 'deploy' user, use root@" >&2
  exit 1
fi
DEST="$ROOT/uploads"
BACKUP="$DEST/.backup-before-pull"
# Account files are named after the IBKR account id. The ids are not written
# here (the repo is public): the droplet is asked which ones exist.
mapfile -t ACCOUNT_FILES < <(
  ssh -o BatchMode=yes -o ConnectTimeout=15 "$HOST" \
    "cd /opt/ibkr-portfolio/deploy && docker compose exec -T app sh -c 'cd /app/uploads && ls U*.json U*.snapshots.jsonl 2>/dev/null'" \
  | tr -d '\r' | grep -E '^U[0-9A-Za-z]+\.(json|snapshots\.jsonl)$' || true)
if [ "${#ACCOUNT_FILES[@]}" -eq 0 ]; then
  echo "no account files listed on $HOST (ssh failed or uploads/ is empty); nothing pulled" >&2
  exit 1
fi
FILES=("${ACCOUNT_FILES[@]}" .position_settings.json .risk_settings.json)

mkdir -p "$BACKUP"
for f in "${FILES[@]}"; do
  tmp="$(mktemp)"
  if ssh -o BatchMode=yes -o ConnectTimeout=15 "$HOST" \
       "cd /opt/ibkr-portfolio/deploy && docker compose exec -T app cat /app/uploads/$f" > "$tmp" \
     && [ -s "$tmp" ]; then
    [ -f "$DEST/$f" ] && cp -p "$DEST/$f" "$BACKUP/$f"
    mv "$tmp" "$DEST/$f"
    echo "ok   $f ($(wc -c < "$DEST/$f") bytes)"
  else
    rm -f "$tmp"
    echo "skip $f (not found or ssh failed; local copy kept)"
  fi
done

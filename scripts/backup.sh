#!/bin/bash
# Dump the TechPulse schema to ./backups and keep the newest KEEP files (default 14).
#   ./scripts/backup.sh
# Host cron example (03:30 daily):
#   30 3 * * * cd /home/me/apps/techpulse && ./scripts/backup.sh >> backups/backup.log 2>&1
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"
KEEP="${KEEP:-14}"
DIR="${BACKUP_DIR:-$PROJECT_DIR/backups}"
mkdir -p "$DIR"
chmod 700 "$DIR"

FILE="$DIR/techpulse-$(date -u +%Y%m%d-%H%M%S).dump"
TMP="$FILE.partial"
docker compose exec -T db pg_dump -U techpulse -d techpulse --schema=techpulse --format=custom > "$TMP"
# A dump that pg_restore cannot list is not a backup.
docker compose exec -T db pg_restore --list < "$TMP" > /dev/null
mv "$TMP" "$FILE"
chmod 600 "$FILE"
echo "$(date -u +%FT%TZ) backup written: $FILE ($(du -h "$FILE" | cut -f1))"

ls -1t "$DIR"/techpulse-*.dump 2>/dev/null | tail -n +"$((KEEP + 1))" | xargs -r rm -f

#!/bin/bash
# Restore a dump made by backup.sh. Replaces all TechPulse data.
#   ./scripts/restore.sh backups/techpulse-20261222-033000.dump
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"
FILE="${1:-}"
if [ -z "$FILE" ] || [ ! -f "$FILE" ]; then
    echo "Usage: $0 <backup file>"
    exit 2
fi

docker compose exec -T db pg_restore --list < "$FILE" > /dev/null
echo "This replaces every article, feed, setting and run with the contents of $FILE."
if [ "${2:-}" != "--yes" ]; then
    read -r -p "Type 'restore' to continue: " answer
    [ "$answer" = "restore" ] || { echo "Cancelled."; exit 1; }
fi

docker compose up -d --wait db
docker compose stop app worker
docker compose exec -T db psql -U techpulse -d techpulse -v ON_ERROR_STOP=1 \
    -c "CREATE EXTENSION IF NOT EXISTS vector" -c "DROP SCHEMA IF EXISTS techpulse CASCADE"
docker compose exec -T db pg_restore -U techpulse -d techpulse --no-owner --exit-on-error < "$FILE"
docker compose start app worker
echo "Restored $FILE. Saved secrets need the same SECRET_KEY as when the backup was made."

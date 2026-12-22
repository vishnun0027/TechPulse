#!/bin/bash
# TechPulse deployment (Docker Compose). Run from the repository on the server:
#   ./scripts/deploy.sh
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"

echo "=== Deploying TechPulse in $PROJECT_DIR ==="

if [ ! -f .env ]; then
    echo "ERROR: .env is missing. Copy .env.example to .env and set ADMIN_PASSWORD."
    exit 1
fi
chmod 600 .env

has_value() { grep -Eq "^$1=.+" .env; }
add_secret() {
    echo "$1=$(openssl rand -hex 32)" >> .env
    echo "Generated $1 in .env"
}

# Secrets that can be generated safely. Values are never printed.
has_value POSTGRES_PASSWORD || add_secret POSTGRES_PASSWORD
# ENCRYPTION_KEY from version 1.x signs existing digest links, so a new key is only
# generated when neither exists.
has_value SECRET_KEY || has_value ENCRYPTION_KEY || add_secret SECRET_KEY
# The 1.x DATABASE_URL pointed at Supabase. Compose sets DATABASE_URL for the bundled
# database, so keep the old value under the name the import command reads.
# (For another 1.x Postgres, set LEGACY_DATABASE_URL yourself.)
if grep -Eq '^DATABASE_URL=.*supabase' .env && ! has_value LEGACY_DATABASE_URL; then
    echo "LEGACY_DATABASE_URL=$(grep -E '^DATABASE_URL=' .env | head -1 | cut -d= -f2-)" >> .env
    echo "Copied the old DATABASE_URL to LEGACY_DATABASE_URL (for: docker compose exec app pulse import-legacy)"
fi
has_value ADMIN_PASSWORD || echo "WARNING: ADMIN_PASSWORD is not set; the web UI will refuse sign-in until it is."

echo "--- Building image ---"
docker compose build

echo "--- Starting database ---"
docker compose up -d --wait db

echo "--- Starting app and worker (migrations run on start) ---"
docker compose up -d --remove-orphans

echo "--- Health checks ---"
ok=false
for i in $(seq 1 24); do
    if curl --fail --silent --show-error http://127.0.0.1:8089/health >/dev/null; then ok=true; break; fi
    echo "Waiting for the app ($i/24)..."
    sleep 5
done
if [ "$ok" != true ]; then
    echo "ERROR: app health check failed"
    docker compose ps || true
    docker compose logs --tail 100 app || true
    exit 1
fi
echo "App is healthy"

ok=false
for i in $(seq 1 12); do
    if docker compose exec -T worker pulse worker-health >/dev/null 2>&1; then ok=true; break; fi
    sleep 5
done
if [ "$ok" != true ]; then
    echo "ERROR: worker health check failed"
    docker compose logs --tail 100 worker || true
    exit 1
fi
echo "Worker is healthy"

# Upgrade from 1.x: copy feeds, interests, webhooks, articles and feedback from the old
# database the first time. The old database is only read. Failure does not undo the deploy.
if has_value LEGACY_DATABASE_URL; then
    echo "--- Importing data from TechPulse 1.x (first deploy only) ---"
    docker compose exec -T app pulse import-legacy --once \
        || echo "WARNING: import from the old database failed; see the message above. Retry with: docker compose exec app pulse import-legacy"
fi

docker compose ps
docker image prune -f >/dev/null || true
echo "=== TechPulse deployed ==="

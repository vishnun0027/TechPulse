#!/bin/bash
# TechPulse deployment (Docker Compose). Run from the repo on the server:
#   ./scripts/deploy.sh
set -euo pipefail

PROJECT_NAME="TechPulse"
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"

echo "========================================="
echo "🚀 Deploying $PROJECT_NAME in $PROJECT_DIR"
echo "========================================="

if [ ! -f .env ]; then
    echo "❌ .env missing in $PROJECT_DIR (copy .env.example and fill it in)"
    exit 1
fi
chmod 600 .env

# 1. Build the image
echo "--- Building image ---"
docker compose build

# 2. Start Redis, then run database migrations in a one-off container
echo "--- Starting Redis ---"
docker compose up -d --wait redis

echo "--- Running database migrations ---"
docker compose run --rm --no-deps api python scripts/migrate.py

# 3. Start / recreate the stack
echo "--- Starting services ---"
docker compose up -d --remove-orphans

# 4. Verify deployment (health check)
echo "--- Verifying deployment (health check) ---"
HEALTH_PASSED=false
for i in {1..12}; do
    echo "Health check attempt $i/12..."
    if curl --fail --silent --show-error http://127.0.0.1:8089/health; then
        echo
        echo "✅ API health check passed"
        HEALTH_PASSED=true
        break
    fi
    sleep 5
done

if [ "$HEALTH_PASSED" = false ]; then
    echo "❌ API health check FAILED"
    docker compose ps || true
    docker compose logs --tail 100 api || true
    exit 1
fi

docker compose ps
docker image prune -f >/dev/null || true
echo "🎉 $PROJECT_NAME deployment completed successfully!"

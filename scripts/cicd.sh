#!/bin/bash
# Local CI/CD helper: lint and test, then deploy.
#   ./scripts/cicd.sh [--ci-only | --cd-only]
# Integration tests run when TEST_DATABASE_URL points at a disposable Postgres with pgvector.
set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PATH="$HOME/.local/bin:$PATH"

RUN_CI=true
RUN_CD=true
[ "${1:-}" = "--ci-only" ] && RUN_CD=false
[ "${1:-}" = "--cd-only" ] && RUN_CI=false

if [ "$RUN_CI" = true ]; then
    echo "=== CI ==="
    uvx ruff check src/ tests/
    uv run pytest -q
fi

if [ "$RUN_CD" = true ]; then
    echo "=== CD ==="
    ./scripts/deploy.sh
fi

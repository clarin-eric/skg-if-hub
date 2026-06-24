#!/usr/bin/env bash
# Start (or rebuild) the dev stack — PostgreSQL + API on port 8011.
# Data volumes are preserved across restarts.
# Requires .env.dev — copy from .env.dev.example and fill in values.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."

if [[ ! -f .env.dev ]]; then
    echo "ERROR: .env.dev not found. Copy .env.dev.example, fill in credentials, then retry."
    exit 1
fi

docker network create skg-if-hub-dev-net 2>/dev/null || true

echo "Starting SKG-IF Hub (dev — port 8011)..."
docker compose -p skg-if-hub-dev \
    -f docker-compose.yml \
    -f docker-compose.dev.yml \
    --env-file .env.dev \
    up -d --build
echo "Done. Dev hub running on http://localhost:8011"

#!/usr/bin/env bash
# Restart the dev stack without rebuilding the image.
# Use start-dev.sh instead when you need to pick up code changes.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."

echo "Restarting SKG-IF Hub (dev)..."
docker compose -p skg-if-hub-dev \
    -f docker-compose.yml \
    -f docker-compose.dev.yml \
    restart
echo "Done."

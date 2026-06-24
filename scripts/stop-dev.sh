#!/usr/bin/env bash
# Stop the dev stack. Data volumes are preserved.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."

echo "Stopping SKG-IF Hub (dev)..."
docker compose -p skg-if-hub-dev \
    -f docker-compose.yml \
    -f docker-compose.dev.yml \
    stop
echo "Done."

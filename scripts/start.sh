#!/usr/bin/env bash
# Start the MESS core stack (PostgreSQL + API). Data volumes are preserved.
#
# QLever (SPARQL store) is managed separately — see scripts/rebuild_qlever.sh.
# You must build the QLever index at least once before SPARQL queries work:
#   bash scripts/rebuild_qlever.sh
set -euo pipefail

# Create the shared network if it doesn't exist.
# Both compose stacks reference it as external so no label conflicts occur.
docker network create skg-if-hub-net 2>/dev/null || true

echo "Starting SKG-IF Hub (preserving data)..."
docker compose up -d --build
echo "Done. Check status with: docker compose ps"
echo ""
echo "Note: QLever (SPARQL store) is managed separately."
echo "      If not yet running, build the index with: bash scripts/rebuild_qlever.sh"

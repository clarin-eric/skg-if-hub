#!/usr/bin/env bash
# Wipe ALL data and start fresh: PostgreSQL, export volume, and QLever index.
# After this, run `bash scripts/rebuild_qlever.sh` to restore the knowledge graph.
set -euo pipefail

echo "WARNING: This will destroy all data (PostgreSQL, export volume, and QLever index)."
read -r -p "Are you sure? [y/N] " confirm
if [[ "$confirm" != "y" && "$confirm" != "Y" ]]; then
    echo "Aborted."
    exit 0
fi

echo "Stopping and removing QLever..."
docker compose -f docker-compose.qlever.yml down -v || true

echo "Stopping and removing core stack volumes..."
docker compose down -v
# Named volumes with an explicit `name:` are not removed by `down -v` — remove explicitly.
docker volume rm skg_if_hub_pgdata skg_if_hub_export 2>/dev/null || true

echo "Starting fresh core stack..."
docker network create skg-if-hub-net 2>/dev/null || true
docker compose up -d

echo "Waiting for PostgreSQL to become healthy..."
for i in $(seq 1 30); do
    status=$(docker compose ps --format json postgres 2>/dev/null \
             | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('Health',''))" 2>/dev/null || true)
    if [[ "$status" == "healthy" ]]; then
        break
    fi
    sleep 2
done

# Verify the API can actually connect to PostgreSQL using the configured credentials.
POSTGRES_PASSWORD=$(grep -E '^POSTGRES_PASSWORD=' .env 2>/dev/null | cut -d= -f2- || true)
POSTGRES_USER=$(grep -E '^POSTGRES_USER=' .env 2>/dev/null | cut -d= -f2- || echo "skg_if_hub")
POSTGRES_DB=$(grep -E '^POSTGRES_DB=' .env 2>/dev/null | cut -d= -f2- || echo "skg_if_hub")
if docker compose exec -T postgres \
       psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT 1" > /dev/null 2>&1; then
    echo "PostgreSQL connection OK."
else
    echo ""
    echo "ERROR: PostgreSQL started but the API cannot connect."
    echo "  Likely cause: a stale pgdata volume was not removed before this run."
    echo "  The volume stores credentials from its first initialisation; if"
    echo "  POSTGRES_PASSWORD in .env changed since then, auth will fail."
    echo ""
    echo "  Fix: run this script again — it will remove the volume on the next run."
    echo "       If the problem persists, remove manually:"
    echo "         docker compose down -v"
    echo "         docker volume rm skg_if_hub_pgdata skg_if_hub_export"
    exit 1
fi

echo "Done. PostgreSQL and API are starting fresh."
echo ""
echo "Next step: once the API is up, rebuild the QLever index:"
echo "  bash scripts/rebuild_qlever.sh"

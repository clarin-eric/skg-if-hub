# skg-if-hub — Claude Context

## Origin and relationship to cessda.mess

**skg-if-hub** is a direct fork of `cessda.mess` (`~/iCloud/software/SKG-IF/cessda.mess/`).
The two projects share the same core architecture: FastAPI + PostgreSQL + QLever, the same
6-step enrichment pipeline, the same `DigitalObject` / `Relationship` ORM models, the same
router layout, and the same JSONB deduplication pattern.

**Always read `cessda.mess/CLAUDE.md` alongside this file** — it documents the foundations
in depth and most of it applies here unchanged.

What skg-if-hub adds or changes on top of cessda.mess:

- **Generalised source**: endpoint is no longer CESSDA-specific; any SKG-IF API plugs in via `SKGIF_ENDPOINTS`
- **Multi-endpoint config**: `SKGIF_ENDPOINTS` is a JSON list; the hub queries multiple SKG-IF endpoints simultaneously
- **Agent entities**: Person and Organisation are first-class graph nodes, resolved from creator/funder JSONB fields when a stable PID (ORCID, ROR) is present
- **`/api/query` router + `query.html`**: browse and search remote SKG-IF endpoints directly
- **API port**: 8000 → **8001** (Docker)
- **`services/ingest.py` + `POST /admin/ingest`**: bulk ingest all entity types from a named endpoint (no enrichment pipeline)
- **`services/skg_if_query.py`**: generic SKG-IF endpoint client covering all 8 entity types

## Architecture / file map

```
app/
  main.py             — app factory, lifespan (HTTP client setup/teardown), router registration,
                        SKGIFEndpoint list built from SKGIF_ENDPOINTS at startup
  config.py           — pydantic-settings singleton; all config from env vars
  database.py         — SQLAlchemy async engine + session factory
  models/
    digital_object.py — DigitalObject ORM (single table for ALL entity types; see OBJECT_TYPES)
    relationship.py   — Relationship ORM (source_id → target_id + relation_type + provenance)
  routers/
    enrich.py         — GET /enrich?pid=...       main enrichment endpoint
    status.py         — GET /status?pid=...        cache-check, no enrichment
    query.py          — GET /api/query             browse/search remote SKG-IF endpoints
    sparql.py         — GET /sparql               proxy to QLever, rate-limited
    admin.py          — /admin/stats, /admin/etl, /admin/ingest  (X-Admin-Key required)
    health.py         — GET /health
    objects.py        — browse/search stored objects
  services/
    enrichment.py     — 6-step pipeline orchestrator; upsert_digital_object/relationship
    ingest.py         — bulk ingest from SKG-IF endpoint (all entity types, no enrichment)
    pid_validator.py  — normalise DOI / Handle / URN:NBN / ARK
    source_endpoint.py — fetch + parse from SKG-IF source API (products)
    skg_if_query.py   — generic SKG-IF endpoint client (all 8 entity types)
    scholexplorer.py  — Scholix link discovery
    openaire.py       — OpenAIRE Graph API (dedup ID, funder/project, access)
    openalex.py       — citation counts, FWCI, topics
    cache.py          — TTL freshness check
    http_utils.py     — shared HTTP helpers
  schemas/
    skg_if.py         — build_json_ld() — SKG-IF JSON-LD serialiser
    (others)          — Pydantic response/request models
  static/
    index.html, browse.html, graph.html, sparql.html, query.html — minimal HTML UIs
migrations/
  versions/           — Alembic migration scripts (0001–0004)
scripts/
  start/stop/restart/clean.sh   — Docker Compose lifecycle helpers
  rebuild_qlever.sh              — export triples → build QLever index → restart QLever
  export_triples.py              — PostgreSQL → N-Triples export (run inside hub-api container)
  etl.sh                         — triggers POST /admin/etl
tests/
  unit/               — no Docker needed; uses respx for HTTP mocking
  integration/        — testcontainers[postgres]; real DB
  fixtures/           — JSON fixture files for external API responses
docs/
  pid-registry.svg    — three-panel SVG: PID tier taxonomy, PidScheme dataclass, processing flow
```

## Entity model

`DigitalObject` is the single table for all entity types.  Valid `object_type` values:

| Group | Types |
|-------|-------|
| ResearchProduct | `dataset`, `publication`, `software` |
| Agent | `person`, `organisation` |
| Infrastructure | `service`, `venue` |
| Other SKG-IF | `topic`, `grant`, `datasource` |
| Fallback | `other` |

`origin` records where the record was first created:
`source_endpoint`, `scholexplorer`, `openaire`, `openalex`,
`query_endpoint`, `agent_resolution`, `endpoint_ingest`

## Enrichment pipeline (6 steps, single DB transaction)

1. Cache check — return PostgreSQL result if `last_checked` within TTL
2. Source fetch — SKG-IF source endpoint → upsert `DigitalObject`
3. OpenAIRE enrichment of source — expand PIDs, dedup ID, creators (ORCIDs), topics, projects, access
4. Scholexplorer — iterate all DOIs; upsert related objects + relationships
5. OpenAlex enrichment of source — citation count / FWCI across all DOIs; keep highest
6. OpenAlex enrichment of Scholexplorer-discovered objects — citation counts for related objects

Steps 2–6 run inside one `session.begin()` block, committed atomically.

## Multi-endpoint config (`SKGIF_ENDPOINTS`)

JSON list; each entry may serve any subset of the 8 entity types:

```json
[
  {
    "name": "skg-if-service-api",
    "base_url": "http://host.docker.internal:8002",
    "enabled": true
  }
]
```

Two URL styles: `"base_url"` expands to all standard paths; `"<type>_url"` overrides one type.
Add a new endpoint by appending an entry and restarting.

## Org resolution architecture

`_resolve_org_ref` in `enrichment.py` follows two paths:

- **Inline dict** (from `embedding=true` on service lookup): `origin="embedded_entity"`,
  `raw_responses["_embedded_from"]` = service's local_identifier
- **String IRI** (local_identifier ref): looked up via `/organisations` endpoint
  (`org_query_client`); falls back to minimal stub if not found

Current pids storage for resolved orgs: `{"type": "local", "value": "<IRI>"}`.
**Pending rename** to `{"type": "local_identifier", "value": "<IRI>", "origin": "<endpoint_name>"}` 
once the PID registry refactor is implemented.

## PID Registry (designed 2026-04-16, NOT YET IMPLEMENTED)

A `PidScheme` dataclass registry will replace the hardcoded per-type logic in `pid.py`.

**Tier taxonomy:**
- **Tier 1** — DOI, Handle, ROR, ORCID, URN:NBN, ARK: normalised, globally stable; accepted by `/enrich`
- **Tier 2** — Wikidata, VIAF, arXiv, OpenAlex, PubMed, ISNI, GND: passthrough; selected schemes accepted by `/enrich`
- **Tier 3** — SKG-IF `local_identifier`, sandbox URIs, OTF IDs: unique within origin only;
  dedup key must be `(origin, value)` compound — NOT value alone; NOT accepted by `/enrich`

Cross-source dedup: only Tier 1/2 PIDs (ROR etc.) can reliably deduplicate across sources.
Tier 3 dedup is source-scoped.  See `docs/pid-registry.svg` for the full diagram.

## Ports

| Service | Port |
|---------|------|
| skg-if-hub FastAPI | 8001 (Docker) |
| skg-if-ServiceServiceAPI | 8002 |
| QLever SPARQL | 7001 |
| PostgreSQL | 5432 (internal) |

## Development setup

```bash
# Python env (uv)
uv venv && source .venv/bin/activate
uv pip install -e ".[dev]"

# Run tests
uv run pytest              # full suite (requires Docker for PostgreSQL test container)
uv run pytest tests/unit/  # unit only, no Docker
uv run ruff check app/     # lint

# Docker stack
cp .env.example .env       # set POSTGRES_PASSWORD and HUB_ADMIN_KEY at minimum
bash scripts/start.sh      # build + start PostgreSQL + API (port 8001)

# QLever (after at least one /enrich call)
bash scripts/rebuild_qlever.sh   # export triples → build index → start QLever
```

## Environment variables (required)

| Variable | Notes |
|----------|-------|
| `POSTGRES_PASSWORD` | Required |
| `HUB_ADMIN_KEY` | Required; sent as `X-Admin-Key` to `/admin/*` |
| `SKGIF_ENDPOINTS` | JSON list of SKG-IF endpoints |
| `OPENAIRE_ACCESS_TOKEN` | Optional; anonymous = 60 req/hr |
| `OPENALEX_API_KEY` | Optional; anonymous = ~100 credits/day per IP |

See `.env.example` for all variables.

## Known gotchas

- **Port 8002 native process**: native uvicorn on `127.0.0.1:8002` conflicts with Docker
  container's `0.0.0.0:8002` (Docker Desktop routes `host.docker.internal:8002` → `127.0.0.1`).
  Kill any native process before running the Docker stack.
- **JSONB parameter binding**: always pass Python `list`/`dict` to asyncpg for JSONB `@>` —
  never a pre-serialised JSON string; silent failure (zero rows returned).
- **`_merge_pids` strips extra fields**: current implementation only keeps `{type, value}` —
  extra fields like `origin` are dropped on re-ingestion.  Fix pending alongside PID registry.
- **Two-record dedup problem**: if an org is stored with sandbox PID first, then re-resolved
  with ROR, the sandbox PID is prepended so `upsert_digital_object` finds the existing record.
  Old records created before this fix may still exist as duplicates.
- **QLever is optional**: hub starts and enriches without QLever; `/health` reports
  `"sparql": "unavailable"` — expected until `rebuild_qlever.sh` has run.
- **Alembic runs sync**: migrations use `psycopg2` (sync DSN); app runtime uses `asyncpg`.
- **QLever volume name**: declared as external with name `project_source_repo_export`;
  actual name is directory-derived.  If QLever can't find the export volume, check
  `docker volume ls`.

## Toolchain

- Python 3.12+; `uv` for package management
- FastAPI + Uvicorn (async)
- SQLAlchemy 2.x async + asyncpg
- Alembic for migrations
- rdflib for RDF/N-Triples export
- Ruff (line-length 100, target py312)
- pytest + pytest-asyncio + testcontainers + respx
- QLever v0.5.45 (pinned: `adfreiburg/qlever:v0.5.45`)
- PostgreSQL 16.9

"""Admin endpoints — require `X-Admin-Key` header authentication.

These endpoints are NOT intended for public use.  They expose operational controls:
  - `GET /admin/stats`   — database row counts and cache health summary
  - `POST /admin/ingest` — bulk-ingest all (or one) entity type from a named SKG-IF endpoint

To refresh the knowledge graph, run the standalone export script directly:
    docker compose run --rm hub-api python scripts/export_triples.py

Authentication:
  All routes in this router use the `require_admin` dependency, which checks the
  `X-Admin-Key` header against `settings.mess_admin_key`.  Requests with a missing
  or incorrect key receive HTTP 403.
"""

import json
import logging

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_session
from app.models.digital_object import DigitalObject
from app.models.relationship import Relationship
from app.schemas.stats import StatsResponse
from app.services.ingest import ingest_endpoint

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin")


def require_admin(x_admin_key: str = Header(...)) -> None:
    """FastAPI dependency that enforces admin authentication.

    Raises HTTP 403 if the `X-Admin-Key` header is missing, empty, or does not
    match `settings.mess_admin_key`.  Applied via `dependencies=[Depends(require_admin)]`
    on each admin route.
    """
    if not settings.mess_admin_key or x_admin_key != settings.mess_admin_key:
        raise HTTPException(status_code=403, detail="Invalid or missing admin key")


@router.get("/stats", response_model=StatsResponse, dependencies=[Depends(require_admin)])
async def stats(session: AsyncSession = Depends(get_session)) -> StatsResponse:
    """Return database row counts and cache health summary.

    Provides a quick operational overview without hitting any external APIs.
    All counts are computed in a single database round-trip via scalar subqueries.

    Returns:
        StatsResponse with:
          - total_objects / total_relationships
          - fresh_objects (within TTL) / stale_objects (beyond TTL)
          - objects_by_type  — breakdown by "dataset", "publication", etc.
          - objects_by_origin — breakdown by "source_endpoint", "scholexplorer", etc.
    """
    from datetime import UTC, datetime, timedelta

    ttl_cutoff = datetime.now(UTC) - timedelta(hours=settings.mess_cache_ttl_hours)

    total_objects = await session.scalar(select(func.count()).select_from(DigitalObject))
    total_relationships = await session.scalar(select(func.count()).select_from(Relationship))
    fresh_objects = await session.scalar(
        select(func.count())
        .select_from(DigitalObject)
        .where(DigitalObject.last_checked >= ttl_cutoff)
    )

    type_rows = await session.execute(
        select(DigitalObject.object_type, func.count().label("cnt"))
        .group_by(DigitalObject.object_type)
    )
    objects_by_type = {row.object_type: row.cnt for row in type_rows}

    origin_rows = await session.execute(
        select(DigitalObject.origin, func.count().label("cnt"))
        .group_by(DigitalObject.origin)
    )
    objects_by_origin = {row.origin: row.cnt for row in origin_rows}

    return StatsResponse(
        total_objects=total_objects or 0,
        total_relationships=total_relationships or 0,
        fresh_objects=fresh_objects or 0,
        stale_objects=(total_objects or 0) - (fresh_objects or 0),
        objects_by_type=objects_by_type,
        objects_by_origin=objects_by_origin,
    )


@router.post("/ingest", dependencies=[Depends(require_admin)])
async def ingest(
    request: Request,
    endpoint: str = Query(..., description="Name of the SKG-IF endpoint to ingest from (must match a name in MESS_ENDPOINTS)"),
    entity_type: str | None = Query(
        default=None,
        description=(
            "Entity type to ingest. If omitted, all entity types served by this endpoint are ingested. "
            "Known types: products, services, organisations, persons, venues, topics, grants, datasources."
        ),
    ),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Bulk-ingest entities from a named SKG-IF endpoint into the database.

    Pages through every entity type (or a specific one) and upserts each node as a
    DigitalObject with `origin="endpoint_ingest"`.  No enrichment pipeline steps are
    triggered — this is a pure SKG-IF-to-DB ingest.

    Nodes without any extractable PIDs are skipped to avoid deduplication failures.

    Returns ingestion counts per entity type, e.g.:

        {
            "endpoint": "skg-if-service-api",
            "ingested": {"organisations": 312, "services": 2519},
            "skipped":  {"organisations": 4}
        }
    """
    try:
        result = await ingest_endpoint(
            endpoint_name=endpoint,
            endpoints=request.app.state.endpoints,
            session=session,
            entity_type=entity_type,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    logger.info("Admin ingest completed", extra={"result": result})
    return result


# ---------------------------------------------------------------------------
# Runtime endpoint configuration — read/write per-endpoint overrides
# ---------------------------------------------------------------------------

_OVERRIDABLE_FIELDS = {"resolve_agents"}


async def _load_overrides(session: AsyncSession) -> dict:
    result = await session.execute(
        text("SELECT value FROM hub_config WHERE key = 'endpoint_overrides'")
    )
    row = result.fetchone()
    return dict(row[0]) if row else {}


async def _save_overrides(session: AsyncSession, overrides: dict) -> None:
    await session.execute(
        text("""
            INSERT INTO hub_config (key, value, updated_at)
            VALUES ('endpoint_overrides', CAST(:v AS JSONB), now())
            ON CONFLICT (key) DO UPDATE SET value = CAST(:v AS JSONB), updated_at = now()
        """),
        {"v": json.dumps(overrides)},
    )


@router.get("/config/endpoints", dependencies=[Depends(require_admin)])
async def get_endpoint_config(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> list[dict]:
    """Return per-endpoint configuration: env default, DB override, and effective value."""
    async with session.begin():
        db_overrides = await _load_overrides(session)
    env_defaults: dict = getattr(request.app.state, "endpoint_env_defaults", {})
    return [
        {
            "name": ep.name,
            "resolve_agents": {
                "env_default": env_defaults.get(ep.name, {}).get("resolve_agents", False),
                "override": db_overrides.get(ep.name, {}).get("resolve_agents"),
                "effective": ep.resolve_agents,
            },
        }
        for ep in request.app.state.endpoints
    ]


@router.patch("/config/endpoint/{name}", dependencies=[Depends(require_admin)])
async def patch_endpoint_config(
    name: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    body: dict = Body(...),
) -> dict:
    """Set runtime overrides for a named endpoint.  Applies immediately without restart."""
    endpoints = request.app.state.endpoints
    ep = next((e for e in endpoints if e.name == name), None)
    if ep is None:
        raise HTTPException(status_code=404, detail=f"Endpoint '{name}' not found")

    unknown = set(body) - _OVERRIDABLE_FIELDS
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown fields: {sorted(unknown)}")

    async with session.begin():
        db_overrides = await _load_overrides(session)
        ep_overrides = dict(db_overrides.get(name, {}))
        ep_overrides.update({k: v for k, v in body.items() if k in _OVERRIDABLE_FIELDS})
        db_overrides[name] = ep_overrides
        await _save_overrides(session, db_overrides)

    # Apply immediately to the in-memory endpoint object.
    if "resolve_agents" in ep_overrides:
        ep.resolve_agents = bool(ep_overrides["resolve_agents"])

    logger.info("Endpoint config updated", extra={"endpoint": name, "overrides": ep_overrides})
    return {"name": name, "overrides": ep_overrides}


@router.delete("/config/endpoint/{name}", dependencies=[Depends(require_admin)])
async def reset_endpoint_config(
    name: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Remove all DB overrides for an endpoint, reverting to .env defaults."""
    endpoints = request.app.state.endpoints
    ep = next((e for e in endpoints if e.name == name), None)
    if ep is None:
        raise HTTPException(status_code=404, detail=f"Endpoint '{name}' not found")

    async with session.begin():
        db_overrides = await _load_overrides(session)
        db_overrides.pop(name, None)
        await _save_overrides(session, db_overrides)

    env_defaults: dict = getattr(request.app.state, "endpoint_env_defaults", {})
    ep_env = env_defaults.get(name, {})
    if "resolve_agents" in ep_env:
        ep.resolve_agents = bool(ep_env["resolve_agents"])

    logger.info("Endpoint config reset to .env defaults", extra={"endpoint": name})
    return {"name": name, "reset": True, "effective": {"resolve_agents": ep.resolve_agents}}

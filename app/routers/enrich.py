"""POST /enrich — main enrichment endpoint.

Accepts a PID query parameter, runs the full enrichment pipeline (or returns cached
data), and returns a SKG-IF JSON-LD document.

Flow:
  1. Validate and normalise the PID (HTTP 400 on invalid format).
  2. Delegate to `services/enrichment.run_enrichment` which handles cache + pipeline.
  3. Serialise the result to SKG-IF JSON-LD via `schemas/skg_if.build_json_ld`.
  4. Return `EnrichResponse(pid, cached, data)`.

Error handling:
  Any unhandled exception from the enrichment pipeline is caught and re-raised as
  HTTP 502 (bad gateway — downstream service failure), not 500.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session
from app.models.digital_object import DigitalObject
from app.schemas.enrich import EnrichResponse
from app.schemas.skg_if import build_json_ld
from app.services.enrichment import _load_relationships, lookup_by_pid, run_enrichment
from app.services.pid_validator import validate_and_normalise

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/enrich", response_model=EnrichResponse)
async def enrich(
    pid: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    force: bool = False,
    cache_only: bool = False,
    endpoint: str | None = Query(default=None, description="Named endpoint for source fetch"),
    local_id: str | None = Query(
        default=None,
        description="local_identifier from the query result; used as the primary fetch key on the named endpoint",
    ),
    entity_type: str | None = Query(
        default=None,
        description="Singular entity type hint, e.g. 'service', 'organisation', 'dataset'",
    ),
    sources: list[str] | None = Query(
        default=None,
        description="Enrichment sources to run (e.g. openaire, scholexplorer). Default: all.",
    ),
) -> EnrichResponse:
    """Enrich a record by PID and return SKG-IF JSON-LD.

    Checks the PostgreSQL cache first.  If the object is fresh (within TTL), returns
    cached data immediately.  Otherwise, calls the source endpoint → OpenAIRE → OpenAlex
    and stores results before responding.

    Args:
        pid:         Persistent identifier.  Without `endpoint`, must be a Tier 1 PID
                     (DOI, Handle, URN:NBN, ARK, ROR, ORCID).  With `endpoint`, a
                     `local_identifier` URI is also accepted.
        endpoint:    Named endpoint (from GET /api/endpoints) to use as the primary
                     source for Step 2.  When omitted the configured source endpoint is used.
        entity_type: Singular entity type hint ('service', 'organisation', …).  Used
                     to select the right client on the named endpoint.

    Returns:
        `{"pid": "...", "cached": bool, "data": {<SKG-IF JSON-LD>}}`

    Raises:
        400: PID format not recognised (only raised when no explicit endpoint is given).
        502: Enrichment pipeline failed (downstream API error or DB issue).
    """
    # Normalise the PID.  Tier 1 PIDs (DOI, Handle, ROR, ORCID, …) go through strict
    # validation.  Any https:// URI that fails Tier-1 validation is accepted as a
    # local_identifier — the enrichment pipeline will query all configured endpoints
    # for it.  Non-URL values that fail validation are rejected with HTTP 400.
    try:
        pid_type, pid_value = validate_and_normalise(pid)
    except ValueError as exc:
        if pid.startswith(("https://", "http://")):
            pid_type, pid_value = "local_identifier", pid
        elif not endpoint:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        else:
            pid_type, pid_value = "local_identifier", pid

    if cache_only:
        async with session.begin():
            obj = await lookup_by_pid(session, pid_type, pid_value)
        if obj is None:
            raise HTTPException(status_code=404, detail="Not enriched yet — use the Enrich button.")
        related = await _load_relationships(session, obj.id)
        return EnrichResponse(pid=pid_value, cached=True, data=build_json_ld(obj, related))

    try:
        source_obj, related, was_cached = await run_enrichment(
            pid=pid_value,
            session=session,
            source_endpoint=request.app.state.source_endpoint,
            scholexplorer_client=request.app.state.scholexplorer_client,
            openaire_client=request.app.state.openaire_client,
            openalex_client=request.app.state.openalex_client,
            endpoints=request.app.state.endpoints,
            force=force,
            endpoint_name=endpoint,
            local_id=local_id,
            entity_type=entity_type,
            enabled_sources=set(sources) if sources else None,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("Enrichment failed for PID %s: %s", pid_value, exc, exc_info=True)
        raise HTTPException(status_code=502, detail=f"Enrichment failed: {exc}") from exc

    json_ld = build_json_ld(source_obj, related)

    logger.info(
        "Enrichment complete",
        extra={"pid": pid_value, "cached": was_cached, "related_count": len(related)},
    )

    return EnrichResponse(pid=pid_value, cached=was_cached, data=json_ld)


@router.delete("/enrich")
async def delete_from_cache(
    pid: str,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Remove a record from the cache by PID.

    Deletes the DigitalObject and all its relationships (cascade).
    Returns 404 if the record is not in the cache.
    """
    try:
        pid_type, pid_value = validate_and_normalise(pid)
    except ValueError:
        if pid.startswith(("https://", "http://")):
            pid_type, pid_value = "local_identifier", pid
        else:
            pid_type, pid_value = "local_identifier", pid

    async with session.begin():
        obj = await lookup_by_pid(session, pid_type, pid_value)
        if obj is None:
            raise HTTPException(status_code=404, detail="Record not found in cache.")
        await session.execute(delete(DigitalObject).where(DigitalObject.id == obj.id))

    logger.info("Deleted from cache", extra={"pid": pid_value})
    return {"deleted": True, "pid": pid_value}

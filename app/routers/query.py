"""GET /api/query — browse and search remote SKG-IF API endpoints.

Forwards keyword/filter/pagination parameters to the selected upstream endpoint
and returns the `@graph` results plus pagination metadata.

Query parameters:
  endpoint    — endpoint name to query (default: first configured)
  entity_type — entity type, or "all" for first available (default: "all")
  keyword     — free-text keyword; mapped to the appropriate cf.search.* filter
  filter      — raw SKG-IF filter string; overrides keyword if both are provided
  page        — 1-based page number (default 1)
  page_size   — records per page (default 20, max 100)

GET /api/endpoints lists all configured endpoints and their served entity types.
This is consumed by the query UI to populate the endpoint and type dropdowns.

The endpoint is intentionally lightweight — it does not trigger enrichment.
Use /enrich?pid=... to enrich a specific record once you have its PID.
"""

import logging

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from app.config import settings
from app.services.enrichment import ENRICHMENT_SOURCES

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api")

_MAX_PAGE_SIZE = 100

# Priority order for entity_type="all": use the first client that is non-None.
_TYPE_PRIORITY = [
    "services", "products", "organisations", "persons",
    "venues", "topics", "grants", "datasources",
]

# Maps entity-type key → SKGIFEndpoint dataclass field name.
_ENTITY_TYPE_CLIENTS: dict[str, str] = {
    "products":      "products_client",
    "services":      "services_client",
    "organisations": "org_client",
    "persons":       "person_client",
    "venues":        "venue_client",
    "topics":        "topic_client",
    "grants":        "grant_client",
    "datasources":   "datasource_client",
}


class EnrichmentSourceInfo(BaseModel):
    name: str
    kind: str
    description: str
    applies_to: list[str]   # empty = all entity types
    requires_pid: str | None
    enabled_by_default: bool


class EndpointInfo(BaseModel):
    name: str
    entity_types: list[str]
    requires_filter: bool = False
    no_filter: bool = False
    docs_url: str | None = None
    resolve_agents: bool = False


class QueryResult(BaseModel):
    """Single node returned from the remote SKG-IF API.

    Fields are union of research-product (products) and service (ext-srv) schemas;
    only the fields present in the source record will be populated.
    """

    id: str | None = None
    title: str | None = None
    type: str | None = None
    publication_date: str | None = None
    identifiers: list[dict] = []
    contributors: list[dict] = []
    keywords: list[str] = []
    topics: list[dict] = []
    access: dict | None = None
    source_local_id: str | None = None
    website: str | None = None
    description: str | None = None  # first English description, for display
    raw: dict = {}


class QueryResponse(BaseModel):
    """Paginated query response from the remote SKG-IF API."""

    source: str           # endpoint name
    entity_type: str      # resolved entity type used for this query
    query_url: str | None # actual upstream URL that was called
    results: list[QueryResult]
    total: int | None
    page: int
    page_size: int


def _parse_node(node: dict) -> QueryResult:
    """Extract display fields from a raw SKG-IF @graph node.

    Handles both:
    - Research-product nodes (products): `titles` dict + `contributors`
    - Service nodes (ext-srv-style): flat `name` string + `descriptions` dict
    """
    # Flat `name` field (ext-srv API) takes priority; fall back to `titles` dict,
    # then `labels` dict (SKG-IF topics use labels: {"en": "...", "fr": "..."}).
    title: str | None = node.get("name") or node.get("title")
    if title is None:
        titles_raw = node.get("titles", {})
        if isinstance(titles_raw, dict):
            for lang in ("en", "eng"):
                if lang in titles_raw and titles_raw[lang]:
                    v = titles_raw[lang]
                    title = v[0] if isinstance(v, list) else v
                    break
            if title is None:
                for v in titles_raw.values():
                    title = v[0] if isinstance(v, list) else v
                    break
    if title is None:
        labels_raw = node.get("labels", {})
        if isinstance(labels_raw, dict):
            for lang in ("en", "eng"):
                if labels_raw.get(lang):
                    title = labels_raw[lang]
                    break
            if title is None:
                title = next(iter(labels_raw.values()), None)

    source_local_id = node.get("local_identifier") or node.get("localIdentifier")

    # Products use 'abstracts' (dcterms:abstract); services use 'descriptions'; flat fallback.
    description: str | None = None
    for field in ("descriptions", "abstracts"):
        descs_raw = node.get(field, {})
        if isinstance(descs_raw, dict):
            for lang in ("en", "eng"):
                if lang in descs_raw and descs_raw[lang]:
                    v = descs_raw[lang]
                    description = v[0] if isinstance(v, list) else v
                    break
        if description is not None:
            break
    if description is None:
        description = node.get("description")

    # Keywords: srv_keywords list (ext-srv) or keywords list (products).
    keywords_raw = node.get("srv_keywords") or node.get("keywords") or []
    keywords = [k for k in keywords_raw if isinstance(k, str)] if isinstance(keywords_raw, list) else []

    # Guard list[dict] fields against endpoints that return strings or other types in these lists.
    identifiers = [i for i in (node.get("identifiers") or []) if isinstance(i, dict)]
    contributors = [c for c in (node.get("contributors") or []) if isinstance(c, dict)]
    topics = [t for t in (node.get("topics") or []) if isinstance(t, dict)]
    access_raw = node.get("access")
    access = access_raw if isinstance(access_raw, dict) else None

    pub_date = node.get("dateIssued") or node.get("publicationDate")

    return QueryResult(
        id=node.get("@id"),
        title=title,
        type=node.get("entity_type") or node.get("type"),
        publication_date=str(pub_date) if pub_date is not None else None,
        identifiers=identifiers,
        contributors=contributors,
        keywords=keywords,
        topics=topics,
        access=access,
        source_local_id=str(source_local_id) if source_local_id is not None else None,
        website=str(node["website"]) if node.get("website") is not None else None,
        description=description,
        raw=node,
    )


@router.get("/endpoints", response_model=list[EndpointInfo])
async def list_endpoints(request: Request) -> list[EndpointInfo]:
    """Return configured SKG-IF endpoints and their served entity types.

    Entity types are listed in priority order (services first, then products, …).
    Used by the query UI to populate the endpoint and type dropdowns.
    """
    return [
        EndpointInfo(
            name=ep.name,
            entity_types=[
                etype for etype in _TYPE_PRIORITY
                if getattr(ep, _ENTITY_TYPE_CLIENTS[etype]) is not None
            ],
            requires_filter=ep.requires_filter,
            no_filter=ep.no_filter,
            docs_url=ep.docs_url,
            resolve_agents=ep.resolve_agents,
        )
        for ep in request.app.state.endpoints
    ]


@router.get("/sources", response_model=list[EnrichmentSourceInfo])
async def list_sources(
    entity_type: str | None = Query(
        default=None,
        description="Filter to sources applicable to this entity type (e.g. 'dataset', 'service').",
    ),
) -> list[EnrichmentSourceInfo]:
    """Return enrichment sources, optionally filtered by entity type.

    Use this to populate source toggle controls in the UI.  Sources are returned in
    canonical execution order (ascending order_rank).  Pass their ``name`` values in
    the ``?sources=`` parameter of GET /enrich to select a subset.
    """
    result = []
    for source in sorted(ENRICHMENT_SOURCES, key=lambda s: s.order_rank):
        if not source.show_in_ui:
            continue
        if entity_type and source.applies_to and entity_type not in source.applies_to:
            continue
        result.append(EnrichmentSourceInfo(
            name=source.name,
            kind=source.kind,
            description=source.description,
            applies_to=sorted(source.applies_to),
            requires_pid=source.requires_pid,
            enabled_by_default=source.enabled_by_default,
        ))
    return result


@router.get("/config")
async def ui_config() -> dict:
    """Return public UI configuration values.

    Used by the static HTML UIs to adapt to the deployment without hardcoding
    service-specific URLs.  No authentication required.
    """
    return {
        "service_name": settings.mess_service_name,
        "source_catalogue_url": settings.mess_source_catalogue_url,
    }


@router.get("/query", response_model=QueryResponse)
async def query_skg_if(
    request: Request,
    endpoint: str = Query(default="", description="Endpoint name; default: first configured"),
    entity_type: str = Query(default="all", description="Entity type or 'all' for first available"),
    keyword: str | None = Query(default=None, description="Keyword to search for"),
    filter: str | None = Query(  # noqa: A002
        default=None,
        description="Raw SKG-IF filter string, e.g. cf.search.name:UDPipe",
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=_MAX_PAGE_SIZE),
) -> QueryResponse:
    """Search or browse a remote SKG-IF API endpoint.

    Select the upstream endpoint by name (from GET /api/endpoints).
    Does not trigger enrichment — use /enrich?pid=... for that.

    Raises:
        404: Named endpoint not found.
        503: No endpoint configured, or endpoint does not serve the requested type.
        502: The upstream API returned an error or is unreachable.
    """
    all_endpoints = request.app.state.endpoints

    # Select endpoint by name, or default to first.
    if endpoint:
        ep = next((e for e in all_endpoints if e.name == endpoint), None)
        if ep is None:
            raise HTTPException(status_code=404, detail=f"Endpoint '{endpoint}' not found")
    else:
        ep = all_endpoints[0] if all_endpoints else None

    if ep is None:
        raise HTTPException(status_code=503, detail="No SKG-IF endpoint configured")

    # Resolve client from entity type.
    if entity_type == "all":
        client = None
        resolved_type = "unknown"
        for etype in _TYPE_PRIORITY:
            c = getattr(ep, _ENTITY_TYPE_CLIENTS[etype], None)
            if c is not None:
                client = c
                resolved_type = etype
                break
    else:
        field = _ENTITY_TYPE_CLIENTS.get(entity_type)
        client = getattr(ep, field, None) if field else None
        resolved_type = entity_type

    if client is None:
        raise HTTPException(
            status_code=503,
            detail=f"Endpoint '{ep.name}' does not serve entity type '{entity_type}'",
        )

    if ep.no_filter and (keyword or filter):
        raise HTTPException(
            status_code=400,
            detail=f"Endpoint '{ep.name}' does not support keyword or filter search — use bare listing only",
        )

    try:
        data = await client.search(
            keyword=keyword,
            filter_str=filter,
            page=page,
            page_size=page_size,
        )
    except Exception as exc:
        logger.error("SKG-IF query failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=502, detail=f"Query endpoint error: {exc}") from exc

    try:
        results = [_parse_node(n) for n in data["results"]]
    except Exception as exc:
        logger.error("Failed to parse response from '%s': %s", ep.name, exc, exc_info=True)
        raise HTTPException(status_code=502, detail=f"Failed to parse response from '{ep.name}': {exc}") from exc

    logger.info(
        "SKG-IF query served",
        extra={
            "endpoint": ep.name,
            "entity_type": resolved_type,
            "keyword": keyword,
            "filter": filter,
            "page": page,
            "page_size": page_size,
            "result_count": len(results),
        },
    )

    return QueryResponse(
        source=ep.name,
        entity_type=resolved_type,
        query_url=data.get("query_url"),
        results=results,
        total=data["total"],
        page=page,
        page_size=page_size,
    )

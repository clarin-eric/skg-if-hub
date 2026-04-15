"""GET /api/query — browse and search remote SKG-IF API endpoints.

Forwards keyword/filter/pagination parameters to the selected upstream endpoint
and returns the `@graph` results plus pagination metadata.

Query parameters:
  source    — which upstream API to query: `service` (default) or `cessda`
  keyword   — free-text keyword; mapped to the appropriate cf.search.* filter
  filter    — raw SKG-IF filter string; overrides `keyword` if both are provided
  page      — 1-based page number (default 1)
  page_size — records per page (default 20, max 100)

The endpoint is intentionally lightweight — it does not trigger enrichment.
Use `/enrich?pid=...` to enrich a specific record once you have its PID.
"""

import logging
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api")

_MAX_PAGE_SIZE = 100


class QueryResult(BaseModel):
    """Single node returned from the remote SKG-IF API.

    Fields are union of research-product (CESSDA) and service (ext-srv) schemas;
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

    source: str
    results: list[QueryResult]
    total: int | None
    page: int
    page_size: int


def _parse_node(node: dict) -> QueryResult:
    """Extract display fields from a raw SKG-IF @graph node.

    Handles both:
    - Research-product nodes (CESSDA-style): `titles` dict + `contributors`
    - Service nodes (ext-srv-style): flat `name` string + `descriptions` dict
    """
    # Flat `name` field (ext-srv API) takes priority; fall back to `titles` dict.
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

    source_local_id = node.get("local_identifier") or node.get("localIdentifier")

    # Extract first English description (ext-srv uses `descriptions` dict; others use `description`).
    description: str | None = None
    descs_raw = node.get("descriptions", {})
    if isinstance(descs_raw, dict):
        for lang in ("en", "eng"):
            if lang in descs_raw and descs_raw[lang]:
                v = descs_raw[lang]
                description = v[0] if isinstance(v, list) else v
                break
    if description is None:
        description = node.get("description")

    # Keywords: srv_keywords list (ext-srv) or keywords list (products).
    keywords = node.get("srv_keywords") or node.get("keywords") or []

    return QueryResult(
        id=node.get("@id"),
        title=title,
        type=node.get("entity_type") or node.get("type"),
        publication_date=node.get("dateIssued") or node.get("publicationDate"),
        identifiers=node.get("identifiers", []),
        contributors=node.get("contributors", []),
        keywords=keywords if isinstance(keywords, list) else [],
        topics=node.get("topics", []) or [],
        access=node.get("access"),
        source_local_id=source_local_id,
        website=node.get("website"),
        description=description,
        raw=node,
    )


@router.get("/query", response_model=QueryResponse)
async def query_skg_if(
    request: Request,
    source: Literal["service", "cessda", "organisation", "venue"] = Query(
        default="service",
        description=(
            "Which upstream API to query: "
            "`service` = Services (localhost:8002/services), "
            "`cessda` = CESSDA products API, "
            "`organisation` = Organisations (localhost:8002/organisations), "
            "`venue` = Venues (localhost:8002/venues)"
        ),
    ),
    keyword: str | None = Query(default=None, description="Keyword to search for"),
    filter: str | None = Query(  # noqa: A002
        default=None,
        description="Raw SKG-IF filter string, e.g. cf.search.name:UDPipe",
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=_MAX_PAGE_SIZE),
) -> QueryResponse:
    """Search or browse a remote SKG-IF API endpoint.

    Select the upstream with `source=service` (default) or `source=cessda`.
    Does not trigger enrichment — use `/enrich?pid=...` for that.

    Raises:
        502: The upstream API returned an error or is unreachable.
    """
    client_map = {
        "cessda": request.app.state.cessda_query_client,
        "organisation": request.app.state.org_query_client,
        "venue": request.app.state.venue_query_client,
    }
    query_client = client_map.get(source, request.app.state.query_client)

    try:
        data = await query_client.search(
            keyword=keyword,
            filter_str=filter,
            page=page,
            page_size=page_size,
        )
    except Exception as exc:
        logger.error("SKG-IF query failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=502, detail=f"Query endpoint error: {exc}") from exc

    results = [_parse_node(n) for n in data["results"]]

    logger.info(
        "SKG-IF query served",
        extra={
            "keyword": keyword,
            "filter": filter,
            "page": page,
            "page_size": page_size,
            "result_count": len(results),
        },
    )

    return QueryResponse(
        source=source,
        results=results,
        total=data["total"],
        page=page,
        page_size=page_size,
    )

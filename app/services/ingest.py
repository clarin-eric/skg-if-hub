"""Bulk ingest of SKG-IF entities from a configured SKG-IF endpoint.

Called by ``POST /admin/ingest``.  Pages through every entity type served by the
named endpoint and upserts each node as a ``DigitalObject`` with
``origin="endpoint_ingest"``.  No enrichment pipeline steps are triggered — this
is a pure SKG-IF-to-DB ingest.

Parsers per entity type:
- **products**   — full ``SourceEndpointClient.parse_product`` parser (extracts all
                   research-product fields).
- **services**   — ``_parse_service_node``: extracts name, merged keywords,
                   topics, access (is_free), source_local_id.
- **all others** — minimal parser (PIDs + title + object_type); dedicated parsers
                   for organisations, persons, venues, topics, grants, datasources
                   will be added separately.

Nodes without any extractable PIDs are skipped to avoid deduplication failures
(an empty PID array would match every existing row via the ``@>`` containment query).
"""

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.enrichment import _node_identifiers_to_pids, _store_related_products, upsert_digital_object
from app.services.skg_if_query import SKGIFEndpoint, SKGIFQueryClient
from app.services.source_endpoint import SourceEndpointClient

logger = logging.getLogger(__name__)

# Maps entity-type key (from ENTITY_TYPE_PATHS) to the object_type value stored in DB.
# Products are handled specially (object_type comes from the node's own `type` field).
_ENTITY_TYPE_TO_OBJECT_TYPE: dict[str, str] = {
    "services":      "service",
    "organisations": "organisation",
    "persons":       "person",
    "venues":        "venue",
    "topics":        "topic",
    "grants":        "grant",
    "datasources":   "datasource",
}

_PAGE_SIZE = 100


async def ingest_endpoint(
    endpoint_name: str,
    endpoints: list[SKGIFEndpoint],
    session: AsyncSession,
    entity_type: str | None = None,
) -> dict:
    """Bulk-ingest entities from a named SKG-IF endpoint into the database.

    Args:
        endpoint_name:  Must match the ``name`` field of one entry in ``endpoints``.
        endpoints:      List of configured ``SKGIFEndpoint`` instances (from app.state).
        session:        Active SQLAlchemy async session.
        entity_type:    If given, only ingest that entity type (e.g. ``"organisations"``).
                        If None, ingest all entity types served by this endpoint.

    Returns:
        A dict with ingestion counts per entity type, e.g.::

            {
                "endpoint": "skg-if-service-api",
                "ingested": {"organisations": 312, "services": 2519},
                "skipped":  {"organisations": 4},
            }

    Raises:
        ValueError: endpoint name not found, or entity_type not served by this endpoint.
    """
    endpoint = next((ep for ep in endpoints if ep.name == endpoint_name), None)
    if endpoint is None:
        raise ValueError(
            f"Endpoint '{endpoint_name}' not found. "
            f"Configured endpoints: {[ep.name for ep in endpoints]}"
        )

    # Build the list of (entity_type_key, client) pairs to process.
    client_map: dict[str, SKGIFQueryClient] = {
        "products":      endpoint.products_client,
        "services":      endpoint.services_client,
        "organisations": endpoint.org_client,
        "persons":       endpoint.person_client,
        "venues":        endpoint.venue_client,
        "topics":        endpoint.topic_client,
        "grants":        endpoint.grant_client,
        "datasources":   endpoint.datasource_client,
    }

    if entity_type is not None:
        if entity_type not in client_map:
            raise ValueError(
                f"Unknown entity type '{entity_type}'. "
                f"Known types: {list(client_map)}"
            )
        if client_map[entity_type] is None:
            raise ValueError(
                f"Endpoint '{endpoint_name}' does not serve entity type '{entity_type}'."
            )
        to_process = {entity_type: client_map[entity_type]}
    else:
        to_process = {k: v for k, v in client_map.items() if v is not None}

    ingested: dict[str, int] = {}
    skipped: dict[str, int] = {}

    for etype, client in to_process.items():
        count_in, count_skip = await _ingest_entity_type(session, etype, client, endpoint_name)
        ingested[etype] = count_in
        if count_skip:
            skipped[etype] = count_skip

    logger.info(
        "Endpoint ingest complete",
        extra={"endpoint": endpoint_name, "ingested": ingested, "skipped": skipped},
    )
    return {"endpoint": endpoint_name, "ingested": ingested, "skipped": skipped}


async def _ingest_entity_type(
    session: AsyncSession,
    entity_type: str,
    client: SKGIFQueryClient,
    endpoint_name: str,
) -> tuple[int, int]:
    """Page through all records of one entity type and upsert each node.

    Returns:
        (ingested_count, skipped_count)
    """
    ingested = 0
    skipped = 0
    page = 1

    while True:
        result = await client.search(page=page, page_size=_PAGE_SIZE)
        nodes = result.get("results", [])
        if not nodes:
            break

        async with session.begin_nested():
            for node in nodes:
                try:
                    fields = _parse_node(entity_type, node, endpoint_name)
                    if not fields:
                        skipped += 1
                        continue
                    obj = await upsert_digital_object(session, fields)
                    related_products = fields.get("related_products") or {}
                    if related_products:
                        await _store_related_products(session, obj, related_products)
                    ingested += 1
                except Exception as exc:
                    logger.warning(
                        "Ingest node failed",
                        extra={
                            "endpoint": endpoint_name,
                            "entity_type": entity_type,
                            "node_id": node.get("@id") or node.get("local_identifier"),
                            "error": str(exc),
                        },
                    )
                    skipped += 1

        total = result.get("total") or 0
        logger.info(
            "Ingest page complete",
            extra={
                "endpoint": endpoint_name,
                "entity_type": entity_type,
                "page": page,
                "page_ingested": len(nodes),
                "running_total": ingested,
                "api_total": total,
            },
        )

        if total and ingested + skipped >= total:
            break
        if len(nodes) < _PAGE_SIZE:
            break
        page += 1

    return ingested, skipped


def _parse_node(entity_type: str, node: dict, endpoint_name: str) -> dict | None:
    """Parse a single SKG-IF @graph node into fields for upsert_digital_object.

    Returns None if no PIDs can be extracted (node would not deduplicate safely).

    Dispatches to a dedicated parser per entity type where one exists:
    - products  → SourceEndpointClient.parse_product
    - services  → _parse_service_node
    All other types fall through to the minimal parser (PIDs + title + object_type).
    """
    if entity_type == "products":
        fields = SourceEndpointClient.parse_product(node)
        fields["origin"] = "endpoint_ingest"
        return fields if fields.get("pids") else None

    if entity_type == "services":
        return _parse_service_node(node, endpoint_name)

    # Minimal parser for remaining entity types.
    pids = _node_identifiers_to_pids(node)

    # Fallback: use local_identifier as a Tier 3 PID if no standard identifiers found.
    if not pids:
        local_id = node.get("local_identifier") or node.get("localIdentifier")
        if local_id:
            pids = [{"type": "local_identifier", "value": local_id, "origin": endpoint_name}]

    if not pids:
        logger.debug(
            "Skipping node without identifiers",
            extra={
                "endpoint": endpoint_name,
                "entity_type": entity_type,
                "node": node.get("@id") or node.get("name"),
            },
        )
        return None

    name = node.get("name") or node.get("title")

    return {
        "pids": pids,
        "object_type": _ENTITY_TYPE_TO_OBJECT_TYPE.get(entity_type, "other"),
        "title": name,
        "origin": "endpoint_ingest",
        "raw_responses": {endpoint_name: node},
    }


def _parse_service_node(node: dict, endpoint_name: str) -> dict | None:
    """Parse a SKG-IF Service node (ext-srv extension) into fields for upsert_digital_object.

    Extracts:
    - pids           — from ``identifiers`` (scheme-normalised); falls back to
                       ``local_identifier`` as a Tier 3 PID with ``origin=endpoint_name``.
    - title          — from flat ``name`` field.
    - keywords       — merged ``keywords`` + ``srv_keywords``, deduplicated, order
                       preserved (base keywords first, then srv_keywords appended).
    - topics         — from ``topics`` list (inline topic dicts as-is).
    - access         — ``{"is_free": true/false}`` when ``is_accessible_for_free``
                       is present; None otherwise.
    - source_local_id — from ``local_identifier``.

    All other ext-srv fields (website, descriptions, srv_life_cycle_status,
    srv_invocation_type, srv_audience_*, srv_availability_geographic,
    srv_venues, relevant_organisations) are preserved in ``raw_responses``
    and will be promoted to dedicated columns in a later migration.

    Returns None if no PIDs can be extracted.
    """
    pids = _node_identifiers_to_pids(node)

    local_id = node.get("local_identifier") or node.get("localIdentifier")
    if not pids and local_id:
        pids = [{"type": "local_identifier", "value": local_id, "origin": endpoint_name}]

    if not pids:
        logger.debug(
            "Skipping service node without identifiers",
            extra={"endpoint": endpoint_name, "node": node.get("name")},
        )
        return None

    # Merge base keywords and srv_keywords; deduplicate while preserving order.
    base_kws: list = node.get("keywords") or []
    srv_kws: list = node.get("srv_keywords") or []
    seen: set = set()
    keywords: list[str] = []
    for kw in (base_kws + srv_kws):
        if isinstance(kw, str) and kw not in seen:
            seen.add(kw)
            keywords.append(kw)

    access = None
    if "is_accessible_for_free" in node:
        access = {"is_free": bool(node["is_accessible_for_free"])}

    return {
        "pids": pids,
        "object_type": "service",
        "title": node.get("name"),
        "keywords": keywords or None,
        "topics": node.get("topics") or None,
        "access": access,
        "source_local_id": local_id,
        "origin": "endpoint_ingest",
        "raw_responses": {endpoint_name: node},
    }

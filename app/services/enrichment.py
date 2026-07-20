"""Enrichment orchestrator — coordinates all external API calls and DB upserts.

This is the core of MESS.  The main entry point is `run_enrichment`, which implements
the full enrichment pipeline for a single PID:

  1. Cache check  — if the PID is already in PostgreSQL and its `last_checked` is within
                    the TTL window, return cached data immediately (no external API calls).

  2. Source fetch — if not cached, fetch the primary metadata from the SKG-IF source
                    endpoint, including contributors (with ORCIDs if available), topics,
                    keywords, methods, and access rights.

  3. OpenAIRE enrichment of source — query OpenAIRE Graph by DOI to get: the dedup ID,
     all merged PIDs (expands the pids array), authors with ORCIDs, domain topics
     (Fields of Science, SDG), free-text keywords, funding projects (with funder name,
     grant code, jurisdiction), and access rights.

  4. Scholexplorer — loop over every DOI in the (now-expanded) source pids array,
     collecting all dataset<->publication links.  Each link is tagged with the source
     DOI that found it (`_found_via_doi` in raw_responses) so the user can trace
     which PID produced each related object.  `upsert_relationship` uses
     ON CONFLICT DO NOTHING so duplicate edges from multiple source DOIs are safe.
     For each discovered related object: upsert basic metadata.

  5. Source OpenAlex enrichment — citation counts and FWCI for the source object,
     queried with ALL DOIs in the expanded pids list (after Scholexplorer may have
     added more).  All per-DOI results are stored in raw_responses["_openalex_per_doi"]
     for provenance comparison; the highest citation count is used for `citation_count`.

  6. Related object OpenAlex enrichment — citation counts for every Scholexplorer-
     discovered related object that has a DOI.  Per-DOI results stored the same way.

  All of steps 2-6 run inside a single database transaction, committed atomically.

PostgreSQL JSONB note:
  PID lookups use the `@>` containment operator on the GIN-indexed `pids` JSONB column.
  SQLAlchemy sends the RHS as a VARCHAR string by default, which PostgreSQL rejects
  ("operator does not exist: jsonb @> character varying").  The fix is to explicitly
  cast the RHS to `JSONB` using `cast(..., JSONB)` -- see `lookup_by_pid` and
  `upsert_digital_object`.
"""

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from sqlalchemy import cast, select, text, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.digital_object import DigitalObject
from app.models.relationship import Relationship
from app.services.cache import is_fresh
from app.services.openaire import OpenAIREClient
from app.services.openalex import OpenAlexClient
from app.services.pid_validator import pid_to_json, validate_and_normalise
from app.services.scholexplorer import ScholexplorerClient
from app.services.skg_if_query import (
    CLIENT_FIELD_MAP,
    SINGULAR_TYPE_TO_CATEGORY,
    SKGIFEndpoint,
    SKGIFQueryClient,
)

logger = logging.getLogger(__name__)

# Maps plural entity category → singular object_type stored in DigitalObject.
_CATEGORY_TO_OBJECT_TYPE: dict[str, str] = {
    "services":      "service",
    "organisations": "organisation",
    "persons":       "person",
    "venues":        "venue",
    "products":      "dataset",
    "topics":        "topic",
    "grants":        "grant",
    "datasources":   "datasource",
}

# Full-URL prefix for PID types that are stored as resolver URLs in SKG-IF identifiers.
_PID_URL_PREFIX: dict[str, str] = {
    "ror":   "https://ror.org/",
    "orcid": "https://orcid.org/",
}


@dataclass
class EnrichmentContext:
    """Shared state and clients threaded through all enrichment source adapters."""
    endpoints: list["SKGIFEndpoint"]
    scholexplorer_client: "ScholexplorerClient"
    openaire_client: "OpenAIREClient"
    openalex_client: "OpenAlexClient"
    # Populated by the scholexplorer source; consumed by the openalex source.
    scholex_target_ids: set[int] = field(default_factory=set)
    # The enabled_sources set from the request (None = all enabled by default).
    # Agent resolution sources use this to distinguish "running by default" (check
    # per-endpoint resolve_agents config) from "explicitly requested by UI" (always run).
    explicit_sources: set[str] | None = None
    # Per-source field lists recording what was actually contributed this run.
    # Saved to raw_responses["_contributions"] after the enrichment transaction commits.
    contributions: dict[str, list[str]] = field(default_factory=dict)


# Mapping from SKG-IF related_products keys (snake_case) to hub relation type strings.
_RELATED_PRODUCTS_MAP: dict[str, str] = {
    "cites":              "Cites",
    "is_supplement_to":   "IsSupplementTo",
    "is_supplemented_by": "IsSupplementedBy",
    "references":         "References",
    "is_new_version_of":  "IsNewVersionOf",
    "is_part_of":         "IsPartOf",
    "has_part":           "HasPart",
    "is_derived_from":    "IsDerivedFrom",
    "is_source_of":       "IsSourceOf",
    "is_related_to":      "IsRelatedTo",
    "is_documented_by":   "IsDocumentedBy",
    "is_compiled_by":     "IsCompiledBy",
    "is_variant_form_of": "IsVariantFormOf",
    "is_obsoleted_by":    "IsObsoletedBy",
    "is_referenced_by":   "IsReferencedBy",
}


async def _store_related_products(
    session: AsyncSession, source_obj: DigitalObject, related_products: dict
) -> None:
    """Store relationships from a SKG-IF related_products dict.

    Creates a stub DigitalObject (origin='related_product') for each target local_identifier
    if not already present, and a Relationship row (provenance='source_endpoint').
    Stubs are excluded from Browse; they become graph nodes only until explicitly enriched.
    """
    for relation_key, target_ids in related_products.items():
        relation_type = _RELATED_PRODUCTS_MAP.get(relation_key, "IsRelatedTo")
        for target_id in (target_ids or []):
            if not target_id:
                continue
            target_obj = await upsert_digital_object(session, {
                "pids": [{"type": "local_identifier", "value": target_id}],
                "object_type": "other",
                "origin": "related_product",
                "raw_responses": {},
            })
            await upsert_relationship(
                session, source_obj.id, target_obj.id, relation_type, "source_endpoint"
            )


@dataclass
class EnrichmentSource:
    """Descriptor for one enrichment source in the pipeline.

    Sources run in fixed ``order_rank`` order; ``enabled_sources`` can skip but never
    reorder.  Ordering is load-bearing: OpenAIRE (rank 10) expands the DOI list and
    adds ORCIDs that agent_resolution (rank 15) and Scholexplorer (rank 20) then use.
    Disabling an earlier source may reduce what later sources can find.
    """
    name: str
    kind: str           # "external" | "skgif"
    description: str
    applies_to: frozenset[str]   # empty = applies to all entity types
    requires_pid: str | None     # PID type required in obj.pids; None = no requirement
    order_rank: int
    run: Any            # async (AsyncSession, DigitalObject, EnrichmentContext) -> None
    enabled_by_default: bool = True
    show_in_ui: bool = True   # False = still runs but is not surfaced as a UI toggle


async def lookup_by_pid(session: AsyncSession, pid_type: str, pid_value: str) -> DigitalObject | None:
    """Find a DigitalObject whose `pids` array contains the given PID.

    Uses the PostgreSQL `@>` (contains) operator on the GIN-indexed `pids` JSONB column.

    IMPORTANT -- parameter binding with asyncpg and JSONB:
      The RHS of `@>` must be a `cast(Python_list, JSONB)` -- NOT a JSON string.
      asyncpg (the async PostgreSQL driver) requires Python objects (dict/list) for
      JSONB-typed parameters and serializes them natively.  Passing a pre-serialized
      JSON string causes asyncpg to encode it as a JSONB text value, which breaks the
      `@>` containment check silently (no error, zero rows returned).

    Args:
        session:   Active SQLAlchemy async session.
        pid_type:  Normalised PID type string, e.g. "doi".
        pid_value: Normalised PID value, e.g. "10.1234/example".

    Returns:
        The matching DigitalObject, or None if not found.
    """
    pid_json = pid_to_json(pid_type, pid_value)
    result = await session.execute(
        select(DigitalObject).where(
            # Pass a Python list -- asyncpg serialises it to JSONB for the @> operator.
            # Do NOT convert to a JSON string here; that breaks JSONB parameter binding.
            DigitalObject.pids.op("@>")(cast([pid_json], JSONB))
        )
    )
    return result.scalar_one_or_none()


async def upsert_digital_object(session: AsyncSession, fields: dict) -> DigitalObject:
    """Insert a new DigitalObject or update an existing one matched by PID.

    Deduplication strategy:
      Iterates through each incoming PID and queries the `pids` JSONB column using
      `@>` containment.  The first match is used as the existing record to update.
      If no match is found, a new row is inserted.

    Merge behaviour on update:
      - `pids`: union of existing and incoming (no duplicates by type+value).
      - `raw_responses`: shallow merge (incoming keys overwrite matching existing keys).
      - All other metadata fields: updated only if the incoming value is not None
        (existing non-null values are never overwritten with None).

    Args:
        session: Active SQLAlchemy async session (must be inside a transaction).
        fields:  Dict of column values; see `DigitalObject` model for keys.

    Returns:
        The upserted DigitalObject (refreshed from DB after update/insert).
    """
    incoming_pids: list[dict] = fields.get("pids", [])
    existing: DigitalObject | None = None

    # Check each incoming PID against the database -- stop at the first match.
    # Use Python list (not JSON string) for asyncpg JSONB parameter binding -- see lookup_by_pid.
    for pid_dict in incoming_pids:
        result = await session.execute(
            select(DigitalObject).where(
                DigitalObject.pids.op("@>")(cast([pid_dict], JSONB))
            )
        )
        existing = result.scalar_one_or_none()
        if not existing and pid_dict.get("type") == "local_identifier" and "origin" in pid_dict:
            # Backward-compat: records stored before the origin field was introduced don't
            # have it in their pids array, so the full-dict @> check misses them. Fall back
            # to a type+value-only lookup so we merge rather than create a duplicate.
            stripped = {"type": pid_dict["type"], "value": pid_dict["value"]}
            result = await session.execute(
                select(DigitalObject).where(
                    DigitalObject.pids.op("@>")(cast([stripped], JSONB))
                )
            )
            existing = result.scalar_one_or_none()
        if existing:
            break

    if existing:
        # Merge PIDs: keep existing + add any new ones not already present.
        merged_pids = _merge_pids(existing.pids or [], incoming_pids)
        # Merge external_ids: deduplicated by source, incoming value wins.
        merged_external_ids = _merge_external_ids(
            existing.external_ids or [], fields.get("external_ids", [])
        )
        # Merge raw responses: shallow dict merge (incoming wins on key conflicts).
        merged_raw = {**(existing.raw_responses or {}), **fields.get("raw_responses", {})}

        update_fields = {
            "pids": merged_pids,
            "external_ids": merged_external_ids,
            "raw_responses": merged_raw,
            "last_checked": datetime.now(UTC),
        }
        # Only overwrite metadata fields if the incoming value is not None --
        # richer data from the source endpoint should not be replaced by a
        # sparse Scholexplorer record.
        for col in (
            "object_type",
            "title", "titles", "creators", "keywords", "topics", "projects", "access", "methods",
            "source_local_id", "publication_date", "citation_count", "fwci",
        ):
            val = fields.get(col)
            if val is None:
                continue
            if col == "object_type":
                # Never downgrade to a vaguer type: specific > "other" > None.
                if _type_quality(val) > _type_quality(existing.object_type):
                    update_fields[col] = val
            else:
                update_fields[col] = val

        await session.execute(
            update(DigitalObject)
            .where(DigitalObject.id == existing.id)
            .values(**update_fields)
        )
        await session.flush()
        await session.refresh(existing)
        return existing

    # No existing record matched -- insert a new row.
    obj = DigitalObject(
        pids=incoming_pids,
        external_ids=fields.get("external_ids", []),
        object_type=fields.get("object_type") or "unknown",
        title=fields.get("title"),
        titles=fields.get("titles"),
        creators=fields.get("creators"),
        keywords=fields.get("keywords"),
        topics=fields.get("topics"),
        projects=fields.get("projects"),
        access=fields.get("access"),
        methods=fields.get("methods"),
        source_local_id=fields.get("source_local_id"),
        publication_date=fields.get("publication_date"),
        citation_count=fields.get("citation_count"),
        fwci=fields.get("fwci"),
        origin=fields.get("origin", "other"),
        raw_responses=fields.get("raw_responses", {}),
    )
    session.add(obj)
    await session.flush()
    return obj


async def upsert_relationship(
    session: AsyncSession,
    source_id: int,
    target_id: int,
    relation_type: str,
    provenance: str,
) -> None:
    """Insert a relationship edge, silently ignoring duplicates.

    Uses `ON CONFLICT DO NOTHING` on the unique constraint
    `(source_id, target_id, relation_type)`, so calling this multiple times with the
    same arguments is safe and idempotent.

    Args:
        session:       Active SQLAlchemy async session.
        source_id:     ID of the source DigitalObject (the enriched dataset).
        target_id:     ID of the target DigitalObject (related publication/software/dataset).
        relation_type: Scholix relation type string, e.g. "Cites".
        provenance:    Which API asserted this edge, e.g. "scholexplorer".
    """
    await session.execute(
        text(
            """
            INSERT INTO relationship (source_id, target_id, relation_type, provenance, created_at)
            VALUES (:source_id, :target_id, :relation_type, :provenance, now())
            ON CONFLICT (source_id, target_id, relation_type) DO NOTHING
            """
        ),
        {
            "source_id": source_id,
            "target_id": target_id,
            "relation_type": relation_type,
            "provenance": provenance,
        },
    )


async def run_enrichment(
    pid: str,
    session: AsyncSession,
    source_endpoint: SKGIFEndpoint | None,
    scholexplorer_client: ScholexplorerClient,
    openaire_client: OpenAIREClient,
    openalex_client: OpenAlexClient,
    endpoints: list[SKGIFEndpoint] | None = None,
    force: bool = False,
    endpoint_name: str | None = None,
    local_id: str | None = None,
    entity_type: str | None = None,
    enabled_sources: set[str] | None = None,
) -> tuple[DigitalObject, list[tuple[DigitalObject, Relationship]], bool]:
    """Run the full enrichment pipeline for a PID.

    This function implements the complete MESS workflow (see module docstring).
    All DB writes happen inside a single `session.begin()` transaction.

    Args:
        pid:                   Normalised PID value (already validated by caller),
                               or a local_identifier URI when endpoint_name is given.
        session:               SQLAlchemy async session (provided by FastAPI dependency).
        source_endpoint:       SKGIFEndpoint marked is_source=True; its products_client
                               is used for PID-based lookup.  May be None (stub mode).
        scholexplorer_client:  Scholexplorer v3 client.
        openaire_client:       OpenAIRE Graph API client.
        openalex_client:       OpenAlex client.
        endpoint_name:         Named endpoint to use for Step 2 fetch (bypasses source_endpoint).
        local_id:              The endpoint's own local_identifier for the record (from the
                               query UI).  Tried before PID filter when endpoint_name is set.
        entity_type:           Singular entity type hint, e.g. "service", "organisation".
                               Used to select the right client on the named endpoint.

    Returns:
        Tuple of:
          - source_obj:  The DigitalObject for the requested PID.
          - related:     List of (DigitalObject, Relationship) pairs for related objects.
          - was_cached:  True if the result was served from the PostgreSQL cache.
    """
    # When endpoint_name is given, local_identifier values are allowed (bypasses strict validation).
    if endpoint_name:
        try:
            pid_type, pid_value = validate_and_normalise(pid)
        except ValueError:
            pid_type, pid_value = "local_identifier", pid
    else:
        pid_type, pid_value = validate_and_normalise(pid)

    async with session.begin():
        # -- Step 1: Cache check --------------------------------------------------
        source_obj = await lookup_by_pid(session, pid_type, pid_value)

        if not force and source_obj and is_fresh(source_obj.last_checked, settings.mess_cache_ttl_hours):
            related = await _load_relationships(session, source_obj.id)
            return source_obj, related, True

        # -- Step 2: Fetch from source endpoint -----------------------------------
        # Use the caller-supplied local_id, or fall back to the one stored from a
        # prior enrichment — so force re-enrichment from the browse page also uses it.
        if not local_id and source_obj and source_obj.source_local_id:
            local_id = source_obj.source_local_id

        _new_ep_origin: str | None = None  # set below if we create a new record in step 2
        if source_obj is None:
            if endpoint_name and pid_type != "local_identifier":
                # Explicit endpoint named for a Tier-1 PID: fetch from that endpoint only.
                # Try local_identifier first (endpoint's own key, always reliable), then
                # fall back to PID filter.  Raise LookupError if neither returns data so
                # the caller gets HTTP 404 rather than a silent empty stub.
                named_ep = next((e for e in (endpoints or []) if e.name == endpoint_name), None)
                category = SINGULAR_TYPE_TO_CATEGORY.get(entity_type or "", "products")
                field = CLIENT_FIELD_MAP.get(category, "products_client")
                src_client = getattr(named_ep, field, None) if named_ep else None

                node = None
                if src_client:
                    if local_id:
                        try:
                            node = await src_client.lookup_by_local_identifier(local_id)
                        except Exception as exc:
                            logger.debug(
                                "local_id lookup failed on named endpoint",
                                extra={"ep": endpoint_name, "local_id": local_id, "error": str(exc)},
                            )
                    else:
                        try:
                            if pid_type == "handle":
                                # services endpoints typically don't support identifiers.id filter;
                                # lookup_by_handle tries identifiers.value with multiple prefixes.
                                node = await src_client.lookup_by_handle(pid_value)
                            else:
                                node = await src_client.fetch_by_pid(pid_value, pid_type=pid_type)
                        except (httpx.HTTPStatusError, httpx.TimeoutException) as exc:
                            logger.debug(
                                "PID filter lookup failed on named endpoint",
                                extra={"ep": endpoint_name, "pid": pid_value, "error": str(exc)},
                            )

                if node:
                    fields = src_client.parse_product(node, endpoint_name=endpoint_name)
                    pid_entry = pid_to_json(pid_type, pid_value)
                    if pid_entry not in fields["pids"]:
                        fields["pids"].append(pid_entry)
                else:
                    raise LookupError(
                        f"Record not found on endpoint '{endpoint_name}' "
                        f"({'local_id=' + repr(local_id) if local_id else 'pid=' + repr(pid_value)})"
                    )
            elif pid_type == "local_identifier":
                # local_identifier without a named endpoint: probe all configured endpoints.
                # Each endpoint's client is selected by entity_type hint (or services→products
                # priority order).  First endpoint that recognises the URI wins; silence on
                # no-match (unknown local_identifier is not an error).
                node = None
                matched_client = None
                matched_ep_name = None
                category = SINGULAR_TYPE_TO_CATEGORY.get(entity_type or "", None)
                # If a named endpoint was given, try it first; then fall through to the rest.
                all_eps = list(endpoints or [])
                if endpoint_name:
                    all_eps.sort(key=lambda e: 0 if e.name == endpoint_name else 1)
                for ep in all_eps:
                    if category:
                        client_field = CLIENT_FIELD_MAP.get(category)
                        ep_client = getattr(ep, client_field, None) if client_field else None
                        candidates = [ep_client] if ep_client else []
                    else:
                        # No entity_type hint: try all clients this endpoint has, priority order.
                        candidates = [
                            getattr(ep, CLIENT_FIELD_MAP[t], None)
                            for t in (
                                "services", "organisations", "persons", "products",
                                "venues", "topics", "grants", "datasources",
                            )
                            if getattr(ep, CLIENT_FIELD_MAP[t], None) is not None
                        ]
                    for ep_client in candidates:
                        try:
                            node = await ep_client.lookup_by_local_identifier(pid_value)
                        except Exception as exc:
                            logger.debug(
                                "local_identifier lookup failed",
                                extra={"ep": ep.name, "pid": pid_value, "error": str(exc)},
                            )
                            node = None
                        if node:
                            matched_client = ep_client
                            matched_ep_name = ep.name
                            break
                    if node:
                        break

                if node and matched_client:
                    fields = matched_client.parse_product(node, endpoint_name=matched_ep_name)
                    pid_entry = pid_to_json(pid_type, pid_value)
                    if pid_entry not in fields["pids"]:
                        fields["pids"].append(pid_entry)
                else:
                    fields = {
                        "pids": [pid_to_json(pid_type, pid_value)],
                        "object_type": entity_type or None,
                        "origin": matched_ep_name or "skg_endpoint",
                        "raw_responses": {},
                    }
            else:
                # Query ALL configured endpoints that support PID filtering and collect
                # every match.  Source endpoint goes first; no_filter and requires_filter
                # endpoints are excluded (they don't support PID-based lookup).
                # Endpoints that return 400/422/500 don't support this filter syntax
                # and are silently skipped.
                probe_endpoints = []
                if source_endpoint and source_endpoint.products_client:
                    probe_endpoints.append(source_endpoint)
                for ep in (endpoints or []):
                    if (ep is not source_endpoint
                            and not ep.requires_filter
                            and not ep.no_filter
                            and ep.products_client):
                        probe_endpoints.append(ep)

                matches: list[tuple] = []
                for ep in probe_endpoints:
                    try:
                        data = await ep.products_client.fetch_by_pid(pid_value, pid_type=pid_type)
                    except httpx.HTTPStatusError as exc:
                        if exc.response.status_code in (400, 422, 500):
                            logger.debug(
                                "Endpoint does not support PID filter — skipping",
                                extra={"ep": ep.name, "status": exc.response.status_code},
                            )
                            continue
                        raise
                    except httpx.TimeoutException:
                        logger.debug(
                            "Endpoint timed out on PID filter — skipping",
                            extra={"ep": ep.name},
                        )
                        continue
                    if data:
                        matches.append((ep, data))

                if matches:
                    primary_ep, primary_node = matches[0]
                    fields = primary_ep.products_client.parse_product(primary_node, endpoint_name=primary_ep.name)
                    pid_entry = pid_to_json(pid_type, pid_value)
                    if pid_entry not in fields["pids"]:
                        fields["pids"].append(pid_entry)
                    # Additional endpoints: merge PIDs and store raw data under endpoint name.
                    for ep, node in matches[1:]:
                        fields["raw_responses"][ep.name] = node
                        extra = ep.products_client.parse_product(node, endpoint_name=ep.name)
                        fields["pids"] = _merge_pids(fields["pids"], extra["pids"])
                        logger.info(
                            "Additional SKG-IF endpoint contributed data",
                            extra={"ep": ep.name, "pid": pid_value},
                        )
                else:
                    fields = {
                        "pids": [pid_to_json(pid_type, pid_value)],
                        "object_type": None,
                        "origin": "skg_endpoint",
                        "raw_responses": {},
                    }
            _new_ep_origin = fields["origin"]
            source_obj = await upsert_digital_object(session, fields)
            related_products = fields.get("related_products") or {}
            if related_products:
                await _store_related_products(session, source_obj, related_products)

        # Persist the local_id from this call as a fallback for future re-enrichment.
        # parse_product already sets source_local_id from the node's own local_identifier;
        # this only fires when the fetched node didn't carry one.
        if local_id and not source_obj.source_local_id:
            await session.execute(
                update(DigitalObject)
                .where(DigitalObject.id == source_obj.id)
                .values(source_local_id=local_id)
            )
            await session.flush()
            await session.refresh(source_obj)

        # When a user explicitly enriches an object that was previously stored as a
        # related/discovered entity, update its origin to reflect the enrichment source.
        # Discovery origins are overwritten; endpoint-name origins are left as-is.
        _DISCOVERY_ORIGINS = {
            "scholexplorer", "openaire", "openalex", "query_endpoint",
            "agent_resolution", "endpoint_ingest", "related_product",
        }
        if source_obj.origin in _DISCOVERY_ORIGINS:
            await session.execute(
                update(DigitalObject)
                .where(DigitalObject.id == source_obj.id)
                .values(origin=_new_ep_origin or "skg_endpoint")
            )
            await session.flush()
            await session.refresh(source_obj)

        # -- Step 2.5: PID-based fallback lookup across configured endpoints -------
        # Each endpoint declares which PID types it indexes via `indexed_pids`
        # (pid_type → plural entity category).  When the incoming PID type appears
        # in an endpoint's `indexed_pids`, that endpoint's corresponding client is
        # queried.  The lookup method is selected by PID type (not per-endpoint):
        #   handle → lookup_by_handle (tries multiple prefix forms)
        #   doi    → lookup_by_identifier with bare then https://doi.org/ form
        #   ror/orcid → lookup_by_identifier with full resolver URL
        #   other  → lookup_by_identifier with bare value
        # First endpoint that returns a record wins; remaining endpoints are skipped.
        # Also runs on force re-enrichment to refresh stale query_endpoint nodes.
        if source_obj.title is None or force:
            for ep in (endpoints or []):
                category = ep.indexed_pids.get(pid_type)
                if not category:
                    continue
                ep_field = CLIENT_FIELD_MAP.get(category)
                ep_client = getattr(ep, ep_field, None) if ep_field else None
                if not ep_client:
                    continue
                object_type = _CATEGORY_TO_OBJECT_TYPE.get(category, category.rstrip("s"))
                found = await _lookup_via_indexed_pid(
                    session, source_obj, pid_value, pid_type, ep_client,
                    object_type=object_type, endpoint_name=ep.name,
                )
                if found:
                    break

        # -- Steps 3–6: Enrichment sources (entity-type-driven, ordered) ----------
        # Each source declares which entity types it applies to and what PID type
        # (if any) it requires.  Sources run in fixed canonical order; enabled_sources
        # can skip but never reorder.  Ordering is load-bearing: OpenAIRE (rank 10)
        # expands the DOI list and adds ORCIDs that later sources consume.
        ctx = EnrichmentContext(
            endpoints=endpoints or [],
            scholexplorer_client=scholexplorer_client,
            openaire_client=openaire_client,
            openalex_client=openalex_client,
            explicit_sources=enabled_sources,
        )
        for source in _applicable_sources(source_obj, enabled_sources):
            logger.debug(
                "Running enrichment source",
                extra={"source": source.name, "object_id": source_obj.id},
            )
            try:
                await source.run(session, source_obj, ctx)
                await session.refresh(source_obj)
            except Exception as exc:
                logger.warning(
                    "Enrichment source failed",
                    extra={"source": source.name, "object_id": source_obj.id, "error": str(exc)},
                )

        # Persist per-source contribution tracking so the UI can show what each source
        # actually contributed this run (dynamic tooltip content).
        if ctx.contributions:
            raw = dict(source_obj.raw_responses or {})
            raw["_contributions"] = ctx.contributions
            await session.execute(
                update(DigitalObject)
                .where(DigitalObject.id == source_obj.id)
                .values(raw_responses=raw)
            )
            await session.flush()
            await session.refresh(source_obj)

    # Transaction committed -- reload the source object and its relationships.
    await session.refresh(source_obj)
    related = await _load_relationships(session, source_obj.id)
    return source_obj, related, False


async def _lookup_via_indexed_pid(
    session: AsyncSession,
    obj: DigitalObject,
    pid_value: str,
    pid_type: str,
    client: SKGIFQueryClient,
    object_type: str,
    endpoint_name: str,
) -> bool:
    """Dispatch a Step 2.5 fallback lookup to the right method for the given PID type.

    Returns True if a record was found and the object was updated.
    """
    if pid_type == "handle":
        return await _enrich_stub_from_query_endpoint(
            session, obj, pid_value, client,
            object_type=object_type, lookup_fn="handle", endpoint_name=endpoint_name,
        )
    if pid_type == "doi":
        found = await _enrich_stub_from_query_endpoint(
            session, obj, pid_value, client,
            object_type=object_type, lookup_fn="identifier", endpoint_name=endpoint_name,
        )
        if not found:
            found = await _enrich_stub_from_query_endpoint(
                session, obj, f"https://doi.org/{pid_value}", client,
                object_type=object_type, lookup_fn="identifier", endpoint_name=endpoint_name,
            )
        return found
    # ROR, ORCID: stored as full resolver URLs in identifiers.value.
    prefix = _PID_URL_PREFIX.get(pid_type, "")
    lookup_value = f"{prefix}{pid_value}" if prefix else pid_value
    return await _enrich_stub_from_query_endpoint(
        session, obj, lookup_value, client,
        object_type=object_type, lookup_fn="identifier", endpoint_name=endpoint_name,
    )


async def _enrich_stub_from_query_endpoint(
    session: AsyncSession,
    obj: DigitalObject,
    lookup_value: str,
    query_client: SKGIFQueryClient,
    object_type: str = "service",
    lookup_fn: str = "handle",
    endpoint_name: str = "",
) -> bool:
    """Returns True if a matching record was found and the object was updated."""
    """Backfill name and object type for a stub from a Services API endpoint.

    Args:
        lookup_value:  The value to search for.  For handles this is the bare
                       handle (``11471/521.1.1``); for ROR this is the full URL
                       (``https://ror.org/01gybvy13``).
        query_client:  The ``SKGIFQueryClient`` instance for the target endpoint.
        object_type:   Value to store in ``DigitalObject.object_type``.
        lookup_fn:     ``"handle"`` uses ``lookup_by_handle`` (tries multiple
                       prefix forms); ``"identifier"`` uses ``lookup_by_identifier``
                       (exact ``identifiers.value`` match).
    """
    try:
        if lookup_fn == "handle":
            node = await query_client.lookup_by_handle(lookup_value)
        else:
            node = await query_client.lookup_by_identifier("", lookup_value)
    except Exception as exc:
        logger.warning(
            "Query endpoint lookup failed",
            extra={"object_id": obj.id, "value": lookup_value, "error": str(exc)},
        )
        return False

    if not node:
        return False

    name = node.get("name")
    if not name:
        return False

    updates: dict = {
        "title": name,
        "object_type": object_type,
        "raw_responses": {
            **(obj.raw_responses or {}),
            "query_endpoint": node,
            **( {"_query_endpoint_name": endpoint_name} if endpoint_name else {} ),
        },
    }

    # Extract structured fields so they appear in the API response and DB index.
    # srv_keywords is the ext-srv field name; keywords is the generic fallback.
    kws = node.get("srv_keywords") or node.get("keywords")
    if isinstance(kws, list) and kws:
        updates["keywords"] = kws

    topics_raw = node.get("topics")
    if isinstance(topics_raw, list) and topics_raw:
        updates["topics"] = topics_raw
    await session.execute(
        update(DigitalObject).where(DigitalObject.id == obj.id).values(**updates)
    )
    await session.flush()
    logger.info(
        "Backfilled name from query endpoint",
        extra={"object_id": obj.id, "value": lookup_value, "entity_name": name, "type": object_type},
    )
    return True


async def _resolve_service_entity_links(
    session: AsyncSession,
    source_obj: DigitalObject,
    qe_node: dict,
    org_query_client: SKGIFQueryClient | None = None,
    venue_query_client: SKGIFQueryClient | None = None,
    endpoint_name: str = "",
) -> None:
    """Resolve all organisation and venue links from a Services API node.

    ServiceServiceAPI is the authoritative source for all entity types it manages.
    Org refs in the service node may be either:
      - an inline dict  → entity was delivered inline by ServiceServiceAPI
                          (``embedding=true`` on the service lookup); use directly.
      - a string IRI    → ``local_identifier`` reference; look up via the
                          ``/organisations`` endpoint (``org_query_client``).
                          Falls back to a minimal IRI-derived stub when no client
                          is configured or the record is not found.

    Relation types per field:
      - ``srv_has_hosting_organisation``    → ``HasHostingOrganisation``
      - ``srv_has_research_infrastructure`` → ``HasResearchInfrastructure``
      - ``relevant_organisations``          → ``HasOrganisation`` (generic fallback)
      - ``srv_venues``                      → ``HasVenue``

    ``upsert_relationship`` is idempotent so re-running is safe.
    """
    for field, rel_type in (
        ("srv_has_hosting_organisation",    "HasHostingOrganisation"),
        ("srv_has_research_infrastructure", "HasResearchInfrastructure"),
        ("relevant_organisations",          "HasOrganisation"),
    ):
        for ref in (qe_node.get(field) or []):
            await _resolve_org_ref(session, source_obj, ref, rel_type,
                                   org_query_client=org_query_client,
                                   endpoint_name=endpoint_name)

    if venue_query_client:
        for ref in (qe_node.get("srv_venues") or []):
            await _resolve_venue_ref(session, source_obj, ref, venue_query_client,
                                     endpoint_name=endpoint_name)


async def _resolve_org_ref(
    session: AsyncSession,
    source_obj: DigitalObject,
    ref: str | dict,
    relation_type: str,
    org_query_client: SKGIFQueryClient | None = None,
    endpoint_name: str = "",
) -> None:
    """Upsert an organisation from a service node ref, then link it.

    ServiceServiceAPI is the authoritative source.  Refs come in two forms:

    - ``dict``   — inline entity already delivered by ServiceServiceAPI via
                   ``embedding=true``; used directly as an efficient shortcut.
                   Stored with ``origin="embedded_entity"`` and
                   ``raw_responses["_embedded_from"]`` set to the source
                   service's ``local_identifier`` so the provenance is clear.
    - ``str``    — ``local_identifier`` IRI; resolved via ``/organisations``
                   (``org_query_client``).  Falls back to a minimal IRI-derived
                   stub when no client is configured or the record is not found.

    Local IRIs are stored as Tier 3 PIDs:
    ``{"type": "local_identifier", "value": "<iri>", "origin": endpoint_name}``.
    Deduplication is keyed on (type, value, origin) — the same IRI from two
    different endpoints represents two distinct entities.
    """
    # Determine the local_identifier of the containing service for provenance.
    service_lid = (source_obj.raw_responses or {}).get("query_endpoint", {}).get("local_identifier")

    if isinstance(ref, dict):
        # Inline entity from ServiceServiceAPI embedded response.
        node = ref
        name = node.get("name")
        pids = _node_identifiers_to_pids(node)
        # Always include the node's local_identifier as an additional local PID so that
        # upsert_digital_object can match an existing record that was stored under the
        # sandbox IRI before external identifiers were available.
        node_lid = node.get("local_identifier")
        if node_lid and node_lid.startswith("http") and "/ror.org/" not in node_lid:
            local_pid = {"type": "local_identifier", "value": node_lid, "origin": endpoint_name}
            if not any(p.get("value") == node_lid for p in pids):
                pids = [local_pid] + pids
        if not pids:
            if node_lid and "/ror.org/" in node_lid:
                pids = [{"type": "ror", "value": node_lid.rstrip("/").rsplit("/", 1)[-1]}]
            elif node_lid:
                pids = [{"type": "local_identifier", "value": node_lid, "origin": endpoint_name}]
        if not pids:
            return
        raw = {"query_endpoint": node, "_embedded_from": service_lid or source_obj.source_local_id}
        origin = "embedded_entity"

    elif isinstance(ref, str):
        node = None
        name = None

        # Primary path: ask ServiceServiceAPI's /organisations endpoint.
        if org_query_client:
            try:
                node = await org_query_client.lookup_by_local_identifier(ref)
                if not node and "/ror.org/" in ref:
                    node = await org_query_client.lookup_by_identifier("", ref)
            except Exception as exc:
                logger.warning(
                    "Org lookup failed",
                    extra={"ref": ref, "source_id": source_obj.id, "error": str(exc)},
                )

        if node:
            name = node.get("name")
            pids = _node_identifiers_to_pids(node)
            if not pids and node.get("local_identifier"):
                lid = node["local_identifier"]
                if "/ror.org/" in lid:
                    pids = [{"type": "ror", "value": lid.rstrip("/").rsplit("/", 1)[-1]}]
                else:
                    pids = [{"type": "local_identifier", "value": lid, "origin": endpoint_name}]
            # Also include the original ref as a Tier 3 PID so that upsert_digital_object
            # can find any existing record keyed on that sandbox IRI and merge the two
            # records together (rather than creating a duplicate with only the ROR PID).
            if ref.startswith("http") and "/ror.org/" not in ref:
                local_pid = {"type": "local_identifier", "value": ref, "origin": endpoint_name}
                if not any(p.get("value") == ref for p in pids):
                    pids = [local_pid] + pids
        else:
            # Fallback: build a minimal stub from the IRI alone.
            if "/ror.org/" in ref:
                pids = [{"type": "ror", "value": ref.rstrip("/").rsplit("/", 1)[-1]}]
            elif ref.startswith("http"):
                pids = [{"type": "local_identifier", "value": ref, "origin": endpoint_name}]
            else:
                return

        if not pids:
            return
        raw = {"query_endpoint": node} if node else {}
        origin = "query_endpoint"

    else:
        return

    org_obj = await upsert_digital_object(session, {
        "pids": pids,
        "object_type": "organisation",
        "title": name,
        "origin": origin,
        "raw_responses": raw,
    })
    await upsert_relationship(session, source_obj.id, org_obj.id, relation_type, "query_endpoint")
    logger.info(
        "Resolved organisation link",
        extra={"source_id": source_obj.id, "org_id": org_obj.id,
               "entity_name": name, "rel": relation_type, "origin": origin},
    )


async def _resolve_venue_ref(
    session: AsyncSession,
    source_obj: DigitalObject,
    ref: str,
    venue_query_client: SKGIFQueryClient,
    endpoint_name: str = "",
) -> None:
    """Look up a single venue ref, upsert it, and create a HasVenue relationship."""
    if not isinstance(ref, str):
        return
    try:
        node = await venue_query_client.lookup_by_local_identifier(ref)
        if not node:
            node = await venue_query_client.lookup_by_identifier("", ref)
    except Exception as exc:
        logger.warning(
            "Venue lookup failed",
            extra={"ref": ref, "source_id": source_obj.id, "error": str(exc)},
        )
        return

    if not node:
        logger.debug("Venue not found in query endpoint", extra={"ref": ref})
        return

    name = node.get("name")
    pids = _node_identifiers_to_pids(node)
    if not pids and node.get("local_identifier"):
        pids = [{"type": "local_identifier", "value": node["local_identifier"], "origin": endpoint_name}]

    venue_obj = await upsert_digital_object(session, {
        "pids": pids,
        "object_type": "venue",
        "title": name,
        "origin": "query_endpoint",
        "raw_responses": {"query_endpoint": node},
    })
    await upsert_relationship(session, source_obj.id, venue_obj.id, "HasVenue", "query_endpoint")
    logger.info(
        "Resolved venue link",
        extra={"source_id": source_obj.id, "venue_id": venue_obj.id, "entity_name": name},
    )


async def _resolve_agents(
    session: AsyncSession,
    source_obj: DigitalObject,
    person_clients: list[SKGIFQueryClient] | None = None,
    envelope_endpoint: str | None = None,
) -> None:
    """Resolve Person agents from the source object's creators JSONB field.

    For each creator that carries an ``orcid`` key (bare ORCID, e.g.
    ``0000-0001-2345-6789``), this function:

    1. Queries each configured registry's ``/persons`` endpoint in turn using the
       ``identifiers.id`` suffix-match filter to backfill richer metadata (family
       name, given name).  Stops at the first registry that has the record.
    2. Upserts a ``DigitalObject`` with ``object_type="person"`` and
       ``pids=[{"type": "orcid", "value": bare_orcid}]``.  The ORCID is the
       deduplication key so re-running is safe.
    3. Creates a ``HasContributor`` relationship from the source object to the person.

    Runs after OpenAIRE enrichment (step 3) so that ORCIDs discovered through
    OpenAIRE are included.  Skips creators without an ORCID — name-only entries
    cannot be reliably deduplicated.
    """
    for creator in (source_obj.creators or []):
        orcid = creator.get("orcid")
        if not orcid:
            continue
        name = creator.get("name")

        node: dict | None = None
        for client in (person_clients or []):
            try:
                node = await client.lookup_by_bare_id(orcid)
                if node:
                    break  # first registry that knows this person wins
            except Exception as exc:
                logger.debug(
                    "Person lookup failed",
                    extra={"orcid": orcid, "source_id": source_obj.id, "error": str(exc)},
                )

        # Prefer the persons endpoint name when we don't already have one.
        if node and not name:
            name = (
                node.get("name")
                or " ".join(filter(None, [node.get("given_name"), node.get("family_name")]))
                or None
            )

        raw: dict = {}
        if envelope_endpoint and creator:
            raw[envelope_endpoint] = creator
        if node:
            raw["query_endpoint"] = node
        person_obj = await upsert_digital_object(session, {
            "pids": [{"type": "orcid", "value": orcid}],
            "object_type": "person",
            "title": name,
            "origin": "agent_resolution",
            "raw_responses": raw,
        })
        await upsert_relationship(
            session, source_obj.id, person_obj.id, "HasContributor", "agent_resolution"
        )
        logger.info(
            "Resolved contributor link",
            extra={"source_id": source_obj.id, "person_id": person_obj.id, "orcid": orcid},
        )


def _node_identifiers_to_pids(node: dict) -> list[dict]:
    """Convert a Services API node's identifiers list to normalised internal PID dicts.

    Applies `validate_and_normalise` so values like ``https://ror.org/0576by029``
    are stored as ``{"type": "ror", "value": "0576by029"}`` — consistent with PIDs
    created through other code paths, ensuring PID-based deduplication works.
    Falls back to the raw scheme/value when the normaliser cannot handle a value.
    """
    pids = []
    for id_entry in (node.get("identifiers") or []):
        value = (id_entry.get("value") or "").strip()
        if not value:
            continue
        try:
            pid_type, pid_value = validate_and_normalise(value)
            pids.append({"type": pid_type, "value": pid_value})
        except Exception:
            scheme = (id_entry.get("scheme") or "unknown").lower()
            pids.append({"type": scheme, "value": value})
    return pids


async def _load_relationships(
    session: AsyncSession, source_id: int
) -> list[tuple[DigitalObject, Relationship]]:
    """Load all outgoing relationships and their target objects for a source DigitalObject.

    Returns a list of (target_object, relationship_edge) pairs, ordered by DB insertion.
    """
    result = await session.execute(
        select(DigitalObject, Relationship)
        .join(Relationship, Relationship.target_id == DigitalObject.id)
        .where(Relationship.source_id == source_id)
    )
    return list(result.all())


async def _enrich_source_with_openaire(
    session: AsyncSession, obj: DigitalObject, client: OpenAIREClient
) -> list[str] | None:
    """Query OpenAIRE by DOI, merge extra PIDs, dedup ID, and metadata into the source object.

    Tries each DOI in the object's pids list and stops at the first successful hit.
    Merges incoming pids and external_ids rather than overwriting them.
    """
    for doi in _get_all_dois(obj):
        try:
            product = await client.fetch_by_doi(doi)
        except Exception as exc:
            logger.warning(
                "Enrichment sub-task failed",
                extra={"object_id": obj.id, "source": "openaire", "error": str(exc)},
            )
            continue

        if not product:
            continue

        updates = client.parse_product(product)

        # Record which fields were actually found in this response.
        _found: list[str] = []
        if updates.get("creators"):     _found.append("creators")
        if updates.get("topics"):       _found.append("topics")
        if updates.get("keywords"):     _found.append("keywords")
        if updates.get("projects"):     _found.append("projects")
        if updates.get("access"):       _found.append("access")
        if updates.get("pids"):         _found.append("additional PIDs")
        if updates.get("external_ids"): _found.append("dedup ID")

        # Merge PIDs and external_ids rather than overwriting.
        updates["pids"] = _merge_pids(obj.pids or [], updates.get("pids", []))
        updates["external_ids"] = _merge_external_ids(
            obj.external_ids or [], updates.get("external_ids", [])
        )
        # Merge creators: add OpenAIRE authors (with ORCIDs) alongside source_endpoint
        # contributors.  Deduplicates by ORCID first, then by name.
        if updates.get("creators"):
            updates["creators"] = _merge_creators(obj.creators, updates["creators"])
        # Merge projects: union by project ID so re-enrichment is idempotent.
        if updates.get("projects"):
            updates["projects"] = _merge_projects(obj.projects or [], updates["projects"])
        # Detect clashes: fields where OpenAIRE provides a specific value that
        # differs from an existing non-null value on the source object.
        # Clashes are stored for UI display (amber badge) but do NOT overwrite.
        clashes: dict = {}
        for field, existing_val in (
            ("object_type", obj.object_type),
            ("access",      (obj.access or {}).get("type")),
        ):
            incoming_val = updates.get(field)
            if field == "access":
                incoming_val = (incoming_val or {}).get("type") if isinstance(incoming_val, dict) else None
            if (incoming_val and existing_val
                    and incoming_val != existing_val
                    and incoming_val != "other"):
                clashes[field] = {"existing": existing_val, "incoming": incoming_val, "source": "openaire"}
                # Don't overwrite — keep existing value.
                updates.pop(field, None)

        merged_raw = {**(obj.raw_responses or {}), "openaire": product}
        if clashes:
            existing_clashes = (obj.raw_responses or {}).get("_clashes", {})
            merged_raw["_clashes"] = {**existing_clashes, **clashes}
        updates["raw_responses"] = merged_raw

        await session.execute(
            update(DigitalObject).where(DigitalObject.id == obj.id).values(**updates)
        )
        await session.flush()
        await session.refresh(obj)
        return _found  # stop at first DOI that returns a result


async def _enrich_openalex(
    session: AsyncSession, obj: DigitalObject, client: OpenAlexClient
) -> None:
    """Fetch OpenAlex citation metrics for `obj`, trying all DOIs in its pids list.

    Datasets often have multiple DOIs (different versions, deposits, or aliases).
    OpenAlex may only index some of them, and different DOIs can have different
    citation counts.  We try every DOI and:
    - Keep the result with the highest citation count for `citation_count` / `fwci`.
    - Store ALL per-DOI results in raw_responses["_openalex_per_doi"] so the user
      can compare citation counts across DOIs (provenance transparency).
    - Record which DOI produced the winning result in raw_responses["_openalex_best_doi"].
    """
    best_work: dict | None = None
    best_citations: int = -1
    best_doi: str | None = None
    per_doi_results: dict[str, dict] = {}

    for doi in _get_all_dois(obj):
        work = await client.fetch_by_doi(doi)
        if work:
            citations = work.get("cited_by_count") or 0
            per_doi_results[doi] = {
                "cited_by_count": citations,
                "fwci": work.get("fwci"),
                "id": work.get("id"),
            }
            if citations > best_citations:
                best_citations = citations
                best_work = work
                best_doi = doi
            logger.debug(
                "OpenAlex DOI hit",
                extra={"object_id": obj.id, "doi": doi, "citations": citations},
            )

    if not best_work:
        return None

    updates = client.parse_work(best_work)
    _found: list[str] = []
    if updates.get("citation_count") is not None: _found.append("citation count")
    if updates.get("fwci") is not None:           _found.append("FWCI")
    merged_raw = {
        **(obj.raw_responses or {}),
        "openalex": best_work,
        "_openalex_per_doi": per_doi_results,
        "_openalex_best_doi": best_doi,
    }
    updates["raw_responses"] = merged_raw
    # Merge external_ids so the openalex entry doesn't overwrite existing entries
    # (e.g. an openaire ID already stored from the OpenAIRE enrichment step).
    updates["external_ids"] = _merge_external_ids(
        obj.external_ids or [], updates.get("external_ids", [])
    )
    await session.execute(
        update(DigitalObject).where(DigitalObject.id == obj.id).values(**updates)
    )
    return _found


def _get_all_dois(obj: DigitalObject) -> list[str]:
    """Return all DOI values from an object's PID list (deduped, in order).

    Datasets frequently have multiple DOIs -- different versions, repository deposits,
    or publisher aliases.  Used by `_enrich_openalex` to try each DOI until the best
    OpenAlex match is found.
    """
    seen: set[str] = set()
    dois: list[str] = []
    for pid in obj.pids or []:
        if pid.get("type", "").lower() == "doi":
            val = pid["value"]
            if val not in seen:
                seen.add(val)
                dois.append(val)
    return dois


def _get_external_id(obj: DigitalObject, source: str) -> str | None:
    """Return the ID string for a given source from an object's external_ids list.

    Args:
        obj:    DigitalObject whose `external_ids` to search.
        source: Source system name, e.g. "openaire" or "openalex".

    Returns:
        The ID string for that source, or None if not present.
    """
    for entry in (obj.external_ids or []):
        if entry.get("source") == source:
            return entry.get("id")
    return None


def _merge_external_ids(existing: list[dict], incoming: list[dict]) -> list[dict]:
    """Union two external_ids lists, deduplicating by source.

    The `source` field is the dedup key -- only one entry per source is kept,
    and incoming values overwrite existing ones for the same source.

    Args:
        existing: Current `external_ids` list from the DB.
        incoming: New entries to merge in.

    Returns:
        Merged list with one entry per source, preserving order of first appearance.
    """
    merged: dict[str, str] = {e["source"]: e["id"] for e in existing}
    for e in incoming:
        if e.get("source") and e.get("id"):
            merged[e["source"]] = e["id"]
    return [{"source": s, "id": i} for s, i in merged.items()]


def _merge_creators(
    existing: list[dict] | None, incoming: list[dict] | None
) -> list[dict] | None:
    """Union two creator lists, deduplicating by ORCID first, then by name.

    SKG-IF contribution objects (entity_type="contributor", no name/orcid) are
    treated as nameless stubs.  If all existing entries are stubs, incoming fully
    replaces them — OpenAIRE's named list is always more useful for display.
    If some existing entries do have names/ORCIDs, they are preserved and incoming
    entries are appended only when they introduce a new ORCID or name.
    """
    if not incoming:
        return existing
    if not existing:
        return incoming
    # Filter stubs (SKG-IF contribution objects with no displayable identity).
    named_existing = [c for c in existing if c.get("name") or c.get("orcid")]
    if not named_existing:
        return incoming
    seen_orcids: set[str] = {c["orcid"] for c in named_existing if c.get("orcid")}
    seen_names: set[str] = {c.get("name", "").lower() for c in named_existing}
    merged = list(named_existing)
    for c in incoming:
        orcid = c.get("orcid")
        name = c.get("name", "").lower()
        if orcid and orcid in seen_orcids:
            continue
        if not orcid and name and name in seen_names:
            continue
        merged.append(c)
        if orcid:
            seen_orcids.add(orcid)
        if name:
            seen_names.add(name)
    return merged


def _merge_projects(existing: list[dict], incoming: list[dict]) -> list[dict]:
    """Union two project lists, deduplicating by project `id`.

    Incoming values overwrite existing entries for the same project ID so that
    richer metadata (e.g. funder details added in a later enrichment pass) takes
    precedence.
    """
    merged: dict[str, dict] = {p["id"]: p for p in existing if p.get("id")}
    for p in incoming:
        if p.get("id"):
            merged[p["id"]] = p
    return list(merged.values())


def _type_quality(t: str | None) -> int:
    """Return a quality rank for an object_type value.

    Used to prevent downgrading a specific type to a vaguer one during upsert.
    A higher rank wins: specific types (2) > "other" (1) > None/unknown/non-standard (0).
    "product" is treated as non-standard (rank 0) so it gets upgraded to a valid SKG-IF type.
    """
    if t is None or t in ("unknown", "product"):
        return 0
    if t == "other":
        return 1
    return 2


def _merge_pids(existing: list[dict], incoming: list[dict]) -> list[dict]:
    """Union two PID lists, deduplicating by scope.

    global-scope PIDs: dedup key is (type, value).  Type is lowercased so PIDs from
    different ingestion paths (e.g. "DOI" vs "doi") are treated as identical.

    local-scope PIDs (local_identifier): dedup key is (type, value, origin) — same
    IRI from two endpoints is two distinct entities.  The ``origin`` field is preserved.

    Unregistered type strings are treated as global (preserves old behaviour for
    pass-through scheme names that arrive from external APIs).

    Preserves ordering: existing PIDs come first, new ones are appended.
    """
    from app.schemas.pid import get_scheme

    def _is_local(t: str) -> bool:
        scheme = get_scheme(t)
        return scheme is not None and scheme.scope == "local"

    def _normalise(p: dict) -> dict:
        t = p["type"].lower()
        if _is_local(t):
            return {"type": t, "value": p["value"], "origin": p.get("origin", "")}
        return {"type": t, "value": p["value"]}

    def _key(p: dict) -> tuple:
        t = p["type"].lower()
        if _is_local(t):
            return (t, p["value"], p.get("origin", ""))
        return (t, p["value"])

    normalised = [_normalise(p) for p in existing]
    seen = {_key(p) for p in normalised}
    merged = list(normalised)
    for p in incoming:
        k = _key(p)
        if k not in seen:
            merged.append(_normalise(p))
            seen.add(k)
    return merged


# ---------------------------------------------------------------------------
# Enrichment source adapter functions
# ---------------------------------------------------------------------------

async def _run_service_links(
    session: AsyncSession, obj: DigitalObject, ctx: EnrichmentContext
) -> None:
    """Resolve organisation and venue links from a Services API record."""
    qe = (obj.raw_responses or {}).get("query_endpoint")
    if not qe or not ctx.endpoints:
        return
    for ep in ctx.endpoints:
        if ep.org_client or ep.venue_client:
            await _resolve_service_entity_links(
                session, obj, qe,
                org_query_client=ep.org_client,
                venue_query_client=ep.venue_client,
                endpoint_name=ep.name,
            )


async def _run_openaire(
    session: AsyncSession, obj: DigitalObject, ctx: EnrichmentContext
) -> None:
    """Enrich with OpenAIRE Graph API (PIDs, ORCIDs, projects, access)."""
    found = await _enrich_source_with_openaire(session, obj, ctx.openaire_client)
    if found:
        ctx.contributions["openaire"] = found


def _agents_enabled(obj: DigitalObject, ctx: EnrichmentContext, source_name: str) -> bool:
    """Return True if agent resolution should run for this object.

    Explicit UI selection (sources=agent_resolution or sources=org_resolution) overrides
    the per-endpoint resolve_agents config flag.  When running by default (explicit_sources
    is None, meaning all sources), only proceed for endpoints that opted in.
    """
    if ctx.explicit_sources is not None and source_name in ctx.explicit_sources:
        return True
    endpoint = next((ep for ep in ctx.endpoints if ep.name == obj.origin), None)
    return endpoint is not None and endpoint.resolve_agents


async def _run_agent_resolution(
    session: AsyncSession, obj: DigitalObject, ctx: EnrichmentContext
) -> None:
    """Resolve Person entities from creator ORCIDs via configured SKG-IF endpoints."""
    if not _agents_enabled(obj, ctx, "agent_resolution"):
        return
    person_clients = [ep.person_client for ep in ctx.endpoints if ep.person_client]
    await _resolve_agents(session, obj, person_clients=person_clients, envelope_endpoint=obj.origin)


async def _run_org_resolution(
    session: AsyncSession, obj: DigitalObject, ctx: EnrichmentContext
) -> None:
    """Resolve Organisation entities from relevant_organisations ROR identifiers.

    Reads the relevant_organisations list from the raw endpoint node stored under
    obj.origin in raw_responses.  For each entry that carries a ROR identifier,
    upserts an Organisation DigitalObject and a HasOrganisation relationship.
    Entries without a ROR are skipped — no stable cross-source dedup key.
    """
    if not _agents_enabled(obj, ctx, "org_resolution"):
        return
    ep_node = (obj.raw_responses or {}).get(obj.origin or "", {}) or {}
    relevant_orgs = ep_node.get("relevant_organisations") or []
    for org_entry in relevant_orgs:
        if not isinstance(org_entry, dict):
            continue
        pids = _node_identifiers_to_pids(org_entry)
        ror_pids = [p for p in pids if p["type"] == "ror"]
        if not ror_pids:
            continue  # no stable dedup key
        name = org_entry.get("name")
        org_obj = await upsert_digital_object(session, {
            "pids": pids,
            "object_type": "organisation",
            "title": name,
            "origin": "agent_resolution",
            "raw_responses": {obj.origin: org_entry} if obj.origin else {},
        })
        await upsert_relationship(
            session, obj.id, org_obj.id, "HasOrganisation", "agent_resolution"
        )
        logger.info(
            "Resolved organisation link",
            extra={"source_id": obj.id, "org_id": org_obj.id, "ror": ror_pids[0]["value"]},
        )


async def _run_scholexplorer(
    session: AsyncSession, obj: DigitalObject, ctx: EnrichmentContext
) -> None:
    """Discover dataset↔publication links via Scholexplorer for all DOIs."""
    _before = len(ctx.scholex_target_ids)
    for doi in _get_all_dois(obj):
        links = await ctx.scholexplorer_client.find_links(doi)
        logger.info(
            "Scholexplorer links found",
            extra={"doi": doi, "count": len(links)},
        )
        for link in links:
            parsed = ctx.scholexplorer_client.parse_link(link)
            if not parsed:
                continue
            try:
                target_fields = parsed["target"]
                target_fields["raw_responses"]["_found_via_doi"] = doi
                target_obj = await upsert_digital_object(session, target_fields)
                await upsert_relationship(
                    session, obj.id, target_obj.id, parsed["relation_type"], "scholexplorer"
                )
                ctx.scholex_target_ids.add(target_obj.id)
            except Exception as exc:
                logger.warning(
                    "process_link failed",
                    extra={"error": str(exc), "doi": doi},
                )
    _n = len(ctx.scholex_target_ids) - _before
    if _n:
        ctx.contributions["scholexplorer"] = [f"{_n} related product link{'s' if _n != 1 else ''}"]


async def _run_openalex(
    session: AsyncSession, obj: DigitalObject, ctx: EnrichmentContext
) -> None:
    """Fetch OpenAlex citation metrics for the source and Scholexplorer-discovered objects."""
    if _get_all_dois(obj):
        try:
            found = await _enrich_openalex(session, obj, ctx.openalex_client)
            if found:
                ctx.contributions["openalex"] = found
        except Exception as exc:
            logger.warning(
                "Enrichment sub-task failed",
                extra={"object_id": obj.id, "source": "openalex", "error": str(exc)},
            )

    enriched_ids: set[int] = set()
    for target_id in ctx.scholex_target_ids:
        result = await session.execute(
            select(DigitalObject).where(DigitalObject.id == target_id)
        )
        target_obj = result.scalar_one_or_none()
        if target_obj and target_obj.id not in enriched_ids and _get_all_dois(target_obj):
            try:
                await _enrich_openalex(session, target_obj, ctx.openalex_client)
                enriched_ids.add(target_obj.id)
            except Exception as exc:
                logger.warning(
                    "process_link failed",
                    extra={"error": str(exc), "object_id": target_obj.id},
                )


# ---------------------------------------------------------------------------
# Source registry
# ---------------------------------------------------------------------------

_PRODUCT_TYPES = frozenset({"dataset", "publication", "software", "other"})

ENRICHMENT_SOURCES: list[EnrichmentSource] = [
    EnrichmentSource(
        name="skgif_service_links",
        kind="skgif",
        description="Resolve organisation/venue links from service records via configured SKG-IF endpoints",
        applies_to=frozenset({"service"}),
        requires_pid=None,
        order_rank=5,
        run=_run_service_links,
        show_in_ui=False,
    ),
    EnrichmentSource(
        name="openaire",
        kind="external",
        description="OpenAIRE Graph API — expands PIDs, adds ORCIDs, funding projects, access",
        applies_to=_PRODUCT_TYPES,
        requires_pid="doi",
        order_rank=10,
        run=_run_openaire,
    ),
    EnrichmentSource(
        name="agent_resolution",
        kind="skgif",
        description="Resolve Person entities from creator ORCIDs (controlled by resolve_agents per endpoint)",
        applies_to=frozenset(),
        requires_pid=None,
        order_rank=15,
        run=_run_agent_resolution,
    ),
    EnrichmentSource(
        name="org_resolution",
        kind="skgif",
        description="Resolve Organisation entities from relevant_organisations ROR identifiers (controlled by resolve_agents per endpoint)",
        applies_to=frozenset(),
        requires_pid=None,
        order_rank=16,
        run=_run_org_resolution,
    ),
    EnrichmentSource(
        name="scholexplorer",
        kind="external",
        description="Scholexplorer — dataset↔publication link discovery via Scholix",
        applies_to=_PRODUCT_TYPES,
        requires_pid="doi",
        order_rank=20,
        run=_run_scholexplorer,
    ),
    EnrichmentSource(
        name="openalex",
        kind="external",
        description="OpenAlex — citation counts and FWCI for source and Scholexplorer-found objects",
        applies_to=_PRODUCT_TYPES,
        requires_pid="doi",
        order_rank=30,
        run=_run_openalex,
    ),
]


def _has_pid_type(obj: DigitalObject, pid_type: str) -> bool:
    """Return True if obj.pids contains at least one PID of the given type."""
    return any(p.get("type") == pid_type for p in (obj.pids or []))


def _applicable_sources(
    obj: DigitalObject, enabled_sources: set[str] | None
) -> list[EnrichmentSource]:
    """Return enrichment sources applicable to obj, in canonical order.

    Filters by enabled_sources name set, entity-type applicability, and required PID
    presence.  Always returns sources sorted by ascending order_rank.
    """
    result = []
    for source in sorted(ENRICHMENT_SOURCES, key=lambda s: s.order_rank):
        if enabled_sources is not None and source.name not in enabled_sources:
            continue
        if source.applies_to and obj.object_type not in source.applies_to:
            continue
        if source.requires_pid and not _has_pid_type(obj, source.requires_pid):
            continue
        result.append(source)
    return result

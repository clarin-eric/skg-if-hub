"""Client for querying a generic SKG-IF-compatible API endpoint.

Used by the enrichment pipeline and the `/api/query` router to browse and search
remote SKG-IF endpoints.

``SKGIFEndpoint`` models one SKG-IF-compliant API instance.  Any such API may serve
any subset of the eight SKG-IF entity types; clients are only created for entity
types whose URL is configured.  See ``main.py`` for how endpoints are built from
``MESS_ENDPOINTS`` config.

Standard SKG-IF entity type paths (used when ``base_url`` is given):
  /products      — Research Products (datasets, publications, software)
  /services      — Services (SKG-IF ext-srv extension)
  /organisations — Organisations
  /persons       — Persons
  /venues        — Venues
  /topics        — Topics
  /grants        — Grants
  /datasources   — Data Sources

Note: /topics, /grants, /datasources path names follow the SKG-IF naming convention
but may not yet be implemented in all endpoints.  Missing paths are handled
gracefully (queries return empty results).
"""

import logging
from dataclasses import dataclass, field

import httpx

from app.services.http_utils import request_with_backoff

logger = logging.getLogger(__name__)

# Maps entity-type key names (used in config and dataclass) to their standard
# SKG-IF API path segments.
ENTITY_TYPE_PATHS: dict[str, str] = {
    "products":     "/products",
    "services":     "/services",
    "organisations": "/organisations",
    "persons":      "/persons",
    "venues":       "/venues",
    "topics":       "/topics",
    "grants":       "/grants",
    "datasources":  "/datasources",
}

# keyword_filter_key defaults per entity type (overridable per endpoint in config).
ENTITY_TYPE_FILTER_KEYS: dict[str, str] = {
    "products":     "cf.search.title",   # research product titles
    "services":     "cf.search.name",
    "organisations": "cf.search.name",
    "persons":      "cf.search.name",
    "venues":       "cf.search.name",
    "topics":       "cf.search.name",
    "grants":       "cf.search.name",
    "datasources":  "cf.search.name",
}


_DEFAULT_PID_FILTER = "filter=identifiers.id:{pid}"

# Maps plural entity-type category → SKGIFEndpoint field name.
CLIENT_FIELD_MAP: dict[str, str] = {
    "products":      "products_client",
    "services":      "services_client",
    "organisations": "org_client",
    "persons":       "person_client",
    "venues":        "venue_client",
    "topics":        "topic_client",
    "grants":        "grant_client",
    "datasources":   "datasource_client",
}

# Maps singular SKG-IF entity type names to plural category (for client field lookup).
SINGULAR_TYPE_TO_CATEGORY: dict[str, str] = {
    "dataset": "products", "publication": "products", "software": "products", "other": "products",
    "service": "services",
    "organisation": "organisations",
    "person": "persons",
    "venue": "venues",
    "topic": "topics",
    "grant": "grants",
    "datasource": "datasources",
}


@dataclass
class SKGIFEndpoint:
    """A configured SKG-IF-compliant API instance.

    Any SKG-IF endpoint may serve any subset of the eight entity types.  A client
    is only present for entity types whose URL was explicitly configured (either via
    ``base_url`` expansion or a per-type ``*_url`` key).  ``None`` means the endpoint
    does not serve that entity type — callers skip it silently.

    Multiple endpoints may be configured (``MESS_ENDPOINTS``); the hub queries all
    of them for each entity type and deduplicates results by stable PID.

    ``is_source`` marks the endpoint used as the primary enrichment source (the one
    whose ``products_client`` is used for PID-based lookup in the enrichment pipeline).
    ``pid_filter`` is the query-string template for that lookup (``{pid}`` is substituted).
    """

    name: str
    is_source: bool = False
    requires_filter: bool = False  # endpoint returns 500 without a filter= param (e.g. OpenAIRE)
    pid_filter: str = _DEFAULT_PID_FILTER
    # Maps PID type → plural entity category for Step 2.5 fallback lookups.
    # e.g. {"handle": "services", "doi": "services", "ror": "organisations", "orcid": "persons"}
    # Empty = no PID-based fallback lookup for this endpoint.
    indexed_pids: dict[str, str] = field(default_factory=dict)
    products_client:    "SKGIFQueryClient | None" = field(default=None)
    services_client:    "SKGIFQueryClient | None" = field(default=None)
    org_client:         "SKGIFQueryClient | None" = field(default=None)
    person_client:      "SKGIFQueryClient | None" = field(default=None)
    venue_client:       "SKGIFQueryClient | None" = field(default=None)
    topic_client:       "SKGIFQueryClient | None" = field(default=None)
    grant_client:       "SKGIFQueryClient | None" = field(default=None)
    datasource_client:  "SKGIFQueryClient | None" = field(default=None)


class SKGIFQueryClient:
    """Searches and browses a SKG-IF-compatible API endpoint.

    Args:
        client:              Shared httpx.AsyncClient (connection-pooled).
        endpoint_url:        Full URL of the API list endpoint.
        keyword_filter_key:  The `cf.search.*` key used to map a plain keyword
                             to a filter expression.  Defaults to `cf.search.name`
                             (correct for the ext-srv Service API).  Use
                             `cf.search.title` for SKG-IF products endpoints.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        endpoint_url: str,
        keyword_filter_key: str = "cf.search.name",
        pid_filter: str = _DEFAULT_PID_FILTER,
        page_size_param: str = "page_size",
    ) -> None:
        self._client = client
        self._endpoint_url = endpoint_url
        self._keyword_filter_key = keyword_filter_key
        self._pid_filter = pid_filter
        self._page_size_param = page_size_param

    async def search(
        self,
        *,
        keyword: str | None = None,
        filter_str: str | None = None,
        page: int = 1,
        page_size: int = 20,
        embedding: bool = False,
    ) -> dict:
        """Query the remote SKG-IF API and return normalised results.

        At most one of `keyword` and `filter_str` should be supplied:
        - `keyword`    — mapped to `filter={keyword_filter_key}:{keyword}`
        - `filter_str` — passed through verbatim as the `filter` query param
        - Neither      — returns a paginated listing of all records

        Returns a dict:
          {
            "results":   [<node dict>, ...],  # raw nodes from @graph
            "total":     <int or None>,       # total count if the API provides it
            "page":      <int>,
            "page_size": <int>,
          }
        """
        params: dict[str, str | int | bool] = {
            "page": page,
            self._page_size_param: page_size,
        }
        if embedding:
            params["embedding"] = "true"

        if filter_str:
            params["filter"] = filter_str
        elif keyword:
            params["filter"] = f"{self._keyword_filter_key}:{keyword}"

        logger.info(
            "Querying SKG-IF endpoint",
            extra={"url": self._endpoint_url, "params": params},
        )

        response = await request_with_backoff(
            lambda: self._client.get(self._endpoint_url, params=params)
        )

        # 404 / 501 on a list endpoint means "this type has no records or is not
        # implemented here" — treat as empty rather than propagating an error.
        # This is common when base_url expansion creates a URL for an entity type
        # the endpoint doesn't serve (e.g. /datasources on a services-only API).
        if response.status_code in (404, 501):
            logger.debug(
                "Endpoint returned %d — treating as empty",
                response.status_code,
                extra={"url": self._endpoint_url},
            )
            return {
                "results": [],
                "total": 0,
                "page": page,
                "page_size": page_size,
                "query_url": str(response.request.url),
            }

        response.raise_for_status()

        data = response.json()
        graph = data.get("@graph", [])

        # Both the ext-srv API and the CESSDA products API follow the core SKG-IF
        # Meta schema: pagination total is at meta.part_of.total_items.
        meta = data.get("meta", {})
        total = (
            meta.get("part_of", {}).get("total_items")
            or data.get("total")
            or data.get("totalResults")
            or None
        )

        return {
            "results": graph,
            "total": total,
            "page": page,
            "page_size": page_size,
            "query_url": str(response.request.url),
        }

    async def lookup_by_identifier(self, scheme: str, value: str) -> dict | None:
        """Find a record by an exact identifier value.

        Uses ``filter=identifiers.value:{value}``.  Returns the first matching
        ``@graph`` node, or ``None``.
        """
        result = await self.search(
            filter_str=f"identifiers.value:{value}",
            page_size=1,
        )
        return result["results"][0] if result["results"] else None

    async def lookup_by_local_identifier(self, local_id: str) -> dict | None:
        """Find a record whose ``local_identifier`` matches the given URI.

        First tries ``filter=local_identifier:{local_id}`` (supported by the Services
        endpoint).  If the endpoint rejects that filter with a 4xx error, falls back to
        a full-page scan checking ``local_identifier`` in the raw ``@graph`` nodes — this
        is expensive and only used for endpoints (e.g. /organisations) that don't expose
        ``local_identifier`` as a filterable field.
        """
        import httpx  # already imported at module level via request_with_backoff
        try:
            result = await self.search(
                filter_str=f"local_identifier:{local_id}",
                page_size=1,
            )
            return result["results"][0] if result["results"] else None
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (400, 422):
                raise
            # Filter not supported — fall through to scan below.

        # Scan in pages until we find a matching local_identifier.
        page = 1
        while True:
            result = await self.search(page=page, page_size=100)
            for node in result["results"]:
                if node.get("local_identifier") == local_id:
                    return node
            total = result.get("total") or 0
            if page * 100 >= total or not result["results"]:
                break
            page += 1
        return None

    async def fetch_by_pid(self, pid: str, pid_type: str = "unknown") -> dict | None:
        """Fetch the first product node matching a PID from this endpoint.

        Substitutes ``{pid}`` in the configured ``pid_filter`` template.  For DOI PIDs
        the value is expanded to a full ``https://doi.org/`` URI because many endpoints
        store DOI identifiers in full URL form.

        Returns the first ``@graph`` node, or ``None`` if the endpoint returns nothing.
        """
        filter_pid = f"https://doi.org/{pid}" if pid_type == "doi" else pid
        filter_param = self._pid_filter.replace("{pid}", filter_pid)
        url = f"{self._endpoint_url}?{filter_param}"

        logger.info("Querying source endpoint by PID", extra={"url": url, "pid": pid})

        response = await request_with_backoff(lambda u=url: self._client.get(u))
        if response.status_code == 404:
            return None
        response.raise_for_status()

        graph = response.json().get("@graph", [])
        return graph[0] if graph else None

    @staticmethod
    def parse_product(product: dict) -> dict:
        """Extract normalised fields from a SKG-IF entity node.

        Handles both research-product nodes (titles dict + type field) and
        service/agent nodes (flat name string + entity_type field).
        Normalises PID schemes to lowercase and strips DOI URL prefixes so values stored
        from different sources (CESSDA, Scholexplorer, OpenAIRE) deduplicate correctly.
        """
        identifiers = product.get("identifiers", [])
        pids = []
        for ident in identifiers:
            value = ident.get("value", "")
            if not value:
                continue
            pid_type = ident.get("scheme", "unknown").lower()
            if pid_type == "doi":
                for prefix in ("https://doi.org/", "http://doi.org/"):
                    if value.startswith(prefix):
                        value = value[len(prefix):]
                        break
            pids.append({"type": pid_type, "value": value})

        # Services/agents use a flat "name" field; products use a "titles" dict.
        title: str | None = product.get("name") or product.get("title")
        titles_raw = product.get("titles", {})
        if title is None and isinstance(titles_raw, dict):
            for lang in ("en", "eng"):
                if titles_raw.get(lang):
                    vals = titles_raw[lang]
                    title = vals[0] if isinstance(vals, list) else vals
                    break
            if title is None:
                for vals in titles_raw.values():
                    title = vals[0] if isinstance(vals, list) else vals
                    break

        # ext-srv nodes carry "entity_type"; products carry "type".
        object_type = product.get("type") or product.get("entity_type", "dataset")

        return {
            "pids": pids,
            "object_type": object_type,
            "title": title,
            "titles": titles_raw if isinstance(titles_raw, dict) else None,
            "creators": product.get("contributors"),
            "keywords": product.get("keywords") or product.get("srv_keywords"),
            "topics": product.get("topics"),
            "access": product.get("access"),
            "methods": product.get("methods"),
            "source_local_id": product.get("localIdentifier") or product.get("local_identifier"),
            "publication_date": product.get("dateIssued") or product.get("publicationDate"),
            "origin": "source_endpoint",
            "raw_responses": {"source_endpoint": product},
        }

    async def lookup_by_bare_id(self, bare_id: str) -> dict | None:
        """Find a record by a bare identifier value using the suffix-match filter.

        Uses ``filter=identifiers.id:{bare_id}``, which the skg-if-ServiceServiceAPI
        supports for ROR and ORCID lookups (matched as a suffix of ``identifiers.value``).
        Returns the first matching ``@graph`` node, or ``None``.
        """
        result = await self.search(
            filter_str=f"identifiers.id:{bare_id}",
            page_size=1,
        )
        return result["results"][0] if result["results"] else None

    async def lookup_by_handle(self, bare_handle: str) -> dict | None:
        """Find a record by a bare handle value (e.g. ``11471/521.1.1``).

        The Services endpoint stores handle values in varied formats.  This method
        tries the three known prefixed forms in turn and returns the first matching
        ``@graph`` node, or ``None`` if nothing matches.
        """
        for prefix in ("hdl:", "https://hdl.handle.net/", "http://hdl.handle.net/"):
            result = await self.search(
                filter_str=f"identifiers.value:{prefix}{bare_handle}",
                page_size=1,
                embedding=True,
            )
            if result["results"]:
                return result["results"][0]
        return None

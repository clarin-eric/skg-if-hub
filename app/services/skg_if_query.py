"""Client for querying a generic SKG-IF-compatible API endpoint.

Used by the `/api/query` router to browse and search remote SKG-IF endpoints.
Unlike `SourceEndpointClient`, which is PID-focused and used in the enrichment
pipeline, this client is designed for keyword/filter search and paginated browsing.

Two instances are created at startup (in `app/main.py`):
  - `query_client`        — Service API  (MESS_QUERY_ENDPOINT, e.g. localhost:8002/services)
  - `cessda_query_client` — CESSDA products API (MESS_SOURCE_ENDPOINT)

Each instance is configured with the endpoint URL and the convenience filter key
used to map a plain keyword to the appropriate `cf.search.*` filter for that API.
"""

import logging

import httpx

from app.services.http_utils import request_with_backoff

logger = logging.getLogger(__name__)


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
    ) -> None:
        self._client = client
        self._endpoint_url = endpoint_url
        self._keyword_filter_key = keyword_filter_key

    async def search(
        self,
        *,
        keyword: str | None = None,
        filter_str: str | None = None,
        page: int = 1,
        page_size: int = 20,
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
        params: dict[str, str | int] = {
            "page": page,
            "page_size": page_size,
        }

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
            )
            if result["results"]:
                return result["results"][0]
        return None

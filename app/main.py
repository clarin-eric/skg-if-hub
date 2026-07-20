"""FastAPI application factory and startup/shutdown lifecycle.

One shared `httpx.AsyncClient` is created per external service during startup and
stored on `app.state`.  Route handlers access them via `request.app.state.*`.
Using shared clients (rather than creating one per request) gives us connection
pooling, persistent TCP connections, and a single point for timeout configuration.

`app.state` keys (all set during lifespan startup):
  - `source_endpoint`      — SKGIFEndpoint with is_source=True; its products_client is
                             used for PID-based enrichment lookups.  Derived from the
                             first SKGIF_ENDPOINTS entry with "is_source": true, or
                             synthesized from the legacy MESS_SOURCE_ENDPOINT config var.
  - `endpoints`            — list[SKGIFEndpoint]: one entry per configured SKG-IF
                             endpoint.  Each may serve any subset of the eight entity
                             types; only present entity types have a non-None client.
  - `scholexplorer_client` — ScholexplorerClient (Scholix link discovery)
  - `openaire_client`      — OpenAIREClient (funder/access metadata)
  - `openalex_client`      — OpenAlexClient (citation metrics, topics)

The SPARQL proxy (/sparql) and health check create short-lived httpx clients pointing
to `settings.sparql_query_url` (QLever) on each request — QLever is optional and may
not be running, so we do not hold a persistent connection to it.

All config comes from `app.config.settings` (environment variables).
"""

import json
import logging
import logging.config
from contextlib import asynccontextmanager
from typing import AsyncIterator
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from sqlalchemy import text

from app.config import settings
from app.database import engine
from app.routers import admin, enrich, health, objects, query, sparql, status
from app.services.openaire import OpenAIREClient
from app.services.openalex import OpenAlexClient
from app.services.scholexplorer import ScholexplorerClient
from app.services.skg_if_query import (
    _DEFAULT_PID_FILTER,
    ENTITY_TYPE_FILTER_KEYS,
    ENTITY_TYPE_PATHS,
    SKGIFEndpoint,
    SKGIFQueryClient,
)


def _configure_logging() -> None:
    """Set up structured JSON logging to stdout.

    All log output is emitted as newline-delimited JSON, suitable for ingestion by
    log aggregators (Elasticsearch, Loki, etc.).  The log level is controlled by
    `settings.log_level` (env var `LOG_LEVEL`).

    To read logs in human-readable form during development:
        docker-compose logs -f hub-api | jq -r '\"\\(.asctime) \\(.levelname): \\(.message)\"'
    """
    log_config = {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "json": {
                "()": "pythonjsonlogger.jsonlogger.JsonFormatter",
                "format": "%(asctime)s %(levelname)s %(name)s %(message)s",
            }
        },
        "handlers": {
            "console": {
                "class": "logging.StreamHandler",
                "formatter": "json",
                "stream": "ext://sys.stdout",
            }
        },
        "root": {"level": settings.log_level.upper(), "handlers": ["console"]},
    }
    logging.config.dictConfig(log_config)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Manage application startup and graceful shutdown.

    Everything before `yield` runs once on startup; everything after `yield` runs
    on shutdown (including Ctrl-C and SIGTERM from Docker).

    All HTTP clients share a 30-second read timeout and 5-second connect timeout.
    The OpenAIRE clients (Scholexplorer + Graph API) share an Authorization header
    when `OPENAIRE_ACCESS_TOKEN` is set.
    """
    _configure_logging()
    logger = logging.getLogger(__name__)
    logger.info("Starting %s", settings.hub_service_name)

    # Build Authorization header for OpenAIRE services if a token is configured.
    openaire_headers = {}
    if settings.openaire_access_token:
        openaire_headers["Authorization"] = f"Bearer {settings.openaire_access_token}"

    timeout = httpx.Timeout(30.0, connect=5.0)

    # Single shared connection pool for all SKG-IF endpoints (source + registry).
    registry_http = httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=True,
    )
    scholexplorer_http = httpx.AsyncClient(
        headers=openaire_headers,
        timeout=timeout,
        follow_redirects=True,
    )
    openaire_http = httpx.AsyncClient(
        base_url=settings.openaire_api_url,
        headers=openaire_headers,
        timeout=timeout,
        follow_redirects=True,
    )
    openalex_http = httpx.AsyncClient(
        base_url=settings.openalex_api_url,
        timeout=timeout,
        follow_redirects=True,
    )

    # Build SKGIFEndpoint list from config.  Each entry in SKGIF_ENDPOINTS describes one
    # SKG-IF-compliant API that may serve any subset of the eight entity types.
    #
    # Two ways to configure URLs per entry:
    #   "base_url": "<url>"  — expands to all standard entity-type paths
    #   "<type>_url": "<url>" — explicit URL for a specific type; overrides base_url
    #                           for that type, or adds a type when no base_url is given
    #
    # A client is only created for types that have a URL; absent types stay None.
    # Client-to-dataclass field mapping:
    #   products      → products_client
    #   services      → services_client
    #   organisations → org_client
    #   persons       → person_client
    #   venues        → venue_client
    #   topics        → topic_client
    #   grants        → grant_client
    #   datasources   → datasource_client
    _CLIENT_FIELD = {
        "products":      "products_client",
        "services":      "services_client",
        "organisations": "org_client",
        "persons":       "person_client",
        "venues":        "venue_client",
        "topics":        "topic_client",
        "grants":        "grant_client",
        "datasources":   "datasource_client",
    }

    endpoint_configs: list[dict] = json.loads(settings.skgif_endpoints)

    # If the legacy MESS_SOURCE_ENDPOINT var is set and no SKGIF_ENDPOINTS entry carries
    # "is_source": true, synthesize a source entry from the legacy config vars so
    # existing deployments continue to work without changing their .env.
    has_explicit_source = any(cfg.get("is_source") for cfg in endpoint_configs if cfg.get("enabled", True))
    if not has_explicit_source and settings.mess_source_endpoint:
        endpoint_configs = [{
            "name": settings.mess_source_endpoint_name or "source-endpoint",
            "products_url": settings.mess_source_endpoint,
            "pid_filter": settings.mess_source_pid_filter,
            "is_source": True,
            "enabled": True,
        }] + list(endpoint_configs)

    endpoints: list[SKGIFEndpoint] = []
    for cfg in endpoint_configs:
        if not cfg.get("enabled", True):
            continue
        base = cfg.get("base_url", "").rstrip("/")
        pid_filter = cfg.get("pid_filter", _DEFAULT_PID_FILTER)
        # Optional whitelist: when "entity_types" is given, base_url expansion is
        # restricted to those types.  Explicit *_url overrides are always created
        # regardless (they come from the operator, not from expansion).
        # Omitting "entity_types" keeps the current behaviour: try all known types.
        allowed_types: set[str] = set(cfg.get("entity_types", []))
        clients: dict[str, SKGIFQueryClient] = {}
        for entity_type, path in ENTITY_TYPE_PATHS.items():
            explicit_url = cfg.get(f"{entity_type}_url")
            if not explicit_url and allowed_types and entity_type not in allowed_types:
                continue
            url = explicit_url or (f"{base}{path}" if base else None)
            if not url:
                continue
            filter_key = cfg.get(f"{entity_type}_filter_key", ENTITY_TYPE_FILTER_KEYS[entity_type])
            page_size_param = cfg.get("page_size_param", "page_size")
            clients[entity_type] = SKGIFQueryClient(
                registry_http,
                endpoint_url=url,
                keyword_filter_key=filter_key,
                pid_filter=pid_filter,
                page_size_param=page_size_param,
            )
        # Derive docs URL: explicit config wins; then base_url+/docs; then scheme+host+/docs.
        # Empty string in config means "no docs link".
        _docs_url: str | None = cfg.get("docs_url")
        if _docs_url is None:
            if base:
                _docs_url = f"{base}/docs"
            else:
                for etype in ENTITY_TYPE_PATHS:
                    _first_url = cfg.get(f"{etype}_url")
                    if _first_url:
                        _p = urlparse(_first_url)
                        _docs_url = f"{_p.scheme}://{_p.netloc}/docs"
                        break
        if _docs_url == "":
            _docs_url = None

        endpoints.append(SKGIFEndpoint(
            name=cfg["name"],
            is_source=bool(cfg.get("is_source", False)),
            requires_filter=bool(cfg.get("requires_filter", False)),
            no_filter=bool(cfg.get("no_filter", False)),
            docs_url=_docs_url,
            pid_filter=pid_filter,
            indexed_pids=cfg.get("indexed_pids", {}),
            resolve_agents=bool(cfg.get("resolve_agents", False)),
            **{_CLIENT_FIELD[k]: v for k, v in clients.items()},
        ))
    logger.info(
        "Loaded %d SKG-IF endpoint(s): %s",
        len(endpoints),
        [{ep.name: [k for k, v in _CLIENT_FIELD.items()
                    if getattr(ep, v) is not None]} for ep in endpoints],
    )

    # Identify the source endpoint (first with is_source=True that has a products_client).
    source_endpoint = next(
        (ep for ep in endpoints if ep.is_source and ep.products_client), None
    ) or next(
        (ep for ep in endpoints if ep.products_client), None
    )
    if source_endpoint is None:
        logger.warning("No source endpoint with a products_client found — enrichment will stub all lookups")

    app.state.source_endpoint = source_endpoint
    app.state.endpoints = endpoints
    # Expose source products client for /api/query browsing.
    app.state.source_products_client = source_endpoint.products_client if source_endpoint else None

    # Save the .env-derived defaults before applying any DB overrides, so the config
    # UI can show which values come from .env vs runtime override.
    app.state.endpoint_env_defaults = {
        ep.name: {"resolve_agents": ep.resolve_agents} for ep in endpoints
    }

    # Create the hub_config table (idempotent) and apply any stored endpoint overrides.
    async with engine.begin() as conn:
        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS hub_config (
                key TEXT PRIMARY KEY,
                value JSONB NOT NULL DEFAULT '{}',
                updated_at TIMESTAMPTZ DEFAULT now()
            )
        """))
        result = await conn.execute(
            text("SELECT value FROM hub_config WHERE key = 'endpoint_overrides'")
        )
        row = result.fetchone()
        if row:
            overrides: dict = row[0]
            for ep in endpoints:
                ep_override = overrides.get(ep.name, {})
                if "resolve_agents" in ep_override:
                    ep.resolve_agents = bool(ep_override["resolve_agents"])
            logger.info("Applied endpoint overrides from DB: %s", list(overrides.keys()))
    app.state.scholexplorer_client = ScholexplorerClient(scholexplorer_http)
    app.state.openaire_client = OpenAIREClient(openaire_http)
    app.state.openalex_client = OpenAlexClient(openalex_http)

    logger.info("All HTTP clients initialised")

    yield  # Application runs here

    # ── Graceful shutdown: close all HTTP connections ──────────────────────
    for client in (registry_http, scholexplorer_http, openaire_http, openalex_http):
        await client.aclose()

    logger.info("Shutdown complete")


def create_app() -> FastAPI:
    """Create and configure the FastAPI application.

    Registers all routers.  Called once at module load time; the resulting `app`
    object is what Uvicorn serves.
    """
    app = FastAPI(
        title=settings.hub_service_name,
        description="SKG-IF Hub — enrichment and SPARQL knowledge graph.",
        version="0.1.0",
        lifespan=lifespan,
    )

    app.include_router(health.router)
    app.include_router(enrich.router)
    app.include_router(status.router)
    app.include_router(sparql.router)
    app.include_router(admin.router)
    app.include_router(objects.router)
    app.include_router(query.router)

    app.mount("/static", StaticFiles(directory="app/static"), name="static")

    @app.get("/")
    async def root():
        return RedirectResponse(url="/static/browse.html")

    return app


app = create_app()

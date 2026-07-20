# skg-if-hub

**SKG-IF Hub** — a multi-endpoint aggregator and enrichment service for scholarly
metadata. It queries any number of
[SKG-IF](https://skg-if.github.io/interoperability-framework/)-compliant source APIs,
resolves agents (persons, organisations) to stable identifiers, and enriches records
via OpenAIRE, Scholexplorer, and OpenAlex — materialising the result into a unified,
queryable knowledge graph exposed over REST and SPARQL.

### What is SKG-IF?

The **Scholarly Knowledge Graph Interoperability Framework** (SKG-IF) is a lightweight
interoperability standard for exchanging scholarly metadata — publications, datasets,
software, services, organisations, grants, and more — across heterogeneous knowledge
graph systems. It defines a common JSON-LD data model and a REST API profile so that
different institutional and thematic repositories can be queried in a uniform way.

- Specification: <https://skg-if.github.io/interoperability-framework/>
- Data model: <https://github.com/skg-if/data-model>
- API reference: <https://github.com/skg-if/api>
- Known implementations: <https://skg-if.github.io/api/docs/api-implementors.html>

SKG-IF is developed within the [OSTrails](https://ostrails.eu/) project, a Horizon
Europe initiative connecting tools and communities for a federated Open Science
ecosystem.

## Origin

skg-if-hub is originally based on **cessda.mess** ("Metadata Enrichment Semantic
Service"), built by [CESSDA ERIC](https://www.cessda.eu/) to enrich research-dataset
metadata by discovering related digital objects via Scholexplorer, OpenAIRE, and
OpenAlex, and to serve the result as SKG-IF-compatible JSON-LD.

skg-if-hub substantially generalises and extends that design:

- No single data provider is privileged — any number of SKG-IF-compatible endpoints
  can be configured, each serving any subset of the eight SKG-IF entity types
- Agents (Persons, Organisations) with a stable identifier (ORCID, ROR) are resolved
  into first-class entity records, not left as inline metadata, and linked to the
  research product via typed relationship edges
- Services and Venues are likewise first-class graph nodes, resolved via the
  [`ext-srv`](https://github.com/skg-if/ext-srv) Service extension query endpoints
- A bulk ingest path exists alongside the original per-PID enrichment pipeline,
  for loading an entire endpoint's holdings without going through enrichment
- A `/api/query` interface allows browsing and searching across all configured
  SKG-IF source endpoints directly

While the core architecture pattern (FastAPI + PostgreSQL + QLever, the enrichment
pipeline concept, and the `DigitalObject`/`Relationship` data model) descends from
cessda.mess, the codebase has since diverged substantially and stands fully on its own.

## Architecture

```
Source endpoints (any SKG-IF-compatible API)     Enrichment adapters
  endpoint A  (products, orgs, ...)   ──┐      ┌── Scholexplorer  (Scholix links)
  endpoint B  (services, venues, ...) ──┼─ HUB ─┼── OpenAIRE       (dedup ID, funders, access)
  endpoint N  ...                     ──┘      └── OpenAlex       (citations, FWCI, topics)
```

The hub speaks SKG-IF on both sides: source endpoints deliver SKG-IF JSON-LD records,
and the hub serves its unified graph back out as a SKG-IF-compatible REST API (plus an
optional SPARQL endpoint via QLever). Enrichment adapters use each provider's native
API; their output is normalised into the internal data model before storage.

`DigitalObject` is a single table covering all entity types; `Relationship` rows are
directed, typed edges between them. See [`CLAUDE.md`](CLAUDE.md) for the full file map
and pipeline description.

### Entity model

| Group | `object_type` values |
|---|---|
| Research Product | `dataset`, `publication`, `software` |
| Agent | `person`, `organisation` |
| Infrastructure | `service`, `venue` |
| Other SKG-IF entities | `topic`, `grant`, `datasource` |
| Fallback | `other` |

Relationship edges are drawn from three vocabularies: Scholix 3.0 (`Cites`,
`IsPartOf`, `IsSupplementTo`, ...) for product↔product links, `ext-srv` (`HasVenue`,
`HasHostingOrganisation`, `HasResearchInfrastructure`, `HasOrganisation`) for
Service→Organisation/Venue links, and hub-specific Agent-resolution types
(`HasContributor`, `HasFunder`, `HasAffiliation`) for product→Person/Organisation
links.

## API

| Endpoint | Purpose |
|---|---|
| `GET /enrich?pid=...` | Fetch, enrich (6-step pipeline), and return an object as SKG-IF JSON-LD |
| `DELETE /enrich?pid=...` | Remove a cached object |
| `GET /status?pid=...` | Cache-only lookup, no enrichment triggered |
| `GET /api/query` | Browse/search across the configured SKG-IF source endpoints directly |
| `GET /api/endpoints`, `GET /api/sources` | List configured endpoints / enrichment sources |
| `GET /sparql` | Proxy to the QLever SPARQL endpoint (rate-limited) |
| `GET /admin/stats`, `POST /admin/ingest` | Admin operations (`X-Admin-Key` required) |
| `GET /health` | Health check |

Minimal HTML UIs are served under `/static` (`browse.html`, `query.html`,
`graph.html`, `sparql.html`) and mounted at `/` by default.

## Quick start

```bash
git clone https://github.com/clarin-eric/skg-if-hub.git
cd skg-if-hub
cp .env.example .env
# edit .env — required: POSTGRES_PASSWORD, MESS_ADMIN_KEY, MESS_ENDPOINTS
bash scripts/start.sh
```

The API is then available at `http://localhost:8001`. SPARQL via QLever is optional
and started separately once at least one object has been enriched:

```bash
bash scripts/rebuild_qlever.sh
```

## Development

```bash
uv venv && source .venv/bin/activate
uv pip install -e ".[dev]"

uv run pytest tests/unit/   # unit tests, no Docker required
uv run pytest               # full suite (needs Docker for the PostgreSQL test container)
uv run ruff check app/
```

See [`CLAUDE.md`](CLAUDE.md) for the full architecture reference, environment
variable list, and known gotchas.

## Status

Early development. Originally based on `cessda.mess` at commit `92f390a`.

## Funding

skg-if-hub was developed by [CLARIN ERIC](https://www.clarin.eu/) as part of the
[OSTrails](https://ostrails.eu/) project.

> This work has received funding from the European Union's Horizon Europe research
> and innovation programme under grant agreement No. 101130187.
> Views and opinions expressed are however those of the author(s) only and do not
> necessarily reflect those of the European Union or the granting authority. Neither
> the European Union nor the granting authority can be held responsible for them.

## License

Apache License 2.0 — see [`LICENSE`](LICENSE).

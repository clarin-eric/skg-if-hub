# skg-if-hub

**SKG-IF Hub** — a pluggable metadata enrichment and knowledge graph service that
connects to multiple SKG-IF-compatible source APIs and multiple third-party enrichment
APIs, materialising a unified, queryable knowledge graph.

## Lineage

This project is a follow-up of [cessda.mess](../cessda.mess), which was originally
built to enrich CESSDA research dataset metadata by discovering related digital objects
via Scholexplorer, OpenAIRE, and OpenAlex.  `skg-if-hub` generalises that design:

- No single data provider is privileged — CESSDA is one source among many
- Source adapters and enrichment adapters are pluggable; adding or removing a provider
  does not affect the core
- First-class entity support: Organisations, Services, Instruments, Persons, and
  Venues are graph nodes in their own right, not just inline metadata
- Agents (Persons, Organisations) with stable identifiers (ORCID, ROR) are resolved
  into separate entity records and linked via typed relationship edges

Code and database schema are shared with `cessda.mess` where possible.  The schema
is backwards-compatible (new `object_type` and `RelationType` values; no removals).
Both services can share the same PostgreSQL instance during development.

## Architecture

```
Source adapters (SKG-IF compatible)      Enrichment adapters (pluggable)
  CESSDA staging API    ──┐          ┌── Scholexplorer
  CLARIN demo API       ──┤          ├── OpenAIRE
  OpenAIRE Graph        ──┼── HUB ───┼── OpenAlex
  (any SKG-IF API)      ──┘          ├── DataCite
                                     └── (future: ROR, PIDINST, ...)
```

The hub speaks SKG-IF on both sides: source adapters deliver SKG-IF JSON-LD records;
the hub serves its unified graph as a SKG-IF-compatible REST API (and optionally as
SPARQL via QLever).  Enrichment adapters use proprietary APIs but their output is
normalised to the internal data model before storage.

## Key differences from cessda.mess

| | cessda.mess | skg-if-hub |
|---|---|---|
| Primary source | CESSDA staging API | any SKG-IF API (pluggable) |
| Entity types | ResearchProduct (+ Service/Org/Venue from CLARIN) | ResearchProduct, Agent (Person, Organisation), Service, Venue, Instrument |
| Org/Person links | inline JSONB in `creators` / `projects` | first-class `digital_object` records + relationship edges |
| New relation types | — | `HasContributor`, `HasFunder`, `HasAffiliation`, `UsesInstrument` |
| Adapter model | hard-coded clients | registered adapter interface |

## Quick start

```bash
cp .env.example .env
# Edit .env — set POSTGRES_PASSWORD and MESS_ADMIN_KEY at minimum
bash scripts/start.sh
```

See [cessda.mess README](../cessda.mess/README.md) for full operational documentation
(Docker stack, QLever setup, API examples, test suite) — these are shared and apply
here too until hub-specific docs are written.

## Status

Early development.  Forked from `cessda.mess` at commit `92f390a`.
See [cessda.mess](../cessda.mess) for the stable reference implementation.

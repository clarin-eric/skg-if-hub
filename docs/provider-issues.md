# SKG-IF Provider Data Quality Issues

Issues observed in data served by specific SKG-IF endpoints, recorded here so they
can be reported upstream or worked around in the hub's enrichment pipeline.

---

## FSSDA (Finnish Social Science Data Archive)

### Per-contributor organisation local_identifiers (2026-07-09)

**Endpoint:** FSSDA (products endpoint, `doi:` / `urn:nbn:fi:fsd:` PIDs)

**Symptom:** The same real-world organisation (e.g. "Finnish Institute for Health and
Welfare") appears with a different `local_identifier` for each contributor slot in the
`contributions` array of a research product.  In a record with N contributors all
affiliated with the same institute, N distinct organisation IRIs are minted — one per
contributor occurrence — rather than one IRI per organisation.

**Example:** `doi:10.60686/t-fsd4053` (Alcohol and Drug Survey 2022).  Contributors
Karjalainen, Hakkarainen, Hokka, Koivuranta, Nyberg all list "Finnish Institute for
Health and Welfare" as affiliation, but each has a distinct `local_identifier` such as:
- `https://w3id.org/skg-if/sandbox/fsd/organisation/<N>` (one per contributor slot)

**Root cause:** FSSDA appears to mint organisation identifiers per contribution slot
rather than per organisation entity.  This means the same institution has no stable
identity across contributors within a single record, let alone across records.

**Impact in skg-if-hub:** `_run_org_resolution` guards against this by only creating
Organisation nodes when a ROR identifier is present — so no duplicate org nodes are
created from FSSDA affiliations.  However, the organisation information in the raw
`contributions` array is effectively unusable for graph construction without a stable PID.

**Suggested fix (upstream):** FSSDA should mint one organisation entity per institution
and reference it by stable `local_identifier` from all contributor slots.  Alternatively,
include a `ror` identifier in each organisation entry so the hub can deduplicate by ROR.

**Workaround in hub:** None currently needed (the ROR guard prevents duplicate nodes).
If FSSDA adds ROR identifiers to affiliation entries in future, `_run_org_resolution`
will pick them up automatically without code changes.

---

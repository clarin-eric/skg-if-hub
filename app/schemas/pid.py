"""PID detection, normalisation, Pydantic input validation, and scheme registry.

Tier taxonomy
-------------
Tier 1 — normalised, globally stable, accepted by /enrich:
    doi, urn_nbn, ark, orcid, ror, handle

Tier 2 — stable globally; no normalisation defined yet; not accepted by /enrich:
    wikidata, viaf, arxiv, openalex, pubmed, isni, gnd
    Detection not yet implemented — values reach the DB via the raw-scheme fallback
    in _node_identifiers_to_pids (identifiers[].scheme is used as-is).

Tier 3 — origin-scoped local identifiers; NOT accepted by /enrich:
    local_identifier  (built internally; never submitted by users)
    Deduplication key: (type, value, origin) compound — NOT value alone.

PID storage format
------------------
Tier 1/2: {"type": "<name>", "value": "<normalised_value>"}
Tier 3:   {"type": "local_identifier", "value": "<iri>", "origin": "<endpoint_name>"}
"""

import re
from dataclasses import dataclass
from urllib.parse import unquote

from pydantic import BaseModel, field_validator


@dataclass
class PidScheme:
    """Descriptor for one PID scheme."""

    name: str              # canonical type string stored in DB / pids array
    tier: int              # 1 = normalised+stable, 2 = passthrough+stable, 3 = origin-scoped
    enrich_supported: bool  # accepted as a /enrich input PID
    prefixes: tuple[str, ...]  # URL/informal prefixes to strip (try in order)
    pattern: re.Pattern | None  # regex validated after prefix stripping; None = passthrough
    scope_required: bool = False  # Tier 3 only: dedup key requires origin


SCHEME_REGISTRY: dict[str, PidScheme] = {
    # ── Tier 1: normalised, globally stable, accepted by /enrich ─────────────────
    "doi": PidScheme(
        name="doi", tier=1, enrich_supported=True,
        prefixes=("https://doi.org/", "http://doi.org/", "doi:"),
        pattern=re.compile(r"^10\.\d{4,9}/.+", re.IGNORECASE),
    ),
    "urn_nbn": PidScheme(
        name="urn_nbn", tier=1, enrich_supported=True,
        prefixes=(),
        pattern=re.compile(r"^urn:nbn:[a-z]{2}:.+", re.IGNORECASE),
    ),
    "ark": PidScheme(
        name="ark", tier=1, enrich_supported=True,
        prefixes=(),
        pattern=re.compile(r"^ark:/\d{5}/.+", re.IGNORECASE),
    ),
    "orcid": PidScheme(
        name="orcid", tier=1, enrich_supported=True,
        prefixes=("https://orcid.org/", "http://orcid.org/"),
        # Last character may be X (ISO 7064 Mod 11-2 check digit).
        pattern=re.compile(r"^\d{4}-\d{4}-\d{4}-\d{3}[\dX]$", re.IGNORECASE),
    ),
    "ror": PidScheme(
        name="ror", tier=1, enrich_supported=True,
        prefixes=("https://ror.org/", "http://ror.org/"),
        pattern=re.compile(r"^0[a-z0-9]{8}$", re.IGNORECASE),
    ),
    # Handle must be detected last: its pattern matches NNN/... which would also
    # catch bare DOIs if the https://doi.org/ prefix were not stripped first.
    "handle": PidScheme(
        name="handle", tier=1, enrich_supported=True,
        prefixes=("https://hdl.handle.net/", "http://hdl.handle.net/",
                  "hdl:", "urn:handle:", "urn:hdl:"),
        # Accepts dotted CNRI sub-prefixes, e.g. 20.500.11752/ILC-568.
        pattern=re.compile(r"^[\d.]+/.+"),
    ),
    # ── Tier 2: stable globally; passthrough (no normalisation defined yet) ──────
    "wikidata": PidScheme(
        name="wikidata", tier=2, enrich_supported=False,
        prefixes=("https://www.wikidata.org/wiki/", "https://www.wikidata.org/entity/", "wd:"),
        pattern=re.compile(r"^Q\d+$", re.IGNORECASE),
    ),
    "viaf": PidScheme(
        name="viaf", tier=2, enrich_supported=False,
        prefixes=("https://viaf.org/viaf/",),
        pattern=re.compile(r"^\d+$"),
    ),
    "arxiv": PidScheme(
        name="arxiv", tier=2, enrich_supported=False,
        prefixes=("https://arxiv.org/abs/", "arxiv:"),
        pattern=None,
    ),
    "openalex": PidScheme(
        name="openalex", tier=2, enrich_supported=False,
        prefixes=("https://openalex.org/",),
        pattern=None,
    ),
    "pubmed": PidScheme(
        name="pubmed", tier=2, enrich_supported=False,
        prefixes=("https://pubmed.ncbi.nlm.nih.gov/",),
        pattern=re.compile(r"^\d+$"),
    ),
    "isni": PidScheme(
        name="isni", tier=2, enrich_supported=False,
        prefixes=("https://isni.org/isni/",),
        pattern=None,
    ),
    "gnd": PidScheme(
        name="gnd", tier=2, enrich_supported=False,
        prefixes=("https://d-nb.info/gnd/",),
        pattern=None,
    ),
    # ── Tier 3: origin-scoped local identifiers — NOT accepted as /enrich input ──
    # Built internally by ingest/enrichment code from SKG-IF local_identifier fields.
    # Storage: {"type": "local_identifier", "value": "<iri>", "origin": "<endpoint>"}
    # Dedup key: (type, value, origin) — same IRI from two different endpoints is
    # two distinct entities.
    "local_identifier": PidScheme(
        name="local_identifier", tier=3, enrich_supported=False,
        prefixes=(),
        pattern=None,
        scope_required=True,
    ),
}


def get_scheme(name: str) -> PidScheme | None:
    """Return the PidScheme for the given type name, or None if unrecognised."""
    return SCHEME_REGISTRY.get(name.lower())


def _strip_prefix(v: str, prefixes: tuple[str, ...]) -> str:
    """Strip the first matching prefix (case-insensitive) and return the remainder."""
    for prefix in prefixes:
        if v.lower().startswith(prefix.lower()):
            return v[len(prefix):]
    return v


def detect_pid_type(value: str) -> str | None:
    """Detect the PID type from a raw string.

    URL-decodes and strips whitespace before matching.  Returns a canonical type
    string or None if unrecognised.  Only Tier 1 schemes are detected (Tier 2
    detection is not yet implemented; Tier 3 is never submitted as external input).

    Detection order is significant: Handle is checked last because its regex would
    also match DOI-like strings before the DOI-prefix strip is applied.
    """
    v = unquote(value).strip()

    doi = SCHEME_REGISTRY["doi"]
    if doi.pattern.match(_strip_prefix(v, doi.prefixes)):
        return "doi"

    if SCHEME_REGISTRY["urn_nbn"].pattern.match(v):
        return "urn_nbn"

    if SCHEME_REGISTRY["ark"].pattern.match(v):
        return "ark"

    orcid = SCHEME_REGISTRY["orcid"]
    if orcid.pattern.match(_strip_prefix(v, orcid.prefixes)):
        return "orcid"

    ror = SCHEME_REGISTRY["ror"]
    if ror.pattern.match(_strip_prefix(v, ror.prefixes)):
        return "ror"

    handle = SCHEME_REGISTRY["handle"]
    if handle.pattern.match(_strip_prefix(v, handle.prefixes)):
        return "handle"

    return None


def normalise_pid(value: str) -> str:
    """Return the canonical PID value: URL-decoded, whitespace-stripped, prefix removed.

    Strips the first matching Tier 1 prefix so the stored value is in bare form
    (e.g. ``10.1234/x`` for DOIs, ``0576by029`` for ROR IDs).

    Does NOT validate format — call ``detect_pid_type`` first if validation is needed.
    """
    v = unquote(value).strip()
    for scheme in SCHEME_REGISTRY.values():
        if scheme.tier == 1 and scheme.prefixes:
            stripped = _strip_prefix(v, scheme.prefixes)
            if stripped != v:
                return stripped
    return v


class PidInput(BaseModel):
    """Pydantic model for a single PID string.

    Validated and normalised on assignment.  Use as a request body schema when
    Pydantic's validation pipeline is needed.  For query/path params use
    ``services/pid_validator.validate_and_normalise`` instead.
    """

    pid: str

    @field_validator("pid")
    @classmethod
    def validate_pid(cls, v: str) -> str:
        pid_type = detect_pid_type(v)
        if pid_type is None:
            raise ValueError(
                "Unsupported PID format. "
                "Accepted types: DOI, Handle, URN:NBN, ARK, ROR, ORCID."
            )
        return normalise_pid(v)

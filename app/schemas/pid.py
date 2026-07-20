"""PID detection, normalisation, Pydantic input validation, and scheme registry.

Scope taxonomy
--------------
global — globally unique; dedup key is (type, value).
    Accepted by /enrich when enrich_accepted=True.
    Normalised to a bare canonical form by applying normalise_rules sequentially.

local  — origin-scoped; same value from two different endpoints is a distinct entity.
    Dedup key: (type, value, origin) compound.
    Never accepted as /enrich input.

SKG-IF spec distinguishes local_identifier (graph node ID) vs identifiers list with
scheme/value.  No tier terminology is used in the spec.

PID storage format
------------------
global: {"type": "<name>", "value": "<normalised_value>"}
local:  {"type": "local_identifier", "value": "<iri>", "origin": "<endpoint_name>"}
"""

import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import unquote

from pydantic import BaseModel, field_validator


@dataclass
class PidScheme:
    """Descriptor for one PID scheme."""

    name: str                              # canonical type string stored in DB / pids array
    scope: Literal["global", "local"]      # dedup key: global=(type,value); local=(type,value,origin)
    enrich_accepted: bool                  # accepted as a /enrich input PID
    enrichment_sources: list[str]          # which enrichment sources apply (descriptive; for future dispatch)
    normalise_rules: list[tuple[str, str]] # (regex_pattern, replacement) pairs; first match wins; IGNORECASE
    pattern: re.Pattern | None = None      # validated after normalise_rules; None = accept any stripped value


def _apply_normalise_rules(value: str, rules: list[tuple[str, str]]) -> str:
    """Apply normalisation rules in order; return after the first match."""
    for pat, replacement in rules:
        stripped = re.sub(pat, replacement, value, count=1, flags=re.IGNORECASE)
        if stripped != value:
            return stripped
    return value


# Detection order is load-bearing: DOI must come before Handle.
# Handle's pattern ([\d.]+/...) would match bare DOIs if DOI rules were not applied first.
_DETECTION_ORDER = ["doi", "urn_nbn", "ark", "orcid", "ror", "handle"]


SCHEME_REGISTRY: dict[str, PidScheme] = {
    # ── globally unique, accepted by /enrich ─────────────────────────────────────
    "doi": PidScheme(
        name="doi", scope="global", enrich_accepted=True,
        enrichment_sources=["openaire", "scholexplorer", "openalex"],
        normalise_rules=[
            # dx.doi.org is also a valid DOI resolver (expands acceptance over old prefix list)
            (r"^https?://(?:dx\.)?doi\.org/", ""),
            (r"^doi:", ""),
        ],
        pattern=re.compile(r"^10\.\d{4,9}/.+", re.IGNORECASE),
    ),
    "urn_nbn": PidScheme(
        name="urn_nbn", scope="global", enrich_accepted=True,
        enrichment_sources=["openaire"],
        normalise_rules=[],
        pattern=re.compile(r"^urn:nbn:[a-z]{2}:.+", re.IGNORECASE),
    ),
    "ark": PidScheme(
        name="ark", scope="global", enrich_accepted=True,
        enrichment_sources=[],
        normalise_rules=[
            (r"^https?://n2t\.net/", ""),  # N2T resolver prefix (new; expands acceptance)
        ],
        pattern=re.compile(r"^ark:/\d{5}/.+", re.IGNORECASE),
    ),
    "orcid": PidScheme(
        name="orcid", scope="global", enrich_accepted=True,
        enrichment_sources=["openaire"],
        normalise_rules=[
            (r"^https?://orcid\.org/", ""),
        ],
        # Last character may be X (ISO 7064 Mod 11-2 check digit).
        pattern=re.compile(r"^\d{4}-\d{4}-\d{4}-\d{3}[\dX]$", re.IGNORECASE),
    ),
    "ror": PidScheme(
        name="ror", scope="global", enrich_accepted=True,
        enrichment_sources=[],
        normalise_rules=[
            (r"^https?://ror\.org/", ""),
        ],
        pattern=re.compile(r"^0[a-z0-9]{8}$", re.IGNORECASE),
    ),
    "handle": PidScheme(
        name="handle", scope="global", enrich_accepted=True,
        enrichment_sources=["scholexplorer"],
        normalise_rules=[
            (r"^https?://hdl\.handle\.net/", ""),
            (r"^hdl:", ""),
            (r"^urn:h(?:andle|dl):", ""),
        ],
        # Accepts dotted CNRI sub-prefixes, e.g. 20.500.11752/ILC-568.
        pattern=re.compile(r"^[\d.]+/.+"),
    ),
    # ── globally unique, not yet accepted by /enrich ──────────────────────────────
    "wikidata": PidScheme(
        name="wikidata", scope="global", enrich_accepted=False,
        enrichment_sources=[],
        normalise_rules=[
            (r"^https?://(?:www\.)?wikidata\.org/(?:wiki|entity)/", ""),
            (r"^wd:", ""),
        ],
        pattern=re.compile(r"^Q\d+$", re.IGNORECASE),
    ),
    "viaf": PidScheme(
        name="viaf", scope="global", enrich_accepted=False,
        enrichment_sources=[],
        normalise_rules=[
            (r"^https?://viaf\.org/viaf/", ""),
        ],
        pattern=re.compile(r"^\d+$"),
    ),
    "arxiv": PidScheme(
        name="arxiv", scope="global", enrich_accepted=False,
        enrichment_sources=[],
        normalise_rules=[
            (r"^https?://arxiv\.org/abs/", ""),
            (r"^arxiv:", ""),
        ],
        pattern=None,
    ),
    "openalex": PidScheme(
        name="openalex", scope="global", enrich_accepted=False,
        enrichment_sources=[],
        normalise_rules=[
            (r"^https?://openalex\.org/", ""),
        ],
        pattern=None,
    ),
    "pubmed": PidScheme(
        name="pubmed", scope="global", enrich_accepted=False,
        enrichment_sources=[],
        normalise_rules=[
            (r"^https?://pubmed\.ncbi\.nlm\.nih\.gov/", ""),
            (r"^pmid:", ""),
        ],
        pattern=re.compile(r"^\d+$"),
    ),
    "isni": PidScheme(
        name="isni", scope="global", enrich_accepted=False,
        enrichment_sources=[],
        normalise_rules=[
            (r"^https?://isni\.org/isni/", ""),
        ],
        pattern=None,
    ),
    "gnd": PidScheme(
        name="gnd", scope="global", enrich_accepted=False,
        enrichment_sources=[],
        normalise_rules=[
            (r"^https?://d-nb\.info/gnd/", ""),
        ],
        pattern=None,
    ),
    # ── origin-scoped — NOT accepted as /enrich input ─────────────────────────────
    # Built internally by ingest/enrichment from SKG-IF local_identifier fields.
    # Storage: {"type": "local_identifier", "value": "<iri>", "origin": "<endpoint>"}
    # Dedup key: (type, value, origin) — same IRI from two endpoints is two distinct entities.
    "local_identifier": PidScheme(
        name="local_identifier", scope="local", enrich_accepted=False,
        enrichment_sources=[],
        normalise_rules=[],
        pattern=None,
    ),
}


def get_scheme(name: str) -> PidScheme | None:
    """Return the PidScheme for the given type name, or None if unrecognised."""
    return SCHEME_REGISTRY.get(name.lower())


def detect_pid_type(value: str) -> str | None:
    """Detect the PID type from a raw string.

    URL-decodes and strips whitespace before matching.  Returns a canonical type
    string or None if unrecognised.  Only schemes in _DETECTION_ORDER are detected
    (local_identifier is never submitted as external input).

    Detection order is significant: Handle is last because its regex matches
    DOI-like strings — DOI normalise_rules must be applied first.
    """
    v = unquote(value).strip()
    for name in _DETECTION_ORDER:
        scheme = SCHEME_REGISTRY[name]
        stripped = _apply_normalise_rules(v, scheme.normalise_rules)
        if scheme.pattern is not None and scheme.pattern.match(stripped):
            return name
    return None


def normalise_pid(value: str, scheme_name: str | None = None) -> str:
    """Return the canonical PID value: URL-decoded, whitespace-stripped, prefix removed.

    If ``scheme_name`` is given, only that scheme's normalise_rules are applied.
    Otherwise iterates all global schemes in detection order and applies the first match.

    Does NOT validate format — call ``detect_pid_type`` first if validation is needed.
    """
    v = unquote(value).strip()
    if scheme_name is not None:
        scheme = SCHEME_REGISTRY.get(scheme_name)
        if scheme is not None:
            return _apply_normalise_rules(v, scheme.normalise_rules)
        return v
    for name in _DETECTION_ORDER:
        scheme = SCHEME_REGISTRY[name]
        if scheme.scope == "global" and scheme.normalise_rules:
            stripped = _apply_normalise_rules(v, scheme.normalise_rules)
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
        return normalise_pid(v, scheme_name=pid_type)

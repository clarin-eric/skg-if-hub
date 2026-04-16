"""PID detection, normalisation, and Pydantic input validation.

Supported PID types and their canonical forms after normalisation:
  - DOI:     `10.XXXX/...`           (URL prefix `https://doi.org/` or `doi:` stripped)
  - URN:NBN: `urn:nbn:<cc>:...`      (passed through unchanged)
  - ARK:     `ark:/NNNNN/...`        (passed through unchanged)
  - Handle:  `NNN/...`               (prefixes `hdl:`, `https://hdl.handle.net/`,
                                       `http://hdl.handle.net/` stripped)
  - ROR:     `0XXXXXXXX`             (URL prefix `https://ror.org/` stripped)
  - ORCID:   `0000-0001-2345-6789`   (URL prefix `https://orcid.org/` stripped;
                                       last character may be X — the ISO 7064 check digit)

All other formats are rejected with a ValueError / HTTP 400.

The `PidInput` model is used for Pydantic-validated request bodies.
For path/query params that require manual handling, use the standalone
`detect_pid_type` and `normalise_pid` functions directly.
"""

import re
from urllib.parse import unquote

from pydantic import BaseModel, field_validator

# Patterns are applied AFTER stripping type-specific URL prefixes and URL-decoding.
_DOI_RE = re.compile(r"^10\.\d{4,9}/.+", re.IGNORECASE)
_URN_NBN_RE = re.compile(r"^urn:nbn:[a-z]{2}:.+", re.IGNORECASE)
_ARK_RE = re.compile(r"^ark:/\d{5}/.+", re.IGNORECASE)
_HANDLE_RE = re.compile(r"^[\d.]+/.+")  # Must come last — DOIs also match this if not pre-checked
# Handle prefixes may be simple integers (e.g. 11234/1-4816) or dotted sub-prefixes
# (e.g. 20.500.11752/ILC-568, the CNRI multi-part prefix scheme).
# ROR IDs are 9-character alphanumeric strings starting with `0`.
_ROR_RE = re.compile(r"^0[a-z0-9]{8}$", re.IGNORECASE)

# ORCID iDs: 16 digits in 4 groups of 4, separated by hyphens.
# The last character may be X (ISO 7064 Mod 11-2 check digit).
_ORCID_RE = re.compile(r"^\d{4}-\d{4}-\d{4}-\d{3}[\dX]$", re.IGNORECASE)

# DOI prefixes: all stripped to bare `10.xxx/...` form.
_DOI_URL_PREFIXES = ("https://doi.org/", "http://doi.org/", "doi:")

# Handle prefixes: all stripped to bare `NNN/...` form.
# `hdl:` is an informal prefix (not IANA-registered) used by many data sources (e.g. CLARIN VLO).
# `urn:handle:` and `urn:hdl:` are also informal (not registered URN namespaces) but
# appear in real-world data (e.g. some CLARIN services); accepted here to avoid silent rejects.
_HANDLE_URL_PREFIXES = ("https://hdl.handle.net/", "http://hdl.handle.net/", "hdl:", "urn:handle:", "urn:hdl:")

# ROR URL prefix: stripped to bare 9-character ID.
_ROR_URL_PREFIXES = ("https://ror.org/", "http://ror.org/")

# ORCID URL prefix: stripped to bare `0000-0001-2345-6789` form.
_ORCID_URL_PREFIXES = ("https://orcid.org/", "http://orcid.org/")


def _strip_prefix(v: str, prefixes: tuple[str, ...]) -> str:
    """Strip the first matching prefix (case-insensitive) and return the remainder."""
    for prefix in prefixes:
        if v.lower().startswith(prefix.lower()):
            return v[len(prefix):]
    return v


def detect_pid_type(value: str) -> str | None:
    """Detect the PID type from a raw string.

    URL-decodes and strips whitespace before matching.  Returns a type string
    (`"doi"`, `"urn_nbn"`, `"ark"`, `"handle"`, `"ror"`, `"orcid"`) or
    `None` if unrecognised.
    """
    v = unquote(value).strip()

    # Strip type-specific prefixes before pattern matching.
    v_doi = _strip_prefix(v, _DOI_URL_PREFIXES)
    if _DOI_RE.match(v_doi):
        return "doi"
    if _URN_NBN_RE.match(v):
        return "urn_nbn"
    if _ARK_RE.match(v):
        return "ark"
    v_orcid = _strip_prefix(v, _ORCID_URL_PREFIXES)
    if _ORCID_RE.match(v_orcid):
        return "orcid"
    v_ror = _strip_prefix(v, _ROR_URL_PREFIXES)
    if _ROR_RE.match(v_ror):
        return "ror"
    v_handle = _strip_prefix(v, _HANDLE_URL_PREFIXES)
    if _HANDLE_RE.match(v_handle):
        return "handle"
    return None


def normalise_pid(value: str) -> str:
    """Return the canonical PID value: URL-decoded, whitespace-stripped, prefixes removed.

    Strips DOI URL prefixes (`https://doi.org/`, `doi:`) and Handle prefixes
    (`hdl:`, `https://hdl.handle.net/`) to their bare forms.

    Does NOT validate the format — call `detect_pid_type` first if you need validation.
    """
    v = unquote(value).strip()
    v = _strip_prefix(v, _DOI_URL_PREFIXES)
    v = _strip_prefix(v, _ORCID_URL_PREFIXES)
    v = _strip_prefix(v, _ROR_URL_PREFIXES)
    v = _strip_prefix(v, _HANDLE_URL_PREFIXES)
    return v


class PidInput(BaseModel):
    """Pydantic model for a single PID string.

    The `pid` field is validated and normalised on assignment.
    Use this as a request body schema when you need Pydantic's validation pipeline.
    For query-param validation, use `services/pid_validator.validate_and_normalise` instead.
    """

    pid: str

    @field_validator("pid")
    @classmethod
    def validate_pid(cls, v: str) -> str:
        pid_type = detect_pid_type(v)
        if pid_type is None:
            raise ValueError(
                "Unsupported PID format. Accepted types: DOI, Handle, URN:NBN, ARK."
            )
        return normalise_pid(v)

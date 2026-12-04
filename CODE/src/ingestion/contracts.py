"""Base Resumé Matrix and document-bridge contracts (Phase 1; new architecture).

These contracts do not exist in either source repo and are required by the new
``(Country, Domain)`` base-profile architecture:

- :class:`BaseProfileKey` — canonical country + domain identity, with ``UK``
  canonicalized to ``GB`` and ``GB`` deliberately **not** treated as the ``EU``
  template region (decision D6).
- :class:`BaseResumeVersion` — an immutable, pinnable base version carrying the
  document digest, evidence version, and parser provenance. Workflows pin an
  exact version; they never resolve a mutable "latest".
- :class:`ParsedDocument` / :class:`ParseDiagnostic` — normalized parser output
  with real source locators (page/paragraph); a page number is never invented.
- :class:`DocumentBridgeRequest` / :class:`DocumentBridgeResponse` — the bounded
  Python↔Node subprocess contract (decision D10), defined now and implemented in
  Phase 10.

Contracts only: no I/O, no subprocess, no database, no parser.
"""

from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

SCHEMA_VERSION = 1
BRIDGE_SCHEMA_VERSION = 1


class DomainId(str, Enum):
    """Known target domains. Extend via config, never by silent default."""

    DATA_ENGINEERING = "data_engineering"
    ANALYTICS = "analytics"


_UK_ALIASES = frozenset({"uk", "gb", "gbr", "united kingdom", "great britain", "england"})
_US_ALIASES = frozenset({"us", "usa", "united states", "united states of america"})
_DE_ALIASES = frozenset({"de", "deu", "germany"})

_DOMAIN_LABELS = {
    DomainId.DATA_ENGINEERING: "DataEng",
    DomainId.ANALYTICS: "Analyst",
}


def canonical_country_code(value: str) -> str:
    """Return a canonical ISO country code.

    ``UK``/``GB``/``United Kingdom`` → ``GB``. US and DE aliases are normalized.
    Unknown two/three-letter alpha codes are uppercased but **not** mapped to a
    template region; anything else raises so a caller cannot silently default.
    """
    text = str(value or "").strip().lower()
    if not text:
        raise ValueError("country code is required")
    if text in _UK_ALIASES:
        return "GB"
    if text in _US_ALIASES:
        return "US"
    if text in _DE_ALIASES:
        return "DE"
    if len(text) in (2, 3) and text.isalpha():
        return text.upper()
    raise ValueError(f"unrecognized country code: {value!r}")


def template_region_for(country_code: str) -> str | None:
    """Map a canonical country code to a resume template region, or ``None``.

    ``US`` → ``US``; ``DE`` → ``EU``. ``GB`` returns ``None`` on purpose: it is a
    country, not the EU template region, and must be chosen explicitly.
    """
    code = canonical_country_code(country_code)
    if code == "US":
        return "US"
    if code == "DE":
        return "EU"
    return None


class BaseProfileKey(BaseModel):
    """Immutable ``(country, domain)`` identity for a base-resume profile."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    country_code: str
    domain_id: DomainId

    @field_validator("country_code")
    @classmethod
    def _canonical_country(cls, value: str) -> str:
        return canonical_country_code(value)

    @property
    def profile_slug(self) -> str:
        return f"{self.country_code}_{_DOMAIN_LABELS[self.domain_id]}"


class SourceLocator(BaseModel):
    """Where a parsed fact or generated claim came from.

    For PDF sources ``page`` is set only when the parser reports a real page;
    otherwise it stays ``None``. DOCX sources use ``paragraph``/``section``.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    document: str
    page: int | None = Field(default=None, ge=1)
    paragraph: int | None = Field(default=None, ge=1)
    section: str = ""
    offset: int | None = Field(default=None, ge=0)


class ParseDiagnostic(BaseModel):
    """One parser attempt (bounded, retryable only for read-like failures)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    attempt: int = Field(default=1, ge=1)
    method: Literal["pdf_parse", "mammoth", "manual", "unknown"] = "unknown"
    ok: bool = False
    reason: str = ""
    duration_ms: int | None = Field(default=None, ge=0)
    retryable: bool = False


class ParsedDocument(BaseModel):
    """Normalized document-bridge output (contract only; no parser here)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: int = SCHEMA_VERSION
    document_id: str
    source_filename: str
    source_format: Literal["pdf", "docx"]
    document_digest: str = ""
    parser_version: str = "document-bridge/v1"
    sections: dict[str, str] = Field(default_factory=dict)
    plain_text: str = ""
    parsed_at: str = ""
    diagnostics: list[ParseDiagnostic] = Field(default_factory=list)


class DocumentBridgeRequest(BaseModel):
    """Python → Node request envelope (implemented in Phase 10)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: int = BRIDGE_SCHEMA_VERSION
    request_id: str
    operation: Literal["parse_document", "render_pdf"]
    source_path: str = ""
    target_format: Literal["", "pdf", "docx"] = ""
    options: dict[str, str] = Field(default_factory=dict)


class DocumentBridgeResponse(BaseModel):
    """Node → Python response envelope (bounded, machine-readable)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: int = BRIDGE_SCHEMA_VERSION
    request_id: str
    ok: bool = False
    document: ParsedDocument | None = None
    artifact_path: str = ""
    error: str = ""
    diagnostics: list[ParseDiagnostic] = Field(default_factory=list)


class BaseResumeVersion(BaseModel):
    """An immutable, pinnable base-resume version for a profile key."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: int = SCHEMA_VERSION
    profile_id: str
    key: BaseProfileKey
    version: int = Field(ge=1)
    document_digest: str = ""
    evidence_version: str = ""
    parser_version: str = "document-bridge/v1"
    filename: str = ""
    source_locator: SourceLocator | None = None
    created_at: str = ""


def base_profile_id(country_code: str, domain_id: DomainId | str, version: int) -> str:
    """Deterministic profile id, e.g. ``DE_DataEng_v2``."""
    key = BaseProfileKey(country_code=country_code, domain_id=domain_id)  # type: ignore[arg-type]
    return f"{key.profile_slug}_v{int(version)}"


__all__ = [
    "SCHEMA_VERSION",
    "BRIDGE_SCHEMA_VERSION",
    "DomainId",
    "canonical_country_code",
    "template_region_for",
    "BaseProfileKey",
    "SourceLocator",
    "ParseDiagnostic",
    "ParsedDocument",
    "DocumentBridgeRequest",
    "DocumentBridgeResponse",
    "BaseResumeVersion",
    "base_profile_id",
]

"""Cited contact research (Phase 13).

Turns manual CSV and StaffSpy imports (and an optional injected search adapter)
into structured :class:`ContactCandidate` records that always carry provenance.

Hard rules (see ``target.md`` section 12 and the Phase 13 prompt):

- Every contact cites a source (type/name/url) and an observation time.
- An email address is only ever copied from a source; it is **never generated**
  and is never marked ``email_verified`` by this module.
- Unconfirmed affiliation/identity is labelled ``uncertain``.
- Apollo live sourcing stays disabled (a blocked provider is rejected).
- No Telegram, no browser, no message sending here.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Iterable, Sequence

from pydantic import BaseModel, ConfigDict, Field

from src.workflow.domain import ContactReference, utc_now

RESEARCH_VERSION = "contact-research/v1"

# Providers that must never be called live from this module.
BLOCKED_PROVIDERS: frozenset[str] = frozenset({"apollo", "apollo_live", "apollo_api"})

_CONFIDENCE = {"high": 0.8, "medium": 0.55, "low": 0.3, "unknown": 0.2}


class ContactResearchError(RuntimeError):
    """Raised when contact research cannot proceed safely (e.g. blocked provider)."""


class ContactCandidate(BaseModel):
    """A sourced, cited contact candidate (never an invented one)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    contact_id: str
    workflow_id: str = ""
    company: str = ""
    name: str = ""
    title: str = ""
    channel: str = ""  # email | linkedin | unknown
    email: str = ""  # copied from a source only; never generated
    email_verified: bool = False  # never set true by this module
    email_source: str = ""
    linkedin_url: str = ""
    source_type: str = ""
    source_name: str = ""
    source_url: str = ""
    confidence: float = 0.0
    affiliation_confirmed: bool = False
    uncertain: bool = True
    citations: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    observed_at: str = Field(default_factory=utc_now)
    research_version: str = RESEARCH_VERSION


def provider_allowed(provider: str) -> bool:
    """Return False for blocked providers (Apollo live sourcing)."""
    return str(provider or "").strip().lower() not in BLOCKED_PROVIDERS


def reject_blocked_provider(provider: str) -> None:
    if not provider_allowed(provider):
        raise ContactResearchError(f"provider {provider!r} is disabled; use manual CSV / StaffSpy intake")


def _det_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha1("|".join(str(part) for part in parts).encode("utf-8")).hexdigest()[:20]
    return f"{prefix}_{digest}"


def _channel(email: str, linkedin_url: str) -> str:
    if email:
        return "email"
    if linkedin_url:
        return "linkedin"
    return "unknown"


def candidate_from_fields(
    *,
    company: str,
    name: str = "",
    title: str = "",
    email: str = "",
    linkedin_url: str = "",
    source_type: str,
    source_name: str = "",
    source_url: str = "",
    confidence: str = "unknown",
    workflow_id: str = "",
    citations: Sequence[str] = (),
) -> ContactCandidate:
    """Build a cited candidate from already-normalized fields."""
    company = str(company or "").strip()
    name = str(name or "").strip()
    email = str(email or "").strip()
    linkedin_url = str(linkedin_url or "").strip()
    score = _CONFIDENCE.get(str(confidence or "unknown").lower(), 0.2)
    confirmed = bool(company) and bool(name) and score >= 0.5
    citation_list: list[str] = [f"{source_type}:{source_name or 'unknown'}"]
    if source_url:
        citation_list.append(source_url)
    for extra in citations:
        if extra and extra not in citation_list:
            citation_list.append(extra)
    limitations: list[str] = []
    if email:
        limitations.append(f"email copied from {source_type}; not independently verified")
    if not confirmed:
        limitations.append("affiliation/identity is uncertain (missing name/company or low-confidence source)")
    contact_id = _det_id("contact", workflow_id, source_type, company.lower(), name.lower(), email.lower() or linkedin_url.lower())
    return ContactCandidate(
        contact_id=contact_id,
        workflow_id=workflow_id,
        company=company,
        name=name,
        title=str(title or "").strip(),
        channel=_channel(email, linkedin_url),
        email=email,
        email_verified=False,
        email_source=source_type if email else "",
        linkedin_url=linkedin_url,
        source_type=source_type,
        source_name=source_name or source_type,
        source_url=source_url,
        confidence=score,
        affiliation_confirmed=confirmed,
        uncertain=not confirmed,
        citations=citation_list,
        limitations=limitations,
    )


def candidates_from_contact_records(records: Iterable[Any], *, workflow_id: str = "", source_type: str = "manual_csv") -> list[ContactCandidate]:
    """Map neutral record objects (duck-typed voyage ``ContactRecord``) to candidates."""
    candidates: list[ContactCandidate] = []
    for record in records:
        confidence = getattr(getattr(record, "status", None), "confidence", "unknown")
        source_records = list(getattr(record, "source_records", []) or [])
        source_url = ""
        source_name = ""
        citations: list[str] = []
        if source_records:
            first = source_records[0]
            source_url = str(getattr(first, "source_url", "") or "")
            source_name = str(getattr(first, "source_name", "") or "")
        for source in source_records:
            label = str(getattr(source, "source_name", "") or getattr(source, "source_type", "") or "")
            if label and label not in citations:
                citations.append(label)
        candidates.append(
            candidate_from_fields(
                company=str(getattr(record, "company_name", "") or ""),
                name=str(getattr(record, "name", "") or ""),
                title=str(getattr(record, "title", "") or ""),
                email=str(getattr(record, "email", "") or ""),
                linkedin_url=str(getattr(record, "linkedin_url", "") or ""),
                source_type=source_type,
                source_name=source_name,
                source_url=source_url,
                confidence=str(confidence or "unknown"),
                workflow_id=workflow_id,
                citations=citations,
            )
        )
    return candidates


def contacts_from_csv(path: str | Path, *, workflow_id: str = "", source_type: str = "manual_csv") -> list[ContactCandidate]:
    """Reuse the manual CSV adapter; cited candidates only."""
    from src.etl.contact_import import import_contacts_csv

    records = import_contacts_csv(path)
    return candidates_from_contact_records(records, workflow_id=workflow_id, source_type=source_type)


def contacts_from_staffspy(
    path: str | Path,
    *,
    workflow_id: str = "",
    default_company: str = "",
    default_country: str = "",
) -> list[ContactCandidate]:
    """Reuse the StaffSpy CSV adapter; cited candidates only."""
    from src.etl.staffspy_import import import_staffspy_csv

    records = import_staffspy_csv(path, default_company=default_company, default_country=default_country)
    return candidates_from_contact_records(records, workflow_id=workflow_id, source_type="staffspy_csv")


def dedupe_candidates(candidates: Sequence[ContactCandidate]) -> list[ContactCandidate]:
    """Merge duplicates by email > linkedin > name+company, keeping the highest confidence."""
    by_key: dict[str, ContactCandidate] = {}
    for candidate in candidates:
        key = (
            f"email:{candidate.email.lower()}"
            if candidate.email
            else f"linkedin:{candidate.linkedin_url.lower()}"
            if candidate.linkedin_url
            else f"name:{candidate.company.lower()}|{candidate.name.lower()}"
        )
        existing = by_key.get(key)
        if existing is None or candidate.confidence > existing.confidence:
            by_key[key] = candidate
    return list(by_key.values())


def contact_references(candidates: Sequence[ContactCandidate]) -> list[ContactReference]:
    """Project candidates to the domain ``ContactReference`` stored on the workflow."""
    return [
        ContactReference(
            contact_id=candidate.contact_id,
            name=candidate.name,
            title=candidate.title,
            company=candidate.company,
            channel=candidate.channel,
            source_url=candidate.source_url,
            confidence=candidate.confidence,
            observed_at=candidate.observed_at,
        )
        for candidate in candidates
    ]


def contact_payload(candidate: ContactCandidate) -> dict[str, Any]:
    return {
        "contact_id": candidate.contact_id,
        "workflow_id": candidate.workflow_id,
        "company": candidate.company,
        "name": candidate.name,
        "title": candidate.title,
        "channel": candidate.channel,
        "email": candidate.email,
        "email_verified": candidate.email_verified,
        "email_source": candidate.email_source,
        "linkedin_url": candidate.linkedin_url,
        "source_type": candidate.source_type,
        "source_name": candidate.source_name,
        "source_url": candidate.source_url,
        "confidence": candidate.confidence,
        "affiliation_confirmed": candidate.affiliation_confirmed,
        "uncertain": candidate.uncertain,
        "citations": list(candidate.citations),
        "limitations": list(candidate.limitations),
        "observed_at": candidate.observed_at,
    }


def persist_contacts(store: Any, workflow_id: str, candidates: Sequence[ContactCandidate]) -> int:
    """Persist candidates to migration 007 ``outreach_contacts`` (idempotent)."""
    if store is None:
        return 0
    written = 0
    with store.transaction() as conn:
        for candidate in candidates:
            cursor = conn.execute(
                """
                INSERT OR REPLACE INTO outreach_contacts
                (contact_id, workflow_id, company, name, title, channel, email, email_verified, email_source,
                 linkedin_url, source_type, source_name, source_url, confidence, affiliation_confirmed, uncertain,
                 citations_json, limitations_json, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    candidate.contact_id,
                    workflow_id or candidate.workflow_id,
                    candidate.company,
                    candidate.name,
                    candidate.title,
                    candidate.channel,
                    candidate.email,
                    1 if candidate.email_verified else 0,
                    candidate.email_source,
                    candidate.linkedin_url,
                    candidate.source_type,
                    candidate.source_name,
                    candidate.source_url,
                    candidate.confidence,
                    1 if candidate.affiliation_confirmed else 0,
                    1 if candidate.uncertain else 0,
                    json.dumps(list(candidate.citations)),
                    json.dumps(list(candidate.limitations)),
                    candidate.model_dump_json(),
                    candidate.observed_at,
                ),
            )
            written += cursor.rowcount
    return written


def build_contact_research_node(*, candidates: Sequence[ContactCandidate] | dict[str, Sequence[ContactCandidate]], store: Any = None) -> Any:
    """Return a ``CONTACT_RESEARCH`` graph node over fixed/injected candidates."""

    def _for(workflow: Any) -> Sequence[ContactCandidate]:
        if callable(candidates):
            return candidates(workflow)  # type: ignore[operator]
        if hasattr(candidates, "get"):
            return candidates.get(workflow.workflow_id, [])  # type: ignore[union-attr]
        return candidates  # type: ignore[return-value]

    def contact_research_node(state: dict[str, Any]) -> dict[str, Any]:
        workflow = state["workflow"].model_copy(deep=True)
        found = dedupe_candidates(list(_for(workflow)))
        workflow.contacts = contact_references(found)
        if store is not None:
            try:
                persist_contacts(store, workflow.workflow_id, found)
            except Exception:
                pass
        return {
            "workflow": workflow,
            "contact_candidates": [contact_payload(candidate) for candidate in found],
        }

    return contact_research_node


__all__ = [
    "RESEARCH_VERSION",
    "BLOCKED_PROVIDERS",
    "ContactResearchError",
    "ContactCandidate",
    "provider_allowed",
    "reject_blocked_provider",
    "candidate_from_fields",
    "candidates_from_contact_records",
    "contacts_from_csv",
    "contacts_from_staffspy",
    "dedupe_candidates",
    "contact_references",
    "contact_payload",
    "persist_contacts",
    "build_contact_research_node",
]

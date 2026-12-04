"""Deterministic healthcare / life-sciences domain taxonomy (Phase 1).

Healthcare and pharmaceutical/life-sciences are related but NOT interchangeable.
This module gives the pipeline a small, reviewable vocabulary for distinguishing:

- ``EXACT``: the requirement's domain is directly verified in candidate evidence
  (e.g. JD asks for healthcare experience, evidence shows healthcare payer work).
- ``ADJACENT``: a related/transferable domain is verified, but NOT the requested
  one (e.g. JD asks for pharmaceutical clinical-trial experience, the candidate
  has only healthcare analytics evidence). Adjacent is context, never proof.
- ``NO_MATCH``: no domain signal on the requirement side, or no verified domain
  evidence on the candidate side.

Pure functions only: no LLM, no DB, no side effects. Matching and tailoring
call into this module; it never calls them.
"""

from __future__ import annotations

import re
from enum import Enum


class DomainLevel(str, Enum):
    EXACT = "exact"
    ADJACENT = "adjacent"
    NO_MATCH = "no_match"


HEALTHCARE = "healthcare"
PHARMA = "pharma"

#: Canonical healthcare-delivery / health-data phrases.
HEALTHCARE_TERMS: tuple[str, ...] = (
    "healthcare",
    "health care",
    "payer",
    "provider",
    "health analytics",
    "healthcare analytics",
    "population health",
    "hipaa",
    "hedis",
    "risk adjustment",
    "claims",
    "claims data",
    "health data",
    "clinical data",
    "health terminology",
    "clinical terminology",
    "member",
    "patient",
)

#: Canonical pharmaceutical / life-sciences phrases. These require their OWN
#: evidence; healthcare experience alone never satisfies them.
PHARMA_TERMS: tuple[str, ...] = (
    "pharmaceutical",
    "pharma",
    "biotech",
    "biotechnology",
    "life sciences",
    "drug development",
    "clinical trial",
    "clinical trials",
    "cdisc",
    "sdtm",
    "adam",
    "cdash",
    "gcp",
    "good clinical practice",
    "pharmacovigilance",
    "regulatory submission",
    "regulatory submissions",
    "fda submission",
)

#: Sibling domains: verified evidence in one may be noted as transferable
#: context for the other, but never as direct proof.
ADJACENT_DOMAINS: dict[str, frozenset[str]] = {
    HEALTHCARE: frozenset({PHARMA}),
    PHARMA: frozenset({HEALTHCARE}),
}

_TAXONOMY_VERSION = "domain-taxonomy/v1"


def _phrase_pattern(phrase: str) -> re.Pattern[str]:
    parts = [re.escape(part) for part in phrase.split()]
    return re.compile(r"\b" + r"\s+".join(parts) + r"\b", re.IGNORECASE)


_HEALTHCARE_PATTERNS = tuple(_phrase_pattern(term) for term in HEALTHCARE_TERMS)
_PHARMA_PATTERNS = tuple(_phrase_pattern(term) for term in PHARMA_TERMS)


def classify_text(text: str) -> frozenset[str]:
    """Return the set of domain keys (``healthcare``/``pharma``) mentioned in text."""
    blob = str(text or "")
    if not blob.strip():
        return frozenset()
    found: set[str] = set()
    if any(pattern.search(blob) for pattern in _HEALTHCARE_PATTERNS):
        found.add(HEALTHCARE)
    if any(pattern.search(blob) for pattern in _PHARMA_PATTERNS):
        found.add(PHARMA)
    return frozenset(found)


def evidence_text(evidence: object) -> str:
    """Concatenate the human-readable fields of a CandidateEvidence record."""
    parts: list[str] = []
    for attr in ("approved_skills", "approved_tools", "approved_responsibilities"):
        values = getattr(evidence, attr, None) or []
        parts.extend(str(item) for item in values)
    for attr in ("source_quote", "source_span", "project", "fact_type"):
        value = getattr(evidence, attr, None)
        if value:
            parts.append(str(value))
    metrics = getattr(evidence, "metrics", None) or []
    for metric in metrics:
        description = getattr(metric, "description", None)
        if description:
            parts.append(str(description))
    return "\n".join(parts)


def requirement_text(requirement: object) -> str:
    """Concatenate the human-readable fields of a JDRequirement record."""
    parts = [str(getattr(requirement, "text", None) or "")]
    for attr in ("skills", "tools"):
        parts.extend(str(item) for item in (getattr(requirement, attr, None) or []))
    return "\n".join(parts)


def match_level(requirement: object, evidence_items: object) -> DomainLevel:
    """Classify the domain relationship between one requirement and evidence.

    - No domain signal in the requirement -> ``NO_MATCH`` (caller leaves the
      requirement's match status untouched).
    - Required domain verified in the evidence -> ``EXACT``.
    - Only a sibling (adjacent) domain verified -> ``ADJACENT``.
    - Required domain absent from the evidence -> ``NO_MATCH``.
    """
    required = classify_text(requirement_text(requirement))
    if not required:
        return DomainLevel.NO_MATCH
    items = list(evidence_items or [])
    if not items:
        return DomainLevel.NO_MATCH
    verified: set[str] = set()
    for item in items:
        verified.update(classify_text(evidence_text(item)))
    if required & verified:
        return DomainLevel.EXACT
    for domain in required:
        siblings = ADJACENT_DOMAINS.get(domain, frozenset())
        if siblings & verified:
            return DomainLevel.ADJACENT
    return DomainLevel.NO_MATCH


def domain_tags_for_evidence(evidence: object) -> list[str]:
    """Return sorted domain tags for one evidence record (for UI badges)."""
    return sorted(classify_text(evidence_text(evidence)))


def describe_level(level: DomainLevel) -> str:
    return {
        DomainLevel.EXACT: "verified domain match",
        DomainLevel.ADJACENT: "adjacent/transferable domain only; direct experience not verified",
        DomainLevel.NO_MATCH: "no verified domain match",
    }[level]


__all__ = [
    "ADJACENT_DOMAINS",
    "HEALTHCARE",
    "HEALTHCARE_TERMS",
    "PHARMA",
    "PHARMA_TERMS",
    "DomainLevel",
    "classify_text",
    "describe_level",
    "domain_tags_for_evidence",
    "evidence_text",
    "match_level",
    "requirement_text",
]

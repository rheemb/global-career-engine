"""Rule-based immigration and relocation signal extraction (Phase 2).

Provenance: copied from career-voyage ``extraction/signal_extractor.py`` with the
model import retargeted to :mod:`etl.models`. Signals are **evidence links**, not
eligibility guarantees: a detected phrase records the source excerpt for review.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from src.etl.models import EvidenceRecord, ImmigrationSignals

VISA_PATTERNS = (
    r"visa sponsorship",
    r"sponsorship available",
    r"sponsor(?:ing)? your visa",
    r"visa support",
    r"foreign workers",
    r"international applicants",
    r"LMIA",
    r"Global Talent Stream",
    r"Critical Skills Employment Permit",
    r"482 visa",
    r"TSS visa",
    r"IND recognised sponsor",
    r"highly skilled migrant",
    r"EU Blue Card",
)

RELOCATION_PATTERNS = (
    r"relocation support",
    r"relocation assistance",
    r"relocation package",
    r"relocation provided",
    r"we relocate",
)

WORK_PERMIT_PATTERNS = (
    r"work permit",
    r"immigration support",
    r"employment permit",
    r"single permit",
    r"right to work support",
)


def extract_immigration_signals(
    text: str,
    country_terms: Iterable[str] | None = None,
    source_url: str = "",
) -> ImmigrationSignals:
    haystack = text or ""
    phrases: list[str] = []
    evidence: list[EvidenceRecord] = []

    visa = _collect_matches(haystack, VISA_PATTERNS, phrases, evidence, source_url)
    relocation = _collect_matches(haystack, RELOCATION_PATTERNS, phrases, evidence, source_url)
    work_permit = _collect_matches(haystack, WORK_PERMIT_PATTERNS, phrases, evidence, source_url)

    for term in country_terms or []:
        if re.search(re.escape(term), haystack, re.IGNORECASE):
            if term not in phrases:
                phrases.append(term)
            evidence.append(EvidenceRecord(source_url=source_url, excerpt=_excerpt(haystack, term)))
            lowered = term.lower()
            visa = visa or any(token in lowered for token in ("visa", "lmia", "global talent", "ind", "blue card", "sponsor"))
            work_permit = work_permit or any(token in lowered for token in ("permit", "work permit", "employment permit"))
            relocation = relocation or "relocation" in lowered

    return ImmigrationSignals(
        visa_sponsorship=visa,
        relocation_support=relocation,
        work_permit_support=work_permit,
        official_sponsor_match=False,
        signal_phrases=sorted(set(phrases), key=str.lower),
        evidence=evidence,
    )


def _collect_matches(
    text: str,
    patterns: Iterable[str],
    phrases: list[str],
    evidence: list[EvidenceRecord],
    source_url: str,
) -> bool:
    found = False
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if not match:
            continue
        found = True
        phrase = match.group(0)
        phrases.append(phrase)
        evidence.append(EvidenceRecord(source_url=source_url, excerpt=_excerpt(text, phrase)))
    return found


def _excerpt(text: str, phrase: str, radius: int = 90) -> str:
    match = re.search(re.escape(phrase), text, re.IGNORECASE)
    if not match:
        return text[: radius * 2].strip()
    start = max(0, match.start() - radius)
    end = min(len(text), match.end() + radius)
    return " ".join(text[start:end].split())


__all__ = [
    "VISA_PATTERNS",
    "RELOCATION_PATTERNS",
    "WORK_PERMIT_PATTERNS",
    "extract_immigration_signals",
]

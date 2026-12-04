"""Date and freshness extraction helpers (Phase 2).

Provenance: copied from career-voyage ``extraction/date_extractor.py`` with the
model import retargeted to :mod:`etl.models`. ``classify_freshness`` and friends
accept an injected ``reference`` datetime so tests can use a fixed clock.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

from src.etl.models import Freshness

RELATIVE_DATE_PATTERNS = (
    re.compile(r"\bposted\s+(today|yesterday)\b", re.IGNORECASE),
    re.compile(r"\b(\d+)\s+(hour|hours|day|days|week|weeks|month|months)\s+ago\b", re.IGNORECASE),
)


def parse_date(value: str | None, reference: datetime | None = None) -> date | None:
    if not value:
        return None
    reference = reference or datetime.now(timezone.utc)
    text = str(value).strip()
    lowered = text.lower()
    if "today" in lowered:
        return reference.date()
    if "yesterday" in lowered:
        return (reference - timedelta(days=1)).date()
    relative = re.search(r"(\d+)\s+(hour|hours|day|days|week|weeks|month|months)\s+ago", lowered)
    if relative:
        amount = int(relative.group(1))
        unit = relative.group(2)
        if unit.startswith("hour"):
            return (reference - timedelta(hours=amount)).date()
        if unit.startswith("day"):
            return (reference - timedelta(days=amount)).date()
        if unit.startswith("week"):
            return (reference - timedelta(days=amount * 7)).date()
        if unit.startswith("month"):
            return (reference - timedelta(days=amount * 30)).date()

    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%B %d, %Y", "%B %d %Y", "%b %d, %Y", "%b %d %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def extract_date_from_text(text: str, reference: datetime | None = None) -> date | None:
    if not text:
        return None
    reference = reference or datetime.now(timezone.utc)
    for pattern in RELATIVE_DATE_PATTERNS:
        match = pattern.search(text)
        if match:
            parsed = parse_date(match.group(0), reference)
            if parsed:
                return parsed

    explicit_patterns = (
        r"\b\d{4}-\d{2}-\d{2}\b",
        r"\b\d{1,2}/\d{1,2}/\d{4}\b",
        r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\s+\d{1,2},?\s+\d{4}\b",
    )
    for pattern in explicit_patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            parsed = parse_date(match.group(0), reference)
            if parsed:
                return parsed
    return None


def classify_freshness(posting_date: str | date | None, days: int = 30, reference: datetime | None = None) -> Freshness:
    reference = reference or datetime.now(timezone.utc)
    if isinstance(posting_date, str):
        parsed = parse_date(posting_date, reference)
    else:
        parsed = posting_date
    if parsed is None:
        return "unknown"

    age_days = (reference.date() - parsed).days
    if age_days < 0:
        age_days = 0
    if age_days <= 7:
        return "fresh_7d"
    if age_days <= max(days, 30):
        return "fresh_30d"
    return "older"


def date_from_hours_old(hours_old: int, reference: datetime | None = None) -> date:
    reference = reference or datetime.now(timezone.utc)
    return (reference - timedelta(hours=hours_old)).date()


__all__ = [
    "RELATIVE_DATE_PATTERNS",
    "parse_date",
    "extract_date_from_text",
    "classify_freshness",
    "date_from_hours_old",
]

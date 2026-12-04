"""Provider contract for the discovery chain (stage-2 §2.2, plan doc 04).

A discovery provider turns a search request into :class:`DiscoveryHit`s —
lightweight rows keyed by the board's listing URL. Canonical-apply-URL
resolution and ledger merging happen downstream (``canonical.py`` /
``ledger.py``), so providers stay dumb and injectable (no network in tests).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol

from src.etl.job_boards import JobBoardSearchRequest
from src.etl.models import JobRecord


@dataclass(frozen=True)
class DiscoveryHit:
    """One job sighting from one board, pre-dedupe."""

    title: str
    company: str
    location: str
    listing_url: str
    source: str  # board name ('linkedin'...) or 'brave-xray' | 'serpapi-google-jobs'
    posted_age_hours: int | None = None
    apply_url_hint: str = ""
    job_url_direct: str = ""
    posted_at: str | None = None
    timestamp_source: str = ''
    timestamp_precision: str = 'unknown'
    retrieved_at: str = ''
    job_url: str = ''
    provider: str = ''
    provider_id: str = ''
    jd_refs: tuple[str, ...] = ()
    detail_status: str = 'disabled'
    filter_evidence: dict[str, Any] = field(default_factory=dict)


class DiscoveryProvider(Protocol):
    """A search callable with a stable name for the run ledger."""

    name: str

    def search(self, request: JobBoardSearchRequest) -> list[DiscoveryHit]: ...


def _posted_age_hours(posting_date: str | None) -> int | None:
    if not posting_date:
        return None
    text = str(posting_date).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    delta = datetime.now(timezone.utc) - parsed
    return int(delta.total_seconds() // 3600) if delta.total_seconds() >= 0 else None


def default_json_fetcher(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 25.0,
) -> Any:
    """GET ``url`` and return the parsed JSON body.

    The one shared HTTP path for the metered X-ray providers (stage-5 §2.2/2.3)
    — reuses ``requests``, the client ``src/etl/url_import.py`` already uses
    (house rule: no new dependencies). Tests inject their own fetcher and
    never touch this.
    """
    import requests

    response = requests.get(url, params=params or {}, headers=headers or {}, timeout=timeout)
    response.raise_for_status()
    return response.json()


def freshness_for_days(days: Any) -> tuple[str, str]:
    """Q5.2 freshness mapping: ``posted_within_days`` → ``(Brave, Google)``.

    ≤24h (1 day) → ``pd`` / ``qdr:d``; ≤168h (7 days) → ``pw`` / ``qdr:w``;
    otherwise → ``pm`` / ``qdr:m``.
    """
    try:
        window = int(days or 1)
    except (TypeError, ValueError):
        window = 1
    if window <= 1:
        return "pd", "qdr:d"
    if window <= 7:
        return "pw", "qdr:w"
    return "pm", "qdr:m"


def scrub_secret(message: Any, secret: str) -> str:
    """Remove ``secret`` from a message before it can reach a log/payload.

    SerpApi puts ``api_key`` in the query string, so transport errors may echo
    the full URL — the key must never appear in ``per_provider_json`` or any
    error surface (stage-5 §2.3).
    """
    text = str(message)
    if secret:
        text = text.replace(secret, "***")
    return text


def hits_from_job_records(records: list[JobRecord], *, retrieved_at: str = '') -> list[DiscoveryHit]:
    """Map adapter JobRecords to hits (stage-2 §2.3, updated for GCE-003).

    ``listing_url`` carries the source board listing URL;
    ``job_url_direct`` preserves the direct employer URL;
    ``apply_url_hint`` only carries direct apply URLs distinct from board listings.
    """
    hits: list[DiscoveryHit] = []
    for record in records:
        listing_url = str(record.source_url or record.apply_url or "").strip()
        if not listing_url:
            continue  # a hit without any URL can never dedupe or import
        source = str(record.source_site or record.source_type or "").strip() or "unknown"
        direct = str(getattr(record, "job_url_direct", "") or "").strip()
        hint = direct if direct else (str(record.apply_url or "") if record.apply_url and record.apply_url != listing_url else "")
        evidence = {"text": record.description, "text_complete": False} if record.description else {}
        title = record.job_title
        # An explicit work-mode suffix can supply evidence even when the board
        # omitted a structured field. Leave mixed or negated titles unknown.
        if re.search(r"\bon[- ]site\)?\s*$", title, re.IGNORECASE) and not re.search(
            r"\b(?:remote|hybrid|not|non)\b", title, re.IGNORECASE
        ):
            evidence.update(mode="onsite", mode_source="provider_title")
        hits.append(
            DiscoveryHit(
                title=record.job_title,
                company=record.company_name,
                location=record.location,
                listing_url=listing_url,
                source=source,
                posted_age_hours=_posted_age_hours(record.posting_date),
                apply_url_hint=hint,
                job_url_direct=direct,
                job_url=record.job_url,
                provider=record.source_provider or source,
                provider_id=record.provider_id,
                jd_refs=tuple(record.jd_refs),
                detail_status=record.detail_status,
                posted_at=record.posting_date,
                timestamp_source=f'jobspy:{source}:date_posted',
                timestamp_precision='instant' if 'T' in str(record.posting_date or '') else 'day',
                retrieved_at=retrieved_at,
                filter_evidence=evidence,
            )
        )
    return hits


__all__ = [
    "DiscoveryHit",
    "DiscoveryProvider",
    "default_json_fetcher",
    "freshness_for_days",
    "scrub_secret",
    "hits_from_job_records",
]

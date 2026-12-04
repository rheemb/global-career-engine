"""X-ray query composer (stage-4 §2.1; signature frozen for stage-5).

Pure, no I/O — the single source of truth for the boolean ``site:`` query the
Brave/SerpApi X-ray providers send *and* for the live preview the Discovery
view renders through ``GET /api/discovery/xray/preview``.

Format (mockup rev 2)::

    site:lever.co OR site:boards.greenhouse.io ("data engineer") (remote OR "united states")

Rules:
- sites are normalized to ``site:<domain>`` — a leading ``site:``, the
  scheme, and any path/query/fragment are stripped; bare domains pass
  through; results are deduped case-insensitively in input order;
- the role is quoted and parenthesized (as in the mockup preview);
- the location clause is added only when present;
- everything is joined with single spaces; empty inputs yield ``""``.

``sites`` accepts either a list or a comma-joined string so the route and the
providers can share it.
"""

from __future__ import annotations

import re
from typing import Iterable

__all__ = ["compose_xray_query", "query_for_request", "normalize_xray_sites"]


def _split_sites(sites: Iterable[str] | str) -> list[str]:
    if isinstance(sites, str):
        return [part for part in (piece.strip() for piece in sites.split(",")) if part]
    return [str(part or "") for part in (sites or [])]


def _normalize_site(raw: str) -> str:
    """``HTTPS://Boards.Greenhouse.io/acme/jobs/1`` → ``boards.greenhouse.io``."""
    value = str(raw or "").strip()
    if value[:5].lower() == "site:":
        value = value[5:].strip()
    if "://" in value:
        value = value.split("://", 1)[1]
    value = value.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    value = value.strip().strip(".,;")
    while value.lower().startswith("www."):
        value = value[4:]
    if not re.fullmatch(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", value, re.IGNORECASE):
        return ""
    return value.lower()


def normalize_xray_sites(sites: Iterable[str] | str) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in _split_sites(sites):
        site = _normalize_site(raw)
        if site and site not in seen:
            seen.add(site)
            normalized.append(site)
    return normalized


def compose_xray_query(sites: Iterable[str] | str, role: str, location: str = "") -> str:
    """Compose the boolean X-ray query string (see module docstring)."""
    parts: list[str] = []
    normalized = [f"site:{site}" for site in normalize_xray_sites(sites)]
    if normalized:
        group = " OR ".join(normalized)
        parts.append(f'({group})' if len(normalized) > 1 else group)

    role_text = str(role or "").strip()
    if role_text:
        if role_text.startswith('"') and role_text.endswith('"') and len(role_text) > 1:
            role_text = role_text[1:-1]
        role_text = role_text.replace('"', '').replace('\\', '')
        parts.append(f'("{role_text}")')

    location_text = str(location or "").strip()
    if location_text:
        if not (location_text.startswith("(") and location_text.endswith(")")):
            location_text = f"({location_text})"
        parts.append(location_text)

    return " ".join(parts)


def query_for_request(request: object) -> str:
    """Return the versioned profile query, with a legacy request fallback."""
    compiled = str(getattr(request, "search_query", "") or "").strip()
    if compiled:
        return compiled
    return compose_xray_query(
        getattr(request, "xray_sites", []) or [],
        str(getattr(request, "role_keyword", "") or ""),
        str(getattr(request, "location", "") or ""),
    )


def xray_preview(sites: Iterable[str] | str, role: str, location: str = '', hours: int = 24) -> dict:
    from urllib.parse import urlencode
    from src.etl.discovery.recency import exact_hours
    hours = exact_hours(hours)
    query = compose_xray_query(sites, role, location)
    return {'query': query, 'google_url': 'https://www.google.com/search?' + urlencode({'q':query,'tbs':f'qdr:h{hours}'}),
            'posted_within_hours': hours, 'posting_time_verified': False,
            'precision_note': 'Google web freshness request, not verified employer posting time.'}


def profile_xray_preview(profile: dict, hours: int | str | None = None) -> dict:
    from urllib.parse import urlencode
    from src.etl.discovery.recency import exact_hours
    from src.etl.discovery.scopes import criteria_revision
    from src.workflow.search_profiles import QUERY_VERSION, compile_search_profile

    normalized = compile_search_profile(profile)
    window = exact_hours(hours if hours is not None else normalized["profile"].get("posted_within_hours", 24))
    query = str(normalized["search_query"])
    return {
        "query": query,
        "google_url": "https://www.google.com/search?" + urlencode({"q": query, "tbs": f"qdr:h{window}"}),
        "posted_within_hours": window,
        "posting_time_verified": False,
        "precision_note": "Google web freshness request, not verified employer posting time.",
        "query_version": QUERY_VERSION,
        "criteria_revision": criteria_revision(profile),
        "provider_hard_filter_guarantees": [],
        "downstream_hard_filters": normalized["hard_filters"],
        "query_only_fields": normalized["query_only_fields"],
    }

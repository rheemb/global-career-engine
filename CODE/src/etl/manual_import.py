"""Deterministic manual-URL intake helpers (Phase 6 supporting port).

Provenance: reduced from ``layoff-pilot/src/layoff_pilot/manual_import.py``. The
worker's URL-command path needs a deterministic ``job_from_url`` fallback; the
source's ``write_manual_url_import`` (which called an LLM URL agent) is dropped
because the destination URL analysis is deterministic (see :mod:`etl.url_import`)
and this module performs no I/O.

Deliberate change: the fabricated ``"score": "4.0"`` priority default is removed;
discovery priority is computed by :mod:`etl.scoring`.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from src.etl.url_import import guess_company_from_url


def is_http_url(value: str) -> bool:
    parsed = urlparse((value or "").strip())
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def job_from_url(url: str) -> dict[str, str]:
    """Derive a minimal, deterministic job row from a URL (no network/LLM)."""
    cleaned = (url or "").strip()
    parsed = urlparse(cleaned)
    company = guess_company_from_url(cleaned)
    slug = parsed.path.rstrip("/").split("/")[-1]
    slug = re.sub(r"[_-]ref\d+.*$", "", slug, flags=re.IGNORECASE)
    title = re.sub(r"[-_]+", " ", slug).strip().title() or "Unknown Role"
    return {
        "company": company,
        "title": title,
        "url": cleaned,
        "apply_url": cleaned,
        "score": "",
        "source": "manual_url",
    }


__all__ = ["is_http_url", "job_from_url"]

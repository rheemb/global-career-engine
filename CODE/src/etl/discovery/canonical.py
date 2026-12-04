"""Canonical navigation locator and proof-bearing destination seam (GCE-003).

Legacy callers may still obtain a normalized *navigation candidate*. Its string
is NOT verification or employer/requisition identity. Promotion must consume
ResolutionResult and validate_resolution; discovery persists that separate state.
No apply hint is accepted without inspection, including trusted ATS hostnames.
"""
from __future__ import annotations

from urllib.parse import urlsplit
from src.etl.dedupe import _normalize_url
from src.etl.url_trust import classify_trusted_ats_host, validate_public_url, validate_redirect_hop
from src.etl.discovery.resolution import DestinationResolver, ResolutionResult, validate_resolution

MAX_HOPS = 5
TIMEOUT_SECONDS = 5.0


def is_ats_apply_url(url: str) -> bool:
    """A path/host classification only; never destination proof."""
    return bool(classify_trusted_ats_host(url) and urlsplit(url).path.rstrip('/').endswith('/apply'))


def resolve_canonical_apply_url(listing_url: str, apply_url_hint: str = '', *, fetcher=None) -> str:
    """Compatibility navigation locator, not a verified apply destination.

    With no injected inspector there is no network and no promotion. Redirects
    remain usable for navigation/dedupe compatibility only, never for Prepare.
    """
    fallback = _normalize_url(listing_url)
    if not validate_public_url(listing_url) or fetcher is None:
        return fallback
    current = listing_url
    visited = set()
    try:
        for _ in range(MAX_HOPS):
            if current in visited:
                return fallback
            visited.add(current)
            next_url = fetcher(current)
            if not next_url or next_url == current:
                return _normalize_url(current)
            if not isinstance(next_url, str):
                return fallback
            target = validate_redirect_hop(current, next_url)
            if not target:
                return fallback
            current = target
    except Exception:  # Navigation failures remain unverified source sightings.
        return fallback
    return fallback


def resolve_destination(observation, *, fetcher=None, expected_identity=None, candidate_urls=None) -> ResolutionResult:
    return DestinationResolver(fetcher=fetcher).resolve(observation,
        expected_identity=expected_identity, candidate_urls=candidate_urls)


__all__ = ['MAX_HOPS', 'TIMEOUT_SECONDS', 'is_ats_apply_url', 'resolve_canonical_apply_url',
           'resolve_destination', 'ResolutionResult', 'validate_resolution']

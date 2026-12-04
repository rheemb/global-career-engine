"""ATS hostname and redirect trust contract (GCE-004).

Classification is not employer association or requisition proof. Every fetch and
redirect must independently validate its URL; DNS checks belong at transport time.
"""
from __future__ import annotations

import ipaddress
import re
import socket
from typing import Final
from urllib.parse import urljoin, urlsplit

TRUSTED_ATS_DOMAINS: Final[dict[str, str]] = {
    "workday": "myworkdayjobs.com", "greenhouse": "greenhouse.io",
    "lever": "lever.co", "ashby": "ashbyhq.com",
    "smartrecruiters": "smartrecruiters.com", "icims": "icims.com",
}
_ICIMS_ROUTE = re.compile(
    r'https://([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.icims\.com)'
    r'/jobs/([0-9]{1,20})/([a-zA-Z0-9_-]{1,160})/(job|apply|review|confirmation|login|register)'
    r'(?:\?mode=(job|apply))?'
)


def icims_route(url: str) -> tuple[str, str, str, str] | None:
    """Return the exact tenant, requisition, stage, and slug for a bounded hosted route."""
    match = _ICIMS_ROUTE.fullmatch(url) if isinstance(url, str) else None
    if not match:
        return None
    tenant, requisition, slug, stage, mode = match.groups()
    if mode and mode != stage:
        return None
    return tenant, requisition, 'posting' if stage == 'job' else stage, slug


_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")


def normalize_host(host_or_url: str) -> str:
    """Return an unambiguous ASCII host, or empty; never repair unsafe input."""
    raw = str(host_or_url or "")
    if not raw or raw != raw.strip():
        return ""
    if any(c.isspace() or ord(c) < 32 for c in raw) or '\\' in raw:
        return ""
    try:
        if "://" in raw or raw.startswith("//"):
            parts = urlsplit(raw)
            if not parts.netloc.isascii() or '%' in parts.netloc:
                return ''
            if parts.scheme and parts.scheme.lower() not in {"http", "https"}:
                return ""
            if not parts.netloc or parts.username is not None or parts.password is not None:
                return ""
            authority = parts.netloc
            if authority.startswith("["):
                port_suffix = authority.partition("]")[2]
                if port_suffix and not re.fullmatch(r":[0-9]+", port_suffix):
                    return ""
            elif ":" in authority and not re.fullmatch(r"[0-9]+", authority.rpartition(":")[2]):
                return ""
            if parts.port not in {None, 80, 443}:
                return ""
            host = parts.hostname or ""
            if authority.startswith("["):
                ipaddress.IPv6Address(host)
        else:
            host = raw
        if not host.isascii() or any(c in host for c in '%@'):
            return ''
        host = host.lower()
        if not host or host.endswith('.') or len(host) > 253:
            return ""
        try:
            return str(ipaddress.ip_address(host))
        except ValueError:
            pass
        if any(not _LABEL.fullmatch(label) or label.startswith('xn--') for label in host.split('.')):
            return ""
        return host
    except (ValueError, TypeError):
        return ""


def is_private_or_local_host(host: str) -> bool:
    """Reject local/reserved IP literals and ambiguous numeric address spellings."""
    normalized = normalize_host(host)
    if not normalized or normalized in {"localhost", "local", "invalid", "test", "example"}:
        return True
    if normalized.endswith((".localhost", ".local", ".invalid", ".test", ".example")):
        return True
    try:
        address = ipaddress.ip_address(normalized)
        return not address.is_global or address.is_multicast
    except ValueError:
        # URL clients also accept legacy inet_aton forms: 127.1, integer/hex IPs.
        try:
            socket.inet_aton(normalized)
            return True
        except OSError:
            return '.' not in normalized


def is_trusted_subdomain(host: str, base_domain: str) -> bool:
    """Exact host or dot-delimited subdomain; invalid input never normalizes in."""
    host, base = normalize_host(host), normalize_host(base_domain)
    return bool(host and base and (host == base or host.endswith('.' + base)))


def validate_public_url(url: str) -> str | None:
    """Validate URL syntax/public host without I/O (DNS is checked before fetch)."""
    raw = str(url or '')
    host = normalize_host(raw)
    try:
        parts = urlsplit(raw)
        if parts.scheme.lower() not in {'http', 'https'} or not host or is_private_or_local_host(host):
            return None
        # An ATS-looking host with a foreign suffix is not a custom ATS domain.
        if any(base in host and not is_trusted_subdomain(host, base) for base in TRUSTED_ATS_DOMAINS.values()):
            return None
        return raw
    except ValueError:
        return None


def public_addresses(url: str) -> tuple[str, ...]:
    """Resolve a validated fetch target; reject mixed private/public DNS answers."""
    if not validate_public_url(url):
        raise ValueError('unsafe_fetch_url')
    parts = urlsplit(url)
    rows = socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == 'https' else 80), type=socket.SOCK_STREAM)
    addresses = tuple(dict.fromkeys(row[4][0] for row in rows))
    if not addresses or any(not ipaddress.ip_address(addr).is_global or
                            ipaddress.ip_address(addr).is_multicast for addr in addresses):
        raise ValueError('unsafe_dns_address')
    return addresses


def classify_trusted_ats_host(url: str) -> str | None:
    """Classify an ATS hostname only; no job verification is implied."""
    if not validate_public_url(url):
        return None
    host = normalize_host(url)
    return next((ats for ats, base in TRUSTED_ATS_DOMAINS.items() if is_trusted_subdomain(host, base)), None)


def is_trusted_ats_url(url: str, expected_ats: str | None = None) -> bool:
    detected = classify_trusted_ats_host(url)
    return detected is not None and (expected_ats is None or detected == expected_ats.lower())


def validate_redirect_hop(current_url: str, location_header: str) -> str | None:
    """Recheck both ends of each redirect, rejecting HTTPS downgrades."""
    if not validate_public_url(current_url) or not location_header:
        return None
    raw = str(location_header)
    if raw != raw.strip() or any(c.isspace() for c in raw) or '\\' in raw:
        return None
    try:
        target = urljoin(current_url, raw)
        if urlsplit(current_url).scheme == 'https' and urlsplit(target).scheme != 'https':
            return None
        return validate_public_url(target)
    except ValueError:
        return None


__all__ = ['TRUSTED_ATS_DOMAINS', 'normalize_host', 'is_private_or_local_host',
           'is_trusted_subdomain', 'classify_trusted_ats_host', 'is_trusted_ats_url',
           'validate_public_url', 'public_addresses', 'validate_redirect_hop']

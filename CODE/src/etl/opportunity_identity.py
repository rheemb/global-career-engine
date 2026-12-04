"""Shared opportunity identity evidence consumed by discovery and intake.

URL keys constrain identity matching but never establish destination proof.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit, parse_qs

from pydantic import BaseModel, ConfigDict, Field
from src.etl.url_trust import classify_trusted_ats_host, icims_route, normalize_host
from src.workflow.contracts import SourceObservation


class RequisitionIdentity(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    employer_id: str = Field(min_length=1)
    issuer: str = Field(min_length=1)
    requisition_id: str = Field(min_length=1)


def url_requisition(url: str) -> tuple[str, str] | None:
    """Issuer includes tenant/board, not merely the ATS vendor name."""
    ats = classify_trusted_ats_host(url)
    if not ats:
        return None
    parts = urlsplit(url)
    path = [p for p in parts.path.split('/') if p]
    host = normalize_host(url)
    query = parse_qs(parts.query, keep_blank_values=True)
    if ats == 'icims':
        route = icims_route(url)
        return (f'icims:{route[0]}', route[1]) if route and route[2] in {'posting', 'apply'} else None
    if ats in {'lever', 'ashby'} and len(path) >= 2:
        if path[1] in {'embed', 'apply', 'login'} or (len(path) > 2 and path[2:] != ['apply']):
            return None
        aliases = query.get('ashby_jid', []) if ats == 'ashby' else []
        if aliases and aliases != [path[1]]:
            return None
        return f'{ats}:{host}:{path[0]}', path[1]
    if ats == 'greenhouse' and len(path) >= 2 and path[0] not in {'embed', 'jobs'}:
        if path[1] != 'jobs' or len(path) < 3 or not path[2].isdigit() or path[3:] not in ([], ['apply']):
            return None
        aliases = query.get('gh_jid', [])
        if aliases and aliases != [path[2]]:
            return None
        return f'{ats}:{host}:{path[0]}', path[2]
    if ats == 'workday' and path:
        route = path[1:] if re.fullmatch(r'[a-z]{2}-[a-z]{2}', path[0], re.I) else path
        if len(route) < 3 or route[1] != 'job':
            return None
        posting = route[2:]
        if posting[-1] in {'applyManually', 'autofillWithResume'}:
            posting = posting[:-1]
        if posting and posting[-1] == 'apply':
            posting = posting[:-1]
        if posting:
            match = re.search(r'(?:^|_)((?:JR|R)[-_]?\d+)(?:-\d+)?$', posting[-1], re.I)
            if match:
                return f'{ats}:{host}:{route[0]}', match.group(1).upper()
    return None


def source_sighting(*, provider: str, source_url: str, provider_id: str = '',
                    job_url: str = '', job_url_direct: str = '', jd_refs=(),
                    observed_at: datetime | None = None, opportunity_id: str = '',
                    country: str | None = None) -> SourceObservation:
    """Stable per-source key, independent of destination changes.

    The provisional opaque opportunity key does not merge different sources.
    GCE-017's future registry can supply its durable opportunity_id explicitly.
    """
    key = json.dumps([provider, provider_id or source_url], separators=(',', ':'))
    token = hashlib.sha256(key.encode()).hexdigest()
    return SourceObservation(observation_id='obs_' + token,
        opportunity_id=opportunity_id or 'opp_' + token, provider=provider,
        provider_id=provider_id or None, source_url=source_url,
        job_url=job_url or None, job_url_direct=job_url_direct or None,
        jd_refs=list(jd_refs), observed_at=observed_at or datetime.now(timezone.utc), country=country)

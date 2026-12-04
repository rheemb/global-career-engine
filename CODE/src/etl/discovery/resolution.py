"""Proof-bearing destination resolution (GCE-003).

Transport/inspection is injected and bounded. Provider hints, readable JDs,
redirect strings and ATS classification never confer verification. Inspectors
return observations, not a verification flag. The resolver alone compares the
source's issuer-qualified identity against observed employer/posting/form facts.
The accepted M0 v1 wire schema is retained; this is the destination/v2 consumer.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Callable, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator
from src.etl.opportunity_identity import RequisitionIdentity, url_requisition
from src.etl.url_trust import icims_route, is_trusted_ats_url, validate_public_url, validate_redirect_hop, normalize_host
from src.workflow.contracts import SourceObservation

MAX_REDIRECT_HOPS = 5
MAX_REQUESTS = 8
PROOF_VALIDITY_HOURS = 24


class ResolutionState(str, Enum):
    UNRESOLVED = 'UNRESOLVED'
    BOARD_NATIVE_APPLICATION = 'BOARD_NATIVE_APPLICATION'
    VERIFIED_EMPLOYER_POSTING = 'VERIFIED_EMPLOYER_POSTING'
    VERIFIED_APPLICATION_DESTINATION = 'VERIFIED_APPLICATION_DESTINATION'
    REDIRECT_REQUIRED = 'REDIRECT_REQUIRED'
    EXPIRED = 'EXPIRED'
    LOGIN_REQUIRED = 'LOGIN_REQUIRED'


class PageObservation(BaseModel):
    """Service-owned inspection output, never populated from provider apply fields.

    Identity must be read from this job's content, not inferred from title/host.
    employer_hosts records independently established employer associations for
    custom domains; association_refs identifies that supporting observation.
    apply_links are content-owned links (including rendered links), not guesses.
    """
    model_config = ConfigDict(extra='forbid', frozen=True)
    url: str
    observed_at: datetime
    reference: str = Field(min_length=1)
    content_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    status_code: int = 200
    location: str = ''
    identity: RequisitionIdentity | None = None
    jd_refs: tuple[str, ...] = ()
    employer_hosts: tuple[str, ...] = ()
    association_refs: tuple[str, ...] = ()
    kind: Literal['posting', 'application', 'board_native', 'login', 'expired', 'unknown'] = 'unknown'
    apply_links: tuple[str, ...] = ()
    method: Literal['http', 'rendered', 'official_feed'] = 'http'


class ResolutionResult(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    schema_version: Literal['gce-destination/v2'] = 'gce-destination/v2'
    observation: SourceObservation
    source_url: str
    posting_url: str | None = None
    apply_url: str | None = None
    state: ResolutionState = ResolutionState.UNRESOLVED
    candidates: tuple[str, ...] = ()
    identity: RequisitionIdentity | None = None
    evidence: tuple[PageObservation, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    jd_refs: tuple[str, ...] = ()
    checked_at: datetime | None = None
    expires_at: datetime | None = None
    reason_code: str = Field(min_length=1)
    evidence_digest: str = ''
    revision: int = Field(default=1, ge=1)

    @property
    def application_verified(self) -> bool:
        return self.state == ResolutionState.VERIFIED_APPLICATION_DESTINATION

    @property
    def posting_verified(self) -> bool:
        return self.state in {ResolutionState.VERIFIED_EMPLOYER_POSTING, ResolutionState.VERIFIED_APPLICATION_DESTINATION}

    @model_validator(mode='after')
    def verified_shape(self):
        if self.source_url != self.observation.source_url:
            raise ValueError('source_observation_mismatch')
        if self.posting_verified:
            if not all((self.identity, self.posting_url, self.checked_at, self.expires_at,
                        self.evidence, self.evidence_refs, self.jd_refs, self.observation.jd_refs)):
                raise ValueError('verified_result_requires_identity_observations_jd_time')
            if self.checked_at.tzinfo is None or self.expires_at.tzinfo is None or self.expires_at <= self.checked_at:
                raise ValueError('invalid_proof_time')
            if self.expires_at - self.checked_at > timedelta(hours=PROOF_VALIDITY_HOURS):
                raise ValueError('proof_lifetime_exceeds_policy')
            if self.application_verified and not self.apply_url:
                raise ValueError('application_proof_requires_application_url')
            if self.evidence_digest != proof_digest(self):
                raise ValueError('proof_digest_mismatch')
        elif self.apply_url is not None:
            raise ValueError('unverified_result_cannot_supply_application_url')
        return self


def proof_digest(result: ResolutionResult | dict) -> str:
    data = result.model_dump(mode='json') if isinstance(result, ResolutionResult) else dict(result)
    data.pop('evidence_digest', None)
    return 'sha256:' + hashlib.sha256(json.dumps(data, sort_keys=True, separators=(',', ':'), default=str).encode()).hexdigest()


def _aware(value: datetime) -> bool:
    return value.tzinfo is not None and value.utcoffset() is not None


def _icims_identity_route(url: str, identity: RequisitionIdentity | None) -> tuple | None:
    route = icims_route(url)
    if (route and route[2] in {'posting', 'apply'} and identity
            and (f'icims:{route[0]}', route[1]) == (identity.issuer, identity.requisition_id)):
        return route
    return None


def _page_matches(page: PageObservation, identity: RequisitionIdentity, now: datetime) -> bool:
    if (not validate_public_url(page.url) or page.identity != identity or not page.jd_refs
            or not _aware(page.observed_at) or not timedelta(0) <= now - page.observed_at <= timedelta(hours=PROOF_VALIDITY_HOURS)
            or page.status_code != 200):
        return False
    if identity.issuer.startswith('icims:'):
        route = _icims_identity_route(page.url, identity)
        expected_kind = {'apply': 'application', 'posting': 'posting'}
        return bool(route and page.kind == expected_kind[route[2]])
    url_key = url_requisition(page.url)
    if url_key:
        return url_key == (identity.issuer, identity.requisition_id)
    if is_trusted_ats_url(page.url, 'icims'):
        return False
    # A custom host needs separate employer-association observations. A title,
    # an ATS query parameter or a custom-domain-looking name is not association.
    return (normalize_host(page.url) in page.employer_hosts and bool(page.association_refs))


def _icims_apply_link(posting_url: str, apply_url: str) -> bool:
    posting, application = icims_route(posting_url), icims_route(apply_url)
    return bool(posting and application and application[2] == 'apply'
                and posting[:2] == application[:2] and posting[3] == application[3])


def _source_matches(page, identity, observation, now):
    return bool(page and validate_public_url(page.url) and page.identity == identity
                and page.status_code == 200 and _aware(page.observed_at)
                and timedelta(0) <= now - page.observed_at < timedelta(hours=PROOF_VALIDITY_HOURS)
                and set(page.jd_refs).intersection(observation.jd_refs))


def validate_resolution(value, *, target_url: str = '', identity: RequisitionIdentity | None = None,
                        observation_id: str = '', now: datetime | None = None,
                        require_application: bool = True) -> ResolutionResult:
    """Revalidate persisted proof, including bindings, redirect edges and freshness."""
    result = ResolutionResult.model_validate(value.model_dump() if isinstance(value, ResolutionResult) else value)
    now = now or datetime.now(timezone.utc)
    if not result.posting_verified or (require_application and not result.application_verified):
        raise ValueError('unverified_application_destination')
    if not _aware(now) or not result.checked_at <= now < result.expires_at:
        raise ValueError('destination_proof_expired_or_future')
    if target_url and result.apply_url != target_url:
        raise ValueError('destination_url_changed')
    if identity is not None and result.identity != identity:
        raise ValueError('destination_identity_changed')
    if observation_id and result.observation.observation_id != observation_id:
        raise ValueError('destination_observation_changed')
    if not validate_public_url(result.source_url):
        raise ValueError('unsafe_source_url')
    pages = {p.url: p for p in result.evidence}
    posting, application = pages.get(result.posting_url), pages.get(result.apply_url)
    if (not posting or posting.kind not in {'posting', 'application'}
            or not _page_matches(posting, result.identity, now)
            or (result.application_verified and (not application or application.kind != 'application'
                or not _page_matches(application, result.identity, now)))):
        raise ValueError('destination_observation_proof_mismatch')
    icims = result.identity.issuer.startswith('icims:')
    if icims and result.application_verified:
        if not _icims_apply_link(posting.url, application.url):
            raise ValueError('icims_application_not_same_posting')
        if posting.url != application.url and (
            len(posting.apply_links) != 1 or validate_redirect_hop(posting.url, posting.apply_links[0]) != application.url
        ):
            raise ValueError('icims_application_not_directly_linked')
    source = pages.get(result.source_url)
    if (is_trusted_ats_url(result.source_url, 'icims')
            and (not source or not _page_matches(source, result.identity, now)
                 or source.url not in {result.posting_url, result.apply_url})):
        raise ValueError('icims_source_identity_unproven')
    if not _source_matches(source, result.identity, result.observation, now):
        raise ValueError('source_identity_proof_missing')
    if not set(result.observation.jd_refs).intersection(result.jd_refs):
        raise ValueError('source_jd_binding_missing')
    for p in result.evidence:
        if not validate_public_url(p.url):
            raise ValueError('unsafe_evidence_url')
        hosted_icims = is_trusted_ats_url(p.url, 'icims')
        if hosted_icims and not _icims_identity_route(p.url, result.identity):
            raise ValueError('icims_evidence_identity_unproven')
        if p.location and (hosted_icims or not validate_redirect_hop(p.url, p.location)):
            raise ValueError('unsafe_proof_redirect')
        if p.reference not in result.evidence_refs:
            raise ValueError('observation_reference_missing')
    if icims:
        return result
    # Application must either be the independently observed posting/form, or
    # connected by a content-owned apply link and its recorded redirect chain.
    reachable = {result.posting_url}
    for link in posting.apply_links:
        target = validate_redirect_hop(posting.url, link)
        if target:
            reachable.add(target)
    for _ in range(MAX_REDIRECT_HOPS):
        for url in tuple(reachable):
            p = pages.get(url)
            if p and p.location:
                hop = validate_redirect_hop(url, p.location)
                if hop:
                    reachable.add(hop)
    if result.application_verified and result.apply_url not in reachable:
        raise ValueError('application_not_linked_to_posting')
    return result


class DestinationResolver:
    """Bounded, provider-independent proof resolver; unavailable inspection abstains."""
    def __init__(self, *, fetcher: Callable[[str], PageObservation | str | None] | None = None,
                 clock: Callable[[], datetime] | None = None, max_requests: int = MAX_REQUESTS):
        self.fetcher = fetcher
        self.now = clock or (lambda: datetime.now(timezone.utc))
        self.max_requests = max(0, min(MAX_REQUESTS, max_requests))

    def resolve(self, observation: SourceObservation, *, expected_identity: RequisitionIdentity | None = None,
                candidate_urls: list[str] | None = None, is_board_native: bool = False,
                status_code: int | None = None, page_text: str = '') -> ResolutionResult:
        now = self.now()
        candidates = tuple(dict.fromkeys([u for u in [*(candidate_urls or []), observation.job_url_direct] if u]))
        evidence: list[PageObservation] = []
        requests = 0

        def result(state, reason, **kw):
            data = dict(observation=observation, source_url=observation.source_url,
                        state=state, reason_code=reason, candidates=candidates,
                        evidence=tuple(evidence), evidence_refs=tuple(p.reference for p in evidence), **kw)
            if state in {ResolutionState.VERIFIED_EMPLOYER_POSTING, ResolutionState.VERIFIED_APPLICATION_DESTINATION}:
                data.update(identity=expected_identity, jd_refs=tuple(observation.jd_refs), checked_at=now,
                            expires_at=min([now + timedelta(hours=PROOF_VALIDITY_HOURS),
                                            *(p.observed_at + timedelta(hours=PROOF_VALIDITY_HOURS) for p in evidence)]))
                # Canonical JSON is computed using the same field/default expansion.
                obj = ResolutionResult.model_construct(**data)
                data['evidence_digest'] = proof_digest(obj)
            return ResolutionResult(**data)

        def inspect(url):
            nonlocal requests
            if not validate_public_url(url):
                raise ValueError('unsafe_candidate')
            if is_trusted_ats_url(url, 'icims') and not _icims_identity_route(url, expected_identity):
                raise ValueError('icims_destination_unverified')
            if requests >= self.max_requests:
                raise ValueError('inspection_budget_exhausted')
            if self.fetcher is None:
                return None
            requests += 1
            value = self.fetcher(url)
            if isinstance(value, str):
                # Compatibility redirect probes reveal navigation only, not content.
                value = PageObservation(url=url, observed_at=now, reference='redirect:' + str(requests),
                    content_sha256=hashlib.sha256(value.encode()).hexdigest(), status_code=302, location=value)
            if value is not None:
                if not isinstance(value, PageObservation) or value.url != url:
                    raise ValueError('inspection_url_mismatch')
                evidence.append(value)
            return value

        def walk(url):
            visited = set()
            for hop in range(MAX_REDIRECT_HOPS + 1):
                if url in visited:
                    raise ValueError('redirect_loop')
                visited.add(url)
                p = next((p for p in evidence if p.url == url), None) or inspect(url)
                if not p or not p.location:
                    return p
                if is_trusted_ats_url(url, 'icims'):
                    raise ValueError('icims_hosted_redirect_requires_review')
                target = validate_redirect_hop(url, p.location)
                if not target:
                    raise ValueError('unsafe_redirect_hop')
                if hop == MAX_REDIRECT_HOPS:
                    raise ValueError('redirect_limit')
                url = target
            return None

        try:
            if any(not validate_public_url(u) for u in candidates):
                return result(ResolutionState.UNRESOLVED, 'unsafe_candidate')
            source = walk(observation.source_url)
            # Explicit transport status can report a failure, never a verification.
            if status_code in {404, 410} or (source and (source.kind == 'expired' or source.status_code in {404, 410})):
                return result(ResolutionState.EXPIRED, 'posting_expired')
            if source and (source.kind == 'login' or source.status_code in {401, 403}):
                return result(ResolutionState.LOGIN_REQUIRED, 'source_login_required')
            if source and source.kind == 'board_native':
                return result(ResolutionState.BOARD_NATIVE_APPLICATION, 'observed_board_native_application')
            # is_board_native/page_text are legacy hints only; a caller flag is not evidence.
            if not source or not expected_identity or not observation.jd_refs:
                state = ResolutionState.REDIRECT_REQUIRED if source and source.location else ResolutionState.UNRESOLVED
                return result(state, 'source_identity_observation_required')
            if not _source_matches(source, expected_identity, observation, now):
                return result(ResolutionState.UNRESOLVED, 'source_identity_mismatch')
            if (source.kind in {'posting', 'application'} or is_trusted_ats_url(source.url, 'icims')) and not _page_matches(source, expected_identity, now):
                return result(ResolutionState.UNRESOLVED, 'source_posting_identity_unproven')
            targets = list(candidates)
            if source.kind in {'posting', 'application'}:
                posting = source
            else:
                posting = None
            if not targets and posting:
                targets = [posting.url]
            if len(targets) > 1:
                return result(ResolutionState.REDIRECT_REQUIRED, 'multiple_candidates_require_review')
            if targets and posting and expected_identity.issuer.startswith('icims:'):
                candidate = targets[0]
                if candidate != posting.url and (posting.kind != 'posting' or len(posting.apply_links) != 1
                        or not _icims_apply_link(posting.url, candidate)
                        or validate_redirect_hop(posting.url, posting.apply_links[0]) != candidate):
                    return result(ResolutionState.UNRESOLVED, 'icims_candidate_not_owned')
            elif targets:
                page = walk(targets[0])
                if page and (page.kind == 'login' or page.status_code in {401, 403}):
                    return result(ResolutionState.LOGIN_REQUIRED, 'destination_login_required')
                if page and (page.kind == 'expired' or page.status_code in {404, 410}):
                    return result(ResolutionState.EXPIRED, 'destination_expired')
                if page and _page_matches(page, expected_identity, now) and page.kind in {'posting', 'application'}:
                    posting = page
                elif targets[0] != observation.source_url:
                    return result(ResolutionState.UNRESOLVED, 'destination_identity_unproven')
            if not posting:
                return result(ResolutionState.UNRESOLVED, 'employer_posting_unobserved')
            if posting.kind == 'application':
                verified = result(ResolutionState.VERIFIED_APPLICATION_DESTINATION, 'observed_same_requisition_application',
                                  posting_url=posting.url, apply_url=posting.url)
                return validate_resolution(verified, now=now)
            if len(posting.apply_links) > 1:
                return result(ResolutionState.REDIRECT_REQUIRED, 'multiple_apply_links_require_review')
            if posting.apply_links:
                target = validate_redirect_hop(posting.url, posting.apply_links[0])
                if not target:
                    return result(ResolutionState.UNRESOLVED, 'unsafe_apply_link')
                if expected_identity.issuer.startswith('icims:') and not _icims_apply_link(posting.url, target):
                    return result(ResolutionState.UNRESOLVED, 'icims_apply_link_unverified')
                application = walk(target)
                if application and (application.kind == 'login' or application.status_code in {401, 403}):
                    return result(ResolutionState.LOGIN_REQUIRED, 'application_login_required')
                if application and (application.kind == 'expired' or application.status_code in {404, 410}):
                    return result(ResolutionState.EXPIRED, 'application_expired')
                if application and application.kind == 'application' and _page_matches(application, expected_identity, now):
                    verified = result(ResolutionState.VERIFIED_APPLICATION_DESTINATION, 'observed_posting_to_application',
                                      posting_url=posting.url, apply_url=application.url)
                    return validate_resolution(verified, now=now)
                return result(ResolutionState.REDIRECT_REQUIRED, 'application_observation_required')
            verified = result(ResolutionState.VERIFIED_EMPLOYER_POSTING, 'observed_same_requisition_posting', posting_url=posting.url)
            return validate_resolution(verified, now=now, require_application=False)
        except Exception as exc:  # Transport/inspection failure is observable, never verification.
            reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            return result(ResolutionState.UNRESOLVED, 'inspection_failed:' + reason)


def resolve_observation_destination(observation, *, fetcher=None, clock=None, **kwargs):
    return DestinationResolver(fetcher=fetcher, clock=clock).resolve(observation, **kwargs)


__all__ = ['ResolutionResult', 'ResolutionState', 'PageObservation', 'DestinationResolver',
           'validate_resolution', 'resolve_observation_destination']

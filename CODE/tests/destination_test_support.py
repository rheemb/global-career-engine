"""Explicit synthetic destination proof for positive fixtures only; no network.

Callers opt in. Negative destination tests never use this helper. These facts
stand in for an independent inspector; the real resolver and validator still run.
Local/private/non-routable targets must isolate the destination seam explicitly
in their test rather than opening a production trust exception.
"""
from datetime import datetime, timezone
import hashlib
from urllib.parse import urlsplit

from src.etl.discovery.resolution import DestinationResolver, PageObservation
from src.etl.opportunity_identity import RequisitionIdentity, source_sighting, url_requisition
from src.etl.url_trust import normalize_host


def synthetic_proof(target, *, source=None, observation=None):
    now = datetime.now(timezone.utc)
    source = source or target
    key = url_requisition(target)
    identity = RequisitionIdentity(employer_id='synthetic-employer',
        issuer=key[0] if key else 'synthetic-official:' + normalize_host(target),
        requisition_id=key[1] if key else urlsplit(target).path + '?' + urlsplit(target).query)
    obs = observation or source_sighting(provider='synthetic-inspector', source_url=source,
        job_url=source, job_url_direct=target, jd_refs=['synthetic-jd:' + source], observed_at=now)
    # Existing provider observations must also carry their genuine JD reference.
    def page(url, kind):
        return PageObservation(url=url, kind=kind, identity=identity,
            observed_at=now, reference='synthetic-page:' + url,
            content_sha256=hashlib.sha256(('synthetic content:' + url).encode()).hexdigest(),
            jd_refs=tuple(obs.jd_refs), employer_hosts=(normalize_host(url),),
            association_refs=('synthetic-official-employer-association:' + url,))
    pages = {source: page(source, 'unknown'), target: page(target, 'application')}
    result = DestinationResolver(fetcher=pages.get, clock=lambda: now).resolve(obs,
        expected_identity=identity, candidate_urls=[target])
    assert result.application_verified, result.reason_code
    return result


def bind_destination(store, workflow, target, *, source=None):
    proof = synthetic_proof(target, source=source)
    store.record_artifact(workflow.workflow_id, 'destination_proof', digest=proof.evidence_digest,
        ref=proof.observation.observation_id, metadata={'job_id': workflow.job_id,
            'job_revision_id': workflow.job_revision_id, 'destination_resolution': proof.model_dump(mode='json')})
    return proof

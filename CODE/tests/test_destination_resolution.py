"""Offline destination-proof fixtures; no employer accounts or network calls.

Supersedes the unfinished fixture's URL-only verification assertions: those
assertions encoded the exact false-positive behavior GCE-003 must eliminate.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path

import pytest
from src.etl.discovery.resolution import (DestinationResolver, ResolutionResult, ResolutionState,
                                        PageObservation, validate_resolution)
from src.etl.opportunity_identity import RequisitionIdentity, source_sighting, url_requisition

NOW = datetime(2026, 10, 31, 20, tzinfo=timezone.utc)
SOURCE = 'https://www.linkedin.com/jobs/view/123'
POSTING = 'https://jobs.lever.co/acme/req-1'
APPLY = POSTING + '/apply'
IDENTITY = RequisitionIdentity(employer_id='employer:acme', issuer='lever:jobs.lever.co:acme', requisition_id='req-1')


def observation(**kwargs):
    data = dict(provider='jobspy:linkedin', provider_id='123', source_url=SOURCE,
                job_url=SOURCE, job_url_direct=POSTING, jd_refs=['jd:source-123'], observed_at=NOW)
    data.update(kwargs)
    return source_sighting(**data)


def page(url, kind='posting', **kwargs):
    data = dict(url=url, kind=kind, identity=IDENTITY, observed_at=NOW,
                reference='page:' + url, content_sha256=hashlib.sha256(url.encode()).hexdigest(),
                jd_refs=('jd:source-123',))
    data.update(kwargs)
    return PageObservation(**data)


def proof_pages():
    return {SOURCE: page(SOURCE, 'unknown'), POSTING: page(POSTING, apply_links=(APPLY,)), APPLY: page(APPLY, 'application')}


def resolve(pages=None, obs=None, **kwargs):
    pages = proof_pages() if pages is None else pages
    return DestinationResolver(fetcher=pages.get, clock=lambda: NOW).resolve(obs or observation(), expected_identity=IDENTITY, **kwargs)


def test_verified_application_has_three_roles_and_observation_proof():
    result = resolve()
    assert result.state == ResolutionState.VERIFIED_APPLICATION_DESTINATION, result.reason_code
    assert (result.source_url, result.posting_url, result.apply_url) == (SOURCE, POSTING, APPLY)
    assert result.identity == IDENTITY and result.checked_at == NOW
    assert result.jd_refs and result.evidence_refs and result.evidence_digest.startswith('sha256:')
    restored = ResolutionResult.model_validate_json(result.model_dump_json())
    assert validate_resolution(restored, target_url=APPLY, identity=IDENTITY, now=NOW) == restored


def test_posting_is_not_application_and_same_url_requires_observed_form():
    pages = proof_pages(); pages[POSTING] = page(POSTING)
    result = resolve(pages)
    assert result.state == ResolutionState.VERIFIED_EMPLOYER_POSTING
    assert result.posting_verified and not result.application_verified and result.apply_url is None
    with pytest.raises(ValueError, match='unverified'):
        validate_resolution(result, now=NOW)
    pages[POSTING] = page(POSTING, 'application')
    result = resolve(pages)
    assert result.application_verified and result.posting_url == result.apply_url == POSTING


@pytest.mark.parametrize('provider', ['jobspy:linkedin', 'serpapi-google-jobs', 'official-feed', 'manual'])
@pytest.mark.parametrize('hint', [None, SOURCE, POSTING, APPLY, 'https://boards.greenhouse.io/acme'])
def test_hints_never_verify_without_observed_identity(provider, hint):
    obs = observation(provider=provider, job_url_direct=hint)
    calls = []
    result = DestinationResolver(fetcher=lambda u: calls.append(u), clock=lambda: NOW).resolve(obs)
    assert result.state == ResolutionState.UNRESOLVED
    assert not result.application_verified and result.apply_url is None
    assert result.observation.job_url == SOURCE and result.observation.job_url_direct == hint
    assert calls == [SOURCE]


@pytest.mark.parametrize('requisition', ['req-2', 'REQ-1', 'req-10', 'other', '1', 'req-001'])
def test_wrong_requisition_never_verified(requisition):
    pages = proof_pages()
    pages[POSTING] = page(POSTING, identity=IDENTITY.model_copy(update={'requisition_id': requisition}))
    result = resolve(pages)
    assert not result.posting_verified and not result.application_verified
    assert result.state == ResolutionState.UNRESOLVED


@pytest.mark.parametrize('issuer,employer', [('lever:jobs.lever.co:other', 'employer:acme'),
                                           ('lever', 'employer:acme'),
                                           (IDENTITY.issuer, 'employer:other')])
def test_wrong_employer_or_unqualified_issuer_is_not_proof(issuer, employer):
    pages = proof_pages(); pages[POSTING] = page(POSTING, identity=RequisitionIdentity(
        employer_id=employer, issuer=issuer, requisition_id='req-1'))
    assert not resolve(pages).posting_verified


@pytest.mark.parametrize('kind,status,state', [('board_native', 200, 'BOARD_NATIVE_APPLICATION'),
    ('login', 200, 'LOGIN_REQUIRED'), ('unknown', 401, 'LOGIN_REQUIRED'),
    ('expired', 200, 'EXPIRED'), ('unknown', 404, 'EXPIRED'), ('unknown', 410, 'EXPIRED')])
def test_observed_source_states(kind, status, state):
    result = resolve({SOURCE: page(SOURCE, kind, status_code=status)}, obs=observation(job_url_direct=None))
    assert result.state.value == state and not result.application_verified
    assert result.apply_url is None


def test_missing_direct_url_and_board_native_flag_are_not_easy_apply():
    obs = observation(job_url_direct=None)
    result = DestinationResolver(clock=lambda: NOW).resolve(obs, is_board_native=True)
    assert result.state == ResolutionState.UNRESOLVED


def test_multiple_candidates_require_review_without_guessing():
    result = resolve(candidate_urls=[POSTING, 'https://jobs.lever.co/acme/req-2'])
    assert result.state == ResolutionState.REDIRECT_REQUIRED and result.apply_url is None


def test_multiple_rendered_links_are_ambiguous():
    pages = proof_pages(); pages[POSTING] = page(POSTING, method='rendered', apply_links=(APPLY, POSTING + '/other'))
    assert resolve(pages).state == ResolutionState.REDIRECT_REQUIRED


def test_rendered_link_needs_matching_application_observation():
    pages = proof_pages(); pages[POSTING] = page(POSTING, method='rendered', apply_links=(APPLY,))
    assert resolve(pages).application_verified
    pages.pop(APPLY)
    assert resolve(pages).state == ResolutionState.REDIRECT_REQUIRED


@pytest.mark.parametrize('target', ['https://127.0.0.1/apply', 'https://jobs.lever.co./acme/req-1',
    'https://notlever.co/acme/req-1', 'https://jobs.lever.co.attacker.com/acme/req-1',
    'https://u@jobs.lever.co/acme/req-1', 'https://jobs.levеr.co/acme/req-1',
    'file:///tmp/job', 'https://[::1]/apply'])
def test_unsafe_candidates_rejected_before_inspection(target):
    calls = []
    result = DestinationResolver(fetcher=lambda u: calls.append(u), clock=lambda: NOW).resolve(observation(job_url_direct=target))
    assert result.state == ResolutionState.UNRESOLVED and not result.application_verified
    # Lookalike unknown brands can be observed only as unverified public pages.
    assert target not in calls


def test_redirect_hops_are_bounded_rechecked_and_not_proof():
    pages = proof_pages(); redirect = POSTING + '/go'
    pages[POSTING] = page(POSTING, apply_links=(redirect,))
    pages[redirect] = page(redirect, 'unknown', status_code=302, location=APPLY)
    assert resolve(pages).application_verified
    pages[redirect] = page(redirect, 'unknown', status_code=302, location='https://127.0.0.1/apply')
    assert not resolve(pages).application_verified
    calls = []
    result = DestinationResolver(fetcher=lambda u: calls.append(u) or u + '/hop', clock=lambda: NOW).resolve(observation())
    assert len(calls) <= 6 and result.state == ResolutionState.UNRESOLVED


@pytest.mark.parametrize('mode', ['disabled', 'returned', 'absent', 'login', 'failure'])
def test_bounded_detail_enrichment_is_not_verification(mode):
    obs = observation(job_url_direct=POSTING if mode in {'returned', 'login'} else None)
    def fetch(url):
        if mode == 'failure':
            raise TimeoutError('synthetic timeout')
        if mode == 'login':
            return page(url, 'login', identity=None)
        return None
    result = DestinationResolver(fetcher=None if mode == 'disabled' else fetch, clock=lambda: NOW).resolve(obs)
    assert not result.application_verified and result.apply_url is None
    assert result.observation == obs
    assert result.state == (ResolutionState.LOGIN_REQUIRED if mode == 'login' else ResolutionState.UNRESOLVED)


@pytest.mark.parametrize('mutation', ['apply_url', 'source_url', 'identity', 'jd_refs', 'evidence', 'checked_at'])
def test_tampered_or_rebound_proof_rejected(mutation):
    result = resolve(); data = result.model_dump(mode='json')
    data[mutation] = {'apply_url': POSTING + '/other', 'source_url': 'https://www.linkedin.com/jobs/view/999',
                     'identity': {**IDENTITY.model_dump(), 'requisition_id': 'req-2'},
                     'jd_refs': [], 'evidence': [], 'checked_at': (NOW + timedelta(days=1)).isoformat()}[mutation]
    with pytest.raises(ValueError):
        validate_resolution(data, now=NOW)


def test_expired_future_and_target_reassignment_proofs_rejected():
    result = resolve()
    for kwargs in ({'now': NOW + timedelta(days=2)}, {'now': NOW - timedelta(seconds=1)},
                   {'now': NOW, 'target_url': POSTING}, {'now': NOW, 'observation_id': 'other'}):
        with pytest.raises(ValueError):
            validate_resolution(result, **kwargs)


def test_custom_domain_needs_independent_employer_association():
    custom = 'https://careers.acme.com/jobs/req-1'
    pages = proof_pages(); pages[custom] = page(custom, 'application')
    obs = observation(job_url_direct=custom)
    assert not resolve(pages, obs=obs).application_verified
    pages[custom] = page(custom, 'application', employer_hosts=('careers.acme.com',), association_refs=('official-employer-link:1',))
    assert resolve(pages, obs=obs).application_verified


def test_request_budget_and_transport_exception_preserve_source():
    calls = []
    result = DestinationResolver(fetcher=lambda u: calls.append(u) or proof_pages().get(u),
        clock=lambda: NOW, max_requests=1).resolve(observation(), expected_identity=IDENTITY)
    assert calls == [SOURCE] and not result.application_verified
    assert result.observation == observation()


def test_identity_contract_is_source_stable_and_issuer_qualified():
    before = observation(); changed = observation(job_url_direct=APPLY)
    assert before.observation_id == changed.observation_id and before.opportunity_id == changed.opportunity_id
    assert before.job_url == changed.job_url == SOURCE
    assert url_requisition(POSTING) == (IDENTITY.issuer, IDENTITY.requisition_id)
    assert url_requisition(POSTING) != url_requisition(POSTING.replace('/acme/', '/other/'))
    assert url_requisition(POSTING) != url_requisition(POSTING.replace('req-1', 'req-2'))
    assert observation(provider='manual').observation_id != before.observation_id


def test_raw_jobspy_adapter_normalizer_provider_roles_are_lossless():
    from src.etl.jobspy_adapter import VendoredJobSpyAdapter
    from src.etl.discovery.providers.jobspy_p import build_jobspy_request
    from src.etl.discovery.providers.base import hits_from_job_records
    from src.etl.discovery.ledger import load_discovery_scoring
    raw = dict(id='li-123', site='linkedin', title='Data Engineer', company='Acme',
               job_url=SOURCE, job_url_direct=POSTING, description='Python SQL requirements: data engineer')
    scoring, roles = load_discovery_scoring()
    adapter = VendoredJobSpyAdapter(scoring, roles, scrape_jobs_func=lambda **kw: [raw])
    request = build_jobspy_request(dict(role_query='data engineer', country_code='US', sites=['linkedin']))
    record = adapter.search(request)[0]
    assert record.job_url == SOURCE and record.source_url == SOURCE and record.job_url_direct == POSTING
    assert record.provider_id == 'li-123' and record.jd_refs
    hit = hits_from_job_records([record])[0]
    assert hit.job_url == SOURCE and hit.listing_url == SOURCE and hit.job_url_direct == POSTING
    assert hit.provider == 'vendored_jobspy' and hit.provider_id == 'li-123' and hit.jd_refs
    from src.etl.discovery.canonical import resolve_canonical_apply_url
    calls = []
    assert resolve_canonical_apply_url(SOURCE, POSTING, fetcher=lambda u: calls.append(u)) == SOURCE
    assert calls == [SOURCE]  # Never the former zero-check hint shortcut.


def test_field_roles_survive_persistence_and_legacy_url_does_not_import(tmp_path):
    from src.db.workflow_store import WorkflowStore
    from src.etl.discovery.providers.base import DiscoveryHit
    from src.etl.discovery.ledger import merge_hits
    from src.workflow.ui_server import _discovery_import_execute_for, build_ui_workflow_context
    store = WorkflowStore(tmp_path / 'state.sqlite')
    hit = DiscoveryHit(title='Data Engineer', company='Acme', location='', listing_url=SOURCE,
        source='linkedin', provider='jobspy:linkedin', provider_id='123', job_url=SOURCE,
        job_url_direct=POSTING, apply_url_hint=POSTING, jd_refs=('jd:source-123',))
    merge_hits([hit], store=store, profile_id='data-engineer-us', run_id='test', threshold=0,
               fetcher=lambda u: None, as_of=NOW.isoformat())
    saved = store.get_discovery_job(SOURCE)
    restored = ResolutionResult.model_validate(saved['destination_resolution'])
    assert restored.observation.job_url == SOURCE and restored.observation.job_url_direct == POSTING
    assert restored.observation.provider_id == '123' and restored.jd_refs == ()
    assert restored.state == ResolutionState.UNRESOLVED
    ctx = build_ui_workflow_context(store=store)
    status, payload = _discovery_import_execute_for(ctx, saved, {})
    assert status == 409 and payload['error_code'] == 'destination_unverified'
    assert store.list_cases() == []
    # Canonical strings supplied by a manual/official/search provider are no authority.
    legacy = store.upsert_discovery_job({'canonical_apply_url': APPLY, 'sources': ['official-feed']})
    assert _discovery_import_execute_for(ctx, legacy, {})[0] == 409


@pytest.mark.parametrize('target', [SOURCE, POSTING, APPLY, 'https://careers.acme.com/job/1'])
def test_prepare_rejects_every_unproved_target_before_browser_or_jd_fallback(tmp_path, target):
    from src.db.workflow_store import WorkflowStore
    from src.workflow.domain import WorkflowState, ExecutionMode, TargetCountry, WorkflowInitiator, InitiatorSource
    from src.workflow.application_preparation import ApplicationPreparationService
    store = WorkflowStore(tmp_path / 'prepare.sqlite')
    wf = WorkflowState(workflow_id='wf-unproved', job_id='unproved', job_revision_id='unproved:1',
        execution_mode=ExecutionMode.UI, target_country=TargetCountry.US,
        initiator=WorkflowInitiator(source=InitiatorSource.UI))
    store.ensure_case(wf); store.save_checkpoint(wf.workflow_id, wf.workflow_id, {'workflow': wf})
    calls = []
    service = ApplicationPreparationService(store, bridge_factory=lambda _: calls.append('browser'),
        job_lookup=lambda _: {'url': target, 'job_description': 'Readable JD with requirements'}, notify=False)
    result = service.prepare(wf.workflow_id, apply_url=target)
    assert result.status == 'BLOCKED' and 'unverified' in result.reason
    assert calls == []


def test_prepare_revalidates_imported_proof_and_revision(tmp_path):
    from src.db.workflow_store import WorkflowStore
    from src.workflow.domain import WorkflowState, ExecutionMode, TargetCountry, WorkflowInitiator, InitiatorSource
    from src.workflow.application_preparation import ApplicationPreparationService
    from datetime import datetime
    now = datetime.now(timezone.utc)
    obs = observation(observed_at=now)
    pages = {u: p.model_copy(update={'observed_at': now}) for u, p in proof_pages().items()}
    proof = DestinationResolver(fetcher=pages.get, clock=lambda: now).resolve(obs, expected_identity=IDENTITY)
    assert proof.application_verified
    store = WorkflowStore(tmp_path / 'proof.sqlite')
    wf = WorkflowState(workflow_id='wf-proof', job_id='proof', job_revision_id='proof:1',
        execution_mode=ExecutionMode.UI, target_country=TargetCountry.US,
        initiator=WorkflowInitiator(source=InitiatorSource.UI))
    store.ensure_case(wf); store.save_checkpoint(wf.workflow_id, wf.workflow_id, {'workflow': wf})
    store.record_artifact(wf.workflow_id, 'destination_proof', digest=proof.evidence_digest, ref=obs.observation_id,
        metadata={'job_id': wf.job_id, 'job_revision_id': wf.job_revision_id, 'destination_resolution': proof.model_dump(mode='json')})
    service = ApplicationPreparationService(store, bridge_factory=lambda _: None, notify=False)
    assert service._resolve_destination(wf) == APPLY
    with pytest.raises(ValueError, match='changed'):
        service._resolve_destination(wf, POSTING)
    with pytest.raises(ValueError, match='revision'):
        service._resolve_destination(wf.model_copy(update={'job_revision_id': 'proof:2'}))


def test_legacy_import_fallback_retains_distinct_application_proof(tmp_path, monkeypatch):
    from src.db.workflow_store import WorkflowStore
    from src.workflow import ui_server as ui
    from src.workflow.application_preparation import ApplicationPreparationService
    from destination_test_support import synthetic_proof
    from test_discovery_import import _fake_analysis
    from src.etl import jd_extraction
    monkeypatch.setattr(jd_extraction, 'default_http_fetcher', lambda *a, **kw: '')
    monkeypatch.setattr(jd_extraction, 'default_browser_fetcher', lambda *a, **kw: '')
    proof = synthetic_proof(APPLY, source=SOURCE)
    store = WorkflowStore(tmp_path / 'import-proof.sqlite')
    saved = store.upsert_discovery_job({'canonical_apply_url': APPLY, 'profile_id':'data-engineer-us',
        'title':'Data Engineer', 'company':'Acme', 'sources':['linkedin'], 'listing_urls':[SOURCE],
        'destination_resolution': proof.model_dump(mode='json')})
    def extract(url):
        if url == APPLY:raise ValueError('synthetic apply-only page has no JD')
        return _fake_analysis(url)
    monkeypatch.setattr(ui, '_run_url_import', extract)
    ctx = ui.build_ui_workflow_context(store=store)
    status, payload = ui._discovery_import_execute_for(ctx, saved, {})
    assert status == 200, payload
    wf = store.load_graph_state(payload['workflow_id'])['workflow']
    prep = ApplicationPreparationService(store, bridge_factory=lambda _: None, job_lookup=ctx.job_lookup)
    assert wf.jd.source.original_url == SOURCE
    assert prep._resolve_destination(wf) == APPLY
    assert any(r['kind']=='destination_proof' for r in store.list_artifacts(wf.workflow_id))
    assert store.get_discovery_job(APPLY)['destination_resolution'] == proof.model_dump(mode='json')


def test_worker_session_rejects_unverified_before_reserving_or_creating_bridge(tmp_path):
    from src.db.workflow_store import WorkflowStore
    from src.workflow.application_preparation import ApplicationPreparationService
    from src.workflow.session_runtime import WorkerSessionManager
    from src.workflow.domain import WorkflowState, ExecutionMode, TargetCountry, WorkflowInitiator, InitiatorSource
    store = WorkflowStore(tmp_path / 'session.sqlite')
    wf = WorkflowState(workflow_id='unverified-session', execution_mode=ExecutionMode.UI,
        target_country=TargetCountry.US, initiator=WorkflowInitiator(source=InitiatorSource.UI))
    store.ensure_case(wf);store.save_checkpoint(wf.workflow_id,wf.workflow_id,{'workflow':wf})
    calls=[]
    prep=ApplicationPreparationService(store,bridge_factory=lambda _:calls.append('bridge'))
    manager=WorkerSessionManager(prep,poll_seconds=.02)
    try:
        with pytest.raises(ValueError,match='unverified'):
            manager.enqueue(wf.workflow_id)
        assert calls==[] and manager.authority.projection()['sessions']==[]
    finally:manager.close_test_fixture()


def test_all_seven_destination_states_and_schema_are_frozen():
    import jsonschema
    schema=json.loads((Path(__file__).resolve().parents[2]/'shared/schemas/destination.json').read_text())
    jsonschema.validate(resolve().model_dump(mode='json'),schema)
    assert {s.value for s in ResolutionState} == {'UNRESOLVED','BOARD_NATIVE_APPLICATION',
        'VERIFIED_EMPLOYER_POSTING','VERIFIED_APPLICATION_DESTINATION','REDIRECT_REQUIRED','EXPIRED','LOGIN_REQUIRED'}

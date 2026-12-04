"""Maintained synthetic GCE-013 browser and proof controls."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess

import pytest

from src.agents.application_browser import ApplicationBrowserAgent
from src.agents.ats_flow.icims import ICIMS_HANDOFF, icims_route
from src.etl.discovery.resolution import DestinationResolver, PageObservation, proof_digest, validate_resolution
from src.etl.opportunity_identity import RequisitionIdentity, source_sighting, url_requisition
from src.workflow.application_executor import ApplicationExecutor, ApplicationPlan, STATUS_BLOCKED
from src.workflow.browser_bridge import BrowserBridge, BrowserToolError, StdioTransport
from test_ashby_preparation import ApprovedAnswers

CORPUS = Path(__file__).resolve().parent / 'fixtures' / 'icims'
ORIGIN = 'https://careers-synthetic.icims.com'
TARGET = ORIGIN + '/jobs/1000/analyst/apply'
ANSWERS = {
    'Full name': 'Synthetic Candidate', 'Why this role?': 'Prepare synthetic reports.',
    'Preferred schedule': 'Early', 'Work preference': 'Remote', 'Time zone': 'Synthetic East',
}


def application(job='1000', stage='apply'):
    return f'{ORIGIN}/jobs/{job}/analyst/{stage}'


@pytest.fixture
def chromium_icims(tmp_path):
    bridge = BrowserBridge(StdioTransport(env={
        'NODE_OPTIONS': f'--import={(CORPUS / "bootstrap.mjs").as_uri()}',
        'GCE_BROWSER_UPLOAD_ROOTS': str(tmp_path),
        'GCE_ICIMS_FIXTURE_AUDIT': str(tmp_path / 'browser-audit.txt'),
    }))
    yield bridge
    bridge.close()


def audit(tmp_path):
    file = tmp_path / 'browser-audit.txt'
    return file.read_text().splitlines() if file.exists() else []


def prepare(bridge, tmp_path, url=TARGET, *, omit=()):
    values = {label: value for label, value in ANSWERS.items() if label not in omit}
    provider = ApprovedAnswers(tmp_path, answers=values)
    return ApplicationBrowserAgent(bridge, provider).prepare(url), provider


def test_icims_route_has_exact_tenant_and_requisition():
    assert url_requisition(TARGET) == ('icims:careers-synthetic.icims.com', '1000')
    assert icims_route(TARGET + '?mode=apply') == ('careers-synthetic.icims.com', '1000', 'apply', 'analyst')
    assert url_requisition(application(stage='job')) == url_requisition(TARGET)
    assert url_requisition(TARGET.replace('careers-synthetic', 'other-tenant')) != url_requisition(TARGET)
    assert url_requisition(application(stage='confirmation')) is None


@pytest.mark.parametrize('url', [
    TARGET.replace('https://', 'http://'), TARGET.replace(ORIGIN, ORIGIN + '.fixture.invalid'),
    TARGET.replace(ORIGIN, ORIGIN + ':443'), TARGET.replace(ORIGIN, ORIGIN + '.'),
    TARGET.replace(ORIGIN, 'https://extra.careers-synthetic.icims.com'),
    TARGET.replace('/analyst/', '/%61nalyst/'), TARGET.replace('/analyst/', '//analyst/'),
    TARGET.replace('https://', 'https://fake@'), TARGET + '#review', TARGET + '?mode=job',
    TARGET + '?mode=apply&next=/account', TARGET + '\n',
])
def test_icims_unbounded_routes_have_no_requisition(url):
    assert icims_route(url) is None
    assert url_requisition(url) is None


def resolve(app_link=TARGET, *, redirect='', candidate=''):
    posting = application(stage='job')
    now = datetime.now(timezone.utc)
    identity = RequisitionIdentity(employer_id='synthetic-employer', issuer='icims:careers-synthetic.icims.com', requisition_id='1000')
    sighting = source_sighting(provider='synthetic', source_url=posting, job_url_direct=candidate, jd_refs=['synthetic-jd'], observed_at=now)

    def page(url, kind, **extras):
        return PageObservation(url=url, observed_at=now, reference='synthetic-page:' + url,
            content_sha256=hashlib.sha256(url.encode()).hexdigest(), kind=kind, identity=identity,
            jd_refs=('synthetic-jd',), **extras)

    pages = {
        posting: page(posting, 'posting', apply_links=(app_link,) if app_link else ()),
        TARGET: page(TARGET, 'application', **({'location': redirect, 'status_code': 302} if redirect else {})),
    }
    if candidate and candidate not in pages:
        pages[candidate] = page(candidate, 'application')
    calls = []

    def inspect(url):
        calls.append(url)
        return pages.get(url)

    return DestinationResolver(fetcher=inspect, clock=lambda: now).resolve(sighting, expected_identity=identity), calls


def test_icims_proof_binds_content_link_and_rejects_redirect_and_wrong_identity():
    proof, calls = resolve()
    assert proof.application_verified, proof.reason_code
    assert validate_resolution(proof, target_url=TARGET) == proof
    assert calls == [application(stage='job'), TARGET]
    for replacement in (
        TARGET.replace('careers-synthetic', 'other-tenant'), application('1001'),
        TARGET.replace('analyst', 'other-role'), application(stage='confirmation'), application(stage='login'),
    ):
        refused, calls = resolve(replacement)
        assert refused.reason_code == 'icims_apply_link_unverified'
        assert not refused.application_verified and calls == [application(stage='job')]
    refused, calls = resolve(redirect=TARGET + '?mode=apply')
    assert refused.reason_code == 'inspection_failed:icims_hosted_redirect_requires_review'
    assert not refused.application_verified and calls == [application(stage='job'), TARGET]
    with pytest.raises(ValueError, match='destination_url_changed'):
        validate_resolution(proof, target_url=application('1001'))


@pytest.mark.parametrize('stage', ['login', 'register', 'review'])
def test_icims_account_and_separate_review_never_open_browser(stage):
    class NoOpen:
        def close(self):
            pass

    result = ApplicationBrowserAgent(NoOpen(), object()).prepare(application(stage=stage))
    assert result.status == 'NEEDS_INPUT' and 'requires manual action' in result.reason
    assert not result.filled and not result.submitted


@pytest.mark.parametrize('job, save', [('1000', 'none_observed'), ('1001', 'observed')])
def test_chromium_icims_posting_form_review_and_exact_pdf(chromium_icims, tmp_path, job, save):
    result, provider = prepare(chromium_icims, tmp_path, application(job, 'job') + '?mode=job')
    assert result.status == 'READY_FOR_FINAL_REVIEW', result.reason
    assert result.review_verified and not result.submitted and not result.storage_state
    assert result.icims_review == {
        'version': 1, 'url': application(job) + '?mode=apply', 'fingerprint': result.final_fingerprint,
        'attachment_digest': provider.resume_digest, 'save_capability': save,
    }
    assert {field.label: field.value for field in result.filled} == {
        **ANSWERS, 'Preferred schedule': 'early', 'Work preference': 'remote', 'Resume': 'synthetic-resume.pdf',
    }
    assert provider.authority_calls == [False]
    assert [event for event in audit(tmp_path) if event.startswith(('Fetch', 'Fallback'))] == [
        f'Fetch GET {application(job, "job")}?mode=job', f'Fetch GET {application(job)}?mode=apply',
    ]


def test_chromium_icims_revealed_question_requires_its_own_answer(chromium_icims, tmp_path):
    result, provider = prepare(chromium_icims, tmp_path, omit=('Time zone',))
    assert result.status == 'NEEDS_INPUT', result.reason
    assert result.needs[0].label == 'Time zone'
    assert any(name == 'zone' for name, _ in provider.needs)
    assert not result.review_verified and not result.submitted


@pytest.mark.parametrize('job, reason, untouched', [
    ('1002', 'visible form validation', False),
    ('1003', 'frame', True),
    ('1004', 'multistep', True),
    ('1005', 'history', True),
    ('1006', 'account', True),
    ('1007', 'consent or signature', False),
    ('1009', 'option catalog changed', False),
    ('1010', 'filename were not independently verified', False),
    ('1011', 'owned Review section', True),
    ('1012', 'form is unverified', True),
    ('1013', 'form is unverified', True),
    ('1018', 'unlabeled or unnamed control', True),
])
def test_chromium_icims_hands_off_unsupported_or_changed_forms(chromium_icims, tmp_path, job, reason, untouched):
    result, provider = prepare(chromium_icims, tmp_path, application(job))
    assert result.status == 'NEEDS_INPUT', result.reason
    assert reason in result.reason
    assert not result.review_verified and not result.submitted and not result.icims_review
    if untouched:
        assert not result.filled and not provider.authority_calls
    assert [event for event in audit(tmp_path) if event.startswith(('Fetch', 'Fallback'))] == [f'Fetch GET {application(job)}']


@pytest.mark.parametrize('job', ['1020', '1021'])
def test_chromium_icims_does_not_follow_hosted_redirects(chromium_icims, tmp_path, job):
    result, provider = prepare(chromium_icims, tmp_path, application(job))
    assert result.status == 'NEEDS_INPUT' and 'icims_navigation_unverified' in result.reason
    assert not result.filled and not provider.authority_calls and not result.submitted
    assert [event for event in audit(tmp_path) if event.startswith(('Fetch', 'Fallback'))] == [f'Fetch GET {application(job)}']


def test_chromium_icims_rejects_foreign_apply_link(chromium_icims, tmp_path):
    result, provider = prepare(chromium_icims, tmp_path, application('1015', 'job'))
    assert result.status == 'NEEDS_INPUT' and 'form is unverified' in result.reason
    assert not result.filled and not provider.authority_calls
    assert all('other-tenant' not in event for event in audit(tmp_path))


@pytest.mark.parametrize('job, status, reason', [
    ('1000', 'BLOCKED', 'Reconcile the existing attempt'), ('1016', 'NEEDS_INPUT', 'form is unverified'),
])
def test_chromium_icims_confirms_only_owned_confirmation(chromium_icims, tmp_path, job, status, reason):
    result, provider = prepare(chromium_icims, tmp_path, application(job, 'confirmation'))
    assert result.status == status and reason in result.reason
    assert not result.filled and not provider.authority_calls and not result.submitted


def test_chromium_icims_blocks_page_writes_and_popup_without_using_save(chromium_icims, tmp_path):
    result, _ = prepare(chromium_icims, tmp_path, application('1008'))
    assert result.review_verified and not result.submitted, result.reason
    assert result.icims_review['save_capability'] == 'observed'
    events = audit(tmp_path)
    assert 'Fixture raised form, fetch, and popup probes' in events
    assert [event for event in events if event.startswith(('Fetch', 'Fallback'))] == [f'Fetch GET {application("1008")}']


def test_chromium_icims_never_imports_or_exports_storage_or_allows_generic_write(chromium_icims):
    url = application('1014')
    supplied = {'cookies': [], 'origins': [{'origin': ORIGIN, 'localStorage': [{'name': 'preloaded', 'value': 'fixture'}]}]}
    chromium_icims.open(url, icims_preparation=True, storage_state=supplied)
    assert chromium_icims.icims_observe()['kind'] == 'form'
    info = chromium_icims.session_info()
    assert info['storage_state'] is None
    with pytest.raises(BrowserToolError) as error:
        chromium_icims.answer_field('name', 'Forbidden generic example')
    assert error.value.code == 'icims_scope_required'
    assert chromium_icims.icims_observe()['fields'][0]['value'] == ''


def test_chromium_icims_generic_wrapper_is_manual_and_never_exposes_fields(chromium_icims):
    url = 'https://outside.fixture.invalid/frame'
    assert chromium_icims.open(url)['unverified_icims'] is True
    assert chromium_icims.page_state().unverified_icims is True
    assert chromium_icims.session_info()['storage_state'] is None
    with pytest.raises(BrowserToolError) as error:
        chromium_icims.list_fields()
    assert error.value.code == 'icims_scope_required'


def test_icims_review_and_legacy_replay_are_manual_in_python_and_node(tmp_path):
    from src.workflow.approval_readiness import final_readiness
    from src.workflow.previews import application_plan_review

    plan = ApplicationPlan(plan_id='synthetic-plan', workflow_id='synthetic-workflow', apply_url=TARGET,
                           resume_digest='sha256:synthetic')
    assert final_readiness(None, plan) == [ICIMS_HANDOFF]
    view = application_plan_review(plan)
    assert view['submission_ready'] is False and view['manual_handoff'] == ICIMS_HANDOFF
    for submit in (False, True):
        outcome = ApplicationExecutor().execute(plan, submit=submit)
        assert outcome.status == STATUS_BLOCKED and not outcome.browser_called
    path = tmp_path / 'legacy-icims.json'
    path.write_text(json.dumps({'apply_url': TARGET}), encoding='utf-8')
    script = CORPUS.parents[2] / 'browser' / 'application-executor.mjs'
    run = subprocess.run(['node', str(script), '--plan', str(path), '--submit'], check=True,
        capture_output=True, text=True, env={**os.environ,
            'NODE_OPTIONS': f'--import={(CORPUS / "bootstrap.mjs").as_uri()}', 'GCE_ICIMS_FIXTURE_DENY_LAUNCH': '1'})
    output = json.loads(run.stdout)
    assert output['status'] == 'blocked' and output['effects'] == [] and 'manual final review' in output['reason']


def test_chromium_icims_changed_resume_requires_new_authority(chromium_icims, tmp_path):
    provider = ApprovedAnswers(tmp_path, answers=ANSWERS)
    path = Path(provider.resume_path)
    path.write_bytes(path.read_bytes() + b'\n% synthetic change')
    result = ApplicationBrowserAgent(chromium_icims, provider).prepare(TARGET)
    assert result.status == 'NEEDS_INPUT' and 'Resume bytes changed' in result.reason
    assert provider.authority_calls == [False, True]
    assert not result.review_verified and not result.submitted
    assert not any(field.control == 'file_upload' for field in result.filled)


def test_chromium_icims_managed_worker_reuses_exact_question_and_approved_pdf(chromium_icims, tmp_path, monkeypatch):
    from destination_test_support import bind_destination
    from test_astra_g1 import _setup
    from test_s6_worker import wait_for
    from src.workflow.application_plan_builder import ApplicationPlanBuilder, canonical_plan_payload, plan_digest_for_payload
    from src.workflow.application_preparation import ApplicationPreparationService
    from src.workflow.application_questions import ApplicationQuestionService
    from src.workflow.domain import CandidateProfile
    from src.workflow.session_runtime import WorkerSessionManager

    store, workflow = _setup(tmp_path)
    path = Path(store.list_artifacts(workflow.workflow_id)[0]['ref'])
    digest = 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest()
    store.record_artifact(workflow.workflow_id, 'resume_pdf', digest=digest, ref=str(path))
    target = application('1017')
    bind_destination(store, workflow, target)
    checks = []

    def verify(_store, state, material, **_kwargs):
        checks.append((state.workflow_id, material['digest']))
        return material['digest'] == digest, 'unexpected synthetic resume'

    def forbidden(*args):
        raise AssertionError('persistent iCIMS browser storage was accessed')

    monkeypatch.setattr('src.workflow.resume_provenance.verify_resume_binding', verify)
    monkeypatch.setattr('src.workflow.apply_session.load_storage_state', forbidden)
    monkeypatch.setattr('src.workflow.apply_session.persist_storage_state', forbidden)
    profile = CandidateProfile(profile_id='synthetic-profile', full_name=ANSWERS['Full name'])
    service = ApplicationPreparationService(store, bridge_factory=lambda _state: chromium_icims,
        profile_provider=lambda _state: profile, notify=False, require_resume_binding=True)
    bad_route = service.prepare(workflow.workflow_id, apply_url=target.replace('careers-synthetic', 'other-tenant'))
    assert bad_route.status == 'BLOCKED' and 'destination_url_changed' in bad_route.reason
    assert not audit(tmp_path)
    manager = WorkerSessionManager(service, poll_seconds=.02)
    try:
        row = manager.enqueue(workflow.workflow_id)

        def session_status(expected):
            return next((current for current in manager.authority.projection()['sessions']
                         if current['state'] == expected), None)

        wait_for(lambda: session_status('NEEDS_INPUT'))
        assert chromium_icims.session_info()['storage_state'] is None
        first = chromium_icims.icims_observe()
        attachment = next(field for field in first['fields'] if field['control'] == 'file_upload')
        assert attachment['value'] == path.name and attachment['attachment_digest'] == digest
        questions = ApplicationQuestionService(store)
        pending = [q for q in questions.list_questions(workflow.workflow_id) if q['status'] == 'needs_input']
        assert len(pending) == 1 and pending[0]['question'] == 'Preferred schedule'
        assert pending[0]['page_context'].startswith('icims:')
        questions.resolve_question(pending[0]['question_id'], 'Early', workflow_id=workflow.workflow_id,
                                   save_for_future_use=False)
        manager.enqueue(workflow.workflow_id, refresh_answers=True, intent_key='synthetic-icims-answer')
        ready = wait_for(lambda: session_status('READY_FOR_FINAL_REVIEW'))
        second = chromium_icims.icims_observe()
        assert second['form_id'] == first['form_id'] and ready['session_id'] == row['session_id']
        assert next(field for field in second['fields'] if field['name'] == 'schedule')['value'] == 'early'
        assert checks == [(workflow.workflow_id, digest)] * 5
        plan = ApplicationPlanBuilder(store).latest_plan(workflow.workflow_id)
        assert plan.ats == 'icims' and plan.apply_url == target and plan.resume_digest == digest
        review = plan.browser_context['icims_review']
        assert review['attachment_digest'] == digest and plan.browser_context['final_observation']['fingerprint'] == review['fingerprint']
        assert plan.plan_digest == plan_digest_for_payload(canonical_plan_payload(plan))
        assert [line for line in audit(tmp_path) if line.startswith('Fetch')] == [f'Fetch GET {target}']
        manager.authority.request_control(workflow.workflow_id, 'stop', generation=ready['generation'],
                                          operation_key='synthetic-icims-stop')
        wait_for(lambda: session_status('STOPPED'))
        wait_for(lambda: not manager.handles)
    finally:
        manager.close_test_fixture()


def test_icims_explicit_candidate_cannot_replace_an_observed_posting():
    for link, candidate in [(None, TARGET), (TARGET, TARGET.replace('analyst', 'different-role'))]:
        proof, calls = resolve(link, candidate=candidate)
        assert not proof.application_verified
        assert proof.reason_code == 'icims_candidate_not_owned' and calls == [application(stage='job')]
    proof, calls = resolve(candidate=TARGET)
    assert proof.application_verified and proof.posting_url == application(stage='job')
    assert calls == [application(stage='job'), TARGET]


def test_icims_persisted_proof_cannot_launder_relay_or_unrelated_hosted_source():
    proof, _ = resolve()
    posting, form = proof.evidence
    relay = posting.model_copy(update={'url': 'https://relay.fixture.invalid/apply', 'reference': 'synthetic-relay',
                                      'status_code': 302, 'location': TARGET, 'kind': 'unknown'})
    with_relay = posting.model_copy(update={'apply_links': (relay.url,)})
    wrong_source = posting.model_copy(update={'url': posting.url.replace('careers-synthetic', 'other-tenant'),
                                              'reference': 'synthetic-unrelated', 'kind': 'unknown'})
    for updates, error in [
        ({'evidence': (with_relay, relay, form)}, 'icims_application_not_directly_linked'),
        ({'source_url': wrong_source.url, 'observation': proof.observation.model_copy(update={'source_url': wrong_source.url}),
          'evidence': (wrong_source, posting, form)}, 'icims_source_identity_unproven'),
    ]:
        changed = proof.model_copy(update={**updates, 'evidence_refs': tuple(page.reference for page in updates['evidence'])})
        changed = changed.model_copy(update={'evidence_digest': proof_digest(changed)})
        with pytest.raises(ValueError, match=error):
            validate_resolution(changed)


def test_chromium_icims_refuses_history_route_spoof_before_any_field_write(chromium_icims, tmp_path):
    posting = application('1019', 'job')
    result, provider = prepare(chromium_icims, tmp_path, posting)
    assert result.status == 'NEEDS_INPUT' and 'form is unverified' in result.reason
    assert not result.filled and not provider.authority_calls and not result.review_verified
    assert [event for event in audit(tmp_path) if event.startswith(('Fetch', 'Fallback'))] == [f'Fetch GET {posting}']


def test_chromium_icims_fences_writes_from_generic_wrapper_and_executor(chromium_icims, tmp_path):
    url = 'https://outside.fixture.invalid/write'
    assert chromium_icims.open(url)['unverified_icims'] is True
    assert chromium_icims.session_info()['storage_state'] is None
    path = tmp_path / 'outside-wrapper.json'
    path.write_text(json.dumps({'apply_url': url}), encoding='utf-8')
    result = subprocess.run(['node', str(CORPUS.parents[2] / 'browser' / 'application-executor.mjs'), '--plan', str(path)],
        check=True, capture_output=True, text=True, env={**os.environ,
            'NODE_OPTIONS': f'--import={(CORPUS / "bootstrap.mjs").as_uri()}',
            'GCE_ICIMS_FIXTURE_AUDIT': str(tmp_path / 'browser-audit.txt')})
    observed = json.loads(result.stdout)
    assert observed['status'] == 'blocked' and observed['effects'] == ['read']
    assert observed['observed_url'] == TARGET
    events = audit(tmp_path)
    assert events.count(f'Browser POST {TARGET}') == 2
    assert [line for line in events if line.startswith(('Fetch', 'Fallback'))] == [f'Fallback GET {url}'] * 2

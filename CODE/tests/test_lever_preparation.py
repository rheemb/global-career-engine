"""Synthetic caller controls for the hosted Lever adapter."""
import hashlib
import json
import os
from pathlib import Path
import subprocess

import pytest

from src.agents.application_browser import ApplicationBrowserAgent, FixtureAnswerProvider
from src.workflow.application_executor import ApplicationExecutor, ApplicationPlan, STATUS_BLOCKED
from src.workflow.browser_bridge import BrowserBridge, BrowserToolError, StdioTransport
from src.workflow.browser_models import BrowserField, PageState

TARGET = 'https://jobs.lever.co/synthetic/req-101/apply'
REDIRECT = 'https://redirect.fixture.invalid/application'
EMBEDDED = 'https://frame.fixture.invalid/application'


class DriftedLeverBridge:
    def __init__(self):
        self.calls = []

    def open(self, url, **kwargs):
        return {'url': url}

    def page_state(self):
        return PageState(url=TARGET, active_headings=['Apply for this job'], buttons=['Submit application'])

    def list_fields(self):
        return [BrowserField(field_id='name', label='Name', control='textbox', required=True)]

    def lever_observe(self):
        self.calls.append('lever_observe')
        return {'url': TARGET, 'kind': 'unknown'}

    def answer_field(self, *args, **kwargs):
        self.calls.append('generic_fill')
        raise AssertionError('Lever must never be filled through the generic loop')

    def validation_errors(self):
        return []

    def session_info(self):
        return {}

    def close(self):
        self.calls.append('close')


def test_normal_preparation_routes_lever_drift_to_capability_handoff():
    bridge = DriftedLeverBridge()
    result = ApplicationBrowserAgent(bridge, FixtureAnswerProvider({'Name': 'Synthetic Candidate'})).prepare(TARGET)
    assert bridge.calls == ['lever_observe', 'close']
    assert result.status == 'NEEDS_INPUT'
    assert 'Lever' in result.reason
    assert not result.submitted


def test_executor_rejects_legacy_lever_replay_without_dedicated_review():
    plan = ApplicationPlan(plan_id='synthetic-plan', workflow_id='synthetic-workflow',
                           apply_url=TARGET, resume_digest='sha256:synthetic')
    result = ApplicationExecutor().execute(plan)
    assert result.status == STATUS_BLOCKED
    assert not result.browser_called
    assert 'Lever' in result.reason


CORPUS = Path(__file__).resolve().parent / 'fixtures' / 'lever'
ANSWERS = {
    'Full name': 'Synthetic Candidate',
    'Why this role?': 'I like synthetic reports.',
    'Work preference': 'Remote',
    'Preferred schedule': 'Morning',
    'Time zone': 'Eastern Test Zone',
}


class ApprovedFixtureAnswers(FixtureAnswerProvider):
    def __init__(self, tmp_path, *, answers=None, altered=False):
        super().__init__(ANSWERS if answers is None else answers)
        path = tmp_path / 'synthetic-resume.pdf'
        content = (CORPUS.parent / 'ats' / 'upload_fixture.pdf').read_bytes()
        path.write_bytes(content + b'\n% changed' if altered else content)
        self.resume_path = str(path)
        self.resume_digest = 'sha256:' + hashlib.sha256(content).hexdigest()
        self.authority_calls = []
        self.needs = []
        self.need_details = []

    def resume_upload_authority(self, *, bytes_changed=False):
        self.authority_calls.append(bytes_changed)
        return not bytes_changed, 'Resume bytes changed after approval' if bytes_changed else ''

    def record_needs_for(self, field, reason, **kwargs):
        self.needs.append((field.name, reason))
        self.need_details.append(kwargs)


@pytest.fixture
def chromium_lever(tmp_path):
    bridge = BrowserBridge(StdioTransport(env={
        'NODE_OPTIONS': f'--import={(CORPUS / "bootstrap.mjs").as_uri()}',
        'GCE_BROWSER_UPLOAD_ROOTS': str(tmp_path),
        'GCE_LEVER_FIXTURE_AUDIT': str(tmp_path / 'browser-audit.txt'),
    }))
    yield bridge
    bridge.close()


def test_chromium_lever_posting_entry_review_and_exact_upload(chromium_lever, tmp_path):
    answers = ApprovedFixtureAnswers(tmp_path)
    result = ApplicationBrowserAgent(chromium_lever, answers).prepare(TARGET.removesuffix('/apply'))
    assert result.status == 'READY_FOR_FINAL_REVIEW', result.reason
    assert result.review_verified and not result.submitted
    assert result.lever_review == {
        'version': 1, 'url': TARGET, 'fingerprint': result.final_fingerprint,
        'attachment_digest': answers.resume_digest, 'save_capability': 'none_observed',
    }
    assert {field.label: field.value for field in result.filled} == {
        **ANSWERS, 'Work preference': 'remote', 'Preferred schedule': 'morning',
        'Resume': 'synthetic-resume.pdf',
    }
    assert answers.authority_calls == [False]
    assert 'browser-session only' in result.reason


@pytest.mark.parametrize(('fixture', 'reason', 'question'), [
    ('stale-options', 'option catalog changed', 'schedule'),
    ('validation', 'resolve the visible form validation', 'schedule'),
    ('upload-failure', 'filename were not independently verified', 'resume'),
    ('upload-replaced', 'filename were not independently verified', 'resume'),
    ('consent', 'consent or signature', 'signatureName'),
    ('unsupported', 'unsupported control', 'start'),
    ('foreign-action', 'form is unverified', None),
    ('replacement', 'reviewed field', 'name'),
])
def test_chromium_lever_hands_off_unverified_forms(chromium_lever, tmp_path, fixture, reason, question):
    answers = ApprovedFixtureAnswers(tmp_path)
    result = ApplicationBrowserAgent(chromium_lever, answers).prepare(f'{TARGET}?fixture={fixture}')
    assert result.status == 'NEEDS_INPUT', result.reason
    assert reason in result.reason
    assert result.lever_review == {} and not result.review_verified and not result.submitted
    if question and fixture not in {'consent', 'replacement'}:
        assert any(name == question for name, _ in answers.needs)
    if fixture == 'consent':
        assert not result.filled and result.needs[0].label == 'Name'
        assert not answers.needs
    if fixture == 'replacement':
        assert not result.filled and not result.needs and not answers.needs
    if fixture == 'stale-options':
        detail = answers.need_details[-1]
        assert detail['options'] == ['Late morning', 'Evening']
        assert detail['complete'] and detail['context'].startswith('lever:')


def test_chromium_lever_reports_save_without_using_it(chromium_lever, tmp_path):
    result = ApplicationBrowserAgent(chromium_lever, ApprovedFixtureAnswers(tmp_path)).prepare(f'{TARGET}?fixture=save')
    assert result.review_verified, result.reason
    assert 'Save control was observed and left untouched' in result.reason
    assert result.lever_review['save_capability'] == 'observed'


def test_chromium_lever_requires_new_approval_after_changed_resume_bytes(chromium_lever, tmp_path):
    answers = ApprovedFixtureAnswers(tmp_path, altered=True)
    result = ApplicationBrowserAgent(chromium_lever, answers).prepare(TARGET)
    assert result.status == 'NEEDS_INPUT'
    assert 'Resume bytes changed after approval' in result.reason
    assert answers.authority_calls == [False, True]
    assert not result.review_verified


def test_chromium_lever_conditional_question_requires_its_own_answer(chromium_lever, tmp_path):
    answers = ApprovedFixtureAnswers(tmp_path, answers={key: val for key, val in ANSWERS.items() if key != 'Time zone'})
    result = ApplicationBrowserAgent(chromium_lever, answers).prepare(TARGET)
    assert result.status == 'NEEDS_INPUT'
    assert result.needs[0].label == 'Time zone'
    assert any(name == 'zone' for name, _ in answers.needs)


@pytest.mark.parametrize(('query', 'status', 'reason'), [
    ('', 'BLOCKED', 'Reconcile the existing attempt'),
    ('?fixture=marketing', 'NEEDS_INPUT', 'form is unverified'),
])
def test_chromium_lever_distinguishes_owned_confirmation(chromium_lever, query, status, reason):
    url = TARGET.removesuffix('/apply') + '/thanks' + query
    result = ApplicationBrowserAgent(chromium_lever, FixtureAnswerProvider({})).prepare(url)
    assert result.status == status, result.reason
    assert reason in result.reason
    assert not result.filled and not result.submitted and not result.lever_review


def test_chromium_lever_scoped_tools_reject_generic_replay(chromium_lever):
    chromium_lever.open(TARGET, lever_preparation=True)
    with pytest.raises(BrowserToolError, match='dedicated preparation tools') as error:
        chromium_lever.answer_field('name', 'Generic replay')
    assert error.value.code == 'lever_scope_required'
    assert chromium_lever.lever_observe()['fields'][0]['value'] == ''


def test_node_executor_refuses_lever_before_browser_launch(tmp_path):
    plan = tmp_path / 'legacy-lever.json'
    plan.write_text(json.dumps({'apply_url': TARGET}), encoding='utf-8')
    script = CORPUS.parents[2] / 'browser' / 'application-executor.mjs'
    result = subprocess.run(
        ['node', str(script), '--plan', str(plan)], check=True,
        capture_output=True, text=True, env={
            **os.environ, 'NODE_OPTIONS': f'--import={(CORPUS / "bootstrap.mjs").as_uri()}',
            'GCE_LEVER_FIXTURE_DENY_LAUNCH': '1',
        },
    )
    observed = json.loads(result.stdout)
    assert observed['status'] == 'blocked'
    assert 'Lever requires manual' in observed['reason']
    assert observed['effects'] == []


def test_chromium_lever_guards_against_page_write_without_saving(chromium_lever, tmp_path):
    result = ApplicationBrowserAgent(chromium_lever, ApprovedFixtureAnswers(tmp_path)).prepare(
        f'{TARGET}?fixture=deny-write',
    )
    assert result.review_verified, result.reason
    assert result.filled[0].value == ANSWERS['Full name']
    assert not result.submitted
    audit = (tmp_path / 'browser-audit.txt').read_text().splitlines()
    assert audit == ['POST attempted by fixture']


def test_executor_uses_shared_authority_without_browser_replay(monkeypatch):
    from src.workflow.application_executor import AuthorizationDecision, STATUS_DRY_RUN

    fingerprint = 'a' * 64
    plan = ApplicationPlan(
        plan_id='synthetic-plan', workflow_id='synthetic-workflow', ats='lever',
        apply_url=TARGET, resume_digest='sha256:synthetic',
        browser_context={
            'lever_review': {'version': 1, 'url': TARGET, 'fingerprint': fingerprint,
                             'attachment_digest': 'sha256:synthetic', 'save_capability': 'none_observed'},
            'final_observation': {'review_verified': True, 'fingerprint': fingerprint},
        },
    )
    executor = ApplicationExecutor()
    approvals = []

    def authorize(*args, **kwargs):
        approvals.append(kwargs['approval_id'])
        return AuthorizationDecision(allowed=True, reason='allowed', approval_id='synthetic-approval')

    def forbidden():
        raise AssertionError('Lever final handoff must not use generic browser replay')

    monkeypatch.setattr(executor, 'authorize', authorize)
    monkeypatch.setattr(executor, '_runner', forbidden)
    assert executor.execute(plan, approval_id='synthetic-approval').status == STATUS_DRY_RUN
    assert approvals == ['synthetic-approval', 'synthetic-approval']

    submit = executor.execute(plan, submit=True)
    assert submit.status == STATUS_BLOCKED and 'manual' in submit.reason and not submit.browser_called
    assert len(approvals) == 2

    plan.browser_context['lever_review']['url'] = TARGET.replace('/synthetic/', '/other/')
    stale = executor.execute(plan, approval_id='synthetic-approval')
    assert stale.status == STATUS_BLOCKED and 'exact hosted application' in stale.reason
    assert len(approvals) == 2



def test_final_review_projection_and_approval_request_require_manual_lever_handoff(monkeypatch):
    from src.workflow.application_control import request_submit_approval
    from src.workflow.application_plan_builder import ApplicationPlanBuilder, canonical_plan_payload, plan_digest_for_payload
    from src.workflow.previews import application_plan_review

    plan = ApplicationPlan(plan_id='synthetic-plan', workflow_id='synthetic-workflow', apply_url=TARGET,
                           resume_digest='sha256:synthetic', browser_context={'lever_review': {'version': 1}})
    digest = plan_digest_for_payload(canonical_plan_payload(plan))
    plan.browser_context['lever_review']['version'] = 2
    assert plan_digest_for_payload(canonical_plan_payload(plan)) != digest

    review = application_plan_review(plan)
    assert review['submission_ready'] is False
    assert 'finish review manually' in review['manual_handoff']

    monkeypatch.setattr(ApplicationPlanBuilder, 'get_plan', lambda self, plan_id: plan)
    monkeypatch.setattr(ApplicationPlanBuilder, 'latest_plan', lambda self, workflow_id: plan)

    class NoApproval:
        def create_request(self, request):
            raise AssertionError('Lever review must not create submit approval authority')

    code, body = request_submit_approval(object(), NoApproval(), plan.plan_id)
    assert code == 409
    assert body['blockers'] == [review['manual_handoff']]


def test_chromium_lever_workflow_uses_destination_proof_resolver_and_plan(chromium_lever, tmp_path, monkeypatch):
    from destination_test_support import bind_destination
    from test_astra_g1 import _setup
    from src.workflow.application_plan_builder import ApplicationPlanBuilder
    from src.workflow.application_preparation import ApplicationPreparationService
    from src.workflow.domain import CandidateProfile

    store, workflow = _setup(tmp_path)
    artifact = store.list_artifacts(workflow.workflow_id)[0]
    resume = Path(artifact['ref'])
    actual_digest = 'sha256:' + hashlib.sha256(resume.read_bytes()).hexdigest()
    store.record_artifact(workflow.workflow_id, 'resume_pdf', digest=actual_digest, ref=str(resume))
    target = TARGET + '?fixture=workflow'
    bind_destination(store, workflow, target)
    checked = []

    def verify(_store, state, material, **_kwargs):
        checked.append((state.workflow_id, material['digest']))
        return material['digest'] == actual_digest, 'wrong synthetic approval digest'

    monkeypatch.setattr('src.workflow.resume_provenance.verify_resume_binding', verify)

    def forbidden(*args):
        raise AssertionError('Lever preparation must leave persistent browser state untouched')

    monkeypatch.setattr('src.workflow.apply_session.load_storage_state', forbidden)
    monkeypatch.setattr('src.workflow.apply_session.persist_storage_state', forbidden)
    profile = CandidateProfile(profile_id='synthetic-profile', full_name=ANSWERS['Full name'])
    service = ApplicationPreparationService(
        store, bridge_factory=lambda _workflow: chromium_lever, profile_provider=lambda _workflow: profile,
        notify=False, require_resume_binding=True,
    )
    result = service.prepare(workflow.workflow_id, apply_url=target)
    assert result.review_verified, result.reason
    assert not result.session_info.get('saved_path')
    plan = ApplicationPlanBuilder(store).latest_plan(workflow.workflow_id)
    assert plan.plan_id == result.plan_id and plan.ats == 'lever' and plan.apply_url == target
    review = plan.browser_context['lever_review']
    assert review['attachment_digest'] == plan.resume_digest == actual_digest
    assert plan.browser_context['final_observation']['fingerprint'] == review['fingerprint']
    assert checked == [(workflow.workflow_id, actual_digest)] * 3
    assert any(field.get('answer') == ANSWERS['Full name'] for field in plan.prepared_fields)


def test_lever_full_name_fact_requires_exact_owned_native_identity():
    from src.agents.answer_resolver import AnswerResolver, ResolutionStatus
    from src.workflow.domain import CandidateProfile

    resolver = AnswerResolver(CandidateProfile(profile_id='synthetic-profile', full_name=ANSWERS['Full name']))
    field = BrowserField(field_id='owned-name', label='Full name', name='name', control='textbox',
                         input_type='text', form_scoped=True)
    assert resolver.resolve_field(field, PageState(url=TARGET)).answer == ANSWERS['Full name']
    for candidate, url in (
        (field.model_copy(update={'form_scoped': False}), TARGET),
        (field.model_copy(update={'section': 'Electronic signature'}), TARGET),
        (field, TARGET.replace('jobs.lever.co', 'showcase.invalid')),
        (field, TARGET.removesuffix('/apply')),
    ):
        assert resolver.resolve_field(candidate, PageState(url=url)).status is ResolutionStatus.NEEDS_INPUT



def test_chromium_lever_owned_card_labels_and_radio_without_legend(chromium_lever, tmp_path):
    result = ApplicationBrowserAgent(chromium_lever, ApprovedFixtureAnswers(tmp_path)).prepare(
        TARGET + '?fixture=cards',
    )
    assert result.review_verified, result.reason
    assert {item.label: item.value for item in result.filled} == {
        **ANSWERS, 'Work preference': 'remote', 'Preferred schedule': 'morning',
        'Resume': 'synthetic-resume.pdf',
    }


def test_chromium_lever_preapproved_legal_consent_stays_manual(chromium_lever, tmp_path):
    class NeverResolveConsent(ApprovedFixtureAnswers):
        def __call__(self, field, state):
            assert field.name != 'privacy', 'legal authorization reached the ordinary answer provider'
            return super().__call__(field, state)

    answers = NeverResolveConsent(tmp_path, answers={**ANSWERS, 'I authorize processing of my personal data': True})
    target = TARGET + '?fixture=legal-consent'
    result = ApplicationBrowserAgent(chromium_lever, answers).prepare(target)
    assert 'consent or signature' in result.reason
    assert not result.filled and not result.review_verified and not answers.needs

    chromium_lever.open(target, lever_preparation=True)
    snapshot = chromium_lever.lever_observe()
    field = next(field for field in snapshot['fields'] if field['name'] == 'privacy')
    with pytest.raises(BrowserToolError) as error:
        chromium_lever.lever_fill(snapshot, field, True)
    assert error.value.code == 'lever_field_changed'
    assert chromium_lever.lever_observe()['fields'][0]['value'] is False


@pytest.mark.parametrize('variant', ['option-race', 'owner-race'])
def test_chromium_lever_rechecks_connected_control_at_native_commit(chromium_lever, tmp_path, variant):
    result = ApplicationBrowserAgent(chromium_lever, ApprovedFixtureAnswers(tmp_path)).prepare(
        TARGET + '?fixture=' + variant,
    )
    assert 'lever_field_changed' in result.reason
    assert not result.review_verified
    assert not any(field.label == 'Preferred schedule' for field in result.filled)
    audit = (tmp_path / 'browser-audit.txt').read_text().splitlines()
    assert audit == ['mutated connected schedule before commit']


@pytest.mark.parametrize('source', [REDIRECT, EMBEDDED])
def test_chromium_lever_unverified_landing_never_reaches_generic_preparation(chromium_lever, source):
    class NeverResolve:
        def __call__(self, field, state):
            raise AssertionError('unverified Lever redirect reached candidate answers')

    result = ApplicationBrowserAgent(chromium_lever, NeverResolve()).prepare(source)
    assert result.status == 'NEEDS_INPUT'
    assert 'fresh verification of the exact hosted application' in result.reason
    assert not result.filled and not result.review_verified


@pytest.mark.parametrize('source', [REDIRECT, EMBEDDED])
def test_chromium_lever_unverified_landing_never_reaches_standalone_executor(tmp_path, source):
    plan = tmp_path / 'unverified-landing.json'
    plan.write_text(json.dumps({'apply_url': source,
                                'answers': [{'question': 'Full name', 'answer': 'Synthetic Candidate'}]}), encoding='utf-8')
    result = subprocess.run(
        ['node', str(CORPUS.parents[2] / 'browser' / 'application-executor.mjs'), '--plan', str(plan)],
        check=True, capture_output=True, text=True,
        env={**os.environ, 'NODE_OPTIONS': f'--import={(CORPUS / "bootstrap.mjs").as_uri()}'},
    )
    observed = json.loads(result.stdout)
    assert observed['status'] == 'blocked'
    assert 'fresh verification' in observed['reason']
    assert observed['observed_url'] == TARGET
    assert observed['effects'] == ['read']


def test_chromium_lever_saved_answer_is_field_and_catalog_bound(chromium_lever, tmp_path, monkeypatch):
    from destination_test_support import bind_destination
    from test_astra_g1 import _setup
    from src.workflow.application_preparation import ApplicationPreparationService
    from src.workflow.application_questions import ApplicationQuestionService
    from src.workflow.answer_learning import evidence_for
    from src.workflow.domain import CandidateProfile

    store, workflow = _setup(tmp_path)
    artifact = store.list_artifacts(workflow.workflow_id)[0]
    resume = Path(artifact['ref'])
    digest = 'sha256:' + hashlib.sha256(resume.read_bytes()).hexdigest()
    store.record_artifact(workflow.workflow_id, 'resume_pdf', digest=digest, ref=str(resume))
    monkeypatch.setattr('src.workflow.resume_provenance.verify_resume_binding', lambda *a, **k: (True, ''))
    profile = CandidateProfile(profile_id='synthetic-profile', full_name=ANSWERS['Full name'])
    service = ApplicationPreparationService(
        store, bridge_factory=lambda _workflow: chromium_lever, profile_provider=lambda _workflow: profile,
        notify=False, require_resume_binding=True,
    )
    questions = ApplicationQuestionService(store)
    target = TARGET + '?fixture=replay'
    bind_destination(store, workflow, target)
    first = service.prepare(workflow.workflow_id, apply_url=target)
    assert first.status == 'NEEDS_INPUT' and len(first.pending_question_ids) == 1
    approved = first.pending_question_ids[0]
    assert evidence_for(store, approved)['field']['name'] == 'schedule'
    questions.resolve_question(approved, 'Morning', workflow_id=workflow.workflow_id, save_for_future_use=False)

    second = service.prepare(workflow.workflow_id, apply_url=target)
    assert second.status == 'NEEDS_INPUT' and len(second.pending_question_ids) == 1
    unrelated = second.pending_question_ids[0]
    assert unrelated != approved
    assert evidence_for(store, unrelated)['field']['name'] == 'otherSchedule'
    assert questions.get_question(approved)['status'] == 'resolved'

    changed = TARGET + '?fixture=replay-new-catalog'
    bind_destination(store, workflow, changed)
    latest = service.prepare(workflow.workflow_id, apply_url=changed)
    assert latest.status == 'NEEDS_INPUT' and 'exact option catalog changed' in latest.reason
    new_cards = [key for key in latest.pending_question_ids if key != unrelated]
    assert len(new_cards) == 1 and new_cards[0] != approved
    current = evidence_for(store, new_cards[0])
    assert current['field']['name'] == 'schedule'
    assert current['field']['options'][0]['value'] == 'morning-revised'
    assert current['page_context'] == evidence_for(store, approved)['page_context']
    assert questions.get_question(approved)['status'] == 'superseded'
    assert questions.get_question(approved)['options_hash'] != questions.get_question(new_cards[0])['options_hash']
    assert questions._human_answer(approved)['value_json'] == '"Morning"'


def test_chromium_lever_blocks_native_text_that_exceeds_the_form_limit(chromium_lever, tmp_path):
    result = ApplicationBrowserAgent(chromium_lever, ApprovedFixtureAnswers(tmp_path)).prepare(
        TARGET + '?fixture=length-limit',
    )
    assert result.status == 'NEEDS_INPUT' and 'lever_value_unverified' in result.reason
    assert not result.review_verified
    assert not any(field.label == 'Why this role?' for field in result.filled)


def test_chromium_lever_native_bridge_refuses_storage_import_and_export(chromium_lever):
    state = {
        'cookies': [{'name': 'syntheticImported', 'value': '1', 'domain': 'jobs.lever.co', 'path': '/',
                     'expires': -1, 'httpOnly': False, 'secure': True, 'sameSite': 'Lax'}],
        'origins': [{'origin': 'https://jobs.lever.co',
                     'localStorage': [{'name': 'syntheticImported', 'value': '1'}]}],
    }
    chromium_lever.open(TARGET + '?fixture=state-injection', storage_state=state, lever_preparation=True)
    assert chromium_lever.lever_observe()['fields'][0]['value'] == ''
    assert chromium_lever.session_info()['storage_state'] is None


def test_chromium_lever_default_managed_worker_rechecks_attachment_and_stops_without_storage(
    chromium_lever, tmp_path, monkeypatch,
):
    from destination_test_support import bind_destination
    from test_astra_g1 import _setup
    from test_s6_worker import wait_for
    from src.workflow.application_plan_builder import ApplicationPlanBuilder
    from src.workflow.application_preparation import ApplicationPreparationService
    from src.workflow.application_questions import ApplicationQuestionService
    from src.workflow.domain import CandidateProfile
    from src.workflow.session_runtime import WorkerSessionManager

    store, workflow = _setup(tmp_path)
    artifact = store.list_artifacts(workflow.workflow_id)[0]
    resume = Path(artifact['ref'])
    digest = 'sha256:' + hashlib.sha256(resume.read_bytes()).hexdigest()
    store.record_artifact(workflow.workflow_id, 'resume_pdf', digest=digest, ref=str(resume))
    target = TARGET + '?fixture=worker'
    bind_destination(store, workflow, target)
    checked = []

    def verify(_store, state, material, **_kwargs):
        checked.append((state.workflow_id, material['digest']))
        return material['digest'] == digest, 'unexpected synthetic material'

    persisted = []
    monkeypatch.setattr('src.workflow.resume_provenance.verify_resume_binding', verify)
    monkeypatch.setattr('src.workflow.apply_session.persist_storage_state', lambda *args: persisted.append(args))
    profile = CandidateProfile(profile_id='synthetic-profile', full_name=ANSWERS['Full name'])
    service = ApplicationPreparationService(
        store, bridge_factory=lambda _workflow: chromium_lever, profile_provider=lambda _workflow: profile,
        notify=False, require_resume_binding=True,
    )
    manager = WorkerSessionManager(service, poll_seconds=.02)
    try:
        row = manager.enqueue(workflow.workflow_id)

        def session_status(expected):
            rows = manager.authority.projection()['sessions']
            return rows[0] if rows and rows[0]['state'] == expected else None

        wait_for(lambda: session_status('NEEDS_INPUT'))
        assert chromium_lever.session_info()['storage_state'] is None
        first = chromium_lever.lever_observe()
        file_slot = next(field for field in first['fields'] if field['control'] == 'file_upload')
        assert file_slot['value'] == resume.name and file_slot['attachment_digest'] == digest
        questions = ApplicationQuestionService(store)
        pending = [question for question in questions.list_questions(workflow.workflow_id)
                   if question['status'] == 'needs_input']
        assert len(pending) == 1 and pending[0]['question'] == 'Preferred schedule'
        questions.resolve_question(pending[0]['question_id'], 'Morning', workflow_id=workflow.workflow_id,
                                   save_for_future_use=False)
        manager.enqueue(workflow.workflow_id, refresh_answers=True, intent_key='synthetic-approved-answer')
        ready = wait_for(lambda: session_status('READY_FOR_FINAL_REVIEW'))
        assert ready['session_id'] == row['session_id']
        second = chromium_lever.lever_observe()
        assert second['form_id'] == first['form_id']
        plan = ApplicationPlanBuilder(store).latest_plan(workflow.workflow_id)
        assert plan.browser_context['lever_review']['attachment_digest'] == digest
        assert checked == [(workflow.workflow_id, digest)] * 5
        audit = (tmp_path / 'browser-audit.txt').read_text().splitlines()
        assert audit == ['worker attached the approved PDF']

        manager.authority.request_control(workflow.workflow_id, 'stop', generation=ready['generation'],
                                          operation_key='synthetic-lever-stop')
        wait_for(lambda: session_status('STOPPED'))
        wait_for(lambda: not manager.handles)
        assert not persisted
    finally:
        manager.close_test_fixture()


def test_chromium_lever_storage_stays_fenced_after_embedded_frame_is_removed(chromium_lever):
    url = 'https://brief-frame.fixture.invalid/application'
    chromium_lever.open(url)
    assert chromium_lever.page_state().active_headings == ['Synthetic frame removed']
    assert chromium_lever.session_info()['storage_state'] is None


@pytest.mark.parametrize('mixed', [False, True])
def test_chromium_lever_guard_preserves_clean_generic_storage_behavior(chromium_lever, mixed):
    storage_state = None
    if mixed:
        storage_state = {
            'cookies': [{'name': 'syntheticPollution', 'value': '1', 'domain': '.lever.co', 'path': '/',
                         'expires': -1, 'httpOnly': False, 'secure': True, 'sameSite': 'Lax'}],
            'origins': [{'origin': 'https://jobs.lever.co',
                         'localStorage': [{'name': 'syntheticPollution', 'value': '1'}]}],
        }
    chromium_lever.open('https://brief-frame.fixture.invalid/clean', storage_state=storage_state)
    storage = chromium_lever.session_info()['storage_state']
    assert storage == {
        'cookies': [],
        'origins': [{
            'origin': 'https://brief-frame.fixture.invalid',
            'localStorage': [{'name': 'syntheticGeneric', 'value': 'retained'}],
        }],
    }

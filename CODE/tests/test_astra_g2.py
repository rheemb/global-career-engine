"""G2: field-specific mismatch cards, exact human choices, and drift replay."""
from __future__ import annotations

import json

import pytest

from src.agents.answer_resolver import QuestionResolution, ResolutionStatus
from src.agents.answer_resolver import AnswerResolver
from src.agents.application_browser import ApplicationBrowserAgent, ResolverAnswerProvider
from src.db.workflow_store import WorkflowStore
from src.workflow import ui_data
from src.workflow.application_questions import ApplicationQuestionError, ApplicationQuestionService
from src.workflow.browser_bridge import BrowserBridge
from src.workflow.browser_models import BrowserField, OptionItem, PageState
from src.workflow.domain import CandidateProfile, ExecutionMode, InitiatorSource, TargetCountry, WorkflowInitiator, WorkflowState, WorkflowStatus


def _store(tmp_path):
    store = WorkflowStore(tmp_path / 'g2.sqlite')
    workflow = WorkflowState(
        workflow_id='wf-g2', job_id='job-g2', job_revision_id='rev-g2',
        execution_mode=ExecutionMode.UI, target_country=TargetCountry.US,
        initiator=WorkflowInitiator(source=InitiatorSource.UI),
    )
    store.ensure_case(workflow)
    store.save_checkpoint(workflow.workflow_id, workflow.workflow_id,
                          {'workflow': workflow, 'node_trace': [], 'route': '__end__'})
    return store, workflow


def _field(options=('Company Website', 'Referral')):
    return BrowserField(field_id='f13', name='how_heard', label='Select One Required',
                        group_label='How did you hear about us?*', required=True,
                        control='combobox', options=[OptionItem(label=o, value=o) for o in options])


def _mismatch(options=('Company Website', 'Referral')):
    return QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,
                              question_text='How did you hear about us?*',
                              reason='approved answer not among available options',
                              canonical_key='', options=list(options),
                              expected_answer='Prior employer careers site',
                              expected_source='answer_vault', mismatch=True,
                              required=True)


def test_delisted_archived_job_leaves_history_but_no_actionable_cards(tmp_path):
    store, workflow = _store(tmp_path)
    questions = ApplicationQuestionService(store)
    qid = questions.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep',
                                      field=_field(), resolution=_mismatch())
    assert ui_data.needs_input_payload(store)['pending_count'] == 1
    store.set_workflow_status(workflow.workflow_id, WorkflowStatus.IGNORED,
                              actor='operator', note='posting delisted; preserve history')
    assert questions.get_question(qid)['status'] == 'needs_input'
    assert ui_data.needs_input_payload(store)['pending_count'] == 0
    assert ui_data.grid_rows(store, None)['rows'][0]['status'] == 'IGNORED'


def test_mismatch_card_carries_evidence_and_save_validates_snapshot(tmp_path):
    store, workflow = _store(tmp_path)
    service = ApplicationQuestionService(store)
    qid = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep',
                                    field=_field(), resolution=_mismatch())
    card = next(q for q in ui_data.needs_input_payload(store)['questions'] if q.get('question_id') == qid)
    assert card['kind'] == 'application_question'
    assert card['reason'] == 'option_mismatch'
    assert card['control'] == 'combobox'
    assert card['options'] == ['Company Website', 'Referral']
    assert card['expected_answer'] == 'Prior employer careers site'
    assert card['expected_source'] == 'answer_vault'
    assert card['options_hash']
    with pytest.raises(ApplicationQuestionError):
        service.resolve_question(qid, 'Job Board', workflow_id=workflow.workflow_id,
                                 expected_options_hash=card['options_hash'])
    with pytest.raises(ApplicationQuestionError):
        service.resolve_question(qid, 'Company Website', workflow_id=workflow.workflow_id,
                                 expected_options_hash='old-opt-hash')
    saved = service.resolve_question(qid, 'Company Website', workflow_id=workflow.workflow_id,
                                     expected_options_hash=card['options_hash'])
    assert saved['status'] == 'resolved'
    assert json.loads(service._human_answer(qid)['value_json']) == 'Company Website'


def test_resolved_human_answer_is_superseded_on_drift_without_deletion(tmp_path):
    store, workflow = _store(tmp_path)
    service = ApplicationQuestionService(store)
    field = _field()
    prior = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep', field=field,
                                      resolution=_mismatch())
    service.resolve_question(prior, 'Company Website', workflow_id=workflow.workflow_id)
    # Previous browser fills can relabel answer_source while the durable human
    # answer remains authoritative (W23g); drift must still create a new card.
    with store.transaction() as conn:
        conn.execute("UPDATE application_questions SET answer_source = 'candidate_profile' WHERE question_id = ?", (prior,))
    changed = _field(('Official Careers Site', 'Recruiter'))
    new = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep', field=changed,
                                    resolution=QuestionResolution(
                                        status=ResolutionStatus.NEEDS_INPUT,
                                        question_text='How did you hear about us?*',
                                        options=['Official Careers Site', 'Recruiter'],
                                        expected_answer='Company Website', expected_source='user_response',
                                        reason='approved answer not among available options', mismatch=True,
                                        required=True))
    assert new != prior
    assert service.get_question(prior)['status'] == 'superseded'
    assert json.loads(service._human_answer(prior)['value_json']) == 'Company Website'
    fresh = service.get_question(new)
    assert fresh['status'] == 'needs_input'
    assert json.loads(fresh['options_json']) == ['Official Careers Site', 'Recruiter']
    assert [q['question_id'] for q in ui_data.needs_input_payload(store)['questions'] if q['kind'] == 'application_question'] == [new]
    service.resolve_question(new, 'Official Careers Site', workflow_id=workflow.workflow_id)
    assert json.loads(service._human_answer(new)['value_json']) == 'Official Careers Site'
    metrics = ui_data.option_mismatch_analytics_payload(store)
    assert metrics['total'] == 2
    assert metrics['groups'][0]['asked'] == 2
    assert metrics['groups'][0]['resolved'] == 1
    assert metrics['groups'][0]['options_changed'] == 1
    assert metrics['groups'][0]['outstanding'] == 0


def test_unanswered_question_refreshes_options_without_reusing_old_card(tmp_path):
    store, workflow = _store(tmp_path)
    service = ApplicationQuestionService(store)
    first = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep',
                                      field=_field(), resolution=_mismatch())
    first_hash = service.get_question(first)['options_hash']
    changed_field = _field(('Official Careers Site', 'Recruiter'))
    refreshed = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep',
                                          field=changed_field, resolution=_mismatch(
                                              ('Official Careers Site', 'Recruiter')))
    assert refreshed != first
    assert service.get_question(first)['status'] == 'superseded'
    assert service.get_question(refreshed)['status'] == 'needs_input'
    assert service.get_question(refreshed)['options_hash'] != first_hash
    with pytest.raises(ApplicationQuestionError, match='options changed'):
        service.resolve_question(refreshed, 'Official Careers Site', workflow_id=workflow.workflow_id,
                                 expected_options_hash=first_hash)
    assert [q['question_id'] for q in ui_data.needs_input_payload(store)['questions']
            if q['kind'] == 'application_question'] == [refreshed]


def test_prefilled_country_reobserves_complete_options_and_resolves_old_card(tmp_path):
    from src.agents.application_browser import BrowserPreparation
    from src.agents.answer_vault import VaultAnswer, save_vault_answers

    store, workflow = _store(tmp_path)
    service = ApplicationQuestionService(store)
    label = 'United States of America'
    field = BrowserField(field_id='country', label='Country', name='country',
                         control='combobox', required=True, value=label)
    old = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep', field=field,
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,
            question_text='Country', canonical_key='country', mismatch=True,
            expected_answer=label, expected_source='user_response',
            options=['Canada'], options_complete=False, required=True))
    save_vault_answers(store, [VaultAnswer(canonical_key='country', answer=label, source='user_response')])

    class Transport:
        def __init__(self):
            self.probes = 0
        def call(self, tool, params):
            if tool == 'field_options':
                self.probes += 1
                return {'options': ['Canada', label], 'complete': True, 'diag': {'controlled': True}}
            if tool == 'list_fields':
                return {'fields': [field.model_dump()]}
            if tool == 'answer_field':
                raise AssertionError('prefilled Country must not be clicked again')
            raise AssertionError(tool)
    transport = Transport()
    provider = ResolverAnswerProvider(
        AnswerResolver(CandidateProfile(profile_id='example', approved_application_answers={'country': label}),
                       store=store, country_code='US'),
        question_service=service, workflow_id=workflow.workflow_id, plan_id='prep')
    agent = ApplicationBrowserAgent(BrowserBridge(transport=transport), provider,
                                    current_url='https://example.wd1.myworkdayjobs.com/en-US/Example/job/Role_1')
    page = PageState(url=agent.current_url, headings=['My Information'])
    agent._fill_round([field], page, {}, {}, BrowserPreparation(status='FAILED'))
    assert transport.probes == 1
    assert service.get_question(old)['status'] == 'resolved'
    assert service.get_question(old)['options_complete'] == 1


def test_prefilled_country_never_resolves_partial_old_card(tmp_path):
    from src.agents.application_browser import BrowserPreparation

    store, workflow = _store(tmp_path)
    service = ApplicationQuestionService(store)
    label = 'United States of America'
    field = BrowserField(field_id='country', label='Country', name='country',
                         control='combobox', required=True, value=label)
    old = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep', field=field,
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,
            question_text='Country', canonical_key='country', mismatch=True,
            expected_answer=label, expected_source='user_response',
            options=['Canada'], options_complete=False, required=True))

    class PartialTransport:
        def call(self, tool, params):
            if tool == 'field_options':
                return {'options': ['Canada', label], 'complete': False}
            if tool == 'list_fields':
                return {'fields': [field.model_dump()]}
            if tool == 'answer_field':
                raise AssertionError('partial list cannot authorize a fill')
            raise AssertionError(tool)
    provider = ResolverAnswerProvider(
        AnswerResolver(CandidateProfile(profile_id='example', approved_application_answers={'country': label}),
                       store=store, country_code='US'),
        question_service=service, workflow_id=workflow.workflow_id, plan_id='prep')
    agent = ApplicationBrowserAgent(BrowserBridge(transport=PartialTransport()), provider,
                                    current_url='https://example.wd1.myworkdayjobs.com/en-US/Example/job/Role_1')
    agent._fill_round([field], PageState(url=agent.current_url, headings=['My Information']),
                      {}, {}, BrowserPreparation(status='FAILED'))
    assert service.get_question(old)['status'] == 'needs_input'


def test_prefilled_changed_option_keeps_old_human_answer_and_actionable_card(tmp_path):
    store, workflow = _store(tmp_path)
    service = ApplicationQuestionService(store)
    field = BrowserField(field_id='country', name='country', label='Country', control='combobox', required=True)
    old = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep', field=field,
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,
            question_text='Country', canonical_key='country', mismatch=True,
            expected_answer='Old choice', expected_source='user_response',
            options=['Old choice', 'Other'], required=True))
    service.resolve_question(old, 'Old choice', workflow_id=workflow.workflow_id)
    changed = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep', field=field,
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,
            question_text='Country', canonical_key='country', mismatch=True,
            expected_answer='Old choice', expected_source='user_response',
            options=['New choice', 'Other'], options_complete=False, required=True))
    assert changed != old
    observed = field.model_copy(update={
        'value': 'New choice', 'options_complete': True,
        'options': [OptionItem(label='New choice', value='New choice'), OptionItem(label='Other', value='Other')],
    })
    assert not service.reconcile_verified_option(workflow.workflow_id, observed, 'New choice')
    assert service.get_question(changed)['status'] == 'needs_input'
    assert json.loads(service._human_answer(old)['value_json']) == 'Old choice'


def test_newly_filled_verified_state_retires_old_partial_card(tmp_path):
    from src.agents.application_browser import BrowserPreparation

    store, workflow = _store(tmp_path)
    service = ApplicationQuestionService(store)
    field = BrowserField(field_id='state', label='State', name='state', control='combobox', required=True)
    previous = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep', field=field,
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT, question_text='State',
            canonical_key='state', mismatch=True, expected_answer='New choice',
            expected_source='user_response', options=['New choice', 'Other'], required=True))
    service.resolve_question(previous, 'New choice', workflow_id=workflow.workflow_id)
    reopened = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep', field=field,
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT, question_text='State',
            canonical_key='state', mismatch=True, expected_answer='New choice',
            expected_source='user_response', options=['Other'], options_complete=False, required=True))
    assert reopened != previous

    class Transport:
        selected = ''
        def call(self, tool, params):
            if tool == 'field_options':
                return {'options': ['New choice', 'Other'], 'complete': True}
            if tool == 'answer_field':
                self.selected = str(params['value'])
                return {'field_id': params['field_id'], 'control': 'combobox', 'value_set': self.selected}
            if tool == 'list_fields':
                return {'fields': [field.model_copy(update={'value': self.selected}).model_dump()]}
            raise AssertionError(tool)
    provider = ResolverAnswerProvider(
        AnswerResolver(CandidateProfile(profile_id='example', approved_application_answers={'state': 'New choice'}),
                       store=store, country_code='US'),
        question_service=service, workflow_id=workflow.workflow_id, plan_id='prep')
    url = 'https://example.wd1.myworkdayjobs.com/en-US/Example/job/Role_1'
    agent = ApplicationBrowserAgent(BrowserBridge(transport=Transport()), provider, current_url=url)
    agent._fill_round([field], PageState(url=url, headings=['My Information']), {}, {},
                      BrowserPreparation(status='FAILED'))
    assert service.get_question(reopened)['status'] == 'resolved'
    assert json.loads(service._human_answer(previous)['value_json']) == 'New choice'


def test_page_validation_is_a_new_editable_card_with_original_answer(tmp_path):
    from src.agents.application_browser import ResolverAnswerProvider

    store, workflow = _store(tmp_path)
    service = ApplicationQuestionService(store)
    field = _field()
    previous = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep',
                                         field=field, resolution=_mismatch())
    service.resolve_question(previous, 'Company Website', workflow_id=workflow.workflow_id)
    provider = ResolverAnswerProvider(AnswerResolver(CandidateProfile(full_name='Example Applicant')),
                                      question_service=service, workflow_id=workflow.workflow_id,
                                      plan_id='prep')
    assert provider.record_validation_for(field, 'This field requires a confirmed choice.',
                                          expected='Company Website', source='user_response')
    assert service.get_question(previous)['status'] == 'superseded'
    card = next(q for q in ui_data.needs_input_payload(store)['questions'] if q['kind'] == 'application_question')
    assert card['reason'] == 'validation_error'
    assert card['validation_message'] == 'This field requires a confirmed choice.'
    assert card['expected_answer'] == 'Company Website'
    assert card['expected_source'] == 'user_response'
    assert service._human_answer(previous) is not None


def test_repeated_takeover_is_not_lost_behind_a_new_queued_event(tmp_path):
    from src.agents.application_browser import BrowserPreparation
    from src.workflow.apply_session import record_preparation_result, record_state

    store, workflow = _store(tmp_path)
    stopped = BrowserPreparation(status='BLOCKED', reason='sign-in wall')
    record_preparation_result(store, workflow.workflow_id, stopped)
    record_state(store, workflow.workflow_id, 'APPLY_QUEUED', note='resume requested')
    record_preparation_result(store, workflow.workflow_id, stopped)
    assert ui_data.application_payload(store, None, workflow.workflow_id)['session_state'] == 'TAKEOVER'


def test_last_required_answer_queues_one_prepare_despite_optional_blank(tmp_path):
    from src.workflow.application_control import answer_question

    store, workflow = _store(tmp_path)
    service = ApplicationQuestionService(store)
    required = BrowserField(field_id='real', label='Why this role?', control='textarea', required=True)
    optional = BrowserField(field_id='other', label='Address Line 2', control='textbox', required=False)
    needed = lambda fld: QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,
                                             question_text=fld.label, required=fld.required)
    q_required = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep',
                                           field=required, resolution=needed(required))
    q_optional = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep',
                                           field=optional, resolution=needed(optional))
    status, payload = answer_question(store, None, q_required, {'value': 'Verified experience for this role.',
                                                                'workflow_id': workflow.workflow_id})
    assert status == 200
    assert payload['preparation_queued']
    assert service.get_question(q_optional)['status'] == 'needs_input'
    assert len([c for c in store.list_commands(status='pending') if c.workflow_id == workflow.workflow_id]) == 1


def test_save_all_leaves_empty_optional_unanswered_and_queues_once(tmp_path):
    from src.workflow.application_control import answer_questions_batch

    store, workflow = _store(tmp_path)
    service = ApplicationQuestionService(store)
    q_required = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep',
        field=BrowserField(field_id='f1', label='Reason?', control='textarea', required=True),
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT, question_text='Reason?', required=True))
    q_optional = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep',
        field=BrowserField(field_id='f2', label='Other details', control='textbox', required=False),
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT, question_text='Other details', required=False))
    status, result = answer_questions_batch(store, None, {
        'workflow_id': workflow.workflow_id,
        'answers': {q_required: {'value': 'Documented experience'}, q_optional: {'value': ''}},
    })
    assert status == 200
    assert result['preparation_queued']
    assert result['results'][q_optional]['skipped_optional']
    assert service.get_question(q_optional)['status'] == 'needs_input'
    assert len([c for c in store.list_commands(status='pending') if c.workflow_id == workflow.workflow_id]) == 1


def test_legacy_popup_chrome_is_retired_without_hiding_real_optional_text(tmp_path):
    store, workflow = _store(tmp_path)
    service = ApplicationQuestionService(store)

    def add(label, control):
        fld = BrowserField(field_id=label, label=label, control=control, required=False)
        return service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep', field=fld,
                                         resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,
                                                                       question_text=label, required=False))

    popup = add('items selected', 'listbox')
    phantom = add('f68', 'radio')
    address = add('Address Line 2', 'textbox')
    genuine = add('Veteran status', 'radio')
    assert service.archive_spurious_popup_cards(workflow.workflow_id) == 2
    assert service.get_question(popup)['status'] == 'skipped_optional'
    assert service.get_question(phantom)['status'] == 'skipped_optional'
    assert service.get_question(address)['status'] == 'needs_input'
    assert service.get_question(genuine)['status'] == 'needs_input'


def test_batch_api_rejects_stale_options_without_consuming_other_answers(tmp_path):
    from src.workflow.application_control import answer_questions_batch

    store, workflow = _store(tmp_path)
    service = ApplicationQuestionService(store)
    qid = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep',
                                    field=_field(), resolution=_mismatch())
    free_text = BrowserField(field_id='free', label='Why this role?', control='textarea', required=True)
    text_qid = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep', field=free_text,
                                         resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,
                                                                       question_text='Why this role?', required=True))
    status, result = answer_questions_batch(store, None, {
        'workflow_id': workflow.workflow_id,
        'answers': {qid: {'value': 'Company Website', 'options_hash': 'stale'},
                    text_qid: {'value': 'I can contribute verified data-engineering experience.'}},
    })
    assert status == 200
    assert result['results'][qid]['status'] == 409
    assert result['results'][text_qid]['status'] == 200
    assert service.get_question(qid)['status'] == 'needs_input'
    assert service.get_question(text_qid)['status'] == 'resolved'
    assert not result['preparation_queued']


def test_incomplete_option_snapshot_cannot_be_saved(tmp_path):
    store, workflow = _store(tmp_path)
    service = ApplicationQuestionService(store)
    resolution = _mismatch()
    resolution = resolution.model_copy(update={'options_complete': False})
    qid = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep',
                                    field=_field(), resolution=resolution)
    with pytest.raises(ApplicationQuestionError, match='options are incomplete'):
        service.resolve_question(qid, 'Company Website', workflow_id=workflow.workflow_id)


def test_stale_save_returns_current_mismatch_card(tmp_path):
    from src.workflow.application_control import answer_question

    store, workflow = _store(tmp_path)
    service = ApplicationQuestionService(store)
    qid = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep',
                                    field=_field(), resolution=_mismatch())
    status, payload = answer_question(store, None, qid, {
        'workflow_id': workflow.workflow_id,
        'value': 'Company Website',
        'options_hash': 'stale',
    })
    assert status == 409
    assert payload['refreshed_question']['question_id'] == qid
    assert payload['refreshed_question']['options_hash'] != 'stale'


def test_browser_reobserves_changed_options_and_fills_new_human_choice(tmp_path):
    from src.workflow.application_preparation import _HumanAnswerProvider

    store, workflow = _store(tmp_path)
    service = ApplicationQuestionService(store)
    old = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep', field=_field(),
                                    resolution=_mismatch())
    service.resolve_question(old, 'Company Website', workflow_id=workflow.workflow_id)
    field = _field(('Official Careers Site', 'Recruiter'))

    class Portal:
        def __init__(self):
            self.answers = []
            self.value = field.value

        def call(self, tool, params):
            if tool == 'open':
                return {'session_id': 'g2', 'url': params['url'], 'fingerprint': 'g2'}
            if tool == 'page_state':
                return PageState(url='https://other.wd5.myworkdayjobs.com/en-US/job/123',
                                 headings=['Application Questions'], buttons=['Submit application'],
                                 submit_buttons=['Submit application'], fingerprint='g2').model_dump()
            if tool == 'wait_for_change':
                return {'changed': False, 'fingerprint': 'g2'}
            if tool == 'list_fields':
                return {'fields': [field.model_copy(update={'value': self.value}).model_dump()], 'fingerprint': 'g2'}
            if tool == 'answer_field':
                self.answers.append(params['value'])
                self.value = params['value']
                return {'field_id': params['field_id'], 'control': 'combobox', 'value_set': params['value']}
            if tool == 'validation_errors':
                return {'issues': []}
            if tool == 'continue':
                return {'ready_for_final_review': True, 'submit_buttons': ['Submit application'], 'fingerprint': 'g2'}
            if tool == 'close':
                return {'closed': True}
            if tool == 'session_info':
                return {}
            raise AssertionError(tool)

    profile = CandidateProfile(full_name='Example Applicant')

    def prepare(portal):
        provider = ResolverAnswerProvider(AnswerResolver(profile, store=store),
                                          question_service=service, workflow_id=workflow.workflow_id,
                                          plan_id='prep')
        answers = _HumanAnswerProvider(provider, store, workflow.workflow_id)
        return ApplicationBrowserAgent(BrowserBridge(transport=portal), answers).prepare(
            'https://other.wd5.myworkdayjobs.com/en-US/job/123')

    first_portal = Portal()
    first = prepare(first_portal)
    assert first.status == 'NEEDS_INPUT'
    assert first_portal.answers == []
    assert service.get_question(old)['status'] == 'superseded'
    new = next(q for q in service.list_questions(workflow.workflow_id) if q['status'] == 'needs_input')
    assert new['kind'] == 'option_mismatch'
    assert json.loads(new['expected_answer_json']) == 'Company Website'
    assert new['expected_source'] == 'user_response'
    service.resolve_question(new['question_id'], 'Official Careers Site', workflow_id=workflow.workflow_id,
                             expected_options_hash=new['options_hash'])
    second_portal = Portal()
    second = prepare(second_portal)
    assert second.status == 'READY_FOR_FINAL_REVIEW'
    assert second_portal.answers == ['Official Careers Site']
    assert not second.submitted
    from src.workflow.application_plan_builder import ApplicationPlanBuilder

    pdf = tmp_path / 'approved.pdf'
    pdf.write_bytes(b'%PDF-1.4\nfixture\n')
    artifact_id = store.record_artifact(workflow.workflow_id, 'resume_pdf',
                                        digest='sha256:g2-fixture', ref=str(pdf))
    plan = ApplicationPlanBuilder(store).build(workflow,
        apply_url='https://other.wd5.myworkdayjobs.com/en-US/job/123',
        resume_artifact_id=artifact_id, profile=profile)
    assert plan.unresolved_questions == []
    assert [f.answer for f in plan.prepared_fields] == ['Official Careers Site']

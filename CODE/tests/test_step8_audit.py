"""Cross-phase audit regressions: current evidence, page ownership, durable replay."""
from pathlib import Path

import pytest

from src.agents.application_browser import ApplicationBrowserAgent, FilledField, FixtureAnswerProvider, ResolverAnswerProvider
from src.agents.answer_resolver import AnswerResolver
from src.db.workflow_store import WorkflowStore
from src.workflow.application_preparation import _HumanAnswerProvider
from src.workflow.application_questions import ApplicationQuestionService
from src.workflow.browser_bridge import BrowserBridge, BrowserToolError
from src.workflow.browser_models import PageState
from test_application_browser_agent import FakeTransport
from test_step8_phase8b import _field, _page, _seed_human_question
from test_step8_phase8c import _profile, _radio, HideTransport, WORKDAY_URL


def _chain(store, profile=None):
    service = ApplicationQuestionService(store)
    return _HumanAnswerProvider(ResolverAnswerProvider(AnswerResolver(profile or _profile(), store=store), question_service=service,
                                workflow_id='wf', plan_id='prep'), store, 'wf')


@pytest.mark.parametrize('changed', ['url', 'heading'])
def test_reopen_does_not_reuse_matching_fields_from_another_anchor(tmp_path, changed):
    store = WorkflowStore(tmp_path / 'state.sqlite')
    provider = _chain(store)
    field = _field('f1', 'How many years of Python experience?', required=True)
    first = ApplicationBrowserAgent(BrowserBridge(FakeTransport([])), provider)
    first._refresh_page_context(PageState(url=WORKDAY_URL, headings=['Application Questions']), [field])
    context = first._page_context
    _seed_human_question(store, qid='saved', workflow_id='wf', question=field.label, value='7', page_context=context)
    second = ApplicationBrowserAgent(BrowserBridge(FakeTransport([])), _chain(store))
    second._refresh_page_context(PageState(
        url=WORKDAY_URL + '/other' if changed == 'url' else WORKDAY_URL,
        headings=['Voluntary Disclosures'] if changed == 'heading' else ['Application Questions']), [field])
    assert second._page_context != context


@pytest.mark.parametrize('control,value,checked', [('checkbox', 'Yes', False), ('radio', 'Yes', False),
                                                 ('checkbox', 'No', True), ('toggle', 'Yes', False)])
def test_review_checks_current_choice_state(control, value, checked):
    field = _field('choice', 'Explicit decision', control, required=True, checked=checked,
                   options=[{'label': 'Yes', 'value': 'yes'}, {'label': 'No', 'value': 'no'}])
    agent = ApplicationBrowserAgent(BrowserBridge(FakeTransport([
        _page('review', [field], headings=['Review Your Application'], buttons=['Submit Application'])
    ])), FixtureAnswerProvider({}), include_disclosures=True)
    ok, reason, proven = agent._verify_final_review({'prior': FilledField('choice', field.label, control, value)})
    assert not ok, reason
    assert not proven


def test_review_does_not_equate_different_text_with_the_same_digits():
    field = _field('f1', 'Approval reference', required=True, value='REJECTED-123')
    agent = ApplicationBrowserAgent(BrowserBridge(FakeTransport([
        _page('review', [field], headings=['Review Your Application'], buttons=['Submit Application'])
    ])), FixtureAnswerProvider({}), include_disclosures=True)
    assert not agent._verify_final_review({'prior': FilledField('f1', field.label, field.control, 'APPROVED-123')})[0]


def test_validation_read_failure_cannot_prove_review():
    class BrokenValidation(FakeTransport):
        def call(self, tool, params):
            if tool == 'validation_errors':
                raise BrowserToolError('timeout', 'validation observation unavailable')
            return super().call(tool, params)
    agent = ApplicationBrowserAgent(BrowserBridge(BrokenValidation([
        _page('review', [], headings=['Review Your Application'], buttons=['Submit Application'])
    ])), FixtureAnswerProvider({}), include_disclosures=True)
    assert not agent._verify_final_review({})[0]


def test_parent_first_hide_reobserves_before_actuating_a_child(tmp_path):
    parent = _radio('f_parent', 'Will you now or in the future require sponsorship?', ['Yes', 'No'])
    child = _field('f_child', 'What type of sponsorship will you require?', required=True)
    transport = HideTransport([
        _page('d', [parent, child], headings=['Voluntary Disclosures']),
        _page('review', [], headings=['Review Your Application'], buttons=['Submit Application'])])
    result = ApplicationBrowserAgent(BrowserBridge(transport),
        _chain(WorkflowStore(tmp_path / 'state.sqlite'), _profile(future_sponsorship='No', sponsorship_type='H-1B')),
        include_disclosures=True).prepare(WORKDAY_URL)
    assert result.status != 'FAILED', result.reason
    assert not [params for tool, params in transport.calls if tool == 'answer_field' and params.get('field_id') == 'f_child']


def test_reusable_profile_fact_is_not_demoted_merely_for_repeating_on_a_new_page(tmp_path):
    store = WorkflowStore(tmp_path / 'state.sqlite')
    from test_qualified_experience_reuse import save_answer
    from test_w18_save_reusable import _workflow
    profile=_profile(years_python='7')
    save_answer(store,'source-approved','How many years of professional Python experience?','7',profile_id=profile.profile_id)
    _workflow(store,'wf')
    ApplicationQuestionService(store).record_profile_scope('wf',profile.profile_id)
    provider = _chain(store, profile)
    provider.base_provider.resolver.country_code='US'
    provider.base_provider.resolver.workflow_id='wf'
    field = _field('f1', 'How many years of professional Python experience?', required=True)
    provider.set_page_context('pagea')
    assert provider(field, None) == '7'
    provider.set_page_context('pageb')
    assert provider(field, None) == '7'


def test_confirmed_name_mapping_does_not_authorize_signing(tmp_path):
    from src.agents.answer_resolver import save_question_mapping
    store = WorkflowStore(tmp_path / 'state.sqlite')
    text = 'Electronic signature: First name'
    save_question_mapping(store, text, 'first_name', user_confirmed=True)
    from src.agents.application_browser import NeedsInputForField
    with pytest.raises(NeedsInputForField, match='explicit decision'):
        _chain(store)(_field('signature', text, required=True), None)


def test_saved_ordinary_name_cannot_answer_a_signature_section(tmp_path):
    from src.agents.application_browser import NeedsInputForField
    store = WorkflowStore(tmp_path / 'state.sqlite')
    ApplicationQuestionService(store)
    _seed_human_question(store, qid='ordinary', workflow_id='wf', question='First name', value='Alex')
    provider = _chain(store)
    with pytest.raises(NeedsInputForField):
        provider(_field('signature', 'First name', section='Electronic Signature', required=True), None)


def test_workflow_bound_signature_decision_can_replay(tmp_path):
    from src.agents.answer_resolver import _question_text
    store = WorkflowStore(tmp_path / 'state.sqlite')
    ApplicationQuestionService(store)
    field = _field('signature', 'First name', section='Electronic Signature', required=True)
    _seed_human_question(store, qid='signing', workflow_id='wf', question=_question_text(field),
                         value='Alex', page_context='signing-page')
    provider = _chain(store)
    provider.set_page_context('signing-page')
    assert provider(field, None) == 'Alex'


def test_answers_survive_actual_fresh_python_processes(tmp_path):
    import json
    import subprocess
    import sys
    script = r'''
import json, sys
from types import SimpleNamespace
from pathlib import Path
from src.db.workflow_store import WorkflowStore
from src.agents.application_browser import ApplicationBrowserAgent, ResolverAnswerProvider, _field_key
from src.agents.answer_resolver import AnswerResolver, QuestionResolution, ResolutionStatus
from src.workflow.application_preparation import _HumanAnswerProvider
from src.workflow.application_questions import ApplicationQuestionService
from src.workflow.browser_models import BrowserField, PageState
from src.workflow.domain import CandidateProfile
store = WorkflowStore(Path(sys.argv[1]))
service = ApplicationQuestionService(store)
provider = _HumanAnswerProvider(ResolverAnswerProvider(AnswerResolver(CandidateProfile(profile_id='synthetic')),
    question_service=service, workflow_id='wf', plan_id='prep'), store, 'wf')
parent = BrowserField(field_id='parent', label='Parent question', control='textbox')
child = BrowserField(field_id='child', label='Conditional detail', control='textbox')
state = PageState(url='https://example.test/apply', headings=['Application Questions'])
history = 'Workday Work Experience: Synthetic Co — Analyst [job-1] — End date (MM/YYYY), or Current if ongoing'
agent = ApplicationBrowserAgent(SimpleNamespace(), provider)
if sys.argv[2] == 'seed':
    agent._refresh_page_context(state, [parent])
    service.record_revealed_fields('wf', agent._page_anchor, {_field_key(child)})
    for field, answer, context in [(parent, 'Yes', agent._page_context), (child, 'Approved detail', agent._page_context),
            (BrowserField(field_id='history', label=history, control='textbox'), '12/2018', '')]:
        qid = service.record_resolution(workflow_id='wf', plan_id='prep', field=field, context=context,
            resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT, question_text=field.label))
        service.resolve_question(qid, answer)
    print(json.dumps({'context': agent._page_context}))
else:
    agent._refresh_page_context(state, [parent, child])
    print(json.dumps({'context': agent._page_context, 'child': provider(child, state), 'history': provider.history_answer(history)}))
'''
    root = Path(__file__).resolve().parents[1]
    def run(mode):
        result = subprocess.run([sys.executable, '-c', script, str(tmp_path / 'state.sqlite'), mode],
                                cwd=root, capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)
    first, reopened = run('seed'), run('replay')
    assert first['context'] == reopened['context']
    assert reopened['child'] == 'Approved detail'
    assert reopened['history'] == '12/2018'


def test_history_completion_rechecks_previously_written_card_fields():
    from test_workday_history import approved, FakeHistoryBridge
    from src.workflow.workday_history import WorkdayHistoryFiller, EMPLOYMENT, EDUCATION
    class ClearingPortal(FakeHistoryBridge):
        def workday_history_act(self, action):
            result = super().workday_history_act(action)
            if action.get('field') == 'summary':
                self.cards[EMPLOYMENT][0]['values']['title'] = ''
            return result
    bridge = ClearingPortal(present={EMPLOYMENT: True, EDUCATION: False})
    job = approved(record_id='job-1', employer='Synthetic Co', title='Analyst',
                   start_date='03/2015', end_date='12/2018', summary='Approved description')
    result = WorkdayHistoryFiller(bridge, employment=[job]).run()
    assert result.status == 'needs_input', bridge.cards[EMPLOYMENT]


def test_indistinguishable_new_page_with_empty_requirements_stops_honestly():
    field = _field('f1', 'Repeated question', required=True)
    transport = FakeTransport([
        _page('first', [field]), _page('second', [field]),
        _page('review', [], headings=['Review Your Application'], buttons=['Submit Application'])])
    result = ApplicationBrowserAgent(BrowserBridge(transport), FixtureAnswerProvider({'Repeated question': 'Approved'}),
                                     include_disclosures=True).prepare('http://fake/')
    assert result.status == 'NEEDS_INPUT', result.reason
    assert 'identity' in result.reason.lower()
    assert not result.review_verified


@pytest.mark.parametrize('required,portal_value,omit,human_conflict', [
    (False, '', True, False), (True, '', True, False),
    (False, 'Physics', True, False), (False, '', False, False),
    (False, '', True, True),
])
def test_history_optional_omission_retires_only_its_observed_obsolete_mismatch(
        tmp_path, required, portal_value, omit, human_conflict):
    from src.agents.answer_resolver import QuestionResolution, ResolutionStatus
    from src.workflow.browser_models import BrowserField
    from src.workflow.workday_history import WorkdayHistoryFiller, EDUCATION, EMPLOYMENT
    from test_workday_history import approved, card, FakeHistoryBridge
    store = WorkflowStore(tmp_path / 'history.sqlite')
    service = ApplicationQuestionService(store)
    question = 'Workday Education: Synthetic University [edu-1] — Field of Study'
    old = service.record_resolution(workflow_id='wf', plan_id='prep',
        field=BrowserField(field_id='old', label=question, control='combobox', required=True),
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT, question_text=question,
            required=True, options=['Physics'], mismatch=True, expected_answer='Engineering'))
    unrelated = []
    for wf, text in [('other-workflow', question), ('wf', question.replace('[edu-1]', '[edu-2]'))]:
        unrelated.append(service.record_resolution(workflow_id=wf, plan_id='prep',
            field=BrowserField(field_id='unrelated', label=text, control='combobox', required=True),
            resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT, question_text=text,
                required=True, options=['Physics'], mismatch=True, expected_answer='Engineering')))
    if human_conflict:
        service.resolve_question(old, 'Physics', workflow_id='wf')
        with store.transaction() as conn:
            conn.execute("UPDATE application_questions SET status='needs_input' WHERE question_id=?", (old,))
    if omit:
        current = service.record_resolution(workflow_id='wf', plan_id='prep',
            field=BrowserField(field_id='current', name='operator_optional_omission', label=question, control='textbox'),
            resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT, question_text=question, required=False))
        service.resolve_question(current, '', workflow_id='wf')
    item = card('education-7', EDUCATION, institution='Synthetic University',
                degree='Master of Science', field=portal_value)
    item['required']['field'] = required
    bridge = FakeHistoryBridge(education=[item], present={EMPLOYMENT: False, EDUCATION: True})
    WorkdayHistoryFiller(bridge, answers=_chain(store),
        education=[approved(record_id='edu-1', institution='Synthetic University', degree='Master of Science')],
        sleep=lambda _: None).run()
    assert (service.get_question(old)['status'] == 'superseded') is (
        not required and not portal_value and omit and not human_conflict)
    assert bridge.acts == []
    assert all(service.get_question(qid)['status'] == 'needs_input' for qid in unrelated)


@pytest.mark.parametrize('names,complete,receipt,expected_status,uploads', [
    (['approved.pdf'], True, True, 'READY_FOR_FINAL_REVIEW', 0),
    (['approved.pdf', 'approved.pdf'], True, True, 'NEEDS_INPUT', 0),
    (['other.pdf'], True, True, 'NEEDS_INPUT', 0),
    (['approved.pdf'], False, True, 'NEEDS_INPUT', 0),
    (['approved.pdf'], True, False, 'NEEDS_INPUT', 0),
    ([], True, False, 'READY_FOR_FINAL_REVIEW', 1),
])
def test_reopened_owned_resume_inventory_never_reuploads_or_ignores_conflicts(
        tmp_path, names, complete, receipt, expected_status, uploads):
    from types import SimpleNamespace
    store = WorkflowStore(tmp_path / 'uploads.sqlite')
    if receipt:
        store.record_workflow_events('wf', [{'event_type': 'RESUME_ATTACHMENT_VERIFIED',
            'digest': 'sha256:approved', 'filename': 'approved.pdf'}])
    class OwnedUpload(FakeTransport):
        def call(self, tool, params):
            if tool == 'file_control':
                return {'kind': 'resume', 'pdf_compatible': True,
                    'attachments': {'supported': True, 'complete': complete,
                                    'items': [{'filename': n, 'successful': True} for n in names]}}
            if tool == 'workday_attachments_snapshot':
                return {'supported': True, 'widgets': [{'kind': 'resume', 'complete': complete,
                    'items': [{'filename': n, 'successful': True} for n in names]}]}
            if tool == 'workday_history_snapshot':
                return {'supported': True, 'sections': {}}
            if tool == 'upload':
                # The real Node boundary hashes the bytes it actually attached
                # and echoes them back as attached_digest. This fixture models
                # a successful verified attach: the echoed digest matches the
                # approved digest it was asked to attach.
                result = super().call(tool, params)
                if params.get('approved_digest'):
                    result['attached_digest'] = params['approved_digest']
                return result
            result = super().call(tool, params)
            if tool == 'page_state':
                result['url'] = WORKDAY_URL
            return result
    transport = OwnedUpload([
        _page('experience', [_field('resume', 'Resume/CV', 'file_upload', required=True)],
              headings=['My Experience'], buttons=['Delete', 'Continue']),
        _page('review', [], headings=['Review Your Application'], buttons=['Submit application'])])
    provider = FixtureAnswerProvider({'Resume/CV': 'C:/approved.pdf'})
    provider.resume_path = 'C:/approved.pdf'
    provider.resume_digest = 'sha256:approved'
    provider.workflow_id = 'wf'
    provider.question_service = SimpleNamespace(store=store)
    result = ApplicationBrowserAgent(BrowserBridge(transport), provider, collect_mode=True).prepare(WORKDAY_URL)
    assert result.status == expected_status, result.reason
    assert len([c for c in transport.calls if c[0] == 'upload']) == uploads
    assert transport.submit_attempts == 0


@pytest.mark.parametrize('kind', ['resume', 'other'])
def test_duplicate_saved_resumes_block_even_after_the_picker_disappears(tmp_path, kind):
    from types import SimpleNamespace
    store = WorkflowStore(tmp_path / 'uploads.sqlite')
    store.record_workflow_events('wf', [{'event_type': 'RESUME_ATTACHMENT_VERIFIED',
        'digest': 'sha256:approved', 'filename': 'approved.pdf'}])
    class FullWidget(FakeTransport):
        def call(self, tool, params):
            if tool == 'workday_history_snapshot':
                return {'supported': True, 'sections': {}}
            if tool == 'workday_attachments_snapshot':
                return {'supported': True, 'widgets': [{'kind': kind, 'complete': True,
                    'items': [{'filename': 'approved.pdf', 'successful': True}] * 5}]}
            result = super().call(tool, params)
            if tool == 'page_state':
                result['url'] = WORKDAY_URL
            return result
    transport = FullWidget([_page('experience', [], headings=['My Experience'], buttons=['Continue']),
                           _page('review', [], headings=['Review Your Application'], buttons=['Submit application'])])
    provider = FixtureAnswerProvider({})
    provider.resume_path = 'C:/approved.pdf'
    provider.resume_digest = 'sha256:approved'
    provider.workflow_id = 'wf'
    provider.question_service = SimpleNamespace(store=store)
    result = ApplicationBrowserAgent(BrowserBridge(transport), provider, collect_mode=True).prepare(WORKDAY_URL)
    assert result.status == 'NEEDS_INPUT', result.reason
    assert 'attachments' in result.reason.lower()
    assert transport.index == 0
    assert not [c for c in transport.calls if c[0] == 'upload']

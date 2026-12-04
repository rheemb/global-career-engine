"""Maintained synthetic controls for the Workday live-findings follow-up."""
from types import SimpleNamespace

import pytest

from src.agents.answer_resolver import AnswerResolver, ResolutionStatus
from src.db.workflow_store import WorkflowStore
from src.workflow import passport_owner_facts, passport_sections
from src.workflow.browser_models import BrowserField, OptionItem, PageState
from src.workflow.domain import CandidateProfile

WORKDAY_URL = 'https://synthetic.wd1.myworkdayjobs.com/en-US/Synthetic/job/Test_JR123/apply'
GENERIC = 'Do you require any immigration filing or visa sponsorship?'
POST_OPT = 'Will you now or in the future require visa sponsorship, including after OPT or STEM OPT?'
SYNTHETIC_ADDRESS = {
    'address_line_1': '123 Test Street',
    'city': 'Raleigh',
    'state': 'NC',
    'postal_code': '27601',
    'country': 'United States',
}


@pytest.mark.parametrize('country, question, expected', [
    ('US', GENERIC, 'No'),
    ('US', POST_OPT, 'Yes'),
    ('US', 'Do you require immigration sponsorship, including STEM OPT?', 'Yes'),
    ('', POST_OPT, None),
    ('DE', POST_OPT, None),
    ('US', 'Can you work without visa sponsorship after OPT?', None),
    ('US', 'Do you currently require visa sponsorship, excluding OPT?', None),
])
def test_workday_sponsorship_keeps_opt_separate(country, question, expected):
    profile = CandidateProfile(allow_operator_defaults=False, approved_application_answers={
        'future_sponsorship': 'No', 'post_opt_sponsorship': 'Yes',
    })
    field = BrowserField(field_id='visa', label=question, control='select', required=True,
                         options=[OptionItem(label=value, value=value) for value in ('Yes', 'No')])
    resolved = AnswerResolver(profile, country_code=country).resolve_field(field, PageState(url=WORKDAY_URL))
    if expected is None:
        assert resolved.status is not ResolutionStatus.RESOLVED
    else:
        assert resolved.status is ResolutionStatus.RESOLVED
        assert resolved.answer == expected


def test_workday_profile_projects_scoped_source_answers(tmp_path):
    source = {'reusable_answers': {'answers': [
        {'canonical_key': 'how_heard', 'country_code': 'US', 'answer': 'LinkedIn'}
    ]}}
    questionnaire = {
        'answers': {
            'requires_visa_or_immigration_sponsorship': {
                'value': 'No (general)',
                'opt_stem_opt_exception': {'value': 'Yes', 'question_pattern': POST_OPT},
            },
            'non_compete_or_non_solicitation': {'value': 'No'},
        },
        'how_did_you_hear_source_fallback': {
            'preferred': 'LinkedIn — exact',
            'fallback_1': 'Use the last top-level category',
            'fallback_2': 'Use any available option inside it',
        },
    }
    facts = passport_owner_facts.workday_owner_facts(
        source, address=SYNTHETIC_ADDRESS, questionnaire=questionnaire, country='US')
    store = WorkflowStore(tmp_path / 'workday-profile.sqlite')
    principal = 'sso:synthetic'
    profile = passport_owner_facts.create_owner_profile(store, principal=principal, operation_key='workday')
    version = 1
    for section in ('eligibility', 'reusable_answers'):
        pending = passport_owner_facts.propose_owner_section(
            store, principal=principal, profile_id=profile.profile_id, section=section,
            facts=facts, expected_version=version, source_label='synthetic owner evidence',
            future_reuse_approved=True, workday_answers=True)
        result = passport_owner_facts.confirm_owner_section(
            store, principal=principal, decision_id=pending['decision_id'],
            decision_hash=pending['decision_hash'], typed_token=pending['typed_token'], facts=facts)
        version = result['version']
        assert result['automatic_answer_reuse_enabled'] is False
    workflow = SimpleNamespace(selected_profile_id=profile.profile_id, workflow_id='synthetic',
                               destination_country_code='US', candidate_profile_version=version)
    assert passport_sections.profile_for_workflow(store, workflow).approved_application_answers == {}
    answers = passport_sections.profile_for_workflow(
        store, workflow, workday_target_url=WORKDAY_URL).approved_application_answers
    assert answers == {
        'future_sponsorship': 'No', 'post_opt_sponsorship': 'Yes', 'how_heard': 'LinkedIn',
        'workday_source_fallback': 'LinkedIn', 'workday_owner_target': WORKDAY_URL,
        'non_compete_obligations': 'No',
        'address': SYNTHETIC_ADDRESS['address_line_1'], 'city': SYNTHETIC_ADDRESS['city'],
        'postal_code': SYNTHETIC_ADDRESS['postal_code'], 'country': SYNTHETIC_ADDRESS['country'],
        'state': SYNTHETIC_ADDRESS['state'],
    }
    workflow.candidate_profile_version -= 1
    assert passport_sections.profile_for_workflow(
        store, workflow, workday_target_url=WORKDAY_URL).approved_application_answers == {}

    workflow.candidate_profile_version = version
    scoped = passport_sections.profile_for_workflow(store, workflow, workday_target_url=WORKDAY_URL)
    resolver = AnswerResolver(scoped, country_code='US')
    for label, expected in {
        'Address Line 1': SYNTHETIC_ADDRESS['address_line_1'], 'City': SYNTHETIC_ADDRESS['city'],
        'Postal Code': SYNTHETIC_ADDRESS['postal_code'], 'State': 'North Carolina',
    }.items():
        options = [OptionItem(label='North Carolina', value='North Carolina')] if label == 'State' else []
        field = BrowserField(field_id=label.lower(), label=label, required=True,
                             control='select' if options else 'textbox', options=options)
        result = resolver.resolve_field(field, PageState(url=WORKDAY_URL))
        assert result.answer == expected
    non_compete = BrowserField(field_id='contract', control='select', required=True, label=
        'Are you currently subject to any non-compete or non-solicitation restrictions?')
    assert resolver.resolve_field(non_compete, PageState(url=WORKDAY_URL)).answer == 'No'
    wider = non_compete.model_copy(update={'label': 'Are you currently bound by a confidentiality agreement?'})
    assert resolver.resolve_field(wider, PageState(url=WORKDAY_URL)).status is not ResolutionStatus.RESOLVED

    street = BrowserField(field_id='street', label='Address Line 1', control='textbox', required=True)
    for wrong_url in ('https://example.invalid/apply', WORKDAY_URL.removesuffix('/apply'),
                      WORKDAY_URL.replace('JR123', 'JR124')):
        assert resolver.resolve_field(street, PageState(url=wrong_url)).answer is None
    foreign = street.model_copy(update={'frame': 'foreign'})
    assert resolver.resolve_field(foreign, PageState(url=WORKDAY_URL)).answer is None
    assert resolver.resolve('Address Line 1').answer is None


def test_generic_passport_proposal_cannot_claim_workday_import_provenance():
    with pytest.raises(ValueError, match='server-owned'):
        passport_sections.propose(
            None, principal='sso:synthetic', profile_id='synthetic', section='reusable_answers',
            expected_version=1, values={'answers': []}, source_refs=[],
            scope={'country': 'US', 'purpose': 'application', 'owner_facts': True,
                   'workday_answers': True, 'workday_source_fallback': True},
            allowed_uses=['application'], future_reuse_approved=True)


@pytest.mark.parametrize('question, field, answer', [
    ('Terms and Conditions', {'control': 'checkbox', 'checked': False}, True),
    ('Electronic Signature: First name', {'control': 'textbox', 'value': ''}, 'Synthetic'),
])
def test_current_workflow_terms_and_signature_reset_replay(tmp_path, question, field, answer):
    from src.agents.application_browser import ApplicationBrowserAgent, BrowserPreparation, FilledField, _signature
    from test_step8_audit import _chain
    from test_step8_phase8b import _seed_human_question

    store = WorkflowStore(tmp_path / 'restart.sqlite')
    browser_field = BrowserField(field_id='reset', label=question, required=True, **field)
    provider = _chain(store)
    _seed_human_question(store, qid='reset', workflow_id='wf', question=question,
                         value=answer, control=field['control'], page_context='disclosure')
    provider.set_page_context('disclosure')

    class RestartedBrowser:
        def __init__(self):
            self.control = browser_field
            self.writes = []

        def list_fields(self):
            return [self.control]

        def answer_field(self, field_id, value):
            assert field_id == self.control.field_id
            self.writes.append(value)
            update = {'checked': bool(value)} if field['control'] == 'checkbox' else {'value': value}
            self.control = self.control.model_copy(update=update)
            return {'value_set': value}

    state = PageState(url=WORKDAY_URL, active_headings=['Voluntary Disclosures'])
    bridge = RestartedBrowser()
    agent = ApplicationBrowserAgent(bridge, provider, current_url=WORKDAY_URL, include_disclosures=True)
    agent._page_context = 'disclosure'
    key = agent._scoped_sig(_signature(browser_field))
    old_fills = {key: FilledField(browser_field.field_id, question, field['control'], answer)}
    preparation = BrowserPreparation(status='FAILED')
    assert agent._fill_round(bridge.list_fields(), state, old_fills, {key: 1}, preparation)
    assert bridge.writes == [answer]
    assert not preparation.needs
    assert not agent._fill_round(bridge.list_fields(), state, old_fills, {}, preparation)
    assert bridge.writes == [answer]


@pytest.mark.parametrize('ambiguous', [False, True])
def test_reopened_workday_employment_keeps_six_approved_roles(ambiguous):
    from test_workday_history import FakeHistoryBridge, approved, card
    from src.workflow.workday_history import EMPLOYMENT, WorkdayHistoryFiller

    class RestartedHistory(FakeHistoryBridge):
        def workday_history_act(self, action):
            if action['op'] != 'remove_duplicate':
                return super().workday_history_act(action)
            self.acts.append(dict(action))
            assert self._card(action['key'])['values'] == self._card(action['retained_key'])['values']
            self.cards[EMPLOYMENT] = [row for row in self.cards[EMPLOYMENT] if row['key'] != action['key']]
            for index, row in enumerate(self.cards[EMPLOYMENT]):
                row['key'] = f'workExperience-{index + 40}'
            return {'committed': True}

    roles, inventory = [], []
    for index in range(6):
        details = dict(employer=f'Synthetic Company {index}', title=f'Engineer {index}',
                       summary=f'Synthetic role summary {index}', location='Testville')
        roles.append(approved(record_id=f'role-{index}', start_date='01/2020', end_date='02/2021', **details))
        for copy in range(3):
            row = card(f'workExperience-{index * 3 + copy}', EMPLOYMENT, start_month='1', start_year='2020',
                       end_month='2', end_year='2021', **details)
            row['dom_owner'] = f'owner-{index}-{copy}'
            inventory.append(row)
    if ambiguous:
        inventory[-1]['values']['summary'] = 'Conflicting role summary'
    bridge = RestartedHistory(employment=inventory)
    outcome = WorkdayHistoryFiller(bridge, employment=roles, repair_saved_employment=True,
                                  retouch_saved_employment=True, sleep=lambda _: None).run()
    if ambiguous:
        assert outcome.status == 'needs_input'
        assert bridge.acts == []
        return
    assert outcome.status == 'complete', outcome.needs
    assert len(bridge.cards[EMPLOYMENT]) == 6
    assert len(bridge.ops('remove_duplicate')) == 12
    assert sorted(row['values']['summary'] for row in bridge.cards[EMPLOYMENT]) == [
        role['summary'] for role in roles]
    touched = {act['key'] for act in bridge.acts if act.get('retouch')}
    assert touched == {row['key'] for row in bridge.cards[EMPLOYMENT]}


def test_workday_consent_prefix_cannot_authorize_added_arbitration(tmp_path):
    from src.agents.application_browser import NeedsInputForField
    from test_step8_audit import _chain
    from test_step8_phase8b import _seed_human_question

    store = WorkflowStore(tmp_path / 'consent-scope.sqlite')
    provider = _chain(store)
    _seed_human_question(store, qid='terms', workflow_id='wf',
                         question='I accept the terms and conditions', value=True,
                         control='checkbox', page_context='disclosure')
    provider.set_page_context('disclosure')
    changed = BrowserField(field_id='terms', label='I accept the terms and conditions and agree to arbitration',
                           control='checkbox', required=True)
    with pytest.raises(NeedsInputForField, match='explicit decision'):
        provider(changed, PageState(url=WORKDAY_URL))


@pytest.mark.parametrize('same_posting, enabled', [
    (True, True),
    (False, False),
])
def test_saved_workday_history_repair_runs_only_for_guarded_target(monkeypatch, same_posting, enabled):
    from src.agents.application_browser import ApplicationBrowserAgent, FixtureAnswerProvider
    from src.workflow import workday_history
    from src.workflow.browser_bridge import BrowserBridge
    from test_application_browser_agent import FakeTransport

    target = 'https://tihinsurance.wd1.myworkdayjobs.com/en-US/CRC_Careers/job/Test_JR123/apply'
    observed = target if same_posting else target.replace('JR123', 'JR124')
    checks = []

    class ObservedHistory(FakeTransport):
        def call(self, tool, params):
            result = super().call(tool, params)
            if tool == 'page_state':
                result['url'] = observed
                result['active_headings'] = ['My Experience']
            return result

    class CaptureFiller:
        def __init__(self, bridge, **options):
            checks.append(options['repair_saved_employment'])

        def run(self):
            return workday_history.HistoryOutcome('needs_input')

    transport = ObservedHistory([
        {'fp': 'experience', 'headings': ['My Experience'], 'buttons': ['Continue'], 'fields': []},
    ])
    monkeypatch.setattr(workday_history, 'WorkdayHistoryFiller', CaptureFiller)
    agent = ApplicationBrowserAgent(BrowserBridge(transport=transport), FixtureAnswerProvider({}),
                                    application_guard=lambda bridge, state: '')
    result = agent.prepare(target)
    assert checks == [enabled]
    assert not result.submitted


@pytest.mark.parametrize('hide_after_reset', [False, True])
def test_reset_budget_exhaustion_blocks_silent_continue(tmp_path, hide_after_reset):
    from src.agents.application_browser import ApplicationBrowserAgent, STATUS_NEEDS_INPUT
    from src.workflow.browser_bridge import BrowserBridge
    from test_application_browser_agent import FakeTransport, _field
    from test_step8_audit import _chain
    from test_step8_phase8b import _seed_human_question

    store = WorkflowStore(tmp_path / 'approval-reset.sqlite')
    provider = _chain(store)
    _seed_human_question(store, qid='terms', workflow_id='wf', question='Terms and Conditions',
                         value=True, control='checkbox')
    if hide_after_reset:
        _seed_human_question(store, qid='detail', workflow_id='wf', question='Synthetic Detail',
                             value='Approved Detail')

    class SilentReset(FakeTransport):
        def call(self, tool, params):
            result = super().call(tool, params)
            if tool == 'page_state':
                result['url'] = WORKDAY_URL
                result['active_headings'] = self._page()['headings']
            if tool == 'answer_field' and params['field_id'] == 'terms':
                self._page()['fields'][0]['checked'] = False
                if hide_after_reset:
                    self._page()['fields'].append(_field('detail', 'Synthetic Detail', 'textbox', required=True))
            if tool == 'answer_field' and params['field_id'] == 'detail':
                self._page()['fields'] = [field for field in self._page()['fields'] if field['field_id'] != 'terms']
            return result

    transport = SilentReset([
        {'fp': 'terms', 'headings': ['Voluntary Disclosures'], 'buttons': ['Continue'],
         'fields': [_field('terms', 'Terms and Conditions', 'checkbox', required=True)]},
        {'fp': 'review', 'headings': ['Review'], 'buttons': ['Submit application'], 'fields': []},
    ])
    result = ApplicationBrowserAgent(BrowserBridge(transport=transport), provider,
                                     include_disclosures=True, max_field_attempts=1).prepare(WORKDAY_URL)
    assert result.status == STATUS_NEEDS_INPUT
    assert any(need.required and 'approval reset' in need.reason for need in result.needs)
    assert not any(tool == 'continue' for tool, _ in transport.calls)
    if hide_after_reset:
        assert any(tool == 'answer_field' and params['field_id'] == 'detail'
                   for tool, params in transport.calls)
        assert not any(field['field_id'] == 'terms' for field in transport._page()['fields'])
    assert not result.submitted

@pytest.mark.parametrize('complete', [True, False])
def test_crc_final_review_requires_independent_saved_role_readback(complete):
    from src.agents.application_browser import ApplicationBrowserAgent, FixtureAnswerProvider

    target = 'https://tihinsurance.wd1.myworkdayjobs.com/en-US/CRC_Careers/job/Test_JR123/apply'
    expected = {'one': {'employer': 'Synthetic Company', 'title': 'Synthetic Role',
                        'start_date': {'month': 1, 'year': 2020}}}

    class SavedReview:
        def page_state(self):
            return PageState(url=target, active_headings=['Review', 'My Experience'],
                             buttons=['Submit Application'])

        def list_fields(self):
            return []

        def validation_errors(self):
            return []

        def workday_review_employment(self):
            roles = [{'employer': 'Synthetic Company', 'title': 'Synthetic Role', 'start': '01/2020'}]
            return {'complete': True, 'roles': roles if complete else []}

    provider = FixtureAnswerProvider({})
    provider.employment = [{}]
    agent = ApplicationBrowserAgent(SavedReview(), provider, current_url=target, include_disclosures=True)
    agent._saved_employment_expected = expected
    verified, reason, _ = agent._verify_final_review({})
    assert verified is complete, reason


@pytest.mark.parametrize('key', ['non_compete_obligations', 'post_opt_sponsorship', 'address'])
@pytest.mark.parametrize('source', ['mapping', 'classifier'])
def test_imported_owner_values_require_deterministic_field_meaning(tmp_path, key, source):
    from src.agents.answer_resolver import save_question_mapping

    field = BrowserField(field_id='unrelated', label='Choose an unrelated option',
                         control='textbox', required=True)
    store = WorkflowStore(tmp_path / 'meaning.sqlite')
    profile = CandidateProfile(approved_application_answers={
        'workday_owner_target': WORKDAY_URL, key: 'Synthetic Value',
    })

    class UnscopedClassifier:
        def classify(self, question_text, *, allowed_keys):
            return key, 0.99

    if source == 'mapping':
        save_question_mapping(store, field.label, key, user_confirmed=True)
    resolver = AnswerResolver(profile, store=store, country_code='US',
                              classifier=UnscopedClassifier() if source == 'classifier' else None)
    result = resolver.resolve_field(field, PageState(url=WORKDAY_URL))
    assert result.status is not ResolutionStatus.RESOLVED
    assert result.answer is None

"""Live-observed split dates, current-workflow corrections and standing facts."""
import pytest

from src.agents.answer_resolver import AnswerResolver, ResolutionStatus, canonical_key_for_question
from src.agents.application_browser import ApplicationBrowserAgent, ResolverAnswerProvider
from src.db.workflow_store import WorkflowStore
from src.workflow.application_preparation import _HumanAnswerProvider
from src.workflow.application_questions import ApplicationQuestionService
from src.workflow.browser_bridge import BrowserBridge
from test_application_browser_agent import FakeTransport
from test_step8_phase8b import _field, _page, _seed_human_question
from test_step8_phase8c import _profile


def chain(store):
    service = ApplicationQuestionService(store)
    return _HumanAnswerProvider(ResolverAnswerProvider(AnswerResolver(_profile(), store=store),
                                question_service=service, workflow_id='wf', plan_id='prep'), store, 'wf')


@pytest.mark.parametrize('label,expected', [('Email',True),('Phone',False),('SMS',False)])
def test_explicit_checkbox_group_selection_formats_each_owned_choice(tmp_path,label,expected):
    store=WorkflowStore(tmp_path/'state.sqlite')
    provider=chain(store)
    question='How would you like us to communicate updates? (select all that apply)*'
    _seed_human_question(store,qid='channels',workflow_id='wf',question=question,
                         value=['Email'],control='checkbox')
    field=_field(label,label,'checkbox',group_label=question,
                 options=[{'label':x,'value':x} for x in ['Email','Phone','SMS']],options_complete=True,multiple=True)
    assert provider(field,None)==expected


@pytest.mark.parametrize('component,expected', [('Month', '10'), ('Day', '27'), ('Year', '2026')])
def test_approved_iso_date_routes_to_its_observed_component(tmp_path, component, expected):
    store = WorkflowStore(tmp_path / 'state.sqlite')
    provider = chain(store)
    question = 'When is your earliest availability to start this new position?'
    _seed_human_question(store, qid='date', workflow_id='wf', question=question, value='2026-10-27')
    assert provider(_field('date', component, group_label=question), None) == expected


def test_explicit_workflow_correction_overrides_a_prefilled_dropdown(tmp_path):
    store = WorkflowStore(tmp_path / 'state.sqlite')
    provider = chain(store)
    question = 'Are you legally authorized to work in the United States?'
    _seed_human_question(store, qid='auth', workflow_id='wf', question=question, value='Yes', control='combobox')
    field = _field('auth', 'No Required', 'combobox', group_label=question, value='No', required=True,
                   options=[{'label': x, 'value': x} for x in ['Yes', 'No']])
    transport = FakeTransport([_page('questions', [field]),
        _page('review', [], headings=['Review Your Application'], buttons=['Submit Application'])])
    ApplicationBrowserAgent(BrowserBridge(transport), provider, include_disclosures=True).prepare('http://fake/')
    assert transport.values.get('auth') == 'Yes'


def test_multiple_date_questions_do_not_share_month_bookkeeping(tmp_path):
    store = WorkflowStore(tmp_path / 'state.sqlite')
    provider = chain(store)
    for qid, question, value in [('start', 'Earliest available date', '2026-10-27'),
                                 ('end', 'Latest available date', '2026-11-30')]:
        _seed_human_question(store, qid=qid, workflow_id='wf', question=question, value=value)
    transport = FakeTransport([_page('questions', [
        _field('start', 'Month', group_label='Earliest available date'),
        _field('end', 'Month', group_label='Latest available date')]),
        _page('review', [], headings=['Review Your Application'], buttons=['Submit Application'])])
    ApplicationBrowserAgent(BrowserBridge(transport), provider, include_disclosures=True).prepare('http://fake/')
    assert transport.values == {'start': '10', 'end': '11'}


@pytest.mark.parametrize('question,key', [
    ('Are you subject to a non-compete agreement?', 'restrictive_agreements'),
    ('Do you have any obligations under a confidentiality agreement?', 'restrictive_agreements'),
    ('Are you or any immediate family members government officials?', 'government_connections'),
    ('Are any of your immediate family members employees of a government agency?', 'government_connections'),
    ('Are you legally authorized to work in the country where this job is located?', 'current_work_authorization'),
])
def test_consequential_meaning_precedes_incidental_address_words(question, key):
    assert canonical_key_for_question(question)[0] == key


@pytest.mark.parametrize('question', [
    'Are you not bound by a non-compete agreement?',
    'When does your non-compete agreement expire?',
    'Are you not legally authorized to work in the United States?',
    'Describe your experience working with government officials.',
    'Have you worked with government officials?',
    'Are you willing to work as a government official?',
    'Are your cousins government officials?',
    'Have you reviewed a non-compete agreement?',
])
def test_standing_answers_do_not_answer_negated_or_detail_questions(question):
    field = _field('q', question, 'combobox', options=[{'label': x, 'value': x} for x in ['Yes', 'No']])
    resolver = AnswerResolver(_profile(restrictive_agreements='No', government_connections='No', current_work_authorization='Yes'))
    assert resolver.resolve_field(field).status != ResolutionStatus.RESOLVED


def test_explicit_standing_legal_facts_reuse_by_meaning_and_authorization_stays_us_scoped(tmp_path):
    from src.agents.answer_vault import VaultAnswer, save_vault_answers
    store = WorkflowStore(tmp_path / 'state.sqlite')
    save_vault_answers(store, [
        VaultAnswer(canonical_key='current_work_authorization', answer='Yes', country_code='US', source='user_response'),
        VaultAnswer(canonical_key='restrictive_agreements', answer='No', source='user_response'),
        VaultAnswer(canonical_key='government_connections', answer='No', source='user_response')])
    questions = ['Are you subject to a non-compete agreement?']
    for country in ['US', 'DE']:
        resolver = AnswerResolver(_profile(), store=store, country_code=country)
        for text in questions:
            field = _field('q', text, 'combobox', options=[{'label': x, 'value': x} for x in ['Yes', 'No']])
            assert resolver.resolve_field(field).answer == 'No'
        government = _field('gov', 'Are you or your immediate family members government officials?', 'combobox',
                            options=[{'label': x, 'value': x} for x in ['Yes', 'No']])
        assert resolver.resolve_field(government).status != ResolutionStatus.RESOLVED
        auth = _field('auth', 'Are you legally authorized to work in the country where this job is located?', 'combobox',
                       options=[{'label': x, 'value': x} for x in ['Yes', 'No']])
        resolution = resolver.resolve_field(auth)
        if country == 'US':
            assert resolution.answer == 'Yes'
        else:
            assert resolution.status != ResolutionStatus.RESOLVED


@pytest.mark.parametrize('committed,remaining', [('Yes', 0), ('No', 1)])
def test_stale_dropdown_need_retires_only_after_owned_current_readback(committed, remaining):
    from src.agents.application_browser import AnswerNeed, BrowserPreparation, FixtureAnswerProvider
    from src.workflow.browser_models import PageState
    question = 'Approved decision'
    field = _field('q', 'Select One', 'combobox', group_label=question, name='decision',
                   options=[{'label': x, 'value': x} for x in ['Yes', 'No']], required=True)
    class Portal(FakeTransport):
        def call(self, tool, params):
            result = super().call(tool, params)
            if tool == 'answer_field':
                self.pages[0]['fields'][0]['value'] = committed
            return result
    portal = Portal([_page('q', [field])])
    agent = ApplicationBrowserAgent(BrowserBridge(portal), FixtureAnswerProvider({question: 'Yes'}))
    preparation = BrowserPreparation(status='FAILED', needs=[AnswerNeed(question, 'q', 'combobox', 'incomplete options')])
    agent._fill_round([field], PageState(url='http://fake/'), {}, {}, preparation)
    assert len(preparation.needs) == remaining


def test_late_history_sections_are_reobserved_before_advancing():
    from src.agents.application_browser import FixtureAnswerProvider
    from test_step8_phase8c import WORKDAY_URL
    class Portal(FakeTransport):
        def __init__(self, pages):
            super().__init__(pages)
            self.observations = 0
        def call(self, tool, params):
            if tool == 'workday_history_snapshot':
                self.observations += 1
                present = self.observations > 1
                return {'supported': True, 'sections': {
                    'employment': {'present': present, 'cards': [], 'add_available': present},
                    'education': {'present': False, 'cards': [], 'add_available': False}}}
            result = super().call(tool, params)
            if tool == 'page_state':
                result['url'] = WORKDAY_URL
            return result
    portal = Portal([_page('experience', [], headings=['My Experience']),
                     _page('review', [], headings=['Review Your Application'], buttons=['Submit Application'])])
    provider = FixtureAnswerProvider({})
    provider.employment = [{'record_id': 'synthetic', 'employer': 'Synthetic Co', 'title': 'Analyst', 'start_date': '01/2020'}]
    result = ApplicationBrowserAgent(BrowserBridge(portal), provider, include_disclosures=True).prepare(WORKDAY_URL)
    assert result.status == 'NEEDS_INPUT', result.reason
    assert any('record to approve' in n.label for n in result.needs)


def test_history_completion_on_one_page_does_not_skip_a_later_education_page():
    from src.agents.application_browser import FixtureAnswerProvider
    from test_step8_phase8c import WORKDAY_URL
    class Portal(FakeTransport):
        def call(self, tool, params):
            if tool == 'workday_history_snapshot':
                return {'supported': True, 'sections': {
                    'employment': {'present': self.index == 0, 'cards': []},
                    'education': {'present': self.index == 1, 'cards': []}}}
            result = super().call(tool, params)
            if tool == 'page_state':
                result['url'] = WORKDAY_URL
            return result
    portal = Portal([_page('work', [], headings=['My Experience']),
                     _page('education', [], headings=['Education']),
                     _page('review', [], headings=['Review Your Application'], buttons=['Submit Application'])])
    result = ApplicationBrowserAgent(BrowserBridge(portal), FixtureAnswerProvider({}), include_disclosures=True).prepare(WORKDAY_URL)
    assert result.status == 'NEEDS_INPUT', result.reason
    assert any('School or University' in n.label for n in result.needs)


@pytest.mark.parametrize('required_field,label', [('field', 'Field of Study'), ('gpa', 'GPA')])
def test_required_education_fact_is_actionable_when_missing(required_field, label):
    from test_workday_history import approved, card, FakeHistoryBridge
    from src.workflow.workday_history import WorkdayHistoryFiller, EMPLOYMENT, EDUCATION
    existing = card('education-1', EDUCATION, institution='Synthetic University', degree='Master of Science')
    existing['required'][required_field] = True
    bridge = FakeHistoryBridge(education=[existing], present={EMPLOYMENT: False, EDUCATION: True})
    outcome = WorkdayHistoryFiller(bridge, education=[approved(record_id='edu-1', institution='Synthetic University', degree='MS')]).run()
    assert outcome.status == 'needs_input'
    assert any(label in n.label for n in outcome.needs)


def test_manual_record_specific_education_field_answer_is_used():
    from test_workday_history import approved, card, FakeHistoryBridge, FakeAnswers
    from src.workflow.workday_history import WorkdayHistoryFiller, EMPLOYMENT, EDUCATION
    bridge = FakeHistoryBridge(education=[card('education-1', EDUCATION, institution='Synthetic University', degree='Master of Science')],
                               present={EMPLOYMENT: False, EDUCATION: True})
    question = 'Workday Education: Synthetic University [edu-1] — Field of Study'
    WorkdayHistoryFiller(bridge, education=[approved(record_id='edu-1', institution='Synthetic University', degree='MS')],
                         answers=FakeAnswers(replies={question: 'Mechanical Engineering'})).run()
    assert bridge.cards[EDUCATION][0]['values']['field'] == 'Mechanical Engineering'


def test_manual_degree_fact_uses_only_an_established_unique_alias():
    from test_workday_history import approved, card, FakeHistoryBridge, FakeAnswers
    from src.workflow.workday_history import WorkdayHistoryFiller, EMPLOYMENT, EDUCATION
    bridge = FakeHistoryBridge(education=[card('education-1', EDUCATION, institution='Synthetic University')],
                               present={EMPLOYMENT: False, EDUCATION: True})
    question = 'Workday Education: Synthetic University [edu-1] — Degree'
    WorkdayHistoryFiller(bridge, education=[approved(record_id='edu-1', institution='Synthetic University')],
                         answers=FakeAnswers(replies={question: 'MS'})).run()
    assert bridge.cards[EDUCATION][0]['values']['degree'] == 'Master of Science'


@pytest.mark.parametrize('prefilled', [False, True])
def test_probe_value_mutation_stops_before_other_fills_or_save(prefilled):
    from types import SimpleNamespace
    from src.agents.application_browser import BrowserPreparation, FixtureAnswerProvider
    from src.workflow.browser_bridge import BrowserToolError
    from src.workflow.browser_models import PageState
    from test_step8_phase8c import WORKDAY_URL
    country = _field('country', 'Country United States of America Required' if prefilled else 'Country Select One Required',
                      'combobox', name='country', value='United States of America' if prefilled else None,
                      required=True)
    class Portal(FakeTransport):
        def call(self, tool, params):
            if tool == 'field_options':
                raise BrowserToolError('observation_changed_value', 'selection changed during option observation')
            return super().call(tool, params)
    portal = Portal([_page('information', [country, _field('name', 'First name')], headings=['My Information'])])
    provider = FixtureAnswerProvider({'First name': 'Alex', country.label: 'United States of America'})
    provider.workflow_id = 'wf'
    provider.question_service = SimpleNamespace(has_open_option_mismatch=lambda *a, **k: True)
    provider.resolver = AnswerResolver(_profile())
    agent = ApplicationBrowserAgent(BrowserBridge(portal), provider, current_url=WORKDAY_URL)
    with pytest.raises(BrowserToolError) as raised:
        agent._fill_round([country, _field('name', 'First name')], PageState(url=WORKDAY_URL), {}, {}, BrowserPreparation(status='FAILED'))
    assert raised.value.code == 'observation_changed_value'
    assert portal.values == {}


@pytest.mark.parametrize('explicit_choice,expected_status', [(None, 'NEEDS_INPUT'), ('Uruguay', 'READY_FOR_FINAL_REVIEW')])
def test_existing_personal_country_requires_approved_or_explicit_value(tmp_path, explicit_choice, expected_status):
    from test_step8_phase8c import WORKDAY_URL
    store = WorkflowStore(tmp_path / 'state.sqlite')
    service = ApplicationQuestionService(store)
    provider = _HumanAnswerProvider(ResolverAnswerProvider(AnswerResolver(_profile(country='United States of America')),
        question_service=service, workflow_id='wf', plan_id='prep'), store, 'wf')
    if explicit_choice:
        _seed_human_question(store, qid='explicit-country', workflow_id='wf', question='Country Uruguay Required',
                             value=explicit_choice, control='combobox')
    class Portal(FakeTransport):
        def call(self, tool, params):
            result = super().call(tool, params)
            if tool == 'page_state': result['url'] = WORKDAY_URL
            return result
    portal = Portal([_page('information', [_field('country', 'Country Uruguay Required', 'combobox',
        name='country', required=True, value='Uruguay')], headings=['My Information']),
        _page('review', [], headings=['Review Your Application'], buttons=['Submit Application'])])
    result = ApplicationBrowserAgent(BrowserBridge(portal), provider, include_disclosures=True).prepare(WORKDAY_URL)
    assert result.status == expected_status, result.reason
    if not explicit_choice:
        assert 'country' in result.reason.lower()
        assert portal.index == 0


@pytest.mark.parametrize('foreign_country,expected', [('NL', None), ('US', 'Approved US street')])
def test_unmapped_saved_address_respects_the_source_country(tmp_path, foreign_country, expected):
    from src.workflow.domain import TargetCountry
    from test_application_flow import workflow
    store = WorkflowStore(tmp_path / 'state.sqlite')
    store.ensure_case(workflow().model_copy(update={'workflow_id': 'wf', 'application_case_id': 'case-wf',
        'thread_id': 'wf', 'destination_country_code': 'US'}))
    store.ensure_case(workflow().model_copy(update={'workflow_id': 'foreign', 'application_case_id': 'case-foreign',
        'thread_id': 'foreign',
        'target_country': TargetCountry.EU if foreign_country == 'NL' else TargetCountry.US,
        'destination_country_code': foreign_country}))
    provider = chain(store)
    _seed_human_question(store, qid='foreign-address', workflow_id='foreign', question='Address Line 1*',
                         value='Foreign street' if foreign_country == 'NL' else 'Approved US street')
    with store.transaction() as conn:
        conn.execute("UPDATE human_application_answers SET save_for_future=1 WHERE question_id='foreign-address'")
    field = _field('address', 'Address Line 1*', required=True)
    if expected is None:
        from src.agents.application_browser import NeedsInputForField
        with pytest.raises(NeedsInputForField): provider(field, None)
    else:
        assert provider(field, None) == expected
def test_owned_history_controls_trigger_reconciliation_before_lagging_step_heading():
    from src.agents.application_browser import FixtureAnswerProvider
    from test_step8_phase8c import WORKDAY_URL
    from test_workday_history import card,EMPLOYMENT
    class Portal(FakeTransport):
        def call(self,tool,params):
            if tool=='workday_history_snapshot':
                return {'supported':True,'sections':{'employment':{'present':True,'cards':[card('workExperience-1',EMPLOYMENT)]},
                                                   'education':{'present':False,'cards':[]}}}
            result=super().call(tool,params)
            if tool=='page_state': result['url']=WORKDAY_URL
            return result
    target=_field('history-title','Job Title*',required=True,name='jobTitle',history_section='employment',history_key='workExperience-1')
    portal=Portal([_page('transition',[target],headings=['My Information'])])
    outcome=ApplicationBrowserAgent(BrowserBridge(portal),FixtureAnswerProvider({})).prepare(WORKDAY_URL)
    assert outcome.status=='NEEDS_INPUT'
    assert 'work history needs input' in outcome.reason
    assert not any(n.reason=='no canonical mapping' for n in outcome.needs)


def test_duplicate_background_email_label_does_not_hide_the_active_dialog_route():
    from src.agents.application_browser import FixtureAnswerProvider,BrowserPreparation
    from src.agents.ats_flow import WorkdayPage
    from src.workflow.browser_models import PageState
    class Chooser:
        def __init__(self): self.clicks=[]
        def click(self,**kw): self.clicks.append(kw);return {'clicked':'Sign in with email'}
        def wait_for_change(self,*a,**kw): return {'changed':True}
    bridge=Chooser()
    agent=ApplicationBrowserAgent(bridge,FixtureAnswerProvider({}))
    state=PageState(headings=['Sign In'],active_headings=['Sign In'],
                    buttons=['Sign in with email','Sign In','Sign in with email'])
    assert agent._workday_handle_wall(WorkdayPage.SIGN_IN,state,[],BrowserPreparation(status='FAILED'))
    assert len(bridge.clicks)==1 and bridge.clicks[0]['label']=='Sign in with email'

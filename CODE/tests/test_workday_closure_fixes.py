"""Reproductions for the saved Phase 4 blockers; synthetic data only."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.agents.application_browser import ApplicationBrowserAgent, FixtureAnswerProvider
from src.db.workflow_store import WorkflowStore
from src.workflow.application_preparation import ApplicationPreparationService, _HumanAnswerProvider
from src.workflow.browser_bridge import BrowserToolError
from src.workflow.browser_models import BrowserField, PageState
from src.workflow.application_questions import ApplicationQuestionService
from test_step8_phase8b import _seed_human_question

LEIDOS='https://leidos.wd5.myworkdayjobs.com/External/job/Chantilly-VA/AI-Data-Scientist_R-00194914'
CANONICAL='https://leidos.wd5.myworkdayjobs.com/en-US/External/job/Chantilly%2C-VA/AI-Data-Scientist_R-00194914'
QUESTION='When is the earliest date you would be able to start with us?'


@pytest.mark.parametrize('suffix',['','/apply','/apply/applyManually','/apply/applicationQuestions'])
def test_imported_posting_accepts_same_canonical_locale_and_comma_alias(tmp_path,suffix):
    service=ApplicationPreparationService(WorkflowStore(tmp_path/'state.sqlite'),bridge_factory=lambda _:None)
    bridge=SimpleNamespace(workday_applications_snapshot=lambda *a,**k:{'authenticated':True,'ready':True,'complete':True,'rows':[]})
    assert service._application_guard('wf',LEIDOS)(bridge,PageState(url=CANONICAL+suffix))==''


@pytest.mark.parametrize('url',[
    CANONICAL.replace('R-00194914','R-00194915')+'/apply',
    CANONICAL.replace('AI-Data-Scientist','Other-Role')+'/apply',
    CANONICAL.replace('/External/','/Internal/')+'/apply',
    CANONICAL.replace('Chantilly%2C-VA','Another-City')+'/apply',
    CANONICAL.replace('leidos.wd5','foreign.wd5')+'/apply',
    CANONICAL.replace('https:','http:')+'/apply',
    CANONICAL+'/apply/../other',
])
def test_posting_alias_does_not_clear_another_job_site_origin_or_location(tmp_path,url):
    service=ApplicationPreparationService(WorkflowStore(tmp_path/'state.sqlite'),bridge_factory=lambda _:None)
    bridge=SimpleNamespace(workday_applications_snapshot=lambda *a,**k:{'authenticated':True,'ready':True,'complete':True,'rows':[]})
    assert service._application_guard('wf',LEIDOS)(bridge,PageState(url=url))


def test_signin_click_does_not_abandon_native_submit_for_a_hidden_social_option():
    class Bridge:
        def __init__(self): self.clicked=[]
        def click(self,**kw):
            self.clicked.append(kw)
            if kw.get('label','').startswith('Sign in with'):
                raise BrowserToolError('control_not_found','hidden social choice')
            return {'clicked':'Sign In'}
        def wait_for_change(self,*a,**kw): return {'changed':False}
    bridge=Bridge()
    agent=ApplicationBrowserAgent(bridge,FixtureAnswerProvider({}))
    fields=[BrowserField(field_id='submit',label='Sign In',control='button',input_type='submit',form_scoped=True)]
    state=PageState(buttons=['Sign in with Google','Sign In'])
    assert agent._workday_click(state,fields,state.buttons,'sign in')=='Sign In'
    assert bridge.clicked==[{'field_id':'submit','allow_entry_apply':True}]


class SavedDateBridge:
    def __init__(self,value='01/01/2026',found=True): self.value=value; self.found=found
    def page_state(self):
        return PageState(url=CANONICAL+'/apply',headings=['Review Your Application'],
                         active_headings=['Review Your Application'],buttons=['Submit'])
    def list_fields(self): return []
    def validation_errors(self): return []
    def review_values(self,questions):
        return {'supported':True,'values':[{'question_id':'date','found':self.found,'value':self.value}]}


@pytest.mark.parametrize('actual,found,expected',[
    ('01/01/2026',True,False),('11/01/2026',True,True),('',False,False),
])
def test_readonly_review_must_verify_approved_calendar_value_even_with_zero_fields(actual,found,expected):
    class Answers(FixtureAnswerProvider):
        def review_date_expectations(self):
            return [{'question_id':'date','question':QUESTION,'value':'2026-11-01','date_order':'MDY','section':''}]
    agent=ApplicationBrowserAgent(SavedDateBridge(actual,found),Answers({}),current_url=CANONICAL,include_disclosures=True)
    ok,reason,_=agent._verify_final_review({})
    assert ok is expected,reason


def test_approved_date_expectation_is_durable_and_never_invented_from_current_value(tmp_path):
    store=WorkflowStore(tmp_path/'state.sqlite')
    ApplicationQuestionService(store)
    _seed_human_question(store,qid='date',workflow_id='wf',question=QUESTION,value='2026-11-01')
    provider=_HumanAnswerProvider(FixtureAnswerProvider({}),store,'wf')
    expected=provider.review_date_expectations()
    assert len(expected)==1 and expected[0]['value']=='2026-11-01'
    observed=BrowserField(field_id='month',label='Month',group_label=QUESTION,control='textbox',value='01',
                          date_component='month',date_group='start-',date_order='MDY')
    assert provider.approved_date_for(observed,None)=='2026-11-01'


def test_date_layout_survives_new_provider_but_cannot_cross_workflows(tmp_path):
    store=WorkflowStore(tmp_path/'state.sqlite')
    ApplicationQuestionService(store)
    _seed_human_question(store,qid='date',workflow_id='wf',question=QUESTION,value='2026-11-01')
    provider=_HumanAnswerProvider(FixtureAnswerProvider({}),store,'wf')
    fields=[BrowserField(field_id=part,label=part.title(),control='textbox',group_label=QUESTION,
                        date_component=part,date_group='start-',date_order='MDY') for part in ['month','day','year']]
    provider.prepare_page(fields,None)
    fresh=_HumanAnswerProvider(FixtureAnswerProvider({}),WorkflowStore(tmp_path/'state.sqlite'),'wf')
    assert fresh.review_date_expectations()[0]['date_order']=='MDY'
    other=_HumanAnswerProvider(FixtureAnswerProvider({}),store,'other')
    assert other.review_date_expectations()==[]


@pytest.mark.parametrize('value,order,expected',[
    ('11/01/2026','MDY','2026-11-01'),('11/01/2026','DMY','2026-01-11'),
    ('11/01/2026','',None),('02/30/2026','MDY',None),('01/01/2026','','2026-01-01'),
])
def test_calendar_readback_never_guesses_an_ambiguous_layout(value,order,expected):
    from src.workflow.calendar_answers import calendar_value
    assert calendar_value(value,order)==expected


def test_stale_signin_overlay_can_verify_success_without_resubmitting_credentials():
    class Answers(FixtureAnswerProvider):
        portal_credentials={'email':'operator@example.test','password':'synthetic'}
    bridge=Mock()
    bridge.wait_for_change.return_value={'changed':False}
    bridge.workday_applications_snapshot.return_value={'authenticated':True,'complete':False,'ready':True,'rows':[]}
    agent=ApplicationBrowserAgent(bridge,Answers({}),current_url=CANONICAL,account_only=True)
    agent._workday_auth_submitted='sign_in'
    agent._workday_auth_outcome_waited=True
    from src.agents.application_browser import BrowserPreparation
    preparation=BrowserPreparation(status='FAILED')
    state=PageState(url=CANONICAL,headings=['Sign In'],buttons=['Sign In'],fingerprint='stale-overlay')
    fields=[BrowserField(field_id='email',label='Email',control='textbox'),BrowserField(field_id='password',label='Password',control='textbox',input_type='password')]
    assert agent._workday_route(state,fields,preparation) is False
    assert preparation.blocker=='ACCOUNT_READY',preparation.reason
    bridge.click.assert_not_called()
    bridge.answer_field.assert_not_called()


def test_native_signin_submit_is_scoped_to_the_active_dialog_before_native_preference():
    bridge=Mock();bridge.wait_for_change.return_value={'changed':False}
    agent=ApplicationBrowserAgent(bridge,FixtureAnswerProvider({}))
    fields=[BrowserField(field_id=id,label='Sign In',control='button',form_scoped=True,
                        active_dialog=dialog,input_type=type) for id,dialog,type in [
                        ('background-toggle',False,None),('background-submit',False,'submit'),
                        ('dialog-toggle',True,None),('dialog-submit',True,'submit')]]
    assert agent._workday_click(PageState(buttons=['Sign In']),fields,['Sign In'],'sign in')=='Sign In'
    bridge.click.assert_called_once_with(field_id='dialog-submit',allow_entry_apply=True)


def test_email_method_selection_grants_one_bounded_progress_transition():
    from src.agents.ats_flow import WorkdayPage
    from src.agents.application_browser import BrowserPreparation
    bridge=Mock();bridge.wait_for_change.return_value={'changed':False}
    agent=ApplicationBrowserAgent(bridge,FixtureAnswerProvider({}))
    agent._workday_visits['sign_in']=2
    state=PageState(headings=['Sign In'],buttons=['Sign in with email'])
    assert agent._workday_handle_wall(WorkdayPage.SIGN_IN,state,[],BrowserPreparation(status='FAILED'))
    assert agent._workday_visits['sign_in']==0


def test_independently_verified_existing_account_never_becomes_a_registration_candidate(tmp_path):
    from src.workflow.account_attempts import AttemptLog
    from src.workflow.account_access import registration_knowledge,decide_route,Route
    log=AttemptLog(tmp_path/'attempts.jsonl')
    log.record('acme.wd5.myworkdayjobs.com::External','account_verified')
    assert log.status('acme.wd5.myworkdayjobs.com::en-US')=='confirmed'
    knowledge=registration_knowledge(authorized=True,log_state=log.status('acme.wd5.myworkdayjobs.com::en-US'))
    assert decide_route(knowledge,'create_account') is Route.SELECT_SIGN_IN
    assert decide_route(knowledge,'account_not_found') is Route.STOP_OPERATOR_CORRECTION


def test_unactuated_signin_is_not_reported_as_a_credential_submission():
    from test_workday_flow import _JourneyTransport,_JourneyProvider,_agent,WORKDAY_URL
    class NoSubmit(_JourneyTransport):
        def call(self,tool,params):
            if tool=='click' and self.state=='signin':
                raise BrowserToolError('stale_field','native submit changed')
            return super().call(tool,params)
    result=_agent(NoSubmit(),_JourneyProvider(),account_only=True).prepare(WORKDAY_URL)
    assert not any(e['event']=='sign_in_submitted' for e in result.events)
    assert not result.submitted


def test_uncertain_creation_click_keeps_the_durable_creation_guard_closed(tmp_path):
    from test_workday_flow import _JourneyTransport,_JourneyProvider,_agent,_fields,WORKDAY_TENANT,WORKDAY_URL
    from src.agents.ats_flow import WorkdayPage
    from src.agents.application_browser import BrowserPreparation
    from src.workflow.account_attempts import AttemptLog
    class Uncertain(_JourneyTransport):
        def call(self,tool,params):
            if tool=='click': raise BrowserToolError('click_not_actuated_or_uncertain','click outcome unknown')
            return super().call(tool,params)
    transport=Uncertain();transport.state='create'
    log=AttemptLog(tmp_path/'attempts.jsonl')
    agent=_agent(transport,_JourneyProvider(),attempt_log=log,attempt_tenant=WORKDAY_TENANT)
    agent._workday_account_creation_authorized=True;agent._workday_retry_existing_account=True
    fields=[f for f in _fields('create') if f.field_id!='terms']
    prep=BrowserPreparation(status='FAILED')
    agent._workday_handle_wall(WorkdayPage.CREATE_ACCOUNT,PageState(url=WORKDAY_URL,headings=['Create Account'],buttons=['Create Account']),fields,prep)
    assert log.status(WORKDAY_TENANT)=='uncertain'
    assert log.may_create(WORKDAY_TENANT)[0] is False


def test_calendar_year_initialization_cannot_erase_the_approved_month(tmp_path):
    from test_application_browser_agent import FakeTransport
    from test_step8_phase8b import _page
    from src.workflow.browser_bridge import BrowserBridge
    store=WorkflowStore(tmp_path/'state.sqlite');ApplicationQuestionService(store)
    _seed_human_question(store,qid='date',workflow_id='wf',question=QUESTION,value='2026-11-01')
    provider=_HumanAnswerProvider(FixtureAnswerProvider({}),store,'wf')
    fields=[BrowserField(field_id=part,label=part.title(),control='textbox',group_label=QUESTION,
                        date_component=part,date_group='start-',date_order='MDY') for part in ['month','day','year']]
    class Calendar(FakeTransport):
        def call(self,tool,params):
            result=super().call(tool,params)
            if tool=='answer_field' and params.get('field_id')=='year':
                self.values['month']='01'
                next(f for f in self.pages[0]['fields'] if f['field_id']=='month')['value']='01'
            return result
    transport=Calendar([_page('questions',fields),_page('review',[],headings=['Review Your Application'],buttons=['Submit Application'])])
    ApplicationBrowserAgent(BrowserBridge(transport),provider,include_disclosures=True).prepare('http://fake/')
    assert transport.values['month']=='11'
    assert transport.values['day']=='01' and transport.values['year']=='2026'
    assert transport.submit_attempts==0


def test_identical_review_wording_cannot_certify_conflicting_page_dates():
    class Answers(FixtureAnswerProvider):
        def review_date_expectations(self):
            return [{'question_id':'first','question':QUESTION,'value':'2026-11-01','date_order':'MDY','page_context':'one'},
                    {'question_id':'second','question':QUESTION,'value':'2026-01-11','date_order':'DMY','page_context':'two'}]
    class Bridge(SavedDateBridge):
        def review_values(self,questions):
            return {'supported':True,'values':[{'question_id':q['question_id'],'found':True,'value':'11/01/2026'} for q in questions]}
    agent=ApplicationBrowserAgent(Bridge(),Answers({}),current_url=CANONICAL,include_disclosures=True)
    assert agent._verify_final_review({})[0] is False


@pytest.mark.parametrize('page,expected',[('1 of 2',True),('2 of 2',False)])
def test_conditional_journal_does_not_disable_owned_page_replay(tmp_path,page,expected):
    from src.agents.answer_resolver import QuestionResolution,ResolutionStatus
    from src.workflow.application_questions import page_anchor_key
    from src.agents.application_browser import _identity_key
    store=WorkflowStore(tmp_path/'state.sqlite');service=ApplicationQuestionService(store)
    old='0123456789abcdef:1of2'
    fields=[BrowserField(field_id=str(i),label='A distinct approved question number '+str(i),control='textarea') for i in range(3)]
    old_anchor=page_anchor_key(CANONICAL+'/apply','1of2','application questions 1 of 2')
    service.record_page_anchor('wf',old,old_anchor)
    for f in fields:
        service.record_resolution(workflow_id='wf',plan_id='plan',field=f,context=old,
            resolution=QuestionResolution(status=ResolutionStatus.RESOLVED,question_text=f.label,answer='approved',source='user_response'))
    state=PageState(url=CANONICAL+'/apply',headings=['Application Questions '+page])
    anchor=page_anchor_key(state.url,page.replace(' ',''),'application questions '+page)
    service.record_revealed_fields('wf',anchor,{_identity_key(fields[-1])})
    provider=FixtureAnswerProvider({});provider.workflow_id='wf';provider.question_service=service
    agent=ApplicationBrowserAgent(SavedDateBridge(),provider,current_url=CANONICAL)
    agent._refresh_page_context(state,fields)
    assert (agent._page_context==old) is expected


@pytest.mark.parametrize('selected,remaining',[('No',1),('Yes',2)])
def test_recovered_radio_need_retires_only_after_owned_current_selection(selected,remaining):
    from src.agents.application_browser import BrowserPreparation,AnswerNeed
    fields=[BrowserField(field_id=choice,label=choice,group_label='Prior employment with this employer?',name='prior',control='radio',checked=choice==selected) for choice in ['Yes','No']]
    bridge=Mock();bridge.list_fields.return_value=fields
    agent=ApplicationBrowserAgent(bridge,FixtureAnswerProvider({}))
    prep=BrowserPreparation(status='NEEDS_INPUT',needs=[AnswerNeed('Yes','Yes','radio','earlier failed commit'),AnswerNeed('No','other-question','radio','unrelated')])
    agent._retire_committed_dropdown_need(fields[0],'No',prep)
    assert len(prep.needs)==remaining
    assert any(n.field_id=='other-question' for n in prep.needs)


@pytest.mark.parametrize('same_anchor,expected',[(True,1),(False,0)])
def test_reused_page_retires_only_unanswered_owned_duplicate_observations(tmp_path,same_anchor,expected):
    from src.agents.answer_resolver import QuestionResolution,ResolutionStatus
    store=WorkflowStore(tmp_path/'state.sqlite');service=ApplicationQuestionService(store)
    old='1111111111111111:1of2';target='2222222222222222:1of2'
    field=BrowserField(field_id='salary',label='Approved desired salary for this role?',control='textarea')
    _seed_human_question(store,qid='approved',workflow_id='wf',question=field.label,value='approved',control='textarea')
    with store.transaction() as conn:conn.execute('UPDATE application_questions SET page_context=? WHERE question_id=?',(target,'approved'))
    qid=service.record_resolution(workflow_id='wf',plan_id='p',field=field,context=old,
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=field.label,source='resolver'))
    service.record_page_anchor('wf',target,'owned-anchor');service.record_page_anchor('wf',old,'owned-anchor' if same_anchor else 'other-page')
    assert service.reconcile_reused_page('wf',target,[field])==expected
    assert service.get_question('approved')['status']=='resolved'
    assert service.get_question(qid)['status']==('superseded' if expected else 'needs_input')


@pytest.mark.parametrize('options,expected',[
    (['Social Media','Job Board','Website'],'Social Media'),
    (['Job Board','Social'],'Social'),
    (['Agency','Job Board','Our_Web_Site'],'Job Board'),
    (['LinkedIn','Social Media'],'LinkedIn'),
    (['Website','Other'],None),
    (['LinkedIn Recruiter','LinkedIn Talent Solutions','Social Media'],None),
])
def test_approved_linkedin_fact_formats_only_to_an_offered_truthful_source_category(options,expected):
    from src.agents.answer_resolver import AnswerResolver,ResolutionStatus
    from src.workflow.browser_models import OptionItem
    from test_step8_phase8c import _profile
    profile=_profile().model_copy(update={'approved_application_answers':{'how_heard':'LinkedIn'}})
    field=BrowserField(field_id='source',label='How Did You Hear About Us?',control='textbox',required=True,
                       options=[OptionItem(label=o,value=o) for o in options])
    result=AnswerResolver(profile,country_code='US').resolve_field(field)
    assert result.status==(ResolutionStatus.RESOLVED if expected else ResolutionStatus.NEEDS_INPUT)
    if expected:assert result.answer==expected


def test_method_chooser_with_links_and_no_input_fields_outranks_background_apply():
    from src.agents.ats_flow import classify_workday_page, WorkdayPage
    state=PageState(url=CANONICAL,headings=['Sign In'],active_headings=['Sign In'],
        buttons=['Close','Sign in with Google','Sign in with LinkedIn','Sign in with email','Sign In','Apply'])
    assert classify_workday_page(state,[]) is WorkdayPage.SIGN_IN


def test_account_only_shell_uses_one_header_entry_after_its_render_wait():
    from src.agents.application_browser import BrowserPreparation
    bridge=Mock();bridge.wait_for_change.return_value={'changed':False}
    agent=ApplicationBrowserAgent(bridge,FixtureAnswerProvider({}),current_url=LEIDOS,account_only=True)
    agent._workday_adapter_owns=lambda:True
    state=PageState(url=LEIDOS,buttons=['Sign In','Home'],fingerprint='shell')
    agent._wd_render_waited_fp='shell'
    assert agent._workday_route(state,[],BrowserPreparation(status='FAILED'))
    bridge.click.assert_called_once_with(label='Sign In',allow_entry_apply=True,exact=True)
    assert agent._workday_signin_entry_pending
    assert not agent._workday_route(state,[],BrowserPreparation(status='FAILED'))
    assert bridge.click.call_count==1


@pytest.mark.parametrize('refusal,expected',[('',True),('duplicate submitted',False)])
def test_stable_posting_shell_can_enter_manual_route_only_after_exact_application_guard(refusal,expected):
    from src.agents.application_browser import BrowserPreparation
    bridge=Mock();bridge.navigate.return_value={'url':LEIDOS+'/apply/applyManually'}
    guard=Mock(return_value=refusal)
    agent=ApplicationBrowserAgent(bridge,FixtureAnswerProvider({}),current_url=LEIDOS,application_guard=guard)
    agent._workday_adapter_owns=lambda:True
    agent._wd_render_waited_fp='shell'
    state=PageState(url=LEIDOS,buttons=['Home'],fingerprint='shell')
    assert agent._workday_route(state,[],BrowserPreparation(status='FAILED')) is expected
    guard.assert_called_once()
    assert bridge.navigate.call_count==int(expected)


@pytest.mark.parametrize('change,expected',[
    ('slug',True),('site',False),('host',False),('requisition',False),('unverified',False)])
def test_changed_draft_route_needs_positive_owned_continue_and_exact_requisition_site(change,expected):
    from src.workflow.workday_duplicate import verified_draft_entry_url
    actual=LEIDOS.replace('AI-Data-Scientist','AI-Data-Scientist-Updated')+'/apply'
    proof={'entry_verified':True,'draft_entry_url':actual}
    if change=='site':proof['draft_entry_url']=actual.replace('/External/','/Internal/')
    if change=='host':proof['draft_entry_url']=actual.replace('leidos.wd5','foreign.wd5')
    if change=='requisition':proof['draft_entry_url']=actual.replace('R-00194914','R-00194915')
    if change=='unverified':proof['entry_verified']=False
    assert bool(verified_draft_entry_url(LEIDOS,proof)) is expected


def test_authenticated_preflight_preserves_rotated_session_before_candidate_process(tmp_path,monkeypatch):
    import src.workflow.apply_session as sessions
    store=WorkflowStore(tmp_path/'state.sqlite')
    bridge=SimpleNamespace(open=lambda *a,**k:None,close=lambda:None,
        workday_applications_snapshot=lambda *a,**k:{'authenticated':True,'ready':True,'complete':True,'rows':[]},
        session_info=lambda:{'storage_state':{'cookies':[{'name':'session','value':'synthetic-rotated'}],'origins':[]}})
    saved=[]
    monkeypatch.setattr(sessions,'load_storage_state',lambda _:None)
    monkeypatch.setattr(sessions,'persist_storage_state',lambda url,state:saved.append((url,state)) or True)
    service=ApplicationPreparationService(store,bridge_factory=lambda _:bridge)
    assert service._application_check(None,'wf',LEIDOS).action=='new_application'
    assert saved==[(LEIDOS,{'cookies':[{'name':'session','value':'synthetic-rotated'}],'origins':[]})]


@pytest.mark.parametrize('fact',['LinkedIn','LinkedIn (External Share)'])
def test_normal_fill_round_navigates_source_category_without_recording_it_as_filled(fact):
    from src.agents.answer_resolver import _coerce_to_option
    from src.agents.application_browser import BrowserPreparation
    from src.workflow.browser_models import OptionItem
    field=BrowserField(field_id='source',label='How Did You Hear About Us?',control='textbox',required=True,
        options=[OptionItem(label='Social',value='Social')],options_complete=True)
    class Answers(FixtureAnswerProvider):
        def __call__(self,f,state):return _coerce_to_option(fact,[o.label for o in f.options],'how_heard')
    calls=[]
    def answer(field_id,value):
        calls.append(value)
        return {'source_navigation':True,'options':['LinkedIn (External Share)','Facebook (Share)'],'complete':True} if len(calls)==1 else {'value_set':value}
    bridge=SimpleNamespace(answer_field=answer,list_fields=lambda:[field])
    agent=ApplicationBrowserAgent(bridge,Answers({}),current_url=LEIDOS)
    filled={};result=BrowserPreparation(status='FAILED')
    assert agent._fill_round([field],PageState(url=LEIDOS,headings=['My Information']),filled,{},result)
    assert calls==['Social','LinkedIn (External Share)']
    assert [f.value for f in filled.values()]==['LinkedIn (External Share)']
    assert not result.needs


def test_unresolved_source_submenu_stops_before_its_overlay_covers_other_fields():
    from src.agents.application_browser import BrowserPreparation
    from src.workflow.browser_models import OptionItem
    source=BrowserField(field_id='source',label='How Did You Hear About Us?',control='textbox',required=True,
        options=[OptionItem(label='Social',value='Social')],options_complete=True)
    phone=BrowserField(field_id='phone',label='Phone Number',control='textbox')
    class Answers(FixtureAnswerProvider):
        def __call__(self,f,state):return 'Social' if f.field_id=='source' else '12345'
    calls=[]
    def answer(id,value):
        calls.append(id)
        return {'source_navigation':True,'options':['LinkedIn (External Share)'],'complete':True}
    bridge=SimpleNamespace(answer_field=answer,list_fields=lambda:[source,phone],
        page_state=lambda:PageState(url=LEIDOS,headings=['My Information']))
    agent=ApplicationBrowserAgent(bridge,Answers({}),current_url=LEIDOS)
    result=BrowserPreparation(status='FAILED');filled={}
    agent._fill_round([source,phone],PageState(url=LEIDOS,headings=['My Information']),filled,{},result)
    assert calls==['source']
    assert not filled
    assert len(result.needs)==1 and result.needs[0].field_id=='source'


def test_known_source_backtracks_once_to_another_observed_category_before_asking():
    from src.agents.answer_resolver import _coerce_to_option
    from src.agents.application_browser import BrowserPreparation
    from src.workflow.browser_models import OptionItem
    field=BrowserField(field_id='source',label='How Did You Hear About Us?',control='textbox',required=True,
        options=[OptionItem(label=o,value=o) for o in ['Social Media','Job Board']],options_complete=True)
    class Answers(FixtureAnswerProvider):
        def __call__(self,f,state):return _coerce_to_option('LinkedIn',[o.label for o in f.options],'how_heard')
    calls=[]
    def answer(id,value,**kwargs):
        calls.append((value,kwargs.get('source_reset',False)))
        if value=='Social Media':return {'source_navigation':True,'options':['Facebook','Twitter'],'complete':True}
        if value=='Job Board':return {'source_navigation':True,'options':['LinkedIn','Indeed'],'complete':True}
        return {'value_set':value}
    bridge=SimpleNamespace(answer_field=answer,list_fields=lambda:[field])
    agent=ApplicationBrowserAgent(bridge,Answers({}),current_url=LEIDOS)
    filled={};result=BrowserPreparation(status='FAILED')
    agent._fill_round([field],PageState(url=LEIDOS,headings=['My Information']),filled,{},result)
    assert calls==[('Social Media',False),('Job Board',True),('LinkedIn',False)]
    assert [f.value for f in filled.values()]==['LinkedIn']
    assert not result.needs


def test_brand_heading_without_active_content_waits_before_opening_signin():
    from src.agents.application_browser import BrowserPreparation
    bridge=Mock();bridge.wait_for_change.return_value={'changed':True}
    agent=ApplicationBrowserAgent(bridge,FixtureAnswerProvider({}),current_url=LEIDOS)
    state=PageState(url=LEIDOS,title='Careers',headings=['CAREERS AT EXAMPLE'],active_headings=[],
                    buttons=['Sign In','Home','Search for Jobs'],fingerprint='brand-only')
    fields=[BrowserField(field_id='header',label='',control='button')]
    assert agent._workday_route(state,fields,BrowserPreparation(status='FAILED')) is True
    bridge.wait_for_change.assert_called_once_with('brand-only')
    bridge.click.assert_not_called()
    assert not agent._workday_visits


def test_credential_takeover_finishes_once_and_preserves_the_actual_stop():
    from src.workflow.browser_bridge import BrowserBridge
    class Wall:
        def __init__(self):self.closed=False;self.closes=0;self.reads_after_close=0
        def call(self,tool,params):
            if tool=='open':return {'session_id':'synthetic','url':LEIDOS,'fingerprint':'wall'}
            if tool=='close':self.closed=True;self.closes+=1;return {'closed':True}
            if self.closed:
                self.reads_after_close+=1
                raise BrowserToolError('no_session','no open browser session')
            if tool=='page_state':
                return PageState(url=LEIDOS,title='Sign In',headings=['Sign In'],active_headings=['Sign In'],
                                 buttons=['Sign In'],fingerprint='wall').model_dump()
            if tool=='list_fields':
                return {'fields':[BrowserField(field_id='email',label='Email Address',control='textbox').model_dump(),
                                  BrowserField(field_id='password',label='Password',control='textbox',input_type='password').model_dump()]}
            if tool=='session_info':return {'storage_state':{}}
            raise AssertionError('unexpected action: '+tool)
    transport=Wall()
    result=ApplicationBrowserAgent(BrowserBridge(transport),FixtureAnswerProvider({})).prepare(LEIDOS)
    assert result.status=='BLOCKED',result.reason
    assert result.blocker=='LOGIN_REQUIRED'
    assert 'snapshot failed' not in result.reason and 'no_session' not in result.reason
    assert 'password' in result.reason.lower() or 'answer' in result.reason.lower()
    assert transport.closes==1
    assert transport.reads_after_close==0
    assert not result.submitted

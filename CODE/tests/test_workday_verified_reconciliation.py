"""Fresh approved identity/source evidence retires only obsolete same-page needs."""
import pytest

from src.agents.answer_resolver import QuestionResolution,ResolutionStatus
from src.db.workflow_store import WorkflowStore
from src.workflow.application_questions import ApplicationQuestionService,page_anchor_key
from src.workflow.browser_models import BrowserField,OptionItem


@pytest.mark.parametrize('authorized',[True,False])
def test_disclosure_mount_settles_before_page_bound_consent_lookup(tmp_path,authorized):
    from src.agents.application_browser import ApplicationBrowserAgent,FixtureAnswerProvider
    from src.workflow.application_preparation import _HumanAnswerProvider
    from src.workflow.browser_bridge import BrowserBridge
    from test_application_browser_agent import FakeTransport
    from test_step8_phase8b import _page
    service=ApplicationQuestionService(WorkflowStore(tmp_path/'state.sqlite'))
    old='https://acme.myworkdayjobs.com/External/job/US-CA-Remote/Role_R-123/apply'
    current='https://acme.myworkdayjobs.com/en-US/External/job/US%2C-CA%2C-Remote/Role_R-123/apply'
    terms=BrowserField(field_id='terms',label='I agree to this application Terms and Conditions.',
                       name='applicationTerms',control='checkbox',required=True)
    gender=BrowserField(field_id='gender',label='What is your gender? Select One Required',name='gender',
                        control='combobox',value='Male',options=[OptionItem(label='Male',value='Male')])
    for field in [terms,gender]:
        qid=service.record_resolution(workflow_id='wf',plan_id='prep',field=field,context='1111111111111111',
            resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=field.label,
                ats='workday',page_path=old.split('.com',1)[1]))
        if field is terms:service.resolve_question(qid,True,workflow_id='wf',save_for_future_use=False)
    service.record_page_anchor('wf','1111111111111111',page_anchor_key(old,'','Role'))
    class Mounting(FakeTransport):
        def call(self,tool,params):
            if tool=='wait_for_change' and self.index==0:
                self.pages[0]['fields']=[f.model_dump() for f in [terms,gender]]
            result=super().call(tool,params)
            if tool=='page_state':result.update(url=current,active_headings=result['headings'])
            return result
    transport=Mounting([_page('disclosures',[terms],headings=['Role','Voluntary Disclosures']),
                        _page('review',[],headings=['Review Your Application'],buttons=['Submit application'])])
    provider=_HumanAnswerProvider(FixtureAnswerProvider({gender.label:'Male'}),service.store,'wf')
    result=ApplicationBrowserAgent(BrowserBridge(transport),provider,include_disclosures=authorized).prepare(current)
    if authorized:
        assert result.status=='READY_FOR_FINAL_REVIEW',result.reason
        assert transport.values['terms'] is True
    else:
        assert result.at_boundary
        assert not transport.values
        assert not any(tool=='wait_for_change' for tool,_ in transport.calls)
    assert not result.submitted and transport.submit_attempts==0


@pytest.mark.parametrize('change,expected',[
    ('',True),('same_route_populated_label',True),('other_job',False),('other_site',False),
    ('other_host',False),('other_slug',False),('other_location',False),('other_stage',False),
    ('other_heading',False),('counter',False),('renamed_control',False),('changed_question',False),
    ('missing_route',False),('wrong_anchor',False),('extra_field',False),('dialog',False),
    ('iframe',False),('other_workflow',False),('current_human_correction',False)])
def test_same_owned_page_replays_application_consent_across_canonical_route_and_value_labels(tmp_path,change,expected):
    from src.agents.application_browser import ApplicationBrowserAgent,FixtureAnswerProvider,NeedsInputForField
    from src.workflow.application_preparation import _HumanAnswerProvider
    from src.workflow.browser_models import PageState
    service=ApplicationQuestionService(WorkflowStore(tmp_path/'state.sqlite'))
    old='https://acme.myworkdayjobs.com/External/job/US-CA-Remote/Role_R-123/apply'
    current='https://acme.myworkdayjobs.com/en-US/External/job/US%2C-CA%2C-Remote/Role_R-123/apply'
    if change=='same_route_populated_label':current=old
    for kind,before,after in [('other_job','R-123','R-999'),('other_site','/External/','/Internal/'),
                              ('other_host','acme.myworkdayjobs','foreign.myworkdayjobs'),
                              ('other_slug','/Role_','/Another_'),('other_location','US%2C-CA%2C-Remote','Elsewhere')]:
        if change==kind:current=current.replace(before,after)
    if change=='other_stage':current+='/applicationQuestions'
    old_context='1111111111111111:1of2' if change=='counter' else '1111111111111111'
    old_marker='1of2' if change=='counter' else ''
    owner='other' if change=='other_workflow' else 'wf'
    terms=BrowserField(field_id='old-consent',label='I agree to this application Terms and Conditions.',
                       name='applicationTerms',control='checkbox',required=True,section='Voluntary Disclosures')
    gender=BrowserField(field_id='old-gender',label='What is your gender? Select One Required',
                        name='gender',control='combobox')
    for field in [gender,terms]:
        qid=service.record_resolution(workflow_id=owner,plan_id='prep',field=field,context=old_context,
            resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=field.label,
                sensitive=field.control=='checkbox',ats='workday',page_path='' if change=='missing_route' else old.split('.com',1)[1]))
        if field is terms:service.resolve_question(qid,True,workflow_id=owner,save_for_future_use=False)
    service.record_page_anchor(owner,old_context,page_anchor_key(old,old_marker,'Unobserved' if change=='wrong_anchor' else 'Role'))
    fresh_terms=terms.model_copy(update={'field_id':'fresh-consent','name':'other' if change=='renamed_control' else terms.name,
        'label':'I agree to other application Terms and Conditions.' if change=='changed_question' else terms.label,
        'active_dialog':change=='dialog','frame':'child' if change=='iframe' else 'main'})
    fields=[gender.model_copy(update={'field_id':'fresh-gender','label':'What is your gender? Male Required','value':'Male'}),fresh_terms]
    if change=='extra_field':fields.append(BrowserField(field_id='new',label='Another question',name='extra',control='textbox'))
    heads=['Another Role' if change=='other_heading' else 'Role','Voluntary Disclosures 2 of 2' if change=='counter' else 'Voluntary Disclosures']
    state=PageState(url=current,active_headings=heads)
    service.record_page_anchor('wf','current',page_anchor_key(current,'2of2' if change=='counter' else '',heads[0]))
    pending=service.record_resolution(workflow_id='wf',plan_id='prep',field=fresh_terms,context='current',
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=fresh_terms.label,sensitive=True,
            ats='workday',page_path=current.split('.com',1)[1]))
    if change=='current_human_correction':service.resolve_question(pending,False,workflow_id='wf',save_for_future_use=False)
    provider=_HumanAnswerProvider(FixtureAnswerProvider({}),service.store,'wf')
    agent=ApplicationBrowserAgent(None,provider,current_url=current)
    agent._refresh_page_context(state,fields)
    assert (agent._page_context==old_context) is expected
    if expected:
        assert provider(fresh_terms,state) is True
        assert provider.explicit_answer_for(fresh_terms) is True
        assert service.get_question(pending)['status']=='superseded'
        # Normal replay records the currently observed path on the existing
        # human row. Neighbor rows retain the original anchor's route.
        service.record_resolution(workflow_id='wf',plan_id='prep',field=fresh_terms,context=old_context,
            resolution=QuestionResolution(status=ResolutionStatus.RESOLVED,question_text=fresh_terms.label,
                answer=True,sensitive=True,source='user_response',ats='workday',page_path=current.split('.com',1)[1]))
        fresh_service=ApplicationQuestionService(WorkflowStore(tmp_path/'state.sqlite'))
        reopened=_HumanAnswerProvider(FixtureAnswerProvider({}),fresh_service.store,'wf')
        fresh_agent=ApplicationBrowserAgent(None,reopened,current_url=current)
        fresh_agent._refresh_page_context(state,fields)
        assert fresh_agent._page_context==old_context
        assert reopened.explicit_answer_for(fresh_terms) is True
        # Workday can mount the checkbox before the rest of the page. Its
        # already-selected entry context stays fixed as those fields appear;
        # a later full owned snapshot must still find the original approval.
        late=_HumanAnswerProvider(FixtureAnswerProvider({}),fresh_service.store,'wf')
        late.set_page_context('current')
        late.prepare_page(fields,state)
        assert late.explicit_answer_for(fresh_terms) is True
        assert late(fresh_terms,state) is True
        late.prepare_page(fields,state.model_copy(update={'url':current.replace('R-123','R-999')}))
        assert late.explicit_answer_for(fresh_terms) is None
    else:
        assert service.get_question(pending)['status']==('resolved' if change=='current_human_correction' else 'needs_input')
        provider.set_page_context('current')
        provider.prepare_page(fields,state)
        assert provider.explicit_answer_for(fresh_terms) is (False if change=='current_human_correction' else None)


@pytest.mark.parametrize('change,expected',[('',1),('blank_path_with_observed_neighbor',1),('other_job',0),
    ('other_site',0),('not_error_evidence',0),('other_active_step',0),('missing_route',0),('wrong_name',0),
    ('observed_job_heading',1),('unobserved_heading',0),('information_section',1)])
def test_legacy_error_anchor_requires_same_posting_observed_route_and_owned_information_field(tmp_path,change,expected):
    from src.workflow.browser_models import PageState
    service=ApplicationQuestionService(WorkflowStore(tmp_path/'state.sqlite'))
    old_url='https://acme.myworkdayjobs.com/External/job/Chantilly-VA/Role_R-123/apply/applyManually'
    current_url='https://acme.myworkdayjobs.com/en-US/External/job/Chantilly%2C-VA/Role_R-123/apply'
    if change=='other_job': old_url=old_url.replace('R-123','R-999')
    if change=='other_site': old_url=old_url.replace('/External/','/Other/')
    path=old_url.split('.com',1)[1]
    old=BrowserField(field_id='old',label='State Select One Required',name='countryRegion',control='combobox',
                     section='Other content' if change=='not_error_evidence' else 'My Information' if change=='information_section' else 'Errors Found')
    resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=old.label,canonical_key='state',
        ats='workday',page_path='' if change in {'missing_route','blank_path_with_observed_neighbor'} else path)
    qid=service.record_resolution(workflow_id='wf',plan_id='prep',field=old,context='legacy',resolution=resolution)
    if change=='blank_path_with_observed_neighbor':
        neighbor=old.model_copy(update={'field_id':'neighbor','label':'Country Select One Required','name':'country'})
        service.record_resolution(workflow_id='wf',plan_id='prep',field=neighbor,context='observed-route',
            resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=neighbor.label,
                canonical_key='country',ats='workday',page_path=path))
    old_heading='Role' if change=='observed_job_heading' else 'Unobserved heading' if change=='unobserved_heading' else 'Errors Found'
    service.record_page_anchor('wf','legacy',page_anchor_key(old_url,'',old_heading))
    service.record_page_anchor('wf','current',page_anchor_key(current_url,'','Role'))
    current=old.model_copy(update={'field_id':'fresh','label':'State Arizona Required','section':'My Information',
        'name':'different' if change=='wrong_name' else 'countryRegion','value':'Arizona',
        'options':[OptionItem(label='Arizona',value='Arizona')]})
    state=PageState(url=current_url,active_headings=['Role','Application Questions' if change=='other_active_step' else 'My Information'])
    approved=QuestionResolution(status=ResolutionStatus.RESOLVED,question_text=current.label,canonical_key='state',answer='Arizona',source='vault')
    assert service.reconcile_verified_field('wf',current,approved,context='current',state=state)==expected
    assert service.get_question(qid)['status']==('superseded' if expected else 'needs_input')


@pytest.mark.parametrize('captured_section',['Errors Found','My Information'])
def test_legacy_source_with_empty_category_is_reconciled_only_from_committed_same_posting_evidence(tmp_path,captured_section):
    from src.workflow.browser_models import PageState
    service=ApplicationQuestionService(WorkflowStore(tmp_path/'state.sqlite'))
    legacy='https://acme.myworkdayjobs.com/External/job/Chantilly-VA/Role_R-123/apply/applyManually'
    current='https://acme.myworkdayjobs.com/en-US/External/job/Chantilly%2C-VA/Role_R-123/apply'
    source=BrowserField(field_id='old',label='How Did You Hear About Us?*',control='textbox',section=captured_section)
    qid=service.record_resolution(workflow_id='wf',plan_id='prep',field=source,context='legacy',
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=source.label,mismatch=True))
    route=BrowserField(field_id='state',label='State Select One Required',name='countryRegion',control='combobox')
    service.record_resolution(workflow_id='wf',plan_id='prep',field=route,context='legacy',
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=route.label,
            canonical_key='state',ats='workday',page_path=legacy.split('.com',1)[1]))
    service.record_page_anchor('wf','legacy',page_anchor_key(legacy,'','Errors Found'))
    service.record_page_anchor('wf','current',page_anchor_key(current,'','Role'))
    field=source.model_copy(update={'field_id':'fresh','section':'My Information','value':'LinkedIn (External Share)','prompt_committed':True})
    approved=QuestionResolution(status=ResolutionStatus.RESOLVED,question_text=field.label,
                                 canonical_key='how_heard',answer=field.value,source='vault')
    state=PageState(url=current,active_headings=['Role','My Information'])
    assert service.reconcile_verified_field('wf',field,approved,context='current',state=state)==1
    assert service.get_question(qid)['status']=='superseded'


@pytest.mark.parametrize('change,expected', [('',1),('other_page',0),('other_workflow',0),
    ('human',0),('wrong_value',0),('incomplete',0),('sensitive',0),('other_name',0),('counter',0)])
def test_reconcile_only_fresh_approved_non_sensitive_same_page_observations(tmp_path,change,expected):
    service=ApplicationQuestionService(WorkflowStore(tmp_path/'state.sqlite'))
    field=BrowserField(field_id='old',label='State Select One Required',name='countryRegion',
                       control='combobox',required=True)
    old_context='old-context:1of2' if change=='counter' else 'old-context'
    current_context='current-context:2of2' if change=='counter' else 'current-context'
    qid=service.record_resolution(workflow_id='wf',plan_id='prep',field=field,context=old_context,
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=field.label,
            canonical_key='state',required=True))
    anchor=page_anchor_key('https://acme.myworkdayjobs.com/site/job/role_R-123/apply','','My Information')
    service.record_page_anchor('wf',old_context,anchor)
    service.record_page_anchor('wf',current_context,anchor if change!='other_page' else 'different-anchor')
    if change=='human':
        service.resolve_question(qid,'Arizona',workflow_id='wf',save_for_future_use=False)
    current=field.model_copy(update={'field_id':'fresh','label':'State Arizona Required',
        'name':'other' if change=='other_name' else field.name,'value':'Arizona',
        'options':[OptionItem(label='Arizona',value='Arizona')],'options_complete':change!='incomplete'})
    approved=QuestionResolution(status=ResolutionStatus.RESOLVED,question_text=current.label,
        canonical_key='state',answer='Nevada' if change=='wrong_value' else 'Arizona',
        source='vault',sensitive=change=='sensitive')
    count=service.reconcile_verified_field('other-wf' if change=='other_workflow' else 'wf',current,approved,
                                            context=current_context)
    assert count==expected
    assert service.get_question(qid)['status']==('superseded' if expected else 'resolved' if change=='human' else 'needs_input')


def test_normal_prefilled_identity_path_reconciles_older_context_without_rewriting_the_field(tmp_path):
    from src.agents.answer_resolver import AnswerResolver
    from src.agents.application_browser import ApplicationBrowserAgent,ResolverAnswerProvider,BrowserPreparation
    from src.workflow.application_preparation import _HumanAnswerProvider
    from src.workflow.browser_bridge import BrowserBridge
    from src.workflow.browser_models import PageState
    from src.workflow.domain import CandidateProfile
    from test_application_browser_agent import FakeTransport
    from test_step8_phase8b import _page
    store=WorkflowStore(tmp_path/'state.sqlite')
    service=ApplicationQuestionService(store)
    old=BrowserField(field_id='old',label='State Select One Required',name='countryRegion',control='combobox')
    qid=service.record_resolution(workflow_id='wf',plan_id='prep',field=old,context='old',
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=old.label,canonical_key='state'))
    url='https://acme.myworkdayjobs.com/site/job/role_R-123/apply'
    anchor=page_anchor_key(url,'','My Information')
    for context in ['old','current']: service.record_page_anchor('wf',context,anchor)
    current=old.model_copy(update={'field_id':'new','label':'State Arizona Required','value':'Arizona'})
    class Portal(FakeTransport):
        def call(self,tool,params):
            if tool=='field_options': return {'options':['Arizona','Nevada'],'complete':True}
            return super().call(tool,params)
    portal=Portal([_page('identity',[current],headings=['My Information'])])
    provider=_HumanAnswerProvider(ResolverAnswerProvider(AnswerResolver(CandidateProfile(profile_id='p',
        approved_application_answers={'state':'Arizona'}),store=store,country_code='US'),
        question_service=service,workflow_id='wf'),store,'wf')
    agent=ApplicationBrowserAgent(BrowserBridge(portal),provider,current_url=url)
    agent._page_context='current'
    agent._fill_round([current],PageState(url=url,headings=['My Information']),{},{},BrowserPreparation(status='FAILED'))
    assert service.get_question(qid)['status']=='superseded'
    assert not portal.values


def test_prefilled_personal_dropdown_does_not_skip_an_explicit_workflow_correction(tmp_path):
    from src.agents.answer_resolver import AnswerResolver
    from src.agents.application_browser import ApplicationBrowserAgent,ResolverAnswerProvider,BrowserPreparation
    from src.workflow.application_preparation import _HumanAnswerProvider
    from src.workflow.browser_bridge import BrowserBridge
    from src.workflow.browser_models import PageState
    from src.workflow.domain import CandidateProfile
    from test_application_browser_agent import FakeTransport
    from test_step8_phase8b import _page,_seed_human_question
    store=WorkflowStore(tmp_path/'state.sqlite')
    service=ApplicationQuestionService(store)
    field=BrowserField(field_id='state',label='State Arizona Required',name='countryRegion',control='combobox',
        value='Arizona',options=[OptionItem(label=x,value=x) for x in ['Arizona','Nevada']])
    _seed_human_question(store,qid='correction',workflow_id='wf',question=field.label,value='Nevada',control='combobox')
    portal=FakeTransport([_page('information',[field],headings=['My Information'])])
    provider=_HumanAnswerProvider(ResolverAnswerProvider(AnswerResolver(CandidateProfile(profile_id='p',
        approved_application_answers={'state':'Arizona'}),store=store,country_code='US'),question_service=service,workflow_id='wf'),store,'wf')
    agent=ApplicationBrowserAgent(BrowserBridge(portal),provider,current_url='https://acme.myworkdayjobs.com/site/job/role_R-123/apply')
    agent._fill_round([field],PageState(url=agent.current_url,headings=['My Information']),{},{},BrowserPreparation(status='FAILED'))
    assert portal.values.get('state')=='Nevada'


def test_prefilled_reconciliation_uses_workflow_approval_before_a_different_reusable_default(tmp_path):
    from src.agents.answer_resolver import AnswerResolver
    from src.agents.application_browser import ApplicationBrowserAgent,ResolverAnswerProvider
    from src.workflow.application_preparation import _HumanAnswerProvider
    from src.workflow.browser_bridge import BrowserBridge
    from src.workflow.browser_models import PageState
    from src.workflow.domain import CandidateProfile
    from test_application_browser_agent import FakeTransport
    from test_step8_phase8b import _page,_seed_human_question
    store=WorkflowStore(tmp_path/'state.sqlite');service=ApplicationQuestionService(store)
    old=BrowserField(field_id='old',label='Phone Device Type Select One Required',name='phoneType',control='combobox')
    qid=service.record_resolution(workflow_id='wf',plan_id='prep',field=old,context='old',
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=old.label,canonical_key='phone_device_type'))
    current=old.model_copy(update={'field_id':'fresh','label':'Phone Device Type Main/Home Required','value':'Main/Home'})
    _seed_human_question(store,qid='approved-current',workflow_id='wf',question=current.label,value='Main/Home',control='combobox',page_context='current')
    for ctx in ['old','current']:service.record_page_anchor('wf',ctx,'same-information-page')
    class Portal(FakeTransport):
        def call(self,tool,params):
            if tool=='field_options':return {'options':['Main/Home','Personal Mobile'],'complete':True}
            return super().call(tool,params)
    portal=Portal([_page('information',[current],headings=['My Information'])])
    provider=_HumanAnswerProvider(ResolverAnswerProvider(AnswerResolver(CandidateProfile(profile_id='p',
        approved_application_answers={'phone_device_type':'Home Cellular'}),store=store,country_code='US'),
        question_service=service,workflow_id='wf'),store,'wf')
    provider.set_page_context('current')
    agent=ApplicationBrowserAgent(BrowserBridge(portal),provider,current_url='https://acme.myworkdayjobs.com/site/job/role_R-123/apply')
    agent._page_context='current'
    agent._reconcile_prefilled_option(current,PageState(url=agent.current_url,active_headings=['My Information']))
    assert service.get_question(qid)['status']=='superseded'
    assert not portal.values


@pytest.mark.parametrize('committed,expected',[(False,0),(True,1)])
def test_source_query_text_cannot_retire_a_need_without_an_owned_selected_pill(tmp_path,committed,expected):
    service=ApplicationQuestionService(WorkflowStore(tmp_path/'state.sqlite'))
    field=BrowserField(field_id='source',label='How did you hear about us?',control='textbox',value='Linkedin Jobs')
    qid=service.record_resolution(workflow_id='wf',plan_id='prep',field=field,context='ctx',
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=field.label,canonical_key='how_heard'))
    service.record_page_anchor('wf','ctx','same-owned-page')
    observed=field.model_copy(update={'prompt_committed':committed})
    approved=QuestionResolution(status=ResolutionStatus.RESOLVED,question_text=field.label,
                                 canonical_key='how_heard',answer='Linkedin Jobs',source='vault')
    assert service.reconcile_verified_field('wf',observed,approved,context='ctx')==expected


@pytest.mark.parametrize('previously_filled',[False,True])
def test_uncommitted_source_hint_is_actuated_instead_of_skipped_as_an_existing_answer(previously_filled):
    from src.agents.application_browser import ApplicationBrowserAgent,FixtureAnswerProvider,BrowserPreparation,FilledField,_signature
    from src.workflow.browser_bridge import BrowserBridge
    from src.workflow.browser_models import PageState
    from test_application_browser_agent import FakeTransport
    from test_step8_phase8b import _page
    field=BrowserField(field_id='source',label='How did you hear about us?',control='textbox',value='Linkedin Jobs')
    field=field.model_copy(update={'prompt_committed':False})
    portal=FakeTransport([_page('information',[field],headings=['My Information'])])
    agent=ApplicationBrowserAgent(BrowserBridge(portal),FixtureAnswerProvider({field.label:'Linkedin Jobs'}),
                                  current_url='https://acme.myworkdayjobs.com/site/job/role_R-123/apply')
    filled={agent._scoped_sig(_signature(field)):FilledField(field.field_id,field.label,field.control,'Linkedin Jobs')} if previously_filled else {}
    agent._fill_round([field],PageState(url=agent.current_url,headings=['My Information']),filled,{},BrowserPreparation(status='FAILED'))
    assert portal.values.get('source')=='Linkedin Jobs'


@pytest.mark.parametrize('change,expected',[('',1),('missing_record_proof',0),('changed_value',0),
    ('other_page',0),('human',0),('unowned',0),('invalid',0),('record_specific',0)])
def test_collapsed_history_need_requires_every_owned_record_to_have_matching_approved_proof(tmp_path,change,expected):
    service=ApplicationQuestionService(WorkflowStore(tmp_path/'state.sqlite'))
    question='Workday Work Experience: Example [record-a] — Job Title' if change=='record_specific' else 'Job Title*'
    old=BrowserField(field_id='old',label=question,name='jobTitle',control='textbox',required=True)
    qid=service.record_resolution(workflow_id='wf',plan_id='prep',field=old,context='old',
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=question))
    service.record_page_anchor('wf','old','experience-anchor')
    service.record_page_anchor('wf','current','other-anchor' if change=='other_page' else 'experience-anchor')
    if change=='human': service.resolve_question(qid,'Human title',save_for_future_use=False)
    fields=[old.model_copy(update={'field_id':key,'label':'Job Title*','value':value,
        'history_section':None if change=='unowned' else 'employment','history_key':key,'history_field':'title',
        'invalid':change=='invalid'}) for key,value in [('workExperience-1','Engineer'),('workExperience-2','Analyst')]]
    proof={'employment':{'workExperience-1':{'title':'Engineer'},'workExperience-2':{'title':'Analyst'}}}
    if change=='missing_record_proof': del proof['employment']['workExperience-2']
    if change=='changed_value': fields[1]=fields[1].model_copy(update={'value':'Different title'})
    assert service.reconcile_verified_history('wf','current',fields,proof)==expected
    assert service.get_question(qid)['status']==('superseded' if expected else 'resolved' if change=='human' else 'needs_input')


def test_history_filler_produces_record_bound_proof_only_for_approved_read_back_values():
    from src.workflow.workday_history import WorkdayHistoryFiller,EMPLOYMENT,EDUCATION
    from test_workday_history import FakeHistoryBridge,card,approved
    bridge=FakeHistoryBridge(employment=[card('workExperience-3',EMPLOYMENT,employer='Example',title='Engineer',
        start_month='1',start_year='2024',current=True)],present={EMPLOYMENT:True,EDUCATION:False})
    result=WorkdayHistoryFiller(bridge,employment=[approved(record_id='a',employer='Example',title='Engineer',
        start_date='01/2024',is_current=True)],sleep=lambda _:None).run()
    assert result.status=='complete' and result.actions==0
    proof=result.verified_fields[EMPLOYMENT]['workExperience-3']
    assert proof['title']=='Engineer' and proof['start_date']=={'month':1,'year':2024}
    assert 'summary' not in proof  # No approved summary was supplied.


def test_normal_agent_history_pass_retires_legacy_generic_need_before_review(tmp_path):
    from src.agents.answer_resolver import AnswerResolver
    from src.agents.application_browser import ApplicationBrowserAgent,ResolverAnswerProvider
    from src.workflow.application_preparation import _HumanAnswerProvider
    from src.workflow.browser_bridge import BrowserBridge
    from src.workflow.domain import CandidateProfile
    from src.workflow.workday_history import EMPLOYMENT,EDUCATION
    from test_workday_history import FakeHistoryBridge,card,approved
    from test_application_browser_agent import FakeTransport
    from test_step8_phase8b import _page
    from test_step8_phase8c import WORKDAY_URL
    store=WorkflowStore(tmp_path/'state.sqlite')
    service=ApplicationQuestionService(store)
    old=BrowserField(field_id='old',label='Job Title*',name='jobTitle',control='textbox',required=True)
    qid=service.record_resolution(workflow_id='wf',plan_id='prep',field=old,context='old',
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=old.label))
    service.record_page_anchor('wf','old',page_anchor_key(WORKDAY_URL,'','My Experience'))
    current=old.model_copy(update={'field_id':'new','value':'Engineer','history_section':EMPLOYMENT,
                                   'history_key':'workExperience-3','history_field':'title'})
    history=FakeHistoryBridge(employment=[card('workExperience-3',EMPLOYMENT,employer='Example',title='Engineer',
        start_month='1',start_year='2024',current=True)],present={EMPLOYMENT:True,EDUCATION:False})
    class Portal(FakeTransport):
        def call(self,tool,params):
            if tool=='workday_history_snapshot': return history.workday_history_snapshot()
            result=super().call(tool,params)
            if tool=='page_state': result['url']=WORKDAY_URL
            return result
    portal=Portal([_page('experience',[current],headings=['My Experience']),
                   _page('review',[],headings=['Review Your Application'],buttons=['Submit Application'])])
    provider=ResolverAnswerProvider(AnswerResolver(CandidateProfile(profile_id='p'),store=store,country_code='US'),
        question_service=service,workflow_id='wf')
    provider.employment=[approved(record_id='r',employer='Example',title='Engineer',start_date='01/2024',is_current=True)]
    outcome=ApplicationBrowserAgent(BrowserBridge(portal),_HumanAnswerProvider(provider,store,'wf'),
                                    include_disclosures=True).prepare(WORKDAY_URL)
    assert outcome.review_verified and outcome.status=='READY_FOR_FINAL_REVIEW',outcome.reason
    assert service.get_question(qid)['status']=='superseded'
    assert not portal.submit_attempts and not portal.values


@pytest.mark.parametrize('during',['option_probe','radio_action'])
def test_automatic_step_transition_does_not_record_vanished_old_controls_as_missing_answers(during):
    from src.agents.application_browser import ApplicationBrowserAgent,FixtureAnswerProvider
    from src.workflow.browser_bridge import BrowserBridge,BrowserToolError
    from test_application_browser_agent import FakeTransport
    from test_step8_phase8b import _page
    from test_step8_phase8c import WORKDAY_URL
    if during=='option_probe':
        fields=[BrowserField(field_id='phone',label='Phone Device Type Select One Required',name='phoneType',control='combobox',required=True)]
        answers={fields[0].label:'Home Cellular'}
    else:
        fields=[BrowserField(field_id='prior',label='Yes',group_label='Have you previously worked for Example?',name='previous',
            control='radio',required=True,options=[OptionItem(label=x,value=x) for x in ['Yes','No']])]
        answers={fields[0].group_label:'No'}
    class Portal(FakeTransport):
        def call(self,tool,params):
            if tool=='workday_history_snapshot':
                return {'supported':True,'sections':{'employment':{'present':False,'cards':[]},'education':{'present':False,'cards':[]}}}
            if self.index==0 and tool==('field_options' if during=='option_probe' else 'answer_field'):
                self.index=1
                if during=='option_probe': return {'options':[],'complete':False}
                raise BrowserToolError('option_not_found','previous-step radio no longer owns the page')
            result=super().call(tool,params)
            if tool=='page_state':result['url']=WORKDAY_URL
            return result
    portal=Portal([_page('information',fields,headings=['My Information']),
        _page('experience',[],headings=['My Experience']),
        _page('review',[],headings=['Review Your Application'],buttons=['Submit Application'])])
    result=ApplicationBrowserAgent(BrowserBridge(portal),FixtureAnswerProvider(answers),include_disclosures=True,
                                    collect_mode=True).prepare(WORKDAY_URL)
    assert result.status=='READY_FOR_FINAL_REVIEW',result.reason
    assert not result.needs and not portal.submit_attempts


@pytest.mark.parametrize('auth_wall,expected',[(True,'READY_FOR_FINAL_REVIEW'),(False,'FAILED')])
def test_continue_timeout_reroutes_only_a_freshly_observed_auth_wall(auth_wall,expected):
    from src.agents.application_browser import ApplicationBrowserAgent,FixtureAnswerProvider
    from src.workflow.browser_bridge import BrowserBridge,BrowserToolError
    from test_application_browser_agent import FakeTransport
    from test_step8_phase8b import _page
    from test_step8_phase8c import WORKDAY_URL
    fields=[BrowserField(field_id='email',label='Email',control='textbox',input_type='email',active_dialog=True),
            BrowserField(field_id='password',label='Password',control='textbox',input_type='password',active_dialog=True)]
    class Portal(FakeTransport):
        def call(self,tool,params):
            if tool=='continue' and self.index==0:
                if auth_wall:self.index=1
                raise BrowserToolError('browser_error','native Continue became covered by sign in')
            result=super().call(tool,params)
            if tool=='page_state':result['url']=WORKDAY_URL
            return result
    portal=Portal([_page('information',[],headings=['My Information']),
        _page('login',fields,headings=['Sign In'],buttons=['Sign In']),
        _page('review',[],headings=['Review Your Application'],buttons=['Submit Application'])])
    class Agent(ApplicationBrowserAgent):
        recovered=0
        def _workday_route(self,state,controls,preparation):
            if 'Sign In' in state.headings:
                self.recovered+=1;portal.index=2;return True
            return False
    agent=Agent(BrowserBridge(portal),FixtureAnswerProvider({}),include_disclosures=True)
    result=agent.prepare(WORKDAY_URL)
    assert result.status==expected,result.reason
    assert agent.recovered==int(auth_wall) and not portal.submit_attempts


@pytest.mark.parametrize('change,expected',[('',True),('native_extension_name',True),('other_workflow',False),('other_page',False),('other_section',False),('other_name',False)])
def test_explicit_information_phone_correction_survives_unrelated_fieldset_changes_only_in_its_owned_slot(tmp_path,change,expected):
    from src.agents.answer_resolver import AnswerResolver
    from src.agents.application_browser import ResolverAnswerProvider,NeedsInputForField
    from src.workflow.application_preparation import _HumanAnswerProvider
    from src.workflow.domain import CandidateProfile
    store=WorkflowStore(tmp_path/'state.sqlite');service=ApplicationQuestionService(store)
    field=BrowserField(field_id='old',label='Phone Extension',name='extension' if change=='native_extension_name' else 'phoneExtension',section='My Information',control='textbox',required=False)
    qid=service.record_resolution(workflow_id='wf',plan_id='prep',field=field,context='before',
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=field.label,canonical_key='phone_extension',required=False))
    service.resolve_question(qid,'',workflow_id='wf',save_for_future_use=False)
    service.record_page_anchor('wf','before','information')
    service.record_page_anchor('wf','after','other' if change=='other_page' else 'information')
    current=field.model_copy(update={'field_id':'new','name':'other' if change=='other_name' else field.name,
                                     'section':'Electronic Signature' if change=='other_section' else field.section})
    provider=_HumanAnswerProvider(ResolverAnswerProvider(AnswerResolver(CandidateProfile(profile_id='p'),store=store,country_code='US'),
        question_service=service,workflow_id='other' if change=='other_workflow' else 'wf'),store,'other' if change=='other_workflow' else 'wf')
    provider.set_page_context('after')
    if expected:
        assert provider(current,None)==''
        assert provider.explicit_answer_for(current)==''
    else:
        with pytest.raises(NeedsInputForField):provider(current,None)


@pytest.mark.parametrize('workflow,context,resolves',[('wf','page:1of2',True),('other','page:1of2',False),('wf','page:2of2',False)])
def test_saved_consent_replays_with_new_field_id_only_in_its_approved_application_page(tmp_path,workflow,context,resolves):
    from src.agents.answer_resolver import AnswerResolver
    from src.agents.application_browser import ResolverAnswerProvider,NeedsInputForField
    from src.agents.llm_resolve import ChoiceResolver
    from src.workflow.application_preparation import _HumanAnswerProvider
    from src.workflow.domain import CandidateProfile
    from test_step8_phase8b import _seed_human_question
    store=WorkflowStore(tmp_path/'state.sqlite')
    question='Yes, I have read and consent to the terms and conditions'
    ApplicationQuestionService(store)
    _seed_human_question(store,qid='consent',workflow_id='wf',question=question,value='Yes',
                         control='checkbox',page_context='page:1of2')
    provider=_HumanAnswerProvider(ResolverAnswerProvider(AnswerResolver(CandidateProfile(profile_id='p'),store=store,country_code='US'),
        workflow_id=workflow,page_resolver=ChoiceResolver(llm=None)),store,workflow)
    provider.set_page_context(context)
    field=BrowserField(field_id='rerendered-id',label=question,control='checkbox',required=True)
    if resolves:
        assert provider(field,None)=='Yes'
    else:
        with pytest.raises(NeedsInputForField): provider(field,None)

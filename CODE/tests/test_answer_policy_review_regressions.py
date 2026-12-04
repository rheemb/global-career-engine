"""Independent synthetic review reproductions; assertions express required safety.
No live model, portal, private profile, or production database is used.
"""
import pytest
from unittest.mock import Mock, patch

from src.agents.answer_formatter import AnswerFormatter, FormatFact, FormatTask
from src.agents.answer_resolver import AnswerResolver, ResolutionStatus
from src.agents.answer_vault import VaultAnswer, save_vault_answers
from src.agents.application_browser import ResolverAnswerProvider
from src.agents.llm_resolve import ChoiceResolver
from src.db.workflow_store import WorkflowStore
from src.workflow.browser_models import BrowserField, OptionItem
from src.workflow.domain import CandidateProfile


def field(label='Highest education'):
    return BrowserField(field_id='f1', label=label, control='select',
        options=[OptionItem(value=o,label=o) for o in ('Undergraduate degree','Doctoral degree')])


def fact_task(**overrides):
    values=dict(field_id='f1',label='Highest education',control='dropdown',
                options=('Undergraduate degree','Doctoral degree'),
                facts=(FormatFact('approved:degree',"Bachelor's degree",'US'),),scope='US')
    values.update(overrides)
    return FormatTask(**values)


def output(task_id='f1', value='Undergraduate degree', ref='approved:degree', **overrides):
    result=dict(field_id=task_id,status='resolved',value=value,fact_refs=[ref],reason_code='approved_equivalent')
    result.update(overrides)
    return result


def no_observation_writes(fn, inputs, **kwargs):
    return fn(inputs), None


@pytest.mark.parametrize('label',[
    'By selecting the checkbox, you agree to our Terms and Conditions and Applicant Privacy Policy.',
    'I accept the privacy policy and terms of service.',
])
def test_agreement_without_the_word_consent_cannot_borrow_an_unrelated_approved_yes(label):
    classifier=Mock(classify=Mock(return_value=('remote_willingness',1.0)))
    profile=CandidateProfile(profile_id='candidate',approved_application_answers={'remote_willingness':'Yes'})
    result=AnswerResolver(profile,classifier=classifier,country_code='US').resolve_field(
        BrowserField(field_id='terms',label=label,control='checkbox',required=True))
    assert result.status is not ResolutionStatus.RESOLVED
    classifier.classify.assert_not_called()
    selected=ChoiceResolver(llm=None).resolve_page([{'field_id':'terms','label':label,'options':['Yes','No']}],
        approved_answers={label:'Yes'},chain_context={'country':'US'})[0]
    assert selected.strategy=='needs_input'
    formatted=AnswerFormatter(model=None).format_batch([FormatTask(field_id='terms',label=label,control='checkbox',
        facts=(FormatFact('approved:other','Yes'),))])['terms']
    assert formatted.category=='blocked_sensitive'


def test_unknown_destination_does_not_inherit_us_permission():
    profile=CandidateProfile(profile_id='synthetic',approved_application_answers={'current_work_authorization':'Yes'})
    q=BrowserField(field_id='q',label='Are you legally authorized to work here?',control='select',
                   options=[OptionItem(value=x,label=x) for x in ['Yes','No']])
    foreign=AnswerResolver(profile,country_code='DE').resolve_field(q)
    assert foreign.status is not ResolutionStatus.RESOLVED  # negative control
    unknown=AnswerResolver(profile,country_code='').resolve_field(q)
    assert unknown.status is not ResolutionStatus.RESOLVED


def test_negated_current_sponsorship_does_not_reuse_positive_fact():
    profile=CandidateProfile(profile_id='synthetic',approved_application_answers={'current_sponsorship':'Yes'})
    q=BrowserField(field_id='q',label='Do you not currently require visa sponsorship?',control='select',
                   options=[OptionItem(value=x,label=x) for x in ['Yes','No']])
    result=AnswerResolver(profile,country_code='US').resolve_field(q)
    assert result.status is not ResolutionStatus.RESOLVED


@pytest.mark.parametrize('question', [
    "Don't you currently require visa sponsorship?",
    "Wouldn't you require sponsorship in the future?",
    "Won’t you need sponsorship in the future?",
    "You cannot require sponsorship for this role, correct?",
    "You can't require visa sponsorship for this role, correct?",
    "You needn't require sponsorship for this role, correct?",
    "Can you work sponsorship-free?",
    "Do you require zero sponsorship?",
    "Aren't you legally authorized to work here?",
])
def test_negative_contractions_and_quantities_do_not_inherit_positive_eligibility(question):
    profile=CandidateProfile(profile_id='synthetic',approved_application_answers={
        'current_work_authorization':'Yes','current_sponsorship':'Yes','future_sponsorship':'Yes'})
    q=BrowserField(field_id='q',label=question,control='select',
        options=[OptionItem(value=x,label=x) for x in ['Yes','No']])
    result=AnswerResolver(profile,country_code='US').resolve_field(q)
    assert result.status is not ResolutionStatus.RESOLVED


def test_candidate_global_approved_vault_correction_beats_stale_profile(tmp_path):
    store=WorkflowStore(tmp_path/'synthetic.sqlite')
    save_vault_answers(store,[VaultAnswer(canonical_key='first_name',answer='NewSynthetic',profile_id='synthetic',source='user_response')])
    profile=CandidateProfile(profile_id='synthetic',approved_application_answers={'first_name':'OldSynthetic'})
    result=AnswerResolver(profile,store=store,country_code='US').resolve_field(
        BrowserField(field_id='name',label='First name',control='textbox'))
    assert result.answer=='NewSynthetic'


def test_deterministic_exact_fact_still_requires_matching_scope():
    task=fact_task(facts=(FormatFact('approved:degree','Undergraduate degree','GB'),))
    result=AnswerFormatter(model=None).format_batch([task])['f1']
    assert result.category=='scope_conflict'


def test_cached_model_answer_cannot_cross_task_scope():
    formatter=AnswerFormatter(model=object())
    task=fact_task(options=('Undergraduate degree','Baccalaureate degree','Doctoral degree'),
        facts=(FormatFact('approved:degree', "Bachelor's degree", 'US', ('Undergraduate degree','Baccalaureate degree')),))
    with patch('src.agents.llm.invoke_structured',return_value={'answers':[output()]}):
        assert formatter.format_batch([task])['f1'].category=='resolved'
        other=formatter.format_batch([fact_task(field_id='f2',scope='DE')])['f2']
    assert other.category=='scope_conflict'


def test_wrong_qualification_reaches_real_provider_despite_valid_reference():
    profile=CandidateProfile(profile_id='synthetic',approved_application_answers={'Highest education':"Bachelor's degree"})
    provider=ResolverAnswerProvider(AnswerResolver(profile,country_code='US'),page_resolver=ChoiceResolver(llm=object()),job_country='US')
    def fake(model,prompt,schema,**kwargs):
        return schema.model_validate({'answers':[output(value='Doctoral degree',ref='approved:Highest education')]})
    with patch('src.agents.llm.invoke_structured',fake):
        provider.prepare_page([field()],None)
        from src.agents.application_browser import NeedsInputForField
        with pytest.raises(NeedsInputForField):
            provider(field(),None)


def test_duplicate_field_outputs_are_not_accepted_as_resolved():
    with patch('src.agents.llm.invoke_structured',return_value={'answers':[output(),output(value='Doctoral degree')]}):
        result=AnswerFormatter(model=object()).format_batch([fact_task()])['f1']
    assert result.category!='resolved'


def test_fabricated_reference_rejection_cannot_fall_back_to_free_choice():
    stages=[]
    def fake(model,prompt,schema,**kwargs):
        stages.append(kwargs.get('stage'))
        if kwargs.get('stage')=='answer_format':
            return schema.model_validate({'answers':[output(value='Doctoral degree',ref='approved:invented')]})
        return schema.model_validate({'choices':[{'field_id':'f1','option':'Doctoral degree'}]})
    with patch('src.agents.llm.invoke_structured',fake), patch('src.agents.observability.run_chain',no_observation_writes):
        result=ChoiceResolver(llm=object()).resolve_page(
            [{'field_id':'f1','label':'Highest education','options':['Undergraduate degree','Doctoral degree']}],
            approved_answers={'Highest education':"Bachelor's degree"})[0]
    assert result.strategy=='needs_input', (result.strategy,stages)


def test_production_provider_supplies_destination_scope_to_formatter():
    captured=[]
    profile=CandidateProfile(profile_id='synthetic',approved_application_answers={'Highest education':"Bachelor's degree"})
    resolver=ChoiceResolver(llm=None)
    def inspect(tasks):
        captured.extend(tasks)
        return {}
    with patch.object(resolver,'_run_formatter',inspect):
        ResolverAnswerProvider(AnswerResolver(profile,country_code='US'),page_resolver=resolver,job_country='US').prepare_page([field()],None)
    assert captured and captured[0].scope=='US'


def test_same_page_formatted_answer_is_cached_across_resolve_calls():
    calls=[]
    def fake(model,prompt,schema,**kwargs):
        calls.append(kwargs.get('stage'))
        return schema.model_validate({'answers':[output(ref='approved:Highest education')]})
    resolver=ChoiceResolver(llm=object())
    with patch('src.agents.llm.invoke_structured',fake):
        for _ in range(3):
            result=resolver.resolve_page([{'field_id':'f1','label':'Highest education',
                'options':['Undergraduate degree','Baccalaureate degree','Doctoral degree'],
                'approved_aliases':['Undergraduate degree','Baccalaureate degree']}],
                approved_answers={'Highest education':"Bachelor's degree"})[0]
            assert result.strategy=='formatted'
    assert len(calls)==1


def test_runtime_rejects_item_missing_required_schema_reason():
    incomplete=output()
    incomplete.pop('reason_code')
    with patch('src.agents.llm.invoke_structured',return_value={'answers':[incomplete]}):
        result=AnswerFormatter(model=object()).format_batch([fact_task()])['f1']
    assert result.category!='resolved'


def test_purpose_consent_cannot_be_model_selected_without_an_approved_decision():
    label='Do you consent to AI-assisted role matching?'
    q=BrowserField(field_id='consent',label=label,control='select',
        options=[OptionItem(value=x,label=x) for x in ['Yes','No']])
    provider=ResolverAnswerProvider(AnswerResolver(CandidateProfile(profile_id='synthetic'),country_code='US'),
        page_resolver=ChoiceResolver(llm=object()),job_country='US')
    calls=[]
    def fake(model,prompt,schema,**kwargs):
        calls.append(kwargs.get('stage'))
        return schema.model_validate({'choices':[{'field_id':'consent','option':'Yes'}]})
    with patch('src.agents.llm.invoke_structured',fake), patch('src.agents.observability.run_chain',no_observation_writes):
        provider.prepare_page([q],None)
        from src.agents.application_browser import NeedsInputForField
        try:
            value=provider(q,None)
        except NeedsInputForField:
            value=None
    assert value is None and calls==[], (value,calls)


def test_explicit_unique_alias_resolves_without_model():
    task=fact_task(facts=(FormatFact('approved:degree', "Bachelor's degree", 'US', ('Undergraduate degree',)),))
    with patch('src.agents.llm.invoke_structured') as invoke:
        result=AnswerFormatter(model=object()).format_batch([task])['f1']
    assert result.value=='Undergraduate degree' and result.source=='deterministic'
    invoke.assert_not_called()


def test_page_preparation_skips_already_resolved_sensitive_facts():
    q=BrowserField(field_id='q',label='Are you legally authorized to work here?',control='select',
                   options=[OptionItem(value=x,label=x) for x in ['Yes','No']])
    page=ChoiceResolver(llm=object())
    provider=ResolverAnswerProvider(AnswerResolver(CandidateProfile(profile_id='synthetic',
        approved_application_answers={'current_work_authorization':'Yes'}),country_code='US'),
        page_resolver=page,job_country='US')
    with patch.object(page,'resolve_page') as resolve:
        provider.prepare_page([q],None)
    resolve.assert_not_called()


@pytest.mark.parametrize('question', [
    'Are you a current government official?',
    'Have you ever worked for a government agency?',
    'Are you or your immediate family members government officials?',
])
def test_broad_government_scalar_never_proves_exact_scope(question):
    profile=CandidateProfile(profile_id='synthetic',approved_application_answers={'government_connections':'No'})
    result=AnswerResolver(profile,country_code='US').resolve_field(BrowserField(
        field_id='gov',label=question,control='select',options=[OptionItem(value=x,label=x) for x in ['Yes','No']]))
    assert result.status is not ResolutionStatus.RESOLVED


def test_current_workflow_human_answer_is_filtered_before_page_model(tmp_path):
    from src.workflow.application_preparation import _HumanAnswerProvider
    base=Mock()
    wrapper=_HumanAnswerProvider(base,WorkflowStore(tmp_path/'human.sqlite'),'synthetic')
    wrapper.set_page_context('page-one')
    q=field()
    with patch.object(wrapper,'_contextual_answer',return_value='Undergraduate degree'):
        wrapper.prepare_page([q],None)
        assert wrapper(q,None)=='Undergraduate degree'
    base.prepare_page.assert_called_once_with([],None,'')
    base.assert_not_called()


def test_absent_fact_cannot_use_old_free_choice_model():
    with patch('src.agents.llm.invoke_structured') as invoke:
        result=ChoiceResolver(llm=object()).resolve_page([{
            'field_id':'education','label':'Highest education','options':['Bachelor degree','Doctoral degree']}])[0]
    assert result.strategy=='needs_input'
    invoke.assert_not_called()


def test_legacy_option_cache_cannot_override_corrected_approved_fact():
    from unittest.mock import Mock
    cache=Mock()
    cache.get.return_value='Remote'
    result=ChoiceResolver(vault_lookup=cache,llm=None).resolve_page([{
        'field_id':'location','label':'Are you open to working remotely?',
        'options':['Onsite','Remote']}],approved_answers={'remote_willingness':'Onsite'})[0]
    assert result.value=='Onsite'


@pytest.mark.parametrize('approved,option', [
    ("Bachelor's degree", "Bachelor's degree in progress"),
    ('1','10 years'), ('Onsite','Onsite in another country'),
])
def test_substring_match_cannot_add_claims_to_approved_fact(approved,option):
    result=ChoiceResolver(llm=None).resolve_page([{
        'field_id':'f1','label':'Synthetic qualification','options':[option]}],
        approved_answers={'Synthetic qualification':approved})[0]
    assert result.strategy=='needs_input'


def model_task(**changes):
    return fact_task(options=('Undergraduate degree','Baccalaureate degree','Doctoral degree'),
        facts=(FormatFact('approved:degree', "Bachelor's degree", 'US', ('Undergraduate degree','Baccalaureate degree')),),
        **changes)


@pytest.mark.parametrize('value,constraints', [
    ('NaN',{}), ('Infinity',{}), ('1e999',{}), ('-1',{'min_value':'0'}),
    ('101',{'max_value':'100'}), ('1.234',{'precision':2}),
    ('10',{'currency':'USD','fact_currency':'EUR'}),
    ('10',{'pay_period':'annual','fact_pay_period':'hourly'}),
    ('1.234567891234567891',{}),
])
def test_numeric_constraints_never_change_approved_amount(value,constraints):
    task=fact_task(control='number',options=(),facts=(FormatFact('approved:number',value,'US'),),**constraints)
    with patch('src.agents.llm.invoke_structured') as invoke:
        assert AnswerFormatter(model=object()).format_batch([task])['f1'].category=='unsupported_format'
    invoke.assert_not_called()


@pytest.mark.parametrize('bad', [
    {'value':True}, {'value':42}, {'value':['Undergraduate degree']},
    {'value':'The answer is Undergraduate degree because of my resume.'},
    {'status':'resolved','reason_code':'missing_approved_fact'},
    {'status':'needs_fact','value':'Undergraduate degree'},
    {'fact_refs':['approved:degree','approved:degree']},
    {'extra':'not permitted'},
])
def test_invalid_schema_or_control_value_never_reaches_field(bad):
    with patch('src.agents.llm.invoke_structured',return_value={'answers':[output(**bad)]}) as invoke:
        result=AnswerFormatter(model=object()).format_batch([model_task()])['f1']
    assert result.category!='resolved'
    assert invoke.call_count<=2


def test_error_and_abstention_cache_and_workflow_budget_are_persistent():
    formatter=AnswerFormatter(model=object(),max_model_calls=2)
    with patch('src.agents.llm.invoke_structured',side_effect=ValueError('synthetic parse failure')) as invoke:
        for _ in range(3):
            assert formatter.format_batch([model_task()])['f1'].category=='format_failed'
        assert invoke.call_count==2
        assert formatter.format_batch([model_task(field_id='next',page_context='different')])['next'].category=='format_failed'
        assert invoke.call_count==2
    formatter=AnswerFormatter(model=object())
    with patch('src.agents.llm.invoke_structured') as invoke:
        abstention=output(status='needs_fact',value=None,reason_code='missing_approved_fact')
        abstention['fact_refs']=[]
        invoke.return_value={'answers':[abstention]}
        for _ in range(3):
            assert formatter.format_batch([model_task()])['f1'].category=='needs_fact'
        assert invoke.call_count==1


def test_incomplete_options_block_even_exact_alias_before_model():
    with patch('src.agents.llm.invoke_structured') as invoke:
        result=AnswerFormatter(model=object()).format_batch([fact_task(options_complete=False)])['f1']
    assert result.category=='needs_options'
    invoke.assert_not_called()


@pytest.mark.parametrize('asset', ['prompt','schema'])
def test_missing_contract_asset_is_explicit_error(tmp_path,monkeypatch,asset):
    import src.agents.answer_formatter as module
    root=tmp_path/'package'
    (root/'docs').mkdir(parents=True)
    (root/'config/templates').mkdir(parents=True)
    if asset!='prompt':
        (root/'docs/workday_answer_formatter_prompt.md').write_text('```text\nsynthetic policy\n```',encoding='utf-8')
    monkeypatch.setattr(module,'__file__',str(root/'CODE/src/agents/answer_formatter.py'))
    with pytest.raises(FileNotFoundError):
        AnswerFormatter(model=None)


def test_malformed_contract_asset_is_explicit_error(tmp_path,monkeypatch):
    import src.agents.answer_formatter as module
    root=tmp_path/'package'
    (root/'docs').mkdir(parents=True)
    (root/'config/templates').mkdir(parents=True)
    (root/'docs/workday_answer_formatter_prompt.md').write_text('```text\nsynthetic policy\n```',encoding='utf-8')
    (root/'config/templates/ats_answer_formatter.schema.json').write_text('{invalid',encoding='utf-8')
    monkeypatch.setattr(module,'__file__',str(root/'CODE/src/agents/answer_formatter.py'))
    with pytest.raises(ValueError):
        AnswerFormatter(model=None)


def test_exact_human_government_answer_replays_only_same_workflow_and_page(tmp_path):
    from src.workflow.application_preparation import _HumanAnswerProvider
    from src.workflow.application_questions import ApplicationQuestionService
    store=WorkflowStore(tmp_path/'government.sqlite')
    q=BrowserField(field_id='gov',label='Are you or your immediate family members government officials?',control='select',
        options=[OptionItem(value=x,label=x) for x in ['Yes','No']])
    resolver=AnswerResolver(CandidateProfile(profile_id='synthetic'),store=store,country_code='US')
    service=ApplicationQuestionService(store)
    qid=service.record_resolution(workflow_id='wf',plan_id='prep',field=q,resolution=resolver.resolve_field(q),context='page-one')
    service.resolve_question(qid,'No',workflow_id='wf')
    def provider(workflow,page):
        wrapped=_HumanAnswerProvider(ResolverAnswerProvider(resolver),store,workflow)
        wrapped.set_page_context(page)
        return wrapped
    assert provider('wf','page-one')(q,None)=='No'  # fresh provider, durable read
    from src.agents.application_browser import NeedsInputForField
    for workflow,page in [('other','page-one'),('wf','page-two')]:
        with pytest.raises(NeedsInputForField):
            provider(workflow,page)(q,None)
    extended=q.model_copy(update={'label':q.label+' Also include former officials.'})
    with pytest.raises(NeedsInputForField):
        provider('wf','page-one')(extended,None)

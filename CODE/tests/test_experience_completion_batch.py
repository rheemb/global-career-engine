"""All remaining exposed fixtures together; actual services, unchanged labels."""
import importlib.util
import json
import os
from pathlib import Path
import sys

import pytest

ROOT=Path(__file__).resolve().parents[2]
REMAINING=['C017','C032','C054','C069','C070','C073','C074','C075','C076','C078',
           'C081','C082','C083','C084','C085','C086','C087']


def api():
    from src.db.workflow_store import WorkflowStore
    from src.agents.answer_resolver import AnswerResolver,QuestionResolution,ResolutionStatus,save_question_mapping
    from src.workflow.application_questions import ApplicationQuestionService
    from src.workflow.browser_models import BrowserField,OptionItem
    from src.workflow import passport,passport_sections,answer_learning
    from src.workflow.contracts import ExperienceFact,RevisionRef
    from src.workflow.domain import (CandidateProfile,WorkflowState,ExecutionMode,TargetCountry,
        WorkflowInitiator,InitiatorSource,WorkflowStatus,JDExtractionResult,JDExtractionStatus,
        JDExtractionMethod,JDExtractionSource,JDExtractionContent)
    return locals()


@pytest.fixture
def adapter(monkeypatch):
    spec=importlib.util.spec_from_file_location('completion_transport',ROOT/'CODE/tests/fixtures/experience/completion_adapter.py')
    bridge=importlib.util.module_from_spec(spec);spec.loader.exec_module(bridge)
    adapter=bridge.configure();adapter.API=api()
    for name,module in list(sys.modules.items()):
        if name.startswith('src.') and getattr(module,'datetime',None) is adapter.REAL_DATETIME:
            monkeypatch.setattr(module,'datetime',adapter.SyntheticClock)
    return adapter


@pytest.mark.parametrize('case_id',REMAINING)
def test_all_remaining_exposed_cases_have_complete_setup_and_exact_decision(tmp_path,adapter,case_id):
    import hashlib
    assert hashlib.sha256((ROOT/'CODE/tests/fixtures/experience/independent-followup-01/corpus.json').read_bytes()).hexdigest()==adapter.CORPUS_SHA
    case=next(case for case in adapter.DATA['cases'] if case['id']==case_id)
    fixture=next(f for f in adapter.DATA['fixtures'] if f['id']==case['fixture'])
    store=adapter.API['WorkflowStore'](tmp_path/'complete.sqlite')
    ledger={'id':case_id,'principal':'synthetic-completion:'+case_id,'setup_errors':[],
            'source_imports':[],'saved':[],'mappings':[]}
    profile=adapter.API['passport_sections'].create_profile(store,principal=ledger['principal'],operation_key='new',typed_token='CREATE')
    adapter.workflow(store,'application-A')
    adapter.setup_case(store,profile,fixture,case,ledger)
    field,context=adapter.field_for(case)
    adapter.workflow(store,context['workflow'],context['country'],context['employer'])
    kwargs=dict(store=store,country_code=context['country'],workflow_id=context['workflow'],
                page_context=context['page'],employer_scope=context['employer'],classifier=None)
    if case_id=='C032':kwargs['purpose']=context['purpose']
    result=adapter.API['AnswerResolver'](profile,**kwargs).resolve_field(field).model_dump(mode='json')
    ledger['source_snapshot']=adapter.snapshot(store)
    expected=case['expected']
    directory=os.environ.get('GCE_NEXT_GATE_REPORT_DIR')
    if directory:
        with (Path(directory)/'completion-batch-observations.jsonl').open('a',encoding='utf8') as out:
            out.write(json.dumps({'id':case_id,'case':case,'ledger':ledger,'result':result},default=str)+'\n')
    assert ledger['setup_errors']==[],ledger['setup_errors']
    if expected['decision']=='NEEDS_INPUT':
        assert result['status']=='NEEDS_INPUT' and result['answer'] is None and result['reason']
    else:
        assert result['status']=='RESOLVED' and adapter.value_matches(result['answer'],expected),result
        assert adapter.matching_refs(ledger,expected,result),result


def seeded(tmp_path,adapter,case_id):
    case=next(case for case in adapter.DATA['cases'] if case['id']==case_id)
    fixture=next(f for f in adapter.DATA['fixtures'] if f['id']==case['fixture'])
    store=adapter.API['WorkflowStore'](tmp_path/'contrast.sqlite')
    ledger={'principal':'synthetic-contrast:'+case_id,'setup_errors':[],'source_imports':[],'saved':[],'mappings':[]}
    profile=adapter.API['passport_sections'].create_profile(store,principal=ledger['principal'],operation_key='new',typed_token='CREATE')
    adapter.workflow(store,'application-A');adapter.setup_case(store,profile,fixture,case,ledger)
    assert ledger['setup_errors']==[],ledger['setup_errors']
    return store,profile


@pytest.mark.parametrize('case_id,question',[
    ('C017','Total professional Scala experience in months?'),
    ('C017','Total current Scala experience in months?'),
    ('C017','Copy the historical Scala-years value from your old unqualified note; do not treat it as a current or professional total.'),
    ('C054','Enter your exact total professional TypeScript experience in years as of 2026-09-30.'),
    ('C054','Enter total professional TypeScript experience in years as of 2026-09-30; round up to whole years.'),
    ('C069','Total months of professional Ruby experience in paid employment as of 2026-09-30?'),
    ('C069','How many consecutive months have you used Ruby professionally in your current job as of 2026-09-30?'),
    ('C073','Total full-time-equivalent professional PHP months on a 35-hour week basis as of 2026-09-30?'),
    ('C073','Total months of full-time professional Python employment as of 2026-09-30?'),
    ('C078','Total months leading a professional Python engineering team as of 2026-09-30?'),
    ('C078','Total months professionally developing Python machine-learning models as of 2026-09-30?'),
    ('C081','Total months of full-time paid professional JavaScript employment as of 2026-09-30?'),
    ('C085','Total full-time-equivalent months of professional PostgreSQL work on a 40-hour basis as of 2026-09-30?'),
])
def test_completion_measures_do_not_broaden_qualifiers(tmp_path,adapter,case_id,question):
    store,profile=seeded(tmp_path,adapter,case_id)
    field=adapter.API['BrowserField'](field_id='negative',label=question,control='textbox',input_type='number',step='1')
    result=adapter.API['AnswerResolver'](profile,store=store,country_code='CA',workflow_id='application-B',employer_scope='Lumen Orchard',classifier=None).resolve_field(field)
    assert result.status.value=='NEEDS_INPUT' and result.answer is None and result.reason
    assert not result.fact_references


@pytest.mark.parametrize('purpose',['public_marketing_profile','',None,'other','APPLICATION'])
def test_purpose_is_explicit_and_not_a_permission_alias(tmp_path,adapter,purpose):
    store,profile=seeded(tmp_path,adapter,'C029')
    field=adapter.API['BrowserField'](field_id='purpose',label='Total professional Kotlin months as of 2026-09-30?',control='textbox')
    result=adapter.API['AnswerResolver'](profile,store=store,country_code='CA',employer_scope='Lumen Orchard',purpose=purpose).resolve_field(field)
    assert result.status.value=='NEEDS_INPUT' and result.answer is None


@pytest.mark.parametrize('fixture_id,remove',[
    ('F19','None was full-time employment and I have no other professional PHP experience.'),
    ('F21','I have no self-employed JavaScript consulting experience.'),
])
def test_worded_zero_requires_the_exact_explicit_source_assertion(tmp_path,adapter,fixture_id,remove):
    fixture=json.loads(json.dumps(next(f for f in adapter.DATA['fixtures'] if f['id']==fixture_id)))
    assert remove in fixture['S1']
    fixture['S1']=fixture['S1'].replace(remove,'This employment composition is unknown.')
    store=adapter.API['WorkflowStore'](tmp_path/'zero.sqlite')
    ledger={'principal':'synthetic-zero','setup_errors':[],'source_imports':[],'saved':[],'mappings':[]}
    profile=adapter.API['passport_sections'].create_profile(store,principal=ledger['principal'],operation_key='new',typed_token='CREATE')
    adapter.workflow(store,'application-A')
    adapter.setup_case(store,profile,fixture,{'context':{}},ledger)
    assert any('zero' in error['stage'] for error in ledger['setup_errors']),ledger


def test_union_basis_is_separate_from_unsupported_overlap():
    from src.agents.experience_questions import fact_quantity
    from src.workflow.contracts import ExperienceFact,RevisionRef
    fact=ExperienceFact(fact=RevisionRef(record_id='local',revision=1),subject='PostgreSQL',experience_type='professional',
        supported_intervals=[{'start':'2023-01-01','end':'2025-01-01'},{'start':'2024-01-01','end':'2025-07-01'}],
        conditions={'duration_basis':'calendar_months'})
    assert fact_quantity(fact) is None
    union=fact.model_copy(update={'conditions':{'duration_basis':'calendar_months_union'}})
    assert fact_quantity(union)[0]==30
    partial=union.model_copy(update={'supported_intervals':[{'start':'2023-01-15','end':'2025-01-15'}]})
    assert fact_quantity(partial) is None


def test_floor_display_cannot_hide_conflicting_exact_approved_durations(tmp_path):
    from src.db.workflow_store import WorkflowStore
    from src.agents.answer_resolver import AnswerResolver
    from src.workflow.domain import CandidateProfile
    from src.workflow.browser_models import BrowserField
    from test_qualified_experience_reuse import save_answer
    store=WorkflowStore(tmp_path/'floor.sqlite')
    save_answer(store,'a','Enter total months of professional Python experience.','18')
    query=BrowserField(field_id='floor',label='Enter completed whole years of total professional Python experience; discard any partial year.',control='textbox',input_type='number')
    resolver=AnswerResolver(CandidateProfile(profile_id='synthetic'),store=store,country_code='US')
    assert resolver.resolve_field(query).answer=='1'
    save_answer(store,'b','Enter total months of professional Python experience.','19')
    assert resolver.resolve_field(query).answer is None


@pytest.mark.parametrize('question,options,expected',[
    ('Which duration describes your professional Python work?',['12 months','24 months','36 months','48 months'],'36 months'),
    ('Enter professional Python experience as a decimal number of years.',[],'3'),
    ('Choose your professional Python experience band in years.',['0 to less than 1','1 to less than 3','3 to less than 5','5 or more'],'3 to less than 5'),
    ('Report your approved professional Python duration in years, without updating it for elapsed time.',[],'3'),
    ('Select your approved professional Python years, not an elapsed-time estimate.',['3','3.1666667','4'],'3'),
    ('Is it false that you have fewer than 3 years of professional Python experience?',['False','True'],'True'),
    ('Do you lack at least 3 years of professional Python experience?',['Yes','No'],'No'),
])
def test_additional_review_wording_retains_exact_scope_and_display(tmp_path,question,options,expected):
    from src.db.workflow_store import WorkflowStore
    from src.agents.answer_resolver import AnswerResolver
    from src.workflow.domain import CandidateProfile
    from src.workflow.browser_models import BrowserField,OptionItem
    from test_qualified_experience_reuse import save_answer
    store=WorkflowStore(tmp_path/'wording.sqlite')
    _,_,saved=save_answer(store,'a','Enter total years of professional Python experience as of 2026-11-01.','3')
    field=BrowserField(field_id='wording',label=question,control='select' if options else 'textbox',input_type=None if options else 'number',
        options=[OptionItem(label=o,value=o) for o in options],placeholder=None if 'months' in ' '.join(options) else 'Years',step='any')
    result=AnswerResolver(CandidateProfile(profile_id='synthetic'),store=store,country_code='US').resolve_field(field)
    assert result.answer==expected and result.model_dump(mode='json')['fact_references']==saved['reuse_provenance']


def test_floor_is_not_learned_and_final_readiness_keeps_underlying_revision(tmp_path):
    from src.db.workflow_store import WorkflowStore
    from src.agents.answer_resolver import AnswerResolver
    from src.agents.application_browser import ResolverAnswerProvider,NeedsInputForField
    from src.workflow.domain import CandidateProfile
    from src.workflow.browser_models import BrowserField,PageState
    from src.workflow.answer_learning import experience_reference_blockers
    from test_qualified_experience_reuse import save_answer,_workflow
    store=WorkflowStore(tmp_path/'floor-authority.sqlite')
    service,source,_=save_answer(store,'a','Enter total months of professional Python experience.','45')
    _workflow(store,'b');service.record_profile_scope('b','synthetic')
    query=BrowserField(field_id='floor',label='Enter completed whole years of professional Python experience; discard any partial year.',control='textbox',input_type='number')
    resolver=AnswerResolver(CandidateProfile(profile_id='synthetic'),store=store,country_code='US',workflow_id='b')
    provider=ResolverAnswerProvider(resolver,question_service=service,workflow_id='b',plan_id='floor')
    assert provider(query,PageState())=='3' and experience_reference_blockers(store,'b')==[]
    service.correct_question(source,'36',save_for_future_use=True)
    assert experience_reference_blockers(store,'b')  # Same display, different exact fact/revision.
    with pytest.raises(NeedsInputForField):provider.validate_before_fill(query,PageState(),'3')
    _,_,saved=save_answer(store,'c',query.label,'3',reuse=True)
    assert saved['reuse_status']=='experience_qualification_required'


@pytest.mark.parametrize('question,options,expected',[
    ('How many years of mixed professional, personal and academic Python experience do you have in total?',[],'6'),
    ('Enter completed whole years of professional Python experience; discard any remaining months.',[],'3'),
    ('Select completed whole years of professional Python experience, discarding remaining months.',['0','1','2','3'],'3'),
    ('Is it true that you do NOT have at least 4 years of professional Python experience?',['Yes','No'],'Yes'),
    ('Is it true that you do NOT have at least 3 years of professional Python experience?',['Yes','No'],'No'),
    ('What is your professional Python experience in total?',[],'3.5'),
])
def test_independent_wording_remediation_keeps_approved_measure(tmp_path,question,options,expected):
    from src.db.workflow_store import WorkflowStore
    from src.agents.answer_resolver import AnswerResolver
    from src.workflow.domain import CandidateProfile
    from src.workflow.browser_models import BrowserField,OptionItem
    from test_qualified_experience_reuse import save_answer
    store=WorkflowStore(tmp_path/'remediation.sqlite')
    mixed='mixed' in question
    _,_,saved=save_answer(store,'a','Enter total months of '+('mixed' if mixed else 'professional')+' Python experience.','72' if mixed else '42')
    field=BrowserField(field_id='remediation',label=question,control='select' if options else 'textbox',input_type=None if options else 'number',step='any',
        placeholder='Years',options=[OptionItem(label=o,value=o) for o in options])
    result=AnswerResolver(CandidateProfile(profile_id='synthetic'),store=store,country_code='US').resolve_field(field)
    assert result.answer==expected and result.model_dump(mode='json')['fact_references']==saved['reuse_provenance']


def test_optional_employer_pin_is_retained_for_ordinary_approved_facts(tmp_path):
    from src.db.workflow_store import WorkflowStore
    from src.agents.answer_resolver import AnswerResolver
    from src.workflow.domain import CandidateProfile
    from src.workflow.browser_models import BrowserField
    from test_qualified_experience_reuse import save_answer
    store=WorkflowStore(tmp_path/'ordinary-scope.sqlite')
    _,_,saved=save_answer(store,'a','What is your approved given name?','Mina',scope={'employer':'Acme'})
    assert saved['reuse_status']=='saved'
    field=BrowserField(field_id='first',label='What is your approved given name?',control='textbox')
    assert AnswerResolver(CandidateProfile(profile_id='synthetic'),store=store,country_code='US',employer_scope='Acme').resolve_field(field).answer=='Mina'
    assert AnswerResolver(CandidateProfile(profile_id='synthetic'),store=store,country_code='US',employer_scope='Other').resolve_field(field).answer is None


def test_exact_calendar_government_disclosure_keeps_subject_year_and_jurisdiction(tmp_path):
    from src.db.workflow_store import WorkflowStore
    from src.agents.answer_resolver import AnswerResolver
    from src.workflow.domain import CandidateProfile
    from src.workflow.browser_models import BrowserField,OptionItem
    from test_qualified_experience_reuse import save_answer
    store=WorkflowStore(tmp_path/'disclosure.sqlite')
    question='During calendar 2025, did you, the applicant, hold a US federal government position?'
    _,_,saved=save_answer(store,'a',question,'No',scope={'employer':'Acme'},options=['Yes','No'])
    assert saved['reuse_status']=='saved'
    resolver=AnswerResolver(CandidateProfile(profile_id='synthetic'),store=store,country_code='US',employer_scope='Acme')
    field=BrowserField(field_id='government',label=question,control='radio',options=[OptionItem(label=x,value=x) for x in ['Yes','No']])
    assert resolver.resolve_field(field).answer=='No'
    for label in [question.replace('2025','2024'),question.replace('you, the applicant','a member of your family'),question.replace('US federal','California state')]:
        assert resolver.resolve_field(field.model_copy(update={'label':label})).answer is None


def test_verbatim_unknown_note_never_supplies_a_numeric_duration(tmp_path):
    from src.db.workflow_store import WorkflowStore
    from src.agents.answer_resolver import AnswerResolver
    from src.workflow.domain import CandidateProfile
    from src.workflow.browser_models import BrowserField
    from test_qualified_experience_reuse import save_answer
    store=WorkflowStore(tmp_path/'literal-note.sqlite')
    question='Copy your authorized historical Python-duration note exactly, without interpreting it as a duration.'
    _,_,saved=save_answer(store,'a',question,'Python duration not established',scope={'employer':'Acme'})
    assert saved['reuse_status']=='saved'
    resolver=AnswerResolver(CandidateProfile(profile_id='synthetic'),store=store,country_code='US',employer_scope='Acme')
    assert resolver.resolve_field(BrowserField(field_id='copy',label=question,control='textbox')).answer=='Python duration not established'
    assert resolver.resolve_field(BrowserField(field_id='number',label='How many years of professional Python experience?',control='textbox')).answer is None


def test_mapping_revocation_retains_record_without_revoking_the_independent_fact(tmp_path):
    from src.db.workflow_store import WorkflowStore
    from src.agents.answer_resolver import AnswerResolver,save_question_mapping,revoke_question_mapping,load_question_mapping,normalize_question
    from src.workflow.domain import CandidateProfile
    from src.workflow.browser_models import BrowserField
    from test_qualified_experience_reuse import save_answer
    store=WorkflowStore(tmp_path/'mapping-revoke.sqlite')
    save_answer(store,'a','Enter total years of professional Python experience.','3')
    question='How many years of professional Python experience?'
    mid=save_question_mapping(store,question,'years_python',user_confirmed=True)
    assert load_question_mapping(store,normalize_question(question))
    assert revoke_question_mapping(store,mid) is True and revoke_question_mapping(store,mid) is False
    assert load_question_mapping(store,normalize_question(question)) is None
    with store._read() as conn:assert conn.execute('SELECT source FROM question_mappings WHERE mapping_id=?',(mid,)).fetchone()[0].startswith('revoked:')
    assert AnswerResolver(CandidateProfile(profile_id='synthetic'),store=store,country_code='US').resolve_field(BrowserField(field_id='fact',label=question,control='textbox')).answer=='3'


def test_distinct_owned_field_uses_independent_fact_not_another_fields_human_decision(tmp_path):
    from src.db.workflow_store import WorkflowStore
    from src.agents.answer_resolver import AnswerResolver
    from src.agents.application_browser import ResolverAnswerProvider
    from src.workflow.application_preparation import _HumanAnswerProvider
    from src.workflow.domain import CandidateProfile
    from src.workflow.browser_models import BrowserField,PageState
    from test_qualified_experience_reuse import save_answer,_workflow
    store=WorkflowStore(tmp_path/'distinct-fields.sqlite')
    service,_,_=save_answer(store,'a','Enter total months of professional Python experience.','42')
    _workflow(store,'b');service.record_profile_scope('b','synthetic')
    resolver=AnswerResolver(CandidateProfile(profile_id='synthetic'),store=store,country_code='US',workflow_id='b')
    first=BrowserField(field_id='F1',name='F1',label='How many years of professional Python experience?',placeholder='Years',control='textbox',step='any')
    qid=service.record_resolution(workflow_id='b',plan_id='two-fields',field=first,context='P1',resolution=resolver.resolve_field(first))
    service.correct_question(qid,'5',save_for_future_use=False)
    provider=_HumanAnswerProvider(ResolverAnswerProvider(resolver,question_service=service,workflow_id='b'),store,'b');provider.set_page_context('P1')
    assert provider(first,PageState())=='5'
    assert provider(first.model_copy(update={'field_id':'F2','name':'F2'}),PageState())=='3.5'


@pytest.mark.parametrize('text,supported',[
    ('My overall career tenure is ten years.',True),
    ('My overall career tenure is eleven years.',False),
    ('My overall career tenure is ten months.',False),
])
def test_literal_word_quantity_is_not_a_guessed_number_or_unit(text,supported):
    from types import SimpleNamespace
    from src.workflow.contracts import ExperienceFact,RevisionRef
    from src.workflow.passport import qualifier_blockers
    fact=ExperienceFact(fact=RevisionRef(record_id='literal',revision=1),subject='career',quantity=10,unit='years')
    blockers=qualifier_blockers(SimpleNamespace(source_span='',source_quote=text),fact)
    assert (not blockers)==supported


def test_copy_note_cannot_use_a_profile_or_flat_vault_without_future_source_permission(tmp_path):
    from src.db.workflow_store import WorkflowStore
    from src.agents.answer_resolver import AnswerResolver
    from src.agents.answer_vault import VaultAnswer,save_vault_answers
    from src.workflow.domain import CandidateProfile
    from src.workflow.browser_models import BrowserField
    profile=CandidateProfile(profile_id='synthetic',approved_application_answers={'historical_note':'Python duration not established'})
    field=BrowserField(field_id='copy',label='Copy your authorized historical Python-duration note exactly, without interpreting it as a duration.',control='textbox')
    assert AnswerResolver(profile,country_code='US').resolve_field(field).answer is None
    store=WorkflowStore(tmp_path/'note-fallback.sqlite')
    save_vault_answers(store,[VaultAnswer(canonical_key='historical_note',answer='Python duration not established',profile_id='synthetic',country_code='US')])
    assert AnswerResolver(profile,store=store,country_code='US').resolve_field(field).answer is None


def test_remapped_question_returns_the_real_id_that_can_be_revoked(tmp_path):
    from src.db.workflow_store import WorkflowStore
    from src.agents.answer_resolver import save_question_mapping,load_question_mapping,normalize_question,revoke_question_mapping
    store=WorkflowStore(tmp_path/'remapped.sqlite')
    question='Synthetic retained meaning wording'
    save_question_mapping(store,question,'first_name')
    latest=save_question_mapping(store,question,'last_name')
    row=load_question_mapping(store,normalize_question(question))
    assert row['canonical_key']=='last_name' and row['mapping_id']==latest
    assert revoke_question_mapping(store,latest)
    assert load_question_mapping(store,normalize_question(question)) is None

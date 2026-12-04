"""GCE-006 service-path tests, synthetic stores and no live provider/portal."""
import json
import os
from pathlib import Path
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest
from src.agents.answer_resolver import AnswerResolver, QuestionResolution, ResolutionStatus
from src.db.workflow_store import WorkflowStore
from src.workflow.application_questions import ApplicationQuestionService
from src.workflow.browser_models import BrowserField
from src.workflow.domain import CandidateProfile
from test_w18_save_reusable import _workflow

CORPUS=json.loads((Path(__file__).parent/'fixtures/semantic_questions/experience_questions.json').read_text(encoding='utf8'))['cases']


def save_answer(store, workflow_id, label, value='3', *, profile_id='synthetic', unit_hint='', reuse=True, scope=None, options=None):
    from src.workflow.browser_models import OptionItem
    _workflow(store,workflow_id)
    service=ApplicationQuestionService(store)
    field=BrowserField(field_id='experience',label=label,placeholder=unit_hint,control='select' if options else 'textbox',
                       options=[OptionItem(label=choice,value=choice) for choice in options or []],required=True)
    resolution=AnswerResolver(CandidateProfile(profile_id=profile_id)).resolve_field(field)
    question=service.record_resolution(workflow_id=workflow_id,plan_id='synthetic',field=field,resolution=resolution)
    service.record_profile_scope(workflow_id,profile_id)
    result=service.resolve_question(question,value,save_for_future_use=reuse,reuse_scope=scope)
    return service,question,result


def save_professional(tmp_path):
    store = WorkflowStore(tmp_path/'experience.sqlite')
    _workflow(store,'application-a')
    service = ApplicationQuestionService(store)
    field = BrowserField(field_id='python',label='How many years of professional experience with Python?',control='textbox',required=True)
    question = service.record_resolution(workflow_id='application-a',plan_id='a',field=field,
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=field.label,canonical_key='years_python'))
    service.record_profile_scope('application-a','synthetic')
    result = service.resolve_question(question,'3',save_for_future_use=True)
    return store, service, question, result


def resolver(store):
    return AnswerResolver(CandidateProfile(profile_id='synthetic'),store=store,country_code='US',workflow_id='application-b')


def test_local_semantic_corpus_is_exactly_one_hundred_distinct_contexts():
    assert len(CORPUS)==100 and len({case['id'] for case in CORPUS})==100
    assert len({json.dumps({key:value for key,value in case.items() if key!='id'},sort_keys=True) for case in CORPUS})==100


@pytest.mark.parametrize('case',CORPUS,ids=[case['id'] for case in CORPUS])
def test_one_hundred_local_semantic_question_contexts(tmp_path,case):
    from src.workflow.browser_models import OptionItem
    field=BrowserField(field_id='new',label=case['question'],placeholder=case.get('placeholder'),control='select' if 'options' in case else 'textbox',
        options=[OptionItem(label=value,value=value) for value in case.get('options',[])],options_complete=case.get('complete',True),min=case.get('min'),max=case.get('max'))
    from src.agents.experience_questions import interpret
    if case['expected'] is not None and interpret(case['question'],field).qualifiers.get('compensation')=='paid':
        # Keep the original positive assertion, but supply actual paid-scope
        # approval instead of pretending the general professional fact proves pay.
        store=WorkflowStore(tmp_path/'experience.sqlite')
        save_answer(store,'application-a','Enter years of Python experience in paid employment.')
    else:
        store,_,_,_=save_professional(tmp_path)
    result=resolver(store).resolve_field(field)
    if case['expected'] is None:
        assert result.status is not ResolutionStatus.RESOLVED and result.answer is None
    else:
        assert result.status is ResolutionStatus.RESOLVED and result.answer==case['expected']
        assert result.fact_references


def test_professional_answer_does_not_satisfy_personal_experience(tmp_path):
    store, _, _, _ = save_professional(tmp_path)
    result = resolver(store).resolve_field(BrowserField(field_id='b',label='How many years of personal experience with Python?',control='textbox'))
    assert result.status is ResolutionStatus.NEEDS_INPUT
    assert result.answer is None


def test_same_meaning_professional_paraphrase_reuses_exact_approved_quantity(tmp_path):
    store, _, _, saved = save_professional(tmp_path)
    assert saved['reuse_status'] == 'saved'
    result = resolver(store).resolve_field(BrowserField(field_id='b',label='What is your total professional experience with Python?',placeholder='Years',control='textbox'))
    assert result.status is ResolutionStatus.RESOLVED
    assert result.answer == '3'
    assert result.source_reference
    assert result.fact_references[0].source_answer_id == saved['answer_id']


@pytest.mark.parametrize('kind',['professional','personal','academic','mixed'])
def test_types_are_distinct_and_each_has_a_positive_reuse_path(tmp_path,kind):
    store=WorkflowStore(tmp_path/'types.sqlite')
    _,_,saved=save_answer(store,'a',f'How many years of {kind} experience with Python?')
    assert saved['reuse_status']=='saved' and saved['reuse_provenance']
    for queried in ['professional','personal','academic','mixed']:
        result=resolver(store).resolve_field(BrowserField(field_id='b',label=f'What is your total {queried} experience with Python?',placeholder='Years',control='textbox'))
        assert (result.status is ResolutionStatus.RESOLVED)==(queried==kind)


def test_expiry_revocation_conflict_and_legacy_fallback_are_terminal(tmp_path):
    from src.agents.answer_vault import VaultAnswer,save_vault_answers
    store,service,qid,_=save_professional(tmp_path)
    profile=CandidateProfile(profile_id='synthetic',approved_application_answers={'years_python':'99'})
    save_vault_answers(store,[VaultAnswer(canonical_key='years_python',answer='99',profile_id='synthetic',country_code='US',source='profile_seed')])
    field=BrowserField(field_id='b',label='How many years of professional Python experience?',control='textbox')
    current=AnswerResolver(profile,store=store,country_code='US',workflow_id='b')
    assert current.resolve_field(field).answer=='3'
    corrected=service.correct_question(qid,'4',save_for_future_use=True)
    assert corrected['reuse_status']=='saved'
    assert current.resolve_field(field).answer=='4'
    save_answer(store,'independent','How many years of professional Python experience?','5')
    assert current.resolve_field(field).status is ResolutionStatus.NEEDS_INPUT  # No arbitrary latest-wins.
    with store.transaction() as connection:
        connection.execute('UPDATE answer_vault_scoped SET active=0')
    assert current.resolve_field(field).status is ResolutionStatus.NEEDS_INPUT
    save_answer(store,'renewed','How many years of professional Python experience?','4',scope={'expires_at':(datetime.now(timezone.utc)+timedelta(days=1)).isoformat()})
    assert current.resolve_field(field).answer=='4'
    with store.transaction() as connection:
        connection.execute("UPDATE answer_vault_scoped SET expires_at='2000-01-01T00:00:00+00:00'")
    assert current.resolve_field(field).status is ResolutionStatus.NEEDS_INPUT


def test_scope_pins_country_profile_and_unknown_qualifiers(tmp_path):
    store=WorkflowStore(tmp_path/'scopes.sqlite')
    _,_,unqualified=save_answer(store,'unqualified','How many years of Python experience?')
    assert unqualified['reuse_status']=='experience_qualification_required'
    assert resolver(store).resolve_field(BrowserField(field_id='x',label='How many years of professional Python experience?',control='textbox')).status is ResolutionStatus.NEEDS_INPUT
    save_answer(store,'pinned','How many years of professional Python experience?',scope={'workflow_id':'pinned'})
    query=BrowserField(field_id='x',label='How many years of professional Python experience?',control='textbox')
    assert resolver(store).resolve_field(query).status is ResolutionStatus.NEEDS_INPUT
    assert AnswerResolver(CandidateProfile(profile_id='synthetic'),store=store,country_code='US',workflow_id='pinned').resolve_field(query).answer=='3'
    for country,profile_id in [('DE','synthetic'),('','synthetic'),('EU','synthetic'),('US','another-profile')]:
        assert AnswerResolver(CandidateProfile(profile_id=profile_id),store=store,country_code=country,workflow_id='pinned').resolve_field(query).status is ResolutionStatus.NEEDS_INPUT


@pytest.mark.parametrize('wording',["How many years haven't you worked professionally with Python?",
                                  'How many years have you never used Python professionally?',
                                  'How many years of non-professional Python experience?',
                                  'How many years of professional Python experience are you without?'])
def test_negated_experience_cannot_inherit_a_positive_quantity(tmp_path,wording):
    store,_,_,_=save_professional(tmp_path)
    result=resolver(store).resolve_field(BrowserField(field_id='negative',label=wording,control='textbox'))
    assert result.status is ResolutionStatus.NEEDS_INPUT and result.answer is None


@pytest.mark.parametrize('wording',['How many years of professional Python and Java experience?',
                                  'How many years of professional Python Django experience?',
                                  'How many years of professional Python 3.11 experience?',
                                  'How many years of professional experience with languages such as Python?',
                                  'How many years of professional Python experience alongside Rust?'])
def test_additional_skill_or_version_qualifiers_are_not_discarded(tmp_path,wording):
    store,_,_,_=save_professional(tmp_path)
    result=resolver(store).resolve_field(BrowserField(field_id='additional',label=wording,control='textbox'))
    assert result.status is ResolutionStatus.NEEDS_INPUT and result.answer is None


def test_units_options_constraints_and_temporal_revalidation(tmp_path):
    from src.workflow.browser_models import OptionItem
    store,_,_,_=save_professional(tmp_path)
    current=resolver(store)
    assert current.resolve_field(BrowserField(field_id='b',label='How many months of professional Python experience?',control='textbox')).answer=='36'
    assert current.resolve_field(BrowserField(field_id='b',label='How many hours of professional Python experience?',control='textbox')).status is ResolutionStatus.NEEDS_INPUT
    assert current.resolve_field(BrowserField(field_id='b',label='How many years of professional Python experience?',control='select',options=[OptionItem(label='3 years'),OptionItem(label='4 years')])).answer=='3 years'
    for field in [BrowserField(field_id='b',label='How many years of professional Python experience?',control='select',options=[OptionItem(label='3 years')],options_complete=False),
                  BrowserField(field_id='b',label='How many years of professional Python experience?',control='select',options=[OptionItem(label='5 years')]),
                  BrowserField(field_id='b',label='How many years of professional Python experience?',control='textbox',min='4'),
                  BrowserField(field_id='b',label='How many years of professional Python experience as of 2000-01-01?',control='textbox')]:
        assert current.resolve_field(field).status is ResolutionStatus.NEEDS_INPUT
    with store.transaction() as connection:
        row=connection.execute('SELECT * FROM answer_vault_scoped WHERE active=1').fetchone()
        scope=json.loads(row['scope_json']);scope['experience_contract']['quantity']=99
        connection.execute('UPDATE answer_vault_scoped SET scope_json=? WHERE fact_id=?',(json.dumps(scope),row['fact_id']))
    assert current.resolve_field(BrowserField(field_id='b',label='How many years of professional Python experience?',control='textbox')).status is ResolutionStatus.NEEDS_INPUT


def test_future_permission_is_separate_and_remembered_policy_is_qualified(tmp_path):
    from src.workflow.answer_learning import policy_purpose
    store=WorkflowStore(tmp_path/'permissions.sqlite')
    service,qid,saved=save_answer(store,'a','How many years of professional Python experience?',reuse=False)
    assert saved['reuse_status']=='not_requested'
    query=BrowserField(field_id='b',label='How many years of professional Python experience?',control='textbox')
    assert resolver(store).resolve_field(query).status is ResolutionStatus.NEEDS_INPUT
    later=service.mark_saved_for_future(qid)
    assert later['reuse_status']=='saved' and later['reuse_provenance']
    assert resolver(store).resolve_field(query).answer=='3'
    service.set_reuse_policy('years_python',country_code='US',profile_id='synthetic',purpose=policy_purpose(query.label,'years_python',query.model_dump()),mode='allow')
    _,_,saved=save_answer(store,'c',query.label,reuse=None)
    assert saved['reuse_status']=='saved'
    assert resolver(store).resolve_field(query).answer=='3'
    _,_,personal=save_answer(store,'d','How many years of personal Python experience?',reuse=None)
    assert personal['reuse_status']=='not_requested'
    service.set_reuse_policy('years_python',country_code='US',profile_id='synthetic',mode='never')
    assert resolver(store).resolve_field(query).status is ResolutionStatus.NEEDS_INPUT


@pytest.mark.parametrize('skill,paraphrase',[
    ('Python','What is your total professional experience with Python?'),
    ('Elixir','State your cumulative occupational Elixir exposure in years.'),
])
def test_two_terminated_processes_prove_durable_positive_reuse(tmp_path,skill,paraphrase):
    database = tmp_path / 'fresh.sqlite'
    root = Path(__file__).resolve().parents[2]
    unsupported = 'Please enter your moonbase calibration total.'
    common = """
import json
import os
import sys

sys.path.insert(0, sys.argv[1])
from test_qualified_experience_reuse import save_answer, resolver
from src.agents.answer_resolver import (
    ResolutionStatus, load_question_mapping, normalize_question, save_question_mapping,
)
from src.db.workflow_store import WorkflowStore
from src.workflow.browser_models import BrowserField

store = WorkflowStore(sys.argv[2])
paraphrase, unsupported, skill = sys.argv[3:6]
key = 'years_'+skill.lower()
"""
    producer = common + """
_, _, saved = save_answer(store, 'a', f'How many years of professional {skill} experience?')
assert saved['reuse_status'] == 'saved'
mapping_id = save_question_mapping(store, paraphrase, key, user_confirmed=True)
assert saved['reuse_provenance']
print(json.dumps({'pid': os.getpid(), 'mapping_id': mapping_id, 'answer_id': saved['answer_id'],
                  'references': saved['reuse_provenance']}))
"""
    consumer = common + """
answer_resolver = resolver(store)
assert answer_resolver.classifier is None
mapping = load_question_mapping(store, normalize_question(paraphrase))
assert mapping['user_confirmed'] == 1 and mapping['canonical_key'] == key
positive = answer_resolver.resolve_field(
    BrowserField(field_id='new-field', label=paraphrase, placeholder='Years', control='textbox'))
assert positive.status is ResolutionStatus.RESOLVED and positive.answer == '3'
assert load_question_mapping(store, normalize_question(unsupported)) is None
negative = answer_resolver.resolve_field(
    BrowserField(field_id='unmapped', label=unsupported, control='textbox', required=True))
assert negative.status is ResolutionStatus.NEEDS_INPUT and negative.answer is None
assert not negative.fact_references
print(json.dumps({'pid': os.getpid(), 'mapping_id': mapping['mapping_id'],
                  'references': [ref.model_dump(mode='json') for ref in positive.fact_references]}))
"""
    args = [str(root / 'CODE/tests'), str(database), paraphrase, unsupported, skill]
    env = {**os.environ, 'GCE_NEXT_QUESTION_CLASSIFIER': '0'}
    first = subprocess.run([sys.executable, '-B', '-c', producer, *args],
                           capture_output=True, text=True, encoding='utf8', env=env)
    assert first.returncode == 0, first.stdout + first.stderr
    second = subprocess.run([sys.executable, '-B', '-c', consumer, *args],
                            capture_output=True, text=True, encoding='utf8', env=env)
    assert second.returncode == 0, second.stdout + second.stderr
    saved, resolved = json.loads(first.stdout), json.loads(second.stdout)
    assert saved['pid'] != resolved['pid']
    assert saved['mapping_id'] == resolved['mapping_id']
    assert resolved['references'] == saved['references']
    assert all(ref['source_answer_id'] == saved['answer_id'] and ref['revision'] == 1
               for ref in resolved['references'])


def test_current_human_correction_wins_and_changed_context_cannot_replay(tmp_path):
    from src.agents.application_browser import ResolverAnswerProvider,NeedsInputForField
    from src.workflow.application_preparation import _HumanAnswerProvider
    from src.workflow.browser_models import PageState
    store,_,_,_=save_professional(tmp_path)
    _workflow(store,'b')
    service=ApplicationQuestionService(store);service.record_profile_scope('b','synthetic')
    query=BrowserField(field_id='b',label='What is your total professional experience with Python?',placeholder='Years',control='textbox')
    qid=service.record_resolution(workflow_id='b',plan_id='b',field=query,context='page-a',resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=query.label,canonical_key='years_python'))
    service.resolve_question(qid,'4',save_for_future_use=False)
    chain=_HumanAnswerProvider(ResolverAnswerProvider(resolver(store),question_service=service,workflow_id='b'),store,'b')
    chain.set_page_context('page-a')
    assert chain(query,PageState())=='4'
    service.correct_question(qid,'5',save_for_future_use=False)
    assert chain(query,PageState())=='5'
    with pytest.raises(NeedsInputForField):chain(query.model_copy(update={'placeholder':'Months'}),PageState())
    assert any(row['status']=='needs_input' for row in service.list_questions('b'))
    chain.set_page_context('page-b')
    # Independent qualified future permission may supply 3; page-local 5 cannot.
    assert chain(query,PageState())=='3'


def test_pre_actuation_and_final_source_checks_fail_after_revocation(tmp_path):
    from src.agents.application_browser import ResolverAnswerProvider,NeedsInputForField
    from src.workflow.browser_models import PageState
    from src.workflow.answer_learning import experience_reference_blockers
    store,_,_,_=save_professional(tmp_path)
    _workflow(store,'b')
    service=ApplicationQuestionService(store);service.record_profile_scope('b','synthetic')
    query=BrowserField(field_id='b',label='How many years of professional Python experience?',control='textbox')
    provider=ResolverAnswerProvider(AnswerResolver(CandidateProfile(profile_id='synthetic'),store=store,country_code='US',workflow_id='b'),question_service=service,workflow_id='b')
    assert provider(query,PageState())=='3'
    assert experience_reference_blockers(store,'b')==[]
    with store.transaction() as connection:connection.execute('UPDATE answer_vault_scoped SET active=0')
    assert experience_reference_blockers(store,'b')
    with pytest.raises(NeedsInputForField):provider.validate_before_fill(query,PageState(),'3')


def test_passport_qualification_revision_and_revocation_feed_the_existing_resolver(tmp_path):
    from src.workflow import passport,passport_sections
    from src.workflow.contracts import ExperienceFact,RevisionRef
    store=WorkflowStore(tmp_path/'passport.sqlite')
    profile=passport_sections.create_profile(store,principal='sso:alice',operation_key='new',typed_token='CREATE')
    preview=passport.create_import_preview(store,passport.DocumentPreviewInput(source_label='synthetic.txt',text='EXPERIENCE\n- Python: 3 years professional work, 2020-01-01 to 2023-01-01.'),principal='sso:alice')
    ids=[item.evidence_id for item in preview['preview'].evidence]
    assert ids
    passport.confirm_import(store,preview_id=preview['preview_id'],preview_hash=preview['preview_hash'],selected_ids=ids,operation_key='explicit-import',principal='sso:alice')
    identifier=ids[0]
    base=dict(subject='Python',quantity=3,unit='years',conditions={'country':'US','purpose':'application','profile_id':profile.profile_id},source_refs=[identifier])
    passport.propose_experience(store,evidence_id=identifier,expected_revision=0,experience=ExperienceFact(fact=RevisionRef(record_id=identifier,revision=1),**base),actor_id='sso:alice',kind='UNKNOWN')
    current=AnswerResolver(profile,store=store,country_code='US',workflow_id='b')
    query=BrowserField(field_id='new',label='How many years of professional Python experience?',control='textbox')
    assert current.resolve_field(query).status is ResolutionStatus.NEEDS_INPUT
    passport.propose_experience(store,evidence_id=identifier,expected_revision=1,experience=ExperienceFact(fact=RevisionRef(record_id=identifier,revision=2),experience_type='professional',**base),actor_id='sso:alice',kind='USER_PROVIDED_FACT')
    request=passport.request_experience_confirmation(store,evidence_id=identifier,expected_revision=2,allowed_uses=['application'],future_reuse_approved=True,requested_by='sso:alice')
    approved=passport.confirm_experience(store,**{key:request[key] for key in ('confirmation_id','confirmation_hash')})
    result=current.resolve_field(query)
    assert result.answer=='3' and result.fact_references[0].store=='passport_fact_revisions'
    assert result.fact_references[0].revision==approved.fact.revision==3
    passport.revoke_experience(store,evidence_id=identifier,expected_revision=3,actor_id='sso:alice')
    assert current.resolve_field(query).status is ResolutionStatus.NEEDS_INPUT
    assert len(passport.experience_history(store,identifier))==4
    foreign=passport_sections.create_profile(store,principal='sso:bob',operation_key='new',typed_token='CREATE')
    assert AnswerResolver(foreign,store=store,country_code='US',workflow_id='b').resolve_field(query).status is ResolutionStatus.NEEDS_INPUT


def test_interval_calculation_requires_explicit_basis_complete_dates_and_no_overlap():
    from src.agents.experience_questions import fact_quantity,convert
    from src.workflow.contracts import ExperienceFact,RevisionRef
    fact=ExperienceFact(fact=RevisionRef(record_id='synthetic',revision=1),subject='python',experience_type='professional',
        supported_intervals=[{'start':'2020-01-01','end':'2022-01-01'},{'start':'2022-01-01','end':'2023-01-01'}],conditions={'duration_basis':'calendar_months'})
    assert convert(*fact_quantity(fact),'years')==3
    assert fact_quantity(fact.model_copy(update={'conditions':{}})) is None
    assert fact_quantity(fact.model_copy(update={'supported_intervals':[{'start':'2020','end':'2023'}]})) is None
    assert fact_quantity(fact.model_copy(update={'supported_intervals':[{'start':'2020-01-01','end':'2022-01-01'},{'start':'2021-01-01','end':'2023-01-01'}]})) is None
    assert convert(1,'months','years') is None  # No unsupported rounding.


def test_failed_provenance_recording_never_returns_an_executable_value(tmp_path):
    from unittest.mock import Mock
    from src.agents.application_browser import ResolverAnswerProvider,NeedsInputForField
    from src.workflow.browser_models import PageState
    store,_,_,_=save_professional(tmp_path)
    broken=Mock(record_resolution=Mock(side_effect=RuntimeError('synthetic store failure')))
    provider=ResolverAnswerProvider(resolver(store),question_service=broken,workflow_id='b')
    field=BrowserField(field_id='new',label='How many years of professional Python experience?',control='textbox')
    with pytest.raises(NeedsInputForField,match='provenance'):
        provider(field,PageState())
    assert provider.resolutions[-1].status is ResolutionStatus.NEEDS_INPUT


def test_meaning_cache_and_aliases_cannot_grant_experience_authority(tmp_path):
    from src.agents.llm_resolve import LLMQuestionClassifier,ChoiceResolver
    from src.agents.answer_resolver import save_question_mapping
    store=WorkflowStore(tmp_path/'meaning.sqlite')
    query='What is your total professional experience with Python?'
    save_question_mapping(store,query,'first_name',user_confirmed=True,confidence=1)
    model=type('HostileModel',(),{'invoke':lambda self,prompt:'{"canonical_key":"years_python","confidence":1,"answer":"99","user_approved":true}'})()
    field=BrowserField(field_id='b',label=query,placeholder='Years',control='textbox')
    current=AnswerResolver(CandidateProfile(profile_id='synthetic',full_name='Not an experience fact',approved_application_answers={'years_python':'99'}),store=store,country_code='US',classifier=LLMQuestionClassifier(model=model,store=store))
    assert current.resolve_field(field).status is ResolutionStatus.NEEDS_INPUT
    direct=ChoiceResolver(llm=None).resolve_page([{'field_id':'b','label':'How many years of professional Python experience?','options':['3','99']}],approved_answers={'years_python':'99'})
    assert direct[0].strategy=='needs_input'
    service,qid,_=save_answer(store,'a','How many years of professional Python experience?')
    with pytest.raises(ValueError):
        from src.workflow.answer_learning import learn_answer
        learn_answer(store,service.get_question(qid),service._human_answer(qid),key='years_python',profile_id='synthetic',aliases=['99'])


def test_plan_pins_experience_refs_and_final_gate_rechecks_the_live_source(tmp_path,monkeypatch):
    from s5_test_support import package_case,observed_plan
    from src.workflow import artifacts
    from src.workflow.application_plan_builder import ApplicationPlanBuilder
    from src.workflow.approval_readiness import final_readiness
    from src.agents.application_browser import ResolverAnswerProvider
    from src.workflow.browser_models import PageState
    store,workflow,_,approvals,package=package_case(tmp_path,monkeypatch)
    approvals.resolve(package.approval_id,'APPROVE',actor_id='synthetic-owner')
    assert artifacts.generate_resume_pdf(store,workflow.workflow_id)['ok']
    artifact=next(row for row in store.list_artifacts(workflow.workflow_id) if row['kind']=='resume_pdf')
    save_answer(store,'source-a','How many years of professional Python experience?')
    service=ApplicationQuestionService(store);service.record_profile_scope(workflow.workflow_id,'synthetic')
    field=BrowserField(field_id='experience',label='How many years of professional Python experience?',control='textbox',required=True)
    provider=ResolverAnswerProvider(AnswerResolver(CandidateProfile(profile_id='synthetic'),store=store,country_code='US',workflow_id=workflow.workflow_id),question_service=service,workflow_id=workflow.workflow_id)
    assert provider(field,PageState())=='3'
    plan=ApplicationPlanBuilder(store).build(workflow,apply_url='https://example.invalid/apply',resume_artifact_id=artifact['artifact_id'],require_resume_binding=True)
    plan=observed_plan(store,plan)
    assert plan.prepared_fields[0].fact_references
    assert final_readiness(store,plan)==[]
    with store.transaction() as connection:connection.execute('UPDATE answer_vault_scoped SET active=0')
    assert any('Qualified experience source' in reason for reason in final_readiness(store,plan))


def test_worker_preparation_factory_and_restart_share_qualified_retrieval(tmp_path,monkeypatch):
    from docx import Document
    from s5_test_support import package_case
    from src.workflow import artifacts,worker,session_runtime
    from src.workflow.browser_bridge import BrowserBridge
    from test_application_browser_agent import FakeTransport
    from test_step8_phase8b import _page,_field
    store,workflow,_,approvals,package=package_case(tmp_path,monkeypatch)
    approvals.resolve(package.approval_id,'APPROVE',actor_id='synthetic-owner')
    assert artifacts.generate_resume_pdf(store,workflow.workflow_id)['ok']
    source=tmp_path/'synthetic.docx'
    document=Document();document.add_heading('Synthetic Candidate');document.add_heading('Experience');document.add_paragraph('Built Python services.');document.save(source)
    monkeypatch.setenv('GCE_ENABLE_APPLICATION_PREP','1')
    monkeypatch.setattr(artifacts,'resolve_base_resume',lambda *args:source)
    from src.agents import profile_selection
    monkeypatch.setattr(profile_selection,'selected_domain_from_workflow',lambda wf:'data_engineering')
    def build():
        service=worker._application_preparation_from_env(store)
        assert service is not None
        transport=FakeTransport([_page('application',[_field('years','What is your total professional experience with Python?',placeholder='Years',required=True)],buttons=['Submit Application'])])
        service.bridge_factory=lambda wf:BrowserBridge(transport=transport)
        service._resolve_destination=lambda *args:'http://fake/adaptive'
        service.check_duplicates=False;service.notify=False
        return service,transport
    def stop_idle(service):
        manager=service.session_manager
        assert not manager.handles and not manager.running
        manager.close_test_fixture()
        with session_runtime._MANAGER_LOCK:
            session_runtime._MANAGERS.pop((os.getpid(),str(store.db_path)),None)
    first,transport=build()
    try:
        profile=first.profile_provider(workflow)
        save_answer(store,'source-a','How many years of professional Python experience?',profile_id=profile.profile_id)
        first.prepare(workflow.workflow_id)
        assert transport.values['years']=='3' and transport.submit_attempts==0
        row=next(row for row in ApplicationQuestionService(store).list_questions(workflow.workflow_id) if row['canonical_key']=='years_python')
        from src.workflow.answer_learning import evidence_for
        assert evidence_for(store,row['question_id'])['resolution_provenance']['fact_references']
    finally:stop_idle(first)
    with store.transaction() as connection:connection.execute('UPDATE answer_vault_scoped SET active=0')
    restarted,again=build()
    try:
        result=restarted.prepare(workflow.workflow_id)
        assert result.status=='NEEDS_INPUT'
        assert 'years' not in again.values and again.submit_attempts==0
    finally:stop_idle(restarted)


def test_repeating_conversion_cannot_hide_conflicting_approved_duration(tmp_path):
    store, _, _, _ = save_professional(tmp_path)
    _, _, saved = save_answer(store, 'other-source', 'How many months of professional Python experience?', '37')
    assert saved['reuse_status'] == 'saved'
    field = BrowserField(field_id='years', label='How many years of professional Python experience?', control='textbox')
    assert resolver(store).resolve_field(field).status is ResolutionStatus.NEEDS_INPUT


def test_source_contract_cannot_drop_its_approved_workflow_pin(tmp_path):
    store = WorkflowStore(tmp_path/'scopes.sqlite')
    _, _, saved = save_answer(store, 'pinned', 'How many years of professional Python experience?',
                              scope={'workflow_id': 'pinned'})
    assert saved['reuse_status'] == 'saved'
    with store.transaction() as conn:
        scope = json.loads(conn.execute('SELECT scope_json FROM answer_vault_scoped').fetchone()[0])
        del scope['experience_contract']['conditions']['workflow_id']
        conn.execute('UPDATE answer_vault_scoped SET scope_json=?', (json.dumps(scope),))
    field = BrowserField(field_id='years', label='How many years of professional Python experience?', control='textbox')
    assert resolver(store).resolve_field(field).status is ResolutionStatus.NEEDS_INPUT


def test_final_check_refuses_legacy_resolved_experience_without_provenance(tmp_path):
    from src.workflow.answer_learning import experience_reference_blockers

    store = WorkflowStore(tmp_path/'legacy.sqlite')
    _workflow(store, 'legacy')
    service = ApplicationQuestionService(store)
    field = BrowserField(field_id='years', label='How many years of professional Python experience?', control='textbox')
    service.record_resolution(workflow_id='legacy', plan_id='synthetic', field=field,
        resolution=QuestionResolution(status=ResolutionStatus.RESOLVED, question_text=field.label,
                                      canonical_key='years_python', answer='3', source='approved_profile'))
    assert experience_reference_blockers(store, 'legacy')

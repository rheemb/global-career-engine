"""Phase 3 learning through real services; synthetic stores only, no portal/model."""
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import pytest

from src.agents.answer_resolver import AnswerResolver, QuestionResolution, ResolutionStatus
from src.agents.llm_resolve import LLMQuestionClassifier
from src.db.workflow_store import WorkflowStore
from src.workflow.application_questions import ApplicationQuestionError, ApplicationQuestionService, page_anchor_key
from src.workflow.browser_models import BrowserField, OptionItem, PageState
from src.workflow.domain import CandidateProfile
from test_w18_save_reusable import _workflow


def field(label='How did you hear about us?', options=('Board A', 'Board B'), **kw):
    values=dict(field_id='observed', label=label, control='select', required=True,
                name='source', options=[OptionItem(value=o,label=o) for o in options])
    values.update(kw)
    return BrowserField(**values)


def setup_question(tmp_path, *, key='how_heard', observed=None, context='page-a'):
    store=WorkflowStore(tmp_path/'learning.sqlite')
    _workflow(store,'origin')
    service=ApplicationQuestionService(store)
    observed=observed or field()
    qid=service.record_resolution(workflow_id='origin',plan_id='prep',field=observed,context=context,
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=observed.label,
            canonical_key=key,options=[o.label for o in observed.options],options_complete=observed.options_complete))
    service.record_page_anchor('origin',context,page_anchor_key('https://jobs.ashbyhq.com/acme/123/application','', 'Application Questions'))
    return store,service,qid


def resolver(store, country='US'):
    return AnswerResolver(CandidateProfile(profile_id='synthetic'),store=store,country_code=country,
                          classifier=Mock(classify=Mock(side_effect=AssertionError('unexpected model call'))))


def test_explicit_save_keeps_country_and_does_not_export_to_another_market(tmp_path):
    store,service,qid=setup_question(tmp_path)
    service.resolve_question(qid,'Board A',save_for_future_use=True)
    assert resolver(store).resolve_field(field()).answer=='Board A'
    assert resolver(store,'DE').resolve_field(field()).status is not ResolutionStatus.RESOLVED


def test_category_permission_remembers_without_reasking_and_explicit_no_wins(tmp_path):
    store,service,qid=setup_question(tmp_path)
    service.set_reuse_policy('how_heard',country_code='US',mode='allow')
    result=service.resolve_question(qid,'Board A')
    assert result['reuse_status']=='saved'
    assert resolver(store).resolve_field(field('Where did you hear about us?')).answer=='Board A'
    _workflow(store,'another')
    other=service.record_resolution(workflow_id='another',plan_id='prep',field=field(),
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=field().label,
            canonical_key='how_heard',options=['Board A','Board B']))
    service.resolve_question(other,'Board B',save_for_future_use=False)
    assert resolver(store).resolve_field(field()).answer=='Board A'


def test_approved_scoped_fact_and_alias_survive_a_fresh_process_without_model(tmp_path):
    store,service,qid=setup_question(tmp_path)
    service.resolve_question(qid,'Board A',save_for_future_use=True,approved_aliases=['Board A Careers'])
    code="""
import sys
from src.db.workflow_store import WorkflowStore
from src.agents.answer_resolver import AnswerResolver,ResolutionStatus
from src.workflow.domain import CandidateProfile
from src.workflow.browser_models import BrowserField,OptionItem
s=WorkflowStore(sys.argv[1])
class NoModel:
 def classify(self,*a,**k): raise AssertionError('model must not be called')
q=BrowserField(field_id='fresh-id',label='Where did you hear about us?',control='select',
 options=[OptionItem(label='Board A Careers',value='Board A Careers'),OptionItem(label='Other',value='Other')])
r=AnswerResolver(CandidateProfile(profile_id='synthetic'),store=s,country_code='US',classifier=NoModel()).resolve_field(q)
assert r.status is ResolutionStatus.RESOLVED and r.answer=='Board A Careers',r
print('fresh scoped fact replay passed')
"""
    run=subprocess.run([sys.executable,'-c',code,str(store.db_path)],capture_output=True,text=True,
                       env={**os.environ,'GCE_CHOICE_RESOLVER':'0','GCE_QUESTION_CLASSIFIER':'0'})
    assert run.returncode==0,run.stdout+run.stderr


def test_sensitive_category_permission_requires_deliberate_authority(tmp_path):
    _,service,_=setup_question(tmp_path)
    with pytest.raises(ApplicationQuestionError):
        service.set_reuse_policy('race_ethnicity',country_code='US',mode='allow')


def test_profile_category_permission_is_used_by_ui_and_omitted_save_flags(tmp_path):
    observed=field('Please select your gender.',('Male','Decline'),name='gender')
    store,service,qid=setup_question(tmp_path,key='gender',observed=observed)
    service.record_profile_scope('origin','candidate-a')
    service.set_reuse_policy('gender',country_code='US',profile_id='candidate-a',mode='allow',sensitive_authorized=True)
    from src.workflow.answer_learning import question_reuse_policy
    assert question_reuse_policy(store,service.get_question(qid))['default_save'] is True
    result=service.resolve_question(qid,'Male')  # UI need not ask the already answered reuse preference again.
    assert result['reuse_status']=='saved'
    known=AnswerResolver(CandidateProfile(profile_id='candidate-a'),store=store,country_code='US')
    assert known.resolve_field(observed).answer=='Male'
    other=AnswerResolver(CandidateProfile(profile_id='candidate-b'),store=store,country_code='US')
    assert other.resolve_field(observed).status is not ResolutionStatus.RESOLVED


def test_government_scopes_are_exact_and_legacy_scalar_never_becomes_authority(tmp_path):
    q=field('Are you currently a government official in the United States?',('Yes','No'),name='government')
    store,service,qid=setup_question(tmp_path,key='government_connections',observed=q)
    service.resolve_question(qid,'No',save_for_future_use=True)
    assert resolver(store).resolve_field(q).answer=='No'
    for question,country in [
        ('Are you currently a government official in Germany?','US'),
        ('Are your immediate family members currently government officials in the United States?','US'),
        ('Have you ever been a government official in the United States?','US'),
        ('Are you not currently a government official in the United States?','US'),
        (q.label,'DE'),
    ]:
        assert resolver(store,country).resolve_field(field(question,('Yes','No'),name='government')).status is not ResolutionStatus.RESOLVED


@pytest.mark.parametrize('jurisdiction',['non-US','non-U.S.'])
def test_numbered_foreign_government_answer_reuses_only_its_actual_subject_time_and_jurisdiction(tmp_path,jurisdiction):
    from src.workflow.answer_learning import semantic_scope
    question=f'7. Are you currently or have you previously been a {jurisdiction} government official?'
    q=field(question,('Yes','No'),name='government')
    store,service,qid=setup_question(tmp_path,key='government_connections',observed=q)
    result=service.resolve_question(qid,'No',save_for_future_use=True)
    assert result['reuse_status']=='saved'
    scope=semantic_scope(question,'government_connections')
    assert scope['jurisdiction']=='foreign'
    assert scope['time']=='current_or_past'
    assert resolver(store).resolve_field(field(question.removeprefix('7. '),('Yes','No'),name='government')).answer=='No'
    for other in ['Are you currently a US government official?',
                  'Are you currently a non-US government official?',
                  'Are your immediate family members currently or have they previously been non-US government officials?']:
        assert resolver(store).resolve_field(field(other,('Yes','No'),name='government')).status is not ResolutionStatus.RESOLVED


def test_close_personal_government_relationship_is_not_only_immediate_family():
    from src.workflow.answer_learning import semantic_scope
    scope=semantic_scope('8. Are you an immediate family member of, or do you hold a close personal relationship with, a non-US government official?',
                         'government_connections')
    assert scope['subject']=='immediate_family_or_close_personal_relationship'
    assert scope['jurisdiction']=='foreign'


def test_temporal_reuse_needs_a_live_expiry_and_does_not_leave_global_fallback(tmp_path):
    q=field('Visa expiration date',(),control='textbox',name='visa-expiry')
    store,service,qid=setup_question(tmp_path,key='visa_expiration_date',observed=q)
    result=service.resolve_question(qid,'2027-01-01',save_for_future_use=True,
                                    reuse_scope={'expires_at':'2020-01-01T00:00:00+00:00'})
    assert result['reuse_status']!='saved'
    assert resolver(store).resolve_field(q).status is not ResolutionStatus.RESOLVED


def test_correction_supersedes_active_fact_aliases_but_keeps_human_history(tmp_path):
    store,service,qid=setup_question(tmp_path)
    service.resolve_question(qid,'Board A',save_for_future_use=True,approved_aliases=['Board A Careers'])
    corrected=service.correct_question(qid,'Board B',save_for_future_use=True)
    assert corrected['question_id']!=qid
    assert service.get_question(qid)['status']=='superseded'
    assert json.loads(service._human_answer(qid)['value_json'])=='Board A'
    assert resolver(store).resolve_field(field()).answer=='Board B'
    assert resolver(store).resolve_field(field(options=('Board A Careers','Other'))).status is not ResolutionStatus.RESOLVED


def test_model_meaning_cache_is_durable_and_does_not_save_a_fact(tmp_path):
    store,service,_=setup_question(tmp_path)
    q=field('How was this vacancy brought to your attention?')
    with patch('src.agents.llm.invoke_structured',return_value={'canonical_key':'how_heard','confidence':0.95}) as model:
        first=LLMQuestionClassifier(model=object(),store=store,country_code='US')
        assert first.classify_for_field(q.label,allowed_keys=['how_heard'],field=q)==('how_heard',0.95)
        second=LLMQuestionClassifier(model=object(),store=store,country_code='US')
        assert second.classify_for_field(q.label,allowed_keys=['how_heard'],field=q)==('how_heard',0.95)
        assert model.call_count==1
        foreign=LLMQuestionClassifier(model=object(),store=store,country_code='DE')
        foreign.classify_for_field(q.label,allowed_keys=['how_heard'],field=q)
        assert model.call_count==2
    assert resolver(store).resolve_field(field()).status is not ResolutionStatus.RESOLVED


class NativeBridge:
    def __init__(self, value='Board A', session='before-save', options=('Board A','Board B')):
        self.observed=field(options=options,value=value)
        self.session=session
    def page_state(self):
        return PageState(url='https://jobs.ashbyhq.com/acme/123/application',
                         headings=['Application Questions'],active_headings=['Application Questions'],fingerprint=self.session)
    def list_fields(self): return [self.observed]
    def session_info(self): return {'session_id':self.session}


def test_native_prefill_capture_does_not_approve_or_learn_without_confirmed_authorship(tmp_path):
    store,service,qid=setup_question(tmp_path)
    candidate=service.capture_native_candidate(qid,NativeBridge(),context='page-a')
    assert service._human_answer(qid) is None
    assert resolver(store).resolve_field(field()).status is not ResolutionStatus.RESOLVED
    with pytest.raises(ApplicationQuestionError):
        service.approve_native_candidate(candidate['candidate_id'],NativeBridge(session='fresh-reopen'),
            operator_confirmed_input=False,saved_readback=True,save_for_future_use=True)


def test_native_approval_requires_fresh_saved_readback_and_unchanged_owned_value(tmp_path):
    store,service,qid=setup_question(tmp_path)
    candidate=service.capture_native_candidate(qid,NativeBridge(),context='page-a',operator_confirmed_input=True)
    for bridge,saved in [(NativeBridge(),True),(NativeBridge(session='fresh'),False),
                         (NativeBridge('Board B','fresh'),True)]:
        with pytest.raises(ApplicationQuestionError):
            service.approve_native_candidate(candidate['candidate_id'],bridge,
                operator_confirmed_input=True,saved_readback=saved,save_for_future_use=True)
    assert service._human_answer(qid) is None
    result=service.approve_native_candidate(candidate['candidate_id'],NativeBridge(session='fresh'),
        operator_confirmed_input=True,saved_readback=True,save_for_future_use=True)
    assert result['status']=='resolved'
    assert resolver(store).resolve_field(field()).answer=='Board A'
    with store.transaction() as conn:
        saved=conn.execute('SELECT evidence_json,authorship_confirmed FROM native_answer_candidates WHERE candidate_id=?',
                          (candidate['candidate_id'],)).fetchone()
    assert saved['authorship_confirmed']==1
    assert json.loads(saved['evidence_json'])['approval']['readback']['session_id']=='fresh'


def test_changed_or_incomplete_native_options_remain_options_problem_not_missing_fact(tmp_path):
    _,service,qid=setup_question(tmp_path)
    bridge=NativeBridge()
    bridge.observed=bridge.observed.model_copy(update={'options_complete':False})
    with pytest.raises(ApplicationQuestionError,match='options'):
        service.capture_native_candidate(qid,bridge,context='page-a',operator_confirmed_input=True)


def test_reuse_policy_revocation_blocks_old_fact_and_new_save_intent(tmp_path):
    store,service,qid=setup_question(tmp_path)
    service.resolve_question(qid,'Board A',save_for_future_use=True)
    service.set_reuse_policy('how_heard',country_code='US',mode='never')
    assert resolver(store).resolve_field(field()).status is not ResolutionStatus.RESOLVED
    corrected=service.correct_question(qid,'Board B',save_for_future_use=True)
    assert corrected['reuse_status']!='saved'


def test_scoped_need_cannot_be_bypassed_by_stale_profile_and_page_formatter(tmp_path):
    from src.agents.application_browser import ResolverAnswerProvider,NeedsInputForField
    from src.agents.llm_resolve import ChoiceResolver
    store,service,qid=setup_question(tmp_path)
    service.resolve_question(qid,'Board A',save_for_future_use=True)
    profile=CandidateProfile(profile_id='synthetic',approved_application_answers={'how_heard':'Board A'})
    provider=ResolverAnswerProvider(AnswerResolver(profile,store=store,country_code='DE'),
        page_resolver=ChoiceResolver(llm=None),job_country='DE')
    provider.prepare_page([field()],None)
    with pytest.raises(NeedsInputForField):
        provider(field(),None)


@pytest.mark.parametrize('change', ['origin','page','ownership','options'])
def test_native_candidate_cannot_be_approved_on_another_origin_page_or_control(tmp_path,change):
    _,service,qid=setup_question(tmp_path)
    capture=service.capture_native_candidate(qid,NativeBridge(),context='page-a',operator_confirmed_input=True)
    bridge=NativeBridge(session='reopen')
    if change in {'origin','page'}:
        old=bridge.page_state()
        bridge.page_state=lambda: old.model_copy(update={'url':'https://foreign.example/acme/123/application'}) if change=='origin' else old.model_copy(update={'active_headings':['Another Questionnaire']})
    elif change=='ownership':
        bridge.observed=bridge.observed.model_copy(update={'name':'other-control'})
    else:
        bridge.observed=field(value='Board A',options=('Board A','Something new'))
    with pytest.raises(ApplicationQuestionError):
        service.approve_native_candidate(capture['candidate_id'],bridge,
            operator_confirmed_input=True,saved_readback=True,save_for_future_use=True)


def test_native_capture_cannot_turn_an_unrelated_prefilled_origin_into_an_answer(tmp_path):
    _,service,qid=setup_question(tmp_path)
    bridge=NativeBridge()
    original=bridge.page_state()
    bridge.page_state=lambda: original.model_copy(update={'url':'https://unrelated.example/other/application'})
    with pytest.raises(ApplicationQuestionError):
        service.capture_native_candidate(qid,bridge,context='page-a',operator_confirmed_input=True)


def test_native_candidate_cannot_overwrite_a_later_human_answer(tmp_path):
    _,service,qid=setup_question(tmp_path)
    capture=service.capture_native_candidate(qid,NativeBridge(),context='page-a',operator_confirmed_input=True)
    service.resolve_question(qid,'Board B')
    with pytest.raises(ApplicationQuestionError):
        service.approve_native_candidate(capture['candidate_id'],NativeBridge(session='reopen'),
            operator_confirmed_input=True,saved_readback=True,save_for_future_use=True)
    assert json.loads(service._human_answer(qid)['value_json'])=='Board B'


def test_incomplete_learned_options_are_not_reported_as_a_missing_fact(tmp_path):
    store,service,qid=setup_question(tmp_path)
    service.resolve_question(qid,'Board A',save_for_future_use=True)
    result=resolver(store).resolve_field(field(options_complete=False))
    assert result.status is not ResolutionStatus.RESOLVED
    assert 'options' in result.reason and 'no approved answer' not in result.reason


def test_meaning_failure_is_cached_but_options_and_policy_changes_invalidate_it(tmp_path):
    store,_,_=setup_question(tmp_path)
    q=field('How was this vacancy brought to your attention?')
    with patch('src.agents.llm.invoke_structured',side_effect=RuntimeError('synthetic model unavailable')) as model:
        for _ in range(2):
            assert LLMQuestionClassifier(model=object(),store=store,country_code='US').classify_for_field(
                q.label,allowed_keys=['how_heard'],field=q)==('',0.0)
        assert model.call_count==1
        changed=q.model_copy(update={'options':[OptionItem(label='New',value='New')]})
        LLMQuestionClassifier(model=object(),store=store,country_code='US').classify_for_field(q.label,allowed_keys=['how_heard'],field=changed)
        LLMQuestionClassifier(model=object(),store=store,country_code='US',cache_namespace='new-policy').classify_for_field(q.label,allowed_keys=['how_heard'],field=q)
        assert model.call_count==3


@pytest.mark.parametrize('question',[
    'Are you legally authorized to work for a United States government agency?',
    'Are you willing to work for a United States government agency?',
    'Do you have experience working with a United States government agency?',
])
def test_scoped_government_fact_cannot_answer_another_government_related_intent(tmp_path,question):
    q=field('Are you currently a government official in the United States?',('Yes','No'),name='government')
    store,service,qid=setup_question(tmp_path,key='government_connections',observed=q)
    service.resolve_question(qid,'No',save_for_future_use=True)
    assert resolver(store).resolve_field(field(question,('Yes','No'),name='government')).status is not ResolutionStatus.RESOLVED


def test_needs_input_reflects_remembered_permission_without_reprompting(tmp_path):
    from src.workflow.ui_data import needs_input_payload
    _,service,qid=setup_question(tmp_path,key='gender',observed=field('Gender',('Male','Other')))
    service.set_reuse_policy('gender',country_code='US',mode='allow',sensitive_authorized=True)
    card=next(q for q in needs_input_payload(service.store)['questions'] if q['question_id']==qid)
    assert card['save_policy']['default_save'] is True
    service.set_reuse_policy('gender',country_code='US',mode='never')
    card=next(q for q in needs_input_payload(service.store)['questions'] if q['question_id']==qid)
    assert card['save_policy']['allow_save'] is False


def test_native_named_control_label_change_does_not_grant_old_question_approval(tmp_path):
    _,service,qid=setup_question(tmp_path)
    capture=service.capture_native_candidate(qid,NativeBridge(),context='page-a',operator_confirmed_input=True)
    bridge=NativeBridge(session='reopened')
    bridge.observed=bridge.observed.model_copy(update={'label':'Do you certify your application is complete?'})
    with pytest.raises(ApplicationQuestionError):
        service.approve_native_candidate(capture['candidate_id'],bridge,
            operator_confirmed_input=True,saved_readback=True)


def test_native_capture_never_learns_from_an_authentication_dialog(tmp_path):
    _,service,qid=setup_question(tmp_path)
    bridge=NativeBridge()
    bridge.list_fields=lambda: [bridge.observed,BrowserField(field_id='password',label='Password',control='textbox',input_type='password')]
    with pytest.raises(ApplicationQuestionError):
        service.capture_native_candidate(qid,bridge,context='page-a',operator_confirmed_input=True)


def test_native_closed_custom_dropdown_observes_owned_options_without_writing(tmp_path):
    _,service,qid=setup_question(tmp_path,observed=field(control='combobox'))
    bridge=NativeBridge()
    bridge.observed=field(control='combobox',value='Board A',options=())
    bridge.field_options_snapshot=Mock(return_value={'options':['Board A','Board B'],'complete':True})
    capture=service.capture_native_candidate(qid,bridge,context='page-a',operator_confirmed_input=True)
    assert capture['status']=='candidate'
    bridge.field_options_snapshot.assert_called_once()


def test_later_explicit_alias_approval_preserves_fact_and_alias_history(tmp_path):
    store,service,qid=setup_question(tmp_path)
    service.resolve_question(qid,'Board A',save_for_future_use=True)
    result=service.mark_saved_for_future(qid,approved_aliases=['Board A Careers'])
    assert result['reuse_status']=='saved'
    assert resolver(store).resolve_field(field(options=('Board A Careers','Other'))).answer=='Board A Careers'
    with store.transaction() as conn:
        facts=conn.execute('SELECT active FROM answer_vault_scoped').fetchall()
    assert sorted(r['active'] for r in facts)==[0,1]


def test_meaning_reuse_through_real_resolver_survives_fresh_python_process(tmp_path):
    store,service,qid=setup_question(tmp_path)
    service.resolve_question(qid,'Board A',save_for_future_use=True)
    unknown=field('How was this vacancy brought to your attention?')
    with patch('src.agents.llm.invoke_structured',return_value={'canonical_key':'how_heard','confidence':0.95}) as model:
        first=AnswerResolver(CandidateProfile(profile_id='synthetic'),store=store,country_code='US',
            classifier=LLMQuestionClassifier(model=object(),store=store,country_code='US'))
        assert first.resolve_field(unknown).answer=='Board A'
        assert model.call_count==1
    code="""
import sys
from unittest.mock import patch
from src.db.workflow_store import WorkflowStore
from src.agents.answer_resolver import AnswerResolver
from src.agents.llm_resolve import LLMQuestionClassifier
from src.workflow.domain import CandidateProfile
from src.workflow.browser_models import BrowserField,OptionItem
s=WorkflowStore(sys.argv[1])
c=LLMQuestionClassifier(model=object(),store=s,country_code='US')
q=BrowserField(field_id='new-id',label='How was this vacancy brought to your attention?',control='select',name='source',
 options=[OptionItem(label=x,value=x) for x in ['Board A','Board B']])
with patch('src.agents.llm.invoke_structured',side_effect=AssertionError('must not call model')):
 r=AnswerResolver(CandidateProfile(profile_id='synthetic'),store=s,country_code='US',classifier=c).resolve_field(q)
 assert r.answer=='Board A' and c.calls==0,r
"""
    run=subprocess.run([sys.executable,'-c',code,str(store.db_path)],capture_output=True,text=True)
    assert run.returncode==0,run.stdout+run.stderr


def test_reuse_policy_public_route_and_shared_batch_use_normal_services(tmp_path):
    from types import SimpleNamespace
    from src.workflow import ui_server, application_control
    from src.workflow.approval_service import ApprovalService
    store,service,qid=setup_question(tmp_path)
    with patch.object(ui_server,'get_ui_workflow_context',return_value=SimpleNamespace(store=store)):
        status,_,body=ui_server.route_post('/api/answer-vault/reuse-policy',
            {'canonical_key':'how_heard','country_code':'US','mode':'allow'})
    assert status==200 and json.loads(body)['ok']
    status,result=application_control.answer_questions_batch(store,ApprovalService(store),
        {'workflow_id':'origin','answers':{qid:{'value':'Board A'}}})
    assert status==200 and result['results'][qid]['reuse_status']=='saved'
    assert resolver(store).resolve_field(field()).answer=='Board A'


def test_old_question_revision_cannot_overwrite_the_current_correction(tmp_path):
    store,service,qid=setup_question(tmp_path)
    service.resolve_question(qid,'Board A',save_for_future_use=True)
    corrected=service.correct_question(qid,'Board B',save_for_future_use=True)
    with pytest.raises(ApplicationQuestionError):
        service.resolve_question(qid,'Board A',save_for_future_use=True)
    with pytest.raises(ApplicationQuestionError):
        service.correct_question(qid,'Board A',save_for_future_use=True)
    assert service.get_question(corrected['question_id'])['status']=='resolved'
    assert resolver(store).resolve_field(field()).answer=='Board B'


def test_native_capture_cannot_rebind_identical_question_from_another_page_fieldset(tmp_path):
    _,service,qid=setup_question(tmp_path)
    other=field('Page B detail',(),control='textbox',name='page-b-detail',field_id='other',value='detail')
    for observed in (field(),other):
        service.record_resolution(workflow_id='origin',plan_id='prep',field=observed,context='page-b',
            resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=observed.label,
                options=[o.label for o in observed.options]))
    service.record_page_anchor('origin','page-b',page_anchor_key('https://jobs.ashbyhq.com/acme/123/application','', 'Application Questions'))
    bridge=NativeBridge()
    bridge.list_fields=lambda: [bridge.observed,other]
    with pytest.raises(ApplicationQuestionError):
        service.capture_native_candidate(qid,bridge,context='page-a',operator_confirmed_input=True)


def test_time_bound_fact_reuses_only_until_its_approved_validity(tmp_path):
    observed=field('Visa expiration date',(),control='textbox',name='expiry')
    store,service,qid=setup_question(tmp_path,key='visa_expiration_date',observed=observed)
    expiry=(datetime.now(timezone.utc)+timedelta(days=7)).isoformat()
    assert service.resolve_question(qid,'2027-01-01',save_for_future_use=True,
        reuse_scope={'expires_at':expiry})['reuse_status']=='saved'
    assert resolver(store).resolve_field(observed).answer=='2027-01-01'
    with patch('src.workflow.answer_learning.live_expiry',return_value=False):
        assert resolver(store).resolve_field(observed).status is not ResolutionStatus.RESOLVED


def test_consent_learning_retains_current_page_and_purpose_without_cross_workflow_reuse(tmp_path):
    from src.agents.application_browser import ResolverAnswerProvider, NeedsInputForField
    from src.workflow.application_preparation import _HumanAnswerProvider
    observed=field('SMS Opt-in',('Yes','No'),name='sms')
    store,service,qid=setup_question(tmp_path,key='sms_opt_in',observed=observed)
    assert service.resolve_question(qid,'Yes',save_for_future_use=True)['reuse_status']=='saved'
    def provider(wid):
        actual=AnswerResolver(CandidateProfile(profile_id='synthetic'),store=store,country_code='US',
            classifier=LLMQuestionClassifier(model=object(),store=store,country_code='US'))
        return _HumanAnswerProvider(ResolverAnswerProvider(actual,
            question_service=service,workflow_id=wid,plan_id='prep'),store,wid)
    same=provider('origin')
    same.set_page_context('page-a')
    assert same(observed,None)=='Yes'
    same.set_page_context('page-b')
    with pytest.raises(NeedsInputForField): same(observed,None)
    other=provider('different-workflow')
    other.set_page_context('page-a')
    with pytest.raises(NeedsInputForField): other(observed,None)
    with pytest.raises(NeedsInputForField):
        same(field('SMS marketing Opt-in',('Yes','No'),name='sms'),None)
    assert same.base_provider.resolver.classifier.calls==0
    assert other.base_provider.resolver.classifier.calls==0


def test_explicit_receipt_reuse_is_preserved_without_authorizing_added_acts(tmp_path):
    observed=field('I acknowledge receipt of the terms and conditions.',(),control='checkbox',name='receipt',section='Voluntary Disclosures')
    store,service,qid=setup_question(tmp_path,key='terms_receipt_acknowledgment',observed=observed)
    assert service.resolve_question(qid,'Yes',save_for_future_use=True)['reuse_status']=='saved'
    assert resolver(store).resolve_field(observed).answer=='Yes'
    mixed=observed.model_copy(update={'label':'I acknowledge receipt of the terms and conditions and agree to AI screening.'})
    assert resolver(store).resolve_field(mixed).status is not ResolutionStatus.RESOLVED


@pytest.mark.parametrize('label,section', [('Electronic Signature: First Name',''),('First Name','Electronic Signature')])
def test_signature_answer_never_grants_reusable_identity_authority(tmp_path,label,section):
    observed=field(label,(),control='textbox',name='firstName',section=section)
    store,service,qid=setup_question(tmp_path,key='first_name',observed=observed)
    result=service.resolve_question(qid,'Synthetic',save_for_future_use=True)
    assert result['reuse_status']=='workflow_only'
    assert resolver(store).resolve_field(field('First Name',(),control='textbox',name='firstName')).status is not ResolutionStatus.RESOLVED


def test_native_split_date_is_one_calendar_fact_after_fresh_saved_readback(tmp_path):
    question='When can you start?'
    _,service,qid=setup_question(tmp_path,key='',observed=field(question,(),control='textbox',name=None))
    class DateBridge(NativeBridge):
        def list_fields(self):
            return [field(component,(),control='textbox',name=None,group_label=question,
                          field_id=component,value=value) for component,value in
                    [('Month','11'),('Day','01'),('Year','2026')]]
    capture=service.capture_native_candidate(qid,DateBridge(),context='page-a',operator_confirmed_input=True)
    service.approve_native_candidate(capture['candidate_id'],DateBridge(session='fresh'),
        operator_confirmed_input=True,saved_readback=True)
    assert json.loads(service._human_answer(qid)['value_json'])=='2026-11-01'


def test_telegram_uses_remembered_category_policy_without_another_save_prompt(tmp_path):
    from types import SimpleNamespace
    from src.notifications.telegram_commands import TelegramBot
    from src.workflow.approval_service import ApprovalService
    store,service,qid=setup_question(tmp_path)
    service.set_reuse_policy('how_heard',country_code='US',mode='allow')
    bot=TelegramBot(Mock(),store=store,approval_service=ApprovalService(store),
                    allowed_chat_id='synthetic-chat',allowed_user_ids=('synthetic-user',),
                    allowed_workflow_ids=('origin',))
    bot._answer=Mock()
    bot._edit=Mock()
    bot._resume_preparation=Mock()
    result=bot._answer_question_option(SimpleNamespace(question_id=qid,option_index=0,save=False),
                                       'synthetic-chat','synthetic-user','callback',{})
    assert result.status=='resolved'
    assert resolver(store).resolve_field(field()).answer=='Board A'
    bot.transport.send_message.assert_not_called()


def test_telegram_does_not_claim_reuse_when_validity_scope_is_missing(tmp_path):
    from src.notifications.telegram_commands import TelegramBot
    from src.workflow.approval_service import ApprovalService
    observed=field('Visa expiration date',(),control='textbox',name='expiry')
    store,service,qid=setup_question(tmp_path,key='visa_expiration_date',observed=observed)
    service.resolve_question(qid,'2027-01-01',save_for_future_use=False)
    bot=TelegramBot(Mock(),store=store,approval_service=ApprovalService(store),
                    allowed_chat_id='synthetic-chat',allowed_user_ids=('synthetic-user',),
                    allowed_workflow_ids=('origin',))
    bot._answer=Mock()
    bot._edit=Mock()
    result=bot._save_question_answer(qid,'synthetic-chat','synthetic-user','callback',{})
    assert result.status=='workflow_only'
    assert 'Saved for future' not in str(bot._answer.call_args)

"""S4 authority/race canaries, all synthetic."""
import json
import pytest
from test_ui_question_drafts import _store,_question
from src.workflow import application_drafts as drafts
from src.workflow.application_questions import ApplicationQuestionService,ApplicationQuestionError

def test_draft_compare_and_swap_retains_losing_edit():
 s=_store();q=_question(s,'cas',control='textbox',options=[])
 drafts.save_draft(s,q,'first',options_hash=q['options_hash'],expected_revision=0)
 with pytest.raises(drafts.DraftError):
  drafts.save_draft(s,q,'second-tab',options_hash=q['options_hash'],expected_revision=0)
 saved=drafts.load_draft(s,q)
 assert saved['value']=='first'
 assert any(x['value']=='second-tab' for x in saved['conflicts'])

def test_stale_options_are_not_relabelled_current():
 s=_store();q=_question(s,'stale-post',control='radio',options=['A','B'])
 with pytest.raises(drafts.DraftError):
  drafts.save_draft(s,q,'A',options_hash='stale-client-hash',expected_revision=0)
 assert drafts.load_draft(s,q)['stale']

def test_boolean_checkbox_answer_is_typed():
 s=_store();_question(s,'bool',control='checkbox',options=[])
 with pytest.raises(ApplicationQuestionError):ApplicationQuestionService(s).resolve_question('bool','arbitrary-string')
 assert ApplicationQuestionService(s).resolve_question('bool',False)['status']=='resolved'

def test_multiselect_does_not_accept_scalar():
 s=_store();_question(s,'multi',control='multiselect',options=['A','B'])
 with pytest.raises(ApplicationQuestionError):ApplicationQuestionService(s).resolve_question('multi','A')

from src.workflow.question_sessions import capture,submit
from src.workflow.question_authority import revision

def snap(s,wf,*ids):
 qs={qid:{'question_revision':revision(ApplicationQuestionService(s).get_question(qid))} for qid in ids}
 status,result=capture(s,{'workflow_id':wf,'questions':qs});assert status==200
 return result['snapshot_id']

def test_captured_snapshot_excludes_late_question_and_rejects_scope_before_writes():
 s=_store();_question(s,'shown',wf='wf',control='textbox',options=[])
 token=snap(s,'wf','shown');_question(s,'late',wf='wf',control='textbox',options=[])
 status,res=submit(s,None,{'workflow_id':'wf','snapshot_id':token,'operation_id':'forged','answers':{'shown':{'value':'good'},'late':{'value':'bad'}}})
 assert status==409
 assert ApplicationQuestionService(s).get_question('shown')['status']=='needs_input'

def test_partial_retry_is_durable_and_does_not_duplicate_commands():
 s=_store();_question(s,'a',wf='wf',control='textbox',options=[]);_question(s,'b',wf='wf',control='radio',options=['A','B'])
 token=snap(s,'wf','a','b')
 body={'workflow_id':'wf','snapshot_id':token,'operation_id':'partial','answers':{'a':{'value':'canary'},'b':{'value':'invalid'}}}
 status,res=submit(s,None,body)
 assert status==200 and res['partial_success'] and res['resolved']==1 and not res['preparation_queued']
 assert submit(s,None,body)[1]==res
 status,res=submit(s,None,{'workflow_id':'wf','snapshot_id':token,'operation_id':'retry','answers':{'b':{'value':'B'}}})
 assert res['resolved']==1 and res['preparation_queued'] and res['portal_verified'] is False
 with s._read() as conn:
  assert conn.execute('SELECT COUNT(*) FROM human_application_answers').fetchone()[0]==2
  assert conn.execute('SELECT COUNT(*) FROM workflow_commands').fetchone()[0]==1

def test_telegram_correction_invalidates_displayed_revision_without_overwrite():
 s=_store();q=_question(s,'race',wf='wf',control='radio',options=['A','B']);token=snap(s,'wf','race')
 ApplicationQuestionService(s).resolve_question('race','B',workflow_id='wf')
 status,res=submit(s,None,{'workflow_id':'wf','snapshot_id':token,'operation_id':'race','answers':{'race':{'value':'A'}}})
 assert status==200 and res['results']['race']['status']==409
 assert json.loads(ApplicationQuestionService(s).get_question('race')['answer_value_json'])=='B'

def test_draft_not_projected_to_models_or_tape(tmp_path):
 from src.workflow.ui_data import needs_input_payload
 s=_store(tmp_path);q=_question(s,'private',control='textbox',options=[])
 drafts.save_draft(s,q,'PRIVATE_DRAFT_CANARY',options_hash=q['options_hash'],expected_revision=0)
 assert 'PRIVATE_DRAFT_CANARY' not in json.dumps(needs_input_payload(s))
 with s._read() as conn:
  assert 'PRIVATE_DRAFT_CANARY' not in str([tuple(x) for x in conn.execute('SELECT * FROM events')])

def test_vault_legacy_edit_preserves_country_and_rejects_stale_edit():
 from src.agents.answer_vault import VaultAnswer,save_vault_answers,vault_answers_for
 from src.workflow.vault_control import browse,edit
 s=_store();save_vault_answers(s,[VaultAnswer(canonical_key='how_heard',answer='Board A',country_code='NL',source='user_response')])
 row=browse(s)['rows'][0]
 body={'identity':row['identity'],'row_revision':row['row_revision'],'value':'Board B','approve_reuse':True}
 assert edit(s,body)[0]==200
 assert edit(s,{**body,'value':'stale'})[0]==409
 assert vault_answers_for(s,country_code='NL')['how_heard']=='Board B'
 assert 'how_heard' not in vault_answers_for(s,country_code='US')


def test_scoped_vault_edit_uses_source_correction_without_widening(tmp_path):
 from test_answer_learning import setup_question,field
 from src.workflow.vault_control import browse,edit
 from src.workflow.answer_learning import learned_answer
 s,service,qid=setup_question(tmp_path,key='prior_employment',observed=field('Have you worked for this employer?',('Yes','No')))
 assert service.resolve_question(qid,'No',save_for_future_use=True)['reuse_status']=='saved'
 row=next(r for r in browse(s)['rows'] if r.get('fact_id'))
 result=edit(s,{'identity':row['identity'],'row_revision':row['row_revision'],'value':'Yes','approve_reuse':True})
 assert result[0]==200 and result[1]['source_workflow_corrected']
 active=next(r for r in browse(s)['rows'] if r.get('fact_id'))
 assert active['scope_json']==row['scope_json'] and active['country_code']==row['country_code']
 assert active['answer']=='Yes'
 assert service.get_question(qid)['status']=='superseded'
 # Original human history remains append-only; no other workflow gets rewritten.
 with s._read() as conn:
  assert conn.execute('SELECT COUNT(*) FROM human_application_answers').fetchone()[0]==2
  assert conn.execute('SELECT COUNT(*) FROM answer_vault_edit_history').fetchone()[0]==1

def test_snapshot_changed_control_and_options_retain_private_draft():
 s=_store();q=_question(s,'changing',wf='wf',control='radio',options=['A','B'])
 drafts.save_draft(s,q,'A',options_hash=q['options_hash'],expected_revision=0)
 token=snap(s,'wf','changing')
 with s.transaction() as conn:conn.execute("UPDATE application_questions SET control='textbox' WHERE question_id='changing'")
 _,result=submit(s,None,{'workflow_id':'wf','snapshot_id':token,'operation_id':'changing','answers':{'changing':{'value':'A'}}})
 assert result['results']['changing']['status']==409
 assert drafts.load_draft(s,ApplicationQuestionService(s).get_question('changing'))['value']=='A'
 assert drafts.load_draft(s,ApplicationQuestionService(s).get_question('changing'))['stale']


def test_strict_batch_with_real_approval_service(tmp_path):
 from test_answer_learning import setup_question
 from src.workflow.approval_service import ApprovalService
 s,service,qid=setup_question(tmp_path)
 token=snap(s,'origin',qid)
 status,result=submit(s,ApprovalService(s),{'workflow_id':'origin','snapshot_id':token,'operation_id':'real-approval','answers':{qid:{'value':'Board A'}}})
 assert status==200 and result['resolved']==1


def test_private_question_http_boundary():
 import threading,urllib.request,urllib.error
 from src.workflow import ui_server as ui
 s=_store();q=_question(s,'http-private',control='textbox',options=[])
 context=ui.build_ui_workflow_context(store=s)
 server=ui.make_server(port=0,context=context);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
 url='http://127.0.0.1:'+str(server.server_address[1])+'/api/needs-input/http-private/draft?workflow_id=wf-draft'
 try:
  with urllib.request.urlopen(url) as response:
   assert response.headers['Cache-Control']=='no-store'
   assert response.headers.get('Access-Control-Allow-Origin') is None
  request=urllib.request.Request(url,headers={'Origin':'https://untrusted.invalid'})
  with pytest.raises(urllib.error.HTTPError) as error:urllib.request.urlopen(request)
  assert error.value.code==403
 finally:
  server.shutdown();server.server_close();thread.join();ui.set_ui_workflow_context(None)

def test_two_concurrent_human_saves_do_not_silently_overwrite():
 from threading import Barrier
 from concurrent.futures import ThreadPoolExecutor
 s=_store();_question(s,'human-race',control='radio',options=['A','B'])
 barrier=Barrier(2)
 def save(value):
  service=ApplicationQuestionService(s);original=service.get_question
  def read(qid):
   row=original(qid);barrier.wait(timeout=10);return row
  service.get_question=read
  try:return service.resolve_question('human-race',value)['status']
  except ApplicationQuestionError:return 'conflict'
 with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(save,['A','B']))
 assert sorted(results)==['conflict','resolved']
 with s._read() as c:assert c.execute('SELECT COUNT(*) FROM human_application_answers').fetchone()[0]==1


def test_private_draft_excluded_from_real_profile_and_drafting_projection(tmp_path,monkeypatch,idle_preparation_manager):
 from unittest.mock import patch
 from test_answer_learning import setup_question
 from test_s1_privacy import profile,Spy
 from src.workflow import worker
 from src.agents.answer_drafter import FreeTextDrafter
 from src.agents import observability as obs
 s,service,qid=setup_question(tmp_path)
 q=service.get_question(qid)
 # Use a separate free-text question so unfinished private text is a valid draft.
 q=_question(s,'draft-model',wf='origin',control='textarea',options=[])
 drafts.save_draft(s,q,'PRIVATE_MODEL_DRAFT_CANARY',options_hash=q['options_hash'],expected_revision=0)
 wf=s.load_graph_state('origin')['workflow']
 monkeypatch.setenv('GCE_APPLICATION_PREPARATION','1');monkeypatch.setenv('GCE_GMAIL_OTP_ENABLED','0')
 with patch.object(worker,'_preparation_enabled',return_value=True),patch.object(worker,'_portal_credentials_from_env',return_value={}),patch('src.workflow.artifacts.resolve_base_resume',return_value=tmp_path/'synthetic.docx'),patch('src.ingestion.candidate_evidence.profile_and_evidence_from_resume',return_value=(profile().model_copy(update={'approved_application_answers':{}}),None)):
  preparation=worker._application_preparation_from_env(s)
  idle_preparation_manager(preparation)
  loaded=preparation.profile_provider(wf)
 monkeypatch.setenv('GCE_LLM_LOG_DIR',str(tmp_path/'llm'));monkeypatch.setenv('GCE_LLM_PROMPT_LOGGING','full')
 model=Spy();drafter=FreeTextDrafter(llm=model,profile=loaded);result=drafter.draft('Describe your experience',control='textarea')
 assert result.source=='llm_draft' and model.prompts and 'Python' in model.prompts[0]
 projected=str(model.prompts)+str(drafter._cache)+drafter._evidence_text()
 if obs.invocations_path().exists():projected+=obs.invocations_path().read_text(encoding='utf8')
 assert 'PRIVATE_MODEL_DRAFT_CANARY' not in projected
 assert drafts.load_draft(s,service.get_question('draft-model'))['value']=='PRIVATE_MODEL_DRAFT_CANARY'


def test_strict_cross_workflow_entry_rejects_batch_before_any_answer():
 s=_store();_question(s,'owned-A',wf='wf-A',control='textbox',options=[]);_question(s,'foreign-B',wf='wf-B',control='textbox',options=[])
 token=snap(s,'wf-A','owned-A')
 status,result=submit(s,None,{'workflow_id':'wf-A','snapshot_id':token,'operation_id':'foreign-entry','answers':{'owned-A':{'value':'valid'},'foreign-B':{'workflow_id':'wf-B','value':'forged'}}})
 assert status==409
 with s._read() as c:
  assert c.execute('SELECT COUNT(*) FROM human_application_answers').fetchone()[0]==0
  assert c.execute('SELECT COUNT(*) FROM workflow_commands').fetchone()[0]==0

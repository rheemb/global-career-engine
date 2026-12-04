"""Captured application snapshots and idempotent partial answer writes (S4)."""
import json
from uuid import uuid4
from src.workflow.question_authority import AtomicStore,digest,revision,normalise
from src.workflow.domain import utc_now
from src.workflow.application_questions import ApplicationQuestionService

OPEN={'needs_input','ambiguous','blocked'}

def metadata(row):
 return {'question_revision':revision(row),'options_hash':str(row.get('options_hash') or ''),'control':str(row.get('control') or ''),'workflow_id':str(row.get('workflow_id') or '')}


def workflow_revision(store,wf):
 state=store.load_graph_state(wf) or {};workflow=state.get('workflow')
 fields=('workflow_id','application_case_id','job_id','job_revision_id','destination_country_code','selected_profile_id','selected_profile_domain','intake_profile_binding')
 return digest({k:getattr(workflow,k,None) for k in fields} if workflow else {'workflow_id':wf})

def capture(store,body):
 wf=body.get('workflow_id');shown=body.get('questions')
 if not isinstance(wf,str) or not wf or not isinstance(shown,dict) or not shown:return 400,{'ok':False,'error':'capture requires an application and displayed questions'}
 with store.transaction() as conn:
  service=ApplicationQuestionService(AtomicStore(store,conn));items={}
  for qid,expected in shown.items():
   q=service.get_question(qid)
   if not q or q['workflow_id']!=wf or q['status'] not in OPEN:return 409,{'ok':False,'error':'displayed question is no longer available in this application'}
   if not isinstance(expected,dict) or expected.get('question_revision')!=revision(q):return 409,{'ok':False,'error':'displayed question changed; reload and retain your drafts'}
   items[qid]=metadata(q)
  token='snapshot_'+uuid4().hex
  wf_revision=workflow_revision(AtomicStore(store,conn),wf)
  captured={'workflow_revision':wf_revision,'questions':items}
  conn.execute('INSERT INTO application_question_snapshots VALUES (?,?,?,?)',(token,wf,json.dumps(captured,sort_keys=True),utc_now()))
 return 200,{'ok':True,'snapshot_id':token,'workflow_id':wf,'workflow_revision':wf_revision,'questions':items}

def _queue(store,wf):
 pending=ApplicationQuestionService(store).list_questions(wf)
 remaining=sum(1 for q in pending if q.get('required') and q.get('status') in OPEN)
 queued=False
 if not remaining:
  from src.workflow.worker import COMMAND_PREPARE
  store.enqueue_command(COMMAND_PREPARE,workflow_id=wf,payload={},dedupe_key='prepare-batch:'+wf);queued=True
 return remaining,queued

def submit(store,approvals,body):
 from src.workflow.application_control import answer_question
 wf=body.get('workflow_id');entries=body.get('answers');op=body.get('operation_id');token=body.get('snapshot_id')
 if not all(isinstance(x,str) and x for x in (wf,op,token)) or not isinstance(entries,dict) or not entries:return 400,{'ok':False,'error':'snapshot, operation, application and answers are required'}
 request_hash=digest(body)
 with store.transaction() as conn:
  atomic=AtomicStore(store,conn)
  prior=conn.execute('SELECT * FROM application_answer_operations WHERE operation_id=?',(op,)).fetchone()
  if prior:
   if prior['workflow_id']!=wf or prior['request_hash']!=request_hash:return 409,{'ok':False,'error':'operation identity already used with different contents'}
   return 200,json.loads(prior['result_json'])
  saved=conn.execute('SELECT * FROM application_question_snapshots WHERE snapshot_id=?',(token,)).fetchone()
  if not saved or saved['workflow_id']!=wf:return 409,{'ok':False,'error':'snapshot belongs to a different application or is unavailable'}
  captured=json.loads(saved['questions_json'])
  if captured.get('workflow_revision')!=workflow_revision(atomic,wf):return 409,{'ok':False,'error':'application identity or profile revision changed; draft retained'}
  shown=captured['questions'];service=ApplicationQuestionService(atomic)
  # Reject forged ownership/membership before the first answer write.
  for qid,entry in entries.items():
   q=service.get_question(qid)
   if qid not in shown or not q or q['workflow_id']!=wf or not isinstance(entry,dict) or entry.get('workflow_id',wf)!=wf:
    return 409,{'ok':False,'error':'answer is outside the captured application snapshot'}
  results={};resolved=0
  for index,(qid,entry) in enumerate(entries.items()):
   q=service.get_question(qid);expected=shown[qid]
   conn.execute('SAVEPOINT s4row')
   try:
    if metadata(q)!=expected:raise ValueError('question/options/revision changed; draft retained')
    value=entry.get('value')
    if not q.get('required') and value in (None,'',[]):
     results[qid]={'ok':True,'status':200,'skipped_optional':True};conn.execute('RELEASE s4row');continue
    if q.get('control') in {'select','combobox','radio','multiselect','listbox'} and not q.get('options_complete',1):raise ValueError('offered options are incomplete; refresh before saving')
    normalise(q.get('control') or 'textbox',value,json.loads(q.get('options_json') or '[]'))
    status,result=answer_question(atomic,approvals,qid,{**entry,'workflow_id':wf,'options_hash':expected['options_hash']},defer_preparation=True)
    if status!=200:raise ValueError(result.get('error') or 'answer needs review')
    results[qid]={'ok':True,'status':200,'saved':True,'portal_verified':False,'reuse_status':result.get('reuse_status','not_requested')};resolved+=1
    conn.execute('DELETE FROM application_question_drafts WHERE question_id=?',(qid,))
    conn.execute('RELEASE s4row')
   except ValueError as exc:
    conn.execute('ROLLBACK TO s4row');conn.execute('RELEASE s4row')
    results[qid]={'ok':False,'status':409,'error':str(exc),'draft_retained':True}
  pending=service.list_questions(wf);remaining=sum(1 for q in pending if q.get('required') and q.get('status') in OPEN)
  queued=False
  if resolved and not remaining:remaining,queued=_queue(atomic,wf)
  result={'ok':True,'workflow_id':wf,'snapshot_id':token,'operation_id':op,'results':results,'resolved':resolved,'pending_questions':remaining,'preparation_queued':queued,'batch_collecting':bool(remaining),'portal_verified':False,'partial_success':bool(resolved and any(not r['ok'] for r in results.values()))}
  conn.execute('INSERT INTO application_answer_operations VALUES (?,?,?,?,?)',(op,wf,request_hash,json.dumps(result),utc_now()))
 return 200,result


def saved_summaries(store):
 from src.workflow.ui_data import _workflow_state,_job_for_workflow
 with store._read() as conn:
  rows=[dict(r) for r in conn.execute("SELECT * FROM application_questions WHERE status='resolved' AND answer_source='user_response' ORDER BY updated_at DESC LIMIT 50")]
 out=[]
 for q in rows:
  wf=_workflow_state(store,q['workflow_id']);meta=_job_for_workflow(store,None,wf)
  out.append({'workflow_id':q['workflow_id'],'question_id':q['question_id'],'company':meta.get('company',''),'role':meta.get('title',''),
   'question':q['question'],'value':json.loads(q.get('answer_value_json') or 'null'),'portal_verified':False})
 return out

"""S4 explicit owner edits over existing Vault/learning authority."""
import json
from uuid import uuid4
from src.workflow.question_authority import digest,AtomicStore
from src.workflow.domain import utc_now

def browse(store,*,profile_id=None):
 from src.agents.answer_vault import vault_payload,list_vault_rows
 from src.workflow.answer_learning import ensure_learning_tables
 ensure_learning_tables(store)
 payload=vault_payload(store) if profile_id is None else {'ok':True}
 with store._read() as conn:
  profiles={r[0] for r in conn.execute('SELECT profile_id FROM answer_vault UNION SELECT profile_id FROM answer_vault_scoped')} if profile_id is None else {profile_id}
 rows={}
 for profile in profiles|({''} if profile_id is None else set()):
  for row in list_vault_rows(store,profile_id=profile,include_mirrored_scoped=profile_id is not None):
   identity={'fact_id':row['fact_id']} if row.get('fact_id') else {k:row[k] for k in ('canonical_key','profile_id','country_code')}
   rows[digest(identity)]={**row,'identity':identity,'row_revision':digest(row),'edit_kind':'source_correction' if row.get('fact_id') else 'vault','scope':json.loads(row.get('scope_json') or '{}')}
 with store._read() as conn:
  if profile_id is None:
   # The operator Settings route has no signed Passport principal.
   owners_table = conn.execute("SELECT 1 FROM sqlite_master WHERE name='passport_profile_owners'").fetchone()
   owned = {row[0] for row in conn.execute('SELECT profile_id FROM passport_profile_owners')} if owners_table else set()
   rows = {key: row for key, row in rows.items() if row['profile_id'] not in owned}
   policies = [dict(row) for row in conn.execute('SELECT * FROM answer_reuse_policies') if row['profile_id'] not in owned]
  else:
   policies = [dict(row) for row in conn.execute('SELECT * FROM answer_reuse_policies WHERE profile_id=?', (profile_id,))]
 for row in rows.values():
  purpose=row['scope'].get('purpose','')
  policy=next((p for p in policies if p['canonical_key']==row['canonical_key'] and p['profile_id']==row['profile_id'] and p['country_code']==row['country_code'] and p['purpose']==purpose),None)
  row['reuse_policy']=policy['mode'] if policy else 'ask'
 payload['rows']=list(rows.values())
 return payload

def edit(store,body,*,actor_id='vault_ui',profile_id=None):
 from src.agents.answer_vault import VaultAnswer,save_vault_answers
 from src.agents.answer_resolver import reusable_answer_policy,CANONICAL_CATEGORIES
 from src.workflow.application_questions import ApplicationQuestionService
 from src.workflow.answer_learning import workflow_profile_id
 identity=body.get('identity');expected=body.get('row_revision')
 if not isinstance(identity,dict) or not isinstance(expected,str) or body.get('approve_reuse') is not True:return 400,{'ok':False,'error':'exact row revision and explicit reuse approval are required'}
 with store.transaction() as conn:
  atomic=AtomicStore(store,conn)
  selected=next((r for r in browse(atomic,profile_id=profile_id)['rows'] if r['identity']==identity),None)
  if not selected or selected['row_revision']!=expected:return 409,{'ok':False,'error':'Vault row changed; your edit remains in the form. Reload and compare.'}
  key=selected['canonical_key'];policy=reusable_answer_policy(key)
  if not policy['allow_save'] or CANONICAL_CATEGORIES[key][0]=='consent':return 409,{'ok':False,'error':'application-bound consent/signature decisions must be corrected in their source application'}
  value=body.get('value')
  source_corrected=False
  if selected.get('fact_id'):
   human=conn.execute('SELECT * FROM human_application_answers WHERE answer_id=?',(selected['source_answer_id'],)).fetchone()
   if not human:return 409,{'ok':False,'error':'source human authority is unavailable'}
   q=ApplicationQuestionService(atomic).get_question(human['question_id'])
   if not q or q['status']!='resolved':return 409,{'ok':False,'error':'source answer was superseded; reload the active fact'}
   # This explicit action corrects the source application as labelled in the UI.
   settings={k:v for k,v in selected['scope'].items() if k in {'employer','jurisdiction','subject','time','purpose'}}
   if selected['expires_at']:settings['expires_at']=selected['expires_at']
   result=ApplicationQuestionService(atomic).correct_question(q['question_id'],value,workflow_id=q['workflow_id'],
      actor_id=actor_id,save_for_future_use=True,reuse_scope=settings,approved_aliases=json.loads(selected['aliases_json']))
   if result.get('reuse_status')!='saved':raise ValueError('edited fact cannot retain its approved scope')
   source_corrected=True
  else:
   if not isinstance(value,str) or not value.strip():return 409,{'ok':False,'error':'a concrete textual Vault answer is required'}
   save_vault_answers(atomic,[VaultAnswer(canonical_key=key,answer=value,
     profile_id=selected['profile_id'],country_code=selected['country_code'],source='user_response',
     source_note=selected.get('source_note') or selected.get('source') or 'explicit owner edit',
     user_approved=True,safe_for_auto_use=bool(selected.get('safe_for_auto_use')),created_at=selected['created_at'])])
  conn.execute('INSERT INTO answer_vault_edit_history VALUES (?,?,?,?,?,?)',
     ('vaultedit_'+uuid4().hex,json.dumps(identity,sort_keys=True),json.dumps(selected,sort_keys=True),digest(value),actor_id,utc_now()))
 return 200,{'ok':True,'saved':True,'source_workflow_corrected':source_corrected,'portal_verified':False}

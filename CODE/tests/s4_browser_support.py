"""S4 synthetic source/case/question fixture, run only under isolated env."""
from pathlib import Path
from src.db.workflow_store import WorkflowStore
from src.etl.intake import ingest_jobs_durable
from src.workflow.domain import WorkflowState,WorkflowInitiator,InitiatorSource,ExecutionMode,TargetCountry,WorkflowStatus,JDExtractionResult,JDExtractionContent,JDExtractionSource,JDExtractionStatus,JDExtractionMethod
from src.workflow.application_questions import ApplicationQuestionService
from src.workflow.browser_models import BrowserField,OptionItem
from src.agents.answer_resolver import QuestionResolution,ResolutionStatus

def add_question(store,wf,key,control,choices):
 field=BrowserField(field_id=key,name=key,label='Synthetic '+key+'?',control=control,required=True,options=[OptionItem(label=x,value=x) for x in choices])
 return ApplicationQuestionService(store).record_resolution(workflow_id=wf,plan_id='s4-synthetic',field=field,context='s4-page',resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=field.label,options=choices))

def seed():
 store=WorkflowStore()
 ingest_jobs_durable([{'company':'Same Synthetic Company','title':'Role '+x,'url':'https://example.invalid/s4/'+x,'country':'NL','job_description':'Synthetic Python role'} for x in ['A','B']],store=store,source='s4-fixture')
 jobs=store.list_jobs();questions={}
 for x in ['A','B']:
  job=next(j for j in jobs if j['title']=='Role '+x)
  wf=WorkflowState(workflow_id='wf-s4-'+x,job_id=job['job_id'],job_revision_id=job['job_id']+':1',execution_mode=ExecutionMode.UI,target_country=TargetCountry.EU,destination_country_code='NL',initiator=WorkflowInitiator(source=InitiatorSource.UI),status=WorkflowStatus.NEEDS_INPUT,
   jd=JDExtractionResult(status=JDExtractionStatus.SUCCESS,method=JDExtractionMethod.MANUAL,source=JDExtractionSource(original_url=job['url']),content=JDExtractionContent(company=job['company'],title=job['title'],plain_text='Synthetic Python role')))
  store.ensure_case(wf);store.save_checkpoint(wf.workflow_id,wf.workflow_id,{'workflow':wf,'node_trace':[]})
  controls=[('text','textbox',[]),('radio','radio',['Remote','Hybrid']),('select','select',['NL','DE']),('multi','multiselect',['Python','SQL']),('check','checkbox',[])] if x=='A' else [('other','textbox',[])]
  for key,control,choices in controls:questions[x+'-'+key]=add_question(store,wf.workflow_id,key,control,choices)
 from src.agents.answer_vault import VaultAnswer,save_vault_answers
 save_vault_answers(store,[VaultAnswer(canonical_key='how_heard',answer='Board A',country_code='NL',source='user_response',source_note='Synthetic owner fixture')])
 return questions

if __name__=='__main__':
 import json,sys
 if sys.argv[1]=='seed':print(json.dumps(seed()))
 elif sys.argv[1]=='late':print(add_question(WorkflowStore(),'wf-s4-A','late','textbox',[]))

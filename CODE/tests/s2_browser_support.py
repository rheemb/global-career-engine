"""Portable S2 browser fixtures. Every child runs a public-source copy, never the
operator project/configuration. Only synthetic data is seeded through services."""
from pathlib import Path
import json,os,re,shutil,subprocess,sys,time,urllib.request,sqlite3


def public_project(source, destination):
    source=Path(source); source=source.parent if source.name=='CODE' else source
    destination=Path(destination); destination.mkdir(parents=True)
    for folder in ['CODE/src','CODE/browser','config','UI','docs']:
        for parent,dirs,names in os.walk(source/folder):
            dirs[:]=[d for d in dirs if d not in {'node_modules','__pycache__','.git','output','outputs'}]
            for name in names:
                p=Path(parent)/name
                if name.startswith('.') or (name.startswith('_') and name not in {'__init__.py','__main__.py'}): continue
                if folder=='config' and (name in {'my_profile.yaml','applicant_answers.us.yaml'} or any(s in name.lower() for s in ['credential','storage_state','token'])): continue
                if folder=='docs' and name!='workday_answer_formatter_prompt.md': continue
                if p.suffix not in {'.py','.mjs','.js','.json','.yaml','.yml','.sql','.html','.css','.txt','.csv','.md'}: continue
                to=destination/p.relative_to(source);to.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(p,to)
    for name in ['pyproject.toml','requirements.txt']:
        shutil.copy2(source/name,destination/name)
    return destination


def environment(project, area, variant):
    project=Path(project).resolve();area=Path(area).resolve();area.mkdir(parents=True,exist_ok=True)
    (area/'temp').mkdir(exist_ok=True)
    env={k:v for k,v in os.environ.items() if not (k.startswith('GCE_') or any(t in k.upper() for t in ['API_KEY','TELEGRAM','OPENAI','ANTHROPIC','GMAIL','PORTAL_CREDENTIAL']))}
    env.update(PYTHONPATH=os.pathsep.join([str(project),str(project/'src')]),PYTHONUTF8='1',PYTHONUNBUFFERED='1',PYTHONDONTWRITEBYTECODE='1',TEMP=str(area/'temp'),TMP=str(area/'temp'),GCE_SKIP_DOTENV='1',GCE_UI_VARIANT=variant,GCE_DB_DIR=str(area/'operational'),GCE_STATE_DB_PATH=str(area/'state.sqlite'),GCE_CHECKPOINT_DB_PATH=str(area/'checkpoints.sqlite'),GCE_ANALYTICS_DB_PATH=str(area/'analytics.duckdb'),GCE_LLM_LOG_DIR=str(area/'llm'),GCE_APPLY_SESSION_DIR=str(area/'sessions'),GCE_GMAIL_OTP_ENABLED='0',GCE_INCLUDE_DISCLOSURES='0',GCE_QUESTION_CLASSIFIER='0',GCE_CHOICE_RESOLVER='0',GCE_APPLY_DRAFTER='0',GCE_APPLY_SUGGESTER='0',PLAYWRIGHT_BROWSERS_PATH=os.environ.get('PLAYWRIGHT_BROWSERS_PATH',''))
    env['PYTHONPATH']=os.pathsep.join([str(project/'CODE'),str(project/'CODE/src')])
    env['GCE_NEXT_RUNTIME_ROOT']=str(area)
    for key,value in list(env.items()):
        if key.startswith('GCE_') and not key.startswith('GCE_NEXT_'):
            env[key.replace('GCE_','GCE_NEXT_',1)]=value
    env['GCE_NEXT_BROWSER_BINARIES_ROOT']=os.environ.get('PLAYWRIGHT_BROWSERS_PATH','')
    if not env.get("PLAYWRIGHT_BROWSERS_PATH"): env.pop("PLAYWRIGHT_BROWSERS_PATH",None)
    return env


SEED = r'''
import sys
from pathlib import Path
from src.db.workflow_store import WorkflowStore
from src.etl.intake import ingest_jobs_durable
from src.workflow.domain import WorkflowState,WorkflowInitiator,InitiatorSource,ExecutionMode,TargetCountry,WorkflowStatus,JDExtractionResult,JDExtractionContent,JDExtractionSource,JDExtractionStatus,JDExtractionMethod
from src.workflow.application_questions import ApplicationQuestionService
from src.workflow.browser_models import BrowserField,OptionItem
from src.agents.answer_resolver import QuestionResolution,ResolutionStatus
n=int(sys.argv[1]); reference=sys.argv[2]=='1';s=WorkflowStore()
if s.list_jobs(): raise RuntimeError('Fixture root already contains jobs; use an independent empty root')
ingest_jobs_durable([{'company':f'S2 Example {i:04d}','title':f'Engineer {i:04d}','url':f'https://example.invalid/jobs/{i}','job_description':f'Synthetic role {i}. Build reliable Python pipelines.','country':'US'} for i in range(n)],store=s,source='s2-synthetic-fixture')
if n and reference:
    job=s.list_jobs()[0]
    w=WorkflowState(workflow_id='wf-s2-reference',job_id=job['job_id'],job_revision_id='s2-synthetic-revision',execution_mode=ExecutionMode.UI,target_country=TargetCountry.US,destination_country_code='US',initiator=WorkflowInitiator(source=InitiatorSource.UI),status=WorkflowStatus.NEEDS_INPUT,jd=JDExtractionResult(status=JDExtractionStatus.SUCCESS,method=JDExtractionMethod.MANUAL,source=JDExtractionSource(original_url=job['url']),content=JDExtractionContent(company=job['company'],title=job['title'],plain_text='Synthetic fixture: build Python pipelines.')))
    s.ensure_case(w);s.save_checkpoint(w.workflow_id,w.workflow_id,{'workflow':w,'node_trace':[],'route':'__end__'})
    f=BrowserField(field_id='s2-location',label='Preferred work arrangement?',control='select',required=True,options=[OptionItem(label=x,value=x) for x in ['Remote','Hybrid']])
    ApplicationQuestionService(s).record_resolution(workflow_id=w.workflow_id,plan_id='s2-read-fixture',field=f,resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=f.label,canonical_key='remote_willingness',options=['Remote','Hybrid']))
print('Seeded isolated synthetic dataset',n)
'''


def seed(project, area, n, reference=False):
    env=environment(project,area,'current')
    result=subprocess.run([sys.executable,'-c',SEED,str(n),'1' if reference else '0'],cwd=project,env=env,capture_output=True,text=True)
    assert result.returncode==0,result.stdout+result.stderr


class UIServer:
    def __init__(self,project,area,variant):
        self.project=Path(project);self.area=Path(area);self.env=environment(project,area,variant)
        self.log_path=self.area/('server-'+variant+'.log');self.log=self.log_path.open('w',encoding='utf8')
        self.process=subprocess.Popen([sys.executable,'-m','src.ui','--host','127.0.0.1','--port','0'],cwd=project,env=self.env,stdout=self.log,stderr=subprocess.STDOUT)
        deadline=time.monotonic()+35
        self.url=None
        while time.monotonic()<deadline:
            if self.process.poll() is not None:break
            text=self.log_path.read_text(encoding='utf8',errors='replace')
            match=re.search(r'UI running at http://localhost:(\d+)',text)
            if match:
                url='http://127.0.0.1:'+match[1]
                try:
                    with urllib.request.urlopen(url+'/api/health',timeout=min(10,max(.1,deadline-time.monotonic()))) as r:
                        if r.status==200:self.url=url;break
                except Exception:pass
            time.sleep(.1)
        if not self.url:
            diagnostic=self.log_path.read_text(encoding='utf8',errors='replace')
            self.close()
            raise AssertionError(diagnostic)
    def close(self):
        self.process.terminate()
        try:self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:self.process.kill();self.process.wait()
        self.log.close()
    def __enter__(self):return self
    def __exit__(self,*args):self.close()


def counts(area):
    with sqlite3.connect(Path(area)/'state.sqlite') as c:
        return {name:c.execute('SELECT COUNT(*) FROM '+name).fetchone()[0] for name in ['jobs','application_cases','workflow_commands']}


def path_record(project,area):
    project=Path(project).resolve();area=Path(area).resolve()
    return {'project':str(project),'state':str(area/'state.sqlite'),'checkpoints':str(area/'checkpoints.sqlite'),'analytics':str(area/'analytics.duckdb'),'operational':str(area/'operational'),'settings':str(project/'data/settings.json'),'artifacts':str(project/'data/artifacts'),'base_registry':str(project/'data/base_resumes'),'config_base_registry':str(project/'config/base_resumes'),'logs':str(project/'logs'),'llm_logs':str(area/'llm'),'sessions':str(area/'sessions'),'browser_temp':str(area/'temp'),'private_configs_copied':False}

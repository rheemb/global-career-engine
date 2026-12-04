"""S3 intake canaries. Only isolated stores and deterministic extraction/services."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
import pytest
from src.db.workflow_store import WorkflowStore
from src.workflow import ui_server as ui
from src.workflow.domain import WorkflowState
from src.etl import intake
from src.etl.url_import import URLJobAnalysis


def context(tmp_path):
    store=WorkflowStore(tmp_path/'state.sqlite');calls=[]
    class Service:
        def start(self,**kw):
            calls.append(kw)
            from src.workflow.domain import new_id
            wf=WorkflowState(**{k:v for k,v in kw.items() if k!='config' and v is not None and (k!='workflow_id' or v)},**({} if kw.get('workflow_id') else {'workflow_id':new_id('wf')}))
            store.ensure_case(wf);store.save_checkpoint(wf.workflow_id,wf.workflow_id,{'workflow':wf,'node_trace':[]})
            return {'workflow':wf,'node_trace':[]}
    ctx=ui.build_ui_workflow_context(store=store,service_factory=lambda job:Service())
    return store,ctx,calls


def test_unknown_destination_never_falls_back_to_us(tmp_path):
    store,ctx,calls=context(tmp_path)
    with patch.object(ui,'get_ui_workflow_context',return_value=ctx):
        code,_,body=ui.route_post('/api/workflows/start',{'company':'Synthetic','title':'Analyst','job_description':'Full synthetic JD','target_country':'NOT_A_COUNTRY'})
    assert code==400 and not calls


def test_same_manual_names_different_destinations_do_not_collapse(tmp_path):
    store,ctx,calls=context(tmp_path)
    for country,region in [('US','US'),('DE','EU')]:
        ui._ingest_manual_jd(ctx,{'company':'Synthetic','title':'Analyst','job_description':'Complete synthetic JD','target_country':region,'destination_country_code':country})
    rows=store.list_jobs();assert len(rows)==2
    assert {json.loads(r['payload_json'])['country'] for r in rows}=={'US','DE'}


def test_manual_url_keeps_destination_original_resolved_and_complete_jd(tmp_path):
    store,ctx,calls=context(tmp_path);original='https://example.invalid/job/1?utm_source=canary';resolved='https://example.invalid/job/1';text='Header\n'+('Complete line\n'*400)+'Footer'
    analysis=URLJobAnalysis(url=original,resolved_url=resolved,company='Synthetic',title='Analyst',jd_text=text,skills=(),source='html_text',confidence=1,extraction_status='SUCCESS')
    with patch('src.etl.url_import.UrlImporter.analyze',return_value=analysis):ui._ingest_manual_url(ctx,{'job_url':original,'target_country':'EU','destination_country_code':'NL'})
    row=json.loads(store.list_jobs()[0]['payload_json']);assert row['country']=='NL'
    assert row['original_url']==original and row['resolved_url']==resolved and row['canonical_url']==resolved
    assert row['job_description']==text


def test_repeated_start_reuses_real_case_and_does_not_invoke_twice(tmp_path):
    store,ctx,calls=context(tmp_path);body={'company':'Synthetic','title':'Analyst','job_description':'Full synthetic JD','target_country':'US'}
    with patch.object(ui,'get_ui_workflow_context',return_value=ctx):
        first=json.loads(ui.route_post('/api/workflows/start',body)[2]);second=json.loads(ui.route_post('/api/workflows/start',body)[2])
    assert first['workflow_id']==second['workflow_id']
    assert len(store.list_cases())==len(calls)==1


def test_meaningful_requisition_query_parameters_remain_distinct():
    one={'company':'Synthetic','title':'Analyst','url':'https://acme.myworkdayjobs.com/External/job?jobReqId=R-123'}
    two={**one,'url':one['url'].replace('R-123','JR-123')}
    assert intake.job_identity(one)!=intake.job_identity(two)


def test_opted_in_queued_start_is_explicit_and_durable_without_inline_graph(tmp_path):
    store,ctx,calls=context(tmp_path);body={'company':'Synthetic','title':'Analyst','job_description':'Full synthetic JD','target_country':'US','start_mode':'queued','operation_key':'canary-one'}
    with patch.object(ui,'get_ui_workflow_context',return_value=ctx):code,_,raw=ui.route_post('/api/workflows/start',body)
    data=json.loads(raw);assert code in {200,202} and data['status']=='queued'
    assert data['command_id'] and len(store.list_commands())==1 and len(store.list_cases())==1
    assert calls==[]


def registered(tmp_path,monkeypatch,country='DE'):
    from src.workflow import intake_profiles
    from src.ingestion.registry import BaseResumeRegistry
    root=tmp_path/'registry';root.mkdir(exist_ok=True);path=root/'synthetic.docx';path.write_bytes(b'synthetic immutable resume v1')
    version=BaseResumeRegistry(root).register(path,country_code=country,domain_id='data_engineering')
    monkeypatch.setattr(intake_profiles,'roots',lambda:[root])
    return root,path,version


def test_strict_profile_country_and_pin_survive_new_latest(tmp_path,monkeypatch):
    from src.workflow.intake_profiles import resolve_pin
    root,path,version=registered(tmp_path,monkeypatch);store,ctx,calls=context(tmp_path)
    body={'company':'Canary','title':'Engineer','job_description':'Complete JD\nFooter','destination_country_code':'DE','target_country':'EU','base_profile_id':version.profile_id,'intake_contract':'s3','start_mode':'queued'}
    with patch.object(ui,'get_ui_workflow_context',return_value=ctx):
        code,_,raw=ui.route_post('/api/workflows/start',body)
        assert code==202,json.loads(raw)
        result=json.loads(raw);wf=store.load_graph_state(result['workflow_id'])['workflow']
        assert wf.intake_profile_binding['version']==1 and wf.selected_profile_id==version.profile_id
        from src.ingestion.registry import BaseResumeRegistry
        second=root/'v2.docx';second.write_bytes(b'different synthetic v2');BaseResumeRegistry(root).register(second,country_code='DE',domain_id='data_engineering')
        assert resolve_pin(wf.intake_profile_binding)==path
        code,_,raw=ui.route_post('/api/workflows/start',{**body,'destination_country_code':'NL'})
        assert code in {400,409} and len(store.list_cases())==1
    assert not calls


def test_profile_selection_rejects_wrong_domain_and_changed_bytes(tmp_path,monkeypatch):
    from src.workflow.intake_profiles import binding_for
    from src.workflow.intake_coordinator import IntakeConflict
    root,path,version=registered(tmp_path,monkeypatch)
    with pytest.raises(IntakeConflict):binding_for({'base_profile_id':version.profile_id,'target_domain':'analytics'},'DE')
    path.write_bytes(b'changed bytes')
    with pytest.raises(IntakeConflict):binding_for({'base_profile_id':version.profile_id},'DE')


def test_concurrent_manual_start_has_one_case_command_and_sighting(tmp_path):
    store,ctx,calls=context(tmp_path);body={'company':'Synthetic','title':'Concurrency','job_description':'Full JD','target_country':'US','start_mode':'queued'}
    with patch.object(ui,'get_ui_workflow_context',return_value=ctx):
        with ThreadPoolExecutor(max_workers=5) as pool:results=list(pool.map(lambda _:json.loads(ui.route_post('/api/workflows/start',body)[2]),range(5)))
    assert len({r['workflow_id'] for r in results})==len(store.list_cases())==len(store.list_commands())==1
    assert not calls


def file_body(text):
    return {'file':{'filename':'canary.csv','content':text.encode()}}


def test_real_preview_partial_confirm_retry_and_full_text(tmp_path):
    from src.workflow import file_intake
    store,_,_=context(tmp_path)
    text='Company,Job Title,Country,Job Description,Posting Reference\nCanary,Engineer,NL,"First, quoted\nSecond line\nFooter",CAN-1\n,Missing,NL,invalid,\nCanary,Engineer,NL,Duplicate,CAN-1\n'
    p=file_intake.preview(store,file_body(text))
    assert not store.list_jobs() and p['total']==3 and p['invalid']==1
    assert p['rows'][0]['job']['job_description']=='First, quoted\nSecond line\nFooter'
    body={'preview_token':p['preview_token'],'file_hash':p['file_hash']}
    r=file_intake.confirm(store,body);again=file_intake.confirm(store,body)
    assert r['batch_id']==again['batch_id'] and r['summary']=={'created':1,'reused':1,'failed':1}
    retried=file_intake.confirm(store,{**body,'retry_failed':True})
    assert len(retried['attempts'])==4 and len(store.list_jobs())==1 and not store.list_cases() and not store.list_commands()
    assert retried['rows'][1]['attempt_number']==2


def test_preview_exact_options_hash_and_expiry(tmp_path):
    from src.workflow import file_intake
    from src.workflow.intake_coordinator import IntakeConflict
    store,_,_=context(tmp_path);p=file_intake.preview(store,{**file_body('Company,Job Title\nCanary,Engineer\n'),'default_country':'NL'})
    body={'preview_token':p['preview_token'],'file_hash':p['file_hash'],'default_country':'NL'}
    for altered in ({'default_country':'DE'},{'file_hash':'changed'}):
        with pytest.raises(IntakeConflict):file_intake.confirm(store,{**body,**altered})
    with store.transaction() as conn:conn.execute("UPDATE import_previews SET expires_at='2000-01-01T00:00:00+00:00'")
    with pytest.raises(IntakeConflict):file_intake.confirm(store,body)
    assert not store.list_jobs()


def test_interruption_after_commit_replays_receipt_without_duplicate(tmp_path):
    from src.workflow import file_intake
    store,_,_=context(tmp_path);p=file_intake.preview(store,file_body('Company,Job Title,Country\nCanary,First,DE\nCanary,Second,NL\n'))
    body={'preview_token':p['preview_token'],'file_hash':p['file_hash']}
    with patch.object(file_intake,'_after_row_commit',side_effect=RuntimeError('synthetic lost response')):
        with pytest.raises(RuntimeError):file_intake.confirm(store,body)
    assert len(store.list_jobs())==1
    result=file_intake.confirm(store,body)
    assert result['status']=='complete' and result['summary']['created']==2 and len(result['attempts'])==2 and len(store.list_jobs())==2


def test_preview_country_profile_mapping(tmp_path,monkeypatch):
    from src.workflow import file_intake
    _,_,v=registered(tmp_path,monkeypatch,country='NL');store,_,_=context(tmp_path)
    p=file_intake.preview(store,{**file_body('Company,Job Title,Country\nCanary,Engineer,NL\nCanary,Other,US\n'),'base_profile_id':v.profile_id})
    assert p['rows'][0]['profile_binding']['country_code']=='NL' and p['rows'][1]['status']=='failed'
    r=file_intake.confirm(store,{'preview_token':p['preview_token'],'file_hash':p['file_hash'],'base_profile_id':v.profile_id})
    assert r['summary']['created']==1 and r['summary']['failed']==1
# Test fixture


def test_templates_roundtrip(tmp_path):
    from src.workflow import file_intake
    from src.etl.file_importer import template_csv,template_xlsx
    store,_,_=context(tmp_path)
    for name,data in [('jobs.csv',template_csv()),('jobs.xlsx',template_xlsx()),('jobs.tsv',b'Employer\tRole\tCountry\tJD\nCanary\tEngineer\tNL\tFull JD\n'),('jobs.txt',b'Employer,Role,Country,JD\nCanary,Engineer,DE,Full JD\n')]:
        p=file_intake.preview(store,{'file':{'filename':name,'content':data}})
        assert p['valid']==1 and p['rows'][0]['job']['job_description']
        r=file_intake.confirm(store,{'preview_token':p['preview_token'],'file_hash':p['file_hash']})
        assert r['summary']['failed']==0
    assert not store.list_cases()


def test_legacy_shape_migration(tmp_path):
    import shutil
    from src.db.migrate import run_migrations,MIGRATIONS_DIR
    legacy=tmp_path/'legacy';legacy.mkdir()
    for p in MIGRATIONS_DIR.glob('*.sql'):
        if int(p.name.split('_')[0])<16:shutil.copy2(p,legacy/p.name)
    db=tmp_path/'legacy.sqlite';assert run_migrations(db,migrations_dir=legacy).schema_version==15
    old=WorkflowStore(db,auto_initialize=False)
    url='https://tenant.myworkdayjobs.com/External/job/Engineer_R-123'
    with old.transaction() as conn:
        old._upsert_job(conn,{'company':'Legacy','title':'Engineer','url':url,'country':'DE'},stored_identity='legacy-old-identity',stored_job_id='job_legacy_keep')
    before=old.list_jobs();assert run_migrations(db).applied==(16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31)
    store=WorkflowStore(db);assert store.list_jobs()==before
    intake.ingest_jobs_durable([{'company':'Legacy','title':'Engineer','url':url,'country':'DE'}],store=store,source='s3-replay')
    assert len(store.list_jobs())==1 and store.list_jobs()[0]['job_id']=='job_legacy_keep'
    assert not run_migrations(db).applied


def test_telegram_reuses_case(tmp_path):
    from src.workflow.worker import WorkflowWorker
    from src.workflow.intake_coordinator import reserve_case,lookup_job
    from src.workflow.domain import ExecutionMode
    store,ctx,calls=context(tmp_path);url='https://example.invalid/jobs/telegram-shared'
    intake.ingest_jobs_durable([{'company':'Canary','title':'Engineer','url':url,'country':'NL'}],store=store,source='file')
    job=lookup_job(store,store.list_jobs()[0]['job_id'])
    wf,_,_=reserve_case(store,job,{'destination_country_code':'NL','target_country':'EU'})
    class Service:
        def start_workflow(self,workflow):raise AssertionError('Existing workflow must not start again')
    worker=WorkflowWorker(store,Service())
    command=worker.enqueue_url_start(url,target_country='EU',destination_country_code='NL',actor_id='canary',update_id='one')
    assert command.workflow_id==wf.workflow_id
    result=worker.process_one()
    assert result.workflow_id==wf.workflow_id and len(store.list_cases())==1
    assert store.load_graph_state(wf.workflow_id)['workflow'].execution_mode==ExecutionMode.UI


def test_real_binary_xls_preview_confirm(tmp_path):
    from src.workflow import file_intake
    store,_,_=context(tmp_path)
    data=(Path(__file__).parent/'fixtures/s3-canary.xls').read_bytes()
    assert data[:8]==bytes.fromhex('D0CF11E0A1B11AE1')
    p=file_intake.preview(store,{'file':{'filename':'canary.xls','content':data}})
    assert p['valid']==1 and p['rows'][0]['job']['country']=='NL'
    assert p['rows'][0]['job']['job_description'].endswith('Final footer')
    r=file_intake.confirm(store,{'preview_token':p['preview_token'],'file_hash':p['file_hash']})
    assert r['summary']=={'created':1,'reused':0,'failed':0}


def test_ambiguous_legacy_sources_fail_closed_and_unrelated_rows_stay_unchanged(tmp_path):
    from src.workflow.intake_coordinator import IntakeConflict
    store,_,_=context(tmp_path);url='https://example.invalid/legacy-duplicate'
    with store.transaction() as conn:
        for i in range(2):store._upsert_job(conn,{'company':'Legacy','title':'Engineer','url':url,'country':'NL'},stored_identity='old-key-'+str(i),stored_job_id='old-id-'+str(i))
    before=store.list_jobs()
    with pytest.raises(IntakeConflict):intake.ingest_jobs_durable([{'company':'Legacy','title':'Engineer','url':url,'country':'NL'}],store=store,source='canary')
    assert store.list_jobs()==before
    intake.ingest_jobs_durable([{'company':'Other','title':'Analyst','url':'https://example.invalid/other','country':'DE'}],store=store,source='canary')
    after={r['job_id']:r for r in store.list_jobs()}
    assert all(after[r['job_id']]==r for r in before)


def test_parser_change_cannot_resume_uncommitted_rows(tmp_path):
    from src.workflow import file_intake
    from src.workflow.intake_coordinator import IntakeConflict
    store,_,_=context(tmp_path)
    p=file_intake.preview(store,file_body('Company,Job Title,Country\nCanary,First,NL\nCanary,Second,DE\n'))
    body={'preview_token':p['preview_token'],'file_hash':p['file_hash']}
    with patch.object(file_intake,'_after_row_commit',side_effect=RuntimeError('interrupt')):
        with pytest.raises(RuntimeError):file_intake.confirm(store,body)
    with patch.object(file_intake,'PARSER_VERSION','future-parser'):
        with pytest.raises(IntakeConflict):file_intake.confirm(store,body)
    assert len(store.list_jobs())==1


def test_legacy_import_operation_key_replays_same_receipt(tmp_path):
    store,ctx,_=context(tmp_path);body={**file_body('Company,Job Title,Country\nCanary,Engineer,NL\n'),'operation_key':'legacy-replay'}
    with patch.object(ui,'get_ui_workflow_context',return_value=ctx):
        one=json.loads(ui.route_post('/api/jobs/import-file',body)[2]);two=json.loads(ui.route_post('/api/jobs/import-file',body)[2])
        assert one['batch_id']==two['batch_id'] and len(store.list_jobs())==1


def test_local_intake_rejects_cross_origin_and_rebinding_hosts(tmp_path):
    import threading,urllib.request,urllib.error
    store,ctx,_=context(tmp_path);server=ui.make_server('127.0.0.1',0,context=ctx)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    url='http://127.0.0.1:'+str(server.server_port)
    try:
        for headers,status in [({'Origin':'https://attacker.invalid'},403),({'Host':'attacker.invalid'},403),({'Origin':url},400)]:
            request=urllib.request.Request(url+'/api/workflows/start',data=b'{}',headers={'Content-Type':'application/json',**headers})
            with pytest.raises(urllib.error.HTTPError) as error:urllib.request.urlopen(request,timeout=5)
            assert error.value.code==status
        assert not store.list_jobs() and not store.list_cases()
    finally:server.shutdown();server.server_close();thread.join()


def test_new_telegram_acknowledges_real_case_and_retains_complete_extraction(tmp_path):
    from src.workflow.worker import WorkflowWorker
    from src.workflow.intake_coordinator import source_jd
    store,_,_=context(tmp_path);url='https://example.invalid/redirect/R-91';resolved='https://example.invalid/posting/R-91'
    class Service:
        calls=0
        def start_workflow(self,wf):
            self.calls+=1
            wf.jd=source_jd({'company':'Trusted','title':'Engineer','source':'url','original_url':url,'resolved_url':resolved,'url':resolved,'job_description':'Full career evidence\nFINAL FOOTER'})
            return {'workflow':wf,'node_trace':[]}
    service=Service();worker=WorkflowWorker(store,service)
    first=worker.enqueue_url_start(url,target_country='EU',destination_country_code='NL',update_id='one')
    assert store.load_graph_state(first.workflow_id) and service.calls==0
    second=worker.enqueue_url_start(url+'?utm_source=retry',target_country='EU',destination_country_code='NL',update_id='two')
    assert second.command_id==first.command_id and second.workflow_id==first.workflow_id
    result=worker.process_one();assert result.workflow_id==first.workflow_id and service.calls==1
    assert len(store.list_jobs())==len(store.list_cases())==1
    row=store.list_jobs()[0];job=json.loads(row['payload_json'])
    assert job['job_description'].endswith('FINAL FOOTER') and job['country']=='NL'
    assert job['original_url']==url and job['resolved_url']==resolved and job['canonical_url']==resolved
    assert store.get_job(intake.job_identity({'url':resolved}))['job_id']==row['job_id']


def test_xlsx_native_dates_and_numbers_keep_preview_serializable(tmp_path):
    import io,datetime
    from openpyxl import Workbook
    from src.workflow import file_intake
    store,_,_=context(tmp_path);book=Workbook();sheet=book.active
    sheet.append(['Company','Job Title','Country','Date Posted','Score','JD'])
    sheet.append(['Date Canary','Engineer','NL',datetime.date(2026,10,26),0.9,'Complete JD'])
    buf=io.BytesIO();book.save(buf)
    p=file_intake.preview(store,{'file':{'filename':'native.xlsx','content':buf.getvalue()}})
    assert p['valid']==1 and p['rows'][0]['raw']['Date Posted'].startswith('2026-10-26')
    json.dumps(p,allow_nan=False)
    r=file_intake.confirm(store,{'preview_token':p['preview_token'],'file_hash':p['file_hash']})
    assert r['summary']['created']==1


def test_legacy_aggregate_counts_remain_separate_from_all_row_outcomes(tmp_path):
    store,ctx,_=context(tmp_path)
    text='Company,Job Title,Country,JD,Posting Reference\nAcme,Engineer,NL,Complete JD,AC-1\nAcme,Engineer,NL,Duplicate,AC-1\nGlobex,Analyst,DE,Full JD,G-2\n,Invalid,NL,Missing company,\n'
    with patch.object(ui,'get_ui_workflow_context',return_value=ctx):
        one=json.loads(ui.route_post('/api/jobs/import-file',file_body(text))[2])
        two=json.loads(ui.route_post('/api/jobs/import-file',file_body(text))[2])
        three=json.loads(ui.route_post('/api/jobs/import-file',file_body(text.replace('Complete JD','Updated complete JD')))[2])
    assert one['intake']=={'created':2,'updated':0,'unchanged':0,'duplicates':0,'invalid':0}
    assert one['summary']=={'created':2,'reused':1,'failed':1}
    assert two['intake']=={'created':0,'updated':0,'unchanged':2,'duplicates':0,'invalid':0}
    assert three['intake']=={'created':0,'updated':1,'unchanged':1,'duplicates':0,'invalid':0}
    assert len(store.list_jobs())==2 and not store.list_cases()


def test_existing_eu_source_without_repeated_scope_never_defaults_to_us(tmp_path):
    store,ctx,calls=context(tmp_path)
    intake.ingest_jobs_durable([{'company':'EU Canary','title':'Engineer','url':'https://example.invalid/unknown-eu','country':'EU','target_country':'EU','job_description':'Complete JD'}],store=store,source='synthetic-file')
    with patch.object(ui,'get_ui_workflow_context',return_value=ctx):
        code,_,raw=ui.route_post('/api/workflows/start',{'job_id':store.list_jobs()[0]['job_id'],'start_mode':'queued'})
    result=json.loads(raw)
    assert code==202 and result['target_country']=='EU' and result['destination_country_code']==''
    wf=store.load_graph_state(result['workflow_id'])['workflow']
    assert wf.target_country.value=='EU' and wf.destination_country_code=='' and not calls


def test_source_id_start_cannot_bypass_original_destination_country(tmp_path):
    store,ctx,calls=context(tmp_path)
    intake.ingest_jobs_durable([{'company':'Country Canary','title':'Engineer','url':'https://example.invalid/known-de','country':'DE','job_description':'Full JD'}],store=store,source='file')
    before=store.list_jobs();job_id=before[0]['job_id']
    with patch.object(ui,'get_ui_workflow_context',return_value=ctx):
        code,_,raw=ui.route_post('/api/workflows/start',{'job_id':job_id,'destination_country_code':'US','target_country':'US','start_mode':'queued'})
    assert code==409 and json.loads(raw)['error_code']=='source_destination_conflict'
    assert store.list_jobs()==before and not store.list_cases() and not store.list_commands() and not calls


def test_source_id_start_cannot_replace_known_region_with_us(tmp_path):
    store,ctx,calls=context(tmp_path)
    intake.ingest_jobs_durable([{'company':'Region Canary','title':'Engineer','url':'https://example.invalid/known-eu','country':'EU','target_country':'EU','job_description':'Full JD'}],store=store,source='file')
    with patch.object(ui,'get_ui_workflow_context',return_value=ctx):
        code,_,raw=ui.route_post('/api/workflows/start',{'job_id':store.list_jobs()[0]['job_id'],'destination_country_code':'US','target_country':'US','start_mode':'queued'})
    assert code==409 and json.loads(raw)['error_code']=='source_region_conflict'
    assert not store.list_cases() and not store.list_commands() and not calls


def test_minimal_scheduler_discovery_input_uses_saved_non_us_context(tmp_path):
    from destination_test_support import synthetic_proof
    store,ctx,calls=context(tmp_path);url='https://jobs.example.com/scheduler-nl'
    store.upsert_discovery_profile({'profile_id':'canary-nl','name':'NL Canary','role_query':'engineer','country_code':'NL','country_name':'netherlands'})
    from src.etl.discovery.scopes import criteria_revision
    from discovery_provenance_support import bind_synthetic_run
    from src.workflow.search_profiles import evaluate_hard_filters
    profile=store.get_discovery_profile('canary-nl')
    assert evaluate_hard_filters(profile, {'title':'Engineer'})[0]=='eligible'
    store.upsert_discovery_job({'canonical_apply_url':url,'profile_id':'canary-nl','run_id':bind_synthetic_run(store,'canary-nl'),'company':'Canary','title':'Engineer','criteria_revision':criteria_revision(profile),'destination_resolution':synthetic_proof(url).model_dump(mode='json')})
    analysis=URLJobAnalysis(url=url,resolved_url=url,company='Canary',title='Engineer',jd_text='Full synthetic JD',skills=(),source='html_text',confidence=1,extraction_status='SUCCESS')
    with patch('src.etl.url_import.UrlImporter.analyze',return_value=analysis):
        code,first=ui._discovery_import_one_for(ctx,{'canonical_apply_url':url},{})
        code2,second=ui._discovery_import_one_for(ctx,{'canonical_apply_url':url},{})
    assert code==code2==200 and first['workflow_id']==second['workflow_id'] and second['reused']
    wf=store.load_graph_state(first['workflow_id'])['workflow']
    assert wf.destination_country_code=='NL' and wf.target_country.value=='EU'
    assert len(calls)==len(store.list_cases())==1


def test_discovery_reuse_receipt_reports_preserved_autonomous_mode(tmp_path):
    from destination_test_support import synthetic_proof
    from src.workflow.intake_coordinator import reserve_case,lookup_job
    from src.workflow.domain import ExecutionMode,WorkflowInitiator,InitiatorSource
    store,ctx,calls=context(tmp_path);url='https://jobs.example.com/existing-auto'
    intake.ingest_jobs_durable([{'company':'Canary','title':'Engineer','url':url,'country':'NL','job_description':'Full JD'}],store=store,source='fixture')
    job=lookup_job(store,store.list_jobs()[0]['job_id'])
    wf,_,_=reserve_case(store,job,{'destination_country_code':'NL','target_country':'EU'},execution_mode=ExecutionMode.AUTONOMOUS,initiator=WorkflowInitiator(source=InitiatorSource.TELEGRAM_URL))
    from destination_test_support import bind_destination
    bind_destination(store, wf, url)
    store.upsert_discovery_profile({'profile_id':'canary-nl','name':'NL Canary','role_query':'engineer','country_code':'NL','country_name':'netherlands'})
    from src.etl.discovery.scopes import criteria_revision
    from discovery_provenance_support import bind_synthetic_run
    from src.workflow.search_profiles import evaluate_hard_filters
    profile=store.get_discovery_profile('canary-nl')
    assert evaluate_hard_filters(profile, {'title':'Engineer'})[0]=='eligible'
    store.upsert_discovery_job({'canonical_apply_url':url,'profile_id':'canary-nl','run_id':bind_synthetic_run(store,'canary-nl'),'company':'Canary','title':'Engineer','criteria_revision':criteria_revision(profile),'destination_resolution':synthetic_proof(url).model_dump(mode='json')})
    analysis=URLJobAnalysis(url=url,resolved_url=url,company='Canary',title='Engineer',jd_text='Full JD',skills=(),source='html_text',confidence=1,extraction_status='SUCCESS')
    with patch('src.etl.url_import.UrlImporter.analyze',return_value=analysis):
        code,result=ui._discovery_import_one_for(ctx,{'canonical_apply_url':url},{})
        code2,replayed=ui._discovery_import_one_for(ctx,{'canonical_apply_url':url},{})
    assert code==code2==200 and result['workflow_id']==wf.workflow_id
    assert result['execution_mode']==replayed['execution_mode']=='AUTONOMOUS'
    assert store.load_graph_state(wf.workflow_id)['workflow'].execution_mode==ExecutionMode.AUTONOMOUS
    assert not calls and len(store.list_cases())==1 and not store.list_commands()


def test_file_eu_region_remains_distinct_from_blank_country_context(tmp_path):
    from src.workflow import file_intake
    store,_,_=context(tmp_path)
    p=file_intake.preview(store,file_body('Company,Job Title,Country,JD\nCanary,Engineer,EU,Full JD\nCanary,Engineer,,Other context\n'))
    assert p['rows'][0]['job']['country']=='' and p['rows'][0]['job']['target_country']=='EU'
    assert not p['rows'][1].get('duplicate_in_file')
    result=file_intake.confirm(store,{'preview_token':p['preview_token'],'file_hash':p['file_hash']})
    assert result['summary']['created']==2 and not store.list_cases() and not store.list_commands()


def test_contradictory_eu_us_and_nontext_countries_cannot_default_to_us():
    from src.workflow.intake_coordinator import destination,IntakeConflict
    for options in [{'country':'EU','target_country':'US'},*({'country':value} for value in [0,False,[],{}])]:
        with pytest.raises(IntakeConflict):destination(options,for_start=True,legacy_default=True)

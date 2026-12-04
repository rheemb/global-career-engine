from concurrent.futures import ThreadPoolExecutor
import json
from unittest.mock import patch
import pytest
from src.db.workflow_store import WorkflowStore
from src.workflow import ui_server as ui,ui_data,discovery_settings
from src.etl.discovery.scopes import projection,parse_scope,claim_run


@pytest.fixture
def context(tmp_path,monkeypatch):
    from src.workflow.approval_service import ApprovalService
    from src.etl import jd_extraction
    store=WorkflowStore(tmp_path/'state.sqlite')
    monkeypatch.setattr(ui_data,'_settings_path',lambda:tmp_path/'settings.json')
    monkeypatch.setattr(jd_extraction,'default_http_fetcher',lambda *a,**kw:'')
    monkeypatch.setattr(jd_extraction,'default_browser_fetcher',lambda *a,**kw:'')
    ctx=ui.build_ui_workflow_context(store=store,approval_service=ApprovalService(store));ui.set_ui_workflow_context(ctx)
    yield ctx
    ui.set_ui_workflow_context(None)


def post(path,body):
    status,_,payload=ui.route_post(path,body);return status,json.loads(payload)


@pytest.mark.parametrize('hours',[8,12,24,72,168,720,37])
def test_saved_windows_request_snapshots_and_schedule_independent(context,hours):
    from src.etl.discovery.runner import run_discovery
    discovery_settings.save_discovery_settings({'schedule':'07:00 America/New_York'})
    status,payload=post('/api/discovery/profiles',{'profile_id':'window','name':'Window','role_query':'Data Engineer','country_code':'GB','posted_within_hours':hours,'sites':['linkedin'],'xray_sites':['ashbyhq.com']})
    assert status==200 and payload['profile']['posted_within_hours']==hours
    seen=[]
    result=run_discovery([context.store.get_discovery_profile('window')],'cron',context.store,providers_cfg={'jobspy':True,'brave':False},provider_overrides={'jobspy':lambda r:seen.append(r) or []})
    assert seen[0].posted_within_hours==hours and result['requests'][0]['request']['posted_within_hours']==hours
    assert discovery_settings.load_discovery_settings()['schedule']=='07:00 America/New_York'
    status,_,payload=ui.route_get('/api/discovery/xray/preview',f'profile_id=window&sites=ashbyhq.com&role=Data+Engineer')
    assert status==200 and json.loads(payload)['posted_within_hours']==hours


def test_failed_import_replay_retry_and_country_conflict_preserve_history(context,monkeypatch):
    from test_discovery_import import _fake_analysis
    store=context.store;url='https://fixture.acme.com/shared'
    from destination_test_support import synthetic_proof
    from discovery_provenance_support import bind_synthetic_run
    from src.etl.discovery.scopes import criteria_revision
    proof = synthetic_proof(url)
    for name,country in [('gb','GB'),('de','DE')]:
        post('/api/discovery/profiles',{'profile_id':name,'name':name,'role_query':'Data Engineer','country_code':country})
        profile=store.get_discovery_profile(name)
        store.upsert_discovery_job({'canonical_apply_url':url,'profile_id':name,'run_id':bind_synthetic_run(store,name),'criteria_revision':criteria_revision(profile),'scope_verdict':'new',
                                   'title':'Data Engineer','sources':['linkedin'],'listing_urls':[url],
                                   'destination_resolution':proof.model_dump(mode='json')})
    calls=[]
    def failed(url):calls.append(url);raise ValueError('synthetic extraction failure')
    monkeypatch.setattr(ui,'_run_url_import',failed)
    body={'canonical_apply_url':url,'discovery_profile_id':'gb','template_region':'EU','import_request_id':'failed'}
    status,first=post('/api/discovery/jobs/import',body);assert status==502
    count=len(calls);status,replay=post('/api/discovery/jobs/import',body);assert status==502 and replay['replayed'] and len(calls)==count
    monkeypatch.setattr(ui,'_run_url_import',lambda url:_fake_analysis(url))
    status,success=post('/api/discovery/jobs/import',{**body,'import_request_id':'retry'});assert status==200 and not success['reused']
    status,reuse=post('/api/discovery/jobs/import',{**body,'import_request_id':'reuse'});assert status==200 and reuse['workflow_id']==success['workflow_id'] and reuse['reused']
    status,conflict=post('/api/discovery/jobs/import',{**body,'discovery_profile_id':'de','import_request_id':'conflict'});assert status==409
    assert context.store.load_graph_state(success['workflow_id'])['workflow'].destination_country_code=='GB'
    gb=projection(store,parse_scope(store,{'profile_id':['gb']}))['scoped_counts'];de=projection(store,parse_scope(store,{'profile_id':['de']}))['scoped_counts']
    assert (gb['imported'],gb['created'],gb['reuse_attempts'],gb['failed_attempts'])==(1,1,1,1)
    assert de['imported']==0 and de['failed_attempts']==1


def test_concurrent_duplicate_requests_claim_one_run(context):
    store=context.store;profiles=store.list_discovery_profiles()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results=list(pool.map(lambda _:claim_run(store,profiles,'manual','free',['jobspy'],'2026-01-01T00:00:00+00:00','same-request'),range(16)))
    assert sum(created for row,created in results)==1 and len({row['run_id'] for row,created in results})==1


def test_server_drafts_are_revision_bound_and_do_not_modify_saved_criteria(context):
    from src.etl.discovery.scopes import read_draft,write_draft
    store=context.store;profile='data-engineer-us';before=store.get_discovery_profile(profile)
    draft=write_draft(store,profile,{'posted_within_hours':8,'sites':['indeed']},'')
    with pytest.raises(ValueError,match='another session'):write_draft(store,profile,{'posted_within_hours':12},'')
    assert read_draft(store,profile)==draft and store.get_discovery_profile(profile)==before

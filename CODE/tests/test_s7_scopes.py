from concurrent.futures import ThreadPoolExecutor
import json
from unittest.mock import patch

from src.db.workflow_store import WorkflowStore
from src.etl.discovery.scopes import criteria_revision,parse_scope,projection,begin_import,finish_import,source_categories


def seed(store,profile,url,run='',sources=None):
    from discovery_provenance_support import bind_synthetic_run
    saved=store.get_discovery_profile(profile)
    run=bind_synthetic_run(store,profile,run or None,shared=True)
    return store.upsert_discovery_job({'canonical_apply_url':url,'profile_id':profile,'run_id':run,
      'title':'Data Engineer','company':'Fixture','sources':sources or ['linkedin'],'listing_urls':[url],'verdict':'new',
      'criteria_revision':criteria_revision(saved) if saved else ''})


def test_shared_listing_does_not_erase_search_context_and_skip_is_independent(tmp_path):
    store=WorkflowStore(tmp_path/'state.sqlite')
    for profile,country in [('gb','GB'),('de','DE')]:
        store.upsert_discovery_profile({'profile_id':profile,'name':profile,'role_query':'Data Engineer','country_code':country})
        seed(store,profile,'https://example.invalid/shared')
    for profile in ['gb','de']:
        result=projection(store,parse_scope(store,{'profile_id':[profile]}))
        assert result['total']==1 and result['scoped_counts']['new']==1
    with store.transaction() as conn:
        conn.execute("UPDATE discovery_profile_matches SET verdict='skipped' WHERE profile_id='gb'")
    assert projection(store,parse_scope(store,{'profile_id':['gb']}))['total']==0
    assert projection(store,parse_scope(store,{'profile_id':['de']}))['total']==1


def test_scoped_paging_beyond_two_hundred_and_deduped_attempt_counts(tmp_path):
    store=WorkflowStore(tmp_path/'state.sqlite')
    profile='data-engineer-us';scope=parse_scope(store,{'profile_id':[profile]})
    for i in range(205):seed(store,profile,f'https://example.invalid/{i}')
    job=store.get_discovery_job('https://example.invalid/0')
    for i,(status,reused) in enumerate([(200,False),(200,True),(502,False)]):
        attempt,created=begin_import(store,job,{'import_request_id':str(i),'discovery_profile_id':profile})
        finish_import(store,attempt,status,{'ok':status==200,'workflow_id':'same-workflow' if status==200 else '', 'reused':reused,'error':'fixture' if status==502 else ''})
    begin_import(store,job,{'import_request_id':'pending','discovery_profile_id':profile})
    result=projection(store,scope,page=2,page_size=200,tab='all')
    assert result['total']==205 and len(result['rows'])==5 and result['visible_range']=={'from':201,'to':205}
    counts=result['scoped_counts']
    assert {k:counts[k] for k in ['imported','created','reuse_attempts','pending_attempts','failed_attempts','attempts']}=={
      'imported':1,'created':1,'reuse_attempts':1,'pending_attempts':1,'failed_attempts':1,'attempts':4}
    assert projection(store,scope)['scoped_counts']['new']==204
    assert len(result['imports'])==1


def test_import_request_concurrency_replays_without_new_attempt(tmp_path):
    store=WorkflowStore(tmp_path/'state.sqlite');job=seed(store,'data-engineer-us','https://example.invalid/one')
    def claim(_):return begin_import(store,job,{'import_request_id':'one'})
    with ThreadPoolExecutor(max_workers=8) as executor:results=list(executor.map(claim,range(8)))
    assert sum(created for row,created in results)==1
    assert len({row['attempt_id'] for row,created in results})==1


def test_two_profiles_and_sources_are_recorded_even_with_hybrid_delta(tmp_path):
    from src.etl.discovery.runner import run_discovery
    from src.etl.discovery.providers.base import DiscoveryHit
    store=WorkflowStore(tmp_path/'state.sqlite')
    profiles=[]
    for key in ['a','b']:
        profiles.append(store.upsert_discovery_profile({'profile_id':key,'name':key,'role_query':'Data Engineer','country_code':'GB'}))
    url='https://example.invalid/shared'
    hit=lambda source:DiscoveryHit('Data Engineer','Fixture','GB',url,source,apply_url_hint=url)
    with patch('src.etl.discovery.runner.load_discovery_settings',return_value={'mode':'hybrid','providers':{'jobspy':True,'serpapi':True,'brave':False}}):
        result=run_discovery(profiles,'manual',store,provider_overrides={'jobspy':lambda request:[hit('linkedin')],'serpapi':lambda request:[hit('serpapi-google-jobs')]},threshold=0,fetcher=lambda url:None)
    for key in ['a','b']:
        scope=parse_scope(store,{'profile_id':[key],'run_id':[result['run_id']]})
        assert projection(store,scope)['total']==1


def test_duplicate_search_request_replay_and_changed_criteria_conflict(tmp_path):
    from src.etl.discovery.runner import run_discovery
    import pytest
    store=WorkflowStore(tmp_path/'state.sqlite');profiles=store.list_discovery_profiles();calls=[]
    kwargs={'provider_overrides':{'jobspy':lambda request:calls.append(request) or []},'providers_cfg':{'jobspy':True,'brave':False},'request_id':'stable'}
    first=run_discovery(profiles,'manual',store,**kwargs)
    second=run_discovery(profiles,'manual',store,**kwargs)
    assert first['run_id']==second['run_id'] and second['replayed'] and len(calls)==len(profiles)
    profiles[0]['posted_within_hours']=8
    with pytest.raises(ValueError,match='different saved criteria'):
        run_discovery(profiles,'manual',store,**kwargs)


def test_navigation_uses_current_gates_questions_and_session_authority():
    from src.workflow.presentation import discovery_destination
    detail={'workflow_id':'wf-exact','status':'NEEDS_INPUT','approvals':[{'status':'PENDING','gate_kind':'MATCH'}]}
    assert discovery_destination(detail,{},None)['tab']=='overview'
    detail['approvals'][0]['gate_kind']='RESUME_PACKAGE'
    assert discovery_destination(detail,{},None)['tab']=='resume'
    assert discovery_destination(detail,{'pending_questions':[{'id':'q'}]},None)['tab']=='application'
    assert discovery_destination(detail,{}, {'state':'TAKEOVER'})['next_action']=='Review browser session: TAKEOVER'
    detail['approvals'][0]['gate_kind']='FINAL_SUBMIT'
    result=discovery_destination(detail,{},None)
    assert result['tab']=='application' and result['href']=='#workflow:wf-exact/application'


def test_search_local_skip_does_not_change_another_searchs_import_or_legacy_guard(tmp_path):
    from src.workflow import ui_server
    store=WorkflowStore(tmp_path/'state.sqlite');url='https://example.invalid/shared'
    for profile in ['a','b']:
        store.upsert_discovery_profile({'profile_id':profile,'name':profile,'role_query':'de','country_code':'DE'})
        seed(store,profile,url)
    store.mark_discovery_job_imported(url,'existing-wf')
    ui_server.set_ui_workflow_context(ui_server.build_ui_workflow_context(store=store))
    try:
        status,_,body=ui_server.route_post('/api/discovery/jobs/skip',{'canonical_apply_url':url,'profile_id':'b'})
        assert status==200,json.loads(body)
        assert projection(store,parse_scope(store,{'profile_id':['b']}))['scoped_counts']['skipped']==1
        assert projection(store,parse_scope(store,{'profile_id':['a']}))['scoped_counts']['imported']==1
        assert store.get_discovery_job(url)['verdict']=='matched'
        assert ui_server.route_post('/api/discovery/jobs/skip',{'canonical_apply_url':url})[0]==409
        assert ui_server.route_post('/api/discovery/jobs/skip',{'canonical_apply_url':url,'profile_id':'a'})[0]==409
    finally:ui_server.set_ui_workflow_context(None)


def test_workspace_skip_blocks_all_profiles_and_future_search_matches(tmp_path):
    from src.etl.discovery.providers.base import DiscoveryHit
    from src.etl.discovery.runner import run_discovery
    from src.workflow import ui_server

    store=WorkflowStore(tmp_path/'state.sqlite')
    profiles=[store.upsert_discovery_profile({
        'profile_id':key,'name':key,'role_query':'Data Engineer','country_code':'US','sites':['linkedin'],
    }) for key in ['one','two']]
    url='https://jobs.example.invalid/workspace-skip'
    hit=DiscoveryHit('Data Engineer','Fixture','US',url,'linkedin',apply_url_hint=url)
    def run():
        return run_discovery(
            profiles,'manual',store,mode='free',providers_cfg={'jobspy':True,'brave':False},
            provider_overrides={'jobspy':lambda _request:[hit]},fetcher=lambda _url:None,threshold=0,
        )

    run()
    ui_server.set_ui_workflow_context(ui_server.build_ui_workflow_context(store=store))
    try:
        status,_,body=ui_server.route_post('/api/discovery/jobs/skip',{'canonical_apply_url':url})
        assert status==200,json.loads(body)
    finally:
        ui_server.set_ui_workflow_context(None)
    job=store.get_discovery_job(url)
    for profile in profiles:
        assert projection(store,parse_scope(store,{'profile_id':[profile['profile_id']]}))['scoped_counts']['skipped']==1
        try:
            begin_import(store,job,{'discovery_profile_id':profile['profile_id']})
        except ValueError as exc:
            assert 'skipped in the workspace' in str(exc)
        else:
            raise AssertionError('workspace-skipped listing was importable')

    run()
    for profile in profiles:
        scoped=projection(store,parse_scope(store,{'profile_id':[profile['profile_id']]}))
        assert scoped['scoped_counts']['new']==0 and scoped['scoped_counts']['skipped']==1


def test_workspace_skip_rejects_pending_import_without_changing_authority(tmp_path):
    from src.workflow import ui_server

    store=WorkflowStore(tmp_path/'state.sqlite')
    profile='data-engineer-us';url='https://example.invalid/pending'
    job=seed(store,profile,url)
    attempt,created=begin_import(store,job,{'discovery_profile_id':profile,'import_request_id':'pending'})
    assert created and attempt['status']=='extracting'
    ui_server.set_ui_workflow_context(ui_server.build_ui_workflow_context(store=store))
    try:
        status,_,body=ui_server.route_post('/api/discovery/jobs/skip',{'canonical_apply_url':url})
        assert status==409 and 'pending' in json.loads(body)['error']
    finally:
        ui_server.set_ui_workflow_context(None)
    assert not store.get_discovery_job(url)['workspace_skip_reason']


def test_implicit_observed_import_run_is_stable_across_replay_and_new_scans(tmp_path):
    store=WorkflowStore(tmp_path/'state.sqlite');profile='data-engineer-us';url='https://example.invalid/job'
    first=store.record_discovery_run('fixture','free',['jobspy']);job=seed(store,profile,url,first['run_id'])
    body={'discovery_profile_id':profile,'import_request_id':'accepted'}
    attempt,created=begin_import(store,job,body);assert created and attempt['run_id']==first['run_id']
    second=store.record_discovery_run('fixture','free',['jobspy']);job=seed(store,profile,url,second['run_id'])
    replay,created=begin_import(store,job,body);assert not created and replay['run_id']==first['run_id']
    latest,created=begin_import(store,job,{**body,'import_request_id':'new-attempt'});assert created and latest['run_id']==second['run_id']


def test_later_run_does_not_resurrect_an_already_imported_listing_as_new(tmp_path):
    store=WorkflowStore(tmp_path/'state.sqlite');profile='data-engineer-us';url='https://example.invalid/job'
    first=store.record_discovery_run('fixture','free',['jobspy']);job=seed(store,profile,url,first['run_id'])
    attempt,_=begin_import(store,job,{'discovery_profile_id':profile,'import_request_id':'first'})
    finish_import(store,attempt,200,{'ok':True,'workflow_id':'existing-wf','reused':False})
    second=store.record_discovery_run('fixture','free',['jobspy']);seed(store,profile,url,second['run_id'])
    scoped=projection(store,parse_scope(store,{'profile_id':[profile],'run_id':[second['run_id']]}))
    assert scoped['scoped_counts']['new']==0 and scoped['scoped_counts']['imported']==0 and scoped['total']==0
    assert projection(store,parse_scope(store,{'profile_id':[profile]}))['scoped_counts']['imported']==1


def test_source_categories_follow_actual_provenance_and_leave_uncertain_unclassified():
    assert source_categories([],['https://boards.greenhouse.io/acme/jobs/1'])=={'careers'}
    assert source_categories(['linkedin'],['https://www.linkedin.com/jobs/view/1'])=={'boards'}
    assert source_categories(['brave'],['https://example.invalid/x'])==set()


def test_unclassified_listing_is_excluded_from_careers_and_boards_but_counted(tmp_path):
    store=WorkflowStore(tmp_path/'state.sqlite');profile='data-engineer-us'
    store.upsert_discovery_profile({'profile_id':profile,'name':profile,'role_query':'de','country_code':'US'})
    seed(store,profile,'https://jobs.ashbyhq.com/acme/1',sources=['serpapi-google-jobs'])
    seed(store,profile,'https://example.invalid/unknown',sources=['brave'])
    scope=parse_scope(store,{'profile_id':[profile]})
    assert projection(store,scope,source='all')['scoped_counts']['unclassified']==1
    assert projection(store,scope,source='careers')['total']==1
    assert projection(store,scope,source='boards')['total']==0
    assert projection(store,scope,source='careers')['scoped_counts']['unclassified']==1


def test_source_selection_persists_and_filters_only_matching_provenance(tmp_path):
    store=WorkflowStore(tmp_path/'state.sqlite')
    store.upsert_discovery_profile({'profile_id':'p','name':'p','role_query':'Data Engineer','country_code':'GB'})
    seed(store,'p','https://boards.greenhouse.io/acme/jobs/1',sources=['brave'])
    seed(store,'p','https://www.linkedin.com/jobs/view/2',sources=['linkedin'])
    seed(store,'p','https://example.invalid/unknown',sources=['brave'])
    scope=parse_scope(store,{'profile_id':['p']})
    assert projection(store,scope,tab='all')['total']==3
    assert projection(store,scope,tab='all',source='careers')['total']==1
    assert projection(store,scope,tab='all',source='boards')['total']==1
    store.set_discovery_profile_source('p','careers')
    result=projection(store,scope,tab='all')
    assert result['source']=='careers' and result['total']==1
    assert result['scoped_counts']['all']==1


def test_job_with_career_and_board_sightings_counts_once_per_source(tmp_path):
    store=WorkflowStore(tmp_path/'state.sqlite');url='https://boards.greenhouse.io/acme/jobs/9'
    store.upsert_discovery_profile({'profile_id':'p','name':'p','role_query':'Data Engineer','country_code':'GB'})
    from discovery_provenance_support import bind_synthetic_run
    store.upsert_discovery_job({'canonical_apply_url':url,'profile_id':'p','run_id':bind_synthetic_run(store,'p'),'criteria_revision':criteria_revision(store.get_discovery_profile('p')),'title':'Data Engineer','company':'Fixture',
      'sources':['linkedin','brave'],'listing_urls':['https://www.linkedin.com/jobs/view/9',url],'verdict':'new'})
    scope=parse_scope(store,{'profile_id':['p']})
    assert projection(store,scope,tab='all')['total']==1
    assert projection(store,scope,tab='all',source='careers')['total']==1
    assert projection(store,scope,tab='all',source='boards')['total']==1

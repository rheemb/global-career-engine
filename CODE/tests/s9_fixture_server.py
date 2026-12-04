"""Local deterministic Discovery transport fixture; never a production entrypoint."""
from datetime import timedelta
import os
import sys
import threading
import time
from src.db.workflow_store import WorkflowStore
from src.etl.discovery import registry
from src.etl.discovery.providers.base import DiscoveryHit
from src.etl.discovery.recency import utc_anchor
from src.etl.discovery.scopes import write_draft
from src.etl.url_import import URLJobAnalysis,UrlImporter
from src.etl import jd_extraction
from src.workflow import ui_server


class FixtureProvider:
    name='jobspy'
    def search(self,request):
        anchor=utc_anchor(request.as_of)
        def hit(key,source,raw,precision='instant'):
            url=os.environ.get('S9_LOCAL_ATS_URL','https://fixture.acme.com/s7/')+'?listing='+key
            return DiscoveryHit('Data Engineer — Synthetic '+key,'S7 Fixture',request.country_key,url,source,
                apply_url_hint=url,posted_at=raw,timestamp_precision=precision,timestamp_source='synthetic-fixture',retrieved_at=request.as_of,
                jd_refs=('synthetic-jd:'+url,))
        return [hit('shared','linkedin',(anchor-timedelta(hours=1)).isoformat()),
                hit('shared','indeed',(anchor-timedelta(hours=1)).isoformat()),
                hit('unknown','linkedin',None,'unknown'),
                hit('stale','linkedin',(anchor-timedelta(hours=request.effective_hours,milliseconds=1)).isoformat())]


def install():
    from destination_test_support import synthetic_proof
    from src.etl.discovery import ledger
    original_merge = ledger.merge_hits
    ledger.merge_hits = lambda *a, **kw: original_merge(*a, **{**kw,
        'destination_resolver': lambda obs: synthetic_proof(obs.source_url, observation=obs)})
    original=registry.build_providers
    registry.build_providers=lambda names,**kwargs:[FixtureProvider() if name=='jobspy' else original([name],**kwargs)[0] for name in names]
    UrlImporter.analyze=lambda self,url:URLJobAnalysis(url=url,company='S7 Fixture',title='Synthetic shared',jd_text='Requirements: Python and SQL. Responsibilities: build reliable data pipelines. '*8,skills=('python','sql'),source='synthetic_fixture',confidence=.9,extraction_status='SUCCESS',resolved_url=url)
    jd_extraction.default_http_fetcher=lambda *a,**kw:''
    jd_extraction.default_browser_fetcher=lambda *a,**kw:''
    store=WorkflowStore()
    for profile in store.list_discovery_profiles():
        if profile['profile_id']=='data-engineer-us':
            profile.update(enabled=False,sites=['linkedin'],xray_sites=[]);store.upsert_discovery_profile(profile)
    for key,country,hours in [('gb','GB',8),('de','DE',12)]:
        if store.get_discovery_profile(key) is None:
            store.upsert_discovery_profile({'profile_id':key,'name':key.upper()+' saved search','role_query':'Data Engineer','country_code':country,'country_name':'uk' if country=='GB' else 'germany','posted_within_hours':hours,'sites':['linkedin'],'xray_sites':['ashbyhq.com'],'location_text':'London & remote' if country=='GB' else 'München'})
    from src.etl.discovery.scopes import read_draft
    if not read_draft(store,'__selection__')['content']:write_draft(store,'__selection__',{'selected_profile_id':'gb'})
    from src.workflow.discovery_settings import save_discovery_settings
    if not os.path.exists(os.path.join(os.path.dirname(os.environ['GCE_STATE_DB_PATH']),'fixture-initialized')):
        # This fixture isolates recency/count behavior from the separate scorer.
        save_discovery_settings({'providers':{'jobspy':True,'brave':False,'serpapi':False},'score_threshold':0})
        from pathlib import Path
        Path(os.environ['GCE_STATE_DB_PATH']).with_name('fixture-initialized').touch()
    return store


if __name__=='__main__':
    import functools,http.server
    from pathlib import Path
    fixture_root=Path(__file__).resolve().parent/'fixtures'/'ats'
    ats=http.server.ThreadingHTTPServer(('127.0.0.1',0),functools.partial(http.server.SimpleHTTPRequestHandler,directory=str(fixture_root)))
    threading.Thread(target=ats.serve_forever,daemon=True).start()
    os.environ['S9_LOCAL_ATS_URL']='https://s9-fixture.acme.com/s9_local_application.html'
    os.environ['S9_ATS_HTML']=str(fixture_root/'s9_local_application.html')
    os.environ['S9_SUBMIT_SENTINEL']=str(Path(os.environ['GCE_STATE_DB_PATH']).with_name('submit-sentinel'))
    os.environ['NODE_OPTIONS']='--require='+str(Path(__file__).resolve().parent/'s9_node_fixture_hook.cjs')
    os.environ['GCE_ENABLE_APPLICATION_PREP']='0'
    store=install();context=ui_server.build_ui_workflow_context(store=store)
    import subprocess
    workers=[]
    def start_worker(enabled):
        env=dict(os.environ);env['GCE_NEXT_ENABLE_APPLICATION_PREP']='1' if enabled else '0'
        proc=subprocess.Popen([sys.executable,str(Path(__file__).resolve().parent/'s9_worker_process.py')],cwd=Path.cwd(),env=env)
        from s9_fixture_ownership import record_worker
        record_worker(proc,Path(os.environ['GCE_STATE_DB_PATH']).parent)
        workers.append(proc);return proc
    if '--worker' in sys.argv:start_worker(False)
    real_post=ui_server.route_post
    def fixture_post(path,body):
        if path=='/__fixture/negative':
            workflow=str(body.get('workflow_id') or '');kind=body.get('kind')
            if store.load_graph_state(workflow) is None:return ui_server._json_response({'ok':False},404)
            if kind=='changed_pdf':
                artifact=next(item for item in reversed(store.list_artifacts(workflow)) if item['kind']=='resume_pdf')
                pdf=Path(artifact['ref']).resolve();pdf.relative_to(Path(os.environ['GCE_NEXT_RUNTIME_ROOT']).resolve())
                original=pdf.read_bytes();pdf.with_suffix('.synthetic-preimage').write_bytes(original)
                pdf.write_bytes(original+b'\nS9 synthetic tamper fixture\n')
            elif kind in {'late_question','stale_options'}:
                from src.workflow.application_questions import ApplicationQuestionService
                from src.workflow.browser_models import BrowserField,OptionItem
                from src.agents.answer_resolver import QuestionResolution,ResolutionStatus
                service=ApplicationQuestionService(store);context_key='s9-late-page'
                if kind=='stale_options':
                    row=service.get_question(str(body['question_id']));assert row['workflow_id']==workflow
                    field_id=row['browser_field_id'];label=row['question'];context_key=row.get('page_context') or ''
                else:field_id='s9-late-required';label='Synthetic late required question?'
                choices=['Board C','Board D']
                field=BrowserField(field_id=field_id,label=label,control='select',required=True,options=[OptionItem(label=value,value=value) for value in choices])
                service.record_resolution(workflow_id=workflow,plan_id='s9-negative-capture',field=field,context=context_key,
                    resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=label,options=choices,options_complete=True))
            else:return ui_server._json_response({'ok':False,'error':'unknown synthetic case'},400)
            return ui_server._json_response({'ok':True,'synthetic_case':kind})
        if path in {'/__fixture/restart-worker','/__fixture/stop-worker'}:
            with store._read() as conn:
                if conn.execute('SELECT COUNT(*) FROM apply_sessions WHERE slot=1').fetchone()[0] or conn.execute("SELECT COUNT(*) FROM workflow_commands WHERE status='leased'").fetchone()[0]:
                    return ui_server._json_response({'ok':False,'error':'fixture worker has active browser or leased work'},409)
            if workers and workers[-1].poll() is None:
                from s9_fixture_ownership import close_idle_workers
                close_idle_workers(Path(os.environ['GCE_STATE_DB_PATH']).parent,Path.cwd())
                workers[-1].wait(timeout=10)
            old=workers[-1].pid if workers else None
            new=start_worker(True).pid if path.endswith('restart-worker') else None
            return ui_server._json_response({'ok':True,'old_pid':old,'new_pid':new})
        return real_post(path,body)
    ui_server.route_post=fixture_post
    server=ui_server.make_server('127.0.0.1',int(sys.argv[1]) if len(sys.argv)>1 else 0,context=context)
    print('UI running at http://localhost:'+str(server.server_port),flush=True)
    try:server.serve_forever()
    finally:
        for proc in workers:
            if proc.poll() is None:proc.terminate();proc.wait(timeout=10)


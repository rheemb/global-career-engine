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
            url='https://fixture.acme.com/s7/'+key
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
    store=install();context=ui_server.build_ui_workflow_context(store=store)
    server=ui_server.make_server('127.0.0.1',int(sys.argv[1]) if len(sys.argv)>1 else 0,context=context)
    if '--worker' in sys.argv:
        from src.workflow.worker import WorkflowWorker
        worker=WorkflowWorker(store,context.service_factory({}))
        def loop():
            while True:
                worker.process_one();time.sleep(.2)
        threading.Thread(target=loop,daemon=True).start()
    print('UI running at http://localhost:'+str(server.server_port),flush=True)
    server.serve_forever()

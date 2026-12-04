from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import os
import subprocess
import sys
from unittest.mock import patch

import pytest
from src.workflow import discovery_settings as settings,ui_data
from src.etl.discovery import budget


def test_concurrent_real_provider_paths_reserve_before_fetch_and_never_overspend(tmp_path,monkeypatch):
    from src.etl.discovery.providers.brave_p import BraveXrayProvider
    from src.etl.discovery.providers.jobspy_p import build_jobspy_request
    path=tmp_path/'settings.json';monkeypatch.setattr(ui_data,'_settings_path',lambda:path)
    monkeypatch.setenv('GCE_BRAVE_API_KEY','synthetic-fixture-key')
    settings.save_discovery_settings({'budgets':{'brave_monthly':3}})
    calls=[];request=build_jobspy_request({'role_query':'de','country_code':'US','xray_sites':['ashbyhq.com']})
    def execute(_):return BraveXrayProvider(fetcher=lambda *a,**kw:calls.append(kw) or {}).search(request)
    with ThreadPoolExecutor(max_workers=12) as pool:list(pool.map(execute,range(24)))
    stored=ui_data.load_ui_settings()['discovery']
    assert len(calls)==3 and stored['usage']['brave']['count']==3
    assert all(r['status']=='committed' for r in stored['reservations'].values())
    assert next(p for p in settings.settings_payload()['provider_states'] if p['name']=='brave')['budget_exhausted']


def test_multiprocess_reservations_survive_restart_and_cap(tmp_path,monkeypatch):
    path=tmp_path/'settings.json';monkeypatch.setattr(ui_data,'_settings_path',lambda:path)
    settings.save_discovery_settings({'budgets':{'serpapi_monthly':3}})
    code="from pathlib import Path; import sys,json; from src.workflow import ui_data; ui_data._settings_path=lambda:Path(sys.argv[1]); from src.etl.discovery.budget import reserve; print(json.dumps(reserve('serpapi')))"
    processes=[subprocess.Popen([sys.executable,'-c',code,str(path)],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) for _ in range(8)]
    results=[]
    for process in processes:
        output,error=process.communicate(timeout=30);assert process.returncode==0,error;results.append(json.loads(output))
    allowed=[r for r in results if r['allowed']]
    assert len(allowed)==3 and budget.reserve('serpapi')['allowed'] is False
    token=allowed[0]['token'];budget.settle(token,'committed');budget.settle(token,'committed')
    assert ui_data.load_ui_settings()['discovery']['usage']['serpapi']['count']==1
    assert budget.reserve('serpapi')['allowed'] is False


def test_uncertain_transport_retains_quota_without_claiming_billing(tmp_path,monkeypatch):
    path=tmp_path/'settings.json';monkeypatch.setattr(ui_data,'_settings_path',lambda:path)
    settings.save_discovery_settings({'budgets':{'brave_monthly':1}})
    with pytest.raises(RuntimeError):budget.metered_call('brave',lambda:(_ for _ in ()).throw(RuntimeError('synthetic transport failure')))
    assert budget.reserve('brave')['allowed'] is False
    stored=ui_data.load_ui_settings()['discovery']
    assert stored.get('usage',{}).get('brave',{}).get('count',0)==0
    assert next(iter(stored['reservations'].values()))['status']=='uncertain'


def test_month_rollover_preserves_old_reservations_without_resetting_new_spend(tmp_path,monkeypatch):
    path=tmp_path/'settings.json';monkeypatch.setattr(ui_data,'_settings_path',lambda:path)
    settings.save_discovery_settings({'budgets':{'brave_monthly':1}})
    with patch.object(settings,'current_usage_month',return_value='2026-10'):old=budget.reserve('brave',operation_key='old')
    with patch.object(settings,'current_usage_month',return_value='2026-11'):
        new=budget.reserve('brave',operation_key='new');assert new['allowed']
        budget.settle(new['token'],'committed');budget.settle(old['token'],'committed')
        assert ui_data.load_ui_settings()['discovery']['usage']['brave']=={'month':'2026-11','count':1}
        assert not budget.reserve('brave')['allowed']


def test_mode_changes_preserve_preferences_and_environment_locks_are_explicit(tmp_path,monkeypatch):
    import src.workflow.ui_server as ui
    path=tmp_path/'settings.json';monkeypatch.setattr(ui_data,'_settings_path',lambda:path)
    settings.save_discovery_settings({'providers':{'jobspy':False,'serpapi':True}})
    for mode in ['paid','hybrid','free']:
        settings.save_discovery_settings({'mode':mode})
        assert settings.load_discovery_settings()['providers']=={
            'jobspy':False,'brave':True,'serpapi':True,
            'greenhouse':False,'lever':False,'ashby':False,
        }
    monkeypatch.setenv('GCE_DISCOVERY_MODE','paid')
    with pytest.raises(ValueError,match='Environment-locked'):settings.save_discovery_settings({'mode':'free'},enforce_locks=True)
    payload=settings.settings_payload();assert payload['discovery']['mode']=='paid' and 'mode' in payload['env_overrides']
    assert all(p['reachable'] is None for p in payload['provider_states'])


def test_corrupt_settings_not_silently_overwritten(tmp_path,monkeypatch):
    path=tmp_path/'settings.json';path.write_text('{broken',encoding='utf8');monkeypatch.setattr(ui_data,'_settings_path',lambda:path)
    with pytest.raises(ValueError):settings.save_discovery_settings({'mode':'paid'})
    assert path.read_text(encoding='utf8')=='{broken'


def test_transient_windows_replace_denial_retries_same_mutation_once(tmp_path,monkeypatch):
    from src.workflow import settings_store
    path=tmp_path/'settings.json';path.write_text('{"counter":0,"unrelated":true}',encoding='utf8')
    original=os.replace;calls=[];mutations=[]
    def replace(source,target):
        calls.append(1)
        if len(calls)<3:raise PermissionError('synthetic Windows sharing violation')
        return original(source,target)
    monkeypatch.setattr(settings_store.os,'replace',replace)
    def mutate(data):mutations.append(1);data['counter']+=1
    settings_store.update(path,mutate)
    assert len(calls)==3 and len(mutations)==1
    assert json.loads(path.read_text(encoding='utf8'))=={'counter':1,'unrelated':True}
    assert not list(tmp_path.glob('*.tmp'))

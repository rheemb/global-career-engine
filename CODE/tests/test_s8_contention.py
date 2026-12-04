from concurrent.futures import ThreadPoolExecutor
import json,subprocess,sys
from src.workflow import autopilot,discovery_settings,daily_use,ui_data


def test_cross_process_settings_history_usage_and_daily_use_survive(tmp_path,monkeypatch):
    path=tmp_path/'settings.json';monkeypatch.setattr(ui_data,'_settings_path',lambda:path)
    ui_data.save_ui_settings({'unknown':{'keep':True},'autopilot':{'digest':False},'discovery':{'custom':'keep'}})
    code="""from pathlib import Path
import json,sys
from src.workflow import ui_data,autopilot,discovery_settings,daily_use
ui_data._settings_path=lambda:Path(sys.argv[1]);index=int(sys.argv[2])
autopilot.save_autopilot_settings({'max_nightly':index+1})
autopilot.record_autopilot_run({'picked':['https://example.invalid/'+str(index)],'generated_at':'2026-01-01T00:00:00Z'})
discovery_settings.record_discovery_usage('brave')
daily_use.record_use(today='2020-01-'+str(index+1).zfill(2))
print('ok')
"""
    children=[subprocess.Popen([sys.executable,'-c',code,str(path),str(i)],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) for i in range(8)]
    try:
        for child in children:
            stdout,stderr=child.communicate(timeout=45);assert child.returncode==0,stderr
    finally:
        for child in children:
            if child.poll() is None:child.terminate();child.wait(timeout=10)
    data=ui_data.load_ui_settings()
    assert data['unknown']=={'keep':True} and data['discovery']['custom']=='keep'
    assert data['autopilot_revision']==8 and data['discovery']['usage']['brave']['count']==8
    assert len(data['autopilot']['history'])==8
    assert {entry['picked'][0] for entry in data['autopilot']['history']}=={'https://example.invalid/'+str(i) for i in range(8)}
    assert len(data['daily_use']['days'])==8


def test_nightly_result_attachment_never_overwrites_concurrent_history(tmp_path,monkeypatch):
    path=tmp_path/'settings.json';monkeypatch.setattr(ui_data,'_settings_path',lambda:path)
    def run(index):
        return autopilot.run_nightly_batch(None,settings={'dry_run':True,'digest':False},preview={'picked':[{'canonical_apply_url':'https://example.invalid/'+str(index)}],'generated_at':'2026-01-01T00:00:00Z'},importer=lambda *args:(_ for _ in ()).throw(AssertionError('dry run cannot import')))
    with ThreadPoolExecutor(max_workers=6) as pool:results=list(pool.map(run,range(6)))
    assert all(result['mode']=='dry-run' and not result['digest_queued'] for result in results)
    data=ui_data.load_ui_settings();history=data['autopilot']['history']
    assert len(history)==6 and all(entry['results']['failed']==0 for entry in history)
    assert {entry['picked'][0] for entry in history}=={'https://example.invalid/'+str(i) for i in range(6)}

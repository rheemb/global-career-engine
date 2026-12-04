"""Foreign-cwd smoke with synthetic DB, UI/CLI, local Chromium and old-root guards."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT=Path(__file__).resolve().parents[1]

def main():
    root=Path(os.environ['LOCALAPPDATA'])/'global-career-engine-next'
    (root/'tmp').mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='m0-isolation-',dir=root/'tmp') as area:
        area=Path(area);env={key:value for key,value in os.environ.items() if not key.startswith('GCE_')}
        env.pop('PYTHONPATH',None)
        env['GCE_NEXT_RUNTIME_ROOT']=str(area)
        env['GCE_NEXT_BROWSER_BINARIES_ROOT']=str(root/'browser-binaries')
        # Verify inherited old variables do not select state or authorize effects.
        old=ROOT.parent/'global-career-engine'
        env['GCE_STATE_DB_PATH']=str(old/'db/M0-MUST-NOT-EXIST.sqlite')
        env['GCE_ALLOW_LIVE_SUBMIT']='1'
        code="""
import src, json, os, sqlite3
from src.paths import state_db_path, PROJECT_ROOT
from src.db.migrate import run_migrations
from src.workflow.ui_server import UI_ROOT
from src.workflow.browser_bridge import BrowserBridge
from src.runtime import runtime_root
assert 'global-career-engine-next' in src.__file__
assert os.environ.get('GCE_ALLOW_LIVE_SUBMIT') != '1'
assert state_db_path().resolve().is_relative_to(runtime_root().resolve())
a=run_migrations(); b=run_migrations()
assert a.schema_version == 25 and not b.applied
with sqlite3.connect(state_db_path()) as c:
    assert c.execute('pragma integrity_check').fetchone()[0]=='ok'
    assert not c.execute('pragma foreign_key_check').fetchall()
print(json.dumps({'module':src.__file__,'db':str(state_db_path()),'schema':a.schema_version,'ui':str(UI_ROOT),'replay':list(b.applied)}))
"""
        result=subprocess.run([sys.executable,'-B','-c',code],cwd=area,env=env,capture_output=True,text=True)
        print(result.stdout);assert result.returncode==0,result.stderr
        assert not (old/'db/M0-MUST-NOT-EXIST.sqlite').exists()
        denied={**env,'GCE_NEXT_STATE_DB_PATH':str(old/'db/M0-MUST-NOT-EXIST.sqlite')}
        result=subprocess.run([sys.executable,'-B','-c','import src.paths'],cwd=area,env=denied,capture_output=True,text=True)
        assert result.returncode!=0 and 'refuses an old' in result.stderr
        print('Explicit old-root override rejected before DB creation')
        result=subprocess.run([sys.executable,'-B','-m','src.db.migrate','--json'],cwd=area,env=env,capture_output=True,text=True)
        assert result.returncode==0,result.stderr;print('CLI:',result.stdout)
        log=area/'ui.log'
        with log.open('w',encoding='utf8') as stream:
            proc=subprocess.Popen([sys.executable,'-B','-m','src.ui','--host','127.0.0.1','--port','8001'],cwd=area,env=env,stdout=stream,stderr=stream)
            try:
                deadline=time.monotonic()+35
                while time.monotonic()<deadline:
                    if proc.poll() is not None:raise RuntimeError(log.read_text())
                    try:
                        with urllib.request.urlopen('http://127.0.0.1:8001/api/health',timeout=2) as response:
                            assert response.status==200;break
                    except OSError:time.sleep(.2)
                else:raise TimeoutError(log.read_text())
                with urllib.request.urlopen('http://127.0.0.1:8001/',timeout=5) as response:
                    body=response.read();assert b'<html' in body.lower()
                print('Isolated UI on 127.0.0.1:8001: health and served shell PASS; PID',proc.pid)
            finally:
                proc.terminate();proc.wait(timeout=15)
        node="""import { chromium } from 'playwright';
const browser=await chromium.launch({headless:true});
const page=await browser.newPage(); await page.setContent('<input id="probe" value="synthetic">');
if(await page.inputValue('#probe')!=='synthetic')throw Error('readback failed');
await browser.close(); console.log('Independent Chromium launch/readback/close PASS');"""
        result=subprocess.run(['node','--input-type=module','-e',node],cwd=ROOT/'CODE/browser',env=env,capture_output=True,text=True,timeout=45)
        assert result.returncode==0,result.stderr;print(result.stdout)
    print('M0 isolation smoke PASS (synthetic data only)')

if __name__=='__main__':main()

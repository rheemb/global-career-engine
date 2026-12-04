"""Process-boundary isolation checks; no access to operational state required."""
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT=Path(__file__).resolve().parents[1]

def test_old_root_attempt_denied_without_opening_sentinel(tmp_path):
    old=ROOT.parent/'global-career-engine'
    env={**os.environ,'GCE_NEXT_STATE_DB_PATH':str(old/'db/never-created-m0.sqlite')}
    result=subprocess.run([sys.executable,'-B','-c','import src.paths'],cwd=tmp_path,env=env,capture_output=True,text=True)
    assert result.returncode!=0 and 'refuses an old' in result.stderr
    assert not (old/'db/never-created-m0.sqlite').exists()

def test_legacy_environment_is_not_next_authority(tmp_path):
    env={k:v for k,v in os.environ.items() if not k.startswith('GCE_')}
    env.update(GCE_NEXT_RUNTIME_ROOT=str(tmp_path/'runtime'),GCE_ALLOW_LIVE_SUBMIT='1',
               GCE_STATE_DB_PATH=str(tmp_path/'old.sqlite'),OPENAI_API_KEY='synthetic-old-key')
    code="""
import json, os, tempfile
from src.paths import load_project_env,state_db_path
from src.runtime import runtime_root
load_project_env()
print(json.dumps({'state':str(state_db_path()),'temp':tempfile.gettempdir(),
    'submit':os.environ.get('GCE_ALLOW_LIVE_SUBMIT'),'key_present':bool(os.environ.get('OPENAI_API_KEY'))}))
"""
    result=subprocess.run([sys.executable,'-B','-c',code],cwd=tmp_path,env=env,capture_output=True,text=True)
    assert result.returncode==0,result.stderr
    output=json.loads(result.stdout)
    assert Path(output['state']).is_relative_to(tmp_path/'runtime')
    assert Path(output['temp'])==tmp_path/'runtime/tmp'
    assert output['submit']!='1' and not output['key_present']
    assert not (tmp_path/'old.sqlite').exists()

def test_schema_wire_json_roundtrip_with_node(tmp_path):
    from src.workflow.contracts import CommandEnvelope
    from src.workflow.contract_registry import validate_wire
    payload=CommandEnvelope(operation_id='synthetic-op',target_id='synthetic-target',expected_revision=3,command='hold').model_dump(mode='json')
    result=subprocess.run(['node','-e','console.log(JSON.stringify(JSON.parse(process.argv[1])))',json.dumps(payload)],
                          cwd=tmp_path,capture_output=True,text=True,check=True)
    assert validate_wire('CommandEnvelope',json.loads(result.stdout)).expected_revision==3

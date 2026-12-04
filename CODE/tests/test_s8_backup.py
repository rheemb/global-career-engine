"""Quiesced synthetic backup drill: SQLite command plus explicitly copied companions."""
import hashlib,json,shutil,sqlite3
from src.db.backup import run_backup
from src.db.workflow_store import WorkflowStore
from src.workflow.session_manager import SessionAuthority


def test_isolated_quiesced_snapshot_preserves_databases_and_companion_references(tmp_path):
    source=tmp_path/'source';source.mkdir();state=source/'state.sqlite';checkpoint=source/'checkpoints.sqlite'
    store=WorkflowStore(state);authority=SessionAuthority(store,clock=lambda:100.0,lease_seconds=10)
    authority.worker_heartbeat('synthetic-worker')
    authority.request_start('wf-synthetic',case_id='case-synthetic',url='https://fixture.invalid/apply')
    claimed=authority.claim_next('synthetic-worker')
    authority.acknowledge_open(claimed['session_id'],claimed['generation'],'synthetic-worker')
    authority.set_wait(claimed['session_id'],claimed['generation'],'synthetic-worker','TAKEOVER')
    artifact=source/'artifacts'/'review.pdf';artifact.parent.mkdir();artifact.write_bytes(b'%PDF synthetic review fixture')
    base=source/'base'/'resume.txt';base.parent.mkdir();base.write_text('Synthetic career profile',encoding='utf8')
    registry=source/'registry.json';registry.write_text(json.dumps({'base_ref':'base/resume.txt'}),encoding='utf8')
    settings=source/'settings.json';settings.write_text(json.dumps({'unknown':{'preserve':True},'discovery':{'usage':{'brave':{'count':3}}}}),encoding='utf8')
    session=source/'sessions'/'browser.json';session.parent.mkdir();session.write_text('{"cookies":[]}',encoding='utf8')
    digest=hashlib.sha256(artifact.read_bytes()).hexdigest()
    with store.transaction() as c:c.execute("INSERT INTO artifact_manifest(artifact_id,workflow_id,kind,digest,ref,created_at) VALUES (?,?,?,?,?,?)",('artifact-synthetic','wf-synthetic','resume_pdf',digest,'artifacts/review.pdf','2026-01-01'))
    with sqlite3.connect(checkpoint) as c:c.execute('CREATE TABLE synthetic_checkpoint (id TEXT PRIMARY KEY)');c.execute("INSERT INTO synthetic_checkpoint VALUES ('checkpoint-synthetic')")
    backup=tmp_path/'backups';result=run_backup(keep=0,stamp='20260101T000000Z',state_path=state,checkpoint_path=checkpoint,backup_root=backup)
    assert result['ok'] and set(result['backed_up'])=={'state.sqlite','checkpoints.sqlite'}
    snap=backup/'20260101T000000Z';assert sorted(p.name for p in snap.iterdir())==['checkpoints.sqlite','state.sqlite']
    # Companions are separate, explicitly copied only after all synthetic writers stopped.
    for name in ('artifacts','base','sessions'):shutil.copytree(source/name,snap/name)
    for name in ('settings.json','registry.json'):shutil.copy2(source/name,snap/name)
    restored=tmp_path/'restored';shutil.copytree(snap,restored)
    with sqlite3.connect(restored/'state.sqlite') as c:
        assert c.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
        artifact_row=c.execute("SELECT ref,digest FROM artifact_manifest WHERE artifact_id='artifact-synthetic'").fetchone()
        assert c.execute("SELECT case_id,state,slot FROM apply_sessions WHERE workflow_id='wf-synthetic'").fetchone()==('case-synthetic','TAKEOVER',1)
    assert hashlib.sha256((restored/artifact_row[0]).read_bytes()).hexdigest()==artifact_row[1]
    assert (restored/json.loads((restored/'registry.json').read_text())['base_ref']).read_bytes()==base.read_bytes()
    assert json.loads((restored/'settings.json').read_text())['discovery']['usage']['brave']['count']==3
    with sqlite3.connect(restored/'checkpoints.sqlite') as c:assert c.execute('SELECT id FROM synthetic_checkpoint').fetchone()[0]=='checkpoint-synthetic'
    assert json.loads((restored/'sessions/browser.json').read_text())=={'cookies':[]}
    # A file or cookie copy does not recreate a live retained browser.
    restored_view=SessionAuthority(WorkflowStore(restored/'state.sqlite')).projection()
    assert restored_view['live']==0
    assert restored_view['sessions'][0]['state']=='LOST' and restored_view['sessions'][0]['slot']==1
    assert restored_view['sessions'][0]['closure_confirmed'] is False

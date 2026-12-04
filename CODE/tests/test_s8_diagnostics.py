"""Diagnostics cannot release ownership or authorize a duplicate on lease expiry."""
from src.db.workflow_store import WorkflowStore
from src.workflow.session_manager import SessionAuthority


def live_session(tmp_path):
    store=WorkflowStore(tmp_path/'state.sqlite');clock=[100.0]
    authority=SessionAuthority(store,clock=lambda:clock[0],lease_seconds=10)
    authority.worker_heartbeat('original')
    authority.request_start('original-wf',case_id='original-case',url='https://example.invalid/original')
    row=authority.claim_next('original');authority.acknowledge_open(row['session_id'],row['generation'],'original')
    authority.request_start('next-wf',case_id='next-case',url='https://example.invalid/next')
    return store,authority,row,clock


def snapshot(store):
    with store._read() as conn:
        return {table:[tuple(row) for row in conn.execute('SELECT * FROM '+table+' ORDER BY rowid')] for table in ['apply_sessions','browser_session_workers','browser_session_controls','browser_session_recovery','events']}


def test_expired_session_projection_is_read_only_and_retains_unconfirmed_lock(tmp_path):
    store,authority,row,clock=live_session(tmp_path);clock[0]+=20;before=snapshot(store)
    view=authority.projection()
    assert snapshot(store)==before,'A diagnostics read changed session authority'
    lost=next(item for item in view['sessions'] if item['workflow_id']=='original-wf')
    assert lost['state']=='LOST' and not lost['live'] and lost['slot']==1
    assert lost['closure_confirmed'] is False and view['reserved']==1


def test_replacement_cannot_claim_same_host_from_expired_lease_alone(tmp_path):
    store,authority,row,clock=live_session(tmp_path);clock[0]+=20
    authority.worker_heartbeat('replacement')
    assert authority.claim_next('replacement') is None,'No evidence that the old browser stopped'
    with store._read() as conn:
        old=dict(conn.execute('SELECT * FROM apply_sessions WHERE session_id=?',(row['session_id'],)).fetchone())
    assert old['slot']==1 and old['state']=='LOST'


def test_verified_owned_process_exit_allows_recovery_without_pid_reuse_or_kill(tmp_path):
    import subprocess,sys
    from src.workflow.session_processes import capture
    store,authority,row,clock=live_session(tmp_path)
    child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'])
    try:
        proof=capture(child);assert proof and proof['processes']
        authority.record_owner_proof(row['session_id'],row['generation'],'original',process_identity=proof)
        clock[0]+=20;authority.worker_heartbeat('replacement')
        assert authority.claim_next('replacement') is None
        # This exact Popen handle belongs to this isolated fixture; no recorded
        # PID is reused or stopped based only on a stale database identifier.
        child.terminate();child.wait(timeout=10)
        before=snapshot(store);view=authority.projection();assert snapshot(store)==before
        lost=next(item for item in view['sessions'] if item['workflow_id']=='original-wf')
        assert lost['closure_confirmed'] and not lost['live']
        replacement=authority.claim_next('replacement');assert replacement['workflow_id']=='next-wf'
    finally:
        if child.poll() is None:child.terminate();child.wait(timeout=10)


def test_inaccessible_or_other_machine_identity_never_proves_closure(monkeypatch):
    import platform,psutil
    from src.workflow.session_processes import closed
    assert not closed({'machine':'not-this-machine','processes':[{'pid':123,'created':1.0}]})
    def inaccessible(pid):raise psutil.AccessDenied(pid)
    monkeypatch.setattr(psutil,'Process',inaccessible)
    assert not closed({'machine':platform.node(),'processes':[{'pid':123,'created':1.0}]})


def test_diagnostic_http_endpoints_do_not_write_session_or_control_journals(tmp_path):
    from src.workflow import ui_server
    store,authority,row,clock=live_session(tmp_path)
    authority.request_control('original-wf','stop',generation=row['generation'],operation_key='pending')
    before=snapshot(store)
    ui_server.set_ui_workflow_context(ui_server.build_ui_workflow_context(store=store))
    try:
        for path in ['/api/apply-sessions','/api/recovery','/api/health']:
            assert ui_server.route_get(path)[0]==200
            assert snapshot(store)==before,path
    finally:ui_server.set_ui_workflow_context(None)


def test_expired_recovery_status_projects_uncertainty_without_writes(tmp_path):
    store,authority,row,clock=live_session(tmp_path)
    authority.set_wait(row['session_id'],row['generation'],'original','NEEDS_INPUT')
    request=authority.request_recovery('original-wf','observe_history',generation=row['generation'],operation_key='inspect')
    authority.claim_recovery(row['session_id'],row['generation'],'original')
    clock[0]+=20;before=snapshot(store)
    assert authority.recovery_status('original-wf',request['command_id'])['status']=='uncertain'
    assert snapshot(store)==before

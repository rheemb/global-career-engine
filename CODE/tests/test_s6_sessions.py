import pytest
from src.db.workflow_store import WorkflowStore
from src.workflow.apply_session import record_state
from src.workflow.ui_data import _apply_sessions_health, _canonical_apply_sessions


def test_historical_queued_rows_are_not_live_or_truncated(tmp_path):
    store=WorkflowStore(tmp_path/'state.sqlite')
    for i in range(25):record_state(store,'synthetic-'+str(i),'APPLY_QUEUED')
    view=_canonical_apply_sessions(store)
    assert view['active']==0, 'Queued events are not proof of a live browser'
    assert len(view['sessions'])==25, 'Canonical session projection must not truncate at20'


def test_canonical_complete_projection_survives_fresh_store(tmp_path):
    from src.workflow.session_manager import SessionAuthority
    store=WorkflowStore(tmp_path/'state.sqlite');sessions=SessionAuthority(store)
    for i in range(25):sessions.request_start('wf-'+str(i),case_id='case-'+str(i),url='https://host'+str(i)+'.invalid/apply')
    view=SessionAuthority(WorkflowStore(store.db_path)).projection()
    assert len(view['sessions'])==25 and view['queued']==25
    assert view['live']==0 and view['capacity']==3 and view['available']==3
    assert all(s['queue_reason']=='worker_offline' and not s['live'] for s in view['sessions'])


def test_live_counts_include_retained_review_and_exclude_queue(tmp_path):
    from src.workflow.session_manager import SessionAuthority
    authority=SessionAuthority(WorkflowStore(tmp_path/'state.sqlite'))
    authority.worker_heartbeat('owner')
    row=authority.request_start('wf',case_id='case',url='https://one.invalid/apply')
    claimed=authority.claim_next('owner')
    assert claimed['session_id']==row['session_id']
    authority.acknowledge_open(claimed['session_id'],claimed['generation'],'owner')
    authority.set_wait(claimed['session_id'],claimed['generation'],'owner','READY_FOR_FINAL_REVIEW')
    view=authority.projection()
    assert view['live']==1 and view['queued']==0 and view['available']==2
    assert view['sessions'][0]['state']=='READY_FOR_FINAL_REVIEW'


def test_expired_human_owned_handle_is_lost_not_live(tmp_path):
    from src.workflow.session_manager import SessionAuthority
    clock=[100.0];authority=SessionAuthority(WorkflowStore(tmp_path/'state.sqlite'),clock=lambda:clock[0],lease_seconds=10)
    authority.worker_heartbeat('worker');row=authority.request_start('wf',case_id='case',url='https://one.invalid/apply')
    claim=authority.claim_next('worker');authority.acknowledge_open(row['session_id'],claim['generation'],'worker')
    authority.set_wait(row['session_id'],claim['generation'],'worker','TAKEOVER')
    clock[0]=111
    view=authority.projection();assert view['live']==0
    assert view['sessions'][0]['state']=='LOST' and view['sessions'][0]['resume_mode']=='guarded_reopen'
    with pytest.raises(ValueError,match='stale'):
        authority.assert_owner(row['session_id'],claim['generation'],'worker')


def test_takeover_request_is_not_acknowledged_ownership(tmp_path):
    from src.workflow.session_manager import SessionAuthority
    a=SessionAuthority(WorkflowStore(tmp_path/'state.sqlite'));a.worker_heartbeat('worker')
    row=a.request_start('wf',case_id='case',url='https://one.invalid/apply');row=a.claim_next('worker')
    a.acknowledge_open(row['session_id'],row['generation'],'worker')
    cmd=a.request_control('wf','takeover',generation=row['generation'],operation_key='op1')
    assert cmd['status']=='requested'
    state=a.projection()['sessions'][0]
    assert state['owner']=='agent' and state['state']=='APPLY_RUNNING'
    assert a.request_control('wf','takeover',generation=row['generation'],operation_key='op1')['command_id']==cmd['command_id']
    with pytest.raises(ValueError,match='operation'):
        a.request_control('wf','stop',generation=row['generation'],operation_key='op1')
    a.acknowledge_control(cmd['command_id'],row['generation'],'worker')
    assert a.projection()['sessions'][0]['owner']=='human'
    with pytest.raises(ValueError,match='stale'):
        a.request_control('wf','resume',generation=row['generation']-1,operation_key='old')


def test_atomic_capacity_host_application_locks_and_eligible_fifo(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from src.workflow.session_manager import SessionAuthority
    store=WorkflowStore(tmp_path/'state.sqlite');a=SessionAuthority(store)
    a.worker_heartbeat('worker')
    first=a.request_start('first',case_id='first-case',url='https://shared.invalid/tenant-a')
    same_host=a.request_start('same-host',case_id='other-case',url='https://shared.invalid/tenant-b')
    same_case=a.request_start('same-case',case_id='first-case',url='https://different.invalid/')
    for i in range(6):a.request_start('independent-'+str(i),case_id='case-'+str(i),url='https://host'+str(i)+'.invalid/')
    def claim(_):return SessionAuthority(WorkflowStore(store.db_path)).claim_next('worker')
    with ThreadPoolExecutor(max_workers=8) as pool:claims=[r for r in pool.map(claim,range(8)) if r]
    assert len(claims)==3
    assert first['session_id'] in {r['session_id'] for r in claims}
    assert len({r['host'] for r in claims})==len({r['case_id'] for r in claims})==3
    view=a.projection();assert view['reserved']==3 and view['live']==0 and view['queued']==6
    indexed={r['workflow_id']:r for r in view['sessions']}
    assert indexed['same-host']['queue_reason']=='host_busy'
    assert indexed['same-case']['queue_reason']=='application_busy'
    current=next(r for r in claims if r['workflow_id']=='first')
    cmd=a.request_control('first','stop',generation=current['generation'],operation_key='stop-first')
    with pytest.raises(ValueError,match='close acknowledgement'):
        a.acknowledge_control(cmd['command_id'],current['generation'],'worker')
    a.acknowledge_control(cmd['command_id'],current['generation'],'worker',closed=True)
    next_claim=a.claim_next('worker');assert next_claim['workflow_id']=='same-host'
    with pytest.raises(ValueError,match='stale'):
        a.acknowledge_open(current['session_id'],current['generation'],'worker')


def test_queued_later_and_resume_deduplicate_without_manufacturing_live_tab(tmp_path):
    from src.workflow.session_manager import SessionAuthority
    a=SessionAuthority(WorkflowStore(tmp_path/'state.sqlite'))
    row=a.request_start('wf',case_id='case',url='https://one.invalid/apply')
    stopped=a.request_control('wf','later',generation=0,operation_key='later')
    assert stopped['status']=='acknowledged'
    assert a.projection()['sessions'][0]['state']=='LATER'
    resume=a.request_control('wf','resume',generation=0,operation_key='resume')
    assert resume['result']=='guarded_reopen_queued'
    assert a.request_control('wf','resume',generation=0,operation_key='resume')['command_id']==resume['command_id']
    view=a.projection();assert view['queued']==1 and view['live']==0


def test_equivalent_default_port_cannot_bypass_host_lock(tmp_path):
    from src.workflow.session_manager import SessionAuthority
    a=SessionAuthority(WorkflowStore(tmp_path/'state.sqlite'));a.worker_heartbeat('worker')
    a.request_start('first',case_id='case1',url='https://one.invalid/apply')
    a.request_start('second',case_id='case2',url='https://one.invalid:443/other')
    assert a.claim_next('worker')['workflow_id']=='first'
    assert a.claim_next('worker') is None


def test_same_host_changed_job_url_does_not_reuse_session_authority(tmp_path):
    from src.workflow.session_manager import SessionAuthority
    a=SessionAuthority(WorkflowStore(tmp_path/'state.sqlite'))
    a.request_start('wf',case_id='case',url='https://one.invalid/job/1')
    with pytest.raises(ValueError,match='identity'):
        a.request_start('wf',case_id='case',url='https://one.invalid/job/2')


def test_worker_loss_clears_unacknowledged_control_and_keeps_recovery_reachable(tmp_path):
    from src.workflow.session_manager import SessionAuthority
    clock=[100.0];a=SessionAuthority(WorkflowStore(tmp_path/'state.sqlite'),clock=lambda:clock[0],lease_seconds=10)
    a.worker_heartbeat('worker');a.request_start('wf',case_id='case',url='https://one.invalid/apply');row=a.claim_next('worker')
    a.acknowledge_open(row['session_id'],row['generation'],'worker')
    command=a.request_control('wf','takeover',generation=row['generation'],operation_key='pending')
    clock[0]=111;lost=a.projection()['sessions'][0]
    assert lost['state']=='LOST' and not lost['live']
    assert lost['requested_action']=='', 'A dead worker cannot leave all recovery buttons disabled'
    with a.store._read() as c:
        status=c.execute('SELECT status FROM browser_session_controls WHERE command_id=?',(command['command_id'],)).fetchone()[0]
    assert status=='requested', 'A read-only projection cannot rewrite the control journal'
    a.worker_heartbeat('replacement');assert a.claim_next('replacement') is None
    with a.store._read() as c:
        status=c.execute('SELECT status FROM browser_session_controls WHERE command_id=?',(command['command_id'],)).fetchone()[0]
    assert status=='worker_lost'
    with pytest.raises(ValueError,match='closure unconfirmed'):
        a.request_control('wf','resume',generation=lost['generation'],operation_key='unconfirmed')
    # This transport-free fixture now supplies explicit close acknowledgement;
    # lease expiry alone is separately required to retain the host/capacity lock.
    a.record_owner_proof(row['session_id'],row['generation'],'worker',closed_acknowledged=True)
    resumed=a.request_control('wf','resume',generation=lost['generation'],operation_key='recover')
    assert resumed['result']=='guarded_reopen_queued'
    a.worker_heartbeat('replacement');replacement=a.claim_next('replacement')
    assert replacement['generation']>row['generation'] and replacement['handle_live']==0
    with pytest.raises(ValueError,match='stale'):
        a.acknowledge_control(command['command_id'],row['generation'],'worker')


def test_recovery_request_is_fenced_deduplicated_and_never_replayed_after_loss(tmp_path):
    from src.workflow.session_manager import SessionAuthority
    clock = [100.0]
    a = SessionAuthority(WorkflowStore(tmp_path/'state.sqlite'), clock=lambda:clock[0], lease_seconds=10)
    a.worker_heartbeat('worker')
    a.request_start('wf',case_id='case',url='https://one.invalid/apply')
    row=a.claim_next('worker');a.acknowledge_open(row['session_id'],row['generation'],'worker')
    a.set_wait(row['session_id'],row['generation'],'worker','NEEDS_INPUT')
    request=a.request_recovery('wf','observe_attachment',generation=row['generation'],operation_key='observe')
    assert a.request_recovery('wf','observe_attachment',generation=row['generation'],operation_key='observe') == request
    with pytest.raises(ValueError,match='pending'):
        a.request_control('wf','resume',generation=row['generation'],operation_key='resume')
    assert a.claim_recovery(row['session_id'],row['generation'],'worker')['command_id']==request['command_id']
    clock[0]=111.0
    assert a.recovery_status('wf',request['command_id'])['status']=='uncertain'
    assert a.projection()['sessions'][0]['state']=='LOST'
    assert a.request_recovery('wf','observe_attachment',generation=row['generation'],operation_key='observe')['status']=='uncertain'
    with pytest.raises(ValueError,match='stale'):
        a.claim_recovery(row['session_id'],row['generation'],'worker')


def test_legacy_health_is_separate_from_canonical_live_session_endpoint(tmp_path):
    import json
    from src.workflow import ui_server
    store = WorkflowStore(tmp_path/'state.sqlite')
    record_state(store, 'historic-running', 'APPLY_RUNNING')
    record_state(store, 'historic-queued', 'APPLY_QUEUED')
    health = _apply_sessions_health(store)
    assert health['active'] == 2  # legacy tape indicator, not a verified tab count
    assert len(health['sessions']) == 2
    ui_server.set_ui_workflow_context(ui_server.build_ui_workflow_context(store=store))
    try:
        status, _, body = ui_server.route_get('/api/apply-sessions')
        canonical = json.loads(body)
        assert status == 200 and canonical['active'] == canonical['live'] == 0
        assert canonical['queued'] == 0 and len(canonical['sessions']) == 2
        assert all(row['state'] == 'UNAVAILABLE' and not row['live'] for row in canonical['sessions'])
    finally:
        ui_server.set_ui_workflow_context(None)


def test_stop_during_inflight_recovery_waits_for_boundary_and_marks_uncertain(tmp_path):
    from src.workflow.session_manager import SessionAuthority
    a=SessionAuthority(WorkflowStore(tmp_path/'state.sqlite'));a.worker_heartbeat('worker')
    a.request_start('wf',case_id='case',url='https://one.invalid/apply');row=a.claim_next('worker')
    a.acknowledge_open(row['session_id'],row['generation'],'worker');a.set_wait(row['session_id'],row['generation'],'worker','NEEDS_INPUT')
    recovery=a.request_recovery('wf','observe_attachment',generation=row['generation'],operation_key='observe')
    assert a.claim_recovery(row['session_id'],row['generation'],'worker') is not None
    assert a.recovery_status('wf',recovery['command_id'])['status']=='executing'
    stop=a.request_control('wf','stop',generation=row['generation'],operation_key='stop')
    assert stop['status']=='requested' and a.projection()['sessions'][0]['live']
    a.acknowledge_control(stop['command_id'],row['generation'],'worker',closed=True)
    assert a.recovery_status('wf',recovery['command_id'])['status']=='uncertain'
    assert a.projection()['sessions'][0]['state']=='STOPPED'


def test_stop_cancels_queued_recovery_before_worker_can_claim(tmp_path):
    from src.workflow.session_manager import SessionAuthority
    a=SessionAuthority(WorkflowStore(tmp_path/'state.sqlite'));a.worker_heartbeat('worker')
    a.request_start('wf',case_id='case',url='https://one.invalid/apply');row=a.claim_next('worker')
    a.acknowledge_open(row['session_id'],row['generation'],'worker');a.set_wait(row['session_id'],row['generation'],'worker','NEEDS_INPUT')
    recovery=a.request_recovery('wf','observe_attachment',generation=row['generation'],operation_key='observe')
    stop=a.request_control('wf','stop',generation=row['generation'],operation_key='stop')
    assert stop['status']=='requested' and a.recovery_status('wf',recovery['command_id'])['status']=='cancelled'
    assert a.claim_recovery(row['session_id'],row['generation'],'worker') is None
    a.acknowledge_control(stop['command_id'],row['generation'],'worker',closed=True)
    assert a.projection()['sessions'][0]['state']=='STOPPED'

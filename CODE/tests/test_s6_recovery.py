"""S6 recovery canaries on the real browser-tool process and local ATS fixtures."""
import functools
import http.server
import threading
from pathlib import Path

import pytest

from src.db.workflow_store import WorkflowStore
from src.workflow.browser_bridge import BrowserBridge, StdioTransport
from src.workflow.session_manager import SessionAuthority
from src.workflow.session_runtime import OwnedBrowser


@pytest.fixture
def owned_browser(tmp_path, monkeypatch):
    monkeypatch.setenv('GCE_APPLY_SESSION_DIR', str(tmp_path / 'sessions'))
    fixtures = Path(__file__).parent / 'fixtures' / 'ats'
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(fixtures)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    root = 'http://127.0.0.1:' + str(server.server_address[1])
    authority = SessionAuthority(WorkflowStore(tmp_path / 'state.sqlite'))
    authority.worker_heartbeat('worker')
    authority.request_start('wf', case_id='case', url=root + '/workday_history_cards.html')
    row = authority.claim_next('worker')
    raw = BrowserBridge(StdioTransport())
    handle = OwnedBrowser(authority, row, 'worker', raw)
    try:
        yield handle, raw, root
    finally:
        raw.close()
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_keep_existing_history_is_read_only_in_owned_chromium(owned_browser):
    from src.workflow.workday_history import WorkdayHistoryFiller
    from test_browser_tools_live import _approved

    handle, raw, root = owned_browser
    handle.bridge.open(root + '/workday_history_cards.html?seed=matched')
    before = raw.workday_history_snapshot()['sections']
    calls = []
    original = handle.call
    def record(tool, params, **kwargs):
        calls.append(tool)
        return original(tool, params, **kwargs)
    handle.call = record
    jobs = [
        _approved(record_id='job-1', employer='Globex', title='Analyst', start_date='03/2015', end_date='12/2018'),
        _approved(record_id='job-2', employer='Acme Corp', title='Engineer', start_date='01/2019', end_date='06/2021', location='Remote'),
    ]
    outcome = WorkdayHistoryFiller(handle.bridge, employment=jobs).run()
    assert outcome.actions == 0
    assert 'workday_history_act' not in calls
    assert raw.workday_history_snapshot()['sections'] == before


def test_saved_unknown_attachment_stays_blocked_without_upload(owned_browser, tmp_path):
    from types import SimpleNamespace
    from src.agents.application_browser import ApplicationBrowserAgent

    handle, raw, root = owned_browser
    handle.bridge.open(root + '/workday_upload_ack.html?mode=existing')
    answers = SimpleNamespace(resume_path=str(tmp_path / 'resume.pdf'), resume_digest='sha256:unverified', workflow_id='wf')
    agent = ApplicationBrowserAgent(handle.bridge, answers)
    before = raw.workday_attachments_snapshot()
    reason = agent._saved_resume_inventory_need()
    after = raw.workday_attachments_snapshot()
    assert 'nothing uploaded' in reason
    assert [(w['kind'],w['items']) for w in before['widgets']] == [(w['kind'],w['items']) for w in after['widgets']]
    assert 'Upload events: 0' in raw.page_text()


def test_superseded_owner_snapshot_cannot_authorize_duplicate_removal(owned_browser):
    from src.workflow.browser_bridge import BrowserToolError

    handle, raw, root = owned_browser
    handle.bridge.open(root + '/workday_upload_ack.html?mode=duplicates')
    snapshot = raw.workday_attachments_snapshot()
    widget = next(w for w in snapshot['widgets'] if w['kind'] == 'resume')
    assert len(widget['items']) == 3
    # A new inventory invalidates the previous snapshot's opaque DOM owner.
    raw._call('workday_attachments_snapshot')
    with pytest.raises(BrowserToolError):
        handle.bridge.remove_duplicate_attachment(widget['widget_id'], 'resume.pdf', expected_count=3)
    current = raw.workday_attachments_snapshot()
    assert len(next(w for w in current['widgets'] if w['kind'] == 'resume')['items']) == 3


def test_loading_attachment_inventory_blocks_duplicate_removal(owned_browser):
    from src.workflow.browser_bridge import BrowserToolError

    handle, raw, root = owned_browser
    handle.bridge.open(root + '/workday_upload_ack.html?mode=duplicates-busy')
    snapshot = raw.workday_attachments_snapshot()
    widget = next(w for w in snapshot['widgets'] if w['kind'] == 'resume')
    assert not widget['complete'] and len(widget['items']) == 3
    with pytest.raises(BrowserToolError):
        handle.bridge.remove_duplicate_attachment(widget['widget_id'], 'resume.pdf', expected_count=3)
    current = raw.workday_attachments_snapshot()
    assert len(next(w for w in current['widgets'] if w['kind'] == 'resume')['items']) == 3
    assert 'Upload events: 0' in raw.page_text()


def test_owned_session_rejects_unscoped_duplicate_recovery(owned_browser):
    """An opaque widget and a matching count alone do not authorize S6 recovery."""
    from src.workflow.browser_bridge import BrowserToolError

    handle, raw, root = owned_browser
    handle.bridge.open(root + '/workday_upload_ack.html?mode=duplicates')
    snapshot = handle.bridge.workday_attachments_snapshot()
    widget = next(w for w in snapshot['widgets'] if w['kind'] == 'resume')
    with pytest.raises(BrowserToolError):
        handle.bridge.remove_duplicate_attachment(widget['widget_id'], 'resume.pdf', expected_count=3)
    current = raw.workday_attachments_snapshot()
    assert len(next(w for w in current['widgets'] if w['kind'] == 'resume')['items']) == 3
    assert 'Upload events: 0' in raw.page_text()


def test_resume_requires_observed_target_not_merely_same_host(owned_browser):
    from src.workflow.browser_bridge import BrowserToolError
    from src.workflow.session_runtime import SessionHalted

    handle, raw, root = owned_browser
    handle.bridge.open(root + '/workday_history_cards.html?seed=matched')
    authority = handle.authority
    authority.request_control('wf', 'takeover', generation=handle.generation, operation_key='takeover')
    assert handle.poll()
    raw.navigate(root + '/workday_upload_ack.html?mode=existing')
    control = authority.request_control('wf', 'resume', generation=handle.generation, operation_key='resume-other-job')
    with pytest.raises((ValueError, BrowserToolError, SessionHalted)):
        handle.poll()
    state = authority.projection()['sessions'][0]
    assert state['owner'] == 'human' and state['requested_action'] == 'resume'
    assert authority.pending_control(handle.session_id, handle.generation, 'worker')['command_id'] == control['command_id']


def test_loading_history_never_adds_or_edits_records(owned_browser):
    from src.workflow.workday_history import WorkdayHistoryFiller
    from test_browser_tools_live import _approved

    handle, raw, root = owned_browser
    handle.bridge.open(root + '/workday_history_loading.html')
    calls = []
    original = handle.call
    def record(tool, params, **kwargs):
        calls.append(tool)
        return original(tool, params, **kwargs)
    handle.call = record
    job = _approved(record_id='job-1', employer='Acme Corp', title='Engineer', start_date='01/2019')
    result = WorkdayHistoryFiller(handle.bridge, employment=[job]).run()
    assert result.status == 'needs_input'
    assert result.actions == 0 and 'workday_history_act' not in calls
    assert raw.workday_history_snapshot()['sections']['employment']['loading']


def test_transport_loss_during_takeover_does_not_release_or_retry_unknown_tab(tmp_path):
    from src.workflow.browser_bridge import BrowserToolError
    from test_s6_handle import LocalTransport

    class BrokenObservation(LocalTransport):
        def call(self, tool, params):
            if tool == 'page_state':
                self.calls.append(tool)
                raise BrowserToolError('bridge_failed', 'synthetic observation unavailable')
            return super().call(tool, params)

    authority = SessionAuthority(WorkflowStore(tmp_path / 'state.sqlite'))
    authority.worker_heartbeat('worker')
    authority.request_start('wf', case_id='case', url='https://one.invalid/apply')
    row = authority.claim_next('worker')
    raw = BrokenObservation()
    handle = OwnedBrowser(authority, row, 'worker', BrowserBridge(raw))
    handle.bridge.open('https://one.invalid/apply')
    authority.request_control('wf', 'takeover', generation=row['generation'], operation_key='takeover')
    with pytest.raises(BrowserToolError):
        handle.poll()
    state = authority.projection()['sessions'][0]
    assert state['owner'] == 'agent' and state['slot'] == 1 and state['requested_action'] == 'takeover'
    assert not handle.ever_human_owned and 'close' not in raw.calls


def test_owned_history_snapshot_drift_stops_existing_record_writes(owned_browser):
    from src.workflow.workday_history import WorkdayHistoryFiller
    from test_browser_tools_live import _approved

    handle, raw, root = owned_browser
    handle.bridge.open(root + '/workday_history_cards.html?seed=matched')
    original = handle.bridge.workday_history_snapshot
    reads = []
    def snapshot():
        value = original()
        reads.append(1)
        # After the original settled observations, this card disappears from
        # a newly incomplete inventory before reconcile would write to it.
        if len(reads) >= 5:
            value['sections']['employment']['loading'] = True
            value['sections']['employment']['cards'] = []
        return value
    handle.bridge.workday_history_snapshot = snapshot
    calls = []
    call = handle.call
    def record(tool, params, **kwargs):
        calls.append(tool)
        return call(tool, params, **kwargs)
    handle.call = record
    job = _approved(record_id='job-1', employer='Globex', title='Analyst',
                    start_date='03/2015', end_date='12/2018', location='Synthetic new location')
    outcome = WorkdayHistoryFiller(handle.bridge, employment=[job], sleep=lambda _: None).run()
    assert outcome.status == 'needs_input'
    assert 'workday_history_act' not in calls


def test_owned_history_same_key_replaced_record_cannot_be_written(owned_browser):
    from src.workflow.workday_history import WorkdayHistoryFiller
    from test_browser_tools_live import _approved

    handle, raw, root = owned_browser
    handle.bridge.open(root + '/workday_history_cards.html?seed=matched')
    original = handle.bridge.workday_history_snapshot
    reads = []
    def snapshot():
        value = original()
        reads.append(1)
        if len(reads) >= 6:
            cards = value['sections']['employment']['cards']
            target = next(card for card in cards if card['key'] == 'workExperience-3')
            target['values']['employer'] = 'Different employer'
            target['values']['title'] = 'Different title'
        return value
    handle.bridge.workday_history_snapshot = snapshot
    calls = []
    call = handle.call
    def record(tool, params, **kwargs):
        calls.append(tool)
        return call(tool, params, **kwargs)
    handle.call = record
    job = _approved(record_id='job-1', employer='Globex', title='Analyst',
                    start_date='03/2015', end_date='12/2018', location='Synthetic new location')
    outcome = WorkdayHistoryFiller(handle.bridge, employment=[job], sleep=lambda _: None).run()
    assert outcome.status == 'needs_input'
    assert 'workday_history_act' not in calls


def test_owned_history_same_key_changed_target_value_is_not_overwritten(owned_browser):
    from src.workflow.workday_history import WorkdayHistoryFiller
    from test_browser_tools_live import _approved

    handle, raw, root = owned_browser
    handle.bridge.open(root + '/workday_history_cards.html?seed=matched')
    original = handle.bridge.workday_history_snapshot
    reads = []
    def snapshot():
        value = original()
        reads.append(1)
        # Location was blank at the decision read; it changes before the
        # immediately pre-actuation read while identity and keys stay the same.
        if len(reads) >= 7:
            target = next(card for card in value['sections']['employment']['cards']
                          if card['key'] == 'workExperience-3')
            target['values']['location'] = 'Human-entered location'
        return value
    handle.bridge.workday_history_snapshot = snapshot
    calls = []
    call = handle.call
    def record(tool, params, **kwargs):
        calls.append((tool, dict(params)))
        return call(tool, params, **kwargs)
    handle.call = record
    job = _approved(record_id='job-1', employer='Globex', title='Analyst',
                    start_date='03/2015', end_date='12/2018', location='Synthetic new location')
    outcome = WorkdayHistoryFiller(handle.bridge, employment=[job], sleep=lambda _: None).run()
    assert outcome.status == 'needs_input'
    assert not any(tool == 'workday_history_act' and params.get('field') == 'location'
                   for tool, params in calls)


def test_history_dom_change_at_actuator_boundary_refuses_write(owned_browser):
    from src.workflow.workday_history import WorkdayHistoryFiller
    from test_browser_tools_live import _approved

    handle, raw, root = owned_browser
    handle.bridge.open(root + '/workday_history_cards.html?seed=matched')
    original_call = handle.call
    calls = []
    def change_before_node(tool, params, **kwargs):
        if tool == 'workday_history_act' and params.get('field') == 'location':
            # Simulate another human editing after Python's last observation,
            # immediately before Node receives the mutation request.
            fields = raw.list_fields()
            field = next(f for f in fields if f.history_key == 'workExperience-3' and f.history_field == 'location')
            raw.answer_field(field.field_id, 'Human-entered location')
        result = original_call(tool, params, **kwargs)
        calls.append((tool, dict(params)))
        return result
    handle.call = change_before_node
    job = _approved(record_id='job-1', employer='Globex', title='Analyst',
                    start_date='03/2015', end_date='12/2018', location='Synthetic new location')
    outcome = WorkdayHistoryFiller(handle.bridge, employment=[job], sleep=lambda _: None).run()
    assert outcome.status == 'needs_input'
    card = next(card for card in raw.workday_history_snapshot()['sections']['employment']['cards']
                if card['key'] == 'workExperience-3')
    assert card['values']['location'] == 'Human-entered location'


def test_scoped_attachment_recovery_requires_worker_observation_and_approved_artifact(owned_browser, tmp_path):
    from test_step8_preparation import _approved_resume_case
    from s5_test_support import bind_legacy_fixture
    from src.workflow.browser_bridge import BrowserToolError

    old_handle, raw, root = owned_browser
    store, workflow, draft = _approved_resume_case(tmp_path)
    pdf = tmp_path / 'resume.pdf'
    pdf.write_bytes(b'%PDF synthetic recovery evidence')
    bind_legacy_fixture(store, workflow, pdf)
    artifact = store.list_artifacts(workflow.workflow_id)[-1]
    store.record_workflow_events(workflow.workflow_id, [{
        'event_type': 'RESUME_ATTACHMENT_VERIFIED', 'digest': artifact['digest'], 'filename': pdf.name}])
    authority = SessionAuthority(store)
    authority.worker_heartbeat('recovery-worker')
    authority.request_start(workflow.workflow_id, case_id=workflow.application_case_id or 'case_'+workflow.workflow_id,
                            url=root + '/workday_upload_ack.html?mode=duplicates')
    row = authority.claim_next('recovery-worker')
    handle = OwnedBrowser(authority, row, 'recovery-worker', raw)
    handle.bridge.open(root + '/workday_upload_ack.html?mode=duplicates')
    authority.set_wait(row['session_id'], row['generation'], 'recovery-worker', 'NEEDS_INPUT')
    handle._takeover_url = root + '/workday_upload_ack.html?mode=duplicates'
    import json, threading
    from src.workflow import ui_server as ui
    from src.workflow.approval_service import ApprovalService
    from src.workflow.session_runtime import WorkerSessionManager
    manager = object.__new__(WorkerSessionManager)
    manager._control_threads = {}
    manager.authority, manager.worker_id = authority, 'recovery-worker'
    manager.handles = {row['session_id']:handle}
    manager.running = set(); manager._guard = threading.RLock(); manager._stop = threading.Event()
    ui.set_ui_workflow_context(ui.build_ui_workflow_context(store=store, approval_service=ApprovalService(store)))
    route = '/api/workflows/' + workflow.workflow_id + '/apply-recovery'
    status, _, payload = ui.route_post(route, {'action':'observe_attachment','generation':row['generation'], 'operation_key':'inspect'})
    assert status == 200
    inspect = json.loads(payload)['recovery']
    assert inspect['status'] == 'requested'
    manager.tick()
    from test_s6_worker import wait_for
    wait_for(lambda: authority.recovery_status(workflow.workflow_id, inspect['command_id'])['status'] == 'succeeded')
    status, _, payload = ui.route_get(route + '/' + inspect['command_id'])
    assert status == 200
    inspected = json.loads(payload)['recovery']
    assert inspected['status'] == 'succeeded'
    observation = inspected['result']
    request = {**observation, 'operation_key': 'recover-once'}
    bound,url,fp,observed_at=handle._attachment_observation
    handle._attachment_observation=(bound,url,fp,observed_at-61)
    with pytest.raises(ValueError,match='expired'):
        handle.recover_duplicate_attachment(request)
    observation=handle.observe_recovery_attachment()
    request={**observation,'operation_key':'recover-once'}
    for field, value in [('workflow_id', 'forged-workflow'), ('case_id', 'forged-case'),
                         ('slot', 'other'), ('artifact_digest', 'sha256:forged'),
                         ('expected_count', 2), ('widget_id', 'forged-owner'),
                         ('observation_id', 'stale-observation')]:
        with pytest.raises((ValueError, BrowserToolError)):
            handle.recover_duplicate_attachment({**request, field: value})
    body = {'action':'remove_attachment','generation':row['generation'], 'operation_key':request['operation_key'],
            'observation':observation}
    assert ui.route_post(route, body)[0] == 409  # explicit operator confirmation
    status, _, payload = ui.route_post(route, {**body, 'confirm':True})
    assert status == 200
    command = json.loads(payload)['recovery']
    manager.tick()
    wait_for(lambda: authority.recovery_status(workflow.workflow_id, command['command_id'])['status'] not in {'requested','executing'})
    completed = authority.recovery_status(workflow.workflow_id, command['command_id'])
    assert completed['status'] == 'succeeded'
    assert completed['result']['remaining'] == 2
    assert authority.request_recovery(workflow.workflow_id, 'remove_attachment', generation=row['generation'],
                                      operation_key=request['operation_key'], observation=observation) == completed
    manager.tick()
    assert raw.workday_attachments_snapshot()['widgets'][0]['items'] == [
        {'filename': 'resume.pdf', 'successful': True}, {'filename': 'resume.pdf', 'successful': True}]
    assert 'Upload events: 0' in raw.page_text()


def test_normal_ui_scoped_attachment_recovery_requires_explicit_confirmation(owned_browser, tmp_path, monkeypatch):
    from test_step8_preparation import _approved_resume_case
    from s5_test_support import bind_legacy_fixture
    from src.workflow import ui_server as ui
    from src.workflow.approval_service import ApprovalService
    from src.workflow.session_runtime import WorkerSessionManager
    from playwright.sync_api import sync_playwright, expect

    monkeypatch.setenv('GCE_UI_VARIANT','reviewed')
    old_handle, raw, root = owned_browser
    store, workflow, draft = _approved_resume_case(tmp_path)
    pdf=tmp_path/'resume.pdf';pdf.write_bytes(b'%PDF synthetic recovery')
    bind_legacy_fixture(store,workflow,pdf);artifact=store.list_artifacts(workflow.workflow_id)[-1]
    store.record_workflow_events(workflow.workflow_id,[{'event_type':'RESUME_ATTACHMENT_VERIFIED','digest':artifact['digest'],'filename':pdf.name}])
    authority=SessionAuthority(store);authority.worker_heartbeat('worker')
    target=root+'/workday_upload_ack.html?mode=duplicates'
    authority.request_start(workflow.workflow_id,case_id=workflow.application_case_id or 'case_'+workflow.workflow_id,url=target)
    row=authority.claim_next('worker');handle=OwnedBrowser(authority,row,'worker',raw);handle.bridge.open(target)
    authority.set_wait(row['session_id'],row['generation'],'worker','NEEDS_INPUT');handle._takeover_url=target
    manager=object.__new__(WorkerSessionManager);manager.authority=authority;manager.worker_id='worker'
    manager._control_threads = {}
    manager.handles={row['session_id']:handle};manager.running=set();manager._guard=threading.RLock();manager._stop=threading.Event()
    loop=threading.Thread(target=lambda: [manager.tick() for _ in iter(lambda: manager._stop.wait(.05),True)],daemon=True);loop.start()
    server=ui.make_server(context=ui.build_ui_workflow_context(store=store,approval_service=ApprovalService(store)))
    server_thread=threading.Thread(target=server.serve_forever,daemon=True);server_thread.start()
    url='http://127.0.0.1:'+str(server.server_address[1])
    try:
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True);page=browser.new_page();errors=[]
            page.on('pageerror',lambda e:errors.append(str(e)))
            page.goto(url+'/#sessions')
            article=page.locator('#sessions-body article').filter(has_text=workflow.workflow_id)
            article.locator('[data-recovery-inspect]').click()
            expect(article.locator('[data-recovery-result]')).to_contain_text('3 successful matching filenames',timeout=10000)
            article.locator('[data-recovery-remove]').click()
            expect(article.locator('[data-recovery-status]')).to_contain_text('Confirm the exact')
            assert len(raw.workday_attachments_snapshot()['widgets'][0]['items'])==3
            # New snapshot invalidated the opaque owner; inspect again before confirmation.
            article.locator('[data-recovery-inspect]').click()
            expect(article.locator('[data-recovery-status]')).to_contain_text('Fresh owned inventory observed',timeout=10000)
            expect(article.locator('[data-recovery-result]')).to_contain_text('3 successful matching filenames',timeout=10000)
            article.locator('[data-recovery-confirm]').check()
            article.locator('[data-recovery-remove]').click()
            expect(article.locator('[data-recovery-status]')).to_contain_text('Worker verified one removal',timeout=10000)
            assert len(raw.workday_attachments_snapshot()['widgets'][0]['items'])==2
            assert not errors,errors
            browser.close()
    finally:
        manager._stop.set();loop.join(5);server.shutdown();server.server_close();server_thread.join(5)


def test_attachment_same_url_reload_invalidates_owned_inventory(owned_browser):
    from src.workflow.browser_bridge import BrowserToolError
    handle, raw, root = owned_browser
    url = root + '/workday_upload_ack.html?mode=duplicates'
    handle.bridge.open(url)
    old = next(w for w in raw.workday_attachments_snapshot()['widgets'] if w['kind']=='resume')
    # A browser reload to the exact same URL may recreate the same-looking rows.
    raw.navigate(url)
    with pytest.raises(BrowserToolError):
        raw.remove_duplicate_attachment(old['widget_id'], 'resume.pdf', expected_count=3)
    assert len(next(w for w in raw.workday_attachments_snapshot()['widgets'] if w['kind']=='resume')['items']) == 3


def test_uncertain_mutation_cannot_be_followed_by_automatic_new_removal(tmp_path):
    clock=[100.0];a=SessionAuthority(WorkflowStore(tmp_path/'state.sqlite'),clock=lambda:clock[0],lease_seconds=10)
    a.worker_heartbeat('worker');a.request_start('wf',case_id='case',url='https://one.invalid/apply')
    row=a.claim_next('worker');a.acknowledge_open(row['session_id'],row['generation'],'worker')
    a.set_wait(row['session_id'],row['generation'],'worker','NEEDS_INPUT')
    observation={'workflow_id':'wf','case_id':'case','session_id':row['session_id'],'generation':row['generation'],
        'slot':'resume','artifact_id':'art','artifact_digest':'sha256:synthetic','filename':'resume.pdf',
        'widget_id':'owner','expected_count':3,'observation_id':'observation'}
    command=a.request_recovery('wf','remove_attachment',generation=row['generation'],operation_key='first',observation=observation)
    a.claim_recovery(row['session_id'],row['generation'],'worker')
    a.finish_recovery(command['command_id'],row['session_id'],row['generation'],'worker',status='uncertain',result={})
    with pytest.raises(ValueError,match='manual reconciliation'):
        a.request_recovery('wf','remove_attachment',generation=row['generation'],operation_key='second',observation=observation)
    assert a.request_recovery('wf','remove_attachment',generation=row['generation'],operation_key='first',observation=observation)['status']=='uncertain'


def test_attachment_recovery_rechecks_artifact_and_dom_owner(owned_browser,tmp_path):
    from test_step8_preparation import _approved_resume_case
    from s5_test_support import bind_legacy_fixture
    from src.workflow.browser_bridge import BrowserToolError

    old,raw,root=owned_browser
    store,workflow,draft=_approved_resume_case(tmp_path)
    pdf=tmp_path/'resume.pdf';pdf.write_bytes(b'%PDF original synthetic')
    bind_legacy_fixture(store,workflow,pdf);artifact=store.list_artifacts(workflow.workflow_id)[-1]
    store.record_workflow_events(workflow.workflow_id,[{'event_type':'RESUME_ATTACHMENT_VERIFIED','digest':artifact['digest'],'filename':pdf.name}])
    a=SessionAuthority(store);a.worker_heartbeat('worker');url=root+'/workday_upload_ack.html?mode=duplicates'
    a.request_start(workflow.workflow_id,case_id=workflow.application_case_id or 'case_'+workflow.workflow_id,url=url)
    row=a.claim_next('worker');handle=OwnedBrowser(a,row,'worker',raw);handle.bridge.open(url)
    a.set_wait(row['session_id'],row['generation'],'worker','NEEDS_INPUT');handle._takeover_url=url
    observation=handle.observe_recovery_attachment()
    pdf.write_bytes(b'%PDF altered synthetic')
    with pytest.raises(ValueError,match='approved resume'):
        handle.recover_duplicate_attachment({**observation,'operation_key':'tampered'})
    pdf.write_bytes(b'%PDF original synthetic')
    observation=handle.observe_recovery_attachment()
    raw.navigate(root+'/workday_upload_ack.html?mode=existing')
    with pytest.raises(ValueError,match='stale'):
        handle.recover_duplicate_attachment({**observation,'operation_key':'changed-page'})
    raw.navigate(url)
    observation=handle.observe_recovery_attachment()
    raw.workday_attachments_snapshot()  # replace the opaque owner without changing filenames/count
    with pytest.raises(BrowserToolError):
        handle.recover_duplicate_attachment({**observation,'operation_key':'stale-owner'})
    assert len(raw.workday_attachments_snapshot()['widgets'][0]['items'])==3


def test_takeover_refuses_a_changed_waiting_application(owned_browser):
    handle,raw,root=owned_browser
    original=root+'/workday_history_cards.html?seed=matched'
    handle.bridge.open(original)
    handle._takeover_url=original
    handle.authority.set_wait(handle.session_id,handle.generation,handle.worker_id,'NEEDS_INPUT')
    raw.navigate(root+'/workday_upload_ack.html?mode=existing')
    handle.authority.request_control('wf','takeover',generation=handle.generation,operation_key='takeover-other-page')
    with pytest.raises(ValueError,match='identity'):
        handle.poll()
    state=handle.authority.projection()['sessions'][0]
    assert state['owner']=='paused' and state['requested_action']=='takeover'


def test_normal_ui_keeps_complete_history_including_blank_card_without_portal_writes(owned_browser,tmp_path,monkeypatch):
    """Keep is an explicit evidence-bound decision, never a portal mutation or final approval."""
    from test_step8_preparation import _approved_resume_case
    from src.workflow import ui_server as ui
    from src.workflow.approval_service import ApprovalService
    from src.workflow.session_runtime import WorkerSessionManager
    from playwright.sync_api import sync_playwright,expect
    monkeypatch.setenv('GCE_UI_VARIANT','reviewed')
    _,raw,root=owned_browser;store,workflow,_=_approved_resume_case(tmp_path)
    authority=SessionAuthority(store);authority.worker_heartbeat('history-worker')
    target=root+'/workday_history_cards.html?seed=matched-with-blank'
    authority.request_start(workflow.workflow_id,case_id=workflow.application_case_id or 'case_'+workflow.workflow_id,url=target)
    row=authority.claim_next('history-worker');handle=OwnedBrowser(authority,row,'history-worker',raw);handle.bridge.open(target)
    authority.set_wait(row['session_id'],row['generation'],'history-worker','NEEDS_INPUT');handle._takeover_url=target
    before=raw.workday_history_snapshot()['sections'];calls=[];original=raw._call
    def observe_calls(tool,params=None):calls.append(tool);return original(tool,params)
    raw._call=observe_calls
    manager=object.__new__(WorkerSessionManager);manager.authority=authority;manager.worker_id='history-worker'
    manager._control_threads = {}
    manager.handles={row['session_id']:handle};manager.running=set();manager._guard=threading.RLock();manager._stop=threading.Event()
    loop=threading.Thread(target=lambda:[manager.tick() for _ in iter(lambda:manager._stop.wait(.05),True)],daemon=True);loop.start()
    server=ui.make_server(context=ui.build_ui_workflow_context(store=store,approval_service=ApprovalService(store)))
    server_thread=threading.Thread(target=server.serve_forever,daemon=True);server_thread.start();url='http://127.0.0.1:'+str(server.server_address[1])
    try:
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True);page=browser.new_page();page.goto(url+'/#sessions')
            article=page.locator('#sessions-body article').filter(has_text=workflow.workflow_id)
            expect(article.locator('[data-history-inspect]')).to_be_visible(timeout=5000)
            article.locator('[data-history-inspect]').click()
            expect(article.locator('[data-history-result]')).to_contain_text('3 records',timeout=10000)
            expect(article.locator('[data-history-result]')).to_contain_text('1 blank')
            article.locator('[data-history-keep]').click()
            expect(article.locator('[data-history-status]')).to_contain_text('kept unchanged',timeout=10000)
            assert raw.workday_history_snapshot()['sections']==before
            assert not set(calls)&{'workday_history_act','answer_field','click','upload','remove_duplicate_attachment'}
            with store._read() as c:
                commands=[tuple(r) for r in c.execute("SELECT action,status FROM browser_session_recovery ORDER BY created_at")]
            assert ('keep_history','succeeded') in commands
            assert authority.projection()['sessions'][0]['state']=='NEEDS_INPUT'
            browser.close()
    finally:manager._stop.set();loop.join(5);server.shutdown();server.server_close();server_thread.join(5)


def test_history_keep_rejects_stale_owner_changed_identity_and_expired_observation(owned_browser):
    handle,raw,root=owned_browser;url=root+'/workday_history_cards.html?seed=matched-with-blank'
    handle.bridge.open(url);handle.authority.set_wait(handle.session_id,handle.generation,'worker','NEEDS_INPUT');handle._takeover_url=url
    observed=handle.observe_recovery_history();assert observed['record_count']==3 and observed['blank_count']==1
    with pytest.raises(ValueError,match='identity'):
        handle.keep_recovery_history({**observed,'workflow_id':'other-workflow'})
    saved=handle._history_observation;handle._history_observation=(saved[0],saved[1],saved[2],saved[3]-61)
    with pytest.raises(ValueError,match='expired'):handle.keep_recovery_history(observed)
    observed=handle.observe_recovery_history()
    raw.navigate(url)  # same URL and values, but a different DOM/document owner
    with pytest.raises(ValueError,match='stale'):handle.keep_recovery_history(observed)
    after=raw.workday_history_snapshot()['sections']['employment']['cards']
    assert len(after)==3 and sum(not any(str(v or '').strip() for k,v in c['values'].items() if k!='current') for c in after)==1


def test_history_loading_refuses_keep_observation_without_portal_writes(owned_browser):
    handle,raw,root=owned_browser;url=root+'/workday_history_cards.html?seed=matched-loading'
    handle.bridge.open(url);handle.authority.set_wait(handle.session_id,handle.generation,'worker','NEEDS_INPUT');handle._takeover_url=url
    before=raw.workday_history_snapshot()['sections']
    with pytest.raises(ValueError,match='loading'):handle.observe_recovery_history()
    assert raw.workday_history_snapshot()['sections']==before
    assert handle._history_observation is None


def test_normal_ui_stop_is_reachable_during_history_observation(owned_browser,tmp_path,monkeypatch):
    import time
    from test_step8_preparation import _approved_resume_case
    from src.workflow import ui_server as ui
    from src.workflow.approval_service import ApprovalService
    from src.workflow.session_runtime import WorkerSessionManager
    from playwright.sync_api import sync_playwright,expect
    from test_s6_worker import wait_for
    monkeypatch.setenv('GCE_UI_VARIANT','reviewed');_,raw,root=owned_browser;store,workflow,_=_approved_resume_case(tmp_path)
    authority=SessionAuthority(store);authority.worker_heartbeat('history-worker');target=root+'/workday_history_cards.html?seed=matched-with-blank'
    authority.request_start(workflow.workflow_id,case_id=workflow.application_case_id or 'case_'+workflow.workflow_id,url=target)
    row=authority.claim_next('history-worker');handle=OwnedBrowser(authority,row,'history-worker',raw);handle.bridge.open(target)
    authority.set_wait(row['session_id'],row['generation'],'history-worker','NEEDS_INPUT');handle._takeover_url=target
    entered=threading.Event();release=threading.Event();original=raw.workday_history_snapshot;calls=[];real_call=raw._call
    def slow_snapshot():entered.set();assert release.wait(8);return original()
    def track(tool,params=None):calls.append((tool,time.time()));return real_call(tool,params)
    raw.workday_history_snapshot=slow_snapshot;raw._call=track
    manager=object.__new__(WorkerSessionManager);manager.authority=authority;manager.worker_id='history-worker';manager.handles={row['session_id']:handle};manager.running=set();manager._guard=threading.RLock();manager._stop=threading.Event()
    manager._control_threads = {}
    loop=threading.Thread(target=lambda:[manager.tick() for _ in iter(lambda:manager._stop.wait(.05),True)],daemon=True);loop.start()
    server=ui.make_server(context=ui.build_ui_workflow_context(store=store,approval_service=ApprovalService(store)));server_thread=threading.Thread(target=server.serve_forever,daemon=True);server_thread.start();url='http://127.0.0.1:'+str(server.server_address[1])
    try:
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True);page=browser.new_page();page.goto(url+'/#sessions')
            article=page.locator('#sessions-body article').filter(has_text=workflow.workflow_id)
            article.locator('[data-history-inspect]').click();assert entered.wait(5)
            page.locator('#sessions-refresh').click()
            expect(article.locator('[data-session-action="stop"]')).to_be_enabled(timeout=3000)
            article.locator('[data-session-action="stop"]').click()
            wait_for(lambda:authority.projection()['sessions'][0]['requested_action']=='stop')
            assert authority.projection()['sessions'][0]['live']
            release.set();wait_for(lambda:authority.projection()['sessions'][0]['state']=='STOPPED')
            with store._read() as c:
                ack=c.execute("SELECT acknowledged_at FROM browser_session_controls WHERE action='stop'").fetchone()[0]
            assert all(timestamp<=ack for tool,timestamp in calls if tool not in {'close'})
            assert not set(tool for tool,_ in calls)&{'workday_history_act','answer_field','click','upload','remove_duplicate_attachment'}
            browser.close()
    finally:
        release.set();manager._stop.set();loop.join(5);server.shutdown();server.server_close();server_thread.join(5)

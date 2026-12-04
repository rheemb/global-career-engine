"""Session controls are privileged local mutations, not cross-origin commands."""
import http.client
import json
import threading

from src.db.workflow_store import WorkflowStore
from src.workflow import ui_server as ui
from src.workflow.approval_service import ApprovalService
from src.workflow.session_manager import SessionAuthority


def test_foreign_origin_cannot_control_a_session(tmp_path):
    store = WorkflowStore(tmp_path / 'state.sqlite')
    authority = SessionAuthority(store)
    authority.request_start('wf', case_id='case', url='https://one.invalid/apply')
    server = ui.make_server(context=ui.build_ui_workflow_context(store=store, approval_service=ApprovalService(store)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    conn = http.client.HTTPConnection('127.0.0.1', server.server_address[1], timeout=5)
    try:
        body = json.dumps({'action': 'stop', 'generation': 0, 'operation_key': 'foreign'})
        conn.request('POST', '/api/workflows/wf/apply-control', body,
                     {'Content-Type': 'application/json', 'Origin': 'https://attacker.invalid', 'Sec-Fetch-Site': 'cross-site'})
        response = conn.getresponse()
        response.read()
        assert response.status == 403
        row = authority.projection()['sessions'][0]
        assert row['state'] == 'QUEUED' and not row['requested_action']
    finally:
        conn.close()
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_foreign_origin_cannot_request_or_read_recovery(tmp_path):
    store = WorkflowStore(tmp_path / 'state.sqlite')
    authority = SessionAuthority(store)
    authority.worker_heartbeat('worker')
    authority.request_start('wf',case_id='case',url='https://one.invalid/apply')
    row=authority.claim_next('worker');authority.acknowledge_open(row['session_id'],row['generation'],'worker')
    authority.set_wait(row['session_id'],row['generation'],'worker','NEEDS_INPUT')
    server=ui.make_server(context=ui.build_ui_workflow_context(store=store,approval_service=ApprovalService(store)))
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    conn=http.client.HTTPConnection('127.0.0.1',server.server_address[1],timeout=5)
    try:
        headers={'Content-Type':'application/json','Origin':'https://attacker.invalid','Sec-Fetch-Site':'cross-site'}
        conn.request('POST','/api/workflows/wf/apply-recovery',json.dumps({'action':'observe_attachment','generation':row['generation'],'operation_key':'x'}),headers)
        resp=conn.getresponse();resp.read();assert resp.status==403
        conn.request('GET','/api/workflows/wf/apply-recovery/unknown',headers=headers)
        resp=conn.getresponse();resp.read();assert resp.status==403
        with store._read() as c:assert c.execute('SELECT COUNT(*) FROM browser_session_recovery').fetchone()[0]==0
    finally:
        conn.close();server.shutdown();server.server_close();thread.join(5)

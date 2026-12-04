"""C4: a durable stop is acknowledged only after the owned browser confirms close."""

import pytest

from src.db.workflow_store import WorkflowStore
from src.workflow.browser_bridge import BrowserBridge, BrowserToolError
from src.workflow.session_manager import SessionAuthority
from src.workflow.session_runtime import OwnedBrowser
from test_s6_handle import LocalTransport


@pytest.mark.parametrize('close_result', [{}, {'closed': False}, {'closed': 'yes'}])
@pytest.mark.parametrize('action', ['stop', 'later'])
def test_stop_later_cannot_acknowledge_an_unconfirmed_close(tmp_path, action, close_result):
    class UnconfirmedClose(LocalTransport):
        def call(self, tool, params):
            if tool == 'close':
                self.calls.append(tool)
                return close_result
            return super().call(tool, params)

    authority = SessionAuthority(WorkflowStore(tmp_path / 'state.sqlite'))
    authority.worker_heartbeat('worker')
    authority.request_start('wf', case_id='case', url='https://one.invalid/apply')
    row = authority.claim_next('worker')
    raw = UnconfirmedClose()
    handle = OwnedBrowser(authority, row, 'worker', BrowserBridge(raw))
    handle.bridge.open('https://one.invalid/apply')
    control = authority.request_control('wf', action, generation=row['generation'], operation_key=action)

    with pytest.raises(BrowserToolError):
        handle.poll()

    state = authority.projection()['sessions'][0]
    assert state['slot'] == 1 and state['generation'] == row['generation']
    assert state['requested_action'] == action and not handle.closed
    assert authority.pending_control(row['session_id'], row['generation'], 'worker')['command_id'] == control['command_id']


def test_failed_close_is_not_retried_by_ordinary_tools(tmp_path):
    from src.workflow.session_runtime import SessionHalted

    class UnconfirmedClose(LocalTransport):
        def call(self, tool, params):
            if tool == 'close':
                self.calls.append(tool)
                return {'closed': False}
            return super().call(tool, params)

    authority = SessionAuthority(WorkflowStore(tmp_path / 'state.sqlite'))
    authority.worker_heartbeat('worker')
    authority.request_start('wf', case_id='case', url='https://one.invalid/apply')
    row = authority.claim_next('worker')
    raw = UnconfirmedClose()
    handle = OwnedBrowser(authority, row, 'worker', BrowserBridge(raw))
    handle.bridge.open('https://one.invalid/apply')
    authority.request_control('wf', 'stop', generation=row['generation'], operation_key='stop')
    with pytest.raises(BrowserToolError):
        handle.poll()
    calls = list(raw.calls)
    with pytest.raises(SessionHalted):
        handle.bridge.page_state()
    assert raw.calls == calls


def test_new_browser_process_without_a_session_cannot_acknowledge_close():
    from src.workflow.browser_bridge import StdioTransport
    transport = StdioTransport()
    try:
        assert transport.call('close', {}).get('closed') is False
    finally:
        transport.shutdown()


def test_worker_does_not_release_or_retry_when_stop_close_is_unverified(tmp_path):
    import threading
    from types import SimpleNamespace
    from src.workflow.session_runtime import WorkerSessionManager

    class UnconfirmedClose(LocalTransport):
        def call(self, tool, params):
            if tool == 'close':
                self.calls.append(tool)
                return {'closed': False}
            return super().call(tool, params)

    class LocalService:
        def prepare(self, workflow_id):
            self.session_handle.bridge.page_state()
            return SimpleNamespace(status='FAILED')

    authority = SessionAuthority(WorkflowStore(tmp_path / 'state.sqlite'))
    authority.worker_heartbeat('worker')
    authority.request_start('wf', case_id='case', url='https://one.invalid/apply')
    row = authority.claim_next('worker')
    raw = UnconfirmedClose()
    handle = OwnedBrowser(authority, row, 'worker', BrowserBridge(raw))
    handle.bridge.open('https://one.invalid/apply')
    authority.request_control('wf', 'stop', generation=row['generation'], operation_key='stop')
    manager = object.__new__(WorkerSessionManager)
    manager.service = LocalService()
    manager.authority = authority
    manager.worker_id = 'worker'
    manager.running = {row['session_id']}
    manager._guard = threading.RLock()
    manager._run(handle)

    state = authority.projection()['sessions'][0]
    assert state['slot'] == 1 and state['requested_action'] == 'stop'
    assert not handle.closed and handle.close_unverified
    assert raw.calls.count('close') == 1


def test_offline_control_cannot_be_labeled_acknowledged_before_worker_close(tmp_path):
    clock = [100.0]
    authority = SessionAuthority(WorkflowStore(tmp_path / 'state.sqlite'), clock=lambda: clock[0], lease_seconds=10)
    authority.worker_heartbeat('worker')
    authority.request_start('wf', case_id='case', url='https://one.invalid/apply')
    row = authority.claim_next('worker')
    authority.acknowledge_open(row['session_id'], row['generation'], 'worker')
    command = authority.request_control('wf', 'stop', generation=row['generation'], operation_key='offline-stop')
    assert command['status'] == 'requested'
    clock[0] = 111.0
    state = authority.projection()['sessions'][0]
    assert state['state'] == 'LOST' and not state['live']
    with authority.store._read() as conn:
        status = conn.execute('SELECT status,result FROM browser_session_controls WHERE command_id=?', (command['command_id'],)).fetchone()
    assert status['status'] == 'requested', 'Diagnostic reads do not rewrite command outcomes'
    authority.worker_heartbeat('replacement');assert authority.claim_next('replacement') is None
    with authority.store._read() as conn:
        status = conn.execute('SELECT status,result FROM browser_session_controls WHERE command_id=?', (command['command_id'],)).fetchone()
    assert status['status'] == 'worker_lost' and status['result'] == 'no_halt_acknowledgement'
    with pytest.raises(ValueError):
        authority.acknowledge_control(command['command_id'], row['generation'], 'worker', closed=True)


def test_ordinary_worker_failure_does_not_release_unverified_close(tmp_path):
    import threading
    from src.workflow.session_runtime import WorkerSessionManager

    class UnconfirmedClose(LocalTransport):
        def call(self, tool, params):
            if tool == 'close':
                self.calls.append(tool)
                return {'closed': False}
            return super().call(tool, params)

    class FailedService:
        def prepare(self, workflow_id):
            raise RuntimeError('synthetic failure')

    authority = SessionAuthority(WorkflowStore(tmp_path / 'state.sqlite'))
    authority.worker_heartbeat('worker')
    authority.request_start('wf', case_id='case', url='https://one.invalid/apply')
    row = authority.claim_next('worker')
    raw = UnconfirmedClose()
    handle = OwnedBrowser(authority, row, 'worker', BrowserBridge(raw))
    handle.bridge.open('https://one.invalid/apply')
    manager = object.__new__(WorkerSessionManager)
    manager.service = FailedService()
    manager.authority = authority
    manager.worker_id = 'worker'
    manager.running = {row['session_id']}
    manager._guard = threading.RLock()
    manager._run(handle)
    state = authority.projection()['sessions'][0]
    assert state['slot'] == 1 and not handle.closed and handle.close_unverified
    assert raw.calls.count('close') == 1

"""Bounded control-I/O/lease reproduction using the actual owner protocol."""
import threading
import time
from types import SimpleNamespace

import pytest

from src.db.workflow_store import WorkflowStore
from src.workflow.browser_bridge import BrowserBridge
from src.workflow.session_runtime import OwnedBrowser, WorkerSessionManager, SessionHalted


@pytest.mark.parametrize('action', ['resume', 'stop'])
@pytest.mark.parametrize('blocked', [False, True], ids=['control', 'blocked-observation'])
def test_control_observation_does_not_starve_owner_lease(tmp_path, action, blocked):
    entered, release = threading.Event(), threading.Event()
    if not blocked:
        release.set()
    class Transport:
        closed = False
        def call(self, tool, params):
            if tool in {'page_state', 'session_info'}:
                entered.set()
                assert release.wait(5), 'synthetic observation release was not signalled'
                return {'url': 'http://localhost/synthetic', 'fingerprint': 'owned', 'storage_state': {}}
            if tool == 'close':
                self.closed = True
                return {'closed': True}
            raise AssertionError('unexpected tool: ' + tool)
        def shutdown(self):
            pass
    transport = Transport()
    store = WorkflowStore(tmp_path / 'state.sqlite')
    def prepare(*args):
        raise SessionHalted()
    manager = WorkerSessionManager(SimpleNamespace(store=store, prepare=prepare), poll_seconds=.01)
    manager._stop.set()
    manager._thread.join(5)
    now = [time.time()]
    manager.authority.clock = lambda: now[0]
    try:
        authority = manager.authority
        authority.request_start('synthetic-workflow', case_id='synthetic-case', url='http://localhost/synthetic')
        row = authority.claim_next(manager.worker_id)
        assert row is not None
        handle = OwnedBrowser(authority, row, manager.worker_id, BrowserBridge(transport))
        handle.opened = True
        handle._takeover_url = 'http://localhost/synthetic'
        authority.acknowledge_open(handle.session_id, handle.generation, manager.worker_id)
        authority.set_wait(handle.session_id, handle.generation, manager.worker_id, 'NEEDS_INPUT')
        with manager._guard:
            manager.handles[handle.session_id] = handle
        command = authority.request_control('synthetic-workflow', action, generation=handle.generation, operation_key='explicit-'+action)
        manager._stop.clear()
        manager._thread = threading.Thread(target=manager._loop, daemon=True)
        manager._thread.start()
        assert entered.wait(2)
        # Simulate >one real lease, in small increments so an independent
        # manager heartbeat can run; no lease or browser wait is increased.
        for _ in range(35):
            now[0] += 1
            time.sleep(.025)
        with store._read() as connection:
            before = dict(connection.execute('SELECT * FROM browser_session_controls WHERE command_id=?', (command['command_id'],)).fetchone())
        if blocked:
            assert before['status'] == 'requested'
            assert before['acknowledged_at'] is None
            assert not transport.closed
            owned = authority.assert_owner(handle.session_id, handle.generation, manager.worker_id)
            assert owned['state'] != 'LOST'
        release.set()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with store._read() as connection:
                after = dict(connection.execute('SELECT * FROM browser_session_controls WHERE command_id=?', (command['command_id'],)).fetchone())
            if after['status'] == 'acknowledged':
                break
            time.sleep(.01)
        assert after['status'] == 'acknowledged', after
        if action == 'stop':
            assert transport.closed
    finally:
        release.set()
        manager.close_test_fixture()  # Only this test's synthetic transport.

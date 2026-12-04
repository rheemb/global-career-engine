"""S9 worker construction failures must settle their owned commands."""
from src.db.workflow_store import WorkflowStore
from src.workflow import worker
import pytest


def test_service_construction_failure_is_recorded_and_does_not_strand_lease(tmp_path,monkeypatch):
    store=WorkflowStore(tmp_path/'state.sqlite')
    command=store.enqueue_command('START_WORKFLOW',workflow_id='wf-synthetic',payload={'workflow':{}},dedupe_key='s9-construction')
    def broken(*args):raise ValueError('Synthetic incompatible pinned profile')
    monkeypatch.setattr(worker,'_service_for_command',broken)
    worker._run_worker_iteration(store)
    recorded=store.get_command(command.command_id)
    assert recorded.status=='failed'
    assert not recorded.lease_owner
    assert 'review pinned profile and configuration' in recorded.error
    assert 'Synthetic incompatible pinned profile' not in recorded.error


@pytest.mark.parametrize('component',['_application_executor_from_env','_application_preparation_from_env','WorkflowWorker'])
def test_any_pre_execution_construction_failure_settles_owned_lease(tmp_path,monkeypatch,component):
    store=WorkflowStore(tmp_path/'state.sqlite')
    command=store.enqueue_command('START_WORKFLOW',workflow_id='wf-setup',payload={'workflow':{}},dedupe_key='s9-setup')
    monkeypatch.setattr(worker,'_service_for_command',lambda *args:object())
    monkeypatch.setattr(worker,'_application_executor_from_env',lambda *args:None)
    monkeypatch.setattr(worker,'_application_preparation_from_env',lambda *args:None)
    def broken(*args,**kwargs):raise ValueError('Synthetic setup credential must not leak')
    monkeypatch.setattr(worker,component,broken)
    try:worker._run_worker_iteration(store)
    except ValueError:pass
    recorded=store.get_command(command.command_id)
    assert recorded.status=='failed' and not recorded.lease_owner
    assert 'Synthetic setup credential' not in recorded.error

"""Read projections must not compete for SQLite's single WAL writer.

An unrelated writer remains held until the observation has been recorded. This
is a causal lock control, not a load benchmark or a longer UI assertion wait.
"""
import json
import sys
import threading
import time
import traceback
from pathlib import Path

import pytest

from s5_test_support import package_case, observed_plan
from src.workflow import artifacts
from src.workflow.application_plan_builder import ApplicationPlanBuilder
from src.workflow.application_questions import ApplicationQuestionService
from src.workflow.approval_readiness import final_readiness
from src.workflow.domain import ApprovalAction
from src.workflow.approval_service import ApprovalService
from src.workflow.question_authority import AtomicStore


@pytest.mark.parametrize("projection", ["plan", "approval", "questions", "readiness"])
def test_s5_read_projection_does_not_require_writer(tmp_path, monkeypatch, projection):
    store, workflow, _, approvals, request = package_case(tmp_path, monkeypatch)
    approvals.resolve(request.approval_id, ApprovalAction.APPROVE, actor_id="synthetic-owner")
    generated = artifacts.generate_resume_pdf(store, workflow.workflow_id)
    assert generated['ok'], generated
    artifact = next(a for a in store.list_artifacts(workflow.workflow_id) if a['kind'] == 'resume_pdf')
    plan = ApplicationPlanBuilder(store).build(
        workflow, apply_url="https://example.invalid/apply",
        resume_artifact_id=artifact["artifact_id"], require_resume_binding=True,
    )
    plan = observed_plan(store, plan)
    calls = {
        "plan": lambda: (ApplicationPlanBuilder(store).get_plan(plan.plan_id),
                         ApplicationPlanBuilder(store).latest_plan(workflow.workflow_id)),
        "approval": lambda: (approvals.get_row(request.approval_id),
                             approvals.list_approvals(workflow_id=workflow.workflow_id)),
        "questions": lambda: ApplicationQuestionService(store).list_questions(workflow.workflow_id),
        "readiness": lambda: final_readiness(store, plan),
    }
    # First establish that this is an initialized, valid read path.
    control = calls[projection]()
    started, done = threading.Event(), threading.Event()
    result, errors = [], []
    def read():
        started.set()
        try:
            result.append(calls[projection]())
        except BaseException as exc:
            errors.append(repr(exc))
        finally:
            done.set()
    reader = threading.Thread(target=read, name="synthetic-s5-reader")
    wall, cpu = time.monotonic(), time.process_time()
    with store.transaction() as writer:
        assert writer.in_transaction
        reader.start()
        assert started.wait(1)
        completed_while_locked = done.wait(0.5)
        frame = sys._current_frames().get(reader.ident)
        stack = [(Path(f.filename).name, f.lineno, f.name)
                 for f in traceback.extract_stack(frame)] if frame else []
        diagnostic = {"projection": projection, "completed_while_writer_held": completed_while_locked,
                      "wall_seconds": round(time.monotonic() - wall, 4),
                      "process_cpu_seconds": round(time.process_time() - cpu, 4),
                      "reader_stack": stack}
        print("S5_LOCK_CONTROL " + json.dumps(diagnostic), flush=True)
    reader.join(6)
    assert not reader.is_alive(), diagnostic
    assert not errors, errors
    assert result == [control]
    assert completed_while_locked, diagnostic


def test_read_helpers_preserve_authority_transaction_connection(tmp_path, monkeypatch):
    store, _, _, approvals, request = package_case(tmp_path, monkeypatch)
    class RollbackControl(Exception):
        pass
    with pytest.raises(RollbackControl):
        with store.transaction() as connection:
            connection.execute("UPDATE approvals SET status='SUPERSEDED' WHERE approval_id=?", (request.approval_id,))
            atomic = AtomicStore(store, connection)
            # A new independent connection would see PENDING, and could allow
            # a stale decision. Reads inside authority mutations stay bound.
            assert ApprovalService(atomic).get_row(request.approval_id)['status'] == 'SUPERSEDED'
            assert ApprovalService(atomic).list_approvals()[0]['status'] == 'SUPERSEDED'
            raise RollbackControl()
    assert approvals.get_row(request.approval_id)['status'] == 'PENDING'

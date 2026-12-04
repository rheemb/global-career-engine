"""W23d (Rehearsal A) — an approved resume must still finalize its PDF.

Defect found live during RUNBOOK §8.1 rehearsal A: after
``approve_tailored_resume`` the graph honestly stops NEEDS_INPUT at the
intentionally unwired ``AUTHORIZE_APPLICATION`` node (contract asserted by
``tests/test_interrupt_gates.py`` ×3 and the W4 audit matrix), but the
worker's RESUME settlement skipped ``_finalize_workflow`` for *every*
NEEDS_INPUT status. No ``PDF_GENERATED`` ⇒ no Go Apply button ⇒ §8.1 A step
2 ("approve the resume, let the PDF finalize") was unreachable.

Design intent is finalize-on-approval: the UI ``/run`` route finalizes
unconditionally after draining commands, and the graph stop only says "the
*apply* phase is not graph-driven in this phase" — the draft itself is
approved and final.

Hermetic: temporary SQLite store, seeded durable state, stubbed renderer.
No network, no browser, no LLM.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from db.workflow_store import WorkflowStore
from workflow import worker as worker_mod
from workflow.domain import (
    ApprovalAction,
    ExecutionMode,
    InitiatorSource,
    TargetCountry,
    WorkflowInitiator,
    WorkflowState,
    WorkflowStatus,
)
from workflow.graph import STAGE_AUTHORIZE, HumanDecision
from workflow.worker import WorkflowWorker


def _seed(
    store: WorkflowStore,
    workflow_id: str,
    *,
    stage: str,
    status: WorkflowStatus,
) -> WorkflowState:
    """Durable state exactly as the graph left it at the given stop."""
    wf = WorkflowState(
        workflow_id=workflow_id,
        thread_id=workflow_id,
        execution_mode=ExecutionMode.UI,
        target_country=TargetCountry.US,
        destination_country_code="US",
        initiator=WorkflowInitiator(source=InitiatorSource.UI, actor_id="ui"),
        job_id=f"job-{workflow_id}",
        job_revision_id=f"job-{workflow_id}:1",
        status=status,
        current_stage=stage,
    )
    store.ensure_case(wf)
    store.save_checkpoint(workflow_id, workflow_id, {"workflow": wf, "node_trace": [stage]})
    return wf


class ApprovedResumeFinalizationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "state.sqlite")

    def test_approved_resume_at_disabled_authorize_finalizes_pdf(self) -> None:
        """The W23d defect: NEEDS_INPUT *at the disabled apply stage* finalizes.

        Drives the exact production path: a pending RESUME command claimed by
        ``_run_worker_iteration`` → real service reconstruction → real graph
        resume entering at AUTHORIZE_APPLICATION (unwired → honest
        NEEDS_INPUT stop) → settlement must still finalize the approved draft
        to PDF_GENERATED (renderer stubbed).
        """
        _seed(self.store, "wf-approved", stage=STAGE_AUTHORIZE, status=WorkflowStatus.NEEDS_INPUT)
        worker = WorkflowWorker(self.store, object())
        worker.enqueue_resume(
            "wf-approved",
            HumanDecision(action=ApprovalAction.APPROVE, actor_id="owner"),
        )

        with patch.object(
            WorkflowStore, "latest_resume_draft", return_value={"sections": []}
        ), patch(
            "src.workflow.artifacts.generate_resume_pdf",
            return_value={"ok": True, "pdf_path": str(Path(self._tmp.name) / "resume.pdf")},
        ), patch(
            "src.workflow.review.ensure_alignment", return_value=None
        ), patch(
            "src.workflow.agent_control.is_paused", return_value=False
        ):
            processed = worker_mod._run_worker_iteration(self.store)

        self.assertEqual(processed, worker_mod.COMMAND_RESUME)
        state = self.store.load_graph_state("wf-approved")
        self.assertIsNotNone(state)
        self.assertEqual(
            state["workflow"].status,
            WorkflowStatus.PDF_GENERATED,
            "an approved resume at the disabled AUTHORIZE_APPLICATION stop must finalize",
        )
        command = self.store.get_command(
            next(c.command_id for c in self.store.list_commands() if c.workflow_id == "wf-approved")
        )
        self.assertEqual(command.status, "done")

    def test_claim_blocked_resume_still_skips_finalization(self) -> None:
        """Guard: NEEDS_INPUT at VALIDATE_CLAIMS (draft not final) never finalizes."""
        _seed(self.store, "wf-blocked", stage="VALIDATE_CLAIMS", status=WorkflowStatus.NEEDS_INPUT)
        command = SimpleNamespace(
            command_id="cmd-blocked",
            command_type=worker_mod.COMMAND_RESUME,
            workflow_id="wf-blocked",
        )
        result = SimpleNamespace(status="NEEDS_INPUT", workflow_id="wf-blocked")
        with patch.object(WorkflowStore, "claim_command", return_value=command), patch.object(
            worker_mod, "_service_for_command", return_value=object()
        ), patch.object(worker_mod, "_application_executor_from_env", return_value=None), patch.object(
            worker_mod, "_application_preparation_from_env", return_value=None
        ), patch.object(
            worker_mod.WorkflowWorker, "process_claimed", return_value=(result, command)
        ), patch.object(
            worker_mod, "_finalize_workflow"
        ) as finalize, patch(
            "src.workflow.agent_control.is_paused", return_value=False
        ):
            self.assertEqual(worker_mod._run_worker_iteration(self.store), worker_mod.COMMAND_RESUME)
        finalize.assert_not_called()

    def test_unknown_workflow_needs_input_still_skips_finalization(self) -> None:
        """Guard: NEEDS_INPUT with no durable state at the apply stage never finalizes."""
        command = SimpleNamespace(
            command_id="cmd-orphan",
            command_type=worker_mod.COMMAND_RESUME,
            workflow_id="wf-missing",
        )
        result = SimpleNamespace(status="NEEDS_INPUT", workflow_id="wf-missing")
        with patch.object(WorkflowStore, "claim_command", return_value=command), patch.object(
            worker_mod, "_service_for_command", return_value=object()
        ), patch.object(worker_mod, "_application_executor_from_env", return_value=None), patch.object(
            worker_mod, "_application_preparation_from_env", return_value=None
        ), patch.object(
            worker_mod.WorkflowWorker, "process_claimed", return_value=(result, command)
        ), patch.object(
            worker_mod, "_finalize_workflow"
        ) as finalize, patch(
            "src.workflow.agent_control.is_paused", return_value=False
        ):
            self.assertEqual(worker_mod._run_worker_iteration(self.store), worker_mod.COMMAND_RESUME)
        finalize.assert_not_called()


if __name__ == "__main__":
    unittest.main()

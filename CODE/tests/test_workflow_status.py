"""Tests for canonical manual workflow status updates (single + atomic bulk)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import src.workflow.ui_server as ui
from src.db.workflow_store import WorkflowStore
from src.workflow.approval_service import ApprovalService
from src.workflow.domain import (
    MANUAL_WORKFLOW_STATUSES,
    ExecutionMode,
    InitiatorSource,
    TargetCountry,
    WorkflowInitiator,
    WorkflowState,
    WorkflowStatus,
    parse_manual_status,
)
from src.workflow.human_interaction import HumanInteractionRouter


class StatusModelTests(unittest.TestCase):
    def test_canonical_manual_statuses(self) -> None:
        self.assertEqual(
            {s.value for s in MANUAL_WORKFLOW_STATUSES},
            {"APPLIED", "INTERVIEW", "OFFER", "REJECTED", "REJECTED_BY_EMPLOYER", "SAVED", "IGNORED", "CANCELLED"},
        )
        self.assertEqual(parse_manual_status("applied"), WorkflowStatus.APPLIED)
        # W7 follow-up: handle-manually actions on stopped workflows (pause /
        # archive / withdraw) are durable user decisions.
        self.assertEqual(parse_manual_status("SAVED"), WorkflowStatus.SAVED)
        self.assertEqual(parse_manual_status("ignored"), WorkflowStatus.IGNORED)
        self.assertEqual(parse_manual_status("CANCELLED"), WorkflowStatus.CANCELLED)
        self.assertIsNone(parse_manual_status("WAITING_APPROVAL"))
        self.assertIsNone(parse_manual_status("PDF_GENERATED"))
        self.assertIsNone(parse_manual_status("nonsense"))


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "s.sqlite")
        self.ap = ApprovalService(self.store)
        self.ctx = ui.build_ui_workflow_context(
            store=self.store,
            approval_service=self.ap,
            router=HumanInteractionRouter(self.store, telegram_enabled=False),
        )
        ui.set_ui_workflow_context(self.ctx)

    def tearDown(self) -> None:
        ui.set_ui_workflow_context(None)

    def _mk(self, workflow_id: str) -> None:
        wf = WorkflowState(
            workflow_id=workflow_id,
            execution_mode=ExecutionMode.UI,
            target_country=TargetCountry.US,
            initiator=WorkflowInitiator(source=InitiatorSource.UI, actor_id="ui"),
        )
        self.store.ensure_case(wf)
        self.store.save_checkpoint(workflow_id, workflow_id, {"workflow": wf, "node_trace": []})

    def _status(self, workflow_id: str) -> str:
        return next(c for c in self.store.list_cases() if c["workflow_id"] == workflow_id)["status"]


class SingleStatusTests(_Base):
    def test_valid_update(self) -> None:
        self._mk("wf_a")
        status, _, body = ui.route_patch("/api/workflows/wf_a/status", {"status": "APPLIED"})
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertTrue(payload["success"])
        self.assertEqual(payload["new_status"], "APPLIED")
        self.assertEqual(self._status("wf_a"), "APPLIED")
        # Both the case and the durable workflow state are updated.
        self.assertEqual(self.store.load_graph_state("wf_a")["workflow"].status.value, "APPLIED")

    def test_invalid_status_is_400(self) -> None:
        self._mk("wf_a")
        status, _, body = ui.route_patch("/api/workflows/wf_a/status", {"status": "NONSENSE"})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"], "Invalid workflow status")

    def test_graph_owned_status_cannot_be_fabricated(self) -> None:
        self._mk("wf_a")
        for value in ("WAITING_APPROVAL", "PDF_GENERATED", "COMPLETED"):
            status, _, body = ui.route_patch("/api/workflows/wf_a/status", {"status": value})
            self.assertEqual(status, 400)
            self.assertFalse(json.loads(body)["success"])
            self.assertEqual(self._status("wf_a"), "READY")

    def test_missing_workflow_is_404(self) -> None:
        status, _, body = ui.route_patch("/api/workflows/wf_missing/status", {"status": "APPLIED"})
        self.assertEqual(status, 404)
        self.assertFalse(json.loads(body)["success"])


class BulkStatusTests(_Base):
    def _payload(self, body: bytes) -> dict:
        return json.loads(body)

    def test_bulk_multiple(self) -> None:
        for wid in ("wf_a", "wf_b", "wf_c"):
            self._mk(wid)
        status, _, body = ui.route_patch(
            "/api/workflows/bulk-status", {"workflow_ids": ["wf_a", "wf_b", "wf_c"], "status": "OFFER"}
        )
        payload = self._payload(body)
        self.assertEqual(status, 200)
        self.assertEqual(payload["updated_count"], 3)
        self.assertTrue(all(self._status(w) == "OFFER" for w in ("wf_a", "wf_b", "wf_c")))

    def test_bulk_single(self) -> None:
        self._mk("wf_a")
        status, _, body = ui.route_patch("/api/workflows/bulk-status", {"workflow_ids": ["wf_a"], "status": "INTERVIEW"})
        self.assertEqual(status, 200)
        self.assertEqual(self._payload(body)["updated_count"], 1)

    def test_bulk_empty_is_400(self) -> None:
        status, _, body = ui.route_patch("/api/workflows/bulk-status", {"workflow_ids": [], "status": "APPLIED"})
        self.assertEqual(status, 400)

    def test_bulk_invalid_status_is_400(self) -> None:
        self._mk("wf_a")
        status, _, _ = ui.route_patch("/api/workflows/bulk-status", {"workflow_ids": ["wf_a"], "status": "XX"})
        self.assertEqual(status, 400)

    def test_bulk_missing_is_atomic(self) -> None:
        for wid in ("wf_a", "wf_b"):
            self._mk(wid)
        self.store.set_workflow_status("wf_a", WorkflowStatus.PDF_GENERATED)
        self.store.set_workflow_status("wf_b", WorkflowStatus.PDF_GENERATED)

        status, _, body = ui.route_patch(
            "/api/workflows/bulk-status", {"workflow_ids": ["wf_a", "wf_missing"], "status": "APPLIED"}
        )
        self.assertEqual(status, 404)
        self.assertIn("wf_missing", self._payload(body)["missing_workflow_ids"])
        # Nothing changed: both remain PDF_GENERATED.
        self.assertEqual(self._status("wf_a"), "PDF_GENERATED")
        self.assertEqual(self._status("wf_b"), "PDF_GENERATED")


class StoreAtomicityTests(_Base):
    def test_store_bulk_rolls_back_on_missing(self) -> None:
        self._mk("wf_a")
        with self.assertRaises(KeyError):
            self.store.set_workflow_statuses(["wf_a", "wf_missing"], WorkflowStatus.APPLIED)
        self.assertEqual(self._status("wf_a"), "READY")

    def test_status_change_is_audited(self) -> None:
        self._mk("wf_a")
        self.store.set_workflow_status("wf_a", WorkflowStatus.APPLIED)
        events = [e for e in self.store.list_events(workflow_id="wf_a") if e["event_type"] == "AGENT_AUDIT"]
        self.assertTrue(events)
        self.assertIn("APPLIED", events[0]["payload_json"])


if __name__ == "__main__":
    unittest.main()

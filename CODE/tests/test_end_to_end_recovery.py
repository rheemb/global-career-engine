"""Phase 15 end-to-end tests for observability, retries, and recovery.

Hermetic: temporary SQLite databases, fake services, and in-process routes.
No network, no models, no Telegram delivery, no browser.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from workflow import recovery, ui_data
from workflow.domain import (
    ExecutionMode,
    InitiatorSource,
    TargetCountry,
    WorkflowInitiator,
    WorkflowState,
)
from workflow.retry_policy import (
    FailureClass,
    backoff_delay,
    classify_failure,
    retry_decision,
    summarize_failures,
)
from workflow.worker import COMMAND_RESUME, COMMAND_START, WorkflowWorker
from db.workflow_store import WorkflowStore, utc_now


def make_workflow(workflow_id: str = "wf-1") -> WorkflowState:
    return WorkflowState(
        workflow_id=workflow_id,
        execution_mode=ExecutionMode.UI,
        target_country=TargetCountry.US,
        initiator=WorkflowInitiator(source=InitiatorSource.UI),
        job_id="job-1",
        job_revision_id="rev-1",
    )


class _StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = Path(self._tmp.name) / "workflow.db"
        self.store = WorkflowStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _insert_submission(self, *, plan_id: str, workflow_id: str, status: str = "reconciling") -> None:
        now = utc_now()
        with self.store.transaction() as conn:
            conn.execute(
                "INSERT INTO application_submissions (plan_id, workflow_id, status, receipt_id, created_at, updated_at)"
                " VALUES (?, ?, ?, '', ?, ?)",
                (plan_id, workflow_id, status, now, now),
            )

    def _insert_send(self, *, plan_id: str, workflow_id: str, status: str = "reconciling") -> None:
        now = utc_now()
        with self.store.transaction() as conn:
            conn.execute(
                "INSERT INTO outreach_sends (plan_id, workflow_id, status, receipt_id, provider_message_id, created_at, updated_at)"
                " VALUES (?, ?, ?, '', '', ?, ?)",
                (plan_id, workflow_id, status, now, now),
            )

    def _submission_status(self, plan_id: str) -> str:
        with self.store.transaction() as conn:
            row = conn.execute("SELECT status FROM application_submissions WHERE plan_id = ?", (plan_id,)).fetchone()
        return str(row["status"])


# ---------------------------------------------------------------------------
# Retry policy
# ---------------------------------------------------------------------------


class RetryPolicyTests(unittest.TestCase):
    def test_unknown_external_effect_is_never_retried(self) -> None:
        decision = retry_decision(effect="submit", status="reconciling", attempt=1, max_attempts=5)
        self.assertEqual(decision.failure_class, FailureClass.UNKNOWN_EXTERNAL_EFFECT)
        self.assertFalse(decision.retryable)
        self.assertEqual(decision.delay_seconds, 0.0)

    def test_transient_read_retries_with_bounded_backoff(self) -> None:
        first = retry_decision(category="SOURCE", message="connection reset", attempt=1, max_attempts=5)
        second = retry_decision(category="SOURCE", message="connection reset", attempt=2, max_attempts=5)
        self.assertEqual(first.failure_class, FailureClass.TRANSIENT_READ)
        self.assertTrue(first.retryable)
        self.assertGreater(second.delay_seconds, first.delay_seconds)

    def test_rate_limited_uses_longer_backoff(self) -> None:
        transient = backoff_delay(2, failure_class=FailureClass.TRANSIENT_READ)
        limited = backoff_delay(2, failure_class=FailureClass.RATE_LIMITED)
        self.assertGreater(limited, transient)

    def test_backoff_is_capped(self) -> None:
        self.assertLessEqual(backoff_delay(20, max_delay=30.0), 30.0)

    def test_terminal_validation_is_not_retried(self) -> None:
        decision = retry_decision(category="VALIDATION", message="claim unsupported", attempt=1, max_attempts=5)
        self.assertEqual(decision.failure_class, FailureClass.TERMINAL_VALIDATION)
        self.assertFalse(decision.retryable)

    def test_retry_budget_exhausted(self) -> None:
        decision = retry_decision(category="SOURCE", message="timeout", attempt=3, max_attempts=3)
        self.assertFalse(decision.retryable)

    def test_summarize_failures_counts_every_class(self) -> None:
        counts = summarize_failures(
            [
                {"category": "SOURCE", "message": "timeout"},
                {"message": "429 too many requests"},
                {"effect": "send", "status": "reconciling"},
            ]
        )
        self.assertEqual(counts[FailureClass.TRANSIENT_READ.value], 1)
        self.assertEqual(counts[FailureClass.RATE_LIMITED.value], 1)
        self.assertEqual(counts[FailureClass.UNKNOWN_EXTERNAL_EFFECT.value], 1)
        self.assertEqual(classify_failure(message="strange"), FailureClass.PERMANENT)

    def test_billing_exhaustion_is_permanent_never_retried(self) -> None:
        # The DeepSeek 402 seen on wf_6e74bd28: retrying a no-credit rejection
        # only burns the budget. It must classify permanent and fail fast.
        message = (
            "Resume tailoring failed: Error code: 402 - {'error': {'message': "
            "'Insufficient Balance (request_id: bbbff694-6db6-4638-881a-346f4c28f1a9)'}}"
        )
        decision = retry_decision(category="MODEL", message=message, attempt=1, max_attempts=5)
        self.assertEqual(decision.failure_class, FailureClass.PERMANENT)
        self.assertFalse(decision.retryable)
        self.assertEqual(decision.delay_seconds, 0.0)
        self.assertEqual(classify_failure(message="Error code: 402 - Insufficient Balance"), FailureClass.PERMANENT)
        # A 402 inside a request id must NOT trigger the billing class...
        self.assertNotEqual(
            classify_failure(message="request_id 8b4021 failed upstream"),
            FailureClass.RATE_LIMITED,
        )
        # ...and ordinary 429s still rate-limit with backoff.
        self.assertEqual(classify_failure(message="429 too many requests"), FailureClass.RATE_LIMITED)


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------


class RedactionTests(unittest.TestCase):
    def test_secrets_and_pii_are_redacted(self) -> None:
        text = "contact jane.doe@example.com key=supersecret123 phone +1 (555) 123-4567 token 123456:ABCdefghijklmnopqrstuvwxyz0123456789"
        redacted = recovery.redact_text(text)
        self.assertNotIn("jane.doe@example.com", redacted)
        self.assertNotIn("supersecret123", redacted)
        self.assertNotIn("123456:ABCdefghij", redacted)
        self.assertIn("[redacted-email]", redacted)

    def test_payload_redaction_is_recursive(self) -> None:
        payload = {"to": "a@b.com", "nested": [{"body": "reach me at c@d.com"}]}
        redacted = recovery.redact_payload(payload)
        self.assertEqual(redacted["to"], "[redacted-email]")
        self.assertIn("[redacted-email]", redacted["nested"][0]["body"])


# ---------------------------------------------------------------------------
# Inspection
# ---------------------------------------------------------------------------


class InspectionTests(_StoreCase):
    def test_snapshot_reports_leased_and_dead_letter(self) -> None:
        self.store.enqueue_command(COMMAND_START, workflow_id="wf-1", dedupe_key="d1", max_attempts=1)
        command = self.store.list_commands()[0]
        self.store.claim_command("w1", lease_seconds=60, now="2026-01-01T00:00:00+00:00")

        snapshot = recovery.inspect(self.store, now="2026-01-01T00:00:30+00:00")
        self.assertTrue(snapshot["ok"])
        self.assertEqual(snapshot["counts"]["leased_commands"], 1)

        self.store.fail_command(command.command_id, "w1", "boom jane@example.com", retry=False)
        dead = recovery.inspect(self.store)["dead_letter"]
        self.assertEqual(len(dead), 1)
        self.assertIn("failure_class", dead[0])
        self.assertNotIn("jane@example.com", dead[0]["error"])

    def test_reconciliation_queue_surfaces_unknown_outcomes(self) -> None:
        self._insert_submission(plan_id="plan-1", workflow_id="wf-1")
        self._insert_send(plan_id="plan-2", workflow_id="wf-1")
        snapshot = recovery.inspect(self.store)
        self.assertEqual(snapshot["counts"]["reconciliation_items"], 2)
        kinds = {item["kind"] for item in snapshot["reconciliation_queue"]}
        self.assertEqual(kinds, {"application", "outreach"})

    def test_ui_payload_uses_shared_inspection(self) -> None:
        payload = ui_data.recovery_inspection_payload(self.store, None)
        self.assertTrue(payload["ok"])
        self.assertIn("counts", payload)


# ---------------------------------------------------------------------------
# Idempotent recovery operations
# ---------------------------------------------------------------------------


class RecoveryOperationTests(_StoreCase):
    def test_requeue_is_idempotent(self) -> None:
        self.store.enqueue_command(COMMAND_START, workflow_id="wf-1", dedupe_key="d1", max_attempts=1)
        command = self.store.list_commands()[0]
        self.store.fail_command(command.command_id, "w1", "boom", retry=False)

        first = recovery.requeue_command(self.store, command.command_id, actor="ops", reason="test")
        self.assertTrue(first["changed"])
        self.assertEqual(self.store.get_command(command.command_id).status, "pending")
        self.assertEqual(self.store.get_command(command.command_id).error, "")

        second = recovery.requeue_command(self.store, command.command_id, actor="ops", reason="test")
        self.assertFalse(second["changed"])

    def test_reconcile_application_advances_once(self) -> None:
        self._insert_submission(plan_id="plan-1", workflow_id="wf-1")
        first = recovery.reconcile_application(self.store, resolution="confirmed", plan_id="plan-1", actor="ops")
        self.assertTrue(first["changed"])
        self.assertEqual(self._submission_status("plan-1"), "confirmed")

        second = recovery.reconcile_application(self.store, resolution="failed", plan_id="plan-1", actor="ops")
        self.assertFalse(second["changed"])
        self.assertEqual(self._submission_status("plan-1"), "confirmed")

    def test_reconcile_outreach_maps_confirmed_to_sent(self) -> None:
        self._insert_send(plan_id="plan-2", workflow_id="wf-1")
        result = recovery.reconcile_outreach(self.store, resolution="confirmed", plan_id="plan-2", actor="ops")
        self.assertTrue(result["changed"])
        with self.store.transaction() as conn:
            row = conn.execute("SELECT status FROM outreach_sends WHERE plan_id = ?", ("plan-2",)).fetchone()
        self.assertEqual(str(row["status"]), "sent")

    def test_expire_leases_is_idempotent(self) -> None:
        self.store.enqueue_command(COMMAND_START, workflow_id="wf-1", dedupe_key="d1")
        self.store.claim_command("w1", lease_seconds=1, now="2026-01-01T00:00:00+00:00")

        first = recovery.expire_leases(self.store, actor="ops", now="2026-01-01T00:00:10+00:00")
        second = recovery.expire_leases(self.store, actor="ops", now="2026-01-01T00:00:10+00:00")
        self.assertEqual(first["expired"], 1)
        self.assertEqual(second["expired"], 0)

    def test_operations_write_audit_events(self) -> None:
        before = len(self.store.list_events())
        recovery.expire_leases(self.store, actor="ops", reason="test")
        event_types = {row["event_type"] for row in self.store.list_events()}
        self.assertIn("recovery_expire_leases", event_types)
        self.assertEqual(len(self.store.list_events()), before + 1)


# ---------------------------------------------------------------------------
# Worker retry integration
# ---------------------------------------------------------------------------


class WorkerRetryIntegrationTests(_StoreCase):
    class _RateLimitedService:
        def start_workflow(self, workflow):  # noqa: ANN001, ANN201
            raise RuntimeError("429 Too Many Requests")

    def test_rate_limited_command_is_resent_pending_with_backoff(self) -> None:
        worker = WorkflowWorker(self.store, self._RateLimitedService(), worker_id="w1", lease_seconds=0, max_attempts=3)
        worker.enqueue_start(make_workflow("wf-retry"))
        with self.assertRaises(RuntimeError):
            worker.process_one()

        command = self.store.list_commands()[0]
        self.assertEqual(command.status, "pending")
        self.assertTrue(command.available_at)
        self.assertTrue(command.error.startswith(FailureClass.RATE_LIMITED.value))

    def test_permanent_failure_is_dead_lettered(self) -> None:
        worker = WorkflowWorker(self.store, object(), worker_id="w1", lease_seconds=0, max_attempts=3)
        self.store.enqueue_command(COMMAND_RESUME, workflow_id="missing", payload={}, dedupe_key="r", max_attempts=3)
        with self.assertRaises(RuntimeError):
            worker.process_one()

        command = self.store.list_commands()[0]
        self.assertEqual(command.status, "failed")
        self.assertEqual(command.available_at, "")
        self.assertTrue(command.error.startswith(FailureClass.PERMANENT.value))


# ---------------------------------------------------------------------------
# UI routes (Telegram-silent)
# ---------------------------------------------------------------------------


class UiRecoveryRouteTests(_StoreCase):
    def setUp(self) -> None:
        super().setUp()
        from workflow.approval_service import ApprovalService
        from workflow.human_interaction import HumanInteractionRouter
        from workflow.ui_server import UIWorkflowContext, set_ui_workflow_context

        self._set_context = set_ui_workflow_context
        self._set_context(
            UIWorkflowContext(
                store=self.store,
                approval_service=ApprovalService(self.store),
                router=HumanInteractionRouter(self.store, telegram_enabled=False),
                service_factory=lambda job: None,
                job_lookup=lambda job_id: None,
            )
        )

    def tearDown(self) -> None:
        self._set_context(None)
        super().tearDown()

    def test_get_recovery_returns_snapshot(self) -> None:
        from workflow.ui_server import route_get

        status, _content_type, body = route_get("/api/recovery")
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])

    def test_post_expire_leases_is_telegram_silent(self) -> None:
        from workflow.ui_server import route_post

        status, _content_type, body = route_post("/api/recovery/expire-leases", {"actor": "ui"})
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertTrue(payload["action_result"]["ok"])
        self.assertEqual(self.store.list_outbox(), [])


if __name__ == "__main__":
    unittest.main()

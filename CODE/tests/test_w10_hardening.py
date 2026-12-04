"""W10 (G22, release debts) hardening tests.

Locks the W10 operational-hardening work:

- **Outbox dead-letter (release-doc MEDIUM):** a poison Telegram intent no
  longer hot-retries forever. After ``MAX_OUTBOX_ATTEMPTS`` failed deliveries
  it is marked ``failed`` with the last error kept on the row, so the operator
  sees it (health + /failures) while the queue stays clean and the workflow
  itself is untouched.
- **Lease-owner validation (release-doc MEDIUM):** ``complete_command`` /
  ``fail_command`` refuse a worker that does not own the lease (claims were
  already atomic; settlement now is too). Non-leased rows settle owner-free so
  the operator/recovery helpers keep working.
- **Surfacing:** health reports ``outbox_failed``, and dead-lettered intents
  appear on the failures card with their workflow id and last error.
"""

from __future__ import annotations

import unittest

from db.workflow_store import WorkflowStore
from notifications.telegram_commands import MAX_OUTBOX_ATTEMPTS, TelegramBot
from src.db.store.command_domain import CommandLeaseMismatch
from workflow.bootstrap import service_for_store as _service_for_command
from workflow.domain import InitiatorSource, ExecutionMode, TargetCountry, WorkflowInitiator, WorkflowState
from workflow.worker import WorkflowWorker

from test_telegram_callbacks import (
    CHAT_ID,
    USER_ID,
    FakeTransport,
    _StoreBase,
    make_request,
)
from workflow.human_interaction import HumanInteractionRouter


class OutboxDeadLetterTests(_StoreBase):
    def _poison_intent(self, *, transport_fails: bool = True) -> tuple[TelegramBot, FakeTransport]:
        """An AUTONOMOUS approval whose transport always raises: a poison intent."""
        approval = self.service.create_request(make_request(mode=ExecutionMode.AUTONOMOUS))
        router = HumanInteractionRouter(self.store, telegram_enabled=True)
        intent = router.route_approval(approval)
        self.assertTrue(intent.outbox_id)
        transport = FakeTransport(fail_send=transport_fails)
        return self.make_bot(transport), transport

    def test_poison_intent_retries_until_cap_then_dead_letters(self) -> None:
        bot, transport = self._poison_intent()

        for attempt in range(1, MAX_OUTBOX_ATTEMPTS):
            results = bot.deliver_outbox()
            self.assertEqual(results[0]["status"], "retry", f"attempt {attempt}")
            row = self.store.list_outbox(status="pending")[0]
            self.assertEqual(int(row["attempts"]), attempt)
            self.assertEqual(len(transport.sent), 0)

        # The delivery that reaches the cap is dead-lettered immediately.
        results = bot.deliver_outbox()
        self.assertEqual(results[0]["status"], "dead_letter")
        self.assertEqual(self.store.list_outbox(status="pending"), [])
        dead = self.store.list_outbox(status="failed")
        self.assertEqual(len(dead), 1)
        self.assertIn("dead-lettered", str(dead[0]["delivery_error"]))
        self.assertIn("sendMessage", str(dead[0]["delivery_error"]))
        self.assertEqual(len(transport.sent), 0)

    def test_dead_letter_stops_retrying(self) -> None:
        bot, transport = self._poison_intent()
        for _ in range(MAX_OUTBOX_ATTEMPTS):
            bot.deliver_outbox()
        self.assertEqual(len(self.store.list_outbox(status="failed")), 1)
        # Further delivery passes leave the dead letter alone.
        for _ in range(3):
            results = bot.deliver_outbox()
            self.assertEqual(results, [])
        self.assertEqual(len(self.store.list_outbox(status="failed")), 1)
        self.assertEqual(len(transport.sent), 0)

    def test_dead_letter_leaves_the_approval_itself_untouched(self) -> None:
        bot, _ = self._poison_intent()
        approval = self.service.get(self.service.list_approvals()[0]["approval_id"])
        self.assertIsNotNone(approval)
        for _ in range(MAX_OUTBOX_ATTEMPTS + 2):
            bot.deliver_outbox()
        still = self.service.get(approval.approval_id)
        self.assertIsNotNone(still)
        self.assertEqual(still.status.value, approval.status.value)

    def test_recovery_after_downtime_still_works_before_the_cap(self) -> None:
        approval = self.service.create_request(make_request(mode=ExecutionMode.AUTONOMOUS))
        router = HumanInteractionRouter(self.store, telegram_enabled=True)
        router.route_approval(approval)
        bot = self.make_bot(FakeTransport(fail_send=True))
        self.assertEqual(bot.deliver_outbox()[0]["status"], "retry")
        retry_bot = self.make_bot(FakeTransport())
        self.assertEqual(retry_bot.deliver_outbox()[0]["status"], "sent")
        self.assertEqual(len(self.store.list_outbox(status="sent")), 1)
        self.assertEqual(self.store.list_outbox(status="failed"), [])


class LeaseOwnerValidationTests(_StoreBase):
    def setUp(self) -> None:
        super().setUp()
        self.command = self.store.enqueue_command("START_WORKFLOW", workflow_id="wf-lease", dedupe_key="lease-1")

    def test_claimed_command_requires_the_same_worker_to_complete(self) -> None:
        claimed = self.store.claim_command("w1", lease_seconds=60)
        self.assertEqual(claimed.command_id, self.command.command_id)
        with self.assertRaises(CommandLeaseMismatch):
            self.store.complete_command(self.command.command_id, "w2")
        # The rightful owner settles it.
        self.assertEqual(self.store.complete_command(self.command.command_id, "w1").status, "done")

    def test_claimed_command_requires_the_same_worker_to_fail(self) -> None:
        self.store.claim_command("w1", lease_seconds=60)
        with self.assertRaises(CommandLeaseMismatch):
            self.store.fail_command(self.command.command_id, "w2", "boom")
        # The owner's fail (no retry left) dead-letters the command.
        self.assertEqual(
            self.store.fail_command(self.command.command_id, "w1", "boom", retry=False).status,
            "failed",
        )

    def test_mismatch_leaves_the_lease_intact(self) -> None:
        self.store.claim_command("w1", lease_seconds=60)
        with self.assertRaises(CommandLeaseMismatch):
            self.store.complete_command(self.command.command_id, "w2")
        row = self.store.get_command(self.command.command_id)
        self.assertEqual(row.status, "leased")
        self.assertEqual(row.lease_owner, "w1")

    def test_terminal_failed_row_is_owner_free(self) -> None:
        # Recovery helpers may requeue/finalize a dead command without owning
        # the (cleared) lease; the guard protects only live leases.
        self.store.claim_command("w1", lease_seconds=60)
        self.store.fail_command(self.command.command_id, "w1", "boom", retry=False)
        self.assertEqual(self.store.complete_command(self.command.command_id, "anyone").status, "done")

    def test_non_leased_rows_settle_owner_free(self) -> None:
        # Pending rows: operator/recovery helpers have always been allowed to
        # finalize anything; no lease exists to check.
        self.assertEqual(self.store.complete_command(self.command.command_id, "anyone").status, "done")


class DeadLetterSurfacingTests(_StoreBase):
    def test_health_reports_outbox_failed(self) -> None:
        from src.workflow.ui_data import health_payload

        self.store.ensure_case(WorkflowState(workflow_id="wf-h", execution_mode=ExecutionMode.UI, target_country=TargetCountry.US,
                                            initiator=WorkflowInitiator(source=InitiatorSource.UI)))
        self.store.enqueue_outbox("telegram", {"kind": "progress", "workflow_id": "wf-h"}, workflow_id="wf-h")
        bot = self.make_bot(FakeTransport(fail_send=True))
        for _ in range(MAX_OUTBOX_ATTEMPTS):
            bot.deliver_outbox()
        health = health_payload(self.store, self.service)
        self.assertEqual(health["telegram"]["outbox_failed"], 1)

    def test_dead_letters_ride_the_failures_card(self) -> None:
        from src.workflow.application_control import recent_failures
        from src.notifications.telegram_cards import format_failures

        self.store.ensure_case(WorkflowState(workflow_id="wf-dead", execution_mode=ExecutionMode.UI, target_country=TargetCountry.US,
                                            initiator=WorkflowInitiator(source=InitiatorSource.UI)))
        self.store.enqueue_outbox("telegram", {"kind": "progress", "workflow_id": "wf-dead"}, workflow_id="wf-dead")
        bot = self.make_bot(FakeTransport(fail_send=True))
        for _ in range(MAX_OUTBOX_ATTEMPTS):
            bot.deliver_outbox()
        failures = recent_failures(self.store)
        dead = [f for f in failures if f.get("status") == "OUTBOX_DEAD_LETTER"]
        self.assertEqual(len(dead), 1)
        self.assertEqual(dead[0]["workflow_id"], "wf-dead")
        self.assertEqual(dead[0]["stage"], "OUTBOX")
        self.assertIn("dead-lettered", dead[0]["reason"])
        card = format_failures(failures)
        self.assertIn("OUTBOX_DEAD_LETTER", card)
        self.assertIn("wf-dead", card)

    def test_non_telegram_and_healthy_outboxes_are_not_failures(self) -> None:
        from src.workflow.application_control import recent_failures

        self.store.enqueue_outbox("email", {"kind": "progress"}, workflow_id="wf-x")
        self.store.enqueue_outbox("telegram", {"kind": "progress", "workflow_id": "wf-y"}, workflow_id="wf-y")
        self.assertEqual(
            [f for f in recent_failures(self.store) if f.get("status") == "OUTBOX_DEAD_LETTER"],
            [],
        )


class WatchdogTests(_StoreBase):
    """Stale-lease watchdog: a dead/hung worker must never block the queue."""

    def _make_workflow(self, workflow_id: str) -> WorkflowState:
        workflow = WorkflowState(
            workflow_id=workflow_id,
            execution_mode=ExecutionMode.UI,
            target_country=TargetCountry.US,
            destination_country_code="US",
            initiator=WorkflowInitiator(source=InitiatorSource.UI, actor_id="ui"),
        )
        self.store.ensure_case(workflow)
        self.store.save_checkpoint(workflow.workflow_id, workflow.workflow_id, {"workflow": workflow, "node_trace": []})
        return workflow

    def _stale_lease(self, workflow_id: str, *, attempts: int) -> str:
        from datetime import datetime, timedelta, timezone

        worker = WorkflowWorker(self.store, _service_for_command(self.store))
        workflow = self._make_workflow(workflow_id)
        command = worker.enqueue_start(workflow)
        stale = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
        with self.store.transaction() as conn:
            conn.execute(
                "UPDATE workflow_commands SET status='leased', lease_owner='dead-worker', lease_expires_at=?, attempts=? WHERE command_id=?",
                (stale, attempts, command.command_id),
            )
        return command.command_id

    def test_expired_lease_with_budget_left_is_released(self) -> None:
        from src.workflow.worker import _expired_lease_watchdog

        command_id = self._stale_lease("wf-watch-1", attempts=1)
        self.assertGreaterEqual(_expired_lease_watchdog(self.store), 1)
        row = self.store.get_command(command_id)
        self.assertEqual(row.status, "pending")
        self.assertEqual(row.lease_owner, "")

    def test_expired_lease_with_exhausted_attempts_is_failed_so_queue_drains(self) -> None:
        from src.workflow.worker import _expired_lease_watchdog

        command_id = self._stale_lease("wf-watch-2", attempts=5)
        self.assertGreaterEqual(_expired_lease_watchdog(self.store), 1)
        row = self.store.get_command(command_id)
        self.assertEqual(row.status, "failed")
        self.assertIn("watchdog", row.error)

    def test_fresh_lease_is_untouched(self) -> None:
        from datetime import datetime, timedelta, timezone

        from src.workflow.worker import _expired_lease_watchdog

        worker = WorkflowWorker(self.store, _service_for_command(self.store))
        workflow = self._make_workflow("wf-watch-3")
        command = worker.enqueue_start(workflow)
        fresh = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
        with self.store.transaction() as conn:
            conn.execute(
                "UPDATE workflow_commands SET status='leased', lease_owner='live-worker', lease_expires_at=?, attempts=1 WHERE command_id=?",
                (fresh, command.command_id),
            )
        self.assertEqual(_expired_lease_watchdog(self.store), 0)
        row = self.store.get_command(command.command_id)
        self.assertEqual(row.status, "leased")
        self.assertEqual(row.lease_owner, "live-worker")


class WorkerConcurrencyTests(_StoreBase):
    """GCE_WORKER_CONCURRENCY: independent workflows run in parallel;
    commands of one workflow stay serial; long commands hold their lease
    via heartbeat renewal instead of being re-claimed mid-run.
    """

    def _enqueue(self, workflow_id: str, dedupe_key: str) -> str:
        from workflow.worker import COMMAND_START

        command = self.store.enqueue_command(
            COMMAND_START, workflow_id=workflow_id, payload={}, dedupe_key=dedupe_key
        )
        return command.command_id

    def test_renew_command_extends_only_the_owners_live_lease(self) -> None:
        from datetime import datetime, timedelta, timezone

        command = self.store.enqueue_command("START", workflow_id="wf-renew", payload={}, dedupe_key="renew-1")
        owner = self.store.claim_command("hb-worker", lease_seconds=60.0)
        assert owner is not None
        original = owner.lease_expires_at

        self.assertTrue(self.store.renew_command(command.command_id, "hb-worker", lease_seconds=600.0))
        renewed = self.store.get_command(command.command_id)
        self.assertEqual(renewed.lease_owner, "hb-worker")
        self.assertGreater(renewed.lease_expires_at, original)

        # A different worker cannot renew someone else's lease...
        later = (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat()
        self.assertFalse(self.store.renew_command(command.command_id, "other-worker", lease_seconds=600.0))
        self.assertEqual(self.store.get_command(command.command_id).lease_owner, "hb-worker")
        # ...and a settled command cannot be renewed at all.
        self.store.complete_command(command.command_id, "hb-worker", {})
        self.assertFalse(self.store.renew_command(command.command_id, "hb-worker", lease_seconds=600.0))
        self.assertEqual(self.store.get_command(command.command_id).status, "done")

    def test_heartbeat_keeps_a_long_command_leased(self) -> None:
        import time as _time

        from workflow.worker import _LeaseHeartbeat

        command = self.store.enqueue_command("START", workflow_id="wf-hb", payload={}, dedupe_key="hb-1")
        claimed = self.store.claim_command("hb-worker", lease_seconds=3.0)
        assert claimed is not None
        original = claimed.lease_expires_at

        heartbeat = _LeaseHeartbeat(self.store, command.command_id, "hb-worker", lease_seconds=3.0)
        heartbeat.start()
        try:
            _time.sleep(1.4)  # interval is lease/3 = 1s → at least one renewal
        finally:
            heartbeat.stop()
        renewed = self.store.get_command(command.command_id)
        self.assertEqual(renewed.status, "leased")
        self.assertGreater(renewed.lease_expires_at, original)

    def test_pool_runs_independent_workflows_concurrently(self) -> None:
        import threading as _threading
        import time as _time

        import workflow.worker as worker_mod

        self._enqueue("wf-cx-1", "cx-1")
        self._enqueue("wf-cx-2", "cx-2")
        self._enqueue("wf-cx-3", "cx-3")

        active: set[str] = set()
        max_active = 0
        guard = _threading.Lock()

        class SlowWorker(worker_mod.WorkflowWorker):
            def process_claimed(self, command):
                nonlocal max_active
                with guard:
                    active.add(command.workflow_id)
                    max_active = max(max_active, len(active))
                _time.sleep(0.35)
                with guard:
                    active.discard(command.workflow_id)
                return None, None  # skip settlement side effects for the timing probe

        original_cls = worker_mod.WorkflowWorker
        worker_mod.WorkflowWorker = SlowWorker
        try:
            started = _time.monotonic()
            worker_mod._run_worker_pool_iteration(self.store, concurrency=3)
            elapsed = _time.monotonic() - started
        finally:
            worker_mod.WorkflowWorker = original_cls

        self.assertEqual(max_active, 3)
        self.assertLess(elapsed, 0.95, "three independent workflows must overlap, not queue")

    def test_pool_never_runs_two_commands_of_one_workflow_concurrently(self) -> None:
        import threading as _threading
        import time as _time

        import workflow.worker as worker_mod

        self._enqueue("wf-ser-a", "ser-a-1")
        self._enqueue("wf-ser-a", "ser-a-2")  # same workflow, second command
        self._enqueue("wf-ser-b", "ser-b-1")

        active: set[str] = set()
        max_active = 0
        overlaps: list[int] = []
        guard = _threading.Lock()

        class SlowWorker(worker_mod.WorkflowWorker):
            def process_claimed(self, command):
                nonlocal max_active
                with guard:
                    active.add(command.workflow_id)
                    max_active = max(max_active, len(active))
                    overlaps.append(len(active))
                _time.sleep(0.3)
                with guard:
                    active.discard(command.workflow_id)
                return None, None

        original_cls = worker_mod.WorkflowWorker
        worker_mod.WorkflowWorker = SlowWorker
        try:
            worker_mod._run_worker_pool_iteration(self.store, concurrency=3)
        finally:
            worker_mod.WorkflowWorker = original_cls

        self.assertEqual(max_active, 2, "wf-ser-a must be excluded while its first command runs")
        # The excluded wf-ser-a command is still queued, untouched.
        remaining = [c for c in self.store.list_commands() if c.status == "pending"]
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0].workflow_id, "wf-ser-a")

    def test_process_claimed_settles_under_the_claiming_worker_id(self) -> None:
        from src.db.store.command_domain import CommandLeaseMismatch

        from workflow.worker import WorkflowWorker

        workflow = WorkflowState(
            workflow_id="wf-settle",
            execution_mode=ExecutionMode.UI,
            target_country=TargetCountry.US,
            destination_country_code="US",
            initiator=WorkflowInitiator(source=InitiatorSource.UI, actor_id="ui"),
        )
        self.store.ensure_case(workflow)
        self.store.save_checkpoint(workflow.workflow_id, workflow.workflow_id, {"workflow": workflow, "node_trace": []})
        command = self.store.enqueue_command("START", workflow_id=workflow.workflow_id, payload={}, dedupe_key="settle-1")
        # Claimed by someone else: settlement must refuse (W10 owner check).
        claimed = self.store.claim_command("claimant-a", lease_seconds=600.0)
        assert claimed is not None
        worker = WorkflowWorker(self.store, _service_for_command(self.store), worker_id="claimant-b")
        with self.assertRaises(CommandLeaseMismatch):
            worker.process_claimed(claimed)
        still = self.store.get_command(command.command_id)
        self.assertEqual(still.status, "leased")
        self.assertEqual(still.lease_owner, "claimant-a")


if __name__ == "__main__":
    unittest.main()

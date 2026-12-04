"""Phase 8 tests for the durable Telegram adapter, inline callbacks, and /url intake.

Hermetic: temporary SQLite databases, a fake Telegram transport, and stub
services. No network, no real bot, no models, no browser.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from db.workflow_store import WorkflowStore
from notifications import telegram_transport as approval_mod
from notifications.telegram_commands import TelegramApiError, TelegramBot
from notifications.telegram_ingest import TelegramInbox, TelegramPoller
from workflow.approval_service import (
    OUTCOME_DUPLICATE,
    OUTCOME_HELD,
    OUTCOME_RESOLVED,
    ApprovalService,
)
from workflow.domain import (
    ApprovalContext,
    ApprovalRequest,
    ApprovalType,
    ExecutionMode,
    TargetCountry,
    WorkflowState,
    WorkflowInitiator,
    InitiatorSource,
)
from workflow.human_interaction import HumanInteractionRouter
from workflow.worker import COMMAND_START_URL, WorkflowWorker, _run_worker_iteration

WORKFLOW_ID = "wf-tg-1"
CHAT_ID = "555"
USER_ID = "999"


# ---------------------------------------------------------------------------
# Fake transport
# ---------------------------------------------------------------------------


class FakeTransport:
    def __init__(self, updates=None, *, fail_send=False, fail_get=False, ignore_offset=False):
        self.updates = list(updates or [])
        self.fail_send = fail_send
        self.fail_get = fail_get
        self.ignore_offset = ignore_offset
        self.sent: list[dict] = []
        self.answered: list[tuple[str, str]] = []
        self.edited: list[dict] = []
        self.get_calls: list[int | None] = []

    def get_updates(self, offset=None, timeout=0):
        if self.fail_get:
            raise RuntimeError("telegram getUpdates down")
        self.get_calls.append(offset)
        if offset is None or self.ignore_offset:
            return list(self.updates)
        return [u for u in self.updates if int(u["update_id"]) >= int(offset)]

    def send_message(self, chat_id, text, reply_markup=None):
        if self.fail_send:
            raise RuntimeError("telegram sendMessage down")
        message = {"message_id": len(self.sent) + 1, "chat": {"id": chat_id}, "text": text, "reply_markup": reply_markup}
        self.sent.append(message)
        return message

    def answer_callback_query(self, callback_query_id, text=""):
        self.answered.append((callback_query_id, text))
        return {"ok": True}

    def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
        self.edited.append({"chat_id": chat_id, "message_id": message_id, "text": text, "reply_markup": reply_markup})
        return {"ok": True}


class StubService:
    def __init__(self):
        self.started = []
        self.resumed = []

    def start_workflow(self, workflow):
        self.started.append(workflow)
        return {"workflow": workflow, "node_trace": ["LOAD"], "route": "__end__"}

    def resume_workflow(self, state, decision):
        self.resumed.append((state, decision))
        return state


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def make_request(
    *,
    approval_id: str = "appr_wf-tg-1_1",
    mode: ExecutionMode = ExecutionMode.AUTONOMOUS,
    action: str = "review_candidate_match",
    digest: str = "sha256:abc",
    revision: int = 1,
) -> ApprovalRequest:
    return ApprovalRequest(
        approval_id=approval_id,
        workflow_id=WORKFLOW_ID,
        job_id="job-1",
        application_case_id="case-1",
        approval_type=ApprovalType.RESUME,
        execution_mode=mode,
        target_country=TargetCountry.US,
        requested_action=action,
        context=ApprovalContext(summary="review", artifact_digest=digest, policy_version="policy/v1"),
        request_revision=revision,
    )


def callback_update(update_id: int, approval_id: str, action: str, *, chat_id: str = CHAT_ID, user_id: str = USER_ID) -> dict:
    token = approval_mod.encode_approval_callback(approval_id, action)
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cbq-{update_id}",
            "from": {"id": int(user_id)},
            "data": token,
            "message": {"message_id": 1, "chat": {"id": int(chat_id)}},
        },
    }


def country_update(update_id: int, country: str, *, chat_id: str = CHAT_ID, user_id: str = USER_ID) -> dict:
    token = approval_mod.encode_country_callback(country)
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cbq-{update_id}",
            "from": {"id": int(user_id)},
            "data": token,
            "message": {"message_id": 42, "chat": {"id": int(chat_id)}},
        },
    }


def message_update(update_id: int, text: str, *, chat_id: str = CHAT_ID, user_id: str = USER_ID) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": 43,
            "chat": {"id": int(chat_id)},
            "from": {"id": int(user_id)},
            "text": text,
        },
    }


class _StoreBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.store = WorkflowStore(Path(self._tmp.name) / "state.sqlite")
        self.addCleanup(self._tmp.cleanup)
        self.service = ApprovalService(self.store)
        self.inbox = TelegramInbox(self.store)
        notifications = patch.dict('os.environ', {'GCE_TELEGRAM_NOTIFICATIONS_ENABLED': '1'})
        notifications.start()
        self.addCleanup(notifications.stop)
        self.store.ensure_case(WorkflowState(workflow_id=WORKFLOW_ID, execution_mode=ExecutionMode.AUTONOMOUS,
                                            target_country=TargetCountry.US,
                                            initiator=WorkflowInitiator(source=InitiatorSource.TELEGRAM_URL, actor_id=USER_ID)))

    def make_bot(self, transport, *, worker=None, allowed_chat_id=CHAT_ID, allowed_user_ids=(USER_ID,)) -> TelegramBot:
        return TelegramBot(
            transport,
            store=self.store,
            approval_service=self.service,
            worker=worker,
            inbox=self.inbox,
            allowed_chat_id=allowed_chat_id,
            allowed_user_ids=allowed_user_ids,
            allowed_workflow_ids=("*",),
        )


# ---------------------------------------------------------------------------
# Callback encoding
# ---------------------------------------------------------------------------


class CallbackEncodingTests(unittest.TestCase):
    def test_approval_round_trip_within_64_bytes(self) -> None:
        approval_id = "appr_" + "a" * 32
        for action in ("approve", "reject", "hold"):
            token = approval_mod.encode_approval_callback(approval_id, action)
            self.assertLessEqual(len(token.encode("utf-8")), 64)
            parsed = approval_mod.parse_callback_data(token)
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed.kind, "approval")
            self.assertEqual(parsed.action, action)
            self.assertEqual(parsed.approval_id, approval_id)

    def test_oversized_approval_id_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            approval_mod.encode_approval_callback("appr_" + "x" * 80, "approve")

    def test_country_round_trip(self) -> None:
        parsed = approval_mod.parse_callback_data(approval_mod.encode_country_callback("eu"))
        self.assertEqual(parsed.kind, "country")
        self.assertEqual(parsed.country, "EU")
        with self.assertRaises(ValueError):
            approval_mod.encode_country_callback("GB")

    def test_garbage_returns_none(self) -> None:
        self.assertIsNone(approval_mod.parse_callback_data("nonsense"))
        self.assertIsNone(approval_mod.parse_callback_data(""))
        self.assertIsNone(approval_mod.parse_callback_data("z:appr_1"))


# ---------------------------------------------------------------------------
# Outbound approval messages
# ---------------------------------------------------------------------------


class ApprovalMessageTests(_StoreBase):
    def test_identity_configuration_fails_closed_for_inbound_and_outbox(self) -> None:
        approval = self.service.create_request(make_request())
        self.store.enqueue_outbox("telegram", {"approval_id": approval.approval_id}, dedupe_key="identity", workflow_id=WORKFLOW_ID)
        for chat, users, enabled in (("", (USER_ID,), True), (CHAT_ID, (), True), (" ", (" ",), True), (CHAT_ID, (USER_ID,), False)):
            with self.subTest(chat=chat, users=users, enabled=enabled):
                transport = FakeTransport()
                bot = TelegramBot(transport, store=self.store, approval_service=self.service, inbox=self.inbox,
                                  allowed_chat_id=chat, allowed_user_ids=users, access_enabled=enabled,
                                  allowed_workflow_ids=(WORKFLOW_ID,))
                self.assertEqual(bot.handle_update(message_update(100, "/help")).status, "unauthorized")
                self.assertEqual(bot.deliver_outbox(), [])
                with self.assertRaises(TelegramApiError):
                    bot.send_approval(approval)
                self.assertEqual(transport.sent, [])
                self.assertEqual(self.service.get_row(approval.approval_id)["status"], "PENDING")
        self.assertEqual(len(self.store.list_outbox(status="pending")), 1)

    def test_missing_callback_chat_and_wrong_outbound_target_are_denied(self) -> None:
        approval = self.service.create_request(make_request())
        transport = FakeTransport()
        bot = self.make_bot(transport, allowed_chat_id=USER_ID)
        callback = callback_update(100, approval.approval_id, "approve")["callback_query"]
        callback["message"].pop("chat")
        self.assertEqual(bot.handle_callback_query(callback).status, "unauthorized")
        with self.assertRaises(TelegramApiError):
            bot.send_approval(approval, chat_id="other")
        self.assertEqual(transport.sent, [])
        self.assertEqual(self.service.get_row(approval.approval_id)["status"], "PENDING")

    def test_send_approval_has_inline_buttons_and_persists_message(self) -> None:
        approval = self.service.create_request(make_request())
        transport = FakeTransport()
        bot = self.make_bot(transport)

        bot.send_approval(approval)

        self.assertEqual(len(transport.sent), 1)
        buttons = transport.sent[0]["reply_markup"]["inline_keyboard"][0]
        self.assertEqual([b["text"] for b in buttons], ["Approve", "Reject", "Hold"])
        parsed = approval_mod.parse_callback_data(buttons[0]["callback_data"])
        self.assertEqual(parsed.approval_id, approval.approval_id)
        self.assertEqual(parsed.action, "approve")
        messages = self.inbox.list_messages()
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["message_id"], "1")

    def test_send_approval_allows_ui_mode_when_authorized(self) -> None:
        approval = self.service.create_request(make_request(mode=ExecutionMode.UI))
        transport = FakeTransport()
        bot = self.make_bot(transport)
        bot.send_approval(approval)
        self.assertEqual(len(transport.sent), 1)
        self.assertEqual(self.service.get(approval.approval_id).execution_mode, ExecutionMode.UI)


# ---------------------------------------------------------------------------
# Inbound callback resolution
# ---------------------------------------------------------------------------


class CallbackResolutionTests(_StoreBase):
    def test_approve_resolves_and_enqueues_one_command(self) -> None:
        approval = self.service.create_request(make_request())
        transport = FakeTransport()
        bot = self.make_bot(transport)

        bot.send_approval(approval)
        outcome = bot.handle_callback_query(callback_update(101, approval.approval_id, "approve")["callback_query"])

        self.assertEqual(outcome.status, OUTCOME_RESOLVED)
        self.assertEqual(self.service.get_row(approval.approval_id)["status"], "APPROVED")
        commands = self.store.list_commands()
        self.assertEqual(len(commands), 1)
        self.assertEqual(outcome.command_id, commands[0].command_id)
        self.assertTrue(transport.answered)
        self.assertTrue(transport.edited)

    def test_hold_has_no_command_and_remains_resumable(self) -> None:
        approval = self.service.create_request(make_request())
        transport = FakeTransport()
        bot = self.make_bot(transport)

        bot.send_approval(approval)
        held = bot.handle_callback_query(callback_update(102, approval.approval_id, "hold")["callback_query"])
        self.assertEqual(held.status, OUTCOME_HELD)
        self.assertEqual(self.service.get_row(approval.approval_id)["status"], "HELD")
        self.assertEqual(self.store.list_commands(), [])

        approved = bot.handle_callback_query(callback_update(103, approval.approval_id, "approve")["callback_query"])
        self.assertEqual(approved.status, OUTCOME_RESOLVED)
        self.assertEqual(self.service.get_row(approval.approval_id)["status"], "APPROVED")
        self.assertEqual(len(self.store.list_commands()), 1)

    def test_duplicate_hold_is_noop(self) -> None:
        approval = self.service.create_request(make_request())
        transport = FakeTransport()
        bot = self.make_bot(transport)

        bot.send_approval(approval)
        bot.handle_callback_query(callback_update(104, approval.approval_id, "hold")["callback_query"])
        second = bot.handle_callback_query(callback_update(105, approval.approval_id, "hold")["callback_query"])
        self.assertEqual(second.status, OUTCOME_DUPLICATE)
        self.assertEqual(self.store.list_commands(), [])

    def test_conflicting_terminal_action_is_rejected(self) -> None:
        approval = self.service.create_request(make_request())
        transport = FakeTransport()
        bot = self.make_bot(transport)

        bot.send_approval(approval)
        bot.handle_callback_query(callback_update(106, approval.approval_id, "approve")["callback_query"])
        conflict = bot.handle_callback_query(callback_update(107, approval.approval_id, "reject")["callback_query"])
        self.assertEqual(conflict.status, "terminal")
        self.assertEqual(self.service.get_row(approval.approval_id)["status"], "APPROVED")
        self.assertEqual(len(self.store.list_commands()), 1)

    def test_unauthorized_chat_is_rejected(self) -> None:
        approval = self.service.create_request(make_request())
        transport = FakeTransport()
        bot = self.make_bot(transport, allowed_chat_id="111")

        outcome = bot.handle_callback_query(callback_update(108, approval.approval_id, "approve")["callback_query"])

        self.assertEqual(outcome.status, "unauthorized")
        self.assertEqual(self.service.get_row(approval.approval_id)["status"], "PENDING")
        self.assertEqual(self.store.list_commands(), [])
        self.assertTrue(any("unauthorized" in text for _, text in transport.answered))

    def test_ui_mode_unmatched_callback_is_rejected(self) -> None:
        approval = self.service.create_request(make_request(mode=ExecutionMode.UI))
        transport = FakeTransport()
        bot = self.make_bot(transport)

        outcome = bot.handle_callback_query(callback_update(109, approval.approval_id, "approve")["callback_query"])

        self.assertEqual(outcome.status, "invalid_callback")
        self.assertEqual(self.service.get_row(approval.approval_id)["status"], "PENDING")
        self.assertEqual(self.store.list_commands(), [])
        self.assertEqual(transport.sent, [])


# ---------------------------------------------------------------------------
# Inbox, cursor, lease, poller
# ---------------------------------------------------------------------------


class PollerTests(_StoreBase):
    def test_poller_persists_inbox_before_handling_and_advances_cursor(self) -> None:
        approval = self.service.create_request(make_request())
        update = callback_update(201, approval.approval_id, "approve")
        transport = FakeTransport([update])
        bot = self.make_bot(transport)
        bot.send_approval(approval)
        poller = TelegramPoller(transport, self.inbox, bot, owner="p1")

        result = poller.poll_once()

        self.assertFalse(result.skipped)
        self.assertEqual(result.received, 1)
        self.assertEqual(result.handled, 1)
        self.assertEqual(result.next_offset, 202)
        row = self.inbox.get_update(201)
        self.assertEqual(row["status"], OUTCOME_RESOLVED)
        self.assertEqual(self.service.get_row(approval.approval_id)["status"], "APPROVED")
        self.assertEqual(len(self.store.list_commands()), 1)

    def test_redelivered_update_is_not_handled_twice(self) -> None:
        approval = self.service.create_request(make_request())
        update = callback_update(202, approval.approval_id, "approve")
        transport = FakeTransport([update], ignore_offset=True)
        bot = self.make_bot(transport)
        bot.send_approval(approval)
        poller = TelegramPoller(transport, self.inbox, bot, owner="p1")

        first = poller.poll_once()
        second = TelegramPoller(transport, self.inbox, bot, owner="p2").poll_once()

        self.assertEqual(first.handled, 1)
        self.assertEqual(second.handled, 0)
        self.assertEqual(second.duplicates, 1)
        self.assertEqual(len(self.store.list_commands()), 1)
        self.assertEqual(len(self.inbox.list_inbox()), 1)

    def test_recorded_but_unhandled_update_is_recovered(self) -> None:
        approval = self.service.create_request(make_request())
        update = callback_update(206, approval.approval_id, "approve")
        # Simulate a crash after the inbox row was persisted but before handling.
        self.assertTrue(self.inbox.record_update(update))
        transport = FakeTransport([update], ignore_offset=True)
        bot = self.make_bot(transport)
        bot.send_approval(approval)

        result = TelegramPoller(transport, self.inbox, bot, owner="p1").poll_once()

        self.assertEqual(result.handled, 1)
        self.assertEqual(self.service.get_row(approval.approval_id)["status"], "APPROVED")
        self.assertEqual(len(self.store.list_commands()), 1)

    def test_restart_resumes_from_persisted_cursor(self) -> None:
        approval = self.service.create_request(make_request())
        update = callback_update(203, approval.approval_id, "approve")
        transport = FakeTransport([update])
        bot = self.make_bot(transport)
        bot.send_approval(approval)
        TelegramPoller(transport, self.inbox, bot, owner="p1").poll_once()

        # A fresh poller (simulated restart) with the same store sees the offset.
        restart_transport = FakeTransport([update])
        restart = TelegramPoller(restart_transport, self.inbox, self.make_bot(restart_transport), owner="p2")
        result = restart.poll_once()

        self.assertEqual(result.received, 0)
        self.assertEqual(restart_transport.get_calls, [204])

    def test_unauthorized_update_recorded_and_advanced(self) -> None:
        approval = self.service.create_request(make_request())
        update = callback_update(204, approval.approval_id, "approve", user_id="123")
        transport = FakeTransport([update])
        bot = self.make_bot(transport, allowed_user_ids={"999"})
        result = TelegramPoller(transport, self.inbox, bot, owner="p1").poll_once()

        self.assertEqual(result.handled, 1)
        self.assertEqual(self.inbox.get_update(204)["status"], "unauthorized")
        self.assertEqual(result.next_offset, 205)
        self.assertEqual(self.service.get_row(approval.approval_id)["status"], "PENDING")
        self.assertEqual(self.store.list_commands(), [])

    def test_malformed_update_is_recorded_and_advanced(self) -> None:
        transport = FakeTransport([{"update_id": 205, "edited_channel_post": {"text": "ignored"}}])
        bot = self.make_bot(transport)
        result = TelegramPoller(transport, self.inbox, bot, owner="p1").poll_once()

        self.assertEqual(result.handled, 1)
        self.assertEqual(self.inbox.get_update(205)["status"], "ignored")
        self.assertEqual(result.next_offset, 206)

    def test_single_poller_lease(self) -> None:
        self.assertTrue(self.inbox.acquire_poller("bot", "a", lease_seconds=60, now="2026-01-01T00:00:00+00:00"))
        self.assertFalse(self.inbox.acquire_poller("bot", "b", lease_seconds=60, now="2026-01-01T00:00:30+00:00"))
        self.assertTrue(self.inbox.acquire_poller("bot", "b", lease_seconds=60, now="2026-01-01T00:01:30+00:00"))

    def test_lease_prevents_competing_poller_result(self) -> None:
        transport = FakeTransport([])
        bot = self.make_bot(transport)
        self.assertTrue(self.inbox.acquire_poller("default", "holder", lease_seconds=60))
        result = TelegramPoller(transport, self.inbox, bot, owner="other").poll_once()
        self.assertTrue(result.skipped)


# ---------------------------------------------------------------------------
# Outbox delivery / downtime
# ---------------------------------------------------------------------------


class OutboxDeliveryTests(_StoreBase):
    def test_ui_mode_outbox_is_sent_when_access_enabled(self) -> None:
        approval = self.service.create_request(make_request(mode=ExecutionMode.UI))
        self.store.enqueue_outbox("telegram", {"approval_id": approval.approval_id}, dedupe_key="stray", workflow_id=WORKFLOW_ID)
        transport = FakeTransport()
        bot = self.make_bot(transport)

        results = bot.deliver_outbox()

        self.assertEqual(results[0]["status"], "sent")
        self.assertEqual(len(transport.sent), 1)
        self.assertEqual(self.store.list_outbox()[0]["status"], "sent")

    def test_autonomous_delivery_retries_after_downtime(self) -> None:
        approval = self.service.create_request(make_request(mode=ExecutionMode.AUTONOMOUS))
        router = HumanInteractionRouter(self.store, telegram_enabled=True)
        intent = router.route_approval(approval)
        self.assertTrue(intent.outbox_id)

        failing = FakeTransport(fail_send=True)
        bot = self.make_bot(failing)
        first = bot.deliver_outbox()
        self.assertEqual(first[0]["status"], "retry")
        self.assertEqual(failing.sent, [])
        row = self.store.list_outbox(status="pending")[0]
        self.assertEqual(int(row["attempts"]), 1)
        self.assertIn("sendMessage", row["delivery_error"])

        working = FakeTransport()
        retry_bot = self.make_bot(working)
        second = retry_bot.deliver_outbox()
        self.assertEqual(second[0]["status"], "sent")
        self.assertEqual(len(working.sent), 1)
        self.assertEqual(self.store.list_outbox(status="sent").__len__(), 1)
        self.assertEqual(len(self.inbox.list_messages()), 1)


# ---------------------------------------------------------------------------
# /url intake
# ---------------------------------------------------------------------------


class UrlCommandTests(_StoreBase):
    def _worker(self) -> WorkflowWorker:
        return WorkflowWorker(self.store, StubService(), worker_id="w-url")

    def test_url_without_preference_asks_for_region(self) -> None:
        transport = FakeTransport()
        bot = self.make_bot(transport, worker=self._worker())

        outcome = bot.handle_update(message_update(301, "/url https://careers.acme.com/jobs/1"))

        self.assertEqual(outcome.status, "awaiting_country")
        self.assertEqual(self.store.list_commands(), [])
        buttons = transport.sent[-1]["reply_markup"]["inline_keyboard"][0]
        self.assertEqual([b["text"] for b in buttons], ["US", "EU"])
        self.assertIsNotNone(self.inbox.pop_pending_url(CHAT_ID, USER_ID))

    def test_region_selection_starts_autonomous_workflow_through_intake(self) -> None:
        transport = FakeTransport()
        worker = self._worker()
        bot = self.make_bot(transport, worker=worker)

        bot.handle_update(message_update(302, "/url https://careers.acme.com/jobs/1"))
        selection = bot.handle_callback_query(country_update(303, "us")["callback_query"])

        self.assertEqual(selection.status, "country_selected")
        commands = self.store.list_commands()
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0].command_type, COMMAND_START_URL)
        self.assertEqual(commands[0].payload["target_country"], "US")

        result = worker.process_one()
        self.assertIsNotNone(result)
        self.assertEqual(len(worker.service.started), 1)
        workflow = worker.service.started[0]
        self.assertEqual(workflow.execution_mode, ExecutionMode.AUTONOMOUS)
        self.assertEqual(workflow.initiator.source.value, "telegram_url")
        self.assertEqual(len(self.store.list_jobs()), 1)
        self.assertEqual(self.store.get_command(commands[0].command_id).status, "done")

    def test_standalone_worker_reconstructs_url_aware_service(self) -> None:
        self.inbox.set_preference(CHAT_ID, USER_ID, "US")
        transport = FakeTransport()
        bot = self.make_bot(transport, worker=self._worker())
        bot.handle_update(message_update(308, "/url https://careers.acme.com/jobs/3"))
        started = StubService()
        seen_jobs: list[dict] = []

        def factory(_store, _approvals):
            def build(job):
                seen_jobs.append(dict(job))
                return started
            return build

        with patch("src.workflow.ui_server._default_service_factory", factory):
            outcome = _run_worker_iteration(self.store)

        self.assertEqual(outcome, COMMAND_START_URL)
        self.assertEqual(seen_jobs[0]["url"], "https://careers.acme.com/jobs/3")
        self.assertEqual(len(started.started), 1)

    def test_duplicate_url_update_enqueues_once(self) -> None:
        self.inbox.set_preference(CHAT_ID, USER_ID, "US")
        transport = FakeTransport()
        bot = self.make_bot(transport, worker=self._worker())

        bot.handle_update(message_update(304, "/url https://careers.acme.com/jobs/2"))
        bot.handle_update(message_update(304, "/url https://careers.acme.com/jobs/2"))

        commands = self.store.list_commands()
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0].command_type, COMMAND_START_URL)

    def test_unsafe_url_is_rejected(self) -> None:
        self.inbox.set_preference(CHAT_ID, USER_ID, "US")
        transport = FakeTransport()
        bot = self.make_bot(transport, worker=self._worker())

        outcome = bot.handle_update(message_update(305, "/url http://localhost:8000/jobs/1"))

        self.assertEqual(outcome.status, "invalid_url")
        self.assertEqual(self.store.list_commands(), [])

    def test_url_uses_stored_preference(self) -> None:
        self.inbox.set_preference(CHAT_ID, USER_ID, "EU")
        transport = FakeTransport()
        bot = self.make_bot(transport, worker=self._worker())

        outcome = bot.handle_update(message_update(306, "/url https://jobs.ashbyhq.com/base-power/abc123"))

        self.assertEqual(outcome.status, "awaiting_destination")
        self.assertEqual(self.store.list_commands(), [])
        self.assertIsNotNone(self.inbox.get_pending_url(CHAT_ID, USER_ID))
        queued = bot.handle_update(message_update(309, "/destination NL"))
        self.assertEqual(queued.status, "url_queued")
        self.assertEqual(self.store.list_commands()[0].payload["target_country"], "EU")
        self.assertEqual(self.store.list_commands()[0].payload["destination_country_code"], "NL")

    def test_destination_updates_legacy_pending_url_command(self) -> None:
        worker = self._worker()
        command = worker.enqueue_url_start(
            "https://careers.acme.com/jobs/eu-role",
            target_country="EU",
            actor_id=USER_ID,
            update_id="legacy-eu",
        )
        self.inbox.set_preference(CHAT_ID, USER_ID, "EU")
        bot = self.make_bot(FakeTransport(), worker=worker)

        outcome = bot.handle_update(message_update(310, f"/destination {command.workflow_id} NL"))

        self.assertEqual(outcome.status, "destination_saved")
        updated = self.store.get_command(command.command_id)
        self.assertEqual(updated.status, "pending")
        self.assertEqual(updated.payload["destination_country_code"], "NL")

    def test_country_command_sets_preference(self) -> None:
        transport = FakeTransport()
        bot = self.make_bot(transport)
        outcome = bot.handle_update(message_update(307, "/country eu"))
        self.assertEqual(outcome.status, "country_set")
        self.assertEqual(self.inbox.get_preference(CHAT_ID, USER_ID), "EU")


class TelegramRuntimeConfigurationTests(unittest.TestCase):
    def test_unconfigured_poller_fails_before_constructing_transport(self):
        from src.notifications.telegram_ingest import poll_durable_from_env
        with patch.dict('os.environ', {'GCE_TELEGRAM_ACCESS_ENABLED': '0', 'GCE_TELEGRAM_CHAT_ID': '555',
                                       'GCE_TELEGRAM_ALLOWED_USER_IDS': '999', 'GCE_TELEGRAM_ALLOWED_WORKFLOW_IDS': '*'}), \
             patch('src.notifications.telegram_commands.HttpTelegramTransport.from_env') as transport:
            result = poll_durable_from_env()
        self.assertFalse(result['ok'])
        self.assertTrue(result['skipped'])
        transport.assert_not_called()


class CrossInterfaceApprovalTests(_StoreBase):
    def setUp(self) -> None:
        super().setUp()
        workflow = WorkflowState(workflow_id=WORKFLOW_ID, execution_mode=ExecutionMode.UI,
                                 target_country=TargetCountry.US,
                                 initiator=WorkflowInitiator(source=InitiatorSource.UI, actor_id="ui"))
        self.store.ensure_case(workflow)
        self.approval = self.service.create_request(make_request(mode=ExecutionMode.UI))
        self.transport = FakeTransport()
        self.bot = TelegramBot(self.transport, store=self.store, approval_service=self.service, inbox=self.inbox,
                               allowed_chat_id=CHAT_ID, allowed_user_ids=(USER_ID,), allowed_workflow_ids=(WORKFLOW_ID,))

    def card_callback(self, action="approve"):
        result = self.bot.handle_update(message_update(900, f"/review {self.approval.approval_id}"))
        self.assertEqual(result.status, "review")
        callback = callback_update(901, self.approval.approval_id, action)["callback_query"]
        callback["message"]["message_id"] = self.transport.sent[-1]["message_id"]
        return callback

    def test_review_and_resolve_ui_workflow_through_fake_telegram(self):
        callback = self.card_callback()
        result = self.bot.handle_callback_query(callback)
        self.assertEqual(result.status, "resolved")
        self.assertEqual(self.service.get_row(self.approval.approval_id)["status"], "APPROVED")
        self.assertEqual(self.service.get(self.approval.approval_id).execution_mode, ExecutionMode.UI)
        self.assertEqual(len(self.store.list_commands()), 1)
        self.assertEqual(self.bot.handle_callback_query(callback).status, "terminal")
        self.assertEqual(len(self.store.list_commands()), 1)

    def test_forged_card_wrong_workflow_action_and_identity_fail_closed(self):
        callback = self.card_callback()
        for variation in ("message", "actor", "chat", "approval"):
            import copy
            forged = copy.deepcopy(callback)
            if variation == "message": forged["message"]["message_id"] += 1
            if variation == "actor": forged["from"]["id"] = 100
            if variation == "chat": forged["message"]["chat"]["id"] = 100
            if variation == "approval": forged["data"] = "a:other"
            self.assertIn(self.bot.handle_callback_query(forged).status, {"unauthorized", "invalid_callback"})
        self.bot.allowed_workflow_ids.clear()
        self.assertEqual(self.bot.handle_callback_query(callback).status, "unauthorized")
        self.assertEqual(self.service.get_row(self.approval.approval_id)["status"], "PENDING")
        self.assertEqual(self.store.list_commands(), [])

    def test_reopened_service_retains_card_binding_and_shared_hold_then_reject(self):
        callback = self.card_callback("hold")
        reopened = WorkflowStore(self.store.db_path)
        bot = TelegramBot(FakeTransport(), store=reopened, approval_service=ApprovalService(reopened),
                          inbox=TelegramInbox(reopened), allowed_chat_id=CHAT_ID, allowed_user_ids=(USER_ID,),
                          allowed_workflow_ids=(WORKFLOW_ID,))
        self.assertEqual(bot.handle_callback_query(callback).status, "held")
        callback["data"] = approval_mod.encode_approval_callback(self.approval.approval_id, "reject")
        self.assertEqual(bot.handle_callback_query(callback).status, "resolved")
        self.assertEqual(ApprovalService(reopened).get_row(self.approval.approval_id)["status"], "REJECTED")
        self.assertEqual(len(reopened.list_commands()), 1)

    def test_notifications_disabled_do_not_disable_explicit_review(self):
        self.store.enqueue_outbox("telegram", {"approval_id": self.approval.approval_id},
                                  workflow_id=WORKFLOW_ID, dedupe_key="optional")
        with patch.dict('os.environ', {'GCE_TELEGRAM_NOTIFICATIONS_ENABLED': '0'}):
            self.assertEqual(self.bot.deliver_outbox(), [])
            self.assertEqual(len(self.store.list_outbox(status="pending")), 1)
            callback = self.card_callback("reject")
            self.assertEqual(self.bot.handle_callback_query(callback).status, "resolved")
            self.assertEqual(self.service.get_row(self.approval.approval_id)["status"], "REJECTED")

    def test_changed_principal_or_card_binding_is_denied_atomically(self):
        callback = self.card_callback()
        self.bot.allowed_user_ids.add("123")
        callback["from"]["id"] = 123
        self.assertEqual(self.bot.handle_callback_query(callback).status, "invalid_callback")
        outcome = self.service.resolve(self.approval.approval_id, "approve", actor_id=USER_ID, source="telegram",
                                       request_revision=1, expected_workflow_id=WORKFLOW_ID,
                                       expected_artifact_digest=self.approval.context.artifact_digest,
                                       telegram_card={"chat_id": CHAT_ID, "message_id": "not-the-card", "principal_id": USER_ID})
        self.assertEqual(outcome.status, "stale")
        self.assertEqual(self.store.list_commands(), [])

    def test_outbox_workflow_mismatch_is_not_disclosed(self):
        self.store.enqueue_outbox("telegram", {"kind": "progress", "workflow_id": "other", "summary": "private"},
                                  workflow_id=WORKFLOW_ID, dedupe_key="mismatch")
        self.assertEqual(self.bot.deliver_outbox(), [])
        self.assertEqual(self.transport.sent, [])
        self.assertEqual(len(self.store.list_outbox(status="pending")), 1)

    def test_competing_ui_and_telegram_decisions_have_one_winner(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        callback = self.card_callback("approve")
        start = threading.Barrier(2)
        def telegram():
            start.wait()
            return self.bot.handle_callback_query(callback).status
        def ui():
            start.wait()
            return ApprovalService(WorkflowStore(self.store.db_path)).resolve(
                self.approval.approval_id, "reject", actor_id="ui", source="ui", request_revision=1).status
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda fn: fn(), (telegram, ui)))
        self.assertEqual(results.count("resolved"), 1)
        self.assertIn(self.service.get_row(self.approval.approval_id)["status"], {"APPROVED", "REJECTED"})
        self.assertEqual(len(self.store.list_commands()), 1)
        self.assertEqual(len(self.service.list_resolutions(self.approval.approval_id)), 1)

    def test_denied_action_from_card_cannot_override_shared_contract(self):
        with self.store.transaction() as conn:
            conn.execute("UPDATE approvals SET available_actions_json=? WHERE approval_id=?", ('[\"HOLD\"]', self.approval.approval_id))
        self.approval = self.service.get(self.approval.approval_id)
        callback = self.card_callback("approve")
        self.assertEqual(self.bot.handle_callback_query(callback).status, "invalid_callback")
        self.assertEqual(self.service.resolve(self.approval.approval_id, "approve").status, "invalid")
        self.assertEqual(self.service.get_row(self.approval.approval_id)["status"], "PENDING")
        self.assertEqual(self.store.list_commands(), [])

    def test_inaccessible_approval_does_not_disclose_review(self):
        self.bot.allowed_workflow_ids = {'different-workflow'}
        result = self.bot.handle_update(message_update(901, f'/review {self.approval.approval_id}'))
        self.assertEqual(result.status, 'not_found')
        self.assertNotIn(self.approval.approval_id, self.transport.sent[-1]['text'])
        self.assertEqual(self.service.get_row(self.approval.approval_id)['status'], 'PENDING')
        self.assertEqual(self.store.list_commands(), [])

    def test_card_digest_change_is_rejected(self):
        callback = self.card_callback()
        with self.store.transaction() as conn:
            conn.execute('UPDATE approvals SET artifact_digest=? WHERE approval_id=?', ('sha256:changed', self.approval.approval_id))
        self.assertEqual(self.bot.handle_callback_query(callback).status, 'invalid_callback')
        self.assertEqual(self.service.get_row(self.approval.approval_id)['status'], 'PENDING')
        self.assertEqual(self.store.list_commands(), [])

    def test_card_revision_change_is_rejected(self):
        callback = self.card_callback()
        with self.store.transaction() as conn:
            conn.execute("UPDATE approvals SET request_revision=request_revision+1 WHERE approval_id=?", (self.approval.approval_id,))
        self.assertEqual(self.bot.handle_callback_query(callback).status, "invalid_callback")
        self.assertEqual(self.service.get_row(self.approval.approval_id)["status"], "PENDING")
        self.assertEqual(self.store.list_commands(), [])


if __name__ == "__main__":
    unittest.main()

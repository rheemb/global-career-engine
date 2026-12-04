"""Phase 7 tests: the approval channel contract and grant separation.

Verifies that UI and autonomous modes resolve approvals through the SAME durable
service, that UI mode creates zero Telegram intent, and that resume / application
/ outreach grants are disjoint (decision D9). Hermetic: temporary DBs, spy
notifier, no live transport.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
import json

from db.workflow_store import WorkflowStore
from workflow.approval_service import ApprovalService
from workflow.domain import (
    ApprovalAction,
    ApprovalContext,
    ApprovalRequest,
    ApprovalType,
    ExecutionMode,
    InitiatorSource,
    TargetCountry,
    WorkflowInitiator,
    WorkflowState,
)
from workflow.human_interaction import CHANNEL_TELEGRAM, CHANNEL_UI, HumanInteractionRouter
from workflow.policy import APPLICATION_GRANT_ACTIONS, OUTREACH_GRANT_ACTIONS, RESUME_GRANT_ACTIONS
from workflow.graph import WorkflowNodes
from workflow.service import WorkflowService
from notifications.telegram_ingest import _reconcile_pending_approval_outbox


def _request(mode: ExecutionMode, *, workflow_id: str = "wf-1", action: str = "approve_tailored_resume") -> ApprovalRequest:
    return ApprovalRequest(
        workflow_id=workflow_id,
        approval_type=ApprovalType.RESUME,
        execution_mode=mode,
        target_country=TargetCountry.US,
        requested_action=action,
        context=ApprovalContext(summary="review", artifact_digest="sha256:abc", policy_version="policy/v1"),
    )


class _Base(unittest.TestCase):
    def new_store(self) -> WorkflowStore:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return WorkflowStore(Path(tmp.name) / "state.sqlite")


class ChannelParityTests(_Base):
    def setUp(self) -> None:
        notifications = patch.dict('os.environ', {'GCE_TELEGRAM_NOTIFICATIONS_ENABLED': '1'})
        notifications.start()
        self.addCleanup(notifications.stop)

    def test_poller_reconciles_pending_autonomous_approval_intents(self) -> None:
        store = self.new_store()
        approval_service = ApprovalService(store)
        approval_service.create_request(_request(ExecutionMode.AUTONOMOUS))

        self.assertEqual(_reconcile_pending_approval_outbox(store, approval_service), 1)
        self.assertEqual(len(store.list_outbox(status="pending")), 1)
        self.assertEqual(_reconcile_pending_approval_outbox(store, approval_service), 1)
        self.assertEqual(len(store.list_outbox(status="pending")), 1)

    def test_ui_mode_notification_obeys_preference(self) -> None:
        store = self.new_store()
        notifier = MagicMock()
        disabled = HumanInteractionRouter(store, telegram_notifier=notifier, telegram_enabled=False, auto_deliver=True)
        intent = disabled.route_approval(_request(ExecutionMode.UI))
        self.assertEqual(intent.channel, CHANNEL_UI)
        self.assertFalse(intent.telegram)
        self.assertEqual(store.list_outbox(), [])
        notifier.assert_not_called()
        enabled = HumanInteractionRouter(store, telegram_enabled=True)
        self.assertTrue(enabled.route_approval(_request(ExecutionMode.UI)).outbox_id)
        self.assertEqual(len(store.list_outbox()), 1)

    def test_graph_gate_routes_autonomous_approval_to_outbox(self) -> None:
        store = self.new_store()
        approval_service = ApprovalService(store)
        pass_node = lambda state: state
        nodes = WorkflowNodes(extract_jd=pass_node, analyze_jd=pass_node, match_candidate=pass_node)
        service = WorkflowService(nodes, store=store, approval_service=approval_service, use_langgraph=False)
        workflow = WorkflowState(
            workflow_id="wf-graph-gate",
            execution_mode=ExecutionMode.AUTONOMOUS,
            target_country=TargetCountry.US,
            initiator=WorkflowInitiator(source=InitiatorSource.TELEGRAM_URL),
        )
        request = _request(ExecutionMode.AUTONOMOUS, workflow_id=workflow.workflow_id)
        service.graph._build_approval = lambda *_args: request

        result = service.graph._handle_gate(
            {"workflow": workflow, "node_trace": []},
            workflow,
            [],
            fallback_target="AUTHORIZE_APPLICATION",
        )

        self.assertEqual(result["workflow"].status.value, "WAITING_APPROVAL")
        rows = store.list_outbox(status="pending")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["workflow_id"], workflow.workflow_id)

    def test_graph_gate_keeps_ui_approval_telegram_silent(self) -> None:
        store = self.new_store()
        approval_service = ApprovalService(store)
        pass_node = lambda state: state
        nodes = WorkflowNodes(extract_jd=pass_node, analyze_jd=pass_node, match_candidate=pass_node)
        service = WorkflowService(nodes, store=store, approval_service=approval_service, use_langgraph=False,
                                  interaction_router=HumanInteractionRouter(store, telegram_enabled=False))
        workflow = WorkflowState(
            workflow_id="wf-ui-gate",
            execution_mode=ExecutionMode.UI,
            target_country=TargetCountry.US,
            initiator=WorkflowInitiator(source=InitiatorSource.UI),
        )
        request = _request(ExecutionMode.UI, workflow_id=workflow.workflow_id)
        service.graph._build_approval = lambda *_args: request

        service.graph._handle_gate(
            {"workflow": workflow, "node_trace": []},
            workflow,
            [],
            fallback_target="AUTHORIZE_APPLICATION",
        )

        self.assertEqual(store.list_outbox(), [])

    def test_autonomous_records_intent_without_send(self) -> None:
        store = self.new_store()
        notifier = MagicMock()
        router = HumanInteractionRouter(store, telegram_notifier=notifier, telegram_enabled=True)
        intent = router.route_approval(_request(ExecutionMode.AUTONOMOUS))
        self.assertEqual(intent.channel, CHANNEL_TELEGRAM)
        self.assertTrue(intent.outbox_id)
        notifier.assert_not_called()

    def test_origin_matrix_shares_ui_and_telegram_decisions(self) -> None:
        from notifications.telegram_commands import TelegramBot
        from notifications.telegram_ingest import TelegramInbox
        from test_telegram_callbacks import FakeTransport, callback_update, message_update, CHAT_ID, USER_ID
        from src.workflow import ui_server as ui

        for origin, mode in ((InitiatorSource.UI, ExecutionMode.UI),
                             (InitiatorSource.TELEGRAM_URL, ExecutionMode.AUTONOMOUS),
                             (InitiatorSource.CLI, ExecutionMode.UI)):
            for channel, action in (("telegram", "approve"), ("telegram", "reject"), ("telegram", "hold"),
                                    ("ui", "approve"), ("ui", "reject"), ("ui", "hold"),
                                    ("cli", "approve"), ("cli", "reject"), ("cli", "hold")):
                with self.subTest(origin=origin, mode=mode, channel=channel, action=action):
                    store = self.new_store()
                    wf = WorkflowState(workflow_id="wf-matrix", execution_mode=mode, target_country=TargetCountry.US,
                                       initiator=WorkflowInitiator(source=origin, actor_id="synthetic"))
                    store.ensure_case(wf)
                    service = ApprovalService(store)
                    approval = service.create_request(_request(mode, workflow_id=wf.workflow_id, action="other_gate"))
                    if channel == "telegram":
                        transport = FakeTransport()
                        bot = TelegramBot(transport, store=store, approval_service=service, inbox=TelegramInbox(store),
                                          allowed_chat_id=CHAT_ID, allowed_user_ids=(USER_ID,), allowed_workflow_ids=(wf.workflow_id,))
                        self.assertEqual(bot.handle_update(message_update(1, f"/review {approval.approval_id}")).status, "review")
                        callback = callback_update(2, approval.approval_id, action)["callback_query"]
                        callback["message"]["message_id"] = transport.sent[-1]["message_id"]
                        result = bot.handle_callback_query(callback).status
                    elif channel == "cli":
                        from src.workflow.approval_service import main as cli_main
                        from contextlib import redirect_stdout
                        from io import StringIO
                        output = StringIO()
                        with patch('src.paths.load_project_env'), patch('src.paths.workflow_db_path', return_value=store.db_path), redirect_stdout(output):
                            self.assertEqual(cli_main(['review', '--workflow-id', wf.workflow_id, '--approval-id', approval.approval_id]), 0)
                            shown = json.loads(output.getvalue())['approval']
                            output = StringIO()
                            with redirect_stdout(output):
                                self.assertEqual(cli_main(['decide', '--workflow-id', wf.workflow_id, '--approval-id', approval.approval_id,
                                                           '--action', action, '--revision', str(shown['request_revision']),
                                                           '--artifact-digest', shown['artifact_digest']]), 0)
                            result = json.loads(output.getvalue())['status']
                    else:
                        ui.set_ui_workflow_context(ui.build_ui_workflow_context(store=store, approval_service=service))
                        try:
                            response = ui.route_post(f"/api/workflows/{wf.workflow_id}/approvals/{approval.approval_id}/resolve",
                                                     {"action": action, "request_revision": approval.request_revision})
                            self.assertEqual(response[0], 200)
                            result = json.loads(response[2])["resolution"]["status"]
                        finally:
                            ui.set_ui_workflow_context(None)
                    self.assertEqual(result, "held" if action == "hold" else "resolved")
                    self.assertEqual(service.get(approval.approval_id).execution_mode, mode)
                    self.assertEqual(len(store.list_commands()), 0 if action == "hold" else 1)

    def test_cli_denies_mismatched_workflow_revision_and_digest(self) -> None:
        from src.workflow.approval_service import main as cli_main
        from contextlib import redirect_stdout
        from io import StringIO
        store = self.new_store()
        wf = WorkflowState(workflow_id='wf-cli', execution_mode=ExecutionMode.UI, target_country=TargetCountry.US,
                           initiator=WorkflowInitiator(source=InitiatorSource.CLI, actor_id='local-cli'))
        store.ensure_case(wf)
        service = ApprovalService(store)
        approval = service.create_request(_request(ExecutionMode.UI, workflow_id=wf.workflow_id, action='other_gate'))
        for workflow_id, revision, digest in [('other', '1', 'sha256:abc'), ('wf-cli', '2', 'sha256:abc'), ('wf-cli', '1', 'bad')]:
            with self.subTest(workflow=workflow_id, revision=revision, digest=digest):
                output = StringIO()
                with patch('src.paths.load_project_env'), patch('src.paths.workflow_db_path', return_value=store.db_path), redirect_stdout(output):
                    code = cli_main(['decide', '--workflow-id', workflow_id, '--approval-id', approval.approval_id,
                                     '--action', 'approve', '--revision', revision, '--artifact-digest', digest])
                self.assertEqual(code, 1)
                self.assertIn(json.loads(output.getvalue())['status'], {'not_found', 'stale'})
                self.assertEqual(service.get_row(approval.approval_id)['status'], 'PENDING')
                self.assertEqual(store.list_commands(), [])

    def test_resolution_is_transport_independent(self) -> None:
        # The same durable service resolves the gate in UI mode; no transport is
        # involved and exactly one resume command is written.
        store = self.new_store()
        service = ApprovalService(store)
        request = _request(ExecutionMode.UI)
        stored = service.create_request(request)
        HumanInteractionRouter(store).route_approval(stored)  # UI projection only

        outcome = service.resolve(stored.approval_id, ApprovalAction.APPROVE, actor_id="tester")
        self.assertTrue(outcome.resume_command_id)
        self.assertEqual(len(store.list_commands()), 1)
        self.assertEqual(store.list_outbox(), [])


class GrantSeparationTests(unittest.TestCase):
    def test_grant_action_sets_are_disjoint(self) -> None:
        self.assertTrue(RESUME_GRANT_ACTIONS)
        self.assertTrue(APPLICATION_GRANT_ACTIONS)
        self.assertTrue(OUTREACH_GRANT_ACTIONS)
        self.assertEqual(RESUME_GRANT_ACTIONS & APPLICATION_GRANT_ACTIONS, set())
        self.assertEqual(RESUME_GRANT_ACTIONS & OUTREACH_GRANT_ACTIONS, set())
        self.assertEqual(APPLICATION_GRANT_ACTIONS & OUTREACH_GRANT_ACTIONS, set())

    def test_resume_grant_is_not_application_or_outreach(self) -> None:
        self.assertIn("approve_resume", RESUME_GRANT_ACTIONS)
        self.assertNotIn("approve_resume", APPLICATION_GRANT_ACTIONS)
        self.assertNotIn("approve_resume", OUTREACH_GRANT_ACTIONS)


if __name__ == "__main__":
    unittest.main()

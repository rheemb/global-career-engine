"""Phase 7 tests for durable approvals, grants, and the human-interaction router.

Port of layoff-pilot/tests/test_durable_approvals.py with imports retargeted to
the new namespace. Hermetic: temporary SQLite databases, fake nodes, and
injected spies. No network, no models, no Telegram, no browser.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from db.workflow_store import WorkflowStore
from workflow.approval_service import (
    APPROVAL_RESUME_COMMAND,
    OUTCOME_CONFLICT,
    OUTCOME_DUPLICATE,
    OUTCOME_HELD,
    OUTCOME_LEGACY,
    OUTCOME_RESOLVED,
    OUTCOME_STALE,
    ApprovalService,
    request_key_for,
)
from workflow.domain import (
    ApprovalAction,
    ApprovalContext,
    ApprovalRequest,
    ApprovalStatus,
    ApprovalType,
    CandidateMatch,
    ExecutionMode,
    InitiatorSource,
    JDAnalysis,
    JDExtractionContent,
    JDExtractionMethod,
    JDExtractionResult,
    JDExtractionSource,
    JDExtractionStatus,
    JDRequirement,
    JevDecisionKind,
    JevDecisionRecord,
    MatchStatus,
    RequirementKind,
    RequirementMatch,
    ResumeJDAlignmentReport,
    ResumeKind,
    ResumeVersion,
    TargetCountry,
    WorkflowInitiator,
    WorkflowState,
)
from workflow.graph import STAGE_APPROVAL, STAGE_AUTHORIZE, HumanDecision, WorkflowNodes
from workflow.human_interaction import CHANNEL_TELEGRAM, CHANNEL_UI, HumanInteractionRouter
from workflow.service import WorkflowService
from workflow.worker import COMMAND_RESUME, WorkflowWorker


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_request(
    *,
    workflow_id: str = "wf-1",
    approval_id: str = "appr_wf-1_1",
    approval_type: ApprovalType = ApprovalType.RESUME,
    mode: ExecutionMode = ExecutionMode.UI,
    digest: str = "sha256:abc",
    action: str = "approve_tailored_resume",
    revision: int = 1,
    job_id: str = "job-1",
    case_id: str = "case-1",
) -> ApprovalRequest:
    return ApprovalRequest(
        approval_id=approval_id,
        workflow_id=workflow_id,
        job_id=job_id,
        application_case_id=case_id,
        approval_type=approval_type,
        execution_mode=mode,
        target_country=TargetCountry.US,
        requested_action=action,
        context=ApprovalContext(summary="review", artifact_digest=digest, policy_version="policy/v1"),
        request_revision=revision,
    )


def make_extraction() -> JDExtractionResult:
    return JDExtractionResult(
        status=JDExtractionStatus.SUCCESS,
        source=JDExtractionSource(original_url="https://example.com/job"),
        content=JDExtractionContent(title="Data Engineer", company="Acme", plain_text="Requirements: Python and SQL."),
        method=JDExtractionMethod.JSON_LD,
    )


def make_nodes(*, jev: str | None = None, tailor: bool = True, claims: str | None = "ok", align: bool = True) -> WorkflowNodes:
    def extract(state):
        workflow = state["workflow"].model_copy(deep=True)
        workflow.jd = make_extraction()
        return {"workflow": workflow}

    def analyze(state):
        workflow = state["workflow"].model_copy(deep=True)
        workflow.jd_analysis = JDAnalysis(
            job_revision_id="rev-1",
            requirements=[JDRequirement(requirement_id="R1", text="Python", kind=RequirementKind.REQUIRED)],
        )
        return {"workflow": workflow}

    def match(state):
        workflow = state["workflow"].model_copy(deep=True)
        workflow.candidate_match = CandidateMatch(
            job_revision_id="rev-1",
            overall=MatchStatus.STRONG,
            entries=[RequirementMatch(requirement_id="R1", status=MatchStatus.STRONG)],
        )
        return {"workflow": workflow}

    jev_node = None
    if jev == "request_approval":
        def jev_node(state):
            workflow = state["workflow"].model_copy(deep=True)
            workflow.jev_decision = JevDecisionRecord(decision=JevDecisionKind.REQUEST_APPROVAL)
            return {"workflow": workflow}

    tailor_node = None
    if tailor:
        def tailor_node(state):
            workflow = state["workflow"].model_copy(deep=True)
            workflow.resume_versions = [
                *workflow.resume_versions,
                ResumeVersion(
                    workflow_id=workflow.workflow_id,
                    job_revision_id=workflow.job_revision_id or "rev-1",
                    kind=ResumeKind.TAILORED,
                    digest=f"sha256:{len(workflow.resume_versions) + 1}",
                ),
            ]
            return {"workflow": workflow}

    claims_node = None
    if claims is not None:
        blocks = claims == "block"

        def claims_node(state):
            from workflow.domain import ClaimReport

            return {"claim_report": ClaimReport(resume_version_id="res-1", unsupported_count=1 if blocks else 0)}

    align_node = None
    if align:
        def align_node(state):
            return {"alignment_report": ResumeJDAlignmentReport(job_revision_id="rev-1", aggregate_score=70.0)}

    return WorkflowNodes(
        extract_jd=extract,
        analyze_jd=analyze,
        match_candidate=match,
        jev_decision=jev_node,
        tailor_resume=tailor_node,
        validate_claims=claims_node,
        evaluate_alignment=align_node,
    )


class _StoreBase(unittest.TestCase):
    def new_store(self) -> WorkflowStore:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return WorkflowStore(Path(tmp.name) / "state.sqlite")


# ---------------------------------------------------------------------------
# Creation / linkage
# ---------------------------------------------------------------------------


class CreateRequestTests(_StoreBase):
    def test_create_is_idempotent_and_linked(self) -> None:
        store = self.new_store()
        service = ApprovalService(store)
        request = make_request()

        first = service.create_request(request)
        second = service.create_request(request)

        self.assertEqual(first.approval_id, second.approval_id)
        self.assertEqual(service.list_approvals(workflow_id="wf-1").__len__(), 1)
        row = service.get_row("appr_wf-1_1")
        self.assertIsNotNone(row)
        self.assertEqual(row["workflow_id"], "wf-1")
        self.assertEqual(row["job_id"], "job-1")
        self.assertEqual(row["application_case_id"], "case-1")
        self.assertEqual(row["status"], "PENDING")
        self.assertEqual(row["artifact_digest"], "sha256:abc")
        self.assertEqual(request_key_for(request), row["request_key"])

    def test_unique_approval_ids_across_workflows(self) -> None:
        store = self.new_store()
        service = ApprovalService(store)
        service.create_request(make_request(workflow_id="wf-a", approval_id="appr_a"))
        service.create_request(make_request(workflow_id="wf-b", approval_id="appr_b"))
        self.assertEqual(len(service.list_approvals()), 2)

    def test_new_artifact_revision_supersedes_and_revokes_grant(self) -> None:
        store = self.new_store()
        service = ApprovalService(store)
        service.create_request(make_request(digest="sha256:v1"))
        approved = service.resolve("appr_wf-1_1", ApprovalAction.APPROVE, actor_id="t")
        self.assertEqual(approved.status, OUTCOME_RESOLVED)
        self.assertTrue(service.active_grants("wf-1"))

        service.create_request(make_request(approval_id="appr_wf-1_1b", digest="sha256:v2"))

        self.assertEqual(service.get_row("appr_wf-1_1")["status"], "SUPERSEDED")
        self.assertEqual(service.active_grants("wf-1"), [])

    def test_different_gate_action_is_not_superseded(self) -> None:
        store = self.new_store()
        service = ApprovalService(store)
        service.create_request(make_request(digest="", action="review_candidate_match"))
        service.create_request(make_request(approval_id="appr_wf-1_2", digest="sha256:v1", action="approve_tailored_resume"))
        self.assertEqual(service.get_row("appr_wf-1_1")["status"], "PENDING")
        self.assertEqual(service.get_row("appr_wf-1_2")["status"], "PENDING")


# ---------------------------------------------------------------------------
# Resolution / compare-and-set
# ---------------------------------------------------------------------------


class ResolutionTests(_StoreBase):
    def test_approve_binds_grant_and_one_resume_command(self) -> None:
        store = self.new_store()
        service = ApprovalService(store)
        service.create_request(make_request())
        outcome = service.resolve("appr_wf-1_1", ApprovalAction.APPROVE, actor_id="tester")
        self.assertEqual(outcome.status, OUTCOME_RESOLVED)
        self.assertEqual(outcome.approval_status, ApprovalStatus.APPROVED)
        self.assertTrue(outcome.resume_command_id)
        self.assertTrue(outcome.grant_id)
        self.assertEqual(service.get_row("appr_wf-1_1")["status"], "APPROVED")

        commands = store.list_commands()
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0].command_type, COMMAND_RESUME)
        self.assertEqual(commands[0].workflow_id, "wf-1")
        self.assertEqual(commands[0].payload["decision"]["action"], "APPROVE")

    def test_duplicate_approve_is_noop(self) -> None:
        store = self.new_store()
        service = ApprovalService(store)
        service.create_request(make_request())
        service.resolve("appr_wf-1_1", ApprovalAction.APPROVE, actor_id="t")
        second = service.resolve("appr_wf-1_1", ApprovalAction.APPROVE, actor_id="t")
        self.assertEqual(second.status, OUTCOME_DUPLICATE)
        self.assertEqual(len(store.list_commands()), 1)
        self.assertEqual(len(service.list_resolutions("appr_wf-1_1")), 1)

    def test_hold_is_resumable_and_has_no_command(self) -> None:
        store = self.new_store()
        service = ApprovalService(store)
        service.create_request(make_request())
        held = service.resolve("appr_wf-1_1", ApprovalAction.HOLD, actor_id="t")
        self.assertEqual(held.status, OUTCOME_HELD)
        self.assertEqual(held.approval_status, ApprovalStatus.HELD)
        self.assertEqual(store.list_commands(), [])
        self.assertEqual(service.get_row("appr_wf-1_1")["status"], "HELD")

        approved = service.resolve("appr_wf-1_1", ApprovalAction.APPROVE, actor_id="t")
        self.assertEqual(approved.status, OUTCOME_RESOLVED)
        self.assertEqual(service.get_row("appr_wf-1_1")["status"], "APPROVED")
        self.assertEqual(len(store.list_commands()), 1)

    def test_stale_revision_is_rejected(self) -> None:
        store = self.new_store()
        service = ApprovalService(store)
        service.create_request(make_request())
        outcome = service.resolve("appr_wf-1_1", ApprovalAction.APPROVE, request_revision=2)
        self.assertEqual(outcome.status, OUTCOME_STALE)
        self.assertEqual(service.get_row("appr_wf-1_1")["status"], "PENDING")
        self.assertEqual(store.list_commands(), [])

    def test_conflicting_terminal_replay_is_rejected(self) -> None:
        store = self.new_store()
        service = ApprovalService(store)
        service.create_request(make_request())
        service.resolve("appr_wf-1_1", ApprovalAction.APPROVE, actor_id="t")
        conflict = service.resolve("appr_wf-1_1", ApprovalAction.REJECT, actor_id="t2")
        self.assertEqual(conflict.status, OUTCOME_CONFLICT)
        self.assertEqual(service.get_row("appr_wf-1_1")["status"], "APPROVED")
        self.assertEqual(len(store.list_commands()), 1)

    def test_reject_has_no_grant_but_resumes(self) -> None:
        store = self.new_store()
        service = ApprovalService(store)
        service.create_request(make_request())
        outcome = service.resolve("appr_wf-1_1", ApprovalAction.REJECT, actor_id="t")
        self.assertEqual(outcome.status, OUTCOME_RESOLVED)
        self.assertEqual(outcome.grant_id, "")
        self.assertEqual(service.active_grants("wf-1"), [])
        self.assertEqual(len(store.list_commands()), 1)

    def test_edit_on_pending_supersedes_and_resumes(self) -> None:
        store = self.new_store()
        service = ApprovalService(store)
        request = make_request().model_copy(update={"available_actions": [ApprovalAction.APPROVE, ApprovalAction.REJECT,
                                                                           ApprovalAction.HOLD, ApprovalAction.EDIT]})
        service.create_request(request)
        outcome = service.resolve("appr_wf-1_1", ApprovalAction.EDIT, actor_id="t")
        self.assertEqual(outcome.status, OUTCOME_RESOLVED)
        self.assertEqual(service.get_row("appr_wf-1_1")["status"], "SUPERSEDED")
        self.assertEqual(len(store.list_commands()), 1)

    def test_grant_consume_once_and_revoke(self) -> None:
        store = self.new_store()
        service = ApprovalService(store)
        service.create_request(make_request())
        outcome = service.resolve("appr_wf-1_1", ApprovalAction.APPROVE, actor_id="t")
        grant_id = outcome.grant_id
        self.assertTrue(service.consume_grant(grant_id))
        self.assertFalse(service.consume_grant(grant_id))
        self.assertEqual(service.active_grants("wf-1"), [])

        service2 = ApprovalService(store)
        service2.create_request(make_request(approval_id="appr_wf-1_9"))
        outcome2 = service2.resolve("appr_wf-1_9", ApprovalAction.APPROVE, actor_id="t")
        service2.revoke_grants("appr_wf-1_9", reason="manual")
        self.assertFalse(service2.consume_grant(outcome2.grant_id))

    def test_grant_binds_action_target_digest_policy(self) -> None:
        store = self.new_store()
        service = ApprovalService(store)
        service.create_request(make_request(approval_type=ApprovalType.OUTREACH, action="approve_outreach", digest="sha256:out"))
        outcome = service.resolve("appr_wf-1_1", ApprovalAction.APPROVE, actor_id="t")
        grant = service.get_grant(outcome.grant_id)
        self.assertEqual(grant.action, "send_outreach")
        self.assertEqual(grant.target, "approve_outreach")
        self.assertEqual(grant.artifact_digest, "sha256:out")
        self.assertEqual(grant.workflow_id, "wf-1")


# ---------------------------------------------------------------------------
# Legacy import
# ---------------------------------------------------------------------------


class LegacyImportTests(_StoreBase):
    def _legacy_file(self, tmp: str) -> Path:
        payload = {
            "approvals": {
                "req-old-1": {
                    "request": {
                        "request_id": "req-old-1",
                        "job": {"company": "Acme", "title": "DE", "url": "https://x", "metadata": {"country": "us"}},
                        "action": "move_to_pdf_ready",
                        "summary": "old approved",
                        "options": ["approve", "reject", "hold"],
                    },
                    "status": "approved",
                    "decision": {"request_id": "req-old-1", "decision": "approve", "source": "ui", "actor": "", "note": ""},
                    "created_at": "2026-01-01T00:00:00+00:00",
                    "updated_at": "2026-01-02T00:00:00+00:00",
                },
                "req-old-2": {
                    "request": {
                        "request_id": "req-old-2",
                        "job": {"company": "Beta", "title": "AE", "url": "https://y", "metadata": {"country": "de"}},
                        "action": "outreach",
                        "summary": "old pending",
                        "options": ["approve", "reject", "hold"],
                    },
                    "status": "pending",
                    "decision": None,
                    "created_at": "2026-01-03T00:00:00+00:00",
                    "updated_at": "2026-01-03T00:00:00+00:00",
                },
            }
        }
        path = Path(tmp) / "legacy_approvals.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_import_is_non_destructive_and_immutable(self) -> None:
        store = self.new_store()
        service = ApprovalService(store)
        with tempfile.TemporaryDirectory() as tmp:
            path = self._legacy_file(tmp)
            self.assertEqual(service.import_legacy_path(path, source="us", country="us"), 2)
            self.assertEqual(service.import_legacy_path(path, source="us", country="us"), 0)

        mapping = service.legacy_mapping()
        self.assertEqual(len(mapping), 2)
        by_legacy = {row["legacy_id"]: row for row in mapping}
        self.assertIn("req-old-1", by_legacy)
        new_id = by_legacy["req-old-1"]["approval_id"]

        row = service.get_row(new_id)
        self.assertEqual(int(row["legacy"]), 1)
        self.assertEqual(row["status"], "APPROVED")

        outcome = service.resolve(new_id, ApprovalAction.APPROVE, actor_id="t")
        self.assertEqual(outcome.status, OUTCOME_LEGACY)
        with self.assertRaises(ValueError):
            service.issue_grant(new_id)
        self.assertEqual(store.list_commands(), [])
        self.assertEqual(service.active_grants(row["workflow_id"]), [])


# ---------------------------------------------------------------------------
# Human interaction router
# ---------------------------------------------------------------------------


class HumanInteractionTests(_StoreBase):
    def test_ui_mode_creates_no_telegram_intent(self) -> None:
        store = self.new_store()
        notifier = MagicMock()
        router = HumanInteractionRouter(store, telegram_notifier=notifier, telegram_enabled=False, auto_deliver=True)

        intent = router.route_approval(make_request(mode=ExecutionMode.UI))

        self.assertEqual(intent.channel, CHANNEL_UI)
        self.assertFalse(intent.telegram)
        self.assertEqual(intent.outbox_id, "")
        notifier.assert_not_called()
        self.assertEqual(store.list_outbox(), [])

    def test_autonomous_records_intent_without_live_send(self) -> None:
        store = self.new_store()
        notifier = MagicMock()
        router = HumanInteractionRouter(store, telegram_notifier=notifier, telegram_enabled=True)

        intent = router.route_approval(make_request(mode=ExecutionMode.AUTONOMOUS))

        self.assertEqual(intent.channel, CHANNEL_TELEGRAM)
        self.assertTrue(intent.telegram)
        self.assertTrue(intent.outbox_id)
        notifier.assert_not_called()  # transport is Phase 8; no live side effect
        rows = [row for row in store.list_outbox() if row["channel"] == "telegram"]
        self.assertEqual(len(rows), 1)

        router.route_approval(make_request(mode=ExecutionMode.AUTONOMOUS))
        self.assertEqual(len(store.list_outbox()), 1)


# ---------------------------------------------------------------------------
# Graph + worker integration
# ---------------------------------------------------------------------------


class GraphWorkerIntegrationTests(_StoreBase):
    def test_graph_persists_approval_at_gate(self) -> None:
        store = self.new_store()
        service = ApprovalService(store)
        workflow_service = WorkflowService(
            make_nodes(jev="request_approval"),
            store=store,
            approval_service=service,
            use_langgraph=False,
        )
        state = workflow_service.start(
            execution_mode=ExecutionMode.UI,
            target_country=TargetCountry.US,
            initiator=WorkflowInitiator(source=InitiatorSource.UI),
            workflow_id="wf-gate",
            job_id="job-9",
            job_revision_id="rev-1",
        )
        self.assertEqual(state["workflow"].status.value, "WAITING_APPROVAL")
        rows = service.list_approvals(workflow_id="wf-gate")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["job_id"], "job-9")
        self.assertEqual(rows[0]["execution_mode"], "UI")
        self.assertEqual(rows[0]["requested_action"], "review_candidate_match")
        self.assertEqual(state["workflow"].active_approval_id, rows[0]["approval_id"])

    def test_worker_enqueue_approval_resume_is_single_command(self) -> None:
        store = self.new_store()
        service = ApprovalService(store)
        worker = WorkflowWorker(store, WorkflowService(make_nodes(), store=store, approval_service=service, use_langgraph=False))
        decision = HumanDecision(action=ApprovalAction.APPROVE, actor_id="t")

        first = worker.enqueue_approval_resume("wf-1", decision, approval_id="appr-1", request_revision=1)
        second = worker.enqueue_approval_resume("wf-1", decision, approval_id="appr-1", request_revision=1)

        self.assertEqual(first.command_id, second.command_id)
        self.assertEqual(first.command_type, COMMAND_RESUME)
        self.assertEqual(APPROVAL_RESUME_COMMAND, COMMAND_RESUME)
        self.assertEqual(len(store.list_commands()), 1)

    def test_resolution_resume_command_advances_workflow(self) -> None:
        store = self.new_store()
        service = ApprovalService(store)
        workflow_service = WorkflowService(
            make_nodes(jev="request_approval"),
            store=store,
            approval_service=service,
            use_langgraph=False,
        )
        worker = WorkflowWorker(store, workflow_service)

        workflow = WorkflowState(
            workflow_id="wf-e2e",
            execution_mode=ExecutionMode.UI,
            target_country=TargetCountry.US,
            initiator=WorkflowInitiator(source=InitiatorSource.UI),
            job_id="job-e2e",
            job_revision_id="rev-1",
        )
        worker.enqueue_start(workflow)
        start_result = worker.process_one()
        self.assertIsNotNone(start_result)
        self.assertEqual(start_result.status, "WAITING_APPROVAL")

        approval_id = store.load_graph_state("wf-e2e")["workflow"].active_approval_id
        outcome = service.resolve(approval_id, ApprovalAction.APPROVE, actor_id="tester")
        self.assertEqual(outcome.status, OUTCOME_RESOLVED)

        resume_result = worker.process_one()
        self.assertIsNotNone(resume_result)
        self.assertEqual(store.get_command(outcome.resume_command_id).status, "done")
        self.assertEqual(service.get_row(approval_id)["status"], "APPROVED")
        state = store.load_graph_state("wf-e2e")
        self.assertGreaterEqual(len(state["workflow"].resume_versions), 1)
        self.assertIn(STAGE_APPROVAL, state["node_trace"])
        self.assertIn(STAGE_AUTHORIZE, [state["workflow"].current_stage, state.get("approval_target")])


if __name__ == "__main__":
    unittest.main()

"""Telegram control plane (W10, doc 06 §6.0): formatting, resume/submit
approvals, needs-input, operator commands, outbox recovery, end-to-end.
Merged 1:1 from test_phase5_telegram_control.py — every assertion preserved
verbatim; the phase-numbered filename is retired.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agents.answer_resolver import AnswerResolver
from db.workflow_store import WorkflowStore
from notifications import telegram_cards
from notifications.telegram_commands import TelegramBot
from notifications.telegram_ingest import TelegramInbox, TelegramPoller
from notifications import telegram_transport as approval_mod
from test_application_browser_agent import FakeTransport as BrowserFakeTransport, _field
from workflow import application_control, agent_control
from workflow.application_executor import ApplicationExecutionResult
from workflow.application_plan_builder import ApplicationPlanBuilder
from workflow.application_preparation import ApplicationPreparationService
from workflow.application_questions import ApplicationQuestionService
from workflow.approval_service import ApprovalService
from workflow.browser_bridge import BrowserBridge
from workflow.browser_models import BrowserField, OptionItem
from workflow.domain import (
    ApplicationResult,
    ApprovalContext,
    ApprovalRequest,
    ApprovalType,
    CandidateMatch,
    CandidateProfile,
    ExecutionMode,
    InitiatorSource,
    JDAnalysis,
    JDExtractionContent,
    JDExtractionMethod,
    JDExtractionResult,
    JDExtractionSource,
    JDExtractionStatus,
    JDRequirement,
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
from workflow.human_interaction import HumanInteractionRouter
from workflow.worker import COMMAND_PREPARE, COMMAND_START_URL, WorkflowWorker

CHAT_ID = "555"
USER_ID = "999"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeTgTransport:
    def __init__(self, *, fail_send: bool = False) -> None:
        self.fail_send = fail_send
        self.sent: list[dict] = []
        self.answered: list[tuple[str, str]] = []
        self.edited: list[dict] = []
        self.get_calls: list[int | None] = []
        self.updates: list[dict] = []

    def get_updates(self, offset=None, timeout=0):
        self.get_calls.append(offset)
        if offset is None:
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
        self.edited.append({"chat_id": chat_id, "message_id": message_id, "text": text})
        return {"ok": True}


class StubService:
    def start_workflow(self, workflow):
        return {"workflow": workflow, "node_trace": ["LOAD"], "route": "__end__"}

    def resume_workflow(self, state, decision, approval_binding=None):
        return state


class FakeApplicationExecutor:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def execute(self, plan, *, approval_service=None, profile=None, submit=False, approval_id=""):
        self.calls.append({"plan_id": plan.plan_id, "submit": submit, "approval_id": approval_id})
        return ApplicationExecutionResult(
            status="DRY_RUN",
            plan_id=plan.plan_id,
            receipt_id="receipt-p5",
            reason="dry-run completed; no submit performed",
            browser_called=True,
        )

    def application_result(self, result):
        return ApplicationResult(status=result.status, confirmation_ref=result.confirmation_ref, notes=result.reason)


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def make_workflow(store: WorkflowStore, workflow_id: str, *, job_id: str = "job-p5") -> WorkflowState:
    workflow = WorkflowState(
        workflow_id=workflow_id,
        execution_mode=ExecutionMode.AUTONOMOUS,
        target_country=TargetCountry.US,
        destination_country_code="US",
        initiator=WorkflowInitiator(source=InitiatorSource.TELEGRAM_URL, actor_id=USER_ID),
        job_id=job_id,
        job_revision_id=f"{job_id}:1",
        application_case_id=f"case-{workflow_id}",
        candidate_profile_version=3,
    )
    workflow.jd = JDExtractionResult(
        status=JDExtractionStatus.SUCCESS,
        source=JDExtractionSource(original_url="https://jobs.example.com/apply"),
        content=JDExtractionContent(title="Data Engineer", company="Acme", plain_text="Python, SQL, Kafka", location="Berlin"),
        method=JDExtractionMethod.JSON_LD,
    )
    workflow.jd_analysis = JDAnalysis(
        job_revision_id=workflow.job_revision_id,
        requirements=[
            JDRequirement(requirement_id="R1", text="Python", kind=RequirementKind.REQUIRED),
            JDRequirement(requirement_id="R2", text="Kafka", kind=RequirementKind.REQUIRED),
        ],
    )
    workflow.candidate_match = CandidateMatch(
        job_revision_id=workflow.job_revision_id,
        overall=MatchStatus.STRONG,
        entries=[
            RequirementMatch(requirement_id="R1", status=MatchStatus.STRONG),
            RequirementMatch(requirement_id="R2", status=MatchStatus.PARTIAL),
        ],
    )
    workflow.selected_profile_domain = "Data Engineering"
    workflow.resume_versions = [
        ResumeVersion(workflow_id=workflow_id, job_revision_id=workflow.job_revision_id, kind=ResumeKind.TAILORED, digest="sha256:resume-v1")
    ]
    store.ensure_case(workflow)
    store.save_checkpoint(
        workflow.workflow_id,
        workflow.workflow_id,
        {"workflow": workflow, "node_trace": [], "alignment_report": ResumeJDAlignmentReport(job_revision_id=workflow.job_revision_id, aggregate_score=94.0)},
    )
    from test_release_gates import seed_package_material
    seed_package_material(store,workflow)
    return workflow


def make_resume_approval(workflow: WorkflowState, request_revision: int = 1) -> ApprovalRequest:
    return ApprovalRequest(
        approval_id=f"appr_{workflow.workflow_id}_1",
        workflow_id=workflow.workflow_id,
        job_id=workflow.job_id,
        application_case_id=workflow.application_case_id,
        approval_type=ApprovalType.RESUME,
        execution_mode=ExecutionMode.AUTONOMOUS,
        target_country=TargetCountry.US,
        requested_action="approve_tailored_resume",
        context=ApprovalContext(summary="review", artifact_digest=workflow.resume_versions[-1].digest, policy_version="policy/v1"),
        request_revision=request_revision,
    )


def callback_update(update_id: int, data: str, *, chat_id: str = CHAT_ID, user_id: str = USER_ID) -> dict:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cbq-{update_id}",
            "from": {"id": int(user_id)},
            "data": data,
            "message": {"message_id": 42, "chat": {"id": int(chat_id)}},
        },
    }


def message_update(update_id: int, text: str, *, chat_id: str = CHAT_ID, user_id: str = USER_ID, reply_to: int | None = None) -> dict:
    message = {"message_id": 400 + update_id, "chat": {"id": int(chat_id)}, "from": {"id": int(user_id)}, "text": text}
    if reply_to is not None:
        message["reply_to_message"] = {"message_id": reply_to}
    return {"update_id": update_id, "message": message}


def browser_field(fid: str, label: str, control: str = "textbox", *, required: bool = True, options: tuple[str, ...] = ()) -> BrowserField:
    return BrowserField(
        field_id=fid,
        label=label,
        control=control,
        required=required,
        options=[OptionItem(label=o, value=o) for o in options],
    )


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        # Keep durable settings writes out of the repository working tree.
        self._root_patch = patch("src.paths.PROJECT_ROOT", Path(self._tmp.name))
        self._root_patch.start()
        self.addCleanup(self._root_patch.stop)
        notifications = patch.dict('os.environ', {'GCE_TELEGRAM_NOTIFICATIONS_ENABLED': '1'})
        notifications.start()
        self.addCleanup(notifications.stop)
        self.db_path = Path(self._tmp.name) / "state.sqlite"
        self.store = WorkflowStore(self.db_path)
        self.approvals = ApprovalService(self.store)
        # Supported deterministic package material; shared readiness is not mocked.
        base=Path(self._tmp.name)/'telegram-base.txt';base.write_text('Built Python services',encoding='utf8')
        from s5_test_support import render_fixture
        fixtures={'ARTIFACT_ROOT':Path(self._tmp.name)/'artifacts','resolve_base_resume':lambda *args:base,'_base_text':lambda *args:'Built Python services','_original_bullets':lambda *args:['Built Python services'],'_tracked_layout':lambda *args:{},'_build_template_resume_html':lambda *args:'<html>Synthetic Telegram resume</html>','render_pdf':lambda html,path:render_fixture(html,path,b'%PDF-1.4 synthetic Telegram fixture')}
        for name,value in fixtures.items():
            fixture=patch('src.workflow.artifacts.'+name,value);fixture.start();self.addCleanup(fixture.stop)
        self.inbox = TelegramInbox(self.store)
        agent_control.set_paused(False, actor="test")
        self.addCleanup(lambda: agent_control.set_paused(False, actor="test"))

    def make_bot(self, transport, *, worker=None, executor=None, allowed_chat_id=CHAT_ID, allowed_user_ids=(USER_ID,)) -> TelegramBot:
        return TelegramBot(
            transport,
            store=self.store,
            approval_service=self.approvals,
            worker=worker,
            inbox=self.inbox,
            allowed_chat_id=allowed_chat_id,
            allowed_user_ids=allowed_user_ids,
            allowed_workflow_ids=("*",),
            application_executor=executor,
        )


# ---------------------------------------------------------------------------
# Formatting / callback units
# ---------------------------------------------------------------------------


class FormattingTests(unittest.TestCase):
    def test_callback_round_trips(self) -> None:
        token = approval_mod.encode_question_callback("aq_123", 2)
        parsed = approval_mod.parse_callback_data(token)
        self.assertEqual(parsed.kind, "question")
        self.assertEqual(parsed.question_id, "aq_123")
        self.assertEqual(parsed.option_index, 2)
        self.assertFalse(parsed.save)

        saved = approval_mod.parse_callback_data(approval_mod.encode_question_callback("aq_123", 0, save=True))
        self.assertTrue(saved.save)

        save_only = approval_mod.parse_callback_data(approval_mod.encode_question_save_callback("aq_123"))
        self.assertEqual(save_only.kind, "question_save")
        self.assertEqual(save_only.question_id, "aq_123")

        self.assertLessEqual(len(approval_mod.encode_question_callback("aq_" + "x" * 24, 9).encode("utf-8")), 64)

    def test_resume_card_contains_review_facts(self) -> None:
        text = telegram_cards.format_resume_approval(
            {
                "company": "Stripe",
                "role": "Data Engineer",
                "location": "Berlin",
                "match": "STRONG",
                "profile": "Data Engineering",
                "alignment": 94.0,
                "gaps": [{"text": "Kafka", "status": "PARTIAL"}, {"text": "Terraform", "status": "MISSING"}],
                "resume_version": 7,
            }
        )
        for expected in ("Resume package approval", "Stripe", "Data Engineer", "Match: STRONG", "Profile: Data Engineering", "Alignment: 94", "Kafka - PARTIAL", "Terraform - MISSING", "Resume: version 7"):
            self.assertIn(expected, text)

    def test_final_review_card_hides_free_text(self) -> None:
        text = telegram_cards.format_final_review(
            {
                "company": "Stripe",
                "role": "Data Engineer",
                "application_url": "https://jobs.example.com/apply",
                "plan_version": 3,
                "resume": "DE_v7.pdf",
                "plan_digest": "sha256:abcdef0123456789",
                "questions": [
                    {"canonical_key": "future_sponsorship", "value": "Yes", "label": "Sponsorship"},
                    {"canonical_key": "free_text", "value": "secret notes", "label": "Notes"},
                ],
                "unresolved_count": 0,
            }
        )
        self.assertIn("Application submission approval", text)
        self.assertIn("Future sponsorship: Yes", text)
        self.assertNotIn("secret notes", text)
        self.assertIn("Required unanswered questions: 0", text)

    def test_result_wording_dry_run_vs_submitted(self) -> None:
        self.assertIn("Dry run completed", telegram_cards.format_result({"status": "DRY_RUN", "reason": "x"}))
        self.assertIn("submitted successfully", telegram_cards.format_result({"status": "VERIFIED", "confirmation_ref": "ref-1"}))
        self.assertIn("was not submitted", telegram_cards.format_result({"status": "FAILED", "reason": "browser unavailable"}))


# ---------------------------------------------------------------------------
# Resume approval card
# ---------------------------------------------------------------------------


class ResumeApprovalTests(_Base):
    def test_resume_approval_card_and_buttons(self) -> None:
        workflow = make_workflow(self.store, "wf-resume")
        approval = self.approvals.create_request(make_resume_approval(workflow))
        transport = FakeTgTransport()
        bot = self.make_bot(transport)

        bot.send_approval(approval)

        message = transport.sent[-1]
        self.assertIn("Resume package approval", message["text"])
        self.assertIn("Acme", message["text"])
        self.assertIn("Kafka - PARTIAL", message["text"])
        buttons = message["reply_markup"]["inline_keyboard"][0]
        self.assertEqual([b["text"] for b in buttons], ["Approve", "Reject", "Hold"])

    def test_approve_queues_resume_command(self) -> None:
        workflow = make_workflow(self.store, "wf-resume-2")
        approval = self.approvals.create_request(make_resume_approval(workflow))
        transport = FakeTgTransport()
        bot = self.make_bot(transport)

        bot.send_approval(approval)
        callback = callback_update(1, approval_mod.encode_approval_callback(approval.approval_id, "approve"))["callback_query"]
        callback["message"]["message_id"] = transport.sent[-1]["message_id"]
        outcome = bot.handle_callback_query(callback)

        self.assertEqual(outcome.status, "resolved")
        self.assertEqual(self.approvals.get_row(approval.approval_id)["status"], "APPROVED")
        self.assertEqual(len([c for c in self.store.list_commands() if c.command_type == "RESUME_WORKFLOW"]), 1)


# ---------------------------------------------------------------------------
# Needs Input
# ---------------------------------------------------------------------------


class NeedsInputTests(_Base):
    def _pending_question(self, workflow_id: str = "wf-ni", *, options=("H-1B", "Other")) -> str:
        from agents.answer_resolver import QuestionResolution, ResolutionStatus

        field = browser_field("f_type", "What type of sponsorship would you require?", "select", options=options)
        return ApplicationQuestionService(self.store).record_resolution(
            workflow_id=workflow_id,
            plan_id="prep",
            field=field,
            resolution=QuestionResolution(
                status=ResolutionStatus.NEEDS_INPUT,
                question_text="What type of sponsorship would you require?",
                canonical_key="sponsorship_type",
                source="resolver",
                reason="no approved reusable answer exists",
                options=list(options),
            ),
        )

    def test_question_card_and_reply_correlation(self) -> None:
        from agents.answer_resolver import QuestionResolution, ResolutionStatus

        workflow = make_workflow(self.store, "wf-ni")
        question_id = ApplicationQuestionService(self.store).record_resolution(
            workflow_id=workflow.workflow_id,
            plan_id="prep",
            field=browser_field("f_start", "What is your earliest start date?", "textbox"),
            resolution=QuestionResolution(
                status=ResolutionStatus.NEEDS_INPUT,
                question_text="What is your earliest start date?",
                canonical_key="",
                source="resolver",
                reason="no approved reusable answer exists",
            ),
        )
        application_control.enqueue_telegram_outbox(
            self.store, workflow_id=workflow.workflow_id, kind="question", payload={"question_id": question_id}, dedupe_key=f"question:{question_id}"
        )
        transport = FakeTgTransport()
        worker = WorkflowWorker(self.store, StubService())
        bot = self.make_bot(transport, worker=worker)

        delivered = bot.deliver_outbox()
        self.assertEqual(delivered[0]["status"], "sent")
        card = transport.sent[-1]
        self.assertIn("Application input required", card["text"])
        self.assertIn("start date", card["text"].lower())
        self.assertIsNone(card["reply_markup"])
        sent_message_id = card["message_id"]

        # Free-text reply resolved against the exact message/question.
        outcome = bot.handle_update(message_update(10, "Immediately", reply_to=sent_message_id))
        self.assertEqual(outcome.question_id, question_id)
        self.assertEqual(outcome.status, "resolved")
        row = ApplicationQuestionService(self.store).get_question(question_id)
        self.assertEqual(row["status"], "resolved")
        prepares = [c for c in self.store.list_commands() if c.command_type == COMMAND_PREPARE]
        self.assertEqual(len(prepares), 1)

    def test_option_button_and_save_for_future(self) -> None:
        workflow = make_workflow(self.store, "wf-ni-opt")
        question_id = self._pending_question(workflow.workflow_id)
        transport = FakeTgTransport()
        bot = self.make_bot(transport, worker=WorkflowWorker(self.store, StubService()))

        outcome = bot.handle_callback_query(callback_update(2, approval_mod.encode_question_callback(question_id, 0))["callback_query"])
        self.assertEqual(outcome.status, "resolved")
        self.assertTrue(
            any(
                (m.get("reply_markup") or {}).get("inline_keyboard")
                and "Save for future" in m["reply_markup"]["inline_keyboard"][0][0]["text"]
                for m in transport.sent
            )
        )

        save = bot.handle_callback_query(callback_update(3, approval_mod.encode_question_save_callback(question_id))["callback_query"])
        self.assertEqual(save.status, "saved_for_future")
        row = ApplicationQuestionService(self.store).get_question(question_id)
        self.assertEqual(row["status"], "resolved")

    def test_two_concurrent_questions_resolve_independently(self) -> None:
        workflow_a = make_workflow(self.store, "wf-a", job_id="job-a")
        workflow_b = make_workflow(self.store, "wf-b", job_id="job-b")
        qa = self._pending_question(workflow_a.workflow_id, options=("H-1B", "Other"))
        qb = self._pending_question(workflow_b.workflow_id, options=("Yes", "No"))
        for workflow, qid in ((workflow_a, qa), (workflow_b, qb)):
            application_control.enqueue_telegram_outbox(self.store, workflow_id=workflow.workflow_id, kind="question", payload={"question_id": qid}, dedupe_key=f"question:{qid}")

        transport = FakeTgTransport()
        bot = self.make_bot(transport, worker=WorkflowWorker(self.store, StubService()))
        bot.deliver_outbox()

        # Resolve A's card message id from the durable correlation table.
        message_for_a = next(
            msg for msg in self.inbox.list_messages()
            if msg["kind"] == "question" and msg["question_id"] == qa
        )
        bot.handle_update(message_update(20, "H-1B", reply_to=message_for_a["message_id"]))

        service = ApplicationQuestionService(self.store)
        self.assertEqual(service.get_question(qa)["status"], "resolved")
        self.assertEqual(service.get_question(qb)["status"], "needs_input")

    def test_unauthorized_reply_and_callback_are_blocked(self) -> None:
        workflow = make_workflow(self.store, "wf-ni-auth")
        question_id = self._pending_question(workflow.workflow_id)
        transport = FakeTgTransport()
        bot = self.make_bot(transport, allowed_user_ids={"111"})

        outcome = bot.handle_callback_query(callback_update(4, approval_mod.encode_question_callback(question_id, 0), user_id="999")["callback_query"])
        self.assertEqual(outcome.status, "unauthorized")
        self.assertEqual(ApplicationQuestionService(self.store).get_question(question_id)["status"], "needs_input")


# ---------------------------------------------------------------------------
# Final submit approval and execution
# ---------------------------------------------------------------------------


class SubmitApprovalTests(_Base):
    def _workflow_with_plan(self, workflow_id: str = "wf-sub") -> tuple[WorkflowState, str, dict]:
        from agents.answer_resolver import QuestionResolution, ResolutionStatus

        workflow = make_workflow(self.store, workflow_id)
        service = ApplicationQuestionService(self.store)
        for index, (label, key, value) in enumerate(
            [("First name", "first_name", "Alex"), ("Email", "email", "alex@example.com"), ("Sponsorship", "future_sponsorship", "Yes")]
        ):
            service.record_resolution(
                workflow_id=workflow.workflow_id,
                plan_id="prep",
                field=browser_field(f"f{index}", label),
                resolution=QuestionResolution(status=ResolutionStatus.RESOLVED, question_text=label, canonical_key=key, answer=value, source="profile", confidence=1.0),
            )
        resume_path = Path(self._tmp.name) / "resume.pdf"
        resume_path.write_bytes(b"%PDF-1.4\nphase5\n")
        from s5_test_support import bind_legacy_fixture,observed_plan
        artifact_id=bind_legacy_fixture(self.store,workflow,resume_path)
        plan=observed_plan(self.store,ApplicationPlanBuilder(self.store).build(workflow, apply_url="https://jobs.example.com/apply", resume_artifact_id=artifact_id))
        return workflow, plan.plan_id, {"artifact_id": artifact_id}

    def test_final_review_delivery_creates_submit_approval_and_executes(self) -> None:
        workflow, plan_id, _ = self._workflow_with_plan()
        application_control.enqueue_telegram_outbox(self.store, workflow_id=workflow.workflow_id, kind="final_review", payload={"plan_id": plan_id}, dedupe_key=f"final_review:{plan_id}")
        transport = FakeTgTransport()
        executor = FakeApplicationExecutor()
        bot = self.make_bot(transport, executor=executor)

        delivered = bot.deliver_outbox()
        self.assertEqual(delivered[0]["status"], "sent")
        self.assertIn("Application submission approval", transport.sent[-1]["text"])

        row = next(r for r in self.approvals.list_approvals(workflow_id=workflow.workflow_id) if r["approval_type"] == "APPLICATION_SUBMIT")
        approval = self.approvals.get(row["approval_id"])
        callback = callback_update(5, approval_mod.encode_approval_callback(approval.approval_id, "approve"))["callback_query"]
        callback["message"]["message_id"] = transport.sent[-1]["message_id"]
        outcome = bot.handle_callback_query(callback)

        self.assertEqual(outcome.status, "resolved")
        self.assertEqual(outcome.execution_status, "DRY_RUN")
        self.assertEqual(len(executor.calls), 1)
        self.assertTrue(any("Dry run completed" in m["text"] for m in transport.sent))
        review = application_control.final_review(self.store, self.approvals, workflow.workflow_id)
        self.assertEqual(review["unresolved_count"], 0)

    def test_duplicate_submit_callback_executes_once(self) -> None:
        workflow, plan_id, _ = self._workflow_with_plan("wf-dup")
        application_control.enqueue_telegram_outbox(self.store, workflow_id=workflow.workflow_id, kind="final_review", payload={"plan_id": plan_id}, dedupe_key=f"final_review:{plan_id}")
        transport = FakeTgTransport()
        executor = FakeApplicationExecutor()
        bot = self.make_bot(transport, executor=executor)
        bot.deliver_outbox()
        row = next(r for r in self.approvals.list_approvals(workflow_id=workflow.workflow_id) if r["approval_type"] == "APPLICATION_SUBMIT")
        token = approval_mod.encode_approval_callback(row["approval_id"], "approve")

        callback = callback_update(6, token)["callback_query"]
        callback["message"]["message_id"] = transport.sent[-1]["message_id"]
        first = bot.handle_callback_query(callback)
        second = bot.handle_callback_query(callback)

        self.assertEqual(first.status, "resolved")
        self.assertEqual(second.status, "terminal")
        self.assertEqual(len(executor.calls), 1)
        # Exactly one durable execution grant (idempotent duplicate callback).
        self.assertEqual(len(self.approvals.active_grants(workflow.workflow_id)), 1)

    def test_stale_plan_is_not_submitted(self) -> None:
        workflow, plan_v1, _ = self._workflow_with_plan("wf-stale")
        status, payload = application_control.request_submit_approval(self.store, self.approvals, plan_v1)
        self.assertEqual(status, 200)
        approval_id = payload["approval"]["approval_id"]

        transport = FakeTgTransport()
        executor = FakeApplicationExecutor()
        bot = self.make_bot(transport, executor=executor)
        bot.send_approval(self.approvals.get(approval_id))
        callback = callback_update(8, approval_mod.encode_approval_callback(approval_id, "approve"))["callback_query"]
        callback["message"]["message_id"] = transport.sent[-1]["message_id"]

        # A material answer change creates plan v2; the v1 approval is now stale.
        from agents.answer_resolver import QuestionResolution, ResolutionStatus

        ApplicationQuestionService(self.store).record_resolution(
            workflow_id=workflow.workflow_id,
            plan_id="prep",
            field=browser_field("f_new", "Are you willing to relocate?"),
            resolution=QuestionResolution(status=ResolutionStatus.RESOLVED, question_text="Are you willing to relocate?", canonical_key="relocation", answer="Yes", source="user_response", confidence=1.0),
        )
        artifacts = [r for r in self.store.list_artifacts(workflow_id=workflow.workflow_id) if r["kind"] == "resume_pdf"]
        plan_v2 = ApplicationPlanBuilder(self.store).build(workflow, apply_url="https://jobs.example.com/apply", resume_artifact_id=artifacts[-1]["artifact_id"])
        self.assertNotEqual(plan_v1, plan_v2.plan_id)

        outcome = bot.handle_callback_query(callback)

        self.assertEqual(outcome.execution_status, "STALE")
        self.assertEqual(executor.calls, [])
        self.assertTrue(any("changed since this approval" in m["text"].lower() for m in transport.sent))


# ---------------------------------------------------------------------------
# Operator commands / pause
# ---------------------------------------------------------------------------


class OperatorCommandTests(_Base):
    def test_status_pending_failures(self) -> None:
        workflow = make_workflow(self.store, "wf-ops")
        self.approvals.create_request(make_resume_approval(workflow))
        transport = FakeTgTransport()
        bot = self.make_bot(transport)

        self.assertEqual(bot.handle_update(message_update(30, "/status")).status, "status")
        self.assertIn("Agent status", transport.sent[-1]["text"])
        self.assertEqual(bot.handle_update(message_update(31, "/pending")).status, "pending")
        self.assertIn("Pending actions", transport.sent[-1]["text"])
        self.assertEqual(bot.handle_update(message_update(32, "/failures")).status, "failures")
        self.assertIn("requiring attention", transport.sent[-1]["text"].lower())

    def test_pause_resume_shared_backend_state(self) -> None:
        transport = FakeTgTransport()
        bot = self.make_bot(transport)
        self.assertFalse(agent_control.is_paused())
        bot.handle_update(message_update(33, "/pause"))
        self.assertTrue(agent_control.is_paused())
        bot.handle_update(message_update(34, "/resume"))
        self.assertFalse(agent_control.is_paused())

    def test_paused_worker_claims_nothing(self) -> None:
        workflow = make_workflow(self.store, "wf-pause")
        self.store.enqueue_command("START_WORKFLOW", workflow_id=workflow.workflow_id, payload={}, dedupe_key="start:pause")
        agent_control.set_paused(True, actor="test")
        worker = WorkflowWorker(self.store, StubService(), agent_control=agent_control)
        self.assertIsNone(worker.process_one())

    def test_unauthorized_status_is_ignored(self) -> None:
        transport = FakeTgTransport()
        bot = self.make_bot(transport, allowed_user_ids={"111"})
        outcome = bot.handle_update(message_update(35, "/status", user_id="999"))
        self.assertEqual(outcome.status, "unauthorized")
        self.assertEqual(transport.sent, [])


# ---------------------------------------------------------------------------
# Outbox delivery / recovery
# ---------------------------------------------------------------------------


class OutboxRecoveryTests(_Base):
    def test_question_delivery_retries_after_downtime(self) -> None:
        from agents.answer_resolver import QuestionResolution, ResolutionStatus

        workflow = make_workflow(self.store, "wf-retry")
        question_id = ApplicationQuestionService(self.store).record_resolution(
            workflow_id=workflow.workflow_id,
            plan_id="prep",
            field=browser_field("fq", "Why do you want this role?", "textarea"),
            resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT, question_text="Why do you want this role?", canonical_key="", source="resolver", reason="no mapping"),
        )
        application_control.enqueue_telegram_outbox(self.store, workflow_id=workflow.workflow_id, kind="question", payload={"question_id": question_id}, dedupe_key=f"question:{question_id}")

        failing = FakeTgTransport(fail_send=True)
        first = self.make_bot(failing).deliver_outbox()
        self.assertEqual(first[0]["status"], "retry")
        row = self.store.list_outbox(status="pending")[0]
        self.assertEqual(int(row["attempts"]), 1)

        working = FakeTgTransport()
        second = self.make_bot(working).deliver_outbox()
        self.assertEqual(second[0]["status"], "sent")
        self.assertEqual(len(working.sent), 1)
        self.assertEqual(self.store.list_outbox(status="sent").__len__(), 1)

    def test_poller_restart_resumes_cursor_and_callbacks(self) -> None:
        workflow = make_workflow(self.store, "wf-poll")
        approval = self.approvals.create_request(make_resume_approval(workflow))
        transport = FakeTgTransport()
        bot = self.make_bot(transport)
        bot.send_approval(approval)
        update = callback_update(100, approval_mod.encode_approval_callback(approval.approval_id, "approve"))
        update["callback_query"]["message"]["message_id"] = transport.sent[-1]["message_id"]
        transport.updates = [update]

        first = TelegramPoller(transport, self.inbox, bot, owner="p1").poll_once()
        self.assertEqual(first.handled, 1)
        self.assertEqual(self.approvals.get_row(approval.approval_id)["status"], "APPROVED")

        # Restart: a fresh poller/inbox over the same DB resumes the cursor.
        restart_store = WorkflowStore(self.db_path)
        restart_inbox = TelegramInbox(restart_store)
        restart_transport = FakeTgTransport()
        restart_bot = TelegramBot(
            restart_transport,
            store=restart_store,
            approval_service=ApprovalService(restart_store),
            inbox=restart_inbox,
            allowed_chat_id=CHAT_ID,
            allowed_user_ids=(USER_ID,),
            allowed_workflow_ids=("*",),
        )
        result = TelegramPoller(restart_transport, restart_inbox, restart_bot, owner="p2").poll_once()
        self.assertEqual(result.received, 0)
        self.assertEqual(restart_transport.get_calls, [101])


# ---------------------------------------------------------------------------
# End-to-end control-plane lifecycle (fakes for browser/PDF)
# ---------------------------------------------------------------------------


class EndToEndTests(_Base):
    def test_full_control_plane_lifecycle(self) -> None:
        pages = [
            {"fp": "p1", "headings": ["Application"], "buttons": ["Continue"],
             "fields": [
                 _field("f_first", "First name", "textbox", required=True),
                 _field("f_last", "Last name", "textbox", required=True),
                 _field("f_email", "Email", "textbox", required=True),
                 _field("f_sp", "Will you now or in the future require sponsorship?", "radio", required=True,
                        options=[{"value": "Yes", "label": "Yes"}, {"value": "No", "label": "No"}]),
             ],
             "reveal": ("f_sp", 1)},
            {"fp": "p2", "headings": ["Application"], "buttons": ["Continue"],
             "fields": [
                 _field("f_type", "What type of sponsorship will you require?", "select", required=True,
                        options=[{"value": "H-1B", "label": "H-1B"}, {"value": "Other", "label": "Other"}]),
                 _field("f_resume", "Resume", "file_upload", required=True),
             ]},
            {"fp": "p3", "headings": ["Review"], "buttons": ["Submit application"], "fields": []},
        ]
        browser = BrowserFakeTransport(pages)
        profile = CandidateProfile(
            profile_id="prof-p5",
            full_name="Alex Doe",
            emails=["alex@example.com"],
            approved_application_answers={"future_sponsorship": "Yes"},
        )
        resume_path = Path(self._tmp.name) / "resume.pdf"
        resume_path.write_bytes(b"%PDF-1.4\nphase5-e2e\n")

        workflow = make_workflow(self.store, "wf-e2e")
        self.store.record_artifact(workflow.workflow_id, "resume_pdf", digest="sha256:resume-v1", ref=str(resume_path))

        # 1-6. /url intake queues a durable START_URL_WORKFLOW command that the
        # worker drains (intake happens in the worker, never in the handler).
        transport = FakeTgTransport()
        worker = WorkflowWorker(self.store, StubService(), worker_id="w-e2e")
        bot = self.make_bot(transport, worker=worker)
        self.inbox.set_preference(CHAT_ID, USER_ID, "US")
        intake = bot.handle_update(message_update(201, "/url https://jobs.example.com/role/1"))
        self.assertEqual(intake.status, "url_queued")
        self.assertTrue(any(c.command_type == COMMAND_START_URL for c in self.store.list_commands()))
        worker.process_one()
        self.assertGreaterEqual(len(self.store.list_jobs()), 1)

        # 4-10. Resume approval card delivered, then approved -> resume command queued.
        approval = self.approvals.create_request(make_resume_approval(workflow))
        router = HumanInteractionRouter(self.store, telegram_enabled=True)
        self.assertTrue(router.route_approval(approval).outbox_id)
        bot.deliver_outbox()
        resume_card = next(m for m in transport.sent if "Resume package approval" in m["text"])
        self.assertIn("Acme", resume_card["text"])
        callback = callback_update(200, approval_mod.encode_approval_callback(approval.approval_id, "approve"))["callback_query"]
        callback["message"]["message_id"] = resume_card["message_id"]
        bot.handle_callback_query(callback)
        self.assertTrue(any(c.command_type == "RESUME_WORKFLOW" for c in self.store.list_commands()))

        # Exercise real artifact promotion before using its normal upload provider.
        from src.workflow.artifacts import generate_resume_pdf
        self.assertTrue(generate_resume_pdf(self.store,workflow.workflow_id)['reused_approved_bytes'])
        profile=profile.model_copy(update={'profile_id':workflow.selected_profile_id,'profile_version':workflow.candidate_profile_version})
        # 11-20. Browser prep reaches NEEDS_INPUT; the question card is delivered.
        prep = ApplicationPreparationService(
            self.store,
            self.approvals,
            bridge_factory=lambda wf: BrowserBridge(transport=browser),
            profile_provider=lambda wf: profile,
        )
        worker.application_preparation = prep
        # This fake-transport journey isolates channel/answer/submission gates.
        # Its non-routable target is not a production destination-trust exception.
        prep._resolve_destination = lambda workflow, override='': prep._apply_url(workflow, override)
        self.assertEqual(prep.prepare(workflow.workflow_id).status, "NEEDS_INPUT")
        bot.deliver_outbox()
        question_card = next(m for m in transport.sent if "Application input required" in m["text"])
        question_id = self.inbox.find_question_by_message(CHAT_ID, question_card["message_id"])
        self.assertTrue(question_id)

        # 21-23. Human answers via Telegram; a durable PREPARE command is queued.
        bot.handle_update(message_update(210, "H-1B", reply_to=question_card["message_id"]))
        prepare_commands = [c for c in self.store.list_commands() if c.command_type == COMMAND_PREPARE]
        self.assertEqual(len(prepare_commands), 1)
        worker.process_all()  # drains the pending RESUME command, then the PREPARE
        self.assertEqual(ApplicationQuestionService(self.store).get_question(question_id)["status"], "resolved")

        # 24-27. Preparation completes -> ApplicationPlan + final submit approval.
        plan = ApplicationPlanBuilder(self.store).latest_plan(workflow.workflow_id)
        self.assertIsNotNone(plan)
        self.assertFalse(plan.unresolved_questions)
        bot.deliver_outbox()
        final_card = next(m for m in transport.sent if "Application submission approval" in m["text"])
        submit_row = next(r for r in self.approvals.list_approvals(workflow_id=workflow.workflow_id) if r["approval_type"] == "APPLICATION_SUBMIT")
        self.assertEqual(int(submit_row["request_revision"]), plan.plan_version)

        # 28-33. Approve & Submit -> authorized dry-run through the executor.
        executor = FakeApplicationExecutor()
        bot.application_executor = executor
        callback = callback_update(220, approval_mod.encode_approval_callback(submit_row["approval_id"], "approve"))["callback_query"]
        callback["message"]["message_id"] = final_card["message_id"]
        outcome = bot.handle_callback_query(callback)
        self.assertEqual(outcome.execution_status, "DRY_RUN")
        self.assertEqual(len(executor.calls), 1)
        self.assertTrue(any("Dry run completed" in m["text"] for m in transport.sent))

        # 34. Completion notification delivered from the outbox.
        bot.deliver_outbox()
        self.assertTrue(any("Dry run completed" in m["text"] for m in transport.sent))

        # 35-36. Restart: durable state (approval, plan, question) survives.
        reopened = WorkflowStore(self.db_path)
        self.assertEqual(ApprovalService(reopened).get_row(submit_row["approval_id"])["status"], "APPROVED")
        self.assertIsNotNone(ApplicationPlanBuilder(reopened).latest_plan(workflow.workflow_id))
        self.assertEqual(ApplicationQuestionService(reopened).get_question(question_id)["status"], "resolved")


if __name__ == "__main__":
    unittest.main()

"""Release gates (W10, doc 06 §6.0): migration chain, web/telegram end-to-end,
restart matrix, duplicate & stale-plan matrices, failure injection, persistence
audit, config/live safety, health, UI release, pause/dry-run/live, performance
cleanup, security. Merged 1:1 from test_phase6_release.py — every assertion
preserved verbatim; the phase-numbered filename is retired.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from agents.answer_resolver import QuestionResolution, ResolutionStatus
from db.workflow_store import WorkflowStore
from notifications import telegram_cards
from notifications.telegram_commands import TelegramBot
from notifications.telegram_ingest import TelegramInbox, TelegramPoller
from notifications import telegram_transport as approval_mod
from test_application_browser_agent import FakeTransport as BrowserFakeTransport, _field
from workflow import agent_control, application_control
from workflow.application_executor import ApplicationExecutionResult, ApplicationExecutor
from workflow.application_plan_builder import ApplicationPlanBuilder
from workflow.application_preparation import ApplicationPreparationService
from workflow.application_questions import ApplicationQuestionService
from workflow.approval_service import ApprovalService
from workflow.browser_bridge import BrowserBridge, BrowserToolError, StdioTransport
from workflow.browser_models import BrowserField, OptionItem
from workflow.domain import (
    ApprovalContext,
    ApprovalRequest,
    ApprovalType,
    CandidateMatch,
    CandidateProfile,
    ClaimReport,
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
from workflow.graph import WorkflowNodes
from workflow.human_interaction import HumanInteractionRouter
from workflow.service import WorkflowService
from workflow.worker import (
    COMMAND_APPLY,
    COMMAND_PREPARE,
    COMMAND_RESUME,
    COMMAND_START,
    COMMAND_START_URL,
    STEP_APPLICATION_SUBMIT,
    WorkflowWorker,
    _run_worker_iteration,
)

CHAT_ID = "555"
USER_ID = "999"


# ---------------------------------------------------------------------------
# Fakes / builders
# ---------------------------------------------------------------------------


class FakeTgTransport:
    def __init__(self, *, fail_send: bool = False, updates: list[dict] | None = None, ignore_offset: bool = False) -> None:
        self.fail_send = fail_send
        self.updates = list(updates or [])
        self.ignore_offset = ignore_offset
        self.sent: list[dict] = []
        self.answered: list[tuple[str, str]] = []
        self.edited: list[dict] = []

    def get_updates(self, offset=None, timeout=0):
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
        self.edited.append({"chat_id": chat_id, "message_id": message_id, "text": text})
        return {"ok": True}


class StubService:
    def __init__(self) -> None:
        self.started: list = []
        self.resumed: list = []

    def start_workflow(self, workflow):
        self.started.append(workflow)
        return {"workflow": workflow, "node_trace": ["LOAD"], "route": "__end__"}

    def resume_workflow(self, state, decision):
        self.resumed.append((state, decision))
        return state


class FakeRunner:
    """Injectable browser runner: scripted raw results, call counting."""

    def __init__(self, results: list[dict] | None = None, *, fail_first: bool = False) -> None:
        self.results = list(results or [{"status": "submitted", "confirmation_ref": "MOCK-1", "effects": ["read", "fill", "upload", "submit"]}])
        self.calls = 0
        self.fail_first = fail_first
        self.failed_once = False

    def run(self, plan: dict, *, submit: bool) -> dict:
        self.calls += 1
        if self.fail_first and not self.failed_once:
            self.failed_once = True
            raise RuntimeError("transport died mid-submit")
        if len(self.results) > 1:
            return self.results.pop(0)
        return self.results[0]


class FakeAppExecutor:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def execute(self, plan, *, approval_service=None, submit=False, approval_id=""):
        self.calls.append({"plan_id": plan.plan_id, "submit": submit, "approval_id": approval_id})
        return ApplicationExecutionResult(
            status="DRY_RUN", plan_id=plan.plan_id, receipt_id="rcpt-1",
            reason="dry-run completed; no submit performed", browser_called=True,
        )

    def application_result(self, result):
        from workflow.domain import ApplicationResult

        return ApplicationResult(status=result.status, confirmation_ref=result.confirmation_ref, notes=result.reason)



def seed_package_material(store,workflow):
    from src.agents.resume_tailoring import ResumeDraft,DraftSection,DraftBullet,draft_digest
    from src.workflow.domain import utc_now
    draft=ResumeDraft(draft_id='release-'+workflow.workflow_id,workflow_id=workflow.workflow_id,job_revision_id=workflow.job_revision_id,profile_version=workflow.candidate_profile_version,sections=[DraftSection(name='Experience',bullets=[DraftBullet(text='Built Python services')])])
    draft=draft.model_copy(update={'digest':draft_digest(draft.sections,draft.claims,country=draft.country,template_version=draft.template_version)})
    workflow.selected_profile_id='release-profile-'+workflow.workflow_id
    workflow.resume_versions=[ResumeVersion(version_id='release-version-'+workflow.workflow_id,workflow_id=workflow.workflow_id,job_revision_id=workflow.job_revision_id,kind=ResumeKind.TAILORED,digest=draft.digest)]
    with store.transaction() as conn:
        conn.execute('INSERT OR REPLACE INTO resume_drafts (draft_id,workflow_id,job_revision_id,digest,payload_json,created_at) VALUES (?,?,?,?,?,?)',(draft.draft_id,workflow.workflow_id,workflow.job_revision_id,draft.digest,draft.model_dump_json(),utc_now()))
    store.save_checkpoint(workflow.workflow_id,workflow.workflow_id,{**(store.load_graph_state(workflow.workflow_id) or {}),'workflow':workflow})


def make_workflow(store: WorkflowStore, workflow_id: str, *, job_id: str = "job-p6") -> WorkflowState:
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
        content=JDExtractionContent(title="Data Engineer", company="Acme", plain_text="Python, SQL", location="Berlin"),
        method=JDExtractionMethod.JSON_LD,
    )
    workflow.jd_analysis = JDAnalysis(
        job_revision_id=workflow.job_revision_id,
        requirements=[JDRequirement(requirement_id="R1", text="Python", kind=RequirementKind.REQUIRED)],
    )
    workflow.candidate_match = CandidateMatch(
        job_revision_id=workflow.job_revision_id,
        overall=MatchStatus.STRONG,
        entries=[RequirementMatch(requirement_id="R1", status=MatchStatus.STRONG)],
    )
    workflow.selected_profile_domain = "Data Engineering"
    workflow.resume_versions = [
        ResumeVersion(workflow_id=workflow_id, job_revision_id=workflow.job_revision_id, kind=ResumeKind.TAILORED, digest="sha256:resume-v1")
    ]
    store.ensure_case(workflow)
    store.save_checkpoint(
        workflow.workflow_id, workflow.workflow_id,
        {"workflow": workflow, "node_trace": [],
         "claim_report": ClaimReport(resume_version_id="res-1"),
         "alignment_report": ResumeJDAlignmentReport(job_revision_id=workflow.job_revision_id, aggregate_score=90.0)},
        command_id="seed",
    )
    seed_package_material(store,workflow)
    return workflow


def make_approval(workflow: WorkflowState, *, approval_type: ApprovalType = ApprovalType.RESUME, digest: str | None = None, action: str = "approve_tailored_resume", revision: int = 1) -> ApprovalRequest:
    return ApprovalRequest(
        approval_id=f"appr_{workflow.workflow_id}_{approval_type.value}_{revision}",
        workflow_id=workflow.workflow_id,
        job_id=workflow.job_id,
        application_case_id=workflow.application_case_id,
        approval_type=approval_type,
        execution_mode=ExecutionMode.AUTONOMOUS,
        target_country=TargetCountry.US,
        requested_action=action,
        context=ApprovalContext(summary="review", artifact_digest=digest if digest is not None else workflow.resume_versions[-1].digest, policy_version="policy/v1"),
        request_revision=revision,
    )


def browser_field(fid: str, label: str, control: str = "textbox", *, required: bool = True, options: tuple[str, ...] = ()) -> BrowserField:
    return BrowserField(field_id=fid, label=label, control=control, required=required,
                        options=[OptionItem(label=o, value=o) for o in options])


def seed_needs_input(store: WorkflowStore, workflow_id: str, *, options: tuple[str, ...] = ("H-1B", "Other")) -> str:
    return ApplicationQuestionService(store).record_resolution(
        workflow_id=workflow_id, plan_id="prep",
        field=browser_field("f_type", "What type of sponsorship will you require?", "select", options=options),
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT, question_text="What type of sponsorship will you require?",
                                      canonical_key="sponsorship_type", source="resolver",
                                      reason="no approved reusable answer exists", options=list(options)),
    )


def seed_plan(store: WorkflowStore, workflow: WorkflowState, tmpdir: str) -> object:
    service = ApplicationQuestionService(store)
    for index, (label, key, value) in enumerate(
        [("First name", "first_name", "Alex"), ("Email", "email", "alex@example.com"), ("Sponsorship", "future_sponsorship", "Yes")]
    ):
        service.record_resolution(
            workflow_id=workflow.workflow_id, plan_id="prep", field=browser_field(f"f{index}", label),
            resolution=QuestionResolution(status=ResolutionStatus.RESOLVED, question_text=label, canonical_key=key,
                                          answer=value, source="profile", confidence=1.0),
        )
    resume_path = Path(tmpdir) / "resume.pdf"
    resume_path.write_bytes(b"%PDF-1.4\nphase6\n")
    from s5_test_support import bind_legacy_fixture,observed_plan
    artifact_id=bind_legacy_fixture(store,workflow,resume_path)
    return observed_plan(store,ApplicationPlanBuilder(store).build(workflow, apply_url="https://jobs.example.com/apply", resume_artifact_id=artifact_id))


def approve_submit(store: WorkflowStore, approvals: ApprovalService, plan) -> str:
    status, payload = application_control.request_submit_approval(store, approvals, plan.plan_id)
    assert status == 200, payload
    approval_id = payload["approval"]["approval_id"]
    outcome = approvals.resolve(approval_id, "APPROVE", actor_id="test", source="test",
                                request_revision=payload["approval"]["request_revision"])
    assert outcome.status == "resolved", outcome
    return approval_id


def callback_update(update_id: int, data: str, *, chat_id: str = CHAT_ID, user_id: str = USER_ID) -> dict:
    return {"update_id": update_id, "callback_query": {"id": f"cbq-{update_id}", "from": {"id": int(user_id)},
            "data": data, "message": {"message_id": 42, "chat": {"id": int(chat_id)}}}}


def message_update(update_id: int, text: str, *, chat_id: str = CHAT_ID, user_id: str = USER_ID, reply_to: int | None = None) -> dict:
    message = {"message_id": 400 + update_id, "chat": {"id": int(chat_id)}, "from": {"id": int(user_id)}, "text": text}
    if reply_to is not None:
        message["reply_to_message"] = {"message_id": reply_to}
    return {"update_id": update_id, "message": message}


def fake_nodes(*, fail_at: str = "", block_claims: bool = False):
    def extract(state):
        if fail_at == "extract":
            raise RuntimeError("extractor down")
        workflow = state["workflow"].model_copy(deep=True)
        if workflow.jd is None:
            workflow.jd = make_extraction()
        return {"workflow": workflow}

    def analyze(state):
        if fail_at == "analyze":
            raise RuntimeError("llm down")
        workflow = state["workflow"].model_copy(deep=True)
        if workflow.jd_analysis is None:
            workflow.jd_analysis = JDAnalysis(job_revision_id="rev1", requirements=[
                JDRequirement(requirement_id="R1", text="Python", kind=RequirementKind.REQUIRED)])
        return {"workflow": workflow}

    def match(state):
        workflow = state["workflow"].model_copy(deep=True)
        if workflow.candidate_match is None:
            workflow.candidate_match = CandidateMatch(job_revision_id="rev1", overall=MatchStatus.STRONG,
                                                     entries=[RequirementMatch(requirement_id="R1", status=MatchStatus.STRONG)])
        return {"workflow": workflow}

    def jev(state):
        from workflow.domain import JevDecisionKind, JevDecisionRecord

        workflow = state["workflow"].model_copy(deep=True)
        workflow.jev_decision = JevDecisionRecord(decision=JevDecisionKind.REQUEST_APPROVAL)
        return {"workflow": workflow}

    def tailor(state):
        if fail_at == "tailor":
            raise RuntimeError("tailor down")
        workflow = state["workflow"].model_copy(deep=True)
        workflow.resume_versions = [*workflow.resume_versions,
                                    ResumeVersion(workflow_id=workflow.workflow_id, job_revision_id="rev1",
                                                  kind=ResumeKind.TAILORED, digest="sha256:t1")]
        return {"workflow": workflow}

    def claims(state):
        if block_claims:
            return {"claim_report": ClaimReport(resume_version_id="res-1", unsupported_count=1, ambiguous_count=0)}
        return {"claim_report": ClaimReport(resume_version_id="res-1")}

    nodes = {"extract_jd": extract, "analyze_jd": analyze, "match_candidate": match, "jev_decision": jev,
             "tailor_resume": tailor, "validate_claims": claims}
    if fail_at == "align":
        def align(state):
            raise RuntimeError("align down")
        nodes["evaluate_alignment"] = align
    return WorkflowNodes(**nodes)


def make_extraction():
    return JDExtractionResult(
        status=JDExtractionStatus.SUCCESS,
        source=JDExtractionSource(original_url="https://example.com/job"),
        content=JDExtractionContent(title="Data Engineer", company="Acme", plain_text="Python and SQL."),
        method=JDExtractionMethod.JSON_LD,
    )


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self._root_patch = patch("src.paths.PROJECT_ROOT", Path(self._tmp.name))
        self._root_patch.start()
        self.addCleanup(self._root_patch.stop)
        notifications = patch.dict('os.environ', {'GCE_TELEGRAM_NOTIFICATIONS_ENABLED': '1'})
        notifications.start()
        self.addCleanup(notifications.stop)
        self.db_path = Path(self._tmp.name) / "state.sqlite"
        self.store = WorkflowStore(self.db_path)
        self.approvals = ApprovalService(self.store)
        # Deterministic artifact preconditions; real renderer/browser coverage is
        # maintained separately in test_s5_ui. No readiness assertion is mocked.
        from s5_test_support import render_fixture
        base=Path(self._tmp.name)/'release-base.txt';base.write_text('Built Python services',encoding='utf8')
        fixtures={
            'ARTIFACT_ROOT':Path(self._tmp.name)/'artifacts',
            'resolve_base_resume':lambda *args:base,
            '_base_text':lambda *args:'Built Python services',
            '_original_bullets':lambda *args:['Built Python services'],
            '_tracked_layout':lambda *args:{},
            '_build_template_resume_html':lambda *args:'<html>Supported synthetic release material</html>',
            'render_pdf':lambda html,path:render_fixture(html,path,b'%PDF-1.4 synthetic release material'),
        }
        for name,value in fixtures.items():
            artifact_patch=patch('src.workflow.artifacts.'+name,value);artifact_patch.start();self.addCleanup(artifact_patch.stop)
        self.inbox = TelegramInbox(self.store)
        agent_control.set_paused(False, actor="test")
        self.addCleanup(lambda: agent_control.set_paused(False, actor="test"))

    def make_bot(self, transport, *, worker=None, executor=None) -> TelegramBot:
        return TelegramBot(transport, store=self.store, approval_service=self.approvals, worker=worker,
                           inbox=self.inbox, allowed_chat_id=CHAT_ID, allowed_user_ids=(USER_ID,),
                           allowed_workflow_ids=("*",), application_executor=executor)

    def make_ui(self, executor=None):
        import workflow.ui_server as ui
        from workflow.human_interaction import HumanInteractionRouter

        def service_factory(job):
            return WorkflowService(fake_nodes(), store=self.store, approval_service=self.approvals, use_langgraph=False)

        def job_lookup(job_id):
            return {"id": job_id, "company": "Acme", "title": "Data Engineer", "url": "https://example.com/job"} if job_id else None

        ctx = ui.build_ui_workflow_context(store=self.store, approval_service=self.approvals,
                                           router=HumanInteractionRouter(self.store, telegram_enabled=False),
                                           service_factory=service_factory, job_lookup=job_lookup,
                                           application_executor=executor)
        ui.set_ui_workflow_context(ctx)
        self.addCleanup(lambda: ui.set_ui_workflow_context(None))
        return ui


# ---------------------------------------------------------------------------
# 9. Database migration chain
# ---------------------------------------------------------------------------


class MigrationChainTests(unittest.TestCase):
    def test_fresh_db_applies_001_to_011_idempotently(self) -> None:
        from db.migrate import discover_migrations, run_migrations

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db_path = Path(tmp) / "fresh.sqlite"
            first = run_migrations(db_path)
            self.assertEqual(first.schema_version, 31)
            self.assertEqual(list(first.applied), list(range(1, 32)))
            self.assertEqual([m.name for m in discover_migrations()][:1], ["001_workflow.sql"])
            store = WorkflowStore(db_path)
            self.assertEqual(store.schema_version(), 31)
            self.assertEqual(store.applied_migrations(), list(range(1, 32)))
            tables = store.table_names()
            for table in ("workflow_commands", "approvals", "execution_grants", "telegram_inbox",
                          "telegram_messages", "application_questions", "application_plans",
                          "application_submissions", "application_receipts", "outbox", "events"):
                self.assertIn(table, tables)
            with store.transaction() as conn:
                cols = {row["name"] for row in conn.execute("PRAGMA table_info(telegram_messages)").fetchall()}
            self.assertTrue({"question_id", "kind", "payload_json"} <= cols)
            second = run_migrations(db_path)
            self.assertEqual(second.applied, ())
            reopened = WorkflowStore(db_path)
            self.assertEqual(reopened.schema_version(), 31)


# ---------------------------------------------------------------------------
# 2. Full Web E2E with durable checks
# ---------------------------------------------------------------------------


class WebEndToEndTests(_Base):
    def test_web_lifecycle_with_durable_transitions(self) -> None:
        import json as _json

        ui = self.make_ui(executor=FakeAppExecutor())
        # Intake -> start (JD extract/analyze/match via fake nodes, approval gate).
        started = _json.loads(ui.route_post("/api/workflows/start", {"job_id": "job-web"})[2])
        workflow_id = started["workflow_id"]
        self.assertEqual(started["status"], "WAITING_APPROVAL")
        self.assertEqual(self.store.get_case(workflow_id)["status"], "WAITING_APPROVAL")
        approval_id = started["approvals"][0]["approval_id"]
        # Approval is durable before resolution.
        self.assertEqual(self.approvals.get_row(approval_id)["status"], "PENDING")
        # Resolve -> exactly one resume command queued (no inline execution).
        _status, _, body = ui.route_post(f"/api/workflows/{workflow_id}/approvals/{approval_id}/resolve", {"action": "approve"})
        resolved = _json.loads(body)
        self.assertEqual(resolved["resolution"]["status"], "resolved")
        self.assertEqual(self.approvals.get_row(approval_id)["status"], "APPROVED")
        self.assertEqual(len([c for c in self.store.list_commands() if c.command_type == COMMAND_RESUME]), 1)
        # Drain -> honest stop before unavailable tailoring; approval stays approved.
        _status, _, body = ui.route_post(f"/api/workflows/{workflow_id}/run", {})
        run = _json.loads(body)
        self.assertEqual(run["status"], "NEEDS_INPUT")
        self.assertEqual(self.approvals.get_row(approval_id)["status"], "APPROVED")
        # Needs Input answered through the Web UI route (same shared service).
        workflow = (self.store.load_graph_state(workflow_id) or {})["workflow"]
        qid = seed_needs_input(self.store, workflow_id)
        _status, _, body = ui.route_post(f"/api/needs-input/{qid}/answer",
                                         {"workflow_id": workflow_id, "canonical_key": "sponsorship_type", "value": "Other"})
        self.assertEqual(_json.loads(body)["status"], "resolved")
        # Plan -> final review -> submit approval -> authorized dry-run execution.
        plan = seed_plan(self.store, workflow, self._tmp.name)
        review = _json.loads(ui.route_get(f"/api/workflows/{workflow_id}/application")[2])
        self.assertEqual(review["final_review"]["plan_id"], plan.plan_id)
        _status, _, body = ui.route_post(f"/api/application-plans/{plan.plan_id}/submit-approval", {})
        submit = _json.loads(body)
        self.assertEqual(submit["approval"]["approval_type"], "APPLICATION_SUBMIT")
        _status, _, body = ui.route_post(
            f"/api/approvals/{submit['approval']['approval_id']}/resolve",
            {"action": "APPROVE", "request_revision": submit["approval"]["request_revision"]})
        final = _json.loads(body)
        self.assertEqual(final["application_execution"]["status"], "DRY_RUN")
        # Tracker/activity reflect dry-run honestly (never "Applied").
        detail = _json.loads(ui.route_get(f"/api/workflows/{workflow_id}")[2])
        self.assertNotEqual(detail["status"], "APPLIED")
        self.assertTrue(detail["audit_trail"])
        with self.store.transaction() as conn:
            submissions = conn.execute("SELECT COUNT(*) FROM application_submissions").fetchone()[0]
        self.assertEqual(submissions, 0)


# ---------------------------------------------------------------------------
# 3/16/17. Telegram E2E, release review, cross-plane
# ---------------------------------------------------------------------------


class TelegramEndToEndTests(_Base):
    def test_telegram_lifecycle_over_shared_backend(self) -> None:
        workflow = make_workflow(self.store, "wf-tg-e2e")
        transport = FakeTgTransport()
        worker = WorkflowWorker(self.store, StubService(), worker_id="w-tg")
        bot = self.make_bot(transport, worker=worker)
        # Resume approval card -> approve -> one resume command.
        approval = self.approvals.create_request(make_approval(workflow))
        router = HumanInteractionRouter(self.store, telegram_enabled=True)
        self.assertTrue(router.route_approval(approval).outbox_id)
        bot.deliver_outbox()
        self.assertIn("Resume package approval", transport.sent[-1]["text"])
        callback = callback_update(1, approval_mod.encode_approval_callback(approval.approval_id, "approve"))["callback_query"]
        callback["message"]["message_id"] = transport.sent[-1]["message_id"]
        outcome = bot.handle_callback_query(callback)
        self.assertEqual(outcome.status, "resolved")
        self.assertEqual(len([c for c in self.store.list_commands() if c.command_type == COMMAND_RESUME]), 1)
        # Needs Input card -> reply -> shared question service resolves.
        qid = seed_needs_input(self.store, workflow.workflow_id)
        application_control.enqueue_telegram_outbox(self.store, workflow_id=workflow.workflow_id, kind="question",
                                                    payload={"question_id": qid}, dedupe_key=f"question:{qid}")
        bot.deliver_outbox()
        card = transport.sent[-1]
        self.assertIn("Application input required", card["text"])
        reply = bot.handle_update(message_update(2, "H-1B", reply_to=card["message_id"]))
        self.assertEqual(reply.status, "resolved")
        self.assertEqual(ApplicationQuestionService(self.store).get_question(qid)["status"], "resolved")
        # Final review -> digest-bound approval -> authorized dry-run.
        plan = seed_plan(self.store, workflow, self._tmp.name)
        application_control.enqueue_telegram_outbox(self.store, workflow_id=workflow.workflow_id, kind="final_review",
                                                    payload={"plan_id": plan.plan_id}, dedupe_key=f"final:{plan.plan_id}")
        executor = FakeAppExecutor()
        bot.application_executor = executor
        bot.deliver_outbox()
        self.assertIn("Application submission approval", transport.sent[-1]["text"])
        row = next(r for r in self.approvals.list_approvals(workflow_id=workflow.workflow_id)
                   if r["approval_type"] == "APPLICATION_SUBMIT")
        callback = callback_update(3, approval_mod.encode_approval_callback(row["approval_id"], "approve"))["callback_query"]
        callback["message"]["message_id"] = transport.sent[-1]["message_id"]
        final = bot.handle_callback_query(callback)
        self.assertEqual(final.execution_status, "DRY_RUN")
        self.assertEqual(len(executor.calls), 1)
        self.assertTrue(any("Dry run completed" in m["text"] for m in transport.sent))

    def test_no_telegram_only_business_logic(self) -> None:
        import notifications.telegram_commands as tg

        for forbidden in ("CandidateMatcher", "ResumeTailor", "ClaimValidator", "AnswerResolver",
                          "ApplicationPlanBuilder", "PolicyEngine", "BrowserBridge", "click_submit", "submit_application"):
            self.assertNotIn(forbidden, dir(tg))

    def test_cross_plane_question_then_submit(self) -> None:
        ui = self.make_ui(executor=FakeAppExecutor())
        workflow = make_workflow(self.store, "wf-cross")
        # Telegram-equivalent intake state answered through the Web UI route...
        import json as _json

        qid = seed_needs_input(self.store, workflow.workflow_id)
        answered = _json.loads(ui.route_post(f"/api/needs-input/{qid}/answer",
                                             {"workflow_id": workflow.workflow_id, "canonical_key": "sponsorship_type",
                                              "value": "H-1B"})[2])
        self.assertEqual(answered["status"], "resolved")
        # ...then the final submission approved from Telegram over the same state.
        plan = seed_plan(self.store, workflow, self._tmp.name)
        transport = FakeTgTransport()
        bot = self.make_bot(transport, executor=FakeAppExecutor())
        application_control.enqueue_telegram_outbox(self.store, workflow_id=workflow.workflow_id, kind="final_review",
                                                    payload={"plan_id": plan.plan_id}, dedupe_key=f"cross:{plan.plan_id}")
        bot.deliver_outbox()
        row = next(r for r in self.approvals.list_approvals(workflow_id=workflow.workflow_id)
                   if r["approval_type"] == "APPLICATION_SUBMIT")
        callback = callback_update(9, approval_mod.encode_approval_callback(row["approval_id"], "approve"))["callback_query"]
        callback["message"]["message_id"] = transport.sent[-1]["message_id"]
        outcome = bot.handle_callback_query(callback)
        self.assertEqual(outcome.execution_status, "DRY_RUN")

    def test_ui_mode_unmatched_approval_callback_rejected(self) -> None:
        from workflow.domain import ExecutionMode as _Mode

        workflow = make_workflow(self.store, "wf-cross-ui")
        request = make_approval(workflow)
        request = request.model_copy(update={"execution_mode": _Mode.UI})
        approval = self.approvals.create_request(request)
        bot = self.make_bot(FakeTgTransport())
        outcome = bot.handle_callback_query(
            callback_update(10, approval_mod.encode_approval_callback(approval.approval_id, "approve"))["callback_query"])
        self.assertEqual(outcome.status, "invalid_callback")
        self.assertEqual(self.approvals.get_row(approval.approval_id)["status"], "PENDING")

    def test_help_lists_all_commands(self) -> None:
        transport = FakeTgTransport()
        bot = self.make_bot(transport)
        bot.handle_update(message_update(11, "/help"))
        text = transport.sent[-1]["text"]
        for command in ("/url", "/country", "/status", "/pending", "/pause", "/resume", "/failures"):
            self.assertIn(command, text)


# ---------------------------------------------------------------------------
# 4. Restart / recovery matrix
# ---------------------------------------------------------------------------


class RestartMatrixTests(_Base):
    def test_a_worker_crash_mid_run_recovers(self) -> None:
        workflow = make_workflow(self.store, "wf-ra")
        service = WorkflowService(fake_nodes(), store=self.store, approval_service=self.approvals, use_langgraph=False)
        command = self.store.enqueue_command(COMMAND_START, workflow_id=workflow.workflow_id,
                                             payload={"workflow": workflow.model_dump(mode="json")},
                                             dedupe_key="start:ra", max_attempts=3)
        crashed = WorkflowWorker(self.store, service, worker_id="w-a", crash_after="node_persistence", lease_seconds=0)
        with self.assertRaises(Exception):
            crashed.process_one()
        self.assertEqual(self.store.get_command(command.command_id).status, "leased")
        recovered = WorkflowWorker(self.store, service, worker_id="w-b", lease_seconds=0).process_one()
        self.assertIsNotNone(recovered)
        self.assertEqual(self.store.get_command(command.command_id).status, "done")

    def test_b_approval_pending_over_restart(self) -> None:
        workflow = make_workflow(self.store, "wf-rb")
        approval = self.approvals.create_request(make_approval(workflow))
        reopened = WorkflowStore(self.db_path)
        self.assertEqual(ApprovalService(reopened).get_row(approval.approval_id)["status"], "PENDING")
        transport = FakeTgTransport()
        bot = TelegramBot(transport, store=reopened, approval_service=ApprovalService(reopened),
                          inbox=TelegramInbox(reopened), allowed_chat_id=CHAT_ID, allowed_user_ids=(USER_ID,),
                          allowed_workflow_ids=(workflow.workflow_id,))
        bot.send_approval(ApprovalService(reopened).get(approval.approval_id))
        callback = callback_update(20, approval_mod.encode_approval_callback(approval.approval_id, "approve"))["callback_query"]
        callback["message"]["message_id"] = transport.sent[-1]["message_id"]
        outcome = bot.handle_callback_query(callback)
        self.assertEqual(outcome.status, "resolved")

    def test_c_resume_command_survives_worker_death(self) -> None:
        workflow = make_workflow(self.store, "wf-rc")
        approval = self.approvals.create_request(make_approval(workflow))
        self.approvals.resolve(approval.approval_id, "APPROVE", actor_id="t", source="t", request_revision=1)
        # Worker dies before draining: command stays pending; restart drains exactly once.
        service = WorkflowService(fake_nodes(), store=self.store, approval_service=self.approvals, use_langgraph=False)
        self.assertEqual(len([c for c in self.store.list_commands() if c.command_type == COMMAND_RESUME]), 1)
        first = WorkflowWorker(self.store, service, worker_id="w-c1").process_one()
        self.assertIsNotNone(first)
        self.assertEqual(len([c for c in self.store.list_commands(status="pending") if c.command_type == COMMAND_RESUME]), 0)

    def test_d_browser_crash_never_submits(self) -> None:
        from agents.application_browser import ApplicationBrowserAgent

        def exploding_bridge(_workflow):
            raise BrowserToolError("bridge_failed", "node down")

        prep = ApplicationPreparationService(self.store, self.approvals, bridge_factory=exploding_bridge,
                                             profile_provider=lambda wf: CandidateProfile(profile_id="p"))
        # Isolate browser-crash handling after the independently tested destination gate.
        prep._resolve_destination = lambda workflow, override='': prep._apply_url(workflow, override)
        result = prep.prepare(make_workflow(self.store, "wf-rd").workflow_id)
        self.assertEqual(result.status, "FAILED")
        with self.store.transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM application_submissions").fetchone()[0], 0)

    def test_e_question_pending_over_restart(self) -> None:
        workflow = make_workflow(self.store, "wf-re")
        qid = seed_needs_input(self.store, workflow.workflow_id)
        reopened = WorkflowStore(self.db_path)
        self.assertEqual(ApplicationQuestionService(reopened).get_question(qid)["status"], "needs_input")
        status, payload = application_control.answer_question(
            reopened, ApprovalService(reopened), qid,
            {"value": "H-1B", "workflow_id": workflow.workflow_id, "actor": "t", "canonical_key": "sponsorship_type"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "resolved")

    def test_f_answer_then_worker_crash_before_prepare(self) -> None:
        workflow = make_workflow(self.store, "wf-rf")
        qid = seed_needs_input(self.store, workflow.workflow_id)
        ApplicationQuestionService(self.store).resolve_question(
            qid, "H-1B", workflow_id=workflow.workflow_id, actor_id="t", canonical_key="sponsorship_type")
        command = WorkflowWorker(self.store, StubService(), worker_id="w-rf").enqueue_prepare_application(
            workflow.workflow_id, dedupe_key=f"prepare:{workflow.workflow_id}:{qid}")
        # Crash after preparation runs but before the checkpoint completes.
        service = WorkflowService(fake_nodes(), store=self.store, approval_service=self.approvals, use_langgraph=False)
        crashed = WorkflowWorker(self.store, service, worker_id="w-rf1", crash_after="checkpoint", lease_seconds=0,
                                 application_preparation=_NullPreparation())
        with self.assertRaises(Exception):
            crashed.process_one()
        self.assertEqual(ApplicationQuestionService(self.store).get_question(qid)["status"], "resolved")
        recovered = WorkflowWorker(self.store, service, worker_id="w-rf2", lease_seconds=0,
                                   application_preparation=_NullPreparation()).process_one()
        self.assertIsNotNone(recovered)
        self.assertEqual(self.store.get_command(command.command_id).status, "done")

    def test_g_plan_and_binding_survive_restart(self) -> None:
        workflow = make_workflow(self.store, "wf-rg")
        plan = seed_plan(self.store, workflow, self._tmp.name)
        approval_id = approve_submit(self.store, self.approvals, plan)
        reopened = WorkflowStore(self.db_path)
        late = ApplicationPlanBuilder(reopened).latest_plan(workflow.workflow_id)
        self.assertEqual(late.plan_digest, plan.plan_digest)
        row = ApprovalService(reopened).get_row(approval_id)
        self.assertEqual(row["status"], "APPROVED")
        self.assertEqual(row["artifact_digest"], plan.plan_digest)

    def test_h_resolved_submit_survives_execution_outage(self) -> None:
        workflow = make_workflow(self.store, "wf-rh")
        plan = seed_plan(self.store, workflow, self._tmp.name)
        approval_id = approve_submit(self.store, self.approvals, plan)
        # Executor outage before execution: grant + approval remain valid.
        reopened = WorkflowStore(self.db_path)
        approvals = ApprovalService(reopened)
        self.assertTrue(approvals.active_grants(workflow.workflow_id))
        result = application_control.execute_approved_application(
            reopened, approvals, approvals.get_row(approval_id), executor=FakeAppExecutor())
        self.assertEqual(result["status"], "DRY_RUN")

    def test_i_uncertain_submit_reconciles_never_resubmits(self) -> None:
        workflow = make_workflow(self.store, "wf-ri")
        plan = seed_plan(self.store, workflow, self._tmp.name)
        profile = CandidateProfile(profile_id="p-ri", profile_version=3,
                                   approved_application_answers={"first_name": "Alex", "email": "alex@example.com",
                                                                 "future_sponsorship": "Yes"})
        runner = FakeRunner([{"status": "timeout", "reason": "no confirmation observed", "effects": ["submit"]}])
        executor = ApplicationExecutor(store=self.store, approval_service=self.approvals, profile=profile,
                                       browser=runner, dry_run=False, live_enabled=True)
        approve_submit(self.store, self.approvals, plan)
        first = executor.execute(plan, approval_service=self.approvals, profile=profile, submit=True)
        self.assertEqual(first.status, "RECONCILING")
        with self.store.transaction() as conn:
            row = conn.execute("SELECT status FROM application_submissions WHERE plan_id = ?", (plan.plan_id,)).fetchone()
        self.assertEqual(row["status"], "reconciling")
        second = executor.execute(plan, approval_service=self.approvals, profile=profile, submit=True)
        self.assertEqual(second.status, "RECONCILING")
        self.assertFalse(second.browser_called)
        self.assertEqual(runner.calls, 1)


class _NullPreparation:
    def prepare(self, workflow_id: str):
        return None


# ---------------------------------------------------------------------------
# 5. Duplicate / idempotency matrix
# ---------------------------------------------------------------------------


class DuplicateMatrixTests(_Base):
    def test_duplicate_start_command(self) -> None:
        workflow = make_workflow(self.store, "wf-d1")
        first = self.store.enqueue_command(COMMAND_START, workflow_id=workflow.workflow_id, payload={}, dedupe_key="start:d1")
        second = self.store.enqueue_command(COMMAND_START, workflow_id=workflow.workflow_id, payload={}, dedupe_key="start:d1")
        self.assertEqual(first.command_id, second.command_id)

    def test_same_url_twice_one_command(self) -> None:
        worker = WorkflowWorker(self.store, StubService(), worker_id="w-d")
        first = worker.enqueue_url_start("https://Jobs.Example.com/role/1/", target_country="US", actor_id="u", update_id="101")
        second = worker.enqueue_url_start("https://jobs.example.com/role/1", target_country="US", actor_id="u", update_id="202")
        self.assertEqual(first.command_id, second.command_id)
        self.assertEqual(len([c for c in self.store.list_commands() if c.command_type == COMMAND_START_URL]), 1)

    def test_duplicate_approve_one_command_one_grant(self) -> None:
        workflow = make_workflow(self.store, "wf-d2")
        approval = self.approvals.create_request(make_approval(workflow))
        first = self.approvals.resolve(approval.approval_id, "APPROVE", actor_id="u", source="t", request_revision=1)
        second = self.approvals.resolve(approval.approval_id, "APPROVE", actor_id="u", source="t", request_revision=1)
        self.assertEqual(first.status, "resolved")
        self.assertIn(second.status, {"duplicate", "conflict"})
        self.assertEqual(len([c for c in self.store.list_commands() if c.command_type == COMMAND_RESUME]), 1)
        self.assertEqual(len(self.approvals.active_grants(workflow.workflow_id)), 1)

    def test_repeated_web_approval_single_execution(self) -> None:
        import json as _json

        ui = self.make_ui(executor=FakeAppExecutor())
        workflow = make_workflow(self.store, "wf-d3")
        plan = seed_plan(self.store, workflow, self._tmp.name)
        _, _, body = ui.route_post(f"/api/application-plans/{plan.plan_id}/submit-approval", {})
        approval = _json.loads(body)["approval"]
        url = f"/api/approvals/{approval['approval_id']}/resolve"
        first = _json.loads(ui.route_post(url, {"action": "APPROVE", "request_revision": approval["request_revision"]})[2])
        second = _json.loads(ui.route_post(url, {"action": "APPROVE", "request_revision": approval["request_revision"]})[2])
        self.assertIn("application_execution", first)
        self.assertNotIn("application_execution", second)
        self.assertEqual(second["resolution"]["status"], "duplicate")

    def test_duplicate_telegram_update_single_command(self) -> None:
        workflow = make_workflow(self.store, "wf-d4")
        approval = self.approvals.create_request(make_approval(workflow))
        transport = FakeTgTransport(updates=[
            callback_update(50, approval_mod.encode_approval_callback(approval.approval_id, "approve")),
        ])
        bot = self.make_bot(transport)
        bot.send_approval(approval)
        transport.updates[0]["callback_query"]["message"]["message_id"] = transport.sent[-1]["message_id"]
        poller = TelegramPoller(transport, self.inbox, bot, owner="p1")
        self.assertEqual(poller.poll_once().handled, 1)
        # Simulate a redelivery that ignores the advanced cursor.
        transport.ignore_offset = True
        transport.updates = [callback_update(50, approval_mod.encode_approval_callback(approval.approval_id, "approve"))]
        again = TelegramPoller(transport, self.inbox, bot, owner="p2").poll_once()
        self.assertEqual(again.duplicates, 1)
        self.assertEqual(len([c for c in self.store.list_commands() if c.command_type == COMMAND_RESUME]), 1)

    def test_duplicate_reply_single_prepare(self) -> None:
        workflow = make_workflow(self.store, "wf-d5")
        qid = seed_needs_input(self.store, workflow.workflow_id)
        application_control.enqueue_telegram_outbox(self.store, workflow_id=workflow.workflow_id, kind="question",
                                                    payload={"question_id": qid}, dedupe_key=f"question:{qid}")
        transport = FakeTgTransport()
        bot = self.make_bot(transport, worker=WorkflowWorker(self.store, StubService()))
        bot.deliver_outbox()
        card = transport.sent[-1]
        first = bot.handle_update(message_update(60, "H-1B", reply_to=card["message_id"]))
        second = bot.handle_update(message_update(61, "H-1B", reply_to=card["message_id"]))
        self.assertEqual(first.status, "resolved")
        self.assertEqual(second.status, "duplicate")
        self.assertEqual(len([c for c in self.store.list_commands() if c.command_type == COMMAND_PREPARE]), 1)

    def test_repeated_execution_reconciles_without_resubmit(self) -> None:
        workflow = make_workflow(self.store, "wf-d6")
        plan = seed_plan(self.store, workflow, self._tmp.name)
        profile = CandidateProfile(profile_id="p-d6", profile_version=3,
                                   approved_application_answers={"first_name": "Alex", "email": "alex@example.com",
                                                                 "future_sponsorship": "Yes"})
        runner = FakeRunner()
        executor = ApplicationExecutor(store=self.store, approval_service=self.approvals, profile=profile,
                                       browser=runner, dry_run=False, live_enabled=True)
        approve_submit(self.store, self.approvals, plan)
        first = executor.execute(plan, approval_service=self.approvals, profile=profile, submit=True)
        second = executor.execute(plan, approval_service=self.approvals, profile=profile, submit=True)
        self.assertEqual(first.status, "VERIFIED")
        self.assertEqual(second.status, "VERIFIED")
        self.assertFalse(second.browser_called)
        self.assertEqual(runner.calls, 1)
        with self.store.transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM application_submissions WHERE plan_id = ?",
                                          (plan.plan_id,)).fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM application_receipts WHERE plan_id = ?",
                                          (plan.plan_id,)).fetchone()[0], 1)


# ---------------------------------------------------------------------------
# 6. Stale-state matrix
# ---------------------------------------------------------------------------


class StaleMatrixTests(_Base):
    def test_stale_resume_approval_cannot_authorize(self) -> None:
        workflow = make_workflow(self.store, "wf-s1")
        old = self.approvals.create_request(make_approval(workflow, digest="sha256:v1", revision=1))
        new = self.approvals.create_request(make_approval(workflow, digest="sha256:v2", revision=2))
        self.assertEqual(self.approvals.get_row(old.approval_id)["status"], "SUPERSEDED")
        outcome = self.approvals.resolve(old.approval_id, "APPROVE", actor_id="u", source="t", request_revision=1)
        self.assertEqual(outcome.status, "conflict")
        self.assertEqual(self.approvals.get_row(new.approval_id)["status"], "PENDING")

    def test_stale_question_second_resolution_rejected(self) -> None:
        workflow = make_workflow(self.store, "wf-s2")
        qid = seed_needs_input(self.store, workflow.workflow_id)
        service = ApplicationQuestionService(self.store)
        first = service.resolve_question(qid, "H-1B", workflow_id=workflow.workflow_id, canonical_key="sponsorship_type")
        self.assertEqual(first["status"], "resolved")
        same = service.resolve_question(qid, "H-1B", workflow_id=workflow.workflow_id, canonical_key="sponsorship_type")
        self.assertEqual(same["status"], "duplicate")
        with self.assertRaises(Exception):
            service.resolve_question(qid, "Other", workflow_id=workflow.workflow_id, canonical_key="sponsorship_type")

    def test_stale_plan_submit_denied_without_executor_call(self) -> None:
        workflow = make_workflow(self.store, "wf-s3")
        plan_v1 = seed_plan(self.store, workflow, self._tmp.name)
        status, payload = application_control.request_submit_approval(self.store, self.approvals, plan_v1.plan_id)
        self.assertEqual(status, 200)
        executor = FakeAppExecutor()
        transport = FakeTgTransport()
        bot = self.make_bot(transport, executor=executor)
        bot.send_approval(self.approvals.get(payload["approval"]["approval_id"]))
        callback = callback_update(70, approval_mod.encode_approval_callback(payload["approval"]["approval_id"], "approve"))["callback_query"]
        callback["message"]["message_id"] = transport.sent[-1]["message_id"]
        service = ApplicationQuestionService(self.store)
        service.record_resolution(
            workflow_id=workflow.workflow_id, plan_id="prep", field=browser_field("f_new", "Relocate?", "textbox"),
            resolution=QuestionResolution(status=ResolutionStatus.RESOLVED, question_text="Relocate?",
                                          canonical_key="relocation", answer="Yes", source="user_response", confidence=1.0))
        artifacts = [r for r in self.store.list_artifacts(workflow_id=workflow.workflow_id) if r["kind"] == "resume_pdf"]
        plan_v2 = ApplicationPlanBuilder(self.store).build(
            workflow, apply_url="https://jobs.example.com/apply", resume_artifact_id=artifacts[-1]["artifact_id"])
        self.assertNotEqual(plan_v1.plan_digest, plan_v2.plan_digest)
        outcome = bot.handle_callback_query(callback)
        self.assertEqual(outcome.execution_status, "STALE")
        self.assertEqual(executor.calls, [])

    def test_stale_browser_field_reobserves_without_submit(self) -> None:
        pages = [{"fp": "p1", "headings": ["Application"], "buttons": [], "fields": [
            _field("f_gone", "Ghost field", "textbox", required=True)]}]
        transport = BrowserFakeTransport(pages)

        real_call = BrowserFakeTransport.call.__get__(transport, BrowserFakeTransport)

        def answering_call(tool, params):
            if tool == "answer_field":
                raise BrowserToolError("stale_field", "element disappeared")
            return real_call(tool, params)

        transport.call = answering_call  # type: ignore[method-assign]
        from agents.application_browser import ApplicationBrowserAgent, FixtureAnswerProvider

        agent = ApplicationBrowserAgent(BrowserBridge(transport=transport), FixtureAnswerProvider({"Ghost field": "x"}))
        preparation = agent.prepare("http://mock/apply")
        self.assertEqual(preparation.status, "NEEDS_INPUT")
        self.assertFalse(preparation.submitted)
        self.assertEqual(transport.submit_attempts, 0)


# ---------------------------------------------------------------------------
# 7/8. Failure injection + browser safety
# ---------------------------------------------------------------------------


class FailureInjectionTests(_Base):
    def _start(self, **kwargs):
        from workflow.domain import ApprovalAction
        from workflow.graph import HumanDecision

        service = WorkflowService(fake_nodes(**kwargs), store=self.store, approval_service=self.approvals,
                                  use_langgraph=False,
                                  human_channel=lambda request: HumanDecision(action=ApprovalAction.APPROVE,
                                                                              actor_id="test", source="test"))
        workflow = WorkflowState(workflow_id=f"wf-f-{abs(hash(str(kwargs))) % 99999}", execution_mode=ExecutionMode.AUTONOMOUS,
                                 target_country=TargetCountry.US,
                                 initiator=WorkflowInitiator(source=InitiatorSource.TELEGRAM_URL, actor_id=USER_ID),
                                 job_id="job-f", job_revision_id="job-f:1")
        return service.start_workflow(workflow)

    def test_extraction_failure_is_honest(self) -> None:
        state = self._start(fail_at="extract")
        self.assertEqual(state["workflow"].status.value, "FAILED")
        self.assertEqual(self.approvals.list_approvals(), [])

    def test_tailor_failure_is_terminal(self) -> None:
        state = self._start(fail_at="tailor")
        self.assertEqual(state["workflow"].status.value, "FAILED")

    def test_blocked_claims_require_input(self) -> None:
        state = self._start(block_claims=True)
        self.assertEqual(state["workflow"].status.value, "NEEDS_INPUT")

    def test_alignment_failure_is_terminal(self) -> None:
        state = self._start(fail_at="align")
        self.assertEqual(state["workflow"].status.value, "FAILED")

    def test_pdf_failure_marks_failed_without_killing_worker(self) -> None:
        workflow = make_workflow(self.store, "wf-pdf-fail")
        from workflow import worker as worker_mod

        with patch("src.workflow.artifacts.generate_resume_pdf", side_effect=RuntimeError("chrome down")), \
             patch.object(WorkflowStore, "latest_resume_draft", return_value={"draft_id": "d1"}):
            worker_mod._finalize_workflow(self.store, workflow.workflow_id)
        run = self.store.get_run(workflow.workflow_id)
        assert run is not None
        self.assertEqual(run["status"], "FAILED")

    def test_browser_blockers_never_bypassed(self) -> None:
        from agents.application_browser import ApplicationBrowserAgent, FixtureAnswerProvider

        for kind in ("captcha", "login"):
            pages = [{"fp": "p1", "headings": ["Application"], "buttons": ["Continue"], "fields": [],
                      "blockers": [{"kind": kind, "hint": "verify"}]}]
            transport = BrowserFakeTransport(pages)
            preparation = ApplicationBrowserAgent(BrowserBridge(transport=transport),
                                                 FixtureAnswerProvider({})).prepare("http://mock/apply")
            self.assertEqual(preparation.status, "BLOCKED")
            self.assertFalse(preparation.submitted)
            self.assertEqual(transport.submit_attempts, 0)

    def test_persistent_validation_needs_input_without_submit(self) -> None:
        from agents.application_browser import ApplicationBrowserAgent, FixtureAnswerProvider

        pages = [{"fp": "p1", "headings": ["Application"], "buttons": ["Continue"],
                  "fields": [_field("f1", "Name", "textbox", required=True)], "validation": ["name is required"]}]
        transport = BrowserFakeTransport(pages)
        preparation = ApplicationBrowserAgent(BrowserBridge(transport=transport),
                                             FixtureAnswerProvider({"Name": "Alex"})).prepare("http://mock/apply")
        # Known answer fills; the sticky server-side validation error still pauses honestly.
        self.assertEqual(preparation.status, "NEEDS_INPUT")
        self.assertFalse(preparation.submitted)
        self.assertEqual(transport.submit_attempts, 0)

    def test_upload_failure_is_structured(self) -> None:
        from agents.application_browser import ApplicationBrowserAgent, FixtureAnswerProvider

        pages = [{"fp": "p1", "headings": ["Application"], "buttons": ["Continue"],
                  "fields": [_field("f_resume", "Resume", "file_upload", required=True)]}]
        transport = BrowserFakeTransport(pages)

        def failing_call(tool, params):
            if tool == "upload":
                raise BrowserToolError("upload_failed", "disk full")
            return BrowserFakeTransport.call(transport, tool, params)

        transport.call = failing_call  # type: ignore[method-assign]
        preparation = ApplicationBrowserAgent(BrowserBridge(transport=transport),
                                             FixtureAnswerProvider({"Resume": "/tmp/resume.pdf"})).prepare("http://mock/apply")
        self.assertEqual(preparation.status, "FAILED")
        self.assertFalse(preparation.submitted)

    def test_invalid_answer_option_rejected(self) -> None:
        workflow = make_workflow(self.store, "wf-fopt")
        qid = seed_needs_input(self.store, workflow.workflow_id)
        status, payload = application_control.answer_question(
            self.store, self.approvals, qid,
            {"value": "TN", "workflow_id": workflow.workflow_id, "canonical_key": "sponsorship_type"})
        self.assertEqual(status, 409)
        self.assertFalse(payload["ok"])

    def test_unresolved_plan_rejected(self) -> None:
        workflow = make_workflow(self.store, "wf-fplan")
        plan = seed_plan(self.store, workflow, self._tmp.name)
        # Simulate an unresolved required question on the persisted plan.
        with self.store.transaction() as conn:
            payload = json.loads(conn.execute("SELECT payload_json FROM application_plans WHERE plan_id = ?",
                                              (plan.plan_id,)).fetchone()["payload_json"])
            payload["unresolved_questions"] = [{"question_id": "q1"}]
            conn.execute("UPDATE application_plans SET payload_json = ? WHERE plan_id = ?",
                         (json.dumps(payload), plan.plan_id))
        status, payload = application_control.request_submit_approval(self.store, self.approvals, plan.plan_id)
        self.assertEqual(status, 409)

    def test_stale_revision_rejected(self) -> None:
        workflow = make_workflow(self.store, "wf-frev")
        approval = self.approvals.create_request(make_approval(workflow))
        outcome = self.approvals.resolve(approval.approval_id, "APPROVE", actor_id="u", source="t", request_revision=99)
        self.assertEqual(outcome.status, "stale")
        self.assertEqual(self.approvals.get_row(approval.approval_id)["status"], "PENDING")

    def test_worker_command_failure_then_requeue(self) -> None:
        command = self.store.enqueue_command(COMMAND_START, workflow_id="wf-missing", payload={}, dedupe_key="start:missing",
                                             max_attempts=1)
        worker = WorkflowWorker(self.store, StubService(), worker_id="w-fail")
        with self.assertRaises(Exception):
            worker.process_one()
        self.assertEqual(self.store.get_command(command.command_id).status, "failed")
        self.assertIsNotNone(self.store.requeue_command(command.command_id))
        self.assertEqual(self.store.get_command(command.command_id).status, "pending")

    def test_executor_without_approval_blocked(self) -> None:
        workflow = make_workflow(self.store, "wf-fexe")
        plan = seed_plan(self.store, workflow, self._tmp.name)
        runner = FakeRunner()
        executor = ApplicationExecutor(store=self.store, approval_service=self.approvals, browser=runner,
                                       dry_run=False, live_enabled=True)
        result = executor.execute(plan, approval_service=self.approvals, submit=True)
        self.assertEqual(result.status, "BLOCKED")
        self.assertFalse(result.browser_called)
        self.assertEqual(runner.calls, 0)

    def test_live_submit_requires_profile(self) -> None:
        workflow = make_workflow(self.store, "wf-fprof")
        plan = seed_plan(self.store, workflow, self._tmp.name)
        approve_submit(self.store, self.approvals, plan)
        runner = FakeRunner()
        executor = ApplicationExecutor(store=self.store, approval_service=self.approvals, profile=None, browser=runner,
                                       dry_run=False, live_enabled=True)
        result = executor.execute(plan, approval_service=self.approvals, profile=None, submit=True)
        self.assertEqual(result.status, "BLOCKED")
        self.assertEqual(runner.calls, 0)

    def test_callback_exception_recorded_cursor_advances(self) -> None:
        class Exploding:
            def handle_update(self, update, update_id=""):
                raise RuntimeError("boom")

        transport = FakeTgTransport(updates=[{"update_id": 90, "message": {"message_id": 1, "chat": {"id": 555},
                                                                          "from": {"id": 999}, "text": "hi"}}])
        poller = TelegramPoller(transport, self.inbox, Exploding(), owner="p-err")
        result = poller.poll_once()
        self.assertEqual(list(result.errors), ["boom"])
        self.assertEqual(self.inbox.get_update(90)["status"], "error")
        self.assertEqual(self.inbox.get_next_offset(), 91)

    def test_send_failure_retries_from_outbox(self) -> None:
        make_workflow(self.store, "wf-x")
        application_control.enqueue_telegram_outbox(self.store, workflow_id="wf-x", kind="progress",
                                                    payload={"event_type": "jd_extracted", "summary": "ok"},
                                                    dedupe_key="prog:x")
        bot = self.make_bot(FakeTgTransport(fail_send=True))
        self.assertEqual(bot.deliver_outbox()[0]["status"], "retry")
        self.assertEqual(self.store.list_outbox(status="pending").__len__(), 1)
        bot2 = self.make_bot(FakeTgTransport())
        self.assertEqual(bot2.deliver_outbox()[0]["status"], "sent")


# ---------------------------------------------------------------------------
# 10. Persistence audit
# ---------------------------------------------------------------------------


class PersistenceAuditTests(_Base):
    def test_authoritative_rows_survive_reopen(self) -> None:
        from agents.answer_resolver import save_answer_metadata, save_question_mapping
        from agents.answer_resolver import AnswerMetadata

        workflow = make_workflow(self.store, "wf-persist")
        qid = seed_needs_input(self.store, workflow.workflow_id)
        ApplicationQuestionService(self.store).resolve_question(
            qid, "H-1B", workflow_id=workflow.workflow_id, actor_id="t", canonical_key="sponsorship_type")
        save_question_mapping(self.store, "What type of sponsorship will you require?", "sponsorship_type")
        save_answer_metadata(self.store, "prof-x", AnswerMetadata(canonical_key="sponsorship_type"))
        plan = seed_plan(self.store, workflow, self._tmp.name)
        approval = self.approvals.create_request(make_approval(workflow))
        self.approvals.resolve(approval.approval_id, "HOLD", actor_id="t", source="t", request_revision=1)
        command = self.store.enqueue_command(COMMAND_RESUME, workflow_id=workflow.workflow_id, payload={"decision": {}},
                                             dedupe_key="resume:persist")
        outbox_id = application_control.enqueue_telegram_outbox(self.store, workflow_id=workflow.workflow_id,
                                                                kind="progress", payload={"event_type": "jd_extracted"},
                                                                dedupe_key="persist:1")
        self.store.record_workflow_events(workflow.workflow_id, [{"event_type": "AGENT_AUDIT", "message": "m"}])
        self.store.record_execution_attempt(workflow.workflow_id, "apply_application", status="attempted")
        self.inbox.record_update({"update_id": 7, "message": {"message_id": 1, "chat": {"id": 555},
                                                              "from": {"id": 999}, "text": "/status"}})
        self.inbox.record_message(message_key="question:q", chat_id=CHAT_ID, message_id="3", question_id=qid,
                                  kind="question", status="sent")

        artifacts_before=[(r['artifact_id'],r['kind'],r['digest'],r['ref']) for r in self.store.list_artifacts(workflow_id=workflow.workflow_id)]
        reopened = WorkflowStore(self.db_path)
        state = reopened.load_graph_state(workflow.workflow_id)
        assert state is not None
        self.assertEqual(state["workflow"].selected_profile_domain, "Data Engineering")
        self.assertIsNotNone(state.get("claim_report"))
        self.assertIsNotNone(state.get("alignment_report"))
        self.assertEqual(ApplicationQuestionService(reopened).get_question(qid)["status"], "resolved")
        self.assertIsNotNone(ApplicationPlanBuilder(reopened).latest_plan(workflow.workflow_id))
        self.assertEqual(ApprovalService(reopened).get_row(approval.approval_id)["status"], "HELD")
        self.assertTrue(ApprovalService(reopened).list_resolutions(approval.approval_id))
        self.assertEqual(reopened.get_command(command.command_id).status, "pending")
        self.assertTrue(any(r["outbox_id"] == outbox_id for r in reopened.list_outbox()))
        self.assertTrue(reopened.list_events(workflow_id=workflow.workflow_id))
        self.assertTrue(reopened.list_execution_attempts(workflow.workflow_id))
        self.assertEqual([(r['artifact_id'],r['kind'],r['digest'],r['ref']) for r in reopened.list_artifacts(workflow_id=workflow.workflow_id)], artifacts_before)
        self.assertEqual({r[1] for r in artifacts_before}, {'resume_pdf','resume_review_pdf'})
        self.assertIsNotNone(TelegramInbox(reopened).get_update(7))
        self.assertEqual(TelegramInbox(reopened).find_question_by_message(CHAT_ID, "3"), qid)


# ---------------------------------------------------------------------------
# 11/12. Configuration + live-safety audit
# ---------------------------------------------------------------------------


class ConfigLiveSafetyTests(_Base):
    def test_dry_run_is_default_and_blocked_without_approval(self) -> None:
        executor = ApplicationExecutor()
        self.assertTrue(executor.dry_run)
        self.assertFalse(executor.live_enabled)

    def test_env_live_switch_builds_live_executor_only_when_set(self) -> None:
        from workflow.worker import _application_executor_from_env

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GCE_ALLOW_LIVE_SUBMIT", None)
            default = _application_executor_from_env(self.store)
            self.assertTrue(default.dry_run)
            self.assertFalse(default.live_enabled)
        with patch.dict(os.environ, {"GCE_ALLOW_LIVE_SUBMIT": "1"}):
            live = _application_executor_from_env(self.store)
            self.assertFalse(live.dry_run)
            self.assertTrue(live.live_enabled)

    def test_outreach_is_disabled_capability(self) -> None:
        import workflow.ui_server as ui

        self.make_ui()
        import json as _json

        caps = _json.loads(ui.route_get("/api/capabilities")[2])
        self.assertFalse(caps["outreach"])
        self.assertTrue(caps["telegram_from_ui"])  # explicit synthetic notification preference

    def test_env_example_has_no_real_secrets_and_gitignores_env(self) -> None:
        root = Path(__file__).resolve().parents[2]
        example = (root / ".env.example").read_text(encoding="utf-8")
        self.assertNotIn("sk-89dc", example)
        gitignore = (root / ".gitignore").read_text(encoding="utf-8")
        self.assertIn(".env", gitignore)


# ---------------------------------------------------------------------------
# 14. Health verification
# ---------------------------------------------------------------------------


class HealthTests(_Base):
    def test_health_reports_honest_state_without_secrets(self) -> None:
        import json as _json

        from workflow import ui_data

        workflow = make_workflow(self.store, "wf-health")
        self.approvals.create_request(make_approval(workflow))
        seed_needs_input(self.store, workflow.workflow_id)
        self.store.enqueue_command(COMMAND_START, workflow_id=workflow.workflow_id, payload={}, dedupe_key="h:1")
        health = ui_data.health_payload(self.store, self.approvals)
        self.assertTrue(health["ok"])
        self.assertEqual(health["database"]["schema_version"], 31)
        self.assertGreater(health["database"]["tables"], 0)
        self.assertEqual(health["worker"]["pending_commands"], 1)
        self.assertEqual(health["approvals"]["pending"], 1)
        self.assertEqual(health["needs_input"]["pending"], 1)
        telegram = health["telegram"]
        for key in ("from_ui", "configured", "outbox_pending", "outbox_retrying", "next_offset", "lease_owner", "last_heartbeat"):
            self.assertIn(key, telegram)
        blob = _json.dumps(health)
        self.assertNotIn("TELEGRAM_BOT_TOKEN", blob)
        for token in (os.environ.get("TELEGRAM_BOT_TOKEN") or "", os.environ.get("DEEPSEEK_API_KEY") or "",
                      os.environ.get("OPENAI_API_KEY") or "", os.environ.get("ANTHROPIC_API_KEY") or ""):
            if token:
                self.assertNotIn(token, blob)


# ---------------------------------------------------------------------------
# 15. UI release review
# ---------------------------------------------------------------------------


class UIReleaseTests(_Base):
    def test_status_rendering_and_guards(self) -> None:
        root = Path(__file__).resolve().parents[1]
        app_js = (root.parent / "UI" / "app.js").read_text(encoding="utf-8")
        index_html = (root.parent / "UI" / "index.html").read_text(encoding="utf-8")
        # Hotfix: the Jobs grid must never expose graph-controlled workflow
        # statuses as editable dropdowns (no fabricated WAITING_APPROVAL/PDF).
        self.assertNotIn("row-status", app_js)
        self.assertIn("Select tracking status", app_js)
        self.assertIn("Dry run completed - application was not externally submitted.", app_js)
        self.assertIn("Plan changed; review the latest plan", app_js)
        self.assertIn("deciding", app_js)
        self.assertIn("invalid JSON", app_js)
        self.assertIn('rel="noopener noreferrer"', app_js)
        self.assertNotIn('target="_blank">JD</a>', app_js)
        self.assertIn("Secrets are never displayed", index_html)

    def test_route_guards(self) -> None:
        import json as _json

        ui = self.make_ui()
        # W9 (H7): the orphaned grid surface is gone; unknown routes stay 404.
        self.assertEqual(ui.route_get("/api/grid/jobs", "page=abc")[0], 404)
        self.assertEqual(ui.route_get("/api/nope")[0], 404)
        self.assertEqual(ui.route_get("/api/artifacts/../ui_server.py")[0], 404)
        big_import = ui.route_post("/api/jobs/import-file", {"file": {"filename": "x.csv", "content": b"x" * (10 * 1024 * 1024 + 1)}})
        self.assertEqual(big_import[0], 413)
        big_resume = ui.route_post("/api/resumes/upload", {"file": {"filename": "r.pdf", "content": b"x" * (15 * 1024 * 1024 + 1)}})
        self.assertEqual(big_resume[0], 413)


# ---------------------------------------------------------------------------
# 18/19/20. Pause, dry-run, mock live-submit end to end
# ---------------------------------------------------------------------------


class PauseDryRunLiveTests(_Base):
    def test_pause_blocks_iteration_resume_processes(self) -> None:
        from workflow.worker import _run_worker_iteration

        workflow = make_workflow(self.store, "wf-pause")
        self.store.enqueue_command(COMMAND_START, workflow_id=workflow.workflow_id,
                                   payload={"workflow": workflow.model_dump(mode="json")},
                                   dedupe_key="start:pause")
        agent_control.set_paused(True, actor="test")
        self.assertEqual(_run_worker_iteration(self.store), "paused")
        self.assertEqual(len(self.store.list_commands(status="pending")), 1)
        agent_control.set_paused(False, actor="test")
        self.assertEqual(_run_worker_iteration(self.store), COMMAND_START)
        self.assertEqual(self.store.get_command(
            next(c.command_id for c in self.store.list_commands() if c.dedupe_key == "start:pause")).status, "done")

    def test_web_dry_run_never_applied(self) -> None:
        import json as _json

        ui = self.make_ui(executor=FakeAppExecutor())
        workflow = make_workflow(self.store, "wf-dry")
        plan = seed_plan(self.store, workflow, self._tmp.name)
        _, _, body = ui.route_post(f"/api/application-plans/{plan.plan_id}/submit-approval", {})
        approval = _json.loads(body)["approval"]
        _, _, body = ui.route_post(f"/api/approvals/{approval['approval_id']}/resolve",
                                   {"action": "APPROVE", "request_revision": approval["request_revision"]})
        payload = _json.loads(body)
        self.assertEqual(payload["application_execution"]["status"], "DRY_RUN")
        detail = _json.loads(ui.route_get(f"/api/workflows/{workflow.workflow_id}")[2])
        self.assertNotEqual(detail["status"], "APPLIED")
        with self.store.transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM application_submissions").fetchone()[0], 0)

    def test_mock_live_submit_exactly_once(self) -> None:
        workflow = make_workflow(self.store, "wf-live")
        plan = seed_plan(self.store, workflow, self._tmp.name)
        profile = CandidateProfile(profile_id="p-live", profile_version=3,
                                   approved_application_answers={"first_name": "Alex", "email": "alex@example.com",
                                                                 "future_sponsorship": "Yes"})
        runner = FakeRunner()
        executor = ApplicationExecutor(store=self.store, approval_service=self.approvals, profile=profile,
                                       browser=runner, dry_run=False, live_enabled=True)
        approval_id = approve_submit(self.store, self.approvals, plan)
        first = executor.execute(plan, approval_service=self.approvals, profile=profile, submit=True, approval_id=approval_id)
        self.assertEqual(first.status, "VERIFIED")
        self.assertEqual(first.confirmation_ref, "MOCK-1")
        with self.store.transaction() as conn:
            submission = conn.execute("SELECT status, receipt_id FROM application_submissions WHERE plan_id = ?",
                                      (plan.plan_id,)).fetchone()
            receipt = conn.execute("SELECT status FROM application_receipts WHERE plan_id = ?", (plan.plan_id,)).fetchone()
        self.assertEqual(submission["status"], "confirmed")
        self.assertEqual(receipt["status"], "confirmed")
        # Grants are consumed; a repeated execution reconciles from the durable row.
        second = executor.execute(plan, approval_service=self.approvals, profile=profile, submit=True, approval_id=approval_id)
        self.assertEqual(second.browser_called, False)
        self.assertEqual(runner.calls, 1)

    def test_crash_between_submit_and_record_reconciles(self) -> None:
        workflow = make_workflow(self.store, "wf-crash-live")
        plan = seed_plan(self.store, workflow, self._tmp.name)
        profile = CandidateProfile(profile_id="p-crash", profile_version=3,
                                   approved_application_answers={"first_name": "Alex", "email": "alex@example.com",
                                                                 "future_sponsorship": "Yes"})
        runner = FakeRunner(fail_first=True)
        executor = ApplicationExecutor(store=self.store, approval_service=self.approvals, profile=profile,
                                       browser=runner, dry_run=False, live_enabled=True)
        approve_submit(self.store, self.approvals, plan)
        first = executor.execute(plan, approval_service=self.approvals, profile=profile, submit=True)
        # W15 RECONCILING drill semantics: the runner died mid-submit, so the
        # outcome is unknown from the first result — the click may already
        # have happened. The provisional reconciling marker (persisted before
        # the crash) wins immediately, with its own receipt.
        self.assertEqual(first.status, "RECONCILING")
        self.assertTrue(first.receipt_id)
        retry = executor.execute(plan, approval_service=self.approvals, profile=profile, submit=True)
        self.assertEqual(retry.status, "RECONCILING")
        self.assertFalse(retry.browser_called)
        self.assertEqual(runner.calls, 1)


# ---------------------------------------------------------------------------
# 21/22. Performance guards + resource cleanup
# ---------------------------------------------------------------------------


class PerfCleanupTests(_Base):
    def test_bridge_call_timeout_kills_hung_child(self) -> None:
        import queue as _queue

        transport = StdioTransport(call_timeout=0.2)

        class HungOut:
            def readline(self):
                threading.Event().wait(30)
                return ""

        class FakeProc:
            def __init__(self) -> None:
                self.stdout = HungOut()
                self.stdin = type("S", (), {"write": lambda self, *a: None, "flush": lambda self: None})()
                self.killed = False

            def poll(self):
                return None

            def kill(self):
                self.killed = True

        proc = FakeProc()
        transport._proc = proc  # type: ignore[attr-defined]
        with self.assertRaises(BrowserToolError) as ctx:
            transport.call("page_state", {})
        self.assertEqual(ctx.exception.code, "bridge_timeout")
        self.assertTrue(proc.killed)
        self.assertIsNone(transport._proc)

    def test_outbox_delivery_bounded(self) -> None:
        make_workflow(self.store, "wf-b")
        for index in range(60):
            application_control.enqueue_telegram_outbox(self.store, workflow_id="wf-b", kind="progress",
                                                        payload={"event_type": "jd_extracted", "summary": f"s{index}"},
                                                        dedupe_key=f"bulk:{index}")
        bot = self.make_bot(FakeTgTransport())
        delivered = bot.deliver_outbox()
        self.assertEqual(len(delivered), 50)
        self.assertEqual(len(self.store.list_outbox(status="pending")), 10)

    def test_poll_once_respects_limit(self) -> None:
        transport = FakeTgTransport(updates=[
            {"update_id": i, "message": {"message_id": i, "chat": {"id": 555}, "from": {"id": 999}, "text": "/help"}}
            for i in range(1, 6)
        ])
        bot = self.make_bot(transport)
        result = TelegramPoller(transport, self.inbox, bot, owner="p-lim").poll_once(limit=2)
        self.assertEqual(result.handled, 2)

    def test_browser_agent_closes_transport_and_server_stops(self) -> None:
        import workflow.ui_server as ui
        from agents.application_browser import ApplicationBrowserAgent, FixtureAnswerProvider

        pages = [{"fp": "p1", "headings": ["Review"], "buttons": ["Submit application"], "fields": []}]
        transport = BrowserFakeTransport(pages)
        ApplicationBrowserAgent(BrowserBridge(transport=transport), FixtureAnswerProvider({})).prepare("http://mock/apply")
        self.assertTrue(transport.closed)
        self.make_ui()
        server = ui.make_server("127.0.0.1", 0, context=ui.get_ui_workflow_context())
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())

    def test_poller_releases_lease(self) -> None:
        transport = FakeTgTransport(updates=[])
        bot = self.make_bot(transport)
        TelegramPoller(transport, self.inbox, bot, owner="p-rel").poll_once()
        with self.store.transaction() as conn:
            row = conn.execute("SELECT lease_owner FROM telegram_cursors WHERE bot_key = 'default'").fetchone()
        self.assertEqual(row["lease_owner"], "")


# ---------------------------------------------------------------------------
# 23. Security review
# ---------------------------------------------------------------------------


class SecurityReviewTests(_Base):
    def test_no_secrets_in_outbound_surfaces(self) -> None:
        import json as _json

        workflow = make_workflow(self.store, "wf-sec")
        approval = self.approvals.create_request(make_approval(workflow))
        transport = FakeTgTransport()
        bot = self.make_bot(transport)
        bot.send_approval(approval)
        application_control.enqueue_telegram_outbox(self.store, workflow_id=workflow.workflow_id, kind="progress",
                                                    payload={"event_type": "jd_extracted", "summary": "ok"},
                                                    dedupe_key="sec:1")
        bot.deliver_outbox()
        from workflow import ui_data

        blob = "\n".join(m["text"] for m in transport.sent) + _json.dumps(ui_data.health_payload(self.store, self.approvals))
        for secret in (os.environ.get("TELEGRAM_BOT_TOKEN") or "", os.environ.get("DEEPSEEK_API_KEY") or "",
                       os.environ.get("OPENAI_API_KEY") or "", os.environ.get("ANTHROPIC_API_KEY") or ""):
            if secret:
                self.assertNotIn(secret, blob)

    def test_saved_answer_value_not_echoed(self) -> None:
        workflow = make_workflow(self.store, "wf-sec2")
        qid = seed_needs_input(self.store, workflow.workflow_id)
        ApplicationQuestionService(self.store).resolve_question(
            qid, "H-1B", workflow_id=workflow.workflow_id, actor_id="t", canonical_key="sponsorship_type")
        result = ApplicationQuestionService(self.store).mark_saved_for_future(qid, actor_id="t")
        self.assertEqual(result["status"], "saved_for_future")
        self.assertNotIn("value", result)

    def test_final_cards_hide_free_text(self) -> None:
        text = telegram_cards.format_final_review({
            "company": "Acme", "role": "Data Engineer", "application_url": "https://jobs.example.com/apply",
            "plan_version": 1, "resume": "r.pdf", "plan_digest": "sha256:abc",
            "questions": [{"canonical_key": "notes", "value": "my secret note", "label": "Notes"}],
            "unresolved_count": 0})
        self.assertNotIn("my secret note", text)


if __name__ == "__main__":
    unittest.main()

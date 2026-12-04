"""UI HTTP API tests — merged from test_phase4_ui_api.py and the
post-W9 live-route assertions of test_grid_api.py (doc 06 §6.0 W10 merge).
Behavioral names; every assertion preserved verbatim, no coverage loss.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import src.workflow.ui_server as ui
from src.agents.answer_resolver import QuestionResolution, ResolutionStatus
from src.db.workflow_store import WorkflowStore
from src.workflow.application_executor import ApplicationExecutionResult
from src.workflow.application_plan_builder import ApplicationPlanBuilder
from src.workflow.application_questions import ApplicationQuestionService
from src.workflow.approval_service import ApprovalService
from src.workflow.browser_models import BrowserField
from src.workflow.domain import (
    ApplicationResult,
    ExecutionMode,
    InitiatorSource,
    TargetCountry,
    WorkflowInitiator,
    WorkflowState,
)
from src.workflow.human_interaction import HumanInteractionRouter


class FakeApplicationExecutor:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def execute(self, plan, *, approval_service=None, submit=False, approval_id=""):
        self.calls.append({"plan_id": plan.plan_id, "submit": submit, "approval_id": approval_id})
        return ApplicationExecutionResult(
            status="DRY_RUN",
            plan_id=plan.plan_id,
            receipt_id="receipt-ui-p4",
            reason="dry-run completed; no submit performed",
            browser_called=True,
        )

    def application_result(self, result: ApplicationExecutionResult) -> ApplicationResult:
        return ApplicationResult(status=result.status, confirmation_ref=result.confirmation_ref, notes=result.reason)


class Phase4UiApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.store = WorkflowStore(Path(self.tmp.name) / "ui-p4.sqlite")
        self.approvals = ApprovalService(self.store)
        self.executor = FakeApplicationExecutor()
        self.workflow = WorkflowState(
            workflow_id="wf-p4",
            execution_mode=ExecutionMode.UI,
            target_country=TargetCountry.US,
            destination_country_code="US",
            initiator=WorkflowInitiator(source=InitiatorSource.UI, actor_id="ui"),
            job_id="job-p4",
            job_revision_id="rev-p4",
            application_case_id="case-p4",
            candidate_profile_version=7,
        )
        self.store.ensure_case(self.workflow)
        self.store.save_checkpoint(self.workflow.workflow_id, self.workflow.workflow_id, {"workflow": self.workflow, "node_trace": []})
        self.resume_path = Path(self.tmp.name) / "resume.pdf"
        self.resume_path.write_bytes(b"%PDF-1.4\nphase4\n")
        self.artifact_id = self.store.record_artifact(
            self.workflow.workflow_id,
            "resume_pdf",
            digest="sha256:resume-p4",
            ref=str(self.resume_path),
        )

        def job_lookup(job_id: str):
            return {"id": job_id, "company": "Acme", "title": "Data Engineer", "url": "https://jobs.example.com/p4"}

        self.context = ui.build_ui_workflow_context(
            store=self.store,
            approval_service=self.approvals,
            router=HumanInteractionRouter(self.store, telegram_enabled=False),
            job_lookup=job_lookup,
            application_executor=self.executor,
        )
        ui.set_ui_workflow_context(self.context)

    def tearDown(self) -> None:
        ui.set_ui_workflow_context(None)

    def _field(self, label: str, field_id: str, *, options: list[str] | None = None, required: bool = True) -> BrowserField:
        return BrowserField(
            field_id=field_id,
            label=label,
            control="select" if options else "textbox",
            required=required,
            options=[{"label": opt, "value": opt} for opt in (options or [])],
        )

    def _resolved_question(self, label="Email address", answer="alex@example.com") -> str:
        return ApplicationQuestionService(self.store).record_resolution(
            workflow_id=self.workflow.workflow_id,
            plan_id="prep-p4",
            field=self._field(label, "field-email"),
            resolution=QuestionResolution(
                status=ResolutionStatus.RESOLVED,
                question_text=label,
                canonical_key="email",
                answer=answer,
                source="profile",
                confidence=1.0,
            ),
        )

    def _needs_input_question(self) -> str:
        return ApplicationQuestionService(self.store).record_resolution(
            workflow_id=self.workflow.workflow_id,
            plan_id="prep-p4",
            field=self._field("Are you willing to relocate?", "field-relocate", options=["Yes", "No"]),
            resolution=QuestionResolution(
                status=ResolutionStatus.NEEDS_INPUT,
                question_text="Are you willing to relocate?",
                canonical_key="relocation",
                source="resolver",
                reason="profile missing",
                options=["Yes", "No"],
            ),
        )

    def _plan(self):
        from s5_test_support import bind_legacy_fixture,observed_plan
        if not self.workflow.resume_versions:
            self.artifact_id=bind_legacy_fixture(self.store,self.workflow,self.resume_path)
        plan=ApplicationPlanBuilder(self.store).build(
            self.workflow,
            apply_url="https://jobs.example.com/p4/apply",
            resume_artifact_id=self.artifact_id,
            browser_context={"resume_field_id": "resume-upload"},
        )
        return observed_plan(self.store,plan)

    def test_home_approvals_needs_and_application_payloads(self) -> None:
        qid = self._needs_input_question()

        needs = json.loads(ui.route_get("/api/needs-input")[2])
        self.assertEqual(needs["pending_count"], 1)
        self.assertEqual(needs["questions"][0]["question_id"], qid)
        self.assertEqual(needs["questions"][0]["company"], "Acme")

        home = json.loads(ui.route_get("/api/home")[2])
        self.assertEqual(home["counts"]["needs_input"], 1)

        app = json.loads(ui.route_get(f"/api/workflows/{self.workflow.workflow_id}/application")[2])
        self.assertTrue(app["ok"])
        self.assertEqual(app["pending_questions"][0]["question_id"], qid)

    def test_needs_input_answer_route_resolves_question(self) -> None:
        qid = self._needs_input_question()
        status, _, body = ui.route_post(
            f"/api/needs-input/{qid}/answer",
            {"workflow_id": self.workflow.workflow_id, "canonical_key": "relocation", "value": "Yes"},
        )
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "resolved")

        needs = json.loads(ui.route_get("/api/needs-input")[2])
        self.assertEqual(needs["pending_count"], 0)

    def test_submit_approval_requires_latest_resolved_plan(self) -> None:
        self._resolved_question()
        plan1 = self._plan()
        self._resolved_question("Phone number", "+1 555 0100")
        plan2 = self._plan()

        stale_status, _, stale_body = ui.route_post(f"/api/application-plans/{plan1.plan_id}/submit-approval", {})
        self.assertEqual(stale_status, 409)
        self.assertEqual(json.loads(stale_body)["latest_plan_id"], plan2.plan_id)

        status, _, body = ui.route_post(f"/api/application-plans/{plan2.plan_id}/submit-approval", {})
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(payload["approval"]["approval_type"], "APPLICATION_SUBMIT")
        self.assertEqual(payload["approval"]["request_revision"], plan2.plan_version)

        approvals = json.loads(ui.route_get("/api/approvals")[2])
        self.assertEqual(approvals["pending_count"], 1)
        self.assertEqual(next(a for a in approvals["approvals"] if a["approval_id"] == payload["approval"]["approval_id"])["type_label"], "Application Submit")

    def test_application_submit_approval_executes_injected_executor(self) -> None:
        self._resolved_question()
        plan = self._plan()
        approval = json.loads(ui.route_post(f"/api/application-plans/{plan.plan_id}/submit-approval", {})[2])["approval"]

        status, _, body = ui.route_post(
            f"/api/approvals/{approval['approval_id']}/resolve",
            {"action": "APPROVE", "request_revision": approval["request_revision"]},
        )
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(payload["application_execution"]["status"], "DRY_RUN")
        self.assertEqual(self.executor.calls, [{"plan_id": plan.plan_id, "submit": True, "approval_id": approval["approval_id"]}])

        app = json.loads(ui.route_get(f"/api/workflows/{self.workflow.workflow_id}/application")[2])
        self.assertEqual(app["status"], "DRY_RUN")
        self.assertEqual(app["result"]["notes"], "dry-run completed; no submit performed")


if __name__ == "__main__":
    unittest.main()


# Grid imports + helpers (from test_grid_api.py)
import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch
import workflow.ui_server as ui
from db.workflow_store import WorkflowStore
from workflow.approval_service import ApprovalService
from workflow.domain import (
    CandidateMatch,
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
)
from workflow.graph import WorkflowNodes
from workflow.human_interaction import HumanInteractionRouter
from workflow.service import WorkflowService


def fake_nodes() -> WorkflowNodes:
    def extract(state):
        wf = state["workflow"].model_copy(deep=True)
        wf.jd = JDExtractionResult(
            status=JDExtractionStatus.SUCCESS,
            source=JDExtractionSource(original_url="https://example.com/job"),
            content=JDExtractionContent(title="Data Engineer", company="Acme", plain_text="Requirements: Python and SQL."),
            method=JDExtractionMethod.JSON_LD,
        )
        return {"workflow": wf}

    def analyze(state):
        wf = state["workflow"].model_copy(deep=True)
        wf.jd_analysis = JDAnalysis(job_revision_id="rev1", requirements=[JDRequirement(requirement_id="R1", text="Python", kind=RequirementKind.REQUIRED)])
        return {"workflow": wf}

    def match(state):
        wf = state["workflow"].model_copy(deep=True)
        wf.candidate_match = CandidateMatch(job_revision_id="rev1", overall=MatchStatus.UNKNOWN, entries=[RequirementMatch(requirement_id="R1", status=MatchStatus.UNKNOWN)])
        return {"workflow": wf}

    def jev(state):
        wf = state["workflow"].model_copy(deep=True)
        wf.jev_decision = JevDecisionRecord(decision=JevDecisionKind.REQUEST_APPROVAL)
        return {"workflow": wf}

    return WorkflowNodes(extract_jd=extract, analyze_jd=analyze, match_candidate=match, jev_decision=jev)


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "state.sqlite")
        self.service = ApprovalService(self.store)
        self.router = HumanInteractionRouter(self.store, telegram_enabled=True)  # enabled, but UI never triggers it

        def service_factory(job):
            return WorkflowService(fake_nodes(), store=self.store, approval_service=self.service, use_langgraph=False)

        def job_lookup(job_id):
            return {"id": job_id, "company": "Acme", "title": "Data Engineer", "url": "https://example.com/job"} if job_id else None

        self.context = ui.build_ui_workflow_context(
            store=self.store,
            approval_service=self.service,
            router=self.router,
            service_factory=service_factory,
            job_lookup=job_lookup,
        )
        ui.set_ui_workflow_context(self.context)

    def tearDown(self) -> None:
        ui.set_ui_workflow_context(None)


# ---------------------------------------------------------------------------
# Workflow projection / approvals / zero-telegram / loopback (from test_grid_api.py)
# ---------------------------------------------------------------------------

class WorkflowProjectionTests(_Base):
    def _start(self, job_id="job-1"):
        status, _, body = ui.route_post("/api/workflows/start", {"job_id": job_id, "execution_mode": "AUTONOMOUS"})
        return json.loads(body)

    def test_start_stamps_ui_mode_and_grid_lists_row(self) -> None:
        payload = self._start()
        self.assertEqual(payload["execution_mode"], "UI")
        self.assertEqual(payload["status"], "WAITING_APPROVAL")

        status, _, body = ui.route_get("/api/workflows")
        grid = json.loads(body)
        self.assertEqual(status, 200)
        self.assertTrue(grid["ok"])
        self.assertEqual(grid["total"], 1)
        row = grid["rows"][0]
        self.assertEqual(row["company"], "Acme")
        self.assertEqual(row["role"], "Data Engineer")
        self.assertEqual(row["status"], "WAITING_APPROVAL")
        self.assertIsNone(row["alignment"])  # Phase 11
        self.assertEqual(row["base_resume"], "")  # Phase 10
        self.assertEqual(row["source_url"], "https://example.com/job")

    def test_grid_serializes_capabilities(self) -> None:
        caps = json.loads(ui.route_get("/api/capabilities")[2])
        self.assertTrue(caps["alignment"])
        self.assertTrue(caps["application"])
        self.assertNotIn("application", caps["unavailable"])

    def test_manual_interview_survives_grid_reload_without_submission_proof(self) -> None:
        workflow_id = self._start()["workflow_id"]
        path = f"/api/workflows/{workflow_id}/status"
        self.assertEqual(ui.route_patch(path, {"status": "INTERVIEW"})[0], 200)

        for _ in range(2):
            status, _, body = ui.route_get("/api/workflows")
            self.assertEqual(status, 200)
            row = next(item for item in json.loads(body)["rows"] if item["id"] == workflow_id)
            self.assertEqual(row["manual_tracking"], "INTERVIEW")
            self.assertFalse(row["verified_external"])

    def test_job_detail_drawer_payload(self) -> None:
        payload = self._start()
        detail = json.loads(ui.route_get(f"/api/workflows/{payload['workflow_id']}")[2])
        self.assertTrue(detail["ok"])
        self.assertEqual(detail["job"]["company"], "Acme")
        self.assertIn("audit", detail)
        self.assertIsNone(detail["alignment"])  # never fabricated
        self.assertTrue(detail["approvals"])
        preview = detail["artifact_preview"]
        self.assertFalse(preview["alignment_available"])
        self.assertTrue(any("Phase 11" in n for n in preview["notes"]))

    def test_requirement_projection_uses_candidate_match_status(self) -> None:
        payload = self._start()
        workflow_id = payload["workflow_id"]
        state = self.store.load_graph_state(workflow_id)
        workflow = state["workflow"].model_copy(deep=True)
        workflow.candidate_match = CandidateMatch(
            job_revision_id="rev1",
            overall=MatchStatus.MISSING,
            entries=[RequirementMatch(
                requirement_id="R1",
                status=MatchStatus.MISSING,
                rationale="JD requires SQL; no matching verified evidence was found.",
            )],
        )
        self.store.save_checkpoint(workflow_id, workflow.thread_id or workflow_id, {**state, "workflow": workflow})

        detail = json.loads(ui.route_get(f"/api/workflows/{workflow_id}")[2])

        requirement = detail["jd_snapshot"]["requirements"][0]
        self.assertEqual(requirement["status"], "MISSING")
        self.assertEqual(requirement["rationale"], "JD requires SQL; no matching verified evidence was found.")

    def test_unknown_workflow_detail_is_404(self) -> None:
        status, _, body = ui.route_get("/api/workflows/does-not-exist")
        self.assertEqual(status, 404)
        self.assertFalse(json.loads(body)["ok"])

    def test_visualizer_graph_endpoint(self) -> None:
        graph = json.loads(ui.route_get("/api/graph")[2])
        self.assertTrue(graph["ok"])
        self.assertEqual(graph["graph"]["entry"], "LOAD")

class ApprovalQueueingTests(_Base):
    def _start(self):
        return json.loads(ui.route_post("/api/workflows/start", {"job_id": "job-1"})[2])

    def test_run_does_not_finalize_a_new_pending_resume_approval(self):
        payload = self._start()
        with patch.object(ui, '_process_queued_commands', return_value=[{'status': 'WAITING_APPROVAL', 'executed': True}]), \
                patch('src.workflow.worker._finalize_workflow') as finalize:
            status, _, body = ui.route_post('/api/workflows/' + payload['workflow_id'] + '/run', {})
        self.assertEqual(status, 200)
        finalize.assert_not_called()
        self.assertEqual(json.loads(body)['status'], 'WAITING_APPROVAL')

    def test_resolve_queues_command_with_exact_revision(self) -> None:
        payload = self._start()
        approval = payload["approvals"][0]
        status, _, body = ui.route_post(
            "/api/approvals/resolve",
            {"approval_id": approval["approval_id"], "workflow_id": payload["workflow_id"], "action": "APPROVE", "request_revision": approval["request_revision"]},
        )
        resolved = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(resolved["resolution"]["status"], "resolved")
        self.assertEqual(self.service.get_row(approval["approval_id"])["status"], "APPROVED")
        commands = [c for c in self.store.list_commands() if c.command_type == "RESUME_WORKFLOW"]
        self.assertEqual(len(commands), 1)

    def test_stale_revision_is_rejected(self) -> None:
        payload = self._start()
        approval = payload["approvals"][0]
        status, _, body = ui.route_post(
            "/api/approvals/resolve",
            {"approval_id": approval["approval_id"], "action": "APPROVE", "request_revision": approval["request_revision"] + 1},
        )
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(body)["resolution"]["status"], "stale")
        self.assertEqual(self.service.get_row(approval["approval_id"])["status"], "PENDING")

    def test_not_applied_before_receipt_verification(self) -> None:
        payload = self._start()
        approval = payload["approvals"][0]
        resolved = json.loads(ui.route_post("/api/approvals/resolve", {"approval_id": approval["approval_id"], "action": "APPROVE"})[2])
        # Approval queues the resume; the workflow must NOT be labelled applied.
        self.assertEqual(resolved["resolution"]["status"], "resolved")
        self.assertNotIn("applied", json.dumps(resolved).lower())

class UrlIntakeTests(_Base):
    def _fake_analysis(self, **overrides):
        from src.etl.url_import import URLJobAnalysis

        values = {
            "url": "https://example.com/careers/job/1",
            "company": "RenderCo",
            "title": "Senior Data Engineer",
            "jd_text": "Requirements: Python, SQL. Responsibilities: build pipelines. " * 5,
            "skills": ("python", "sql"),
            "source": "browser_html",
            "confidence": 0.7,
            "extraction_status": "SUCCESS",
            "resolved_url": "https://example.com/careers/job/1",
        }
        values.update(overrides)
        return URLJobAnalysis(**values)

    def test_rendered_url_import_persists_title_company_and_jd(self) -> None:
        from src.etl import url_import as url_import_mod

        analysis = self._fake_analysis()
        with patch.object(url_import_mod.UrlImporter, "analyze", lambda self, url: analysis):
            status, _, body = ui.route_post(
                "/api/workflows/start", {"job_url": "https://example.com/careers/job/1", "target_country": "US"}
            )
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "started")
        jobs = self.store.list_jobs()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["company"], "RenderCo")
        self.assertEqual(jobs[0]["title"], "Senior Data Engineer")

    def test_trailing_slash_url_keeps_canonical_job_and_revision_binding(self):
        from src.etl import url_import as url_import_mod
        with patch.object(url_import_mod.UrlImporter, 'analyze', return_value=self._fake_analysis()):
            status, _, body = ui.route_post('/api/workflows/start', {
                'job_url': 'https://example.com/careers/job/1/', 'target_country': 'US'})
        self.assertEqual(status, 200)
        payload = json.loads(body)
        workflow = self.store.load_graph_state(payload['workflow_id'])['workflow']
        job = self.store.list_jobs()[0]
        self.assertEqual(workflow.job_id, job['job_id'])
        self.assertTrue(workflow.job_revision_id)

    def test_unusable_url_returns_explicit_error_without_job(self) -> None:
        from src.etl import url_import as url_import_mod

        failed = self._fake_analysis(
            company="",
            title="",
            jd_text="",
            skills=(),
            source="url_fallback",
            confidence=0.0,
            extraction_status="FAILED",
            warnings=("Unable to extract a usable job description from this URL.",),
        )
        with patch.object(url_import_mod.UrlImporter, "analyze", lambda self, url: failed):
            status, _, body = ui.route_post(
                "/api/workflows/start", {"job_url": "https://example.com/careers/job/1", "target_country": "US"}
            )
        payload = json.loads(body)
        self.assertEqual(status, 400)
        self.assertIn("Unable to extract a usable job description", payload["error"])
        self.assertEqual(self.store.list_jobs(), [])

class ZeroTelegramTests(_Base):
    def test_ui_lifecycle_creates_no_telegram_outbox(self) -> None:
        payload = json.loads(ui.route_post("/api/workflows/start", {"job_id": "job-1"})[2])
        ui.route_get("/api/workflows")
        ui.route_post("/api/approvals/resolve", {"approval_id": payload["approvals"][0]["approval_id"], "action": "APPROVE"})
        ui.route_post(f"/api/workflows/{payload['workflow_id']}/run", {})
        telegram_rows = [r for r in self.store.list_outbox() if r["channel"] == "telegram"]
        self.assertEqual(telegram_rows, [])

class ResumePreviewEndpointTests(_Base):
    """On-demand tailored-resume PDF preview for the resume pane."""

    def _insert_draft(self, workflow_id: str) -> None:
        from datetime import datetime, timezone

        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO resume_drafts
                (draft_id, workflow_id, job_revision_id, country, locale, template_version,
                 profile_version, evidence_version, digest, retained_original, payload_json, created_at)
                VALUES (?, ?, 'rev-1', '', '', '', 1, '', 'sha256:draft', 0, ?, ?)
                """,
                (
                    f"draft-{workflow_id}",
                    workflow_id,
                    json.dumps({"sections": [{"name": "Summary", "text": "operator summary"}]}),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    def test_preview_returns_404_without_tailored_draft(self) -> None:
        payload = json.loads(ui.route_post("/api/workflows/start", {"job_id": "job-1"})[2])
        status, _, body = ui.route_get(f"/api/workflows/{payload['workflow_id']}/resume-preview.pdf")
        self.assertEqual(status, 404)
        self.assertIn("no tailored resume draft", json.loads(body)["error"])

    def test_preview_streams_review_pdf_and_detail_advertises_it(self) -> None:
        payload = json.loads(ui.route_post("/api/workflows/start", {"job_id": "job-1"})[2])
        workflow_id = payload["workflow_id"]
        self._insert_draft(workflow_id)

        detail = json.loads(ui.route_get(f"/api/workflows/{workflow_id}")[2])
        self.assertEqual(detail["resume_preview_url"], f"/api/workflows/{workflow_id}/resume-preview.pdf")

        pdf_path = Path(self._tmp.name) / "preview.pdf"
        pdf_path.write_bytes(b"%PDF-1.4 preview")
        from src.workflow import artifacts as artifacts_mod

        with patch.object(
            artifacts_mod,
            "generate_resume_pdf",
            lambda store, wf_id, *, review_only=False: {"ok": True, "pdf_path": str(pdf_path)},
        ):
            status, content_type, body = ui.route_get(f"/api/workflows/{workflow_id}/resume-preview.pdf")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "application/pdf")
        self.assertEqual(body, b"%PDF-1.4 preview")

    def test_preview_url_is_empty_without_draft(self) -> None:
        payload = json.loads(ui.route_post("/api/workflows/start", {"job_id": "job-1"})[2])
        detail = json.loads(ui.route_get(f"/api/workflows/{payload['workflow_id']}")[2])
        self.assertEqual(detail["resume_preview_url"], "")


class LoopbackServerTests(_Base):
    def test_loopback_server_serves_grid_and_index(self) -> None:
        payload = json.loads(ui.route_post("/api/workflows/start", {"job_id": "job-1"})[2])
        server = ui.make_server("127.0.0.1", 0, context=self.context)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/workflows", timeout=5) as resp:
                grid = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(grid["total"], 1)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
                html = resp.read().decode("utf-8")
            self.assertIn("Command center", html)
            self.assertIn("Needs Input", html)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/static/app.js", timeout=5) as resp:
                js = resp.read().decode("utf-8")
            self.assertIn("/api/workflows", js)
            self.assertEqual(grid["rows"][0]["id"], payload["workflow_id"])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()

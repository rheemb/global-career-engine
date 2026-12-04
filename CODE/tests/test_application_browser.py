"""Phase 12 tests: hermetic application dry runs against a synthetic local page.

Hermetic: a loopback HTTP server serves only the synthetic fixture and a fake
browser runner is injected (no Playwright, no employer site, no live submit).
Verifies dry-run vs applied separation and that an uncertain submit reconciles.
"""

from __future__ import annotations

import functools
import http.server
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from db.workflow_store import WorkflowStore
from workflow.application_executor import (
    STATUS_DRY_RUN,
    STATUS_RECONCILING,
    ApplicationExecutor,
    build_application_plan,
)
from workflow.approval_service import OUTCOME_RESOLVED, ApprovalService
from workflow.domain import (
    ApprovalAction,
    ApprovalContext,
    ApprovalRequest,
    ApprovalType,
    CandidateProfile,
    ExecutionMode,
    InitiatorSource,
    TargetCountry,
    WorkflowInitiator,
    WorkflowState,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
FIXTURE = FIXTURES / "application_form.html"
APPLY_URL = "https://careers.example.com/apply"
RESUME_DIGEST = "sha256:approved-resume"


class FakeBrowser:
    """Reads the synthetic local page and returns a scripted outcome."""

    def __init__(self, outcome: dict) -> None:
        self.outcome = outcome
        self.calls: list[dict] = []

    def run(self, plan, *, submit):
        self.calls.append({"plan": plan, "submit": submit})
        return dict(self.outcome)


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "state.sqlite")
        self.service = ApprovalService(self.store)
        self.profile = CandidateProfile(
            profile_id="prof-1",
            full_name="Alex Doe",
            approved_application_answers={"Email": "alex@example.com"},
        )
        self.workflow = WorkflowState(
            workflow_id="wf-app-1",
            execution_mode=ExecutionMode.AUTONOMOUS,
            target_country=TargetCountry.US,
            initiator=WorkflowInitiator(source=InitiatorSource.UI),
            job_id="job-app-1",
            job_revision_id="rev-1",
            application_case_id="case-app-1",
        )
        self.store.ensure_case(self.workflow)

    def _approve(self) -> str:
        request = ApprovalRequest(
            approval_id="appr-app-1",
            workflow_id=self.workflow.workflow_id,
            job_id=self.workflow.job_id,
            application_case_id=self.workflow.application_case_id,
            approval_type=ApprovalType.APPLICATION,
            execution_mode=ExecutionMode.AUTONOMOUS,
            target_country=TargetCountry.US,
            requested_action=APPLY_URL,
            context=ApprovalContext(summary="apply", artifact_digest=RESUME_DIGEST, policy_version="policy/v1"),
        )
        self.service.create_request(request)
        outcome = self.service.resolve(request.approval_id, ApprovalAction.APPROVE, actor_id="tester")
        assert outcome.status == OUTCOME_RESOLVED
        return outcome.grant_id

    def _plan(self):
        return build_application_plan(self.workflow, apply_url=APPLY_URL, resume_digest=RESUME_DIGEST, profile=self.profile)

    def _executor(self, browser, *, dry_run=True, live_enabled=False):
        return ApplicationExecutor(store=self.store, approval_service=self.service, profile=self.profile, browser=browser, dry_run=dry_run, live_enabled=live_enabled)


class LocalFixtureTests(unittest.TestCase):
    def test_fixture_is_served_locally_and_is_self_contained(self) -> None:
        text = FIXTURE.read_text(encoding="utf-8")
        self.assertNotIn("http://", text)
        self.assertNotIn("https://", text)
        self.assertNotIn("cdn", text.lower())
        self.assertNotIn("<script", text.lower())

        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(FIXTURES))
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            port = server.server_address[1]
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/application_form.html", timeout=5) as resp:
                body = resp.read().decode("utf-8")
            self.assertIn("Submit application", body)
        finally:
            server.shutdown()
            server.server_close()


class DryRunTests(_Base):
    def test_dry_run_is_not_applied(self) -> None:
        self._approve()
        browser = FakeBrowser({"status": "dry_run", "effects": ["read", "fill"]})
        result = self._executor(browser).execute(self._plan(), submit=True)
        self.assertEqual(result.status, STATUS_DRY_RUN)
        self.assertFalse(browser.calls[0]["submit"])
        with self.store.transaction() as conn:
            submissions = conn.execute("SELECT COUNT(*) FROM application_submissions").fetchone()[0]
        self.assertEqual(submissions, 0)  # dry-run never records a submission

    def test_live_disabled_still_dry_runs(self) -> None:
        self._approve()
        browser = FakeBrowser({"status": "confirmed", "confirmation_ref": "https://x/thanks", "effects": ["read", "submit"]})
        result = self._executor(browser, dry_run=False, live_enabled=False).execute(self._plan(), submit=True)
        self.assertEqual(result.status, STATUS_DRY_RUN)

    def test_uncertain_submit_reconciles_and_never_retries(self) -> None:
        self._approve()
        # Keep the legacy APPLICATION/URL contract, but provide the final-plan
        # evidence now required at the live boundary. Existing assertions stay.
        from s5_test_support import bind_legacy_fixture,observed_plan
        from src.workflow.application_plan_builder import ApplicationPlanBuilder
        path=Path(self._tmp.name)/'bound.pdf';path.write_bytes(b'%PDF-1.4 supported synthetic final')
        artifact=bind_legacy_fixture(self.store,self.workflow,path)
        self.profile=self.profile.model_copy(update={'profile_id':self.workflow.selected_profile_id})
        plan=observed_plan(self.store,ApplicationPlanBuilder(self.store).build(self.workflow,apply_url=APPLY_URL,resume_artifact_id=artifact))
        request=ApprovalRequest(approval_id='appr-final-app-1',workflow_id=self.workflow.workflow_id,job_id=self.workflow.job_id,application_case_id=self.workflow.application_case_id,approval_type=ApprovalType.APPLICATION,execution_mode=self.workflow.execution_mode,target_country=self.workflow.target_country,requested_action=APPLY_URL,request_revision=plan.plan_version,context=ApprovalContext(artifact_digest=plan.plan_digest,extra={'plan_id':plan.plan_id}))
        self.service.create_request(request)
        assert self.service.resolve(request.approval_id,'APPROVE').status==OUTCOME_RESOLVED
        self._plan=lambda:plan
        browser = FakeBrowser({"status": "uncertain", "reason": "timeout after click", "effects": ["read", "submit"]})
        executor = self._executor(browser, dry_run=False, live_enabled=True)
        first = executor.execute(self._plan(), submit=True)
        self.assertEqual(first.status, STATUS_RECONCILING)
        second = executor.execute(self._plan(), submit=True)
        self.assertEqual(second.status, STATUS_RECONCILING)
        self.assertFalse(second.browser_called)
        self.assertEqual(len(browser.calls), 1)  # never blind-retried
        with self.store.transaction() as conn:
            submission = conn.execute("SELECT status FROM application_submissions").fetchone()
        self.assertEqual(submission["status"], "reconciling")


if __name__ == "__main__":
    unittest.main()

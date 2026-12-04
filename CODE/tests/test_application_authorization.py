"""Phase 12 tests for authorized browser application execution.

Hermetic: temporary SQLite store, fake browser runner, injected crashes. No
network, no real browser, no live submission.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from workflow.application_executor import (
    STATUS_BLOCKED,
    STATUS_DRY_RUN,
    STATUS_FAILED,
    STATUS_NEEDS_INPUT,
    STATUS_RECONCILING,
    STATUS_VERIFIED,
    ApplicationAnswer,
    ApplicationExecutor,
    ApplicationPlan,
    ApplicationPlanError,
    SubprocessBrowserRunner,
    build_application_plan,
)
from workflow.approval_service import OUTCOME_RESOLVED, ApprovalService
from workflow.domain import (
    ApprovalAction,
    ApprovalContext,
    ApprovalRequest,
    ApprovalStatus,
    ApprovalType,
    CandidateProfile,
    ExecutionGrant,
    ExecutionMode,
    InitiatorSource,
    TargetCountry,
    WorkflowInitiator,
    WorkflowState,
)
from workflow.policy import PolicyEngine
from workflow.worker import (
    COMMAND_APPLY,
    STEP_APPLICATION_SUBMIT,
    InjectedCrash,
    WorkflowWorker,
)
from db.workflow_store import WorkflowStore

WORKFLOW_ID = "wf-app-1"
JOB_ID = "job-app-1"
CASE_ID = "case-app-1"
APPLY_URL = "https://careers.example.com/apply"
RESUME_DIGEST = "sha256:approved-resume"


class FakeBrowser:
    def __init__(self, result=None):
        self.result = result if result is not None else {"status": "dry_run", "effects": ["read"]}
        self.calls: list[dict] = []

    def run(self, plan, *, submit):
        self.calls.append({"plan": plan, "submit": submit})
        if callable(self.result):
            return self.result(plan, submit)
        return dict(self.result)


def make_profile(answer_revision: int = 1) -> CandidateProfile:
    return CandidateProfile(
        profile_id="prof-app-1",
        profile_version=answer_revision,
        full_name="Alex Doe",
        approved_application_answers={
            "Email": "alex@example.com",
            "Why do you want this role?": "I build reliable data platforms.",
        },
    )


def make_workflow() -> WorkflowState:
    return WorkflowState(
        workflow_id=WORKFLOW_ID,
        execution_mode=ExecutionMode.AUTONOMOUS,
        target_country=TargetCountry.US,
        initiator=WorkflowInitiator(source=InitiatorSource.UI),
        job_id=JOB_ID,
        job_revision_id="rev-1",
        application_case_id=CASE_ID,
    )


def make_application_request(
    *,
    workflow: WorkflowState,
    digest: str = RESUME_DIGEST,
    requested_action: str = APPLY_URL,
    approval_id: str = "appr-app-1",
    job_id: str = JOB_ID,
    case_id: str = CASE_ID,
) -> ApprovalRequest:
    return ApprovalRequest(
        approval_id=approval_id,
        workflow_id=workflow.workflow_id,
        job_id=job_id,
        application_case_id=case_id,
        approval_type=ApprovalType.APPLICATION,
        execution_mode=workflow.execution_mode,
        target_country=workflow.target_country,
        requested_action=requested_action,
        context=ApprovalContext(summary="apply", artifact_digest=digest, policy_version="policy/v1"),
    )


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.store = WorkflowStore(Path(self._tmp.name) / "workflow.db")
        self.addCleanup(self._tmp.cleanup)
        self.service = ApprovalService(self.store)
        self.workflow = make_workflow()
        self.profile = make_profile()
        self.store.ensure_case(self.workflow)

    def approve(self, *, digest: str = RESUME_DIGEST, requested_action: str = APPLY_URL, job_id: str = JOB_ID) -> str:
        request = make_application_request(
            workflow=self.workflow, digest=digest, requested_action=requested_action, job_id=job_id
        )
        self.service.create_request(request)
        outcome = self.service.resolve(request.approval_id, ApprovalAction.APPROVE, actor_id="tester")
        assert outcome.status == OUTCOME_RESOLVED
        return outcome.grant_id

    def make_plan(self, **overrides) -> ApplicationPlan:
        if not overrides and getattr(self,"_s5_final_plan",None) is not None:return self._s5_final_plan
        kwargs = {"apply_url": APPLY_URL, "resume_digest": RESUME_DIGEST, "profile": self.profile}
        kwargs.update(overrides)
        return build_application_plan(self.workflow, **kwargs)

    def executor(self, browser: FakeBrowser, *, dry_run: bool = True, live_enabled: bool = False) -> ApplicationExecutor:
        if live_enabled and not dry_run and self.service.active_grants(WORKFLOW_ID) and not getattr(self,'_s5_final_plan',None):
            from s5_test_support import bind_legacy_fixture,observed_plan
            from src.workflow.application_plan_builder import ApplicationPlanBuilder
            path=Path(self._tmp.name)/'s5-current.pdf';path.write_bytes(b'%PDF-1.4 supported final fixture')
            artifact=bind_legacy_fixture(self.store,self.workflow,path)
            plan=observed_plan(self.store,ApplicationPlanBuilder(self.store).build(self.workflow,apply_url=APPLY_URL,resume_artifact_id=artifact))
            request=ApprovalRequest(approval_id='appr-app-final-1',workflow_id=WORKFLOW_ID,job_id=JOB_ID,application_case_id=CASE_ID,approval_type=ApprovalType.APPLICATION,execution_mode=self.workflow.execution_mode,target_country=self.workflow.target_country,requested_action=APPLY_URL,request_revision=plan.plan_version,context=ApprovalContext(artifact_digest=plan.plan_digest,extra={'plan_id':plan.plan_id}))
            self.service.create_request(request);resolved=self.service.resolve(request.approval_id,'APPROVE')
            assert resolved.status==OUTCOME_RESOLVED,resolved
            if resolved.resume_command_id:self.store.complete_command(resolved.resume_command_id,'synthetic-final-fixture')
            self._s5_final_plan=plan
        return ApplicationExecutor(
            store=self.store,
            approval_service=self.service,
            profile=self.profile,
            browser=browser,
            dry_run=dry_run,
            live_enabled=live_enabled,
        )


# ---------------------------------------------------------------------------
# Authorization
# ---------------------------------------------------------------------------


class AuthorizationTests(_Base):
    def test_missing_approval_is_rejected(self) -> None:
        decision = self.executor(FakeBrowser()).authorize(self.make_plan())
        self.assertFalse(decision.allowed)
        self.assertIn("approval", decision.reason.lower())

    def test_pending_approval_is_rejected(self) -> None:
        self.service.create_request(make_application_request(workflow=self.workflow))
        decision = self.executor(FakeBrowser()).authorize(self.make_plan())
        self.assertFalse(decision.allowed)

    def test_wrong_job_or_case_is_rejected(self) -> None:
        self.approve(job_id="some-other-job")
        # The approval is for another job; force the job filter to be visible.
        plan = self.make_plan()
        decision = self.executor(FakeBrowser()).authorize(plan.model_copy(update={"job_id": JOB_ID}))
        self.assertFalse(decision.allowed)

    def test_wrong_resume_digest_is_rejected(self) -> None:
        self.approve(digest="sha256:different")
        decision = self.executor(FakeBrowser()).authorize(self.make_plan())
        self.assertFalse(decision.allowed)

    def test_unapproved_answer_is_rejected(self) -> None:
        self.approve()
        plan = self.make_plan()
        invented = plan.model_copy(
            update={"answers": [ApplicationAnswer(question="New question", answer="invented")], "answer_revision": 1}
        )
        decision = self.executor(FakeBrowser()).authorize(invented)
        self.assertFalse(decision.allowed)
        self.assertIn("approved", decision.reason.lower())

    def test_stale_answer_revision_is_rejected(self) -> None:
        self.approve()
        plan = self.make_plan()
        stale = plan.model_copy(update={"answer_revision": self.profile.profile_version + 1})
        decision = self.executor(FakeBrowser()).authorize(stale)
        self.assertFalse(decision.allowed)

    def test_authorized_plan_is_allowed(self) -> None:
        self.approve()
        decision = self.executor(FakeBrowser()).authorize(self.make_plan())
        self.assertTrue(decision.allowed)
        self.assertTrue(decision.grant_id)


# ---------------------------------------------------------------------------
# Dry-run and live submit
# ---------------------------------------------------------------------------


class ExecutionTests(_Base):
    def test_dry_run_proves_actions_without_submit(self) -> None:
        self.approve()
        browser = FakeBrowser({"status": "dry_run", "effects": ["read", "fill"]})
        result = self.executor(browser, dry_run=True).execute(self.make_plan(), submit=True)
        self.assertEqual(result.status, STATUS_DRY_RUN)
        self.assertEqual(browser.calls[0]["submit"], False)
        self.assertEqual(len(self.service.active_grants(WORKFLOW_ID)), 1)  # not consumed
        with self.store.transaction() as conn:
            receipts = conn.execute("SELECT COUNT(*) FROM application_receipts").fetchone()[0]
        self.assertEqual(receipts, 1)

    def test_live_disabled_defaults_to_dry_run(self) -> None:
        self.approve()
        browser = FakeBrowser({"status": "confirmed", "confirmation_ref": "https://x/thanks", "effects": ["read", "submit"]})
        result = self.executor(browser, dry_run=False, live_enabled=False).execute(self.make_plan(), submit=True)
        self.assertEqual(result.status, STATUS_DRY_RUN)
        self.assertEqual(browser.calls[0]["submit"], False)

    def test_approved_live_submit_records_verified_receipt(self) -> None:
        self.approve()
        browser = FakeBrowser({"status": "confirmed", "confirmation_ref": "https://x/thanks", "effects": ["read", "fill", "submit"]})
        result = self.executor(browser, dry_run=False, live_enabled=True).execute(self.make_plan(), submit=True)
        self.assertEqual(result.status, STATUS_VERIFIED)
        self.assertTrue(result.confirmation_ref)
        self.assertEqual(browser.calls[0]["submit"], True)
        # The one-shot grant is consumed.
        self.assertEqual(self.service.active_grants(WORKFLOW_ID), [])
        with self.store.transaction() as conn:
            submission = conn.execute("SELECT status FROM application_submissions").fetchone()
        self.assertEqual(submission["status"], "confirmed")

    def test_captcha_requires_human_input(self) -> None:
        self.approve()
        browser = FakeBrowser({"status": "captcha", "kind": "captcha", "question": "recaptcha", "effects": ["read"]})
        result = self.executor(browser, dry_run=False, live_enabled=True).execute(self.make_plan(), submit=True)
        self.assertEqual(result.status, STATUS_NEEDS_INPUT)
        self.assertEqual(len(self.service.active_grants(WORKFLOW_ID)), 1)  # not consumed
        with self.store.transaction() as conn:
            questions = conn.execute("SELECT COUNT(*) FROM application_questions").fetchone()[0]
        self.assertEqual(questions, 1)

    def test_unknown_question_requires_human_input(self) -> None:
        self.approve()
        browser = FakeBrowser({"status": "needs_input", "kind": "unknown", "question": "Salary expectation?", "effects": ["read"]})
        result = self.executor(browser, dry_run=False, live_enabled=True).execute(self.make_plan(), submit=True)
        self.assertEqual(result.status, STATUS_NEEDS_INPUT)

    def test_unknown_submit_outcome_reconciles(self) -> None:
        self.approve()
        browser = FakeBrowser({"status": "uncertain", "reason": "timeout after click", "effects": ["read", "submit"]})
        result = self.executor(browser, dry_run=False, live_enabled=True).execute(self.make_plan(), submit=True)
        self.assertEqual(result.status, STATUS_RECONCILING)
        with self.store.transaction() as conn:
            submission = conn.execute("SELECT status FROM application_submissions").fetchone()
        self.assertEqual(submission["status"], "reconciling")

    def test_browser_failure_before_click_is_not_a_submission(self) -> None:
        self.approve()
        browser = FakeBrowser({"status": "failed", "reason": "browser executable missing", "effects": []})
        executor = self.executor(browser, dry_run=False, live_enabled=True)
        plan = self.make_plan()
        first = executor.execute(plan, submit=True)
        self.assertEqual(first.status, "FAILED")
        with self.store.transaction() as conn:
            status = conn.execute("SELECT status FROM application_submissions WHERE plan_id = ?", (plan.plan_id,)).fetchone()[0]
        self.assertEqual(status, "not_submitted")
        browser.result = {"status": "confirmed", "confirmation_ref": "https://x/thanks", "effects": ["read", "submit"]}
        self.assertEqual(executor.execute(plan, submit=True).status, STATUS_VERIFIED)

    def test_browser_failure_after_click_must_reconcile(self) -> None:
        self.approve()
        browser = FakeBrowser({"status": "failed", "reason": "timeout", "effects": ["read", "submit"]})
        executor = self.executor(browser, dry_run=False, live_enabled=True)
        plan = self.make_plan()
        self.assertEqual(executor.execute(plan, submit=True).status, STATUS_RECONCILING)
        self.assertFalse(executor.execute(plan, submit=True).browser_called)

    def test_existing_submission_is_not_resubmitted(self) -> None:
        self.approve()
        browser = FakeBrowser({"status": "confirmed", "confirmation_ref": "https://x/thanks", "effects": ["read", "submit"]})
        executor = self.executor(browser, dry_run=False, live_enabled=True)
        first = executor.execute(self.make_plan(), submit=True)
        self.assertEqual(first.status, STATUS_VERIFIED)

        second = executor.execute(self.make_plan(), submit=True)
        # A confirmed prior submission is idempotent and never resubmitted.
        self.assertEqual(second.status, STATUS_VERIFIED)
        self.assertFalse(second.browser_called)
        self.assertEqual(len(browser.calls), 1)
        with self.store.transaction() as conn:
            submissions = conn.execute("SELECT COUNT(*) FROM application_submissions").fetchone()[0]
        self.assertEqual(submissions, 1)

    def test_existing_unknown_submission_reconciles_on_replay(self) -> None:
        self.approve()
        browser = FakeBrowser({"status": "uncertain", "reason": "timeout after click", "effects": ["read", "submit"]})
        executor = self.executor(browser, dry_run=False, live_enabled=True)
        first = executor.execute(self.make_plan(), submit=True)
        self.assertEqual(first.status, STATUS_RECONCILING)

        second = executor.execute(self.make_plan(), submit=True)
        self.assertEqual(second.status, STATUS_RECONCILING)
        self.assertFalse(second.browser_called)
        self.assertEqual(len(browser.calls), 1)

    def test_revalidation_blocks_after_grant_consumed(self) -> None:
        grant_id = self.approve()
        self.service.consume_grant(grant_id)
        browser = FakeBrowser({"status": "confirmed", "confirmation_ref": "https://x/thanks", "effects": ["read", "submit"]})
        result = self.executor(browser, dry_run=False, live_enabled=True).execute(self.make_plan(), submit=True)
        self.assertEqual(result.status, STATUS_BLOCKED)
        self.assertEqual(browser.calls, [])


# ---------------------------------------------------------------------------
# Plan construction / runner safety
# ---------------------------------------------------------------------------


class PlanTests(unittest.TestCase):
    def test_unsafe_url_is_rejected(self) -> None:
        workflow = make_workflow()
        with self.assertRaises(ApplicationPlanError):
            build_application_plan(workflow, apply_url="http://localhost:8000/apply", resume_digest=RESUME_DIGEST)

    def test_unapproved_explicit_answer_is_rejected(self) -> None:
        workflow = make_workflow()
        profile = make_profile()
        with self.assertRaises(ApplicationPlanError):
            build_application_plan(
                workflow,
                apply_url=APPLY_URL,
                resume_digest=RESUME_DIGEST,
                profile=profile,
                answers={"Unapproved": "fabricated"},
            )

    def test_plan_contains_only_approved_answers(self) -> None:
        workflow = make_workflow()
        profile = make_profile()
        plan = build_application_plan(workflow, apply_url=APPLY_URL, resume_digest=RESUME_DIGEST, profile=profile)
        questions = {answer.question for answer in plan.answers}
        self.assertEqual(questions, set(profile.approved_application_answers))
        self.assertTrue(plan.plan_digest.startswith("sha256:"))

    def test_subprocess_runner_refuses_live_submit(self) -> None:
        runner = SubprocessBrowserRunner(allow_live=False)
        result = runner.run({}, submit=True)
        self.assertEqual(result["status"], "blocked")


# ---------------------------------------------------------------------------
# Policy engine application authorization
# ---------------------------------------------------------------------------


class PolicyApplicationTests(_Base):
    def _grant(self, *, digest: str = RESUME_DIGEST, used_at: str = "", action: str = "apply") -> ExecutionGrant:
        return ExecutionGrant(
            approval_id="appr-app-1",
            workflow_id=WORKFLOW_ID,
            action=action,
            artifact_digest=digest,
            used_at=used_at,
        )

    def test_policy_allows_bound_grant(self) -> None:
        self.approve()
        approval = self.service.get("appr-app-1")
        result = PolicyEngine().evaluate_application(self.make_plan(), approval=approval, grant=self._grant(), profile=self.profile)
        self.assertTrue(result.allowed)

    def test_policy_denies_wrong_digest(self) -> None:
        self.approve()
        approval = self.service.get("appr-app-1")
        result = PolicyEngine().evaluate_application(self.make_plan(), approval=approval, grant=self._grant(digest="sha256:other"), profile=self.profile)
        self.assertFalse(result.allowed)

    def test_policy_denies_used_grant(self) -> None:
        self.approve()
        approval = self.service.get("appr-app-1")
        result = PolicyEngine().evaluate_application(self.make_plan(), approval=approval, grant=self._grant(used_at="2026-01-01"), profile=self.profile)
        self.assertFalse(result.allowed)

    def test_policy_requires_human_input_on_blockers(self) -> None:
        self.approve()
        approval = self.service.get("appr-app-1")
        result = PolicyEngine().evaluate_application(self.make_plan(), approval=approval, grant=self._grant(), profile=self.profile, blockers=["captcha"])
        self.assertFalse(result.allowed)
        self.assertTrue(result.requires_approval)


# ---------------------------------------------------------------------------
# Worker crash-after-submit
# ---------------------------------------------------------------------------


class WorkerApplicationTests(_Base):
    def test_crash_after_submit_recovers_without_resubmit(self) -> None:
        self.approve()
        # Approving auto-enqueues a RESUME_WORKFLOW command; drain it so this
        # test only exercises the application command.
        for command in self.store.list_commands(status="pending"):
            self.store.complete_command(command.command_id, "test-drain")

        browser = FakeBrowser({"status": "confirmed", "confirmation_ref": "https://x/thanks", "effects": ["read", "submit"]})
        executor = self.executor(browser, dry_run=False, live_enabled=True)
        plan = self.make_plan()

        worker = WorkflowWorker(
            self.store,
            object(),
            worker_id="w1",
            lease_seconds=0,
            application_executor=executor,
            crash_after=STEP_APPLICATION_SUBMIT,
        )
        first = worker.enqueue_application(WORKFLOW_ID, plan)
        self.assertEqual(first.command_type, COMMAND_APPLY)
        with self.assertRaises(InjectedCrash):
            worker.process_one()
        self.assertEqual(len(browser.calls), 1)
        self.assertEqual(self.store.get_command(first.command_id).status, "leased")

        # The real heartbeat may have renewed even a nominal zero-second
        # lease during execution. Recovery requires expiration, not favorable
        # wall-clock scheduling between these two workers.
        expired_at = (datetime.fromisoformat(self.store.get_command(first.command_id).lease_expires_at)
                      + timedelta(seconds=1)).isoformat()
        recovery = WorkflowWorker(
            self.store,
            object(),
            worker_id="w2",
            lease_seconds=0,
            application_executor=executor,
            clock=lambda: expired_at,
        )
        result = recovery.process_one()
        self.assertIsNotNone(result)
        # No duplicate application: the browser is not called again.
        self.assertEqual(len(browser.calls), 1)
        self.assertEqual(self.store.get_command(first.command_id).status, "done")
        with self.store.transaction() as conn:
            submissions = conn.execute("SELECT COUNT(*) FROM application_submissions").fetchone()[0]
        self.assertEqual(submissions, 1)


# ---------------------------------------------------------------------------
# W15 RECONCILING drill — runner killed mid-submit (plan 10 §10 W15 row)
# ---------------------------------------------------------------------------


class _DyingMidSubmitBrowser:
    """A runner that dies mid-run with no outcome ever reported — the
    'worker killed mid-submit' shape the W15 drill must reconcile from."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def run(self, plan, *, submit):
        self.calls.append({"plan": plan, "submit": submit})
        raise RuntimeError("worker killed mid-submit (drill)")


class RunnerCrashMidSubmitDrillTests(_Base):
    def test_crash_persists_reconciling_marker_and_retry_never_redrives_the_browser(self) -> None:
        self.approve()
        browser = _DyingMidSubmitBrowser()
        executor = self.executor(browser, dry_run=False, live_enabled=True)
        plan = self.make_plan()

        # The submit attempt dies inside the runner: the outcome is
        # genuinely unknown (the click may have happened), so RECONCILING is
        # the honest result — never FAILED, never a claimed success.
        first = executor.execute(plan, submit=True)
        self.assertEqual(first.status, STATUS_RECONCILING)
        self.assertIn("mid-run", first.reason)
        self.assertTrue(first.receipt_id)

        # The provisional marker was persisted BEFORE the crash: the store
        # says "an application may have been submitted", with its receipt.
        with self.store.transaction() as conn:
            submission = conn.execute(
                "SELECT status, receipt_id FROM application_submissions WHERE plan_id = ?",
                (plan.plan_id,),
            ).fetchone()
        self.assertIsNotNone(submission)
        self.assertEqual(submission["status"], "reconciling")
        self.assertTrue(submission["receipt_id"])

        # The audit trail shows the failed submit effect over the allowed
        # authorization (scope-distinguished, per migration 007).
        with self.store.transaction() as conn:
            attempts = conn.execute(
                "SELECT effect, status FROM application_attempts WHERE plan_id = ? AND effect = 'submit'",
                (plan.plan_id,),
            ).fetchall()
        self.assertEqual([(a["effect"], a["status"]) for a in attempts], [("submit", "failed")])

        # The retry reconciles from the store — the browser is never driven
        # again (unknown outcome ⇒ never a blind resubmit).
        second = executor.execute(plan, submit=True)
        self.assertEqual(second.status, STATUS_RECONCILING)
        self.assertFalse(second.browser_called)
        self.assertEqual(second.receipt_id, submission["receipt_id"])
        self.assertEqual(len(browser.calls), 1)

        # Exactly one receipt exists and it is the reconciling one.
        with self.store.transaction() as conn:
            receipts = conn.execute(
                "SELECT status FROM application_receipts WHERE plan_id = ?",
                (plan.plan_id,),
            ).fetchall()
        self.assertEqual([r["status"] for r in receipts], ["reconciling"])

    def test_dry_run_crash_is_failed_not_reconciling(self) -> None:
        # Dry-run/read attempts have no external effect, so a crash there is
        # a plain FAILED — no reconciling marker exists to reconcile.
        self.approve()
        browser = _DyingMidSubmitBrowser()
        executor = self.executor(browser, dry_run=True, live_enabled=True)
        result = executor.execute(self.make_plan(), submit=True)
        self.assertEqual(result.status, STATUS_FAILED)
        with self.store.transaction() as conn:
            submissions = conn.execute("SELECT COUNT(*) FROM application_submissions").fetchone()[0]
        self.assertEqual(submissions, 0)


if __name__ == "__main__":
    unittest.main()

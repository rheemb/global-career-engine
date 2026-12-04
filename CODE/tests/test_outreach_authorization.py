"""Phase 13 tests for cited contacts and authorized outreach.

Hermetic: temporary SQLite store, fake transport, temp CSVs, and Telegram spies.
No network, no provider credits, no real messages.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from workflow.approval_service import OUTCOME_RESOLVED, ApprovalService
from agents.contact_research import (
    ContactCandidate,
    ContactResearchError,
    build_contact_research_node,
    candidate_from_fields,
    contacts_from_csv,
    contacts_from_staffspy,
    provider_allowed,
    reject_blocked_provider,
)
from workflow.domain import (
    ApprovalAction,
    ApprovalContext,
    ApprovalRequest,
    ApprovalType,
    ClaimReport,
    ExecutionMode,
    InitiatorSource,
    TargetCountry,
    WorkflowInitiator,
    WorkflowState,
)
from workflow.outreach_executor import (
    STATUS_BLOCKED,
    STATUS_DRAFT_CREATED,
    STATUS_NEEDS_INPUT,
    STATUS_RECONCILING,
    STATUS_SENT,
    OutreachError,
    OutreachExecutor,
    build_outreach_plan,
)
from db.workflow_store import WorkflowStore

WORKFLOW_ID = "wf-out-1"
JOB_ID = "job-out-1"
CASE_ID = "case-out-1"
RESUME_DIGEST = "sha256:approved-resume"


class FakeTransport:
    def __init__(self, *, draft=None, send=None):
        self.draft_result = draft if draft is not None else {"status": "draft_created", "draft_id": "draft-123"}
        self.send_result = send if send is not None else {"status": "sent", "provider_message_id": "msg-123"}
        self.calls: list[tuple[str, dict]] = []

    def create_draft(self, plan):
        self.calls.append(("draft", plan))
        return dict(self.draft_result)

    def send(self, plan):
        self.calls.append(("send", plan))
        return dict(self.send_result)


def make_workflow(mode: ExecutionMode = ExecutionMode.AUTONOMOUS) -> WorkflowState:
    return WorkflowState(
        workflow_id=WORKFLOW_ID,
        execution_mode=mode,
        target_country=TargetCountry.US,
        initiator=WorkflowInitiator(source=InitiatorSource.UI),
        job_id=JOB_ID,
        job_revision_id="rev-1",
        application_case_id=CASE_ID,
    )


def make_contact(*, email: str = "jane@acme.com", linkedin: str = "", name: str = "Jane Doe", confidence: str = "high") -> ContactCandidate:
    return candidate_from_fields(
        company="Acme",
        name=name,
        title="Engineering Manager",
        email=email,
        linkedin_url=linkedin,
        source_type="manual_csv",
        source_name="contacts.csv",
        source_url="https://example.com/source",
        confidence=confidence,
        workflow_id=WORKFLOW_ID,
    )


def make_evidence() -> list[dict]:
    return [{"evidence_id": "ev-1", "text": "Led Spark pipeline migration reducing runtime 30%."}]


def make_plan(workflow: WorkflowState, contact: ContactCandidate, *, channel: str = "email", body_note: str = ""):
    evidence = make_evidence()
    return build_outreach_plan(
        workflow,
        contact=contact,
        channel=channel,
        job_title="Data Engineer",
        company="Acme",
        audience="recruiter",
        evidence=evidence,
        company_context="Acme operates a home battery network",
        contact_context="Jane manages the data platform team",
        citations=["company_website:acme.com"],
        attachment_digest=RESUME_DIGEST,
    )


def approve_outreach(service: ApprovalService, workflow: WorkflowState, plan, *, approval_id: str = "appr-out-1"):
    request = ApprovalRequest(
        approval_id=approval_id,
        workflow_id=workflow.workflow_id,
        job_id=workflow.job_id,
        application_case_id=workflow.application_case_id,
        approval_type=ApprovalType.OUTREACH,
        execution_mode=workflow.execution_mode,
        target_country=workflow.target_country,
        requested_action="approve_outreach",
        context=ApprovalContext(summary="approve outreach", artifact_digest=plan.draft_digest),
    )
    service.create_request(request)
    return service.resolve(approval_id, ApprovalAction.APPROVE, actor_id="tester")


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "workflow.db")
        self.service = ApprovalService(self.store)


class ContactResearchTests(_Base):
    def test_manual_csv_candidate_is_cited_and_unverified(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "contacts.csv"
            path.write_text(
                "company_name,name,title,email,linkedin_url,confidence\n"
                "Acme,Jane Doe,Eng Manager,jane@acme.com,https://linkedin.com/in/jane,high\n",
                encoding="utf-8",
            )
            candidates = contacts_from_csv(path, workflow_id=WORKFLOW_ID)
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate.email, "jane@acme.com")
        self.assertFalse(candidate.email_verified)
        self.assertTrue(candidate.citations)
        self.assertFalse(candidate.uncertain)

    def test_staffspy_candidate_is_mapped(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "staffspy.csv"
            path.write_text(
                "company_name,name,title,email\nAcme,John Smith,Recruiter,john@acme.com\n",
                encoding="utf-8",
            )
            candidates = contacts_from_staffspy(path, workflow_id=WORKFLOW_ID)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].source_type, "staffspy_csv")
        self.assertFalse(candidates[0].email_verified)

    def test_uncertain_affiliation_is_flagged(self) -> None:
        candidate = candidate_from_fields(company="Acme", name="", source_type="manual_csv", confidence="low")
        self.assertTrue(candidate.uncertain)
        self.assertFalse(candidate.affiliation_confirmed)
        self.assertTrue(any("uncertain" in note for note in candidate.limitations))

    def test_apollo_live_sourcing_is_disabled(self) -> None:
        self.assertFalse(provider_allowed("apollo"))
        self.assertTrue(provider_allowed("manual_csv"))
        with self.assertRaises(ContactResearchError):
            reject_blocked_provider("apollo")

    def test_contact_research_node_sets_cited_references(self) -> None:
        workflow = make_workflow()
        node = build_contact_research_node(candidates=[make_contact()], store=self.store)
        state = node({"workflow": workflow})
        updated = state["workflow"]
        self.assertEqual(len(updated.contacts), 1)
        self.assertEqual(updated.contacts[0].name, "Jane Doe")
        self.assertIn("contact_candidates", state)
        with self.store.transaction() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM outreach_contacts").fetchone()
        self.assertEqual(row["n"], 1)


class PlanBindingTests(_Base):
    def test_digest_binds_recipient_channel_body_attachment(self) -> None:
        workflow = make_workflow()
        contact = make_contact()
        base = make_plan(workflow, contact)
        changed_recipient = build_outreach_plan(
            workflow,
            contact=make_contact(email="other@acme.com"),
            channel="email",
            job_title="Data Engineer",
            company="Acme",
            attachment_digest=RESUME_DIGEST,
        )
        changed_attachment = build_outreach_plan(
            workflow,
            contact=contact,
            channel="email",
            job_title="Data Engineer",
            company="Acme",
            attachment_digest="sha256:other-resume",
        )
        self.assertNotEqual(base.draft_digest, changed_recipient.draft_digest)
        self.assertNotEqual(base.draft_digest, changed_attachment.draft_digest)

    def test_email_draft_requires_source_email(self) -> None:
        workflow = make_workflow()
        contact = make_contact(email="")
        with self.assertRaises(OutreachError):
            make_plan(workflow, contact, channel="email")


class AuthorizationTests(_Base):
    def _executor(self, transport: FakeTransport) -> OutreachExecutor:
        return OutreachExecutor(
            store=self.store,
            approval_service=self.service,
            transport=transport,
            dry_run=False,
            live_enabled=True,
        )

    def test_unapproved_draft_is_blocked(self) -> None:
        workflow = make_workflow()
        plan = make_plan(workflow, make_contact())
        transport = FakeTransport()
        result = self._executor(transport).execute(plan, send=False)
        self.assertEqual(result.status, STATUS_BLOCKED)
        self.assertEqual(transport.calls, [])

    def test_draft_created_is_distinct_from_sent(self) -> None:
        workflow = make_workflow()
        plan = make_plan(workflow, make_contact())
        approve_outreach(self.service, workflow, plan)
        transport = FakeTransport()
        executor = self._executor(transport)

        draft = executor.execute(plan, send=False)
        self.assertEqual(draft.status, STATUS_DRAFT_CREATED)
        with self.store.transaction() as conn:
            sends = conn.execute("SELECT COUNT(*) AS n FROM outreach_sends").fetchone()["n"]
            drafts = conn.execute("SELECT COUNT(*) AS n FROM outreach_drafts").fetchone()["n"]
        self.assertEqual(sends, 0)
        self.assertEqual(drafts, 1)

        sent = executor.execute(plan, send=True)
        self.assertEqual(sent.status, STATUS_SENT)
        with self.store.transaction() as conn:
            sends = conn.execute("SELECT COUNT(*) AS n FROM outreach_sends").fetchone()["n"]
        self.assertEqual(sends, 1)

    def test_changed_recipient_invalidates_approval(self) -> None:
        workflow = make_workflow()
        plan_a = make_plan(workflow, make_contact())
        approve_outreach(self.service, workflow, plan_a)
        plan_b = build_outreach_plan(
            workflow,
            contact=make_contact(email="someone-else@acme.com"),
            channel="email",
            job_title="Data Engineer",
            company="Acme",
            attachment_digest=RESUME_DIGEST,
        )
        transport = FakeTransport()
        result = self._executor(transport).execute(plan_b, send=False)
        self.assertEqual(result.status, STATUS_BLOCKED)
        self.assertEqual(transport.calls, [])

    def test_stale_approval_for_edited_draft_is_rejected(self) -> None:
        workflow = make_workflow()
        plan_a = make_plan(workflow, make_contact())
        approve_outreach(self.service, workflow, plan_a)
        # An edit produces a new draft digest; the old approval no longer binds.
        edited = make_plan(workflow, make_contact())
        edited = edited.model_copy(update={"body": edited.body + " (edited)", "draft_digest": "sha256:edited"})
        transport = FakeTransport()
        result = self._executor(transport).execute(edited, send=False)
        self.assertEqual(result.status, STATUS_BLOCKED)

    def test_send_without_active_grant_requires_human_input(self) -> None:
        workflow = make_workflow()
        plan = make_plan(workflow, make_contact())
        approve_outreach(self.service, workflow, plan)
        self.service.revoke_grants("appr-out-1", reason="test")
        transport = FakeTransport()
        result = self._executor(transport).execute(plan, send=True)
        self.assertEqual(result.status, STATUS_NEEDS_INPUT)
        self.assertEqual(transport.calls, [])

    def test_unsupported_claims_veto_even_with_approval(self) -> None:
        workflow = make_workflow()
        plan = make_plan(workflow, make_contact())
        approve_outreach(self.service, workflow, plan)
        # C1 (W3): unsupported *flags* no longer veto; safety blocks do.
        claim_report = ClaimReport(resume_version_id="res-1", unsupported_count=1)
        transport = FakeTransport()
        result = self._executor(transport).execute(plan, send=False, claim_report=claim_report)
        self.assertNotEqual(result.status, STATUS_BLOCKED)
        flagged_calls = len(transport.calls)  # drafting proceeds under flags
        blocked_report = ClaimReport(resume_version_id="res-1", unsupported_count=1, safety_blocks_count=1)
        result_blocked = self._executor(transport).execute(plan, send=False, claim_report=blocked_report)
        self.assertEqual(result_blocked.status, STATUS_BLOCKED)
        # The blocked run added nothing new, and nothing was ever sent.
        self.assertEqual(len(transport.calls), flagged_calls)
        self.assertTrue(all(name != "send" for name, _payload in transport.calls))

    def test_replay_does_not_duplicate_send(self) -> None:
        workflow = make_workflow()
        plan = make_plan(workflow, make_contact())
        approve_outreach(self.service, workflow, plan)
        transport = FakeTransport()
        executor = self._executor(transport)
        self.assertEqual(executor.execute(plan, send=True).status, STATUS_SENT)
        replay = executor.execute(plan, send=True)
        self.assertEqual(replay.status, STATUS_SENT)
        self.assertEqual([call[0] for call in transport.calls], ["send"])

    def test_unknown_send_outcome_reconciles(self) -> None:
        workflow = make_workflow()
        plan = make_plan(workflow, make_contact())
        approve_outreach(self.service, workflow, plan)
        transport = FakeTransport(send={"status": "timeout", "reason": "no confirmation"})
        executor = self._executor(transport)
        result = executor.execute(plan, send=True)
        self.assertEqual(result.status, STATUS_RECONCILING)
        replay = executor.execute(plan, send=True)
        self.assertEqual(replay.status, STATUS_RECONCILING)
        self.assertEqual([call[0] for call in transport.calls], ["send"])

    def test_ui_mode_sends_zero_telegram(self) -> None:
        workflow = make_workflow(ExecutionMode.UI)
        plan = make_plan(workflow, make_contact())
        approve_outreach(self.service, workflow, plan)
        transport = FakeTransport()
        with patch("notifications.gmail_drafts.GmailDraftClient") as notify:
            self._executor(transport).execute(plan, send=False)
            self._executor(transport).execute(plan, send=True)
            self.assertFalse(notify.called)
        self.assertEqual(self.store.list_outbox(), [])

    def test_send_outcome_is_recorded(self) -> None:
        workflow = make_workflow(ExecutionMode.UI)
        plan = make_plan(workflow, make_contact())
        approve_outreach(self.service, workflow, plan)
        result = self._executor(FakeTransport()).execute(plan, send=True)
        with self.store.transaction() as conn:
            row = conn.execute("SELECT status, provider_message_id FROM outreach_sends WHERE plan_id = ?", (plan.plan_id,)).fetchone()
        self.assertEqual(row["status"], "sent")
        self.assertEqual(row["provider_message_id"], "msg-123")
        self.assertEqual(result.provider_message_id, "msg-123")


class PolicyEngineOutreachTests(unittest.TestCase):
    def test_outreach_grant_actions_constant(self) -> None:
        from workflow.policy import OUTREACH_GRANT_ACTIONS

        self.assertIn("send_outreach", OUTREACH_GRANT_ACTIONS)


if __name__ == "__main__":
    unittest.main()

"""Application flow tests — merged from test_phase3_answer_resolver.py,
test_phase3_application_plan.py, and test_phase3_browser_smoke.py (doc 06
§6.0 W10 merge). Behavioral names; every assertion preserved verbatim.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from agents.answer_resolver import (
    AnswerMetadata,
    AnswerResolver,
    ResolutionStatus,
    canonical_key_for_question,
    normalize_question,
    save_answer_metadata,
    save_question_mapping,
)
from db.workflow_store import WorkflowStore
from workflow.browser_models import BrowserField, OptionItem
from workflow.domain import CandidateProfile

# Plan-test imports (from test_phase3_application_plan.py)
import tempfile
import unittest
from pathlib import Path
from agents.answer_resolver import AnswerResolver, ResolutionStatus
from db.workflow_store import WorkflowStore
from workflow.application_plan_builder import ApplicationPlanBuilder, canonical_plan_payload, plan_digest_for_payload
from workflow.application_questions import ApplicationQuestionError, ApplicationQuestionService
from workflow.browser_models import BrowserField, OptionItem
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
from workflow.approval_service import ApprovalService, OUTCOME_RESOLVED
from workflow.application_executor import ApplicationExecutor, _plan_payload
from workflow.application_control import request_submit_approval
from workflow.previews import application_plan_review

# Browser-smoke imports (from test_phase3_browser_smoke.py)
import tempfile
import unittest
from pathlib import Path
from agents.answer_resolver import AnswerResolver
from agents.application_browser import ApplicationBrowserAgent, ResolverAnswerProvider, STATUS_NEEDS_INPUT, STATUS_READY
from db.workflow_store import WorkflowStore
from test_application_browser_agent import FakeTransport, _field
from workflow.application_plan_builder import ApplicationPlanBuilder
from workflow.application_questions import ApplicationQuestionService
from workflow.browser_bridge import BrowserBridge
from workflow.domain import CandidateProfile, ExecutionMode, InitiatorSource, TargetCountry, WorkflowInitiator, WorkflowState


def profile(**answers) -> CandidateProfile:
    return CandidateProfile(
        profile_id="prof-p3",
        profile_version=3,
        full_name="Alex Doe",
        emails=["alex@example.com"],
        phones=["+1 555 0100"],
        approved_application_answers=dict(answers),
    )


def field(label: str, *, control: str = "textbox", required: bool = True, options: list[str] | None = None) -> BrowserField:
    return BrowserField(
        field_id="f_" + normalize_question(label).replace(" ", "_"),
        label=label,
        control=control,
        required=required,
        options=[OptionItem(label=o, value=o) for o in (options or [])],
    )


class AnswerResolverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.store = WorkflowStore(Path(self.tmp.name) / "wf.db")

    def test_known_personal_details_resolve_from_profile(self) -> None:
        resolver = AnswerResolver(profile())
        self.assertEqual(resolver.resolve_field(field("First name")).answer, "Alex")
        self.assertEqual(resolver.resolve_field(field("Last name")).answer, "Doe")
        self.assertEqual(resolver.resolve_field(field("Email address")).answer, "alex@example.com")

    def test_sponsorship_variants_map_to_same_key(self) -> None:
        questions = [
            "Will you now or in the future require sponsorship?",
            "Will you require visa sponsorship at any point?",
            "Do you anticipate requiring immigration assistance during employment?",
            "Do you need sponsorship to work in the United States?",
            "Is sponsorship required for this role?",
            "Note: sponsorship may be considered for exceptional candidates — does this apply to you?",
        ]
        self.assertEqual({canonical_key_for_question(q)[0] for q in questions}, {"future_sponsorship"})

    def test_eligible_to_work_wordings_map_to_current_work_authorization(self) -> None:
        questions = [
            "Are you legally authorized to work in the United States?",
            "Are you eligible to work in the United States?",
            "Will you be allowed to work in the UK?",
            "Are you permitted to work in this country?",
        ]
        self.assertEqual({canonical_key_for_question(q)[0] for q in questions}, {"current_work_authorization"})

    def test_how_heard_wordings_map_to_how_heard(self) -> None:
        # Live Pax8 (2026-10-17, R-102283): "How Did You Hear About Us?*" was
        # unmapped, so the approved vault answer never reached the matcher.
        questions = [
            "How Did You Hear About Us?*",
            "How Heard",
            "Where did you hear about this job?",
            "How did you find out about this opportunity?",
            "Referral Source",
        ]
        self.assertEqual({canonical_key_for_question(q)[0] for q in questions}, {"how_heard"})

    def test_bare_linkedin_label_stays_url_not_source(self) -> None:
        self.assertEqual(canonical_key_for_question("LinkedIn")[0], "linkedin_url")
        self.assertEqual(canonical_key_for_question("LinkedIn Profile URL")[0], "linkedin_url")

    def test_hear_question_with_example_links_abstains(self) -> None:
        # Source wording plus a bare source example matches two keys within
        # the ambiguity band: the card must stay manual, never guess.
        key, _, source = canonical_key_for_question("How did you hear about us? LinkedIn profile")
        self.assertEqual((key, source), ("", "ambiguous"))

    def test_country_phone_code_is_its_own_key(self) -> None:
        # Live Pax8 (2026-10-17, R-102283): "Country Phone Code*" matched
        # both the country and phone aliases and collapsed to ambiguous. It
        # is the dialing-code picker — never the country dropdown nor the
        # phone number.
        questions = [
            "Country Phone Code*",
            "Country Phone Code",
            "Dialing Code",
        ]
        self.assertEqual({canonical_key_for_question(q)[0] for q in questions}, {"country_phone_code"})
        self.assertEqual(canonical_key_for_question("Phone Number*")[0], "phone")
        self.assertEqual(canonical_key_for_question("Country*")[0], "country")

    def test_ever_worked_here_is_always_no(self) -> None:
        # Operator standing instruction (2026-10-17): ever-worked-here wording
        # resolves No for any tenant — it must never become a manual card,
        # and must never inherit a coincidental key (Pax8's wording contains
        # "work email", which previously misclassified it as email).
        resolver = AnswerResolver(profile())
        pax8 = resolver.resolve_field(field(
            "Have you ever worked with Pax8 Inc. or any of its affiliates? "
            "If so, please provide your last manager and work email.",
            control="radio", options=["Yes", "No"]))
        self.assertIs(pax8.status, ResolutionStatus.RESOLVED)
        self.assertEqual(pax8.answer, "No")
        self.assertEqual(pax8.canonical_key, "prior_employment")
        acme = resolver.resolve_field(field(
            "Have you ever worked for Acme before?",
            control="select", options=["Yes", "No"]))
        self.assertIs(acme.status, ResolutionStatus.RESOLVED)
        self.assertEqual(acme.answer, "No")
        former = resolver.resolve_field(field(
            "Are you a former employee?", control="radio", options=["Yes", "No"]))
        self.assertIs(former.status, ResolutionStatus.RESOLVED)
        self.assertEqual(former.answer, "No")

    def test_ever_worked_guard_keeps_tenure_wording(self) -> None:
        # Skill-tenure wording contains "ever worked with" but asks about a
        # skill, not an employer — it must stay on its normal path.
        res = AnswerResolver(profile()).resolve_field(field("How many years have you ever worked with Python?"))
        self.assertNotEqual(res.canonical_key, "prior_employment")

    def test_phone_extension_is_never_the_phone_answer(self) -> None:
        # Live Allstate (2026-10-05, Astra-G2): "Phone Extension" canonicalized
        # to "phone", so the walk wrote the mobile number into the extension
        # while the real Phone Number* stayed empty. The extension is its own
        # category with no profile answer.
        self.assertEqual(canonical_key_for_question("Phone Extension")[0], "phone_extension")
        self.assertEqual(canonical_key_for_question("Telephone Extension")[0], "phone_extension")
        self.assertEqual(canonical_key_for_question("Ext")[0], "")
        self.assertEqual(canonical_key_for_question("Phone Number*")[0], "phone")
        self.assertEqual(canonical_key_for_question("Mobile Number")[0], "phone")
        self.assertEqual(canonical_key_for_question("Cell Phone")[0], "phone")
        resolver = AnswerResolver(profile())
        extension = resolver.resolve_field(field("Phone Extension", required=False))
        self.assertIsNot(extension.status, ResolutionStatus.RESOLVED)
        self.assertIsNone(extension.answer)
        number = resolver.resolve_field(field("Phone Number*"))
        self.assertIs(number.status, ResolutionStatus.RESOLVED)
        self.assertEqual(number.answer, "+1 555 0100")

    def test_sensitive_question_requires_approved_safe_answer(self) -> None:
        prof = profile(future_sponsorship="Yes")
        save_answer_metadata(
            self.store,
            prof.profile_id,
            AnswerMetadata(canonical_key="future_sponsorship", user_approved=False, safe_for_auto_use=True),
        )
        res = AnswerResolver(prof, store=self.store, country_code='US').resolve_field(field("Will you require visa sponsorship?", control="radio", options=["Yes", "No"]))
        self.assertEqual(res.status, ResolutionStatus.NEEDS_INPUT)
        self.assertIn("not user-approved", res.reason)

    def test_sponsorship_hedge_fills_free_text_but_not_yes_no_selects(self) -> None:
        """'Sponsorship may be considered' (owner-authored vault data) fills a
        free-text sponsorship question verbatim — while a fixed Yes/No select
        still goes to Needs Input: the machine never picks an eligibility
        option, the hedge is only ever prose the owner wrote."""
        from src.agents.answer_vault import VaultAnswer, save_vault_answers

        save_vault_answers(self.store, [VaultAnswer(canonical_key="future_sponsorship", answer="Sponsorship may be considered")])
        resolver = AnswerResolver(profile(), store=self.store, country_code="US")
        free_text = resolver.resolve_field(field("If sponsorship may be considered, describe your situation.", control="textarea"))
        self.assertEqual(free_text.status, ResolutionStatus.RESOLVED)
        self.assertEqual(free_text.answer, "Sponsorship may be considered")
        self.assertEqual(free_text.source_reference, "answer_vault")
        self.assertTrue(free_text.sensitive)
        yes_no = resolver.resolve_field(field("Will you now or in the future require sponsorship?", control="select", options=["Yes", "No"]))
        self.assertEqual(yes_no.status, ResolutionStatus.NEEDS_INPUT)

    def test_salary_without_approved_value_needs_input(self) -> None:
        res = AnswerResolver(profile()).resolve_field(field("What is your minimum compensation?"))
        self.assertEqual(res.status, ResolutionStatus.NEEDS_INPUT)
        self.assertEqual(res.canonical_key, "salary_expectation")

    def test_low_confidence_classifier_is_ambiguous(self) -> None:
        class LowConfidence:
            def classify(self, question_text, *, allowed_keys):
                return "future_sponsorship", 0.5

        res = AnswerResolver(profile(), classifier=LowConfidence()).resolve("Do you need help?")
        self.assertEqual(res.status, ResolutionStatus.AMBIGUOUS)

    def test_confirmed_mapping_is_reused(self) -> None:
        save_question_mapping(self.store, "Do you anticipate requiring immigration assistance?", "future_sponsorship")
        prof = profile(future_sponsorship="Yes")
        res = AnswerResolver(prof, store=self.store, country_code='US').resolve_field(field("Do you anticipate requiring immigration assistance?", control="radio", options=["Yes", "No"]))
        self.assertEqual(res.status, ResolutionStatus.RESOLVED)
        self.assertEqual(res.answer, "Yes")

    def test_option_mismatch_needs_input(self) -> None:
        res = AnswerResolver(profile(relocation="Maybe")).resolve_field(field("Are you willing to relocate?", control="select", options=["Yes", "No"]))
        self.assertEqual(res.status, ResolutionStatus.NEEDS_INPUT)
        self.assertIn("allowed option", res.reason)


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# Application plan / question service (from test_phase3_application_plan.py;
# its `field` helper renamed `plan_field` to avoid the resolver's `field`)
# ---------------------------------------------------------------------------

def workflow() -> WorkflowState:
    return WorkflowState(
        workflow_id="wf-p3",
        execution_mode=ExecutionMode.AUTONOMOUS,
        target_country=TargetCountry.US,
        initiator=WorkflowInitiator(source=InitiatorSource.UI),
        job_id="job-p3",
        job_revision_id="rev-p3",
        application_case_id="case-p3",
        candidate_profile_version=5,
    )


def plan_field(label: str, *, fid: str, control: str = "textbox", required: bool = True, options: list[str] | None = None) -> BrowserField:
    return BrowserField(field_id=fid, label=label, control=control, required=required, options=[OptionItem(label=o, value=o) for o in (options or [])])


class Phase3PlanTests(unittest.TestCase):
    def test_explicit_vault_demographic_enters_plan_only_with_exact_portal_option(self) -> None:
        from src.agents.answer_vault import VaultAnswer, save_vault_answers
        from src.agents.answer_resolver import QuestionResolution

        save_vault_answers(self.store, [VaultAnswer(canonical_key='gender', answer='Male', source='user_response')])
        fld = plan_field('What is your gender?', fid='f_gender', control='combobox', options=['Male', 'Female'])
        self.questions.record_resolution(
            workflow_id=self.workflow.workflow_id, plan_id='prep', field=fld,
            resolution=QuestionResolution(status=ResolutionStatus.RESOLVED, question_text=fld.label,
                                          canonical_key='gender', source='vault', sensitive=True,
                                          answer='Male', options=['Male', 'Female']),
        )
        plan = ApplicationPlanBuilder(self.store).build(
            self.workflow, apply_url='https://other.wd5.myworkdayjobs.com/jobs/1',
            resume_artifact_id=self.artifact_id, profile=self.profile,
        )
        self.assertEqual(plan.prepared_fields[0].answer, 'Male')
        self.assertFalse(plan.unresolved_questions)

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.store = WorkflowStore(Path(self.tmp.name) / "wf.db")
        self.workflow = workflow()
        self.store.ensure_case(self.workflow)
        self.questions = ApplicationQuestionService(self.store)
        self.profile = CandidateProfile(
            profile_id="prof-p3",
            profile_version=5,
            full_name="Alex Doe",
            emails=["alex@example.com"],
            approved_application_answers={"future_sponsorship": "Yes", "sponsorship_type": "H-1B", "relocation": "Yes"},
        )
        self.resume_path = Path(self.tmp.name) / "resume.pdf"
        self.resume_path.write_bytes(b"%PDF-1.4\nphase3\n")
        self.artifact_id = self.store.record_artifact(
            self.workflow.workflow_id,
            "resume_pdf",
            digest="sha256:resume-p3",
            ref=str(self.resume_path),
        )

    def _record(self, label: str, fid: str, value_key: str | None = None, *, required: bool = True, options: list[str] | None = None) -> str:
        fld = plan_field(label, fid=fid, control="radio" if options else "textbox", required=required, options=options)
        resolver = AnswerResolver(self.profile, country_code='US')
        res = resolver.resolve_field(fld)
        self.assertEqual(res.status, ResolutionStatus.RESOLVED)
        return self.questions.record_resolution(workflow_id=self.workflow.workflow_id, plan_id="prep", field=fld, resolution=res)

    def test_human_answer_service_validates_stale_duplicate_and_options(self) -> None:
        fld = plan_field("What type of sponsorship?", fid="f_sptype", control="select", options=["H-1B", "Other"])
        res = AnswerResolver(CandidateProfile(profile_id="prof", approved_application_answers={})).resolve_field(fld)
        qid = self.questions.record_resolution(workflow_id=self.workflow.workflow_id, plan_id="prep", field=fld, resolution=res)

        with self.assertRaises(ApplicationQuestionError):
            self.questions.resolve_question(qid, "TN", workflow_id=self.workflow.workflow_id, canonical_key="sponsorship_type")
        out = self.questions.resolve_question(qid, "H-1B", workflow_id=self.workflow.workflow_id, canonical_key="sponsorship_type")
        self.assertEqual(out["status"], "resolved")
        self.assertEqual(self.questions.resolve_question(qid, "H-1B", workflow_id=self.workflow.workflow_id)["status"], "duplicate")
        with self.assertRaises(ApplicationQuestionError):
            self.questions.resolve_question(qid, "Other", workflow_id=self.workflow.workflow_id)

    def test_multiselect_requires_allowed_options_and_preserves_all_choices(self) -> None:
        fld = plan_field("Preferred technologies", fid="techs", control="multiselect", options=["Python", "SQL", "Spark"])
        from agents.answer_resolver import QuestionResolution
        qid = self.questions.record_resolution(
            workflow_id=self.workflow.workflow_id, plan_id="prep", field=fld,
            resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT, question_text=fld.label, source="resolver", options=["Python", "SQL", "Spark"]),
        )
        with self.assertRaises(ApplicationQuestionError):
            self.questions.resolve_question(qid, ["Python", "Unlisted"], workflow_id=self.workflow.workflow_id)
        self.assertEqual(
            self.questions.resolve_question(qid, ["Python", "Spark"], workflow_id=self.workflow.workflow_id)["status"],
            "resolved",
        )
        plan = ApplicationPlanBuilder(self.store).build(
            self.workflow, apply_url="https://jobs.example.com/apply/1", resume_artifact_id=self.artifact_id,
        )
        self.assertEqual(_plan_payload(plan)["prepared_fields"][0]["answer"], ["Python", "Spark"])

    def test_plan_digest_version_and_review(self) -> None:
        self._record("First name", "f_first")
        self._record("Email address", "f_email")
        self._record("Will you now or in the future require sponsorship?", "f_sp", options=["Yes", "No"])

        builder = ApplicationPlanBuilder(self.store)
        plan1 = builder.build(self.workflow, apply_url="https://jobs.example.com/apply/1", resume_artifact_id=self.artifact_id, profile=self.profile, browser_context={"resume_field_id": "f_resume"})
        self.assertEqual(plan1.plan_version, 1)
        self.assertTrue(plan1.plan_digest.startswith("sha256:"))
        self.assertEqual(plan_digest_for_payload(canonical_plan_payload(plan1)), plan1.plan_digest)
        review = application_plan_review(plan1, company="Acme", role="Engineer")
        self.assertTrue(review["submission_ready"])
        self.assertEqual(review["unresolved_count"], 0)
        self.assertEqual(review["company"], "Acme")

        # A material answer change creates a new version and digest.
        qid = self._record("Are you willing to relocate?", "f_reloc", options=["Yes", "No"])
        row = self.questions.get_question(qid)
        self.assertIsNotNone(row)
        with self.store.transaction() as conn:
            conn.execute("UPDATE application_questions SET answer_value_json = ?, updated_at = 'later' WHERE question_id = ?", ('"No"', qid))
        plan2 = builder.build(self.workflow, apply_url="https://jobs.example.com/apply/1", resume_artifact_id=self.artifact_id, profile=self.profile)
        self.assertEqual(plan2.plan_version, 2)
        self.assertNotEqual(plan1.plan_digest, plan2.plan_digest)

    def test_executor_receives_persisted_resume_and_approved_fields(self) -> None:
        self._record("Email address", "f_email")
        plan = ApplicationPlanBuilder(self.store).build(
            self.workflow, apply_url="https://jobs.example.com/apply/1",
            resume_artifact_id=self.artifact_id, profile=self.profile,
        )
        persisted = ApplicationPlanBuilder(self.store).get_plan(plan.plan_id)
        payload = _plan_payload(persisted)
        self.assertEqual(payload["resume_path"], str(self.resume_path))
        self.assertEqual(payload["prepared_fields"][0]["answer"], "alex@example.com")

    def test_required_structured_answer_does_not_become_object_string(self) -> None:
        fld = plan_field("Are you legally work authorized?", fid="authorization", control="select", options=["Yes", "No"])
        from agents.answer_resolver import QuestionResolution
        self.questions.record_resolution(
            workflow_id=self.workflow.workflow_id, plan_id="prep", field=fld,
            resolution=QuestionResolution(
                status=ResolutionStatus.RESOLVED, question_text=fld.label,
                canonical_key="current_work_authorization", source="candidate_profile",
                answer={"other": "unknown"},
            ),
        )
        plan = ApplicationPlanBuilder(self.store).build(
            self.workflow, apply_url="https://jobs.example.com/apply/1",
            resume_artifact_id=self.artifact_id, profile=self.profile,
        )
        self.assertEqual(len(plan.unresolved_questions), 1)
        self.assertNotIn("[object Object]", str(plan.answers))

    def test_old_plan_with_object_answer_cannot_request_submit_approval(self) -> None:
        self._record("Email address", "f_email")
        builder = ApplicationPlanBuilder(self.store)
        plan = builder.build(self.workflow, apply_url="https://jobs.example.com/apply/1", resume_artifact_id=self.artifact_id)
        old_field = {**plan.prepared_fields[0].model_dump(), "answer": {"protected": True}}
        old_plan = plan.model_copy(update={"prepared_fields": [old_field]})
        builder.persist(old_plan)
        status, payload = request_submit_approval(self.store, ApprovalService(self.store), plan.plan_id)
        self.assertEqual(status, 409)
        self.assertIn("invalid answer", payload["error"])

    def test_plan_with_unresolved_required_question_not_ready(self) -> None:
        fld = plan_field("Expected salary", fid="f_salary", required=True)
        res = AnswerResolver(self.profile).resolve_field(fld)
        self.questions.record_resolution(workflow_id=self.workflow.workflow_id, plan_id="prep", field=fld, resolution=res)
        plan = ApplicationPlanBuilder(self.store).build(self.workflow, apply_url="https://jobs.example.com/apply/2", resume_artifact_id=self.artifact_id)
        self.assertTrue(plan.unresolved_questions)
        self.assertFalse(application_plan_review(plan)["submission_ready"])

    def test_application_submit_approval_must_match_plan_digest(self) -> None:
        self._record("Email address", "f_email")
        from s5_test_support import bind_legacy_fixture,observed_plan
        self.artifact_id=bind_legacy_fixture(self.store,self.workflow,self.resume_path)
        plan = ApplicationPlanBuilder(self.store).build(self.workflow, apply_url="https://jobs.example.com/apply/3", resume_artifact_id=self.artifact_id)
        plan=observed_plan(self.store,plan)
        service = ApprovalService(self.store)
        req = ApprovalRequest(
            approval_id="appr-submit-p3",
            workflow_id=self.workflow.workflow_id,
            job_id=self.workflow.job_id,
            application_case_id=self.workflow.application_case_id,
            approval_type=ApprovalType.APPLICATION_SUBMIT,
            execution_mode=self.workflow.execution_mode,
            target_country=self.workflow.target_country,
            requested_action=plan.plan_digest,
            context=ApprovalContext(summary="submit", artifact_digest=plan.plan_digest),
        )
        service.create_request(req)
        outcome = service.resolve(req.approval_id, ApprovalAction.APPROVE, actor_id="tester")
        self.assertEqual(outcome.status, OUTCOME_RESOLVED)
        executor = ApplicationExecutor(store=self.store, approval_service=service, profile=self.profile)
        decision = executor.authorize(plan)
        self.assertTrue(decision.allowed, decision.reason)
        stale = plan.model_copy(update={"plan_digest": "sha256:changed"})
        self.assertFalse(executor.authorize(stale).allowed)


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# Browser smoke (from test_phase3_browser_smoke.py)
# ---------------------------------------------------------------------------

class Phase3BrowserSmoke(unittest.TestCase):
    def test_conditional_needs_input_resume_upload_plan_no_submit_and_reopen(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        store = WorkflowStore(Path(tmp.name) / "wf.db")
        workflow = WorkflowState(
            workflow_id="wf-smoke-p3",
            execution_mode=ExecutionMode.AUTONOMOUS,
            target_country=TargetCountry.US,
            initiator=WorkflowInitiator(source=InitiatorSource.UI),
            job_id="job-smoke-p3",
            job_revision_id="rev-smoke-p3",
            application_case_id="case-smoke-p3",
        )
        store.ensure_case(workflow)
        resume_path = Path(tmp.name) / "resume.pdf"
        resume_path.write_bytes(b"%PDF-1.4\nsmoke\n")
        artifact_id = store.record_artifact(workflow.workflow_id, "resume_pdf", digest="sha256:smoke-resume", ref=str(resume_path))
        question_service = ApplicationQuestionService(store)
        pages = [
            {"fp": "p1", "headings": ["Application"], "buttons": ["Continue"],
             "fields": [_field("f_first", "First name", "textbox", required=True),
                        _field("f_last", "Last name", "textbox", required=True),
                        _field("f_email", "Email", "textbox", required=True),
                        _field("f_sp", "Will you now or in the future require sponsorship?", "radio", required=True,
                               options=[{"value": "Yes", "label": "Yes"}, {"value": "No", "label": "No"}])],
             "reveal": ("f_sp", 1)},
            {"fp": "p2", "headings": ["Application"], "buttons": ["Continue"],
             "fields": [_field("f_type", "What type of sponsorship will you require?", "select", required=True,
                               options=[{"value": "H-1B", "label": "H-1B"}, {"value": "Other", "label": "Other"}]),
                        _field("f_resume", "Resume", "file_upload", required=True)]},
            {"fp": "p3", "headings": ["Review"], "buttons": ["Submit application"], "fields": []},
        ]
        transport = FakeTransport(pages)
        profile = CandidateProfile(
            profile_id="prof-smoke-p3",
            full_name="Alex Doe",
            emails=["alex@example.com"],
            approved_application_answers={"future_sponsorship": "Yes"},
        )

        provider = ResolverAnswerProvider(AnswerResolver(profile, country_code='US'), question_service=question_service, workflow_id=workflow.workflow_id, plan_id="prep", resume_path=str(resume_path))
        first = ApplicationBrowserAgent(BrowserBridge(transport=transport), provider).prepare("http://mock/apply")
        self.assertEqual(first.status, STATUS_NEEDS_INPUT)
        pending = question_service.list_questions(workflow.workflow_id, status="needs_input")
        self.assertEqual(len(pending), 1)
        self.assertIn("sponsorship", pending[0]["question"].lower())

        question_service.resolve_question(pending[0]["question_id"], "H-1B", workflow_id=workflow.workflow_id, canonical_key="sponsorship_type")
        updated_profile = profile.model_copy(update={"approved_application_answers": {**profile.approved_application_answers, "sponsorship_type": "H-1B"}})
        second_provider = ResolverAnswerProvider(AnswerResolver(updated_profile, store=store, country_code='US'), question_service=question_service, workflow_id=workflow.workflow_id, plan_id="prep", resume_path=str(resume_path))
        second = ApplicationBrowserAgent(BrowserBridge(transport=transport), second_provider).prepare("http://mock/apply")
        self.assertEqual(second.status, STATUS_READY)
        self.assertFalse(second.submitted)
        self.assertEqual(transport.submit_attempts, 0)
        self.assertIn("f_resume", transport.values)

        plan = ApplicationPlanBuilder(store).build(workflow, apply_url="https://jobs.example.com/smoke", resume_artifact_id=artifact_id, profile=updated_profile, browser_context={"resume_field_id": "f_resume"})
        self.assertEqual(plan.plan_version, 1)
        self.assertTrue(plan.plan_digest.startswith("sha256:"))
        self.assertFalse(plan.unresolved_questions)
        reopened = WorkflowStore(Path(tmp.name) / "wf.db")
        self.assertEqual(len(ApplicationQuestionService(reopened).list_questions(workflow.workflow_id, status="resolved")), 5)
        self.assertIsNotNone(ApplicationPlanBuilder(reopened).latest_plan(workflow.workflow_id))


class CountryOptionMatchTests(unittest.TestCase):
    def test_united_states_matches_portal_option_name(self) -> None:
        from agents.answer_resolver import _coerce_to_option

        options = ["Canada", "Germany", "United States of America"]
        self.assertEqual(_coerce_to_option("United States", options, "country"), "United States of America")
        self.assertEqual(_coerce_to_option("USA", options, "country"), "United States of America")

    def test_other_countries_match_their_own_option(self) -> None:
        from agents.answer_resolver import _coerce_to_option

        options = ["Germany", "Netherlands", "United States of America"]
        self.assertEqual(_coerce_to_option("Germany", options, "country"), "Germany")
        self.assertEqual(_coerce_to_option("The Netherlands", options, "country"), "Netherlands")

    def test_alias_only_applies_to_country_key(self) -> None:
        from agents.answer_resolver import _coerce_to_option

        options = ["Canada", "United States of America"]
        self.assertEqual(_coerce_to_option("United States", options, "city"), "United States")

    def test_unmatched_country_is_returned_unchanged_for_rejection(self) -> None:
        from agents.answer_resolver import _coerce_to_option

        self.assertEqual(_coerce_to_option("Atlantis", ["Canada"], "country"), "Atlantis")


class HowHeardSourceMatchTests(unittest.TestCase):
    def test_linkedin_matches_tenant_subsection_label(self) -> None:
        from agents.answer_resolver import _coerce_to_option

        self.assertEqual(
            _coerce_to_option("LinkedIn", ["Careers Page", "Social Media - LinkedIn"], "how_heard"),
            "Social Media - LinkedIn",
        )
        self.assertEqual(
            _coerce_to_option("LinkedIn", ["LinkedIn", "Employee Referral"], "how_heard"),
            "LinkedIn",
        )

    def test_linkedin_matches_despite_spacing_and_dashes(self) -> None:
        from agents.answer_resolver import _coerce_to_option

        self.assertEqual(
            _coerce_to_option("Linked In", ["Job Board – LinkedIn", "Campus Event"], "how_heard"),
            "Job Board – LinkedIn",
        )

    def test_two_linkedin_options_abstain_to_manual(self) -> None:
        from agents.answer_resolver import _coerce_to_option

        options = ["LinkedIn", "LinkedIn Talent Connect"]
        self.assertEqual(_coerce_to_option("LinkedIn", options, "how_heard"), "LinkedIn")

    def test_no_linkedin_option_never_falls_back_to_website(self) -> None:
        from agents.answer_resolver import _coerce_to_option

        options = ["Careers Page", "Employee Referral"]
        self.assertEqual(_coerce_to_option("LinkedIn", options, "how_heard"), "LinkedIn")

    def test_match_only_applies_to_how_heard_key(self) -> None:
        from agents.answer_resolver import _coerce_to_option

        options = ["Careers Page", "Social Media - LinkedIn"]
        self.assertEqual(
            _coerce_to_option("LinkedIn", options, "city"),
            "LinkedIn",
        )

    def test_approved_vault_answer_resolves_to_tenant_option_label(self) -> None:
        # End to end through the resolver: mapped key + approved profile
        # answer + observed tenant options -> the exact tenant label.
        resolver = AnswerResolver(profile(how_heard="LinkedIn"))
        resolved = resolver.resolve_field(
            field("How Did You Hear About Us?*",
                  control="select",
                  options=["Careers Page", "Social Media - LinkedIn"])
        )
        self.assertIs(resolved.status, ResolutionStatus.RESOLVED)
        self.assertEqual(resolved.answer, "Social Media - LinkedIn")

    def test_short_value_never_matches(self) -> None:
        from agents.answer_resolver import _coerce_to_option

        self.assertEqual(_coerce_to_option("Ad", ["Ad Board", "Campus"], "how_heard"), "Ad")


if __name__ == "__main__":
    unittest.main()

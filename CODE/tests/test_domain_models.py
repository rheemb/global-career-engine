"""Phase 1 tests for versioned domain and workflow-state contracts.

Port of layoff-pilot/tests/test_domain_models.py with imports retargeted to the
new namespace. Hermetic: no network, no filesystem writes, no models, no
Telegram. Validates construction rules, round-trip serialization, and the
backward-compatible bridge in ``workflow.compat``.
"""

from __future__ import annotations

import unittest

from pydantic import ValidationError

import workflow.compat as types
from workflow.domain import (
    SCHEMA_VERSION,
    AlignmentComponent,
    ApprovalAction,
    ApprovalContext,
    ApprovalRequest,
    ApprovalResolution,
    ApprovalStatus,
    ApprovalType,
    CandidateEvidence,
    CandidateMatch,
    CandidateProfile,
    ClaimReport,
    ClaimSupportStatus,
    ContactReference,
    EducationEntry,
    EmploymentEntry,
    ErrorCategory,
    EvidenceMetric,
    EvidenceVerificationStatus,
    ExecutionGrant,
    ExecutionMode,
    InitiatorSource,
    JDAnalysis,
    JDExtractionContent,
    JDExtractionDiagnostic,
    JDExtractionMethod,
    JDExtractionResult,
    JDExtractionSource,
    JDExtractionStatus,
    JDRequirement,
    JevDecisionKind,
    JevDecisionRecord,
    MatchStatus,
    OutreachResult,
    OutreachVersion,
    PolicyResult,
    ProjectEntry,
    RequirementKind,
    RequirementMatch,
    ResumeClaim,
    ResumeJDAlignmentReport,
    ResumeKind,
    ResumeVersion,
    TargetCountry,
    WorkflowError,
    WorkflowInitiator,
    WorkflowState,
    WorkflowStatus,
    new_id,
    target_country_for_destination,
    utc_now,
)


def make_extraction(status: JDExtractionStatus = JDExtractionStatus.SUCCESS) -> JDExtractionResult:
    return JDExtractionResult(
        status=status,
        source=JDExtractionSource(
            original_url="https://jobs.ashbyhq.com/base-power/e0c632cd-2375-4e0f-8a9f-11dbb820e885",
            resolved_url="https://jobs.ashbyhq.com/base-power/e0c632cd-2375-4e0f-8a9f-11dbb820e885",
            ats="ashby",
            board_slug="base-power",
            external_job_id="e0c632cd-2375-4e0f-8a9f-11dbb820e885",
        ),
        content=JDExtractionContent(
            title="Data Engineer",
            company="Base Power Company",
            location="Austin, TX",
            plain_text="We process data from across the entire company...",
        ),
        confidence=0.9,
        method=JDExtractionMethod.JSON_LD,
    )


class EnumAndMappingTests(unittest.TestCase):
    def test_execution_mode_values(self) -> None:
        self.assertEqual(ExecutionMode.AUTONOMOUS.value, "AUTONOMOUS")
        self.assertEqual(ExecutionMode.UI.value, "UI")
        self.assertIsInstance(ExecutionMode.UI, str)

    def test_invalid_execution_mode_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            WorkflowState(
                workflow_id="wf-1",
                execution_mode="TELEPATHY",  # type: ignore[arg-type]
                target_country=TargetCountry.US,
                initiator=WorkflowInitiator(source=InitiatorSource.UI),
            )

    def test_target_country_mapping_us(self) -> None:
        self.assertEqual(target_country_for_destination("us"), TargetCountry.US)
        self.assertEqual(target_country_for_destination("United States"), TargetCountry.US)

    def test_target_country_mapping_eu_members(self) -> None:
        for code in ("de", "ie", "nl", "fr", "EU", "europe"):
            self.assertEqual(target_country_for_destination(code), TargetCountry.EU)

    def test_target_country_mapping_ambiguous_returns_none(self) -> None:
        # GB must NOT be silently treated as the EU template region (decision D6).
        for code in ("gb", "ch", "", "mars"):
            self.assertIsNone(target_country_for_destination(code))


class IdAndEnumValidationTests(unittest.TestCase):
    def test_new_id_is_prefixed_and_unique(self) -> None:
        a, b = new_id("x"), new_id("x")
        self.assertTrue(a.startswith("x_"))
        self.assertNotEqual(a, b)

    def test_workflow_id_must_be_non_empty(self) -> None:
        with self.assertRaises(ValidationError):
            WorkflowState(
                workflow_id="   ",
                execution_mode=ExecutionMode.UI,
                target_country=TargetCountry.US,
                initiator=WorkflowInitiator(source=InitiatorSource.UI),
            )

    def test_extra_fields_forbidden(self) -> None:
        with self.assertRaises(ValidationError):
            WorkflowState(
                workflow_id="wf-1",
                execution_mode=ExecutionMode.UI,
                target_country=TargetCountry.US,
                initiator=WorkflowInitiator(source=InitiatorSource.UI),
                unexpected="nope",  # type: ignore[call-arg]
            )

    def test_revision_must_be_at_least_one(self) -> None:
        with self.assertRaises(ValidationError):
            ApprovalRequest(
                workflow_id="wf-1",
                approval_type=ApprovalType.RESUME,
                execution_mode=ExecutionMode.UI,
                target_country=TargetCountry.US,
                requested_action="approve resume",
                request_revision=0,
            )


class JDTests(unittest.TestCase):
    def test_success_requires_plain_text(self) -> None:
        with self.assertRaises(ValidationError):
            JDExtractionResult(
                status=JDExtractionStatus.SUCCESS,
                source=JDExtractionSource(original_url="https://example.com/job"),
                method=JDExtractionMethod.HTML,
            )

    def test_failed_status_allows_empty_content(self) -> None:
        result = JDExtractionResult(
            status=JDExtractionStatus.FAILED,
            source=JDExtractionSource(original_url="https://example.com/job"),
            method=JDExtractionMethod.HTML,
            diagnostics=[
                JDExtractionDiagnostic(
                    attempt=1,
                    method=JDExtractionMethod.HTML,
                    http_status=200,
                    reason="landing page, no JD",
                    retryable=True,
                )
            ],
        )
        self.assertEqual(result.status, JDExtractionStatus.FAILED)
        self.assertTrue(result.diagnostics[0].retryable)

    def test_confidence_bounds(self) -> None:
        with self.assertRaises(ValidationError):
            JDExtractionResult(
                status=JDExtractionStatus.FAILED,
                source=JDExtractionSource(original_url="https://example.com/job"),
                method=JDExtractionMethod.HTML,
                confidence=1.5,
            )

    def test_extraction_round_trip(self) -> None:
        original = make_extraction()
        payload = original.model_dump(mode="json")
        restored = JDExtractionResult.model_validate(payload)
        self.assertEqual(restored, original)
        restored_json = JDExtractionResult.model_validate_json(original.model_dump_json())
        self.assertEqual(restored_json, original)

    def test_analysis_requirements(self) -> None:
        analysis = JDAnalysis(
            job_revision_id="rev-1",
            summary="Backend data role",
            requirements=[
                JDRequirement(requirement_id="r1", text="5+ years data engineering", kind=RequirementKind.REQUIRED),
                JDRequirement(
                    requirement_id="r2",
                    text="Go or another compiled language is a plus",
                    kind=RequirementKind.PREFERRED,
                    is_example=True,
                ),
            ],
            skills=["python", "sql"],
            seniority="senior",
            years_experience=5,
        )
        restored = JDAnalysis.model_validate(analysis.model_dump(mode="json"))
        self.assertEqual(restored, analysis)
        self.assertTrue(restored.requirements[1].is_example)


class EvidenceAndMatchTests(unittest.TestCase):
    def test_candidate_evidence_round_trip(self) -> None:
        evidence = CandidateEvidence(
            source_document="config/resumes/us.docx",
            source_version="v1",
            source_quote="Engineered data matching pipelines",
            fact_type="responsibility",
            employer="Wells Fargo",
            metrics=[EvidenceMetric(description="runtime reduction", value="30", unit="%", baseline="previous")],
            approved_tools=["Spark"],
            approved_skills=["python", "sql"],
            verification_status=EvidenceVerificationStatus.VERIFIED,
            approved_by="candidate",
        )
        restored = CandidateEvidence.model_validate(evidence.model_dump(mode="json"))
        self.assertEqual(restored, evidence)

    def test_candidate_profile_round_trip(self) -> None:
        profile = CandidateProfile(
            full_name="Alex Doe",
            employment=[EmploymentEntry(employer="Wells Fargo", title="AVP", evidence_ids=["ev-1"])],
            education=[EducationEntry(institution="UConn", degree="MS")],
            projects=[ProjectEntry(name="RAG assistant", evidence_ids=["ev-2"])],
            skills=["python", "sql"],
            approved_application_answers={"authorized_to_work": "yes"},
        )
        restored = CandidateProfile.model_validate_json(profile.model_dump_json())
        self.assertEqual(restored, profile)

    def test_candidate_match_distinguishes_missing_and_unknown(self) -> None:
        match = CandidateMatch(
            job_revision_id="rev-1",
            entries=[
                RequirementMatch(requirement_id="r1", status=MatchStatus.STRONG, evidence_ids=["ev-1"]),
                RequirementMatch(requirement_id="r2", status=MatchStatus.MISSING),
                RequirementMatch(requirement_id="r3", status=MatchStatus.UNKNOWN),
            ],
            overall=MatchStatus.PARTIAL,
        )
        restored = CandidateMatch.model_validate(match.model_dump(mode="json"))
        self.assertEqual(restored, match)
        self.assertNotEqual(restored.entries[1].status, restored.entries[2].status)


class ResumeAndAlignmentTests(unittest.TestCase):
    def test_resume_claim_and_claim_report(self) -> None:
        claim = ResumeClaim(
            section="experience",
            text="Engineered AI-assisted data matching pipelines.",
            evidence_ids=["ev-1"],
            requirement_ids=["r1"],
            support_status=ClaimSupportStatus.SUPPORTED,
        )
        report = ClaimReport(
            resume_version_id="res-1",
            claims=[claim],
            unsupported_count=0,
            ambiguous_count=0,
        )
        self.assertFalse(report.blocks_approval)
        # C1 (W3): unsupported_count alone is a flag; only safety_blocks block.
        bad = ClaimReport(resume_version_id="res-1", claims=[claim], unsupported_count=1)
        self.assertFalse(bad.blocks_approval)
        blocked = ClaimReport(resume_version_id="res-1", claims=[claim], safety_blocks_count=1)
        self.assertTrue(blocked.blocks_approval)
        self.assertEqual(ClaimReport.model_validate(report.model_dump(mode="json")), report)

    def test_resume_version_kinds(self) -> None:
        version = ResumeVersion(
            workflow_id="wf-1",
            job_revision_id="rev-1",
            kind=ResumeKind.TAILORED,
            artifact_refs=["output/resume.html"],
            digest="sha256:abc",
        )
        restored = ResumeVersion.model_validate(version.model_dump(mode="json"))
        self.assertEqual(restored.kind, ResumeKind.TAILORED)

    def test_alignment_report_delta(self) -> None:
        report = ResumeJDAlignmentReport(
            job_revision_id="rev-1",
            components=[
                AlignmentComponent(
                    name="required_coverage",
                    numerator=6,
                    denominator=8,
                    weight=0.30,
                    score=0.75,
                )
            ],
            original_score=40.0,
            tailored_score=70.0,
            aggregate_score=70.0,
        )
        self.assertAlmostEqual(report.delta, 30.0)
        restored = ResumeJDAlignmentReport.model_validate(report.model_dump(mode="json"))
        self.assertAlmostEqual(restored.delta, 30.0)

    def test_alignment_missing_jd_is_not_evaluable(self) -> None:
        report = ResumeJDAlignmentReport(job_revision_id="rev-1", not_evaluable=True)
        self.assertIsNone(report.delta)
        self.assertTrue(report.not_evaluable)

    def test_alignment_unsupported_claims_block_approval(self) -> None:
        # C1 (W3): unsupported claims are flags; safety_blocks are the blocker.
        report = ResumeJDAlignmentReport(
            job_revision_id="rev-1",
            aggregate_score=99.0,
            unsupported_claims=["invented metric: 99%"],
        )
        self.assertFalse(report.blocks_approval)
        blocked = ResumeJDAlignmentReport(
            job_revision_id="rev-1",
            aggregate_score=99.0,
            safety_blocks=["99%"],
        )
        self.assertTrue(blocked.blocks_approval)


class ApprovalDomainTests(unittest.TestCase):
    def test_approval_request_defaults(self) -> None:
        request = ApprovalRequest(
            workflow_id="wf-1",
            approval_type=ApprovalType.RESUME,
            execution_mode=ExecutionMode.UI,
            target_country=TargetCountry.US,
            requested_action="approve tailored resume",
            context=ApprovalContext(summary="Tailored resume ready"),
        )
        self.assertEqual(request.status, ApprovalStatus.PENDING)
        self.assertEqual(
            request.available_actions,
            [ApprovalAction.APPROVE, ApprovalAction.REJECT, ApprovalAction.HOLD],
        )
        self.assertTrue(request.approval_id.startswith("appr_"))

    def test_approval_invalid_action_and_status(self) -> None:
        with self.assertRaises(ValidationError):
            ApprovalRequest(
                workflow_id="wf-1",
                approval_type="RESUME",  # type: ignore[arg-type]
                execution_mode=ExecutionMode.UI,
                target_country=TargetCountry.US,
                requested_action="x",
                status="MAYBE",  # type: ignore[arg-type]
            )

    def test_available_actions_not_empty(self) -> None:
        with self.assertRaises(ValidationError):
            ApprovalRequest(
                workflow_id="wf-1",
                approval_type=ApprovalType.OUTREACH,
                execution_mode=ExecutionMode.AUTONOMOUS,
                target_country=TargetCountry.EU,
                requested_action="send outreach",
                available_actions=[],
            )

    def test_approval_round_trip(self) -> None:
        request = ApprovalRequest(
            workflow_id="wf-1",
            job_id="job-1",
            application_case_id="case-1",
            approval_type=ApprovalType.APPLICATION,
            execution_mode=ExecutionMode.AUTONOMOUS,
            target_country=TargetCountry.EU,
            requested_action="submit application",
        )
        restored = ApprovalRequest.model_validate_json(request.model_dump_json())
        self.assertEqual(restored, request)
        self.assertEqual(restored.execution_mode, ExecutionMode.AUTONOMOUS)

    def test_execution_grant_and_resolution(self) -> None:
        grant = ExecutionGrant(approval_id="appr-1", workflow_id="wf-1", action="APPLY", artifact_digest="sha256:abc")
        self.assertTrue(grant.grant_id.startswith("grant_"))
        resolution = ApprovalResolution(approval_id="appr-1", action=ApprovalAction.APPROVE, actor_id="42")
        self.assertEqual(ApprovalResolution.model_validate(resolution.model_dump(mode="json")), resolution)


class WorkflowStateTests(unittest.TestCase):
    def _base(self, **overrides: object) -> WorkflowState:
        data: dict[str, object] = {
            "workflow_id": "wf-1",
            "execution_mode": ExecutionMode.UI,
            "target_country": TargetCountry.US,
            "destination_country_code": "us",
            "initiator": WorkflowInitiator(source=InitiatorSource.UI, actor_id="local"),
        }
        data.update(overrides)
        return WorkflowState(**data)  # type: ignore[arg-type]

    def test_thread_id_defaults_to_workflow_id(self) -> None:
        state = self._base()
        self.assertEqual(state.thread_id, "wf-1")
        self.assertEqual(state.schema_version, SCHEMA_VERSION)
        self.assertEqual(state.status, WorkflowStatus.READY)
        self.assertEqual(state.jd, None)

    def test_thread_id_mismatch_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            self._base(thread_id="other-thread")

    def test_target_country_separate_from_destination(self) -> None:
        state = self._base(target_country=TargetCountry.EU, destination_country_code="de")
        self.assertEqual(state.target_country, TargetCountry.EU)
        self.assertEqual(state.destination_country_code, "de")

    def test_workflow_state_round_trip_with_nested_refs(self) -> None:
        state = self._base(job_id="job-1", job_revision_id="rev-1", application_case_id="case-1")
        state.jd = make_extraction()
        state.jd_analysis = JDAnalysis(job_revision_id="rev-1", requirements=[
            JDRequirement(requirement_id="r1", text="Python", kind=RequirementKind.REQUIRED)
        ])
        state.candidate_match = CandidateMatch(
            job_revision_id="rev-1",
            entries=[RequirementMatch(requirement_id="r1", status=MatchStatus.STRONG, evidence_ids=["ev-1"])],
        )
        state.jev_decision = JevDecisionRecord(decision=JevDecisionKind.REQUEST_APPROVAL, confidence=0.6)
        state.policy_result = PolicyResult(decision="continue", allowed=True, requires_approval=True)
        state.resume_versions = [ResumeVersion(workflow_id="wf-1", job_revision_id="rev-1", kind=ResumeKind.TAILORED)]
        state.approval_ids = ["appr-1"]
        state.active_approval_id = "appr-1"
        state.errors = [WorkflowError(stage="EXTRACT_JD", category=ErrorCategory.EXTRACTION, retryable=True)]
        state.attempts_by_stage = {"EXTRACT_JD": 2}

        restored = WorkflowState.model_validate_json(state.model_dump_json())
        self.assertEqual(restored, state)
        self.assertEqual(restored.jd.content.title, "Data Engineer")
        self.assertEqual(restored.attempts_by_stage["EXTRACT_JD"], 2)

    def test_contact_and_outreach_refs_are_serializable(self) -> None:
        state = self._base()
        state.contacts = [ContactReference(name="Jane", company="Base", source_url="https://x", confidence=0.4)]
        state.outreach_versions = [OutreachVersion(channel="email", recipient="a@b.com", subject="Hi")]
        state.outreach_results = [OutreachResult(status="SENT", receipt_ref="msg-1")]
        restored = WorkflowState.model_validate(state.model_dump(mode="json"))
        self.assertEqual(len(restored.contacts), 1)
        self.assertEqual(restored.outreach_results[0].status, "SENT")


class LegacyCompatibilityTests(unittest.TestCase):
    def test_job_context_as_state_unchanged(self) -> None:
        job = types.JobContext(company="Acme", title="Data Engineer", url="https://example.com")
        state = job.as_state()
        self.assertEqual(
            set(state),
            {"company", "title", "url", "score", "stage", "jd_text", "source", "metadata"},
        )

    def test_legacy_approval_round_trips_through_domain(self) -> None:
        legacy = types.ApprovalRequest(
            request_id="req-1",
            job=types.JobContext(company="Acme", title="Data Engineer", url="https://example.com"),
            action="move_to_pdf_ready",
            summary="Generate report and tailored resume",
        )
        domain_request = types.to_domain_approval_request(
            legacy,
            workflow_id="wf-1",
            execution_mode="UI",
            target_country="US",
            approval_type="RESUME",
            job_id="job-1",
        )
        self.assertEqual(domain_request.approval_id, "req-1")
        self.assertEqual(domain_request.execution_mode, ExecutionMode.UI)
        self.assertEqual(domain_request.approval_type, ApprovalType.RESUME)

        projected = types.from_domain_approval_request(domain_request, legacy.job)
        self.assertEqual(projected.request_id, "req-1")
        self.assertEqual(projected.action, "move_to_pdf_ready")
        self.assertEqual(projected.summary, legacy.summary)
        self.assertEqual(projected.options, ("approve", "reject", "hold"))

    def test_types_target_country_bridge(self) -> None:
        self.assertEqual(types.target_country_from_country("de"), TargetCountry.EU)
        self.assertIsNone(types.target_country_from_country("gb"))

    def test_legacy_workflow_result_contract_intact(self) -> None:
        job = types.JobContext(company="Acme", title="Data Engineer", url="https://example.com")
        result = types.WorkflowActionResult(status="completed", action="move_to_pdf_ready", job=job)
        self.assertTrue(result.ok)


class TimestampTests(unittest.TestCase):
    def test_utc_now_is_iso(self) -> None:
        value = utc_now()
        self.assertIn("T", value)
        self.assertTrue(value.endswith("+00:00") or value.endswith("Z"))


if __name__ == "__main__":
    unittest.main()

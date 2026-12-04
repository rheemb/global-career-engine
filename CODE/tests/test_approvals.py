"""Approvals & workflow lifecycle (W10, doc 06 §6.0): the shared
JD->Match->Profile->Tailor->Claims->Alignment->Approval->PDF path, tailoring
observability persistence, profile-selection durability, PDF finalization.
Merged 1:1 from test_phase1_pipeline.py — every assertion preserved verbatim;
the phase-numbered filename is retired.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.db.workflow_store import WorkflowStore, utc_now
from src.workflow.approval_service import ApprovalService
from src.workflow.domain import (
    ApprovalAction,
    EvidenceVerificationStatus,
    ExecutionMode,
    InitiatorSource,
    JDAnalysis,
    JDExtractionContent,
    JDExtractionMethod,
    JDExtractionResult,
    JDExtractionSource,
    JDExtractionStatus,
    JDRequirement,
    RequirementKind,
    TargetCountry,
    WorkflowInitiator,
    WorkflowState,
    WorkflowStatus,
)
from src.workflow.graph import HumanDecision
from src.workflow.service import WorkflowService


def _analysis() -> JDAnalysis:
    return JDAnalysis(
        job_revision_id="rev-1",
        requirements=[
            JDRequirement(requirement_id="R1", text="Python and SQL", kind=RequirementKind.REQUIRED, skills=["python", "sql"]),
        ],
        skills=["python", "sql"],
    )


def _jd_result() -> JDExtractionResult:
    return JDExtractionResult(
        status=JDExtractionStatus.SUCCESS,
        source=JDExtractionSource(original_url="https://example.com/job", resolved_url="https://example.com/job"),
        content=JDExtractionContent(title="Data Engineer", company="Acme", plain_text="Requirements: Python and SQL."),
        confidence=0.9,
        method=JDExtractionMethod.HTML,
    )


def _evidence():
    from src.workflow.domain import CandidateEvidence, CandidateProfile

    evidence = [
        CandidateEvidence(
            evidence_id="ev-1",
            source_document="resume.docx",
            source_quote="Built Python and SQL data pipelines",
            approved_skills=["python", "sql"],
            verification_status=EvidenceVerificationStatus.VERIFIED,
        )
    ]
    profile = CandidateProfile(profile_id="prof-1", full_name="Alex Doe")
    return profile, evidence


def _build_service(store, approval_service, *, human_channel=None):
    from src.ingestion.country_templates import get_country_template

    profile, evidence = _evidence()
    template = get_country_template("US")
    existing_resume = "WORK EXPERIENCE\n- Built Python and SQL data pipelines"
    sections = {"WORK EXPERIENCE": "- Built Python and SQL data pipelines"}

    service = WorkflowService.with_alignment(
        jd_url="",
        evidence=evidence,
        profile=profile,
        template=template,
        existing_resume=existing_resume,
        existing_sections=sections,
        candidate_evidence=evidence,
        store=store,
        approval_service=approval_service,
        strategy="deterministic",
        available_domains=["data_engineering", "analytics"],
        override_domain="data_engineering",
        profile_country="US",
    )
    if human_channel is not None:
        service.graph.human_channel = human_channel
    return service


class ObservabilityTests(unittest.TestCase):
    def test_tailoring_observability_persists_to_draft_payload(self) -> None:
        from src.agents.resume_tailoring import persist_tailoring, tailor_resume
        from src.ingestion.candidate_evidence import build_profile_and_evidence
        from src.ingestion.country_templates import get_country_template

        resume_text = (
            "Alex Doe\nSUMMARY\nData engineer.\nWORK EXPERIENCE\n"
            "- Built Python and SQL pipelines on AWS using Spark\n"
            "TECHNICAL SKILLS\nPython, SQL"
        )
        profile, evidence = build_profile_and_evidence(resume_text, source_document="resume.docx", verify=True)
        template = get_country_template("US")
        draft, report = tailor_resume(
            analysis=_analysis(),
            evidence=evidence,
            profile=profile,
            template=template,
            existing_resume=resume_text,
            workflow_id="wf-obs",
            job_revision_id="rev-1",
        )
        obs = draft.tailoring_observability or {}
        self.assertIn("bullets_considered", obs)
        self.assertIn("bullets_changed", obs)
        self.assertIn("meaningful_jd_aligned_changes", obs)

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            store = WorkflowStore(Path(td) / "wf.db")
            persist_tailoring(store, draft=draft, claim_report=report, profile=profile, evidence=evidence)
            payload = store.latest_resume_draft(draft.workflow_id)
            self.assertIsNotNone(payload)
            persisted_obs = payload.get("tailoring_observability") or {}
            self.assertIn("bullets_considered", persisted_obs)
            self.assertIn("bullets_changed", persisted_obs)
            self.assertIn("meaningful_jd_aligned_changes", persisted_obs)


class ProfileSelectionSurvivesApprovalTests(unittest.TestCase):
    def test_selected_profile_persists_after_approval(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            store = WorkflowStore(Path(td) / "wf.db")
            approval_service = ApprovalService(store)

            def channel(request):
                return HumanDecision(action=ApprovalAction.APPROVE, actor_id="tester", source="test")

            service = _build_service(store, approval_service, human_channel=channel)
            state = service.start(
                execution_mode=ExecutionMode.UI,
                target_country=TargetCountry.US,
                initiator=WorkflowInitiator(source=InitiatorSource.UI),
                destination_country_code="US",
                jd=_jd_result(),
            )
            wf = state["workflow"]

            guard = 0
            while wf.status in {WorkflowStatus.WAITING_APPROVAL, WorkflowStatus.HELD} and guard < 8:
                state = service.resume(state, HumanDecision(action=ApprovalAction.APPROVE, actor_id="tester", source="test"))
                wf = state["workflow"]
                guard += 1

            self.assertEqual(wf.selected_profile_domain, "data_engineering")
            self.assertEqual(wf.profile_selection_source, "override")
            self.assertIsNotNone(store.latest_resume_draft(wf.workflow_id))

            # Reload from the durable store: the selection must not be lost.
            reloaded = store.load_graph_state(wf.workflow_id) or {}
            self.assertEqual(reloaded["workflow"].selected_profile_domain, "data_engineering")


class PdfFinalizationTests(unittest.TestCase):
    def test_generate_resume_pdf_uses_selected_domain_and_records_artifact(self) -> None:
        from src.workflow.artifacts import generate_resume_pdf

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td)
            store = WorkflowStore(root / "wf.db")
            base = root / "base.docx"
            base.write_bytes(b"fake-docx")

            workflow = WorkflowState(
                workflow_id="wf-pdf",
                execution_mode=ExecutionMode.UI,
                target_country=TargetCountry.US,
                destination_country_code="US",
                initiator=WorkflowInitiator(source=InitiatorSource.UI),
                selected_profile_domain="data_engineering",
                profile_selection_source="override",
            )
            store.ensure_case(workflow)
            store.save_checkpoint(workflow.workflow_id, workflow.workflow_id, {"workflow": workflow, "node_trace": []})

            draft = {
                "draft_id": "d1", "workflow_id": "wf-pdf", "job_revision_id": "rev-1",
                "digest": "sha256:abc",
                "country": "US",
                "sections": [
                    {"name": "Summary", "text": "Tailored summary."},
                    {"name": "Experience", "bullets": [{"text": "Built Python pipelines"}]},
                    {"name": "Skills", "bullets": [{"text": "Python"}]},
                ],
            }
            with store.transaction() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO resume_drafts (draft_id, workflow_id, job_revision_id, country, locale, template_version, profile_version, evidence_version, digest, retained_original, payload_json, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("d1", "wf-pdf", "rev-1", "US", "", "cv-us/v1", 1, "", "sha256:abc", 0, json.dumps(draft), utc_now()),
                )

            def _fake_render(html, output_pdf):
                output_pdf.write_bytes(b"%PDF-1.4 fake")

            from unittest.mock import MagicMock

            resolve_mock = MagicMock(return_value=base)
            with patch("src.workflow.artifacts.resolve_base_resume", resolve_mock), patch(
                "src.workflow.artifacts._base_text", return_value="- Built Python pipelines"
            ), patch("src.workflow.artifacts._tracked_layout", return_value={}), patch(
                "src.workflow.artifacts._build_template_resume_html", return_value="<html>resume</html>"
            ), patch("src.workflow.artifacts.render_pdf", side_effect=_fake_render):
                result = generate_resume_pdf(store, "wf-pdf", review_only=True)

            self.assertTrue(result.get("ok"), result)
            # The PDF path must resolve the base resume with the *selected* domain,
            # not a hardcoded default.
            self.assertEqual(resolve_mock.call_args[0][1], "data_engineering")
            artifacts = store.list_artifacts(workflow_id="wf-pdf")
            self.assertTrue(any(a["kind"] == "resume_review_pdf" for a in artifacts))
            self.assertFalse(any(a["kind"] == "resume_pdf" for a in artifacts))


if __name__ == "__main__":
    unittest.main()

"""Tests for the Application Review side-pane projections (review.py + job_detail)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from src.db.workflow_store import WorkflowStore
from src.workflow.domain import (
    AlignmentComponent,
    ExecutionMode,
    InitiatorSource,
    JDRequirement,
    RequirementKind,
    ResumeJDAlignmentReport,
    TargetCountry,
    WorkflowInitiator,
    WorkflowState,
)
from src.workflow.review import build_alignment_breakdown, build_resume_diff, semantic_audit_entries


def _base_docx(root: Path) -> Path:
    from docx import Document

    path = root / "base.docx"
    doc = Document()
    doc.add_heading("Morgan Example", level=1)
    doc.add_paragraph("USA | morgan@example.com | LinkedIn | GitHub")
    doc.add_heading("PROFESSIONAL EXPERIENCE", level=2)
    doc.add_heading("Acme Corp\tRemote, USA", level=3)
    doc.add_paragraph("Senior Data Engineer\tJan 2020 - Present")
    doc.add_paragraph("Built Python and SQL pipelines for analytics workloads at scale")
    doc.add_paragraph("Reduced processing time by tuning Spark jobs across clusters")
    doc.save(path)
    return path


def _draft() -> dict:
    return {
        "digest": "sha256:abc",
        "sections": [
            {"name": "Summary", "text": "Tailored summary."},
            {
                "name": "Experience",
                "bullets": [
                    {"text": "Engineered Python and SQL data pipelines for analytics", "group": "Acme Corp"},
                    {"text": "Cut processing time by tuning Spark jobs across clusters", "group": "Acme Corp"},
                ],
            },
            {"name": "Skills", "bullets": [{"text": "Python, SQL, PySpark"}]},
        ],
    }


class ResumeDiffTests(unittest.TestCase):
    def test_canonical_diff_preserves_unselected_slots_and_uses_each_rewrite_owner(self) -> None:
        from docx import Document

        draft = {"country": "US", "template_version": "cv-us/v2", "sections": [
            {"name": "Experience", "bullets": [
                {"group": "Second Employer", "source_text": "Built Airflow workflows.", "text": "Built and monitored Airflow workflows."},
            ]},
            {"name": "Skills", "bullets": [{"text": "A draft-only keyword"}]},
        ]}
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            base = Path(td) / "source.docx"
            doc = Document()
            doc.add_paragraph("Synthetic Candidate", style="Title")
            doc.add_heading("TECHNICAL SKILLS", 2)
            doc.add_paragraph("Tools: Airflow, Python")
            doc.add_heading("PROFESSIONAL EXPERIENCE", 2)
            for employer, bullet in [("First Employer", "Built Python pipelines."), ("Second Employer", "Built Airflow workflows.")]:
                doc.add_paragraph().add_run(employer).bold = True
                doc.add_paragraph("Data Engineer | Jan 2020 – Dec 2022")
                doc.add_paragraph(bullet, style="List Bullet")
            doc.save(base)
            skills, experience = build_resume_diff(base, draft)

        self.assertEqual(skills["original"], skills["tailored"])
        first, second = experience["entities"]
        self.assertEqual(first["entity_name"], "First Employer")
        self.assertEqual(first["bullets"], [{"original": "Built Python pipelines.", "tailored": "Built Python pipelines."}])
        self.assertEqual(second["entity_name"], "Second Employer")
        self.assertEqual(second["bullets"], [{"original": "Built Airflow workflows.", "tailored": "Built and monitored Airflow workflows."}])

    def test_build_resume_diff_is_dynamic(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            base = _base_docx(Path(td))
            diff = build_resume_diff(base, _draft())

        self.assertTrue(diff)
        section = next(s for s in diff if s["section_name"] == "PROFESSIONAL EXPERIENCE")
        self.assertIn("entities", section)
        entity = section["entities"][0]
        self.assertEqual(entity["entity_name"], "Acme Corp")
        self.assertEqual(entity["entity_title"], "Senior Data Engineer")
        self.assertEqual(entity["entity_dates"], "Jan 2020 - Present")
        self.assertEqual(len(entity["bullets"]), 2)
        self.assertNotEqual(entity["bullets"][0]["original"], entity["bullets"][0]["tailored"])
        # Every original bullet must be paired with its tailored counterpart
        # (regression: group-based matching left most tailored cells empty).
        self.assertTrue(all(pair["tailored"].strip() for pair in entity["bullets"]))

    def test_build_resume_diff_without_draft_has_empty_tailored(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            base = _base_docx(Path(td))
            diff = build_resume_diff(base, None)
        section = next(s for s in diff if s["section_name"] == "PROFESSIONAL EXPERIENCE")
        self.assertEqual(section["entities"][0]["bullets"][0]["tailored"], "")

    def test_build_resume_diff_no_base_returns_empty(self) -> None:
        self.assertEqual(build_resume_diff(None, _draft()), [])


class AlignmentBreakdownTests(unittest.TestCase):
    def test_breakdown_exposes_counts_and_missing(self) -> None:
        analysis = type("A", (), {})()
        analysis.requirements = [
            JDRequirement(requirement_id="R1", text="Python", kind=RequirementKind.REQUIRED, skills=["python"]),
            JDRequirement(requirement_id="R2", text="Kubernetes", kind=RequirementKind.REQUIRED, skills=["kubernetes"]),
        ]
        report = ResumeJDAlignmentReport(
            job_revision_id="rev1",
            aggregate_score=85.0,
            tailored_score=85.0,
            original_score=40.0,
            critical_missing_requirements=["R2"],
            components=[
                AlignmentComponent(name="required_keyword_coverage", applicable=True, numerator=1, denominator=2, score=0.5),
                AlignmentComponent(name="preferred_keyword_coverage", applicable=True, numerator=3, denominator=4, score=0.75),
                AlignmentComponent(name="responsibility_alignment", applicable=True, numerator=1, denominator=1, score=0.9),
            ],
        )

        breakdown = build_alignment_breakdown(report, analysis)

        self.assertEqual(breakdown["overall_score"], 85)
        self.assertEqual(breakdown["required_skills_matched"], "1/2")
        self.assertEqual(breakdown["preferred_skills_matched"], "3/4")
        self.assertIn("kubernetes", " ".join(breakdown["missing_required_skills"]).lower())
        self.assertEqual(breakdown["responsibility_match"], "High")

    def test_breakdown_none_report(self) -> None:
        self.assertIsNone(build_alignment_breakdown(None, None))


class SemanticAuditTests(unittest.TestCase):
    def test_semantic_entries_are_human_readable(self) -> None:
        workflow = WorkflowState(
            workflow_id="wf-1",
            execution_mode=ExecutionMode.UI,
            target_country=TargetCountry.US,
            initiator=WorkflowInitiator(source=InitiatorSource.UI, actor_id="ui"),
        )
        entries = semantic_audit_entries({"workflow": workflow}, _draft())
        actors = [e["actor"] for e in entries]
        self.assertIn("RESUME_TAILOR", actors)
        tailor = next(e for e in entries if e["actor"] == "RESUME_TAILOR")
        self.assertIn("bullets", tailor["message"])


class RecordEventsTests(unittest.TestCase):
    def test_record_workflow_events_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            store = WorkflowStore(Path(td) / "wf.db")
            entries = [{"actor": "JD_ANALYZER", "message": "Extracted 5 requirements."}]

            first = store.record_workflow_events("wf-1", entries)
            second = store.record_workflow_events("wf-1", entries)

            self.assertEqual(first, 1)
            self.assertEqual(second, 0)
            rows = store.list_events(workflow_id="wf-1")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["event_type"], "AGENT_AUDIT")


if __name__ == "__main__":
    unittest.main()

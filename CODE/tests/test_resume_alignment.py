"""Phase 11 tests for explainable resume/JD alignment.

Hermetic: no network, no models, no browser. Temporary SQLite only for the
persistence test.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ingestion.candidate_evidence import evidence_version
from workflow.domain import (
    CandidateEvidence,
    ClaimReport,
    ClaimSupportStatus,
    EvidenceVerificationStatus,
    JDAnalysis,
    JDRequirement,
    RequirementKind,
    ResumeClaim,
    ResumeJDAlignmentReport,
)
from agents.resume_alignment import (
    COMPONENT_NAMES,
    AlignmentConfig,
    alignment_payload,
    evaluate_alignment,
    evaluate_alignment_from_texts,
    load_alignment_config,
    load_alignment_report,
    persist_alignment,
)
from db.workflow_store import WorkflowStore


def req(rid: str, text: str, kind: RequirementKind = RequirementKind.REQUIRED, *, skills=(), tools=(), example=False) -> JDRequirement:
    return JDRequirement(
        requirement_id=rid,
        text=text,
        kind=kind,
        skills=list(skills),
        tools=list(tools),
        is_example=example,
    )


def analysis_with(*, requirements=(), responsibilities=(), skills=(), tools=(), years=None) -> JDAnalysis:
    return JDAnalysis(
        job_revision_id="rev-1",
        requirements=list(requirements),
        responsibilities=list(responsibilities),
        skills=list(skills),
        tools=list(tools),
        years_experience=years,
        source_hash="jdhash123",
    )


def evidence_with(*, years_quote: str = "", skills=(), tools=()) -> list[CandidateEvidence]:
    return [
        CandidateEvidence(
            source_document="resume.docx",
            source_quote=years_quote or "Built pipelines.",
            approved_skills=list(skills),
            approved_tools=list(tools),
            verification_status=EvidenceVerificationStatus.VERIFIED,
        )
    ]


class ComponentTransparencyTests(unittest.TestCase):
    def test_components_expose_numerator_denominator_weight_citations(self) -> None:
        analysis = analysis_with(
            requirements=[req("REQ-1", "Python and SQL", skills=["python", "sql"])],
            responsibilities=["Build data pipelines"],
            skills=["python", "sql"],
        )
        report = evaluate_alignment(
            analysis=analysis,
            original_text="I use python and sql for data pipelines.",
            tailored_text="Built data pipelines with python and sql.",
        )
        self.assertEqual([c.name for c in report.components], list(COMPONENT_NAMES))
        required = next(c for c in report.components if c.name == "required_keyword_coverage")
        self.assertEqual(required.denominator, 1.0)
        self.assertEqual(required.numerator, 1.0)
        self.assertEqual(required.weight, 0.30)
        self.assertEqual(required.citations, ["REQ-1"])
        self.assertIsNotNone(required.original_score)
        self.assertTrue(any("weights:" in note for note in report.limitations))

    def test_config_is_configurable(self) -> None:
        analysis = analysis_with(requirements=[req("REQ-1", "Python", skills=["python"])])
        base = evaluate_alignment(analysis=analysis, original_text="python", tailored_text="python")
        heavy = AlignmentConfig(
            weights={"required_keyword_coverage": 1.0, "skill_coverage": 0.0, "responsibility_alignment": 0.0,
                     "preferred_keyword_coverage": 0.0, "experience_alignment": 0.0}
        )
        custom = evaluate_alignment(analysis=analysis, original_text="python", tailored_text="python", config=heavy)
        self.assertEqual(base.aggregate_score, custom.aggregate_score)  # both fully covered

    def test_na_component_renormalizes_weights(self) -> None:
        analysis = analysis_with(
            requirements=[req("REQ-1", "Python", skills=["python"])],
            responsibilities=["Build pipelines"],
        )
        report = evaluate_alignment(
            analysis=analysis,
            original_text="python pipelines",
            tailored_text="python pipelines",
            evidence=[],  # no evidence -> experience N/A
        )
        experience = next(c for c in report.components if c.name == "experience_alignment")
        self.assertFalse(experience.applicable)
        self.assertIsNone(experience.score)
        # required(0.30)+skill(0.20)+responsibility(0.25) all 1.0 -> 100 after renormalization
        self.assertEqual(report.aggregate_score, 100.0)


class DeltaTests(unittest.TestCase):
    def _analysis(self) -> JDAnalysis:
        return analysis_with(
            requirements=[req("REQ-1", "Python and SQL", skills=["python", "sql"])],
            responsibilities=["Build data pipelines"],
            skills=["python", "sql"],
            years=5,
        )

    def test_positive_delta(self) -> None:
        report = evaluate_alignment(
            analysis=self._analysis(),
            original_text="Managed a small team.",
            tailored_text="Built data pipelines with python and sql for 8 years.",
            evidence=evidence_with(years_quote="8 years of experience"),
        )
        self.assertGreater(report.tailored_score, report.original_score)
        self.assertGreater(report.delta, 0)

    def test_zero_delta_for_identical_texts(self) -> None:
        text = "Built data pipelines with python and sql for 8 years."
        report = evaluate_alignment(
            analysis=self._analysis(),
            original_text=text,
            tailored_text=text,
            evidence=evidence_with(years_quote="8 years of experience"),
        )
        self.assertEqual(report.delta, 0)

    def test_negative_delta(self) -> None:
        report = evaluate_alignment(
            analysis=self._analysis(),
            original_text="Built data pipelines with python and sql for 8 years.",
            tailored_text="Managed a small team.",
            evidence=evidence_with(years_quote="8 years of experience"),
        )
        self.assertLess(report.delta, 0)

    def test_original_and_tailored_components_present(self) -> None:
        report = evaluate_alignment(
            analysis=self._analysis(),
            original_text="Managed a small team.",
            tailored_text="Built data pipelines with python and sql.",
        )
        self.assertEqual(len(report.original_components), len(COMPONENT_NAMES))
        tailored = next(c for c in report.components if c.name == "skill_coverage")
        original = next(c for c in report.original_components if c.name == "skill_coverage")
        self.assertGreater(tailored.score, original.score)


class RobustnessTests(unittest.TestCase):
    def test_or_and_example_requirements_are_not_mandatory(self) -> None:
        analysis = analysis_with(
            requirements=[
                req("REQ-1", "Python required", skills=["python"]),
                req("REQ-2", "Go or another compiled language (preferred)", RequirementKind.PREFERRED, skills=["go"], example=True),
            ],
            skills=["python", "go"],
        )
        report = evaluate_alignment(analysis=analysis, original_text="python", tailored_text="python")
        required = next(c for c in report.components if c.name == "required_keyword_coverage")
        preferred = next(c for c in report.components if c.name == "preferred_keyword_coverage")
        skills = next(c for c in report.components if c.name == "skill_coverage")
        self.assertEqual(required.denominator, 1.0)  # example/preferred excluded
        self.assertEqual(required.score, 1.0)
        self.assertEqual(preferred.denominator, 1.0)
        self.assertEqual(skills.denominator, 1.0)  # only the required skill counts
        self.assertEqual(skills.score, 1.0)

    def test_repeated_terms_do_not_inflate_coverage(self) -> None:
        analysis = analysis_with(requirements=[req("REQ-1", "Python", skills=["python"])], skills=["python"])
        single = evaluate_alignment(analysis=analysis, original_text="python", tailored_text="python")
        repeated = evaluate_alignment(analysis=analysis, original_text="python", tailored_text="python " * 60)
        a = next(c for c in single.components if c.name == "skill_coverage")
        b = next(c for c in repeated.components if c.name == "skill_coverage")
        self.assertEqual(a.denominator, b.denominator)
        self.assertEqual(a.score, b.score)

    def test_missing_jd_is_not_evaluable_not_zero(self) -> None:
        empty = evaluate_alignment_from_texts(jd_text="", original_text="python", tailored_text="python")
        self.assertTrue(empty.not_evaluable)
        self.assertIsNone(empty.aggregate_score)
        self.assertIsNone(empty.original_score)
        self.assertIsNone(empty.tailored_score)

        no_analysis = evaluate_alignment(analysis=None, original_text="python", tailored_text="python")
        self.assertTrue(no_analysis.not_evaluable)
        self.assertIsNone(no_analysis.aggregate_score)

    def test_unsupported_claims_block_irrespective_of_score(self) -> None:
        analysis = analysis_with(requirements=[req("REQ-1", "Python", skills=["python"])], skills=["python"])
        claim = ResumeClaim(
            section="experience",
            text="Owned a global platform.",
            evidence_ids=[],
            support_status=ClaimSupportStatus.UNSUPPORTED,
            unsupported_spans=["Owned a global platform."],
        )
        claim_report = ClaimReport(resume_version_id="res-1", claims=[claim], unsupported_count=1)
        report = evaluate_alignment(
            analysis=analysis,
            original_text="python",
            tailored_text="python",
            claim_report=claim_report,
        )
        self.assertEqual(report.aggregate_score, 100.0)  # a high score is still possible
        # C1 (W3): unsupported claims are *flags* — recorded, never blocking.
        # Only fabricated-content safety blocks block approval.
        self.assertFalse(report.blocks_approval)
        self.assertTrue(report.unsupported_claims)
        self.assertTrue(any("flagged for review" in note for note in report.limitations))

    def test_safety_reason_on_a_claim_blocks_without_error(self) -> None:
        # Regression: a claim carrying a safety reason reached an undefined helper
        # in evaluate_alignment, so every real workflow failed at EVALUATE_ALIGNMENT.
        analysis = analysis_with(requirements=[req("REQ-1", "Python", skills=["python"])], skills=["python"])
        claim = ResumeClaim(
            section="experience",
            text="Grew revenue by 300%.",
            evidence_ids=[],
            support_status=ClaimSupportStatus.UNSUPPORTED,
            unsupported_spans=["300%"],
            unsupported_reasons=["invented metric 300%"],
        )
        claim_report = ClaimReport(resume_version_id="res-1", claims=[claim], unsupported_count=1)
        report = evaluate_alignment(
            analysis=analysis,
            original_text="python",
            tailored_text="python",
            claim_report=claim_report,
        )
        self.assertFalse(report.not_evaluable)
        self.assertTrue(report.safety_blocks)
        self.assertTrue(report.blocks_approval)

    def test_safety_blocks_still_block_irrespective_of_score(self) -> None:
        # The W3 successor to the old blanket rule: fabricated content blocks.
        report = ResumeJDAlignmentReport(
            job_revision_id="rev-1",
            aggregate_score=99.0,
            unsupported_claims=["experience: invented metric 99%"],
            safety_blocks=["experience: 99%"],
        )
        self.assertTrue(report.blocks_approval)
        self.assertFalse(ResumeJDAlignmentReport(job_revision_id="rev-1", aggregate_score=99.0, unsupported_claims=["x: y"]).blocks_approval)

    def test_versions_are_pinned(self) -> None:
        analysis = analysis_with(requirements=[req("REQ-1", "Python", skills=["python"])], skills=["python"])
        evidence = evidence_with(skills=["python"])
        report = evaluate_alignment(
            analysis=analysis,
            original_text="python",
            tailored_text="python pipelines",
            evidence=evidence,
        )
        config = load_alignment_config()
        self.assertEqual(report.scorer_version, config.scorer_version)
        self.assertEqual(report.evidence_version, evidence_version(evidence))
        self.assertTrue(report.jd_hash)
        self.assertNotEqual(report.original_artifact_id, report.tailored_artifact_id)


class PayloadAndPersistenceTests(unittest.TestCase):
    def test_alignment_payload_shape(self) -> None:
        analysis = analysis_with(requirements=[req("REQ-1", "Python", skills=["python"])], skills=["python"])
        report = evaluate_alignment(analysis=analysis, original_text="python", tailored_text="python")
        payload = alignment_payload(report)
        for key in (
            "report_id", "scorer_version", "original_score", "tailored_score", "aggregate_score",
            "delta", "not_evaluable", "blocks_approval", "components", "original_components", "limitations",
        ):
            self.assertIn(key, payload)
        self.assertIn("citations", payload["components"][0])

    def test_persistence_round_trip_and_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = WorkflowStore(Path(td) / "workflow.db")
            self.assertIn(5, store.applied_migrations())
            self.assertIn("alignment_reports", store.table_names())
            analysis = analysis_with(requirements=[req("REQ-1", "Python", skills=["python"])], skills=["python"])
            report = evaluate_alignment(
                analysis=analysis, original_text="python", tailored_text="python", workflow_id="wf-1", job_revision_id="rev-1"
            )
            persist_alignment(store, report, workflow_id="wf-1", job_revision_id="rev-1")
            persist_alignment(store, report, workflow_id="wf-1", job_revision_id="rev-1")
            loaded = load_alignment_report(store, report.report_id)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.aggregate_score, report.aggregate_score)
            with store.transaction() as conn:
                rows = conn.execute("SELECT COUNT(*) AS n FROM alignment_reports").fetchone()
                components = conn.execute("SELECT COUNT(*) AS n FROM alignment_components").fetchone()
            self.assertEqual(rows["n"], 1)
            self.assertEqual(components["n"], len(COMPONENT_NAMES))


class CompatibilityTests(unittest.TestCase):
    def test_legacy_compute_ats_score_still_available(self) -> None:
        from agents.resume_agent import build_resume_alignment, compute_ats_score

        self.assertEqual(compute_ats_score("I use Python SQL Spark AWS", "Looking for Python SQL Kafka"), round(2 / 3, 2))
        analysis = analysis_with(requirements=[req("REQ-1", "Python", skills=["python"])], skills=["python"])
        report = build_resume_alignment(analysis=analysis, original_text="python", tailored_text="python")
        self.assertFalse(report.not_evaluable)


if __name__ == "__main__":
    unittest.main()

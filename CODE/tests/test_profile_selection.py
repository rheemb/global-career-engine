"""Phase 1: deterministic profile / base-resume selection.

Covers automatic selection, user override, ambiguous selection, no-valid-profile
fallback, and durable/recovery behavior (selection persisted on the workflow
state so a restart never re-selects a different profile).
"""

from __future__ import annotations

import unittest

from agents.domain_taxonomy import classify_text
from agents.profile_selection import (
    ProfileSelection,
    build_profile_selection_node,
    select_profile,
    selected_domain_from_workflow,
)
from workflow.domain import (
    CandidateEvidence,
    CandidateMatch,
    EvidenceVerificationStatus,
    ExecutionMode,
    InitiatorSource,
    JDAnalysis,
    JDRequirement,
    RequirementKind,
    RequirementMatch,
    TargetCountry,
    WorkflowInitiator,
    WorkflowState,
)


def _analysis(text: str, skills: list[str] | None = None, tools: list[str] | None = None) -> JDAnalysis:
    return JDAnalysis(
        job_revision_id="rev-1",
        requirements=[JDRequirement(requirement_id="R1", text=text, kind=RequirementKind.REQUIRED)],
        skills=skills or [],
        tools=tools or [],
    )


def _evidence(quote: str, _id: str = "ev-1") -> CandidateEvidence:
    return CandidateEvidence(
        evidence_id=_id,
        source_document="resume.docx",
        source_quote=quote,
        approved_skills=[],
        verification_status=EvidenceVerificationStatus.VERIFIED,
    )


def _workflow() -> WorkflowState:
    return WorkflowState(
        workflow_id="wf-sel",
        execution_mode=ExecutionMode.UI,
        target_country=TargetCountry.US,
        initiator=WorkflowInitiator(source=InitiatorSource.UI),
    )


class SelectProfileTests(unittest.TestCase):
    def test_data_engineering_jd_selects_data_engineering(self) -> None:
        sel = select_profile(
            analysis=_analysis("Build ETL data pipelines with Spark and dbt"),
            available_domains=["data_engineering", "analytics"],
        )
        self.assertEqual(sel.domain, "data_engineering")
        self.assertEqual(sel.source, "auto")

    def test_analytics_jd_selects_analytics(self) -> None:
        sel = select_profile(
            analysis=_analysis("Business intelligence dashboards with Tableau and KPIs"),
            available_domains=["data_engineering", "analytics"],
        )
        self.assertEqual(sel.domain, "analytics")
        self.assertEqual(sel.source, "auto")

    def test_healthcare_jd_selects_healthcare_when_available(self) -> None:
        sel = select_profile(
            analysis=_analysis("Healthcare payer claims analytics with HEDIS reporting"),
            available_domains=["data_engineering", "healthcare"],
        )
        self.assertEqual(sel.domain, "healthcare")

    def test_pharma_jd_selects_pharma_when_available(self) -> None:
        sel = select_profile(
            analysis=_analysis("CDISC SDTM clinical trial data for regulatory submissions"),
            available_domains=["data_engineering", "healthcare", "pharma"],
        )
        self.assertEqual(sel.domain, "pharma")

    def test_user_override_is_preserved(self) -> None:
        sel = select_profile(
            analysis=_analysis("Build ETL data pipelines"),
            available_domains=["data_engineering", "analytics"],
            override_domain="analytics",
        )
        self.assertEqual(sel.domain, "analytics")
        self.assertEqual(sel.source, "override")

    def test_invalid_override_ignored(self) -> None:
        sel = select_profile(
            analysis=_analysis("Build ETL data pipelines"),
            available_domains=["data_engineering"],
            override_domain="pharma",  # not available -> ignored
        )
        self.assertEqual(sel.domain, "data_engineering")
        self.assertEqual(sel.source, "auto")

    def test_single_available_domain_is_deterministic(self) -> None:
        sel = select_profile(
            analysis=_analysis("Senior data engineer with Snowflake"),
            available_domains=["data_engineering"],
        )
        self.assertEqual(sel.domain, "data_engineering")
        self.assertEqual(sel.source, "auto")

    def test_ambiguous_no_signal_uses_preferred(self) -> None:
        sel = select_profile(
            analysis=_analysis("Experienced professional"),
            available_domains=["data_engineering", "analytics"],
            preferred_domain="analytics",
        )
        self.assertEqual(sel.domain, "analytics")

    def test_no_valid_profile_falls_back_empty(self) -> None:
        sel = select_profile(
            analysis=_analysis("Data engineer with Spark"),
            available_domains=[],
        )
        self.assertEqual(sel.domain, "")
        self.assertEqual(sel.source, "fallback")

    def test_no_domain_invented_for_new_domain(self) -> None:
        # A JD for a domain we have no profile for must not fabricate one.
        sel = select_profile(
            analysis=_analysis("Genomics bioinformatics pipeline experience"),
            available_domains=["data_engineering", "analytics"],
        )
        # "genomics" is not in DOMAIN_KEYWORDS; no domain scores -> fallback to default priority
        self.assertIn(sel.domain, {"data_engineering", "analytics", ""})
        self.assertNotEqual(sel.domain, "genomics")


class ProfilePersistenceTests(unittest.TestCase):
    def test_node_records_selection_on_workflow(self) -> None:
        workflow = _workflow()
        workflow.jd_analysis = _analysis("Build ETL data pipelines with Spark")
        node = build_profile_selection_node(
            available_domains=["data_engineering", "analytics"],
            evidence=[_evidence("Spark ETL pipelines")],
        )
        out = node({"workflow": workflow})
        updated = out["workflow"]
        self.assertEqual(updated.selected_profile_domain, "data_engineering")
        self.assertEqual(updated.profile_selection_source, "auto")
        self.assertEqual(out["profile_selection"].domain, "data_engineering")

    def test_node_records_override(self) -> None:
        workflow = _workflow()
        workflow.jd_analysis = _analysis("Build ETL data pipelines")
        node = build_profile_selection_node(
            available_domains=["data_engineering", "analytics"],
            override_domain="analytics",
        )
        out = node({"workflow": workflow})
        self.assertEqual(out["workflow"].selected_profile_domain, "analytics")
        self.assertEqual(out["workflow"].profile_selection_source, "override")

    def test_selection_is_durable_via_workflow_field(self) -> None:
        workflow = _workflow()
        workflow.selected_profile_domain = "data_engineering"
        self.assertEqual(selected_domain_from_workflow(workflow), "data_engineering")
        self.assertEqual(selected_domain_from_workflow(workflow, fallback="analytics"), "data_engineering")

    def test_empty_selection_uses_fallback(self) -> None:
        workflow = _workflow()
        self.assertEqual(selected_domain_from_workflow(workflow, fallback="data_engineering"), "data_engineering")


if __name__ == "__main__":
    unittest.main()

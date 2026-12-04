"""Phase 1: GCE_ALLOW_JD_ENHANCED (ATS keyword mode) ON vs OFF semantics.

The mode is configured per-run via the ``allow_jd_enhanced`` parameter (never
mutated through global env in these tests), so tests cannot pollute each other.

- OFF: strictly evidence-grounded. Unsupported tool/skill/domain wording blocks.
- ON: allows JD terminology where semantically supported, but NEVER fabricates
  metrics, employers, credentials, dates, leadership scope, or
  healthcare/pharma/clinical-trial/regulatory domain experience.
"""

from __future__ import annotations

import os
import unittest

from agents.claim_validation import ClaimValidator, ats_mode_enabled, validate_claims
from workflow.domain import (
    CandidateEvidence,
    EvidenceMetric,
    EvidenceVerificationStatus,
    ResumeClaim,
)


def _evidence(
    _id: str,
    quote: str,
    *,
    skills=(),
    tools=(),
    employer: str = "Acme",
    metrics=(),
) -> CandidateEvidence:
    return CandidateEvidence(
        evidence_id=_id,
        source_document="resume.docx",
        source_quote=quote,
        employer=employer,
        approved_skills=list(skills),
        approved_tools=list(tools),
        metrics=[EvidenceMetric(description=d, value=v, unit=u) for d, v, u in metrics],
        verification_status=EvidenceVerificationStatus.VERIFIED,
    )


def _claim(text: str, evidence_ids=("ev-1",)) -> ResumeClaim:
    return ResumeClaim(section="Experience", text=text, evidence_ids=list(evidence_ids))


TECH_EVIDENCE = [_evidence("ev-1", "Built Python and SQL pipelines", skills=["python", "sql"])]
HEALTHCARE_EVIDENCE = [_evidence("ev-h", "Healthcare payer claims analytics and HEDIS reporting")]
PHARMA_EVIDENCE = [_evidence("ev-p", "CDISC SDTM mapping for a clinical trial")]


class AtsModeSemanticsTests(unittest.TestCase):
    def _run(self, allow: bool, claim_text: str, evidence=TECH_EVIDENCE):
        return validate_claims(
            [_claim(claim_text)], evidence=evidence, resume_version_id="res-1", allow_jd_enhanced=allow
        )

    # --- OFF mode: strict ----------------------------------------------------

    def test_off_blocks_unverified_tool(self) -> None:
        report = self._run(False, "Built Python and Kubernetes pipelines")
        self.assertEqual(report.unsupported_count, 1)

    def test_on_allows_jd_tool_wording(self) -> None:
        # "Kubernetes" is a JD term; ON treats it as wording on verified evidence.
        report = self._run(True, "Built Python and Kubernetes pipelines")
        self.assertEqual(report.unsupported_count, 0)

    def test_off_blocks_domain_fabrication(self) -> None:
        report = self._run(False, "Healthcare payer analytics experience", evidence=TECH_EVIDENCE)
        self.assertEqual(report.unsupported_count, 1)

    def test_on_still_blocks_domain_fabrication(self) -> None:
        # Domain claims are evidence-locked in BOTH modes.
        report = self._run(True, "Healthcare payer analytics experience", evidence=TECH_EVIDENCE)
        self.assertEqual(report.unsupported_count, 1)

    # --- Still forbidden in ON mode ------------------------------------------

    def test_on_blocks_metric_inflation(self) -> None:
        evidence = [_evidence("ev-1", "Reduced latency by 20%", metrics=[("20%", "20", "%")])]
        report = validate_claims(
            [_claim("Reduced latency by 80%")], evidence=evidence, resume_version_id="res-1", allow_jd_enhanced=True
        )
        self.assertEqual(report.unsupported_count, 1)

    def test_on_blocks_invented_credential(self) -> None:
        report = self._run(True, "AWS Certified Solutions Architect")
        self.assertEqual(report.unsupported_count, 1)

    def test_on_blocks_invented_employer(self) -> None:
        evidence = [_evidence("ev-1", "Used Snowflake for analytics", tools=["snowflake"], employer="Acme")]
        report = validate_claims(
            [_claim("Used Snowflake at Globex")], evidence=evidence, resume_version_id="res-1", allow_jd_enhanced=True
        )
        self.assertEqual(report.unsupported_count, 1)

    def test_on_blocks_responsibility_inflation(self) -> None:
        evidence = [_evidence("ev-1", "Assisted with the data migration")]
        report = validate_claims(
            [_claim("Led the data migration")], evidence=evidence, resume_version_id="res-1", allow_jd_enhanced=True
        )
        self.assertEqual(report.ambiguous_count, 1)

    def test_verbatim_resume_tool_and_domain_aliases_are_recognized(self) -> None:
        evidence = [_evidence(
            "ev-1",
            "Built an OpenAI embeddings and Elasticsearch/ELK pipeline for EHR, Bitcoin/Ethereum, fintech, insurance, and data science workflows.",
        )]
        claims = [
            _claim("Built OpenAI embeddings and Elasticsearch logging for EHR, Bitcoin/Ethereum, fintech, insurance, and data science workflows.")
        ]
        report = validate_claims(claims, evidence=evidence, resume_version_id="res-1", allow_jd_enhanced=False)
        self.assertEqual(report.unsupported_count, 0)
        self.assertEqual(report.ambiguous_count, 0)

    # --- Pharma / clinical-trial / regulatory never fabricated ---------------

    def test_on_blocks_pharma_fabrication_from_healthcare(self) -> None:
        claim = "Pharmaceutical clinical trial experience with CDISC SDTM"
        report = validate_claims(
            [_claim(claim, ("ev-h",))], evidence=HEALTHCARE_EVIDENCE, resume_version_id="res-1", allow_jd_enhanced=True
        )
        self.assertGreaterEqual(report.unsupported_count, 1)

    def test_on_allows_pharma_when_evidenced(self) -> None:
        claim = "Pharmaceutical clinical trial experience with CDISC SDTM"
        report = validate_claims(
            [_claim(claim, ("ev-p",))], evidence=PHARMA_EVIDENCE, resume_version_id="res-1", allow_jd_enhanced=True
        )
        # The claim is supported (or at least not blocked by domain fabrication);
        # CDISC/SDTM are not in SKILL_VOCAB, and pharma is verified.
        self.assertNotIn("pharma", " ".join(report.claims[0].unsupported_spans).lower())


class AtsModeEnvTests(unittest.TestCase):
    def test_ats_mode_env_parsing(self) -> None:
        import importlib

        from agents import claim_validation

        original = os.environ.get("GCE_ALLOW_JD_ENHANCED")
        try:
            for value, expected in [("1", True), ("true", True), ("yes", True), ("on", True), ("0", False), ("", False)]:
                if value == "":
                    os.environ.pop("GCE_ALLOW_JD_ENHANCED", None)
                else:
                    os.environ["GCE_ALLOW_JD_ENHANCED"] = value
                self.assertEqual(ats_mode_enabled(), expected, f"env={value!r}")
        finally:
            if original is None:
                os.environ.pop("GCE_ALLOW_JD_ENHANCED", None)
            else:
                os.environ["GCE_ALLOW_JD_ENHANCED"] = original
            importlib.reload(claim_validation)


if __name__ == "__main__":
    unittest.main()

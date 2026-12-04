"""Phase 1: healthcare vs pharma/life-sciences domain semantics.

Healthcare and pharmaceutical/life-sciences are related but NOT interchangeable.
These tests pin:
- taxonomy classify/match_level behavior (EXACT / ADJACENT / NO_MATCH),
- CandidateMatcher integration (STRONG preserved for exact, capped at PARTIAL
  for adjacent, never STRONG without verified pharma evidence),
- no regression to the pre-existing token-overlap matcher for non-domain JDs.
"""

from __future__ import annotations

import unittest

from agents.candidate_matching import CandidateMatcher, apply_domain_guard
from agents.domain_taxonomy import (
    DomainLevel,
    classify_text,
    domain_tags_for_evidence,
    match_level,
)
from workflow.domain import (
    CandidateEvidence,
    EvidenceVerificationStatus,
    JDAnalysis,
    JDRequirement,
    MatchStatus,
    RequirementKind,
)


def _req(text: str, _id: str = "REQ-1") -> JDRequirement:
    return JDRequirement(
        requirement_id=_id,
        text=text,
        kind=RequirementKind.REQUIRED,
        source_span=text,
    )


def _ev(
    quote: str,
    _id: str = "ev-1",
    skills: list[str] | None = None,
    responsibilities: list[str] | None = None,
) -> CandidateEvidence:
    return CandidateEvidence(
        evidence_id=_id,
        source_document="resume.docx",
        approved_skills=skills or [],
        approved_tools=[],
        approved_responsibilities=responsibilities or [],
        source_quote=quote,
        verification_status=EvidenceVerificationStatus.VERIFIED,
    )


HEALTHCARE_EVIDENCE = _ev(
    "Healthcare payer analytics: built HIPAA-compliant claims pipelines for "
    "population health and HEDIS reporting.",
    _id="ev-health",
    skills=["healthcare analytics", "SQL"],
    responsibilities=["payer claims reporting"],
)

PHARMA_EVIDENCE = _ev(
    "Biotech drug development: CDISC SDTM mapping for a phase 3 clinical trial "
    "with regulatory submission support.",
    _id="ev-pharma",
    skills=["CDISC", "SDTM"],
    responsibilities=["clinical trial data management"],
)


class TaxonomyTests(unittest.TestCase):
    def test_healthcare_phrases_classify_healthcare(self) -> None:
        self.assertEqual(classify_text("Healthcare industry experience"), frozenset({"healthcare"}))
        self.assertEqual(classify_text("payer claims and HIPAA compliance"), frozenset({"healthcare"}))

    def test_pharma_phrases_classify_pharma(self) -> None:
        self.assertEqual(
            classify_text("3+ years pharmaceutical clinical trial experience"),
            frozenset({"pharma"}),
        )
        self.assertEqual(classify_text("CDISC SDTM ADaM datasets"), frozenset({"pharma"}))

    def test_plain_tech_text_has_no_domain(self) -> None:
        self.assertEqual(classify_text("Python and SQL ETL pipelines"), frozenset())

    def test_healthcare_requirement_against_healthcare_evidence_is_exact(self) -> None:
        self.assertEqual(
            match_level(_req("Healthcare industry experience"), [HEALTHCARE_EVIDENCE]),
            DomainLevel.EXACT,
        )

    def test_pharma_requirement_against_healthcare_only_is_adjacent(self) -> None:
        self.assertEqual(
            match_level(
                _req("3+ years pharmaceutical clinical trial experience"),
                [HEALTHCARE_EVIDENCE],
            ),
            DomainLevel.ADJACENT,
        )

    def test_pharma_requirement_against_pharma_evidence_is_exact(self) -> None:
        self.assertEqual(
            match_level(_req("CDISC clinical trial experience"), [PHARMA_EVIDENCE]),
            DomainLevel.EXACT,
        )

    def test_domain_requirement_without_evidence_is_no_match(self) -> None:
        self.assertEqual(match_level(_req("Healthcare experience"), []), DomainLevel.NO_MATCH)
        tech = _ev("Built Python ETL pipelines.", _id="ev-tech", skills=["Python"])
        self.assertEqual(
            match_level(_req("Pharmaceutical experience"), [tech]),
            DomainLevel.NO_MATCH,
        )

    def test_plain_requirement_is_no_match(self) -> None:
        self.assertEqual(
            match_level(_req("Python and SQL"), [HEALTHCARE_EVIDENCE]),
            DomainLevel.NO_MATCH,
        )

    def test_evidence_domain_tags(self) -> None:
        self.assertEqual(domain_tags_for_evidence(HEALTHCARE_EVIDENCE), ["healthcare"])
        self.assertEqual(domain_tags_for_evidence(PHARMA_EVIDENCE), ["pharma"])


class MatcherDomainTests(unittest.TestCase):
    def _match(self, requirement: JDRequirement, evidence: list[CandidateEvidence]):
        analysis = JDAnalysis(job_revision_id="rev-1", requirements=[requirement])
        return CandidateMatcher().match(analysis, evidence)

    def test_healthcare_jd_with_healthcare_evidence_stays_strong(self) -> None:
        match = self._match(
            _req("Healthcare industry experience with healthcare payer analytics"),
            [HEALTHCARE_EVIDENCE],
        )
        entry = match.entries[0]
        self.assertEqual(entry.status, MatchStatus.STRONG)
        self.assertIn("ev-health", entry.evidence_ids)
        self.assertIn("exact", entry.rationale)

    def test_pharma_jd_with_healthcare_only_is_not_strong(self) -> None:
        match = self._match(
            _req(
                "3+ years pharmaceutical clinical trial experience with CDISC SDTM",
                _id="REQ-pharma",
            ),
            [HEALTHCARE_EVIDENCE],
        )
        entry = match.entries[0]
        self.assertNotEqual(entry.status, MatchStatus.STRONG)
        self.assertIn(entry.status, {MatchStatus.PARTIAL, MatchStatus.MISSING})
        self.assertIn("adjacent", entry.rationale)

    def test_pharma_jd_with_pharma_evidence_can_be_strong(self) -> None:
        match = self._match(
            _req("CDISC SDTM clinical trial experience", _id="REQ-pharma2"),
            [PHARMA_EVIDENCE],
        )
        entry = match.entries[0]
        self.assertEqual(entry.status, MatchStatus.STRONG)
        self.assertIn("exact", entry.rationale)

    def test_adjacent_never_invents_evidence_ids(self) -> None:
        match = self._match(
            _req("Pharmaceutical clinical trial experience", _id="REQ-pharma3"),
            [HEALTHCARE_EVIDENCE],
        )
        entry = match.entries[0]
        for eid in entry.evidence_ids:
            self.assertEqual(eid, "ev-health")

    def test_plain_tech_matching_unchanged(self) -> None:
        tech = _ev(
            "Built Python and SQL data pipelines on AWS using Spark.",
            _id="ev-1",
            skills=["Python", "SQL", "Spark"],
            responsibilities=["Built ETL pipelines"],
        )
        req = JDRequirement(
            requirement_id="REQ-001",
            text="Python and SQL",
            kind=RequirementKind.REQUIRED,
            source_span="Python and SQL",
            skills=["python", "sql"],
        )
        match = self._match(req, [tech])
        entry = match.entries[0]
        self.assertEqual(entry.status, MatchStatus.STRONG)
        self.assertNotIn("domain:", entry.rationale)

    def test_guard_leaves_unknown_alone(self) -> None:
        req = _req("Pharmaceutical experience")
        status, rationale = apply_domain_guard(req, [], MatchStatus.UNKNOWN, "base")
        self.assertEqual(status, MatchStatus.UNKNOWN)
        self.assertEqual(rationale, "base")


if __name__ == "__main__":
    unittest.main()

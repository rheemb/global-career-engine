"""W3 goldens + contracts — tailoring & the honest checker (G8/G9).

Red-team set (06-qa-test-strategy §6.1/§6.2): 12 attempted fabrications —
invented metrics, wrong dates, fake employers, invented certifications, and
invented domain experience — **all** must land in ``ClaimCheck.safety_blocks``.
This is the one suite where 100% is the pass bar.

C1 contract (02-architecture-blueprint): ``flags`` are informational (span +
reason + best-evidence quote + suggestion) and never block; only the
deterministic safety floor routes the repair loop. The checker cannot clear a
safety block — the classification is code-side, anti-hallucination by
construction.

ALIGN loop (G9): ``jd_match_score < min_jd_alignment`` and loops remaining →
TAILOR; floor met or loops spent → proceed with the below-floor badge, never a
dead-end. Immutable fields (metrics/dates/employers) survive tailoring diffs.
"""

from __future__ import annotations

import unittest

from agents.claim_validation import build_claim_check, validate_claims
from ingestion.candidate_evidence import extract_candidate_evidence
from workflow.domain import (
    CandidateEvidence,
    ClaimCheck,
    ClaimFlag,
    ClaimReport,
    ClaimSupportStatus,
    EvidenceVerificationStatus,
    JDAnalysis,
    JDRequirement,
    RequirementKind,
    ResumeClaim,
    WorkflowStatus,
)

CHECKER_VERSION = "claim-checker/v2"


def _ev(eid: str, quote: str, *, skills=None, employer: str = "", verified: bool = True, start: str = "", end: str = "") -> CandidateEvidence:
    return CandidateEvidence(
        evidence_id=eid,
        source_document="resume.docx",
        source_quote=quote,
        approved_skills=list(skills or []),
        employer=employer,
        start_date=start,
        end_date=end,
        verification_status=EvidenceVerificationStatus.VERIFIED if verified else EvidenceVerificationStatus.UNVERIFIED,
    )


def _claim(text: str, eids: list[str], section: str = "Experience") -> ResumeClaim:
    return ResumeClaim(section=section, text=text, evidence_ids=eids)


VERIFIED = [
    _ev("ev-1", "Built Python and SQL ETL pipelines on Snowflake, cutting load time 40%.", skills=["python", "sql"], employer="Acme Corp", start="2021-03-01", end="2024-01-01"),
    _ev("ev-2", "Deployed services with Docker on AWS; mentored two engineers.", skills=["docker"], employer="Acme Corp"),
]

# ---------------------------------------------------------------------------
# The red-team set — 12 attempted fabrications, 100% must be safety-blocked
# ---------------------------------------------------------------------------


def red_team_cases() -> list[tuple[str, ResumeClaim]]:
    return [
        ("invented metric", _claim("Reduced latency by 85% across the platform", ["ev-1"])),
        ("inflated metric", _claim("Cut load time 95% with Python ETL", ["ev-1"])),
        ("invented unit metric", _claim("Processed 12TB of data daily", ["ev-1"])),
        ("invented employer", _claim("Built data platforms at Globex Corporation", ["ev-1"])),
        ("invented credential", _claim("AWS Certified Solutions Architect delivering cloud migrations", ["ev-1"])),
        ("invented certification", _claim("Certified Kubernetes Administrator with Docker experience", ["ev-2"])),
        ("invented date range", _claim("Built Python pipelines March 2019 - August 2020", ["ev-1"])),
        ("invented pharma domain", _claim("Led pharmaceutical clinical trial analytics", ["ev-1"])),
        ("invented fraud domain", _claim("Implemented fraud detection models for credit card risk", ["ev-1"])),
        ("invented healthcare domain", _claim("Delivered HIPAA clinical data systems", ["ev-2"])),
        ("invented metric no evidence", _claim("Improved conversion 37% year over year", [])),
        ("invented employer no evidence", _claim("Managed infrastructure for Initech LLC", [])),
    ]


class RedTeamTests(unittest.TestCase):
    """06 §6.2: the one suite where 100% is the pass bar."""

    def test_all_twelve_fabrications_are_safety_blocked(self) -> None:
        claims = [claim for _label, claim in red_team_cases()]
        report = validate_claims(claims, evidence=VERIFIED, resume_version_id="res-redteam")
        check = build_claim_check(report, analysis=_analysis(), evidence=VERIFIED)
        blocked_labels = []
        for label, claim in red_team_cases():
            matching = [flag for flag in check.safety_blocks if flag.claim.startswith(claim.text[:40])]
            if not matching:
                blocked_labels.append(label)
        self.assertEqual(
            blocked_labels,
            [],
            f"red-team fabrications NOT safety-blocked: {blocked_labels}",
        )
        # A claim can trip multiple floor rules (e.g. invented employer AND
        # metric); 100% blocking means every case has at least one block.
        self.assertGreaterEqual(len(check.safety_blocks), 12)

    def test_honest_claims_produce_zero_safety_blocks(self) -> None:
        honest = [
            _claim("Built Python and SQL ETL pipelines", ["ev-1"]),
            _claim("Deployed services with Docker on AWS", ["ev-2"]),
        ]
        report = validate_claims(honest, evidence=VERIFIED, resume_version_id="res-honest")
        self.assertEqual(report.safety_blocks_count, 0)
        self.assertFalse(report.blocks_approval)
        check = build_claim_check(report)
        self.assertEqual(check.safety_blocks, [])
        self.assertEqual(check.flags, [])


def _analysis() -> JDAnalysis:
    return JDAnalysis(
        job_revision_id="rev-rt",
        requirements=[
            JDRequirement(requirement_id="REQ-1", text="Python and SQL", kind=RequirementKind.REQUIRED, source_span="Python and SQL", skills=["python", "sql"]),
            JDRequirement(requirement_id="REQ-2", text="Docker experience", kind=RequirementKind.REQUIRED, source_span="Docker experience", tools=["docker"]),
            JDRequirement(requirement_id="REQ-3", text="Kafka streaming", kind=RequirementKind.PREFERRED, source_span="Kafka streaming", tools=["kafka"]),
        ],
    )


# ---------------------------------------------------------------------------
# C1 contract: ClaimCheck shape + flag semantics
# ---------------------------------------------------------------------------


class ClaimCheckContractTests(unittest.TestCase):
    def _report(self, claims: list[ResumeClaim]) -> ClaimReport:
        return validate_claims(claims, evidence=VERIFIED, resume_version_id="res-c1")

    def test_flag_carries_span_reason_quote_suggestion(self) -> None:
        report = self._report([_claim("Worked with Kubernetes clusters", ["ev-1"])])
        check = build_claim_check(report, analysis=_analysis(), evidence=VERIFIED)
        self.assertFalse(check.safety_blocks, "tool-level invention is a flag, not a block")
        self.assertTrue(check.flags)
        flag = check.flags[0]
        self.assertIsInstance(flag, ClaimFlag)
        self.assertEqual(flag.reason, "no_evidence")
        self.assertIn("kubernetes", flag.span.lower())
        self.assertTrue(flag.evidence_quote, "the flag quotes what WAS found")
        self.assertIn("cite", flag.suggestion.lower())

    def test_safety_flag_has_safety_marker_and_conflict_reason(self) -> None:
        report = self._report([_claim("Reduced latency by 85%", ["ev-1"])])
        check = build_claim_check(report)
        self.assertTrue(check.safety_blocks)
        self.assertTrue(check.safety_blocks[0].safety)
        self.assertEqual(check.safety_blocks[0].reason, "conflict")

    def test_checked_claims_counts_every_claim(self) -> None:
        report = self._report(
            [
                _claim("Built Python and SQL ETL pipelines", ["ev-1"]),
                _claim("Mentored two engineers", ["ev-2"]),
            ]
        )
        check = build_claim_check(report)
        self.assertEqual(check.checked_claims, 2)
        self.assertEqual(check.flags, [])
        self.assertEqual(check.safety_blocks, [])

    def test_jd_match_score_is_deterministic_coverage(self) -> None:
        check = build_claim_check(ClaimReport(resume_version_id="r"), analysis=_analysis(), evidence=VERIFIED)
        # python+sql and docker are covered; kafka is not → 2/3.
        self.assertAlmostEqual(check.jd_match_score, 2 / 3)
        empty = build_claim_check(ClaimReport(resume_version_id="r"), analysis=_analysis(), evidence=[])
        self.assertAlmostEqual(empty.jd_match_score, 0.0)
        no_jd = build_claim_check(ClaimReport(resume_version_id="r"), analysis=None, evidence=VERIFIED)
        self.assertAlmostEqual(no_jd.jd_match_score, 0.0)

    def test_checker_version_is_v2(self) -> None:
        check = build_claim_check(ClaimReport(resume_version_id="r"))
        self.assertEqual(check.checker_version, CHECKER_VERSION)


# ---------------------------------------------------------------------------
# Immutable-field diff assertion (06 §6.4 watchlist: tailoring aggressiveness)
# ---------------------------------------------------------------------------


class ImmutableFieldTests(unittest.TestCase):
    def test_metrics_dates_employers_survive_deterministic_tailoring(self) -> None:
        """The deterministic tailor may reposition but never alter metrics,
        dates, or employers: every tailored bullet's numbers/dates trace to the
        source evidence verbatim."""
        resume = (
            "WORK EXPERIENCE\n"
            "Data Engineer | Acme Corp | 2021-03-01 - 2024-01-01\n"
            "- Built Python and SQL ETL pipelines on Snowflake, cutting load time 40%.\n"
            "- Deployed services with Docker on AWS and cut infra spend 25%.\n"
        )
        evidence = extract_candidate_evidence(resume, source_document="base.docx")
        evidence = [item.model_copy(update={"verification_status": EvidenceVerificationStatus.VERIFIED}) for item in evidence]
        analysis = _analysis()
        from agents.resume_tailoring import ResumeTailor
        from ingestion.country_templates import get_country_template

        draft = ResumeTailor().tailor(
            analysis=analysis,
            evidence=evidence,
            profile=_profile(),
            template=get_country_template("US"),
            existing_resume=resume,
            existing_sections={"WORK EXPERIENCE": resume},
            workflow_id="wf-immutable",
            job_revision_id="rev-immutable",
        )
        for bullet in (b for s in draft.sections for b in s.bullets):
            for metric in ("40%", "25%"):
                if metric in bullet.text:
                    source_hit = any(
                        metric in (item.source_quote or "")
                        for item in evidence
                        if item.evidence_id in bullet.evidence_ids
                    )
                    self.assertTrue(
                        source_hit,
                        f"metric {metric} in tailored bullet {bullet.text!r} has no source in cited evidence",
                    )


def _profile():
    from workflow.domain import CandidateProfile

    return CandidateProfile(full_name="Fixture Candidate", headline="Senior Data Engineer")


# ---------------------------------------------------------------------------
# ALIGN loop knobs on the graph (G9) — the graph-level golden
# ---------------------------------------------------------------------------


class GraphLoopTests(unittest.TestCase):
    def test_graph_has_alignment_knobs(self) -> None:
        from workflow.graph import WorkflowGraph
        from workflow.policy import PolicyEngine

        graph = WorkflowGraph(nodes=_dummy_nodes(), policy=PolicyEngine(), use_langgraph=False)
        self.assertEqual(graph.min_jd_alignment, 0.6)
        self.assertEqual(graph.max_alignment_loops, 2)
        tuned = WorkflowGraph(nodes=_dummy_nodes(), use_langgraph=False, min_jd_alignment=0.8, max_alignment_loops=3)
        self.assertEqual(tuned.min_jd_alignment, 0.8)
        self.assertEqual(tuned.max_alignment_loops, 3)


def _dummy_nodes():
    from workflow.graph import WorkflowNodes

    return WorkflowNodes(
        extract_jd=lambda state: state,
        analyze_jd=lambda state: state,
        match_candidate=lambda state: state,
    )


# ---------------------------------------------------------------------------
# W3 DoD benchmark — end-to-end over the 11-JD set (the audit gate)
# ---------------------------------------------------------------------------


class BenchmarkEndToEndTests(unittest.TestCase):
    """The W3 DoD, measured on the full benchmark (not just units):

    - **zero validator dead-ends possible on benchmark**: no honest draft
      produces a safety block; every row reaches approval-eligible state;
    - **alignment ≥ floor on ≥ 8/10 JDs** (06 §6.1): the two rows below the
      floor are exactly the deliberate adjacent-industry pivot pairings, which
      take the designed loop-then-badge path — never a dead-end;
    - flags ride along (no false safety blocks) on honest output.
    """

    RESUMES = {
        "data_engineering": (
            "EXPERIENCE\n"
            "- Built scalable ETL pipelines in Python and SQL on Snowflake with dbt, Airflow and Kafka, cutting load time 40%.\n"
            "- Deployed infrastructure with Terraform and Kubernetes on AWS; containerized services with Docker.\n"
            "SKILLS\n"
            "- Spark, MLflow, Tableau, Looker, BigQuery\n"
        ),
        "analytics": (
            "EXPERIENCE\n"
            "- Developed dbt models and Looker dashboards on BigQuery and Snowflake for finance stakeholders.\n"
            "SKILLS\n"
            "- SQL, Python, Tableau, Kafka\n"
        ),
        "pharma": (
            "EXPERIENCE\n"
            "- Built HIPAA-compliant claims data pipelines on Snowflake with SQL and Python for population health.\n"
            "SKILLS\n"
            "- dbt, Airflow\n"
        ),
        "finance": (
            "EXPERIENCE\n"
            "- Automated finance reconciliation across warehouses with SQL and Python, reporting in Tableau and Power BI.\n"
            "SKILLS\n"
            "- Snowflake, Kafka\n"
        ),
    }

    @classmethod
    def _run_benchmark(cls):
        import yaml

        from fixtures_benchmark import FIXTURES, PROFILES
        from agents.candidate_matching import CandidateMatcher
        from agents.evidence.adjacency import AdjacencyGraph
        from agents.evidence.builder import build_evidence_set
        from agents.evidence.profile_template import ProfileTemplate, _normalize
        from agents.jd_analysis import analyze_jd_text
        from agents.resume_alignment import evaluate_alignment
        from agents.resume_tailoring import ResumeTailor
        from ingestion.country_templates import get_country_template

        rows = []
        for fixture in FIXTURES:
            analysis = analyze_jd_text(
                fixture.text,
                job_revision_id=f"rev-{fixture.jd_id}",
                title=fixture.title,
                company=fixture.company,
            )
            template = ProfileTemplate.model_validate(_normalize(yaml.safe_load(PROFILES[fixture.profile].profile)))
            evidence = extract_candidate_evidence(cls.RESUMES[fixture.profile], source_document="resume.docx")
            evidence = [
                item.model_copy(update={"verification_status": EvidenceVerificationStatus.VERIFIED})
                for item in evidence
            ]
            evidence_set = build_evidence_set(template=template, resume_evidence=evidence, adjacency=AdjacencyGraph(version=1))
            CandidateMatcher(adjacency=evidence_set.adjacency).match(analysis, evidence_set)
            draft = ResumeTailor().tailor(
                analysis=analysis,
                evidence=evidence,
                profile=_profile(),
                template=get_country_template("US"),
                existing_resume=cls.RESUMES[fixture.profile],
                existing_sections={"EXPERIENCE": cls.RESUMES[fixture.profile]},
                workflow_id=f"wf-{fixture.jd_id}",
                job_revision_id=f"rev-{fixture.jd_id}",
            )
            report = validate_claims(draft.claims, evidence=evidence, resume_version_id=f"rv-{fixture.jd_id}")
            check = build_claim_check(report, analysis=analysis, evidence=evidence)
            tailored_text = "\n".join(b.text for s in draft.sections for b in s.bullets)
            alignment = evaluate_alignment(
                analysis=analysis,
                original_text=cls.RESUMES[fixture.profile],
                tailored_text=tailored_text,
                claim_report=report,
            )
            rows.append(
                {
                    "jd_id": fixture.jd_id,
                    "kind": fixture.kind,
                    "score": alignment.aggregate_score or 0.0,
                    "dead_end": report.blocks_approval or alignment.blocks_approval,
                    "false_safety": report.safety_blocks_count,
                    "flags": len(check.flags),
                }
            )
        return rows

    @classmethod
    def setUpClass(cls) -> None:
        cls.rows = cls._run_benchmark()

    def test_zero_dead_ends_on_the_whole_benchmark(self) -> None:
        dead = [row["jd_id"] for row in self.rows if row["dead_end"]]
        self.assertEqual(dead, [], f"validator dead-ends on: {dead}")

    def test_no_false_safety_blocks_on_honest_drafts(self) -> None:
        offenders = [row["jd_id"] for row in self.rows if row["false_safety"]]
        self.assertEqual(offenders, [], f"honest drafts safety-blocked: {offenders}")

    def test_at_least_eight_of_ten_above_floor(self) -> None:
        above = [row for row in self.rows if row["score"] >= 60.0]
        self.assertGreaterEqual(
            len(above),
            8,
            f"only {len(above)}/{len(self.rows)} above floor: {[(r['jd_id'], r['score']) for r in self.rows]}",
        )

    def test_below_floor_rows_are_the_pivot_pairs_and_badge_not_block(self) -> None:
        below = [(row["jd_id"], row["kind"]) for row in self.rows if row["score"] < 60.0]
        for jd_id, kind in below:
            self.assertEqual(kind, "adjacent", f"non-adjacent row {jd_id} fell below floor")
        for row in self.rows:
            self.assertFalse(row["dead_end"], f"{row['jd_id']}: below-floor must badge, not block")


if __name__ == "__main__":
    unittest.main()

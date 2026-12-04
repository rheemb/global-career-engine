"""Phase 10 tests for evidence-backed resume tailoring.

Hermetic: synthetic resume/evidence, fake models, temporary template checks. No
network, no live model, no browser, no external submission.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ingestion.candidate_evidence import (
    build_profile_and_evidence,
    evidence_index,
    evidence_authority_fingerprint,
    evidence_version,
    extract_candidate_evidence,
    extract_metrics,
    profile_and_evidence_from_resume,
    verify_all,
)
from agents.claim_validation import ClaimValidator, build_claim_check, revise_claim, validate_claims
from ingestion.country_templates import (
    CountryTemplate,
    MissingCountryTemplateError,
    get_country_template,
    template_regions,
)
from workflow.domain import (
    CandidateEvidence,
    CandidateProfile,
    EvidenceMetric,
    EvidenceVerificationStatus,
    ExecutionMode,
    InitiatorSource,
    JDAnalysis,
    JDRequirement,
    RequirementKind,
    ResumeClaim,
    TargetCountry,
    WorkflowInitiator,
    WorkflowState,
)
from ingestion.base_resume_tracker import derive_constraints_from_sections
from agents.resume_tailoring import (
    STRATEGY_MODEL,
    ResumeTailor,
    build_base_resume_tracker_node,
    build_tailoring_nodes,
    infer_industry_context,
    persist_tailoring,
    render_draft_html,
    resume_version_from_draft,
    tailor_resume,
)
from db.workflow_store import WorkflowStore

from agents import resume_render as pdf_module


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

RESUME_SECTIONS = {
    "name": "Alex Doe",
    "contact": "alex@example.com | +1 (555) 123-4567",
    "email": "alex@example.com",
    "SUMMARY": "Senior Data Engineer with 8 years of experience.",
    "WORK EXPERIENCE": (
        "Acme Corp 2020 - Present\n"
        "- Built Python and SQL data pipelines on AWS using Spark and Airflow, reducing processing time by 40%.\n"
        "- Improved data governance and compliance reporting for credit risk datasets.\n"
        "Globex 2017 - 2020\n"
        "- Developed Snowflake and dbt models for finance analytics."
    ),
    "PROJECTS": "- Open-source data quality toolkit.",
    "EDUCATION": "- B.S. Computer Science, State University",
    "TECHNICAL SKILLS": "Languages: Python, SQL\nCloud: AWS",
}

RESUME_TEXT = "\n".join(
    [
        "Alex Doe",
        "alex@example.com | +1 (555) 123-4567",
        "SUMMARY",
        RESUME_SECTIONS["SUMMARY"],
        "WORK EXPERIENCE",
        *RESUME_SECTIONS["WORK EXPERIENCE"].splitlines(),
        "PROJECTS",
        RESUME_SECTIONS["PROJECTS"],
        "EDUCATION",
        RESUME_SECTIONS["EDUCATION"],
        "TECHNICAL SKILLS",
        *RESUME_SECTIONS["TECHNICAL SKILLS"].splitlines(),
    ]
)


class _FakeModel:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def invoke(self, prompt):
        self.calls.append(prompt)
        return self.response


def _library(verify: bool = True):
    return build_profile_and_evidence(
        RESUME_TEXT,
        source_document="resume.docx",
        source_sections=RESUME_SECTIONS,
        approved_by="candidate",
        verify=verify,
    )


def _analysis() -> JDAnalysis:
    return JDAnalysis(
        job_revision_id="rev-1",
        requirements=[
            JDRequirement(requirement_id="REQ-001", text="Python and SQL", kind=RequirementKind.REQUIRED, skills=["python", "sql"]),
            JDRequirement(requirement_id="REQ-002", text="Snowflake", kind=RequirementKind.REQUIRED, tools=["snowflake"]),
            JDRequirement(requirement_id="REQ-003", text="Kubernetes (e.g.)", kind=RequirementKind.PREFERRED, tools=["kubernetes"], is_example=True),
        ],
        skills=["python", "sql"],
        tools=["snowflake", "kubernetes"],
    )


def _evidence(
    evidence_id: str,
    quote: str,
    *,
    employer: str = "Acme",
    skills=(),
    tools=(),
    metrics=(),
    fact_type: str = "experience",
    verified: bool = True,
    start: str = "",
    end: str = "",
) -> CandidateEvidence:
    return CandidateEvidence(
        evidence_id=evidence_id,
        source_document="resume.docx",
        source_quote=quote,
        fact_type=fact_type,
        employer=employer,
        start_date=start,
        end_date=end,
        approved_skills=list(skills),
        approved_tools=list(tools),
        metrics=[EvidenceMetric(description=desc, value=value, unit=unit) for desc, value, unit in metrics],
        verification_status=EvidenceVerificationStatus.VERIFIED if verified else EvidenceVerificationStatus.UNVERIFIED,
    )


def _claim(text: str, evidence_ids, section: str = "Experience") -> ResumeClaim:
    return ResumeClaim(section=section, text=text, evidence_ids=list(evidence_ids))


# ---------------------------------------------------------------------------
# Country templates
# ---------------------------------------------------------------------------


class CountryTemplateTests(unittest.TestCase):
    def test_us_and_eu_are_explicit(self) -> None:
        self.assertEqual(get_country_template("us").region, "US")
        self.assertEqual(get_country_template("de").region, "EU")
        self.assertEqual(template_regions(), ["EU", "US"])

    def test_unmapped_region_raises_no_silent_fallback(self) -> None:
        with self.assertRaises(MissingCountryTemplateError):
            get_country_template("gb")
        with self.assertRaises(MissingCountryTemplateError):
            get_country_template("")

    def test_template_files_exist(self) -> None:
        self.assertTrue(get_country_template("US").require_template_file().exists())
        self.assertTrue(get_country_template("EU").require_template_file().exists())


# ---------------------------------------------------------------------------
# Candidate evidence / profile
# ---------------------------------------------------------------------------


class CandidateEvidenceTests(unittest.TestCase):
    def test_extraction_carries_spans_scope_and_metrics(self) -> None:
        evidence = extract_candidate_evidence(RESUME_TEXT, source_document="resume.docx")
        self.assertTrue(evidence)
        for item in evidence:
            self.assertTrue(item.source_span)
            self.assertTrue(item.source_quote)
        acme = [item for item in evidence if item.employer == "Acme Corp"]
        self.assertTrue(acme)
        self.assertIn("40%", " ".join(metric.description for item in acme for metric in item.metrics))
        self.assertTrue(any("python" in item.approved_skills for item in acme))

    def test_evidence_ids_are_deterministic(self) -> None:
        first = extract_candidate_evidence(RESUME_TEXT, source_document="resume.docx")
        second = extract_candidate_evidence(RESUME_TEXT, source_document="resume.docx")
        self.assertEqual([item.evidence_id for item in first], [item.evidence_id for item in second])
        self.assertEqual(evidence_version(first), evidence_version(second))

    def test_evidence_authority_fingerprint_tracks_confirmation_and_correction(self) -> None:
        raw = extract_candidate_evidence("EXPERIENCE\n- Supported synthetic Python pipelines", source_document="synthetic.txt")
        self.assertEqual(len(raw), 1)
        confirmed = verify_all(raw, approved_by="synthetic-owner")
        corrected = [confirmed[0].model_copy(update={"source_quote": "Supported synthetic SQL pipelines"})]
        rejected = [confirmed[0].model_copy(update={"verification_status": EvidenceVerificationStatus.REJECTED})]
        self.assertEqual(evidence_version(raw), evidence_version(confirmed))  # legacy identity only
        self.assertNotEqual(evidence_authority_fingerprint(raw), evidence_authority_fingerprint(confirmed))
        self.assertNotEqual(evidence_authority_fingerprint(confirmed), evidence_authority_fingerprint(corrected))
        self.assertNotEqual(evidence_authority_fingerprint(confirmed), evidence_authority_fingerprint(rejected))
        self.assertEqual(evidence_authority_fingerprint(raw), evidence_authority_fingerprint(extract_candidate_evidence("EXPERIENCE\n- Supported synthetic Python pipelines", source_document="synthetic.txt")))

    def test_evidence_starts_unverified_and_can_be_confirmed(self) -> None:
        raw = extract_candidate_evidence(RESUME_TEXT, source_document="resume.docx")
        self.assertTrue(all(item.verification_status is EvidenceVerificationStatus.UNVERIFIED for item in raw))
        confirmed = verify_all(raw, approved_by="candidate")
        self.assertTrue(all(item.verification_status is EvidenceVerificationStatus.VERIFIED for item in confirmed))

    def test_profile_from_sections(self) -> None:
        profile, _ = _library()
        self.assertEqual(profile.full_name, "Alex Doe")
        self.assertIn("alex@example.com", profile.emails)
        self.assertIn("python", profile.skills)
        self.assertIn("sql", profile.skills)
        employers = {entry.employer for entry in profile.employment}
        self.assertIn("Acme Corp", employers)
        self.assertIn("Globex", employers)
        self.assertTrue(profile.evidence_version)

    def test_metric_extraction_rejects_bare_years(self) -> None:
        metrics = extract_metrics("Worked from 2019 to 2022 on analytics")
        self.assertFalse(any(metric.unit.lower() == "years" for metric in metrics))


# ---------------------------------------------------------------------------
# Claim validation (adversarial)
# ---------------------------------------------------------------------------


class ClaimValidationTests(unittest.TestCase):
    def test_verbatim_claim_is_supported(self) -> None:
        evidence = [_evidence("ev-1", "Built Python and SQL pipelines", skills=["python", "sql"])]
        report = validate_claims([_claim("Built Python and SQL pipelines", ["ev-1"])], evidence=evidence, resume_version_id="res-1")
        self.assertEqual(report.unsupported_count, 0)
        self.assertEqual(report.ambiguous_count, 0)
        self.assertFalse(report.blocks_approval)

    def test_invented_tool_is_blocked(self) -> None:
        evidence = [_evidence("ev-1", "Built Python pipelines", skills=["python"])]
        report = validate_claims([_claim("Built Python and Kubernetes pipelines", ["ev-1"])], evidence=evidence, resume_version_id="res-1")
        self.assertEqual(report.unsupported_count, 1)
        self.assertIn("kubernetes", " ".join(report.claims[0].unsupported_spans).lower())

    def test_metric_inflation_is_blocked(self) -> None:
        evidence = [_evidence("ev-1", "Reduced latency by 20%", metrics=[("20%", "20", "%")])]
        report = validate_claims([_claim("Reduced latency by 80%", ["ev-1"])], evidence=evidence, resume_version_id="res-1")
        self.assertEqual(report.unsupported_count, 1)

    def test_fabricated_credential_is_blocked(self) -> None:
        evidence = [_evidence("ev-1", "Built data pipelines with Python", skills=["python"])]
        report = validate_claims([_claim("AWS Certified Solutions Architect", ["ev-1"])], evidence=evidence, resume_version_id="res-1")
        self.assertEqual(report.unsupported_count, 1)

    def test_employer_transfer_is_blocked(self) -> None:
        evidence = [_evidence("ev-1", "Used Snowflake for finance analytics", employer="Acme", tools=["snowflake"])]
        report = validate_claims([_claim("Used Snowflake at Globex", ["ev-1"])], evidence=evidence, resume_version_id="res-1")
        self.assertEqual(report.unsupported_count, 1)
        self.assertIn("globex", " ".join(report.claims[0].unsupported_spans).lower())

    def test_cited_compound_tool_in_accomplishment_is_supported(self) -> None:
        for tool in ("AWS Glue", "Delta Lake"):
            with self.subTest(tool=tool):
                bullet = f"Improved pipeline reliability with {tool}."
                evidence = [_evidence("ev-1", bullet, employer="Company A")]
                report = validate_claims([_claim(bullet, ["ev-1"])], evidence=evidence, resume_version_id="res-1")
                self.assertEqual(report.claims[0].support_status.value, "SUPPORTED")
                self.assertFalse(report.blocks_approval)

    def test_compound_tool_exception_does_not_mask_employer_transfer(self) -> None:
        evidence = [_evidence("ev-1", "Improved pipeline reliability with AWS Glue.", employer="Company A")]
        cases = (
            ("Improved pipeline reliability at Company B.", "Company B"),
            ("Improved pipeline reliability with AWS Glue at Company B.", "Company B"),
            ("Worked with AWS Glue.", "AWS Glue"),
            ("Worked at AWS Glue.", "AWS Glue"),
            ("Improved pipeline reliability with Delta Lake.", "Delta Lake"),
        )
        for bullet, employer in cases:
            with self.subTest(bullet=bullet):
                report = validate_claims([_claim(bullet, ["ev-1"])], evidence=evidence, resume_version_id="res-1")
                self.assertTrue(report.blocks_approval)
                self.assertIn(f"employer not in evidence scope: {employer}", report.claims[0].unsupported_reasons)

    def test_responsibility_inflation_blocks_as_ambiguous(self) -> None:
        evidence = [_evidence("ev-1", "Assisted with the data migration", skills=["python"])]
        report = validate_claims([_claim("Led the data migration", ["ev-1"])], evidence=evidence, resume_version_id="res-1")
        self.assertEqual(report.ambiguous_count, 1)
        # C1 (W3): responsibility inflation is a *flag* — it rides along with a
        # badge instead of blocking (no fabricated metric/date/employer/credential).
        self.assertFalse(report.blocks_approval)

    def test_unverified_evidence_is_ambiguous(self) -> None:
        evidence = [_evidence("ev-1", "Built Python pipelines", skills=["python"], verified=False)]
        report = validate_claims([_claim("Built Python pipelines", ["ev-1"])], evidence=evidence, resume_version_id="res-1")
        self.assertEqual(report.ambiguous_count, 1)
        # C1 (W3): ambiguous support is a flag, not a block.
        self.assertFalse(report.blocks_approval)
        check = build_claim_check(report)
        self.assertTrue(check.flags)
        self.assertFalse(check.safety_blocks)

    def test_unknown_evidence_id_is_unsupported(self) -> None:
        report = validate_claims([_claim("Built Python pipelines", ["ev-missing"])], evidence=[], resume_version_id="res-1")
        self.assertEqual(report.unsupported_count, 1)

    def test_generated_text_without_evidence_is_flagged_not_blocked(self) -> None:
        # C1 (W3): a no-evidence claim without fabricated content is a *flag*
        # ("no_evidence") — it rides along with a badge, never a dead-end.
        report = validate_claims([_claim("Expert in quantum computing", [])], evidence=[], resume_version_id="res-1")
        self.assertEqual(report.unsupported_count, 1)
        self.assertFalse(report.blocks_approval)
        check = build_claim_check(report)
        self.assertEqual(check.flags[0].reason, "no_evidence")
        self.assertFalse(check.safety_blocks)
        self.assertTrue(check.flags[0].suggestion)

    def test_generated_text_with_invented_metric_is_a_safety_block(self) -> None:
        # The C1 safety floor: fabricated metrics block even with no evidence.
        report = validate_claims([_claim("Cut processing time by 43%", [])], evidence=[], resume_version_id="res-1")
        self.assertTrue(report.blocks_approval)
        self.assertGreaterEqual(report.safety_blocks_count, 1)
        check = build_claim_check(report)
        self.assertTrue(check.safety_blocks)
        self.assertIn("43%", " ".join(flag.span for flag in check.safety_blocks))

    def test_explicit_jd_enhanced_claim_is_still_validated(self) -> None:
        # A jd_enhanced claim that introduces a fabricated DOMAIN is a safety
        # block (evidence-locked in both modes); unsupported tools are flags.
        evidence = [_evidence("ev-1", "Built Python pipelines", skills=["python"])]
        claim = ResumeClaim(section="Experience", text="Implemented fraud detection for credit card risk", evidence_ids=["ev-1"], claim_type="jd_enhanced")
        report = validate_claims([claim], evidence=evidence, resume_version_id="res-1")
        self.assertTrue(report.unsupported_count >= 1 or report.ambiguous_count >= 1)
        self.assertTrue(report.blocks_approval, "fabricated domain experience is a safety block")
        check = build_claim_check(report)
        self.assertTrue(check.safety_blocks)
        self.assertTrue(any(flag.reason == "conflict" for flag in check.safety_blocks))

    def test_human_edit_is_revalidated(self) -> None:
        evidence = [_evidence("ev-1", "Built Python pipelines", skills=["python"])]
        original = _claim("Built Python pipelines", ["ev-1"])
        edited = revise_claim(original, "Built Python and Kubernetes pipelines")
        self.assertEqual(edited.support_status.value, "UNSUPPORTED")
        report = validate_claims([edited], evidence=evidence, resume_version_id="res-1")
        self.assertEqual(report.unsupported_count, 1)

    def test_semantic_model_only_downgrades(self) -> None:
        evidence = [_evidence("ev-1", "Built Python pipelines", skills=["python"])]
        supported = _claim("Built Python pipelines", ["ev-1"])

        downgrade = ClaimValidator(model=_FakeModel(json.dumps({"supported": False, "reason": "unclear"})))
        report = downgrade.validate([supported], evidence=evidence, resume_version_id="res-1")
        self.assertEqual(report.ambiguous_count, 1)

        # A model verdict can never upgrade an unsupported claim.
        upgrade = ClaimValidator(model=_FakeModel(json.dumps({"supported": True, "reason": "trust me"})))
        unsupported = _claim("Built Kubernetes pipelines", ["ev-1"])
        report = upgrade.validate([unsupported], evidence=evidence, resume_version_id="res-1")
        self.assertEqual(report.unsupported_count, 1)


# ---------------------------------------------------------------------------
# Tailoring
# ---------------------------------------------------------------------------


class TailoringTests(unittest.TestCase):
    def test_rewrite_count_uses_cited_source_after_reordering(self) -> None:
        from src.agents.resume_tailoring import DraftBullet, _tailoring_observability

        a = "Maintained analytics systems using SQL."
        b = "Automated Python checks for daily processing."
        citations = {"a": _evidence("a", a), "b": _evidence("b", b)}
        retained = [DraftBullet(text=b, evidence_ids=["b"]), DraftBullet(text=a, evidence_ids=["a"])]
        observed = _tailoring_observability([a, b], retained, _analysis(), citations)
        self.assertEqual(observed["bullets_changed"], 0)
        self.assertEqual([row["base_bullet"] for row in observed["details"]], [b, a])
        rewritten = retained[1].model_copy(update={"text": "Used SQL to maintain analytics systems."})
        unbound = DraftBullet(text="Built SQL reports.", evidence_ids=[])
        observed = _tailoring_observability([a, b], [retained[0], rewritten, unbound], _analysis(), citations)
        self.assertEqual(observed["bullets_changed"], 1)
        self.assertEqual(observed["meaningful_jd_aligned_changes"], 1)

    def test_deterministic_alignment_keeps_authored_text_and_ignores_partial_keywords(self) -> None:
        analysis = _analysis().model_copy(update={"requirements": [], "skills": ["ai", "llm", "airflow"], "tools": [], "domain_terms": []})
        source = "Automated daily fulfillment and monitored Airflow workflows."
        evidence = _evidence("fixture", source, employer="Example Employer", skills=["airflow"])

        tailored, rationale = ResumeTailor()._jd_aligned_bullet(source, evidence, analysis)

        self.assertEqual(tailored, source)
        self.assertIn("JD overlap: airflow", rationale)
        self.assertNotIn("overlap: ai,", rationale)
        self.assertNotIn("llm", rationale)

    def test_tailor_links_claims_to_verified_evidence(self) -> None:
        profile, evidence = _library()
        draft, report = tailor_resume(
            analysis=_analysis(),
            evidence=evidence,
            profile=profile,
            template=get_country_template("US"),
            existing_resume=RESUME_TEXT,
            existing_sections=RESUME_SECTIONS,
            workflow_id="wf-1",
            job_revision_id="rev-1",
        )
        known = {item.evidence_id for item in evidence}
        self.assertTrue(draft.claims)
        for claim in draft.claims:
            self.assertTrue(set(claim.evidence_ids) <= known)
        self.assertFalse(report.blocks_approval)
        self.assertTrue(draft.digest.startswith("sha256:"))

    def test_deterministic_bullets_rank_jd_matches_and_cite_each_employer_within_limits(self) -> None:
        employers = {"Example A": 5, "Example B": 3, "Example C": 2}
        evidence = []
        for employer in employers:
            evidence.append(_evidence(f"{employer}-first", "Recorded meeting notes.", employer=employer))
            evidence.extend(
                _evidence(f"{employer}-{index}", "Built recurring SQL reports.", employer=employer, skills=["sql"])
                for index in range(6)
            )
        draft, _ = tailor_resume(
            analysis=_analysis(),
            evidence=evidence,
            profile=CandidateProfile(profile_id="synthetic"),
            template=get_country_template("US"),
            existing_resume="",
            workflow_id="wf-format",
            job_revision_id="rev-1",
        )
        experience = next(section for section in draft.sections if section.name == "Experience")
        source_by_id = {item.evidence_id: item for item in evidence}
        self.assertEqual(
            {employer: sum(bullet.group == employer for bullet in experience.bullets) for employer in employers},
            employers,
        )
        for bullet in experience.bullets:
            self.assertEqual(len(bullet.evidence_ids), 1)
            source = source_by_id[bullet.evidence_ids[0]]
            self.assertEqual(source.employer, bullet.group)
            self.assertIn("SQL", source.source_quote)
            self.assertIn("REQ-001", bullet.requirement_ids)

    def test_tailor_does_not_invent_missing_jd_skills(self) -> None:
        profile, evidence = _library()
        draft, _ = tailor_resume(
            analysis=_analysis(),
            evidence=evidence,
            profile=profile,
            template=get_country_template("US"),
            existing_resume=RESUME_TEXT,
            existing_sections=RESUME_SECTIONS,
            workflow_id="wf-1",
            job_revision_id="rev-1",
        )
        skills = " ".join(
            bullet.text for section in draft.sections if section.name == "Skills" for bullet in section.bullets
        ).lower()
        self.assertNotIn("kubernetes", skills)  # JD-only example skill is not in the resume

    def test_tailor_retains_original_without_evidence_and_does_not_block(self) -> None:
        profile, _ = _library()
        draft, report = tailor_resume(
            analysis=_analysis(),
            evidence=[],
            profile=profile,
            template=get_country_template("US"),
            existing_resume=RESUME_TEXT,
            existing_sections=RESUME_SECTIONS,
            workflow_id="wf-1",
            job_revision_id="rev-1",
        )
        # Destination change: with no verified evidence the claims are UNSUPPORTED
        # and block approval (the source's jd_enhanced bypass is removed).
        self.assertTrue(report.blocks_approval)
        self.assertTrue(any(claim.support_status.value == "UNSUPPORTED" for claim in report.claims))
        skills = [s for s in draft.sections if s.name == "Skills"]
        self.assertTrue(not skills or not skills[0].bullets)

    def test_digest_is_stable_and_country_sensitive(self) -> None:
        profile, evidence = _library()
        kwargs = dict(
            analysis=_analysis(),
            evidence=evidence,
            profile=profile,
            existing_resume=RESUME_TEXT,
            existing_sections=RESUME_SECTIONS,
            workflow_id="wf-1",
            job_revision_id="rev-1",
        )
        us_draft, _ = tailor_resume(template=get_country_template("US"), **kwargs)
        us_again, _ = tailor_resume(template=get_country_template("US"), **kwargs)
        eu_draft, _ = tailor_resume(template=get_country_template("EU"), **kwargs)
        self.assertEqual(us_draft.digest, us_again.digest)
        self.assertNotEqual(us_draft.digest, eu_draft.digest)

    def test_model_strategy_invented_tool_is_caught_by_validator(self) -> None:
        profile, evidence = _library()
        index = evidence_index(evidence)
        first_id = next(iter(index))
        response = json.dumps(
            {
                "summary": "Data engineer.",
                "bullets": [
                    {"section": "Experience", "text": "Built Kubernetes platforms with Python", "evidence_ids": [first_id]}
                ],
                "skills": ["python"],
            }
        )
        draft, report = tailor_resume(
            analysis=_analysis(),
            evidence=evidence,
            profile=profile,
            template=get_country_template("US"),
            existing_resume=RESUME_TEXT,
            existing_sections=RESUME_SECTIONS,
            workflow_id="wf-1",
            job_revision_id="rev-1",
            model=_FakeModel(response),
            strategy="model",
        )
        # C1 (W3): the invented TOOL is a *flag* (tool-level JD wording, not a
        # fabricated domain/metric/employer) — caught and named, rides along.
        self.assertFalse(report.blocks_approval)
        self.assertGreaterEqual(report.unsupported_count, 1)
        self.assertTrue(
            any("kubernetes" in " ".join(claim.unsupported_spans).lower() for claim in report.claims)
        )
        profile, evidence = _library()
        draft, report = tailor_resume(
            analysis=_analysis(),
            evidence=evidence,
            profile=profile,
            template=get_country_template("US"),
            existing_resume=RESUME_TEXT,
            existing_sections=RESUME_SECTIONS,
            workflow_id="wf-1",
            job_revision_id="rev-1",
        )
        version = resume_version_from_draft(draft, claim_report_id=report.report_id)
        self.assertEqual(version.digest, draft.digest)
        self.assertEqual(version.claim_report_id, report.report_id)


# ---------------------------------------------------------------------------
# Industry Context Translation
# ---------------------------------------------------------------------------


def _credit_card_analysis() -> JDAnalysis:
    return JDAnalysis(
        job_revision_id="rev-cc",
        summary="Credit card banking platform hiring a data engineer for payments data.",
        requirements=[
            JDRequirement(requirement_id="REQ-1", text="Python and SQL for credit card data", kind=RequirementKind.REQUIRED, skills=["python", "sql"]),
            JDRequirement(requirement_id="REQ-2", text="Fraud detection experience", kind=RequirementKind.PREFERRED, tools=["fraud"]),
        ],
        skills=["python", "sql"],
        tools=[],
        domain_terms=["banking", "credit card", "payments"],
    )


def _finance_evidence() -> CandidateEvidence:
    return _evidence(
        "ev-fin-1",
        "Built data pipelines for financial transactions",
        employer="Acme Bank",
        skills=["python", "sql"],
    )


class IndustryContextTranslationTests(unittest.TestCase):
    def _kwargs(self) -> dict:
        profile, _ = _library()
        return dict(
            analysis=_credit_card_analysis(),
            evidence=[_finance_evidence()],
            profile=profile,
            template=get_country_template("US"),
            existing_resume=RESUME_TEXT,
            existing_sections=RESUME_SECTIONS,
            workflow_id="wf-cc",
            job_revision_id="rev-cc",
        )

    def test_industry_context_inferred_from_credit_card_jd(self) -> None:
        self.assertEqual(infer_industry_context(_credit_card_analysis()), "Financial Services / Banking")
        # An explicit user-supplied context always wins over inference.
        self.assertEqual(infer_industry_context(_credit_card_analysis(), "Wealth Management"), "Wealth Management")

    def test_compliant_rewrite_uses_banking_terms_without_hallucination(self) -> None:
        response = json.dumps(
            {
                "summary": "Data engineer with banking data experience.",
                "rewritten_bullets": [
                    {
                        "section": "Experience",
                        "text": "Engineered high-volume data pipelines processing financial transactions, supporting credit card authorization systems.",
                        "evidence_ids": ["ev-fin-1"],
                    }
                ],
                "skills": ["Python", "SQL"],
                "claim_map": [
                    {"phrase": "credit card authorization systems", "evidence_ids": ["ev-fin-1"]}
                ],
            }
        )
        draft, report = tailor_resume(model=_FakeModel(response), strategy=STRATEGY_MODEL, **self._kwargs())
        experience = " ".join(
            bullet.text for section in draft.sections if section.name == "Experience" for bullet in section.bullets
        )
        self.assertIn("credit card authorization", experience)
        self.assertEqual(draft.target_industry_context, "Financial Services / Banking")
        self.assertFalse(report.blocks_approval)

    def test_hallucinated_domain_tool_is_blocked_and_flagged(self) -> None:
        response = json.dumps(
            {
                "summary": "Banking data engineer.",
                "rewritten_bullets": [
                    {
                        "section": "Experience",
                        "text": "Implemented fraud detection models for credit card transactions.",
                        "evidence_ids": ["ev-fin-1"],
                    }
                ],
                "missing_evidence_flags": [{"requirement": "Fraud detection experience"}],
            }
        )
        draft, report = tailor_resume(model=_FakeModel(response), strategy=STRATEGY_MODEL, **self._kwargs())
        self.assertTrue(report.blocks_approval)
        self.assertTrue(any("fraud" in " ".join(claim.unsupported_spans).lower() for claim in report.claims))
        self.assertTrue(draft.missing_evidence_flags)
        self.assertTrue(any("fraud" in flag.lower() for flag in draft.missing_evidence_flags))

    def test_operator_summary_is_retained_verbatim_over_model_rewrite(self) -> None:
        # The operator's own summary is authoritative input: the model's
        # rewrite is not applied over it (the bullets are the tailoring
        # surface). Claim validation still reviews the retained text.
        response = json.dumps(
            {
                "summary": "Data engineer with insurance domain experience. Strong in Python and SQL.",
                "rewritten_bullets": [
                    {
                        "section": "Experience",
                        "text": "Engineered credit card data pipelines using Python and SQL.",
                        "evidence_ids": ["ev-fin-1"],
                    }
                ],
            }
        )
        draft, report = tailor_resume(model=_FakeModel(response), strategy=STRATEGY_MODEL, **self._kwargs())
        summary = next((section.text for section in draft.sections if section.name == "Summary"), "")
        self.assertEqual(summary, RESUME_SECTIONS["SUMMARY"])
        self.assertFalse(report.blocks_approval)

    def test_model_summary_with_unbacked_domain_is_dropped_not_blocking(self) -> None:
        # Without an operator summary the model's proposal is used, but
        # unbacked domain sentences are dropped instead of blocking.
        kwargs = self._kwargs()
        kwargs["existing_sections"] = {k: v for k, v in kwargs["existing_sections"].items() if k != "SUMMARY"}
        response = json.dumps(
            {
                "summary": "Data engineer with insurance domain experience. Strong in Python and SQL.",
                "rewritten_bullets": [
                    {
                        "section": "Experience",
                        "text": "Engineered credit card data pipelines using Python and SQL.",
                        "evidence_ids": ["ev-fin-1"],
                    }
                ],
            }
        )
        draft, report = tailor_resume(model=_FakeModel(response), strategy=STRATEGY_MODEL, **kwargs)
        summary = next((section.text for section in draft.sections if section.name == "Summary"), "")
        self.assertNotIn("insurance", summary.lower())
        all_spans = " ".join(" ".join(claim.unsupported_spans) for claim in report.claims).lower()
        self.assertNotIn("insurance", all_spans)
        self.assertFalse(report.blocks_approval)

    def test_missing_requirement_is_flagged_not_hallucinated(self) -> None:
        response = json.dumps(
            {
                "summary": "Banking data engineer.",
                "rewritten_bullets": [
                    {
                        "section": "Experience",
                        "text": "Engineered credit card data pipelines using Python and SQL.",
                        "evidence_ids": ["ev-fin-1"],
                    }
                ],
            }
        )
        draft, report = tailor_resume(model=_FakeModel(response), strategy=STRATEGY_MODEL, **self._kwargs())
        experience = " ".join(
            bullet.text for section in draft.sections if section.name == "Experience" for bullet in section.bullets
        )
        self.assertNotIn("fraud", experience.lower())
        self.assertTrue(any("MISSING_EVIDENCE" in flag for flag in draft.missing_evidence_flags))
        self.assertTrue(any("Fraud detection experience" in flag for flag in draft.missing_evidence_flags))
        self.assertFalse(report.blocks_approval)

    def test_prompt_injects_industry_context_and_raw_evidence(self) -> None:
        model = _FakeModel(json.dumps({"summary": "", "rewritten_bullets": []}))
        tailor_resume(model=model, strategy=STRATEGY_MODEL, **self._kwargs())
        prompt = model.calls[0]
        self.assertIn("TARGET_INDUSTRY_CONTEXT", prompt)
        self.assertIn("Financial Services / Banking", prompt)
        self.assertIn("ev-fin-1", prompt)
        self.assertIn("Built data pipelines for financial transactions", prompt)
        self.assertIn("Google XYZ", prompt)
        self.assertIn("Do not invent a measure", prompt)

    def test_model_requirements_list_opener_retains_exact_cited_source(self) -> None:
        kwargs = self._kwargs()
        source = kwargs["evidence"][0].source_quote
        kwargs.update(existing_resume=f"- {source}", existing_sections={"EXPERIENCE": f"- {source}"})
        response = json.dumps({"rewritten_bullets": [{
            "section": "Experience",
            "text": "For Python, SQL requirements, built data pipelines for financial transactions.",
            "evidence_ids": ["ev-fin-1"],
        }]})
        draft, report = tailor_resume(model=_FakeModel(response), strategy=STRATEGY_MODEL, **kwargs)
        experience = next(section for section in draft.sections if section.name == "Experience")
        self.assertEqual([bullet.text for bullet in experience.bullets], [source])
        self.assertEqual(experience.bullets[0].evidence_ids, ["ev-fin-1"])
        self.assertFalse(report.blocks_approval)


    def test_operator_summary_years_are_aligned_to_jd_truth(self) -> None:
        # Operator summary retained, years phrase aligned upward only as far as
        # the resume's own dates support (2015 -> 2025 = 10 years; JD wants 10+).
        kwargs = self._kwargs()
        kwargs["evidence"] = [
            _evidence("ev-fin-1", "Built data pipelines for financial transactions", employer="Acme Bank", skills=["python", "sql"], start="2015", end="2025")
        ]
        kwargs["analysis"] = _credit_card_analysis().model_copy(update={"years_experience": 10})
        response = json.dumps(
            {
                "summary": "Ignored: the operator summary wins.",
                "rewritten_bullets": [
                    {
                        "section": "Experience",
                        "text": "Engineered credit card data pipelines using Python and SQL.",
                        "evidence_ids": ["ev-fin-1"],
                    }
                ],
            }
        )
        draft, report = tailor_resume(model=_FakeModel(response), strategy=STRATEGY_MODEL, **kwargs)
        summary = next((section.text for section in draft.sections if section.name == "Summary"), "")
        self.assertEqual(summary, "Senior Data Engineer with 10+ years of experience.")
        # Input-derived edit: the summary is not re-claimed, so its own metrics
        # can never trip the fabrication safety floor.
        self.assertFalse(any(claim.section == "Summary" for claim in report.claims))
        self.assertFalse(report.blocks_approval)

    def test_model_skills_bullet_run_together_is_repaired(self) -> None:
        response = json.dumps(
            {
                "rewritten_bullets": [
                    {
                        "section": "Experience",
                        "text": "Engineered credit card data pipelines using Python and SQL.",
                        "evidence_ids": ["ev-fin-1"],
                    },
                    {
                        "section": "Skills",
                        "text": "Modeling, Quality & GovernanceSCD Type 2, MERGE, GDPR, CCPA",
                    },
                ],
            }
        )
        draft, _report = tailor_resume(model=_FakeModel(response), strategy=STRATEGY_MODEL, **self._kwargs())
        skills = " ".join(bullet.text for section in draft.sections if section.name == "Skills" for bullet in section.bullets)
        self.assertIn("Governance SCD Type 2", skills)
        self.assertNotIn("GovernanceSCD", skills)


class TailorFallbackTests(unittest.TestCase):
    """A model draft that fabricates facts must not block the workflow forever."""

    def test_summary_sanitizer_removes_pharma_domain_not_in_evidence(self) -> None:
        from agents.resume_tailoring import _sanitize_summary_domains

        summary = "Pharmaceutical clinical trials leader. Strong in Python and SQL."
        cleaned, removed = _sanitize_summary_domains(summary, "built python and sql pipelines")
        self.assertEqual(cleaned, "Strong in Python and SQL.")
        self.assertIn("pharma", removed)

    def _state(self, workflow_id: str = "wf-fallback") -> dict:
        return {
            "workflow": WorkflowState(
                workflow_id=workflow_id,
                execution_mode=ExecutionMode.AUTONOMOUS,
                target_country=TargetCountry.US,
                initiator=WorkflowInitiator(source=InitiatorSource.UI, actor_id="t"),
                job_id="job-fallback",
                job_revision_id="rev-1",
                jd_analysis=_analysis(),
            )
        }

    def _nodes(self, response: str):
        from agents.resume_alignment import build_tailoring_alignment_nodes

        # Use the real profile+evidence library: it builds evidence for every
        # section (summary/experience/projects/education), exactly like a run.
        profile, evidence = _library()
        return build_tailoring_alignment_nodes(
            evidence=evidence,
            profile=profile,
            template=get_country_template("US"),
            existing_resume=RESUME_TEXT,
            existing_sections=RESUME_SECTIONS,
            model=_FakeModel(response),
            strategy=STRATEGY_MODEL,
        )

    def test_fabricated_model_draft_falls_back_to_evidence_only_draft(self) -> None:
        response = json.dumps(
            {
                "summary": "Pharmaceutical clinical trials leader with insurance expertise.",
                "rewritten_bullets": [
                    {
                        "section": "Experience",
                        "text": "Led pharma clinical trial analytics for an insurance carrier.",
                        "evidence_ids": ["ev-1"],
                    }
                ],
            }
        )
        tailor_node, claims_node, _ = self._nodes(response)
        state = self._state()
        with self.assertLogs("agents.resume_alignment", level="INFO") as logs:
            for _ in range(3):
                state.update(tailor_node(state))
        self.assertEqual(len(state["workflow"].resume_versions), 1)
        self.assertIn("deterministic_fallback, 0 bullets rewritten", logs.output[-1])
        report = claims_node(state)["claim_report"]
        self.assertFalse(report.blocks_approval)
        all_text = " ".join(claim.text for claim in report.claims).lower()
        self.assertNotIn("pharma", all_text)
        self.assertNotIn("insurance", all_text)

    def test_clean_model_draft_is_kept(self) -> None:
        response = json.dumps(
            {
                "summary": "Data engineer focused on reliable pipelines.",
                "rewritten_bullets": [
                    {
                        "section": "Experience",
                        "text": "Built Python and SQL data pipelines on AWS with Spark and Airflow.",
                        "evidence_ids": ["ev-1"],
                    }
                ],
            }
        )
        tailor_node, claims_node, _ = self._nodes(response)
        state = self._state()
        state.update(tailor_node(state))
        report = claims_node(state)["claim_report"]
        self.assertFalse(report.blocks_approval)


# ---------------------------------------------------------------------------
# Market-relevant rewriting + dynamic length tracking
# ---------------------------------------------------------------------------


class MarketRelevantTailoringTests(unittest.TestCase):
    def _kwargs(self) -> dict:
        profile, _ = _library()
        return dict(
            analysis=_credit_card_analysis(),
            evidence=[_finance_evidence()],
            profile=profile,
            template=get_country_template("US"),
            existing_resume=RESUME_TEXT,
            existing_sections=RESUME_SECTIONS,
            workflow_id="wf-mkt",
            job_revision_id="rev-mkt",
        )

    def test_prompt_includes_dynamic_target_length_per_bullet(self) -> None:
        original = "Managed databases and improved query speeds for internal reporting"
        constraints = derive_constraints_from_sections("- " + original, {"WORK EXPERIENCE": "- " + original})
        model = _FakeModel(json.dumps({"summary": "", "rewritten_bullets": []}))

        tailor_resume(model=model, strategy=STRATEGY_MODEL, base_bullet_constraints=constraints, **self._kwargs())

        prompt = model.calls[0]
        entry = constraints[0]
        self.assertIn("BULLET_LENGTH_CONSTRAINTS", prompt)
        self.assertIn(entry["bullet_id"], prompt)
        self.assertIn(f'target {entry["target_chars_min"]}-{entry["target_chars_max"]} chars', prompt)

    def test_long_generic_bullet_rewritten_into_matching_industry_bullet(self) -> None:
        original = "Managed databases and improved query speeds for internal reporting across several business teams"
        constraints = derive_constraints_from_sections("- " + original, {"WORK EXPERIENCE": "- " + original})
        entry = constraints[0]
        rewrite = "Optimized Snowflake pipelines for high-volume credit card authorization transaction reporting"
        while len(rewrite) < entry["target_chars_min"]:
            rewrite += " operations"
        rewrite = rewrite[: entry["target_chars_max"]]
        response = json.dumps(
            {
                "summary": "Banking data engineer.",
                "rewritten_bullets": [
                    {"section": "Experience", "text": rewrite, "evidence_ids": [], "claim_type": "jd_enhanced"}
                ],
            }
        )

        draft, report = tailor_resume(
            model=_FakeModel(response),
            strategy=STRATEGY_MODEL,
            base_bullet_constraints=constraints,
            **self._kwargs(),
        )

        bullets = [b for s in draft.sections if s.name == "Experience" for b in s.bullets]
        self.assertEqual(len(bullets), 1)
        self.assertIn("credit card", bullets[0].text)
        self.assertGreaterEqual(len(bullets[0].text), entry["target_chars_min"])
        self.assertLessEqual(len(bullets[0].text), entry["target_chars_max"])
        # C1 (W3): a jd_enhanced bullet with no evidence link is a *flag* —
        # it rides along to approval with a badge instead of dead-ending.
        self.assertFalse(report.blocks_approval)
        self.assertTrue(report.unsupported_count >= 1)

    def test_model_jd_enhanced_bullet_without_evidence_blocks(self) -> None:
        response = json.dumps(
            {
                "summary": "Banking data engineer.",
                "rewritten_bullets": [
                    {
                        "section": "Experience",
                        "text": "Implemented fraud detection models for credit card transactions.",
                        "evidence_ids": [],
                        "claim_type": "jd_enhanced",
                    }
                ],
            }
        )
        _draft, report = tailor_resume(model=_FakeModel(response), strategy=STRATEGY_MODEL, **self._kwargs())
        # C1 (W3): the fabricated domain ("fraud detection") is a safety block;
        # the no-evidence link itself is only a flag.
        self.assertTrue(report.blocks_approval)
        self.assertGreaterEqual(report.safety_blocks_count, 1)
        self.assertTrue(any("fraud" in claim.text.lower() for claim in report.claims))

    def test_evidence_backed_hallucination_still_blocks(self) -> None:
        response = json.dumps(
            {
                "summary": "",
                "rewritten_bullets": [
                    {
                        "section": "Experience",
                        "text": "Implemented fraud detection models for credit card transactions.",
                        "evidence_ids": ["ev-fin-1"],
                        "claim_type": "evidence_backed",
                    }
                ],
            }
        )
        _draft, report = tailor_resume(model=_FakeModel(response), strategy=STRATEGY_MODEL, **self._kwargs())
        # C1 (W3): fabricated domain experience is a safety block and blocks.
        self.assertTrue(report.blocks_approval)
        self.assertGreaterEqual(report.safety_blocks_count, 1)

    def test_tracker_node_records_constraints_before_tailor(self) -> None:
        from workflow.domain import ExecutionMode, InitiatorSource, TargetCountry, WorkflowInitiator, WorkflowState

        node = build_base_resume_tracker_node(
            existing_resume=RESUME_TEXT, existing_sections=RESUME_SECTIONS
        )
        workflow = WorkflowState(
            workflow_id="wf-track",
            execution_mode=ExecutionMode.UI,
            target_country=TargetCountry.US,
            initiator=WorkflowInitiator(source=InitiatorSource.UI),
            job_revision_id="rev-track",
        )
        out = node({"workflow": workflow})
        self.assertIn("base_resume_constraints", out)
        self.assertTrue(len(out["base_resume_constraints"]) > 0)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


class RenderingTests(unittest.TestCase):
    def _draft(self):
        profile, evidence = _library()
        draft, report = tailor_resume(
            analysis=_analysis(),
            evidence=evidence,
            profile=profile,
            template=get_country_template("US"),
            existing_resume=RESUME_TEXT,
            existing_sections=RESUME_SECTIONS,
            workflow_id="wf-1",
            job_revision_id="rev-1",
        )
        return draft, report, profile

    def test_render_embeds_shared_digest(self) -> None:
        draft, _report, profile = self._draft()
        html = render_draft_html(draft, get_country_template("US"), profile)
        self.assertIn(draft.digest, html)
        self.assertIn("Alex Doe", html)

    def test_eu_template_is_used_explicitly(self) -> None:
        draft, _report, profile = self._draft()
        html = render_draft_html(draft, get_country_template("EU"), profile)
        self.assertIn("Curriculum Vitae", html)
        self.assertIn(draft.digest, html)

    def test_missing_template_file_raises(self) -> None:
        draft, _report, profile = self._draft()
        broken = CountryTemplate(
            region="US",
            locale="en-US",
            template_version="cv-us/v1",
            template_ref="career_ops/templates/does-not-exist.html",
        )
        with self.assertRaises(MissingCountryTemplateError):
            render_draft_html(draft, broken, profile)

    def test_pdf_renderer_does_not_inject_jd_skills(self) -> None:
        sections = {"TECHNICAL SKILLS": "Languages: Python, SQL"}
        html = pdf_module._build_skills_html(sections, ["python", "sql", "kubernetes"])
        self.assertIn("Python", html)
        self.assertNotIn("Kubernetes", html)

    def test_generate_pdf_unmapped_country_fails_without_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            code = pdf_module.generate_pdf("Acme", "Data Engineer", "JD text", output_name="test", target_country="gb")
        self.assertNotEqual(code, 0)


# ---------------------------------------------------------------------------
# Graph wiring
# ---------------------------------------------------------------------------


class GraphWiringTests(unittest.TestCase):
    def test_cited_tools_pass_claim_validation_and_reach_material_approval(self) -> None:
        from src.workflow.graph import STAGE_TAILOR
        from src.workflow.service import WorkflowService

        profile, _ = _library()
        evidence = [
            _evidence("ev-glue", "Improved retention workflows with AWS Glue.", employer="Company A"),
            _evidence("ev-delta", "Improved analytics pipelines with Delta Lake.", employer="Company A"),
        ]
        service = WorkflowService.with_alignment(
            jd_url="", evidence=evidence, profile=profile, template=get_country_template("US"),
            existing_resume="\n".join(f"- {item.source_quote}" for item in evidence),
            existing_sections={"SUMMARY": "Data engineer."},
        )
        workflow = WorkflowState(
            workflow_id="wf-tools", execution_mode=ExecutionMode.UI, target_country=TargetCountry.US,
            initiator=WorkflowInitiator(source=InitiatorSource.UI), job_revision_id="rev-1",
            jd_analysis=_analysis(),
        )
        result = service.graph.run({"workflow": workflow, "resume_entry": STAGE_TAILOR, "node_trace": []})
        self.assertEqual(result["workflow"].status.value, "WAITING_APPROVAL", result["workflow"].errors)
        self.assertEqual(result["pending_approval"].requested_action, "approve_tailored_resume")
        report = result["claim_report"]
        self.assertFalse(report.blocks_approval)
        self.assertEqual(
            {claim.text for claim in report.claims if claim.section == "Experience"},
            {item.source_quote for item in evidence},
        )

    def test_tailoring_nodes_produce_version_and_claim_report(self) -> None:
        profile, evidence = _library()
        tailor_node, claims_node = build_tailoring_nodes(
            evidence=evidence,
            profile=profile,
            template=get_country_template("US"),
            existing_resume=RESUME_TEXT,
            existing_sections=RESUME_SECTIONS,
        )
        workflow = WorkflowState(
            workflow_id="wf-1",
            execution_mode=ExecutionMode.UI,
            target_country=TargetCountry.US,
            initiator=WorkflowInitiator(source=InitiatorSource.UI),
            job_revision_id="rev-1",
        ).model_copy(update={"jd_analysis": _analysis()})
        state = {"workflow": workflow, "node_trace": []}
        out = tailor_node(state)
        self.assertTrue(out["workflow"].resume_versions)
        report = claims_node(out)["claim_report"]
        self.assertIsNotNone(report)
        self.assertFalse(report.blocks_approval)

    def test_tailoring_nodes_persist_draft_when_store_is_supplied(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            store = WorkflowStore(Path(td) / "workflow.db")
            profile, evidence = _library()
            tailor_node, claims_node = build_tailoring_nodes(
                evidence=evidence,
                profile=profile,
                template=get_country_template("US"),
                existing_resume=RESUME_TEXT,
                existing_sections=RESUME_SECTIONS,
                store=store,
            )
            workflow = WorkflowState(
                workflow_id="wf-persist",
                execution_mode=ExecutionMode.UI,
                target_country=TargetCountry.US,
                initiator=WorkflowInitiator(source=InitiatorSource.UI),
                job_revision_id="rev-1",
            ).model_copy(update={"jd_analysis": _analysis()})

            out = tailor_node({"workflow": workflow, "node_trace": []})
            report = claims_node(out)["claim_report"]

            self.assertIsNotNone(report)
            self.assertIsNotNone(store.latest_resume_draft("wf-persist"))


# ---------------------------------------------------------------------------
# Durable persistence
# ---------------------------------------------------------------------------


class PersistenceTests(unittest.TestCase):
    def test_persist_tailoring_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            store = WorkflowStore(Path(td) / "workflow.db")
            profile, evidence = _library()
            draft, report = tailor_resume(
                analysis=_analysis(),
                evidence=evidence,
                profile=profile,
                template=get_country_template("US"),
                existing_resume=RESUME_TEXT,
                existing_sections=RESUME_SECTIONS,
                workflow_id="wf-1",
                job_revision_id="rev-1",
            )
            first = persist_tailoring(store, draft=draft, claim_report=report, profile=profile, evidence=evidence)
            second = persist_tailoring(store, draft=draft, claim_report=report, profile=profile, evidence=evidence)

            self.assertEqual(first["digest"], draft.digest)
            self.assertEqual(first["version_id"], second["version_id"])
            with store.transaction() as conn:
                drafts = conn.execute("SELECT COUNT(*) FROM resume_drafts").fetchone()[0]
                versions = conn.execute("SELECT COUNT(*) FROM resume_versions").fetchone()[0]
                reports = conn.execute("SELECT COUNT(*) FROM claim_reports").fetchone()[0]
                claims = conn.execute("SELECT COUNT(*) FROM resume_claims").fetchone()[0]
                evidence_rows = conn.execute("SELECT COUNT(*) FROM candidate_evidence").fetchone()[0]
            self.assertEqual((drafts, versions, reports), (1, 1, 1))
            self.assertEqual(claims, len(report.claims))
            self.assertGreaterEqual(evidence_rows, 1)


# ---------------------------------------------------------------------------
# Real resume integration
# ---------------------------------------------------------------------------


class SummaryYearsAndSkillsFormatTests(unittest.TestCase):
    """Pure units of the G-r5 tailoring fixes: years alignment + skills groups."""

    def test_years_alignment_matches_jd_when_truth_supports_it(self) -> None:
        from agents.resume_tailoring import _align_summary_years

        updated, aligned = _align_summary_years(
            "Senior Data Engineer with 8 years of experience.", jd_years=10, derived_years=12
        )
        self.assertEqual(updated, "Senior Data Engineer with 10+ years of experience.")
        self.assertEqual(aligned, 10)

    def test_years_alignment_is_capped_at_resume_truth(self) -> None:
        from agents.resume_tailoring import _align_summary_years

        # JD asks for 10+, the resume only supports 8: claim the truthful 8,
        # never fabricate up to the JD.
        updated, aligned = _align_summary_years(
            "Data engineer with 5+ yrs building platforms.", jd_years=10, derived_years=8
        )
        self.assertEqual(updated, "Data engineer with 8+ yrs building platforms.")
        self.assertEqual(aligned, 8)

    def test_years_alignment_never_reduces_or_fabricates(self) -> None:
        from agents.resume_tailoring import _align_summary_years

        text = "Senior Data Engineer with 8 years of experience."
        self.assertEqual(_align_summary_years(text, jd_years=4, derived_years=5), (text, None))
        self.assertEqual(_align_summary_years("Platform engineer.", jd_years=10, derived_years=12), ("Platform engineer.", None))
        self.assertEqual(_align_summary_years(text, jd_years=10, derived_years=None), (text, None))

    def test_years_range_phrase_is_normalized(self) -> None:
        from agents.resume_tailoring import _align_summary_years

        updated, _ = _align_summary_years("Engineer with 5-7 years of experience.", jd_years=10, derived_years=12)
        self.assertEqual(updated, "Engineer with 10+ years of experience.")

    def test_derived_years_from_resume_dates(self) -> None:
        from agents.resume_tailoring import _derived_years_of_experience

        dated = [_evidence("ev-3", "Built x", start="2015", end="2020")]
        self.assertEqual(_derived_years_of_experience(dated), 5)
        ongoing = [_evidence("ev-1", "Built pipelines", start="Mar 2015", end="Present")]
        self.assertGreaterEqual(_derived_years_of_experience(ongoing), 11)  # 2015 -> today (2026)
        self.assertIsNone(_derived_years_of_experience([_evidence("ev-4", "Built y")]))

    def test_grouped_skills_run_together_gets_separator(self) -> None:
        from agents.resume_tailoring import _repair_grouped_skills_text

        repaired = _repair_grouped_skills_text("Modeling, Quality & GovernanceSCD Type 2, MERGE, GDPR, CCPA, HIPAA")
        self.assertIn("Governance SCD Type 2", repaired)
        self.assertNotIn("GovernanceSCD", repaired)
        # CamelCase terms and already-separated groups stay intact.
        untouched = _repair_grouped_skills_text("AI Engineering RAG, LangChain, OpenAI APIs, embeddings")
        self.assertEqual(untouched, "AI Engineering RAG, LangChain, OpenAI APIs, embeddings")


class RealResumeTests(unittest.TestCase):
    def test_real_resume_builds_evidence_and_profile(self) -> None:
        profile, evidence = profile_and_evidence_from_resume("us", approved_by="candidate", verify=True)
        if not evidence:
            self.skipTest("base resume not available in this environment")
        self.assertTrue(profile.full_name)
        self.assertTrue(all(item.source_quote for item in evidence))
        self.assertTrue(any(item.approved_skills for item in evidence))


if __name__ == "__main__":
    unittest.main()

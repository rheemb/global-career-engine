"""Phase 4 tests for bounded agents, the LLM boundary, and policy authority.

Port of layoff-pilot/tests/test_agent_contracts.py with imports retargeted to the
new namespace. The AgentGateway tests are intentionally dropped: the gateway is
not part of the destination agent set (one shared workflow, Phase 5). New tests
assert the deliberate grant narrowing (decision D9).
Hermetic: fake models only. No network, no live model, no providers.
"""

from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from typing import Any

from agents import llm
from agents.candidate_matching import CandidateMatcher
from agents.jd_analysis import JDAnalysisAgent, JDAnalysisError
from agents.jev import (
    BOUNDED_DECISIONS,
    ConservativeJEVClient,
    to_bounded_decision,
    to_decision_record,
)
from workflow.compat import JEVDecision, JobContext
from workflow.domain import (
    ApprovalContext,
    ApprovalRequest,
    ApprovalStatus,
    ApprovalType,
    CandidateEvidence,
    CandidateProfile,
    ClaimReport,
    EvidenceVerificationStatus,
    ExecutionGrant,
    ExecutionMode,
    JDAnalysis,
    JDExtractionContent,
    JDExtractionMethod,
    JDExtractionResult,
    JDExtractionSource,
    JDExtractionStatus,
    JDRequirement,
    JevDecisionKind,
    MatchStatus,
    RequirementKind,
    TargetCountry,
)
from workflow.policy import APPLICATION_GRANT_ACTIONS, PolicyEngine, PolicyRequest


# ---------------------------------------------------------------------------
# Fake models and fixtures
# ---------------------------------------------------------------------------


class _FakeAIMessage:
    """Minimal stand-in for a LangChain AIMessage."""

    def __init__(self, content: Any) -> None:
        self.content = content


class _FakeModel:
    def __init__(self, response: Any) -> None:
        self.response = response
        self.calls: list[Any] = []

    def invoke(self, prompt: Any) -> Any:
        self.calls.append(prompt)
        return self.response


JD_TEXT = """\
Senior Data Engineer

Requirements:
- 5+ years of experience in data engineering with Python and SQL.
- Experience with a cloud data warehouse (e.g., Snowflake, BigQuery).
- Familiarity with Terraform is a plus.

Responsibilities:
- Build data pipelines using Spark and Airflow.
- Partner with analytics and finance teams.
"""


def _extraction(text: str = JD_TEXT, *, status: JDExtractionStatus = JDExtractionStatus.SUCCESS) -> JDExtractionResult:
    return JDExtractionResult(
        status=status,
        source=JDExtractionSource(original_url="https://example.com/job", resolved_url="https://example.com/job"),
        content=JDExtractionContent(title="Senior Data Engineer", company="Acme", plain_text=text),
        confidence=0.9,
        method=JDExtractionMethod.HTML,
    )


def _evidence() -> CandidateEvidence:
    return CandidateEvidence(
        evidence_id="ev-1",
        source_document="resume.docx",
        approved_skills=["Python", "SQL", "Spark"],
        approved_tools=["AWS"],
        approved_responsibilities=["Built ETL pipelines"],
        source_quote="Built Python and SQL data pipelines on AWS using Spark.",
        verification_status=EvidenceVerificationStatus.VERIFIED,
    )


def _analysis() -> JDAnalysis:
    return JDAnalysis(
        job_revision_id="jdrev-1",
        requirements=[
            JDRequirement(
                requirement_id="REQ-001",
                text="Python and SQL",
                kind=RequirementKind.REQUIRED,
                source_span="Python and SQL",
                skills=["python", "sql"],
            ),
            JDRequirement(
                requirement_id="REQ-002",
                text="Snowflake",
                kind=RequirementKind.REQUIRED,
                source_span="Snowflake",
                tools=["snowflake"],
            ),
            JDRequirement(
                requirement_id="REQ-003",
                text="Python and Terraform",
                kind=RequirementKind.REQUIRED,
                source_span="Python and Terraform",
                skills=["python"],
                tools=["terraform"],
            ),
            JDRequirement(
                requirement_id="REQ-004",
                text="Kafka (e.g.)",
                kind=RequirementKind.PREFERRED,
                source_span="Kafka (e.g.)",
                tools=["kafka"],
                is_example=True,
            ),
        ],
    )


# ---------------------------------------------------------------------------
# llm.py normalization and structured output
# ---------------------------------------------------------------------------


class LLMNormalizationTests(unittest.TestCase):
    def test_normalize_plain_string(self) -> None:
        self.assertEqual(llm.normalize_ai_content("hello"), "hello")

    def test_normalize_aimessage_content(self) -> None:
        self.assertEqual(llm.normalize_ai_content(_FakeAIMessage("hi there")), "hi there")

    def test_normalize_content_blocks(self) -> None:
        message = _FakeAIMessage([{"type": "text", "text": "hello"}, {"type": "text", "text": " world"}])
        self.assertEqual(llm.normalize_ai_content(message), "hello world")

    def test_normalize_dict_content(self) -> None:
        self.assertEqual(llm.normalize_ai_content({"content": "value"}), "value")

    def test_parse_json_strips_code_fences(self) -> None:
        payload = llm.parse_json_content('```json\n{"a": 1}\n```')
        self.assertEqual(payload, {"a": 1})

    def test_empty_response_is_typed_error(self) -> None:
        with self.assertRaises(llm.LLMEmptyResponseError):
            llm.parse_json_content(_FakeAIMessage(""))

    def test_malformed_json_is_typed_error(self) -> None:
        with self.assertRaises(llm.LLMMalformedJSONError):
            llm.parse_json_content("this is not json &&&")

    def test_invoke_structured_success(self) -> None:
        from pydantic import BaseModel

        class _Thing(BaseModel):
            name: str

        model = _FakeModel('{"name": "ok"}')
        result = llm.invoke_structured(model, "prompt", _Thing, stage="test")
        self.assertEqual(result.name, "ok")

    def test_invoke_structured_schema_invalid_is_typed_error(self) -> None:
        from pydantic import BaseModel

        class _Thing(BaseModel):
            name: str

        model = _FakeModel('{"name": 5}')
        with self.assertRaises(llm.LLMSchemaError):
            llm.invoke_structured(model, "prompt", _Thing, stage="test")

    def test_invoke_structured_empty_is_typed_error(self) -> None:
        from pydantic import BaseModel

        class _Thing(BaseModel):
            name: str

        with self.assertRaises(llm.LLMEmptyResponseError):
            llm.invoke_structured(_FakeModel(""), "prompt", _Thing)


# ---------------------------------------------------------------------------
# JD analysis
# ---------------------------------------------------------------------------


class JDAnalysisTests(unittest.TestCase):
    def test_deterministic_analysis_is_typed_and_spanned(self) -> None:
        analysis = JDAnalysisAgent().analyze(_extraction(), "jdrev-1")

        self.assertEqual(analysis.job_revision_id, "jdrev-1")
        self.assertTrue(analysis.requirements)
        for requirement in analysis.requirements:
            self.assertTrue(requirement.requirement_id)
            self.assertIn(requirement.source_span, JD_TEXT)
        self.assertEqual(analysis.seniority, "senior")
        self.assertEqual(analysis.years_experience, 5)
        self.assertIn("python", analysis.skills)
        self.assertIn("sql", analysis.skills)
        self.assertTrue(any("data pipelines" in item.lower() for item in analysis.responsibilities))

    def test_example_skills_are_not_mandatory(self) -> None:
        analysis = JDAnalysisAgent().analyze(_extraction(), "jdrev-1")
        example = next(req for req in analysis.requirements if "e.g." in req.text.lower())
        self.assertTrue(example.is_example)
        self.assertEqual(example.kind, RequirementKind.PREFERRED)
        self.assertNotIn(example.kind, {RequirementKind.REQUIRED})

    def test_model_assisted_analysis(self) -> None:
        span = "- 5+ years of experience in data engineering with Python and SQL."
        response = json.dumps(
            {
                "summary": "Senior data engineering role.",
                "requirements": [
                    {
                        "text": "5+ years data engineering with Python and SQL",
                        "kind": "REQUIRED",
                        "source_span": span,
                        "skills": ["python", "sql"],
                        "tools": [],
                        "is_example": False,
                    }
                ],
                "skills": ["python", "sql"],
                "tools": ["snowflake"],
                "domain_terms": ["data engineering"],
                "responsibilities": ["Build data pipelines"],
                "seniority": "senior",
                "years_experience": 5,
                "unknowns": [],
            }
        )
        analysis = JDAnalysisAgent(model=_FakeModel(_FakeAIMessage(response))).analyze(_extraction(), "jdrev-1")
        self.assertEqual(len(analysis.requirements), 1)
        self.assertIn(analysis.requirements[0].source_span, JD_TEXT)
        self.assertEqual(analysis.years_experience, 5)

    def test_malformed_model_output_is_typed_failure(self) -> None:
        with self.assertRaises(llm.LLMMalformedJSONError):
            JDAnalysisAgent(model=_FakeModel("garbage &&&")).analyze(_extraction(), "jdrev-1")

    def test_schema_invalid_model_output_is_typed_failure(self) -> None:
        with self.assertRaises(llm.LLMSchemaError):
            JDAnalysisAgent(model=_FakeModel('{"requirements": "not-a-list"}')).analyze(_extraction(), "jdrev-1")

    def test_unvalidated_extraction_is_rejected(self) -> None:
        with self.assertRaises(JDAnalysisError):
            JDAnalysisAgent().analyze(_extraction("", status=JDExtractionStatus.FAILED), "jdrev-1")


# ---------------------------------------------------------------------------
# Candidate matching
# ---------------------------------------------------------------------------


class CandidateMatchingTests(unittest.TestCase):
    def test_statuses_link_to_evidence_ids(self) -> None:
        match = CandidateMatcher().match(_analysis(), [_evidence()])
        by_id = {entry.requirement_id: entry for entry in match.entries}

        self.assertEqual(by_id["REQ-001"].status, MatchStatus.STRONG)
        self.assertIn("ev-1", by_id["REQ-001"].evidence_ids)
        self.assertEqual(by_id["REQ-002"].status, MatchStatus.MISSING)
        self.assertEqual(by_id["REQ-002"].evidence_ids, [])
        self.assertEqual(by_id["REQ-003"].status, MatchStatus.PARTIAL)
        self.assertEqual(by_id["REQ-004"].status, MatchStatus.UNKNOWN)

        allowed = {"ev-1"}
        for entry in match.entries:
            self.assertTrue(set(entry.evidence_ids) <= allowed)

    def test_empty_evidence_is_unknown_not_missing(self) -> None:
        match = CandidateMatcher().match(_analysis(), [])
        self.assertEqual(match.overall, MatchStatus.UNKNOWN)
        self.assertTrue(all(entry.status == MatchStatus.UNKNOWN for entry in match.entries))

    def test_matcher_does_not_modify_candidate_profile(self) -> None:
        profile = CandidateProfile(full_name="Jane Doe", skills=["python", "sql"])
        before = profile.model_dump()
        CandidateMatcher().match(_analysis(), [_evidence()], profile_version=profile.profile_version)
        self.assertEqual(profile.model_dump(), before)

    def test_model_assisted_match_drops_invented_evidence_ids(self) -> None:
        response = json.dumps(
            {
                "entries": [
                    {
                        "requirement_id": "REQ-001",
                        "status": "STRONG",
                        "evidence_ids": ["ev-1", "ev-invented"],
                        "rationale": "direct",
                    }
                ],
                "overall": "STRONG",
                "rationale": "ok",
            }
        )
        match = CandidateMatcher(model=_FakeModel(response)).match(_analysis(), [_evidence()])
        entry = next(e for e in match.entries if e.requirement_id == "REQ-001")
        self.assertEqual(entry.evidence_ids, ["ev-1"])

    def test_malformed_model_output_is_typed_failure(self) -> None:
        with self.assertRaises(llm.LLMMalformedJSONError):
            CandidateMatcher(model=_FakeModel("not json")).match(_analysis(), [_evidence()])


# ---------------------------------------------------------------------------
# Policy engine
# ---------------------------------------------------------------------------


class PolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = PolicyEngine()

    def test_external_action_without_grant_requires_approval(self) -> None:
        result = self.policy.evaluate(PolicyRequest(action="apply"))
        self.assertFalse(result.allowed)
        self.assertTrue(result.requires_approval)
        self.assertEqual(result.decision, "REQUEST_APPROVAL")

    def test_external_action_with_grant_is_allowed(self) -> None:
        grant = ExecutionGrant(approval_id="appr-1", workflow_id="wf-1", action="apply")
        result = self.policy.evaluate(PolicyRequest(action="apply", approval_grants=(grant,)))
        self.assertTrue(result.allowed)
        self.assertFalse(result.requires_approval)

    def test_used_grant_is_vetoed(self) -> None:
        grant = ExecutionGrant(approval_id="appr-1", workflow_id="wf-1", action="apply", used_at="2026-09-27T00:00:00Z")
        result = self.policy.evaluate(PolicyRequest(action="apply", approval_grants=(grant,)))
        self.assertFalse(result.allowed)
        self.assertEqual(result.decision, "STOP")

    def test_unsupported_claims_veto(self) -> None:
        # C1 (W3): flags ride along; only the safety floor vetoes artifacts.
        flagged = ClaimReport(resume_version_id="res-1", unsupported_count=1)
        result = self.policy.evaluate(PolicyRequest(action="move_to_pdf_ready", claim_report=flagged))
        self.assertTrue(result.allowed)
        blocked = ClaimReport(resume_version_id="res-1", unsupported_count=1, safety_blocks_count=1)
        veto = self.policy.evaluate(PolicyRequest(action="move_to_pdf_ready", claim_report=blocked))
        self.assertFalse(veto.allowed)
        self.assertIn("safety blocks", veto.reason)

    def test_jev_stop_is_respected(self) -> None:
        record = to_decision_record(JEVDecision(route="skip", authorized=False, reason="unsafe"))
        result = self.policy.evaluate(PolicyRequest(action="move_to_pdf_ready", jev_decision=record))
        self.assertFalse(result.allowed)
        self.assertEqual(result.decision, "STOP")

    def test_model_authorization_is_not_a_grant(self) -> None:
        # A Jev CONTINUE (even with authorized=True) never authorizes an
        # external action without a durable grant.
        record = to_decision_record(JEVDecision(route="proceed", authorized=True, reason="model says ok"))
        result = self.policy.evaluate(PolicyRequest(action="apply", jev_decision=record))
        self.assertFalse(result.allowed)
        self.assertTrue(result.requires_approval)

    def test_missing_evidence_requires_review_for_local_work(self) -> None:
        match = CandidateMatcher().match(_analysis(), [_evidence()])
        result = self.policy.evaluate(PolicyRequest(action="move_to_pdf_ready", candidate_match=match))
        self.assertFalse(result.allowed)
        self.assertTrue(result.requires_approval)

    def test_read_only_action_is_allowed(self) -> None:
        result = self.policy.evaluate(PolicyRequest(action="preview"))
        self.assertTrue(result.allowed)


class ApplicationGrantScopeTests(unittest.TestCase):
    """Decision D9: a resume approval must never authorize a submission."""

    def test_approve_resume_is_not_an_application_grant(self) -> None:
        self.assertNotIn("approve_resume", APPLICATION_GRANT_ACTIONS)
        self.assertIn("apply", APPLICATION_GRANT_ACTIONS)

    def test_resume_grant_does_not_authorize_apply(self) -> None:
        policy = PolicyEngine()
        grant = ExecutionGrant(approval_id="appr-1", workflow_id="wf-1", action="approve_resume")
        result = policy.evaluate_action("apply", approval_grants=(grant,))
        self.assertFalse(result.allowed)
        self.assertTrue(result.requires_approval)

    def test_application_grant_authorizes_apply(self) -> None:
        policy = PolicyEngine()
        grant = ExecutionGrant(approval_id="appr-1", workflow_id="wf-1", action="apply")
        result = policy.evaluate_action("apply", approval_grants=(grant,))
        self.assertTrue(result.allowed)

    def _approved_application(self, digest: str) -> ApprovalRequest:
        request = ApprovalRequest(
            workflow_id="wf-1",
            approval_type=ApprovalType.APPLICATION,
            execution_mode=ExecutionMode.UI,
            target_country=TargetCountry.US,
            requested_action="submit application",
            context=ApprovalContext(artifact_digest=digest),
        )
        return request.model_copy(update={"status": ApprovalStatus.APPROVED})

    def test_evaluate_application_denies_resume_scoped_grant(self) -> None:
        policy = PolicyEngine()
        plan = SimpleNamespace(resume_digest="sha256:abc", answer_revision=1)
        approval = self._approved_application("sha256:abc")
        grant = SimpleNamespace(action="approve_resume", used_at="", artifact_digest="sha256:abc")
        result = policy.evaluate_application(plan, approval=approval, grant=grant, profile=None)
        self.assertFalse(result.allowed)
        self.assertEqual(result.decision, "STOP")

    def test_evaluate_application_allows_application_scoped_grant(self) -> None:
        policy = PolicyEngine()
        plan = SimpleNamespace(resume_digest="sha256:abc", answer_revision=1)
        approval = self._approved_application("sha256:abc")
        grant = SimpleNamespace(action="apply", used_at="", artifact_digest="sha256:abc")
        result = policy.evaluate_application(plan, approval=approval, grant=grant, profile=None)
        self.assertTrue(result.allowed)


# ---------------------------------------------------------------------------
# Jev bounded decisions
# ---------------------------------------------------------------------------


class JevContractTests(unittest.TestCase):
    def test_bounded_vocabulary(self) -> None:
        self.assertEqual(
            BOUNDED_DECISIONS,
            {"IGNORE", "SAVE", "CONTINUE", "NOTIFY_USER", "REQUEST_APPROVAL", "STOP"},
        )

    def test_route_mapping(self) -> None:
        self.assertEqual(to_bounded_decision(JEVDecision(route="proceed", authorized=True)), JevDecisionKind.CONTINUE)
        self.assertEqual(
            to_bounded_decision(JEVDecision(route="human_review", authorized=False)),
            JevDecisionKind.REQUEST_APPROVAL,
        )
        self.assertEqual(to_bounded_decision(JEVDecision(route="skip", authorized=False)), JevDecisionKind.STOP)

    def test_jev_owns_no_execution_tools(self) -> None:
        client = ConservativeJEVClient()
        self.assertFalse(client.owns_execution)
        self.assertEqual(client.execution_tools, ())
        record = client.recommend(JobContext(company="Acme", title="Data Engineer", url="https://example.com"), "preview")
        self.assertIn(record.decision.value, BOUNDED_DECISIONS)


if __name__ == "__main__":
    unittest.main()

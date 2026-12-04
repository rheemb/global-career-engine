"""GCE-018 batch 2: 50 labeled cases and revision-bound persistence."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.db.workflow_store import WorkflowStore
from src.ingestion.candidate_evidence import evidence_version, evidence_authority_fingerprint
from src.workflow.approval_service import ApprovalService
from src.workflow.domain import (
    ApprovalContext, ApprovalRequest, ApprovalType, CandidateEvidence, CandidateMatch,
    EvidenceVerificationStatus, ExecutionMode, InitiatorSource, JDAnalysis, JDRequirement,
    MatchStatus, RequirementKind, RequirementMatch, TargetCountry, WorkflowInitiator, WorkflowState,
)
from src.workflow.matching import (
    ConfirmedGap, assess_eligibility, explanation_payload, latest_assessment, persist_assessment,
)

FIXTURE = Path(__file__).parent / "fixtures" / "gce018_labeled_cases.json"


def build_case(tmp_path, case: dict):
    store = WorkflowStore(tmp_path / f"{case['id']}.sqlite")
    analysis = JDAnalysis(
        job_revision_id="job:2",
        source_hash="jobhash",
        requirements=[
            JDRequirement(requirement_id="r", text="Python", skills=["Python"], kind=RequirementKind.REQUIRED),
            JDRequirement(requirement_id="p", text="Cloud", skills=["Cloud"], kind=RequirementKind.PREFERRED),
        ],
    )
    variant = case["evidence"]
    evidence = [
        CandidateEvidence(
            evidence_id="python",
            source_document="synthetic-profile",
            source_hash="h1",
            approved_skills=["Rust" if variant == "unrelated" else "Python"],
            verification_status=(
                EvidenceVerificationStatus.UNVERIFIED if variant == "unverified"
                else EvidenceVerificationStatus.VERIFIED
            ),
        ),
        CandidateEvidence(
            evidence_id="cloud",
            source_document="synthetic-profile",
            source_hash="h2",
            approved_skills=["Cloud"],
            verification_status=EvidenceVerificationStatus.VERIFIED,
        ),
        CandidateEvidence(
            evidence_id="gap",
            source_document="synthetic-owner",
            source_hash="h3",
            fact_type="confirmed_gap",
            source_quote="I do not meet this Python requirement",
            verification_status=EvidenceVerificationStatus.VERIFIED,
        ),
    ]
    version = evidence_version(evidence)
    required = MatchStatus(case["required_status"])
    preferred = MatchStatus(case["preferred_status"])
    match = CandidateMatch(
        job_revision_id=analysis.job_revision_id,
        profile_version=3,
        evidence_version=version,
        entries=[
            RequirementMatch(
                requirement_id="r", status=required,
                evidence_ids=["python"] if required in {MatchStatus.STRONG, MatchStatus.PARTIAL} else [],
            ),
            RequirementMatch(
                requirement_id="p", status=preferred,
                evidence_ids=["cloud"] if preferred in {MatchStatus.STRONG, MatchStatus.PARTIAL} else [],
            ),
        ],
    )
    workflow = WorkflowState(
        workflow_id=f"wf-{case['id']}",
        job_revision_id=analysis.job_revision_id,
        execution_mode=ExecutionMode.UI,
        target_country=TargetCountry.US,
        initiator=WorkflowInitiator(source=InitiatorSource.UI),
        jd_analysis=analysis,
        selected_profile_id="synthetic-profile",
        candidate_match=match,
        candidate_profile_version=3,
        candidate_evidence_version=version,
    )
    store.ensure_case(workflow)
    store.save_checkpoint(workflow.workflow_id, workflow.workflow_id, {"workflow": workflow})
    with store.transaction() as conn:
        for item in evidence:
            conn.execute(
                "INSERT INTO candidate_evidence "
                "(evidence_id,source_document,source_hash,verification_status,employer,approved_by,payload_json,created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (item.evidence_id, item.source_document, item.source_hash, item.verification_status.value,
                 item.employer, item.approved_by, item.model_dump_json(), item.created_at),
            )
    gap = None
    if case["confirmed_gap"]:
        reason = "Owner confirmed absence"
        service = ApprovalService(store)
        request = service.create_request(ApprovalRequest(
            workflow_id=workflow.workflow_id,
            approval_type=ApprovalType.MISSING_INPUT,
            execution_mode=workflow.execution_mode,
            target_country=workflow.target_country,
            requested_action="confirm_eligibility_gap:r",
            request_revision=match.profile_version,
            context=ApprovalContext(
                artifact_digest=evidence_authority_fingerprint([evidence[2]]),
                extra={
                    "evidence_id": "gap",
                    "profile_id": workflow.selected_profile_id,
                    "job_revision_id": match.job_revision_id,
                    "evidence_version": match.evidence_version,
                    "reason": reason,
                },
            ),
        ))
        assert service.resolve(request.approval_id, "APPROVE", actor_id="synthetic-owner").status == "resolved"
        gap = ConfirmedGap("r", "gap", reason, match.job_revision_id, match.profile_version,
                           match.evidence_version, request.approval_id)
    return store, workflow, evidence, gap


def test_fifty_labeled_cases_are_evaluated_against_the_contract(tmp_path):
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    cases = fixture["cases"]
    assert len(cases) == 50
    for case in cases:
        store, workflow, evidence, gap = build_case(tmp_path, case)
        result = assess_eligibility(store, workflow.workflow_id, evidence, confirmed_gaps=[gap] if gap else [])
        labels = {item["requirement_id"]: item["label"] for item in result["explanations"]}
        assert labels["r"] == case["expected_required"], (case["id"], labels)
        assert labels["p"] == case["expected_preferred"], (case["id"], labels)
        assert result["eligibility"] == case["expected_eligibility"], (case["id"], result["eligibility"])
        strong = sum(item["label"] == "STRONG" for item in result["explanations"])
        partial = sum(item["label"] == "PARTIAL" for item in result["explanations"])
        assert result["coverage"] == round((strong + partial * 0.5) / 2, 4)
        assert result["relevance"]["strong"] == strong and result["relevance"]["partial"] == partial


def test_persistence_is_revision_bound_and_stale_after_a_change(tmp_path):
    case = {
        "id": "persist", "required_status": "STRONG", "evidence": "supported",
        "preferred_status": "STRONG", "confirmed_gap": False,
    }
    store, workflow, evidence, _ = build_case(tmp_path, case)
    assessment = assess_eligibility(store, workflow.workflow_id, evidence)
    saved = persist_assessment(store, workflow.workflow_id, assessment, evidence=evidence, occurred_at="2026-11-20T12:00:00Z")
    assert saved["ok"] and saved["written"] == 1
    latest = latest_assessment(store, workflow.workflow_id)
    assert latest is not None and latest["reusable"] is True and latest["integrity_ok"] is True
    payload = explanation_payload(store, workflow.workflow_id)
    assert payload["ok"] and payload["eligibility"] == "ELIGIBLE" and payload["stale"] is False
    # Replaying the identical assessment is idempotent.
    assert persist_assessment(store, workflow.workflow_id, assessment, evidence=evidence)["written"] == 0
    # A fabricated id or a different revision fails closed.
    tampered = {**assessment, "assessment_id": "fabricated"}
    with pytest.raises(ValueError, match="does not match"):
        persist_assessment(store, workflow.workflow_id, tampered, evidence=evidence)
    with pytest.raises(ValueError, match="revision"):
        persist_assessment(store, workflow.workflow_id, {**assessment, "revision": {**assessment["revision"], "job_revision_id": "job:3"}}, evidence=evidence)
    # The workflow then advances; the old assessment is no longer reusable.
    advanced = workflow.model_copy(update={"job_revision_id": "job:3"})
    store.save_checkpoint(workflow.workflow_id, workflow.workflow_id, {"workflow": advanced})
    stale = latest_assessment(store, workflow.workflow_id)
    assert stale is not None and stale["stale"] is True and stale["reusable"] is False
    assert explanation_payload(store, workflow.workflow_id)["reusable"] is False

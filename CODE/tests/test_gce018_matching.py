"""Synthetic eligibility, evidence scope, and revision controls."""

import pytest

from src.db.workflow_store import WorkflowStore
from src.ingestion.candidate_evidence import evidence_version, evidence_authority_fingerprint
from src.workflow.approval_service import ApprovalService
from src.workflow.domain import (CandidateEvidence, CandidateMatch, EvidenceVerificationStatus,
    ApprovalContext, ApprovalRequest, ApprovalType,
    JDAnalysis, JDRequirement, MatchStatus, RequirementKind, RequirementMatch,
    WorkflowState, WorkflowInitiator, InitiatorSource, ExecutionMode, TargetCountry)
from src.workflow.matching import ConfirmedGap, assess_eligibility


def case(tmp_path, *, required=MatchStatus.STRONG, unrelated=False, unverified=False):
    store = WorkflowStore(tmp_path / 'state.sqlite')
    analysis = JDAnalysis(job_revision_id='job:2', source_hash='jobhash', requirements=[
        JDRequirement(requirement_id='r', text='Python', skills=['Python'], kind=RequirementKind.REQUIRED),
        JDRequirement(requirement_id='p', text='Cloud', skills=['Cloud'], kind=RequirementKind.PREFERRED)])
    evidence = [
        CandidateEvidence(evidence_id='python', source_document='synthetic-profile', source_hash='h1',
            approved_skills=['Rust' if unrelated else 'Python'],
            verification_status=EvidenceVerificationStatus.UNVERIFIED if unverified else EvidenceVerificationStatus.VERIFIED),
        CandidateEvidence(evidence_id='cloud', source_document='synthetic-profile', source_hash='h2',
            approved_skills=['Cloud'], verification_status=EvidenceVerificationStatus.VERIFIED),
        CandidateEvidence(evidence_id='gap', source_document='synthetic-owner', source_hash='h3',
            fact_type='confirmed_gap', source_quote='I do not meet this Python requirement',
            verification_status=EvidenceVerificationStatus.VERIFIED)]
    version = evidence_version(evidence)
    match = CandidateMatch(job_revision_id=analysis.job_revision_id, profile_version=3,
        evidence_version=version, entries=[
            RequirementMatch(requirement_id='r', status=required,
                evidence_ids=['python'] if required in {MatchStatus.STRONG, MatchStatus.PARTIAL} else []),
            RequirementMatch(requirement_id='p', status=MatchStatus.STRONG, evidence_ids=['cloud'])])
    workflow = WorkflowState(workflow_id='synthetic-workflow', job_revision_id=analysis.job_revision_id,
        execution_mode=ExecutionMode.UI, target_country=TargetCountry.US,
        initiator=WorkflowInitiator(source=InitiatorSource.UI), jd_analysis=analysis,
        selected_profile_id='synthetic-profile',
        candidate_match=match, candidate_profile_version=3, candidate_evidence_version=version)
    store.ensure_case(workflow)
    store.save_checkpoint(workflow.workflow_id, workflow.workflow_id, {'workflow': workflow})
    with store.transaction() as conn:
        for item in evidence:
            conn.execute('INSERT INTO candidate_evidence '
                '(evidence_id,source_document,source_hash,verification_status,employer,approved_by,payload_json,created_at) '
                'VALUES (?,?,?,?,?,?,?,?)',
                (item.evidence_id, item.source_document, item.source_hash, item.verification_status.value,
                 item.employer, item.approved_by, item.model_dump_json(), item.created_at))
    return store, workflow, match, evidence


def approve_gap(store, wf, match, item, reason):
    service = ApprovalService(store)
    request = service.create_request(ApprovalRequest(
        workflow_id=wf.workflow_id, approval_type=ApprovalType.MISSING_INPUT,
        execution_mode=wf.execution_mode, target_country=wf.target_country,
        requested_action='confirm_eligibility_gap:r', request_revision=match.profile_version,
        context=ApprovalContext(artifact_digest=evidence_authority_fingerprint([item]),
            extra={'evidence_id': item.evidence_id, 'profile_id': wf.selected_profile_id,
                   'job_revision_id': match.job_revision_id,
                   'evidence_version': match.evidence_version, 'reason': reason})))
    assert service.resolve(request.approval_id, 'APPROVE', actor_id='synthetic-owner').status == 'resolved'
    return request.approval_id


def test_confirmed_mandatory_gap_overrides_rank(tmp_path):
    store, wf, match, evidence = case(tmp_path)
    reason = 'Owner confirmed absence'
    approval_id = approve_gap(store, wf, match, evidence[2], reason)
    gap = ConfirmedGap('r', 'gap', reason, match.job_revision_id,
                       match.profile_version, match.evidence_version, approval_id)
    result = assess_eligibility(store, wf.workflow_id, evidence, confirmed_gaps=[gap])
    assert result['eligibility'] == 'INELIGIBLE' and result['coverage'] == 0.5
    assert result['explanations'][0]['fact_refs'] == ['gap']


@pytest.mark.parametrize('status', [MatchStatus.MISSING, MatchStatus.UNKNOWN, MatchStatus.PARTIAL])
def test_mandatory_uncertainty_is_review(tmp_path, status):
    store, wf, _, evidence = case(tmp_path, required=status)
    result = assess_eligibility(store, wf.workflow_id, evidence)
    assert result['eligibility'] == 'REVIEW'
    assert result['explanations'][0]['label'] != 'CONFIRMED_GAP'


@pytest.mark.parametrize('variant', ['unrelated', 'unverified'])
def test_unrelated_or_unverified_fact_cannot_support(tmp_path, variant):
    store, wf, _, evidence = case(tmp_path, **{variant: True})
    result = assess_eligibility(store, wf.workflow_id, evidence)
    assert result['eligibility'] == 'REVIEW' and result['explanations'][0]['label'] == 'UNKNOWN'


def test_positive_fact_cannot_assert_gap(tmp_path):
    store, wf, match, evidence = case(tmp_path)
    gap = ConfirmedGap('r', 'python', 'Unsupported absence claim', match.job_revision_id,
                       match.profile_version, match.evidence_version, 'none')
    with pytest.raises(ValueError, match='verified fact'):
        assess_eligibility(store, wf.workflow_id, evidence, confirmed_gaps=[gap])


def test_typed_gap_without_human_approval_cannot_disqualify(tmp_path):
    store, wf, match, evidence = case(tmp_path)
    gap = ConfirmedGap('r', 'gap', 'Owner confirmed absence', match.job_revision_id,
                       match.profile_version, match.evidence_version, 'missing-approval')
    with pytest.raises(ValueError, match='human approval'):
        assess_eligibility(store, wf.workflow_id, evidence, confirmed_gaps=[gap])


def test_wrong_set_or_changed_fact_fails_closed(tmp_path):
    store, wf, _, evidence = case(tmp_path)
    foreign = CandidateEvidence(evidence_id='foreign', source_document='other-profile', source_hash='h4',
        approved_skills=['Python'], verification_status=EvidenceVerificationStatus.VERIFIED)
    with pytest.raises(ValueError, match='canonical evidence set'):
        assess_eligibility(store, wf.workflow_id, [*evidence, foreign])
    altered = evidence[0].model_copy(update={'approved_skills': ['unreviewed']})
    with pytest.raises(ValueError, match='shared-store record'):
        assess_eligibility(store, wf.workflow_id, [altered, *evidence[1:]])


def test_current_workflow_revision_and_deterministic_explanation(tmp_path):
    store, wf, _, evidence = case(tmp_path)
    first = assess_eligibility(store, wf.workflow_id, evidence)
    assert first == assess_eligibility(store, wf.workflow_id, list(reversed(evidence)))
    assert first['eligibility'] == 'ELIGIBLE' and first['coverage'] == 1.0
    newer = wf.model_copy(update={'job_revision_id': 'job:3'})
    store.save_checkpoint(wf.workflow_id, wf.workflow_id, {'workflow': newer})
    with pytest.raises(ValueError, match='current workflow'):
        assess_eligibility(store, wf.workflow_id, evidence)

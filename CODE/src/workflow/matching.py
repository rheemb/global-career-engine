"""Revision-bound eligibility and explanations over the shared match contract.

This projection never upgrades a matcher result or infers a qualification from
an absent fact. A confirmed mandatory conflict is an explicit, cited input.
The caller persists the returned assessment with the owning workflow revision.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable

from src.workflow.domain import (
    CandidateEvidence, CandidateMatch, EvidenceVerificationStatus, JDAnalysis,
    MatchStatus, RequirementKind, WorkflowState,
)
from src.ingestion.candidate_evidence import evidence_version
from src.ingestion.candidate_evidence import evidence_authority_fingerprint
from src.agents.candidate_matching import CandidateMatcher

#: Persisted assessments reuse the authoritative event ledger.
ASSESSMENT_EVENT = "MATCH_ASSESSMENT"


@dataclass(frozen=True)
class ConfirmedGap:
    requirement_id: str
    evidence_id: str
    reason: str
    job_revision_id: str
    profile_version: int
    evidence_version: str
    approval_id: str


def assess_eligibility(
    store,
    workflow_id: str,
    evidence: Iterable[CandidateEvidence],
    *,
    confirmed_gaps: Iterable[ConfirmedGap] = (),
) -> dict:
    """Return eligibility first and transparent relevance/coverage second.

    A gap must cite a verified, scoped fact and the exact assessment revision.
    ``MISSING`` from the matcher means missing supporting evidence, not proof
    that the candidate lacks the qualification.
    """
    current_workflow = (store.load_graph_state(workflow_id) or {}).get("workflow")
    if current_workflow is None or current_workflow.workflow_id != workflow_id:
        raise ValueError("Current workflow is unavailable")
    analysis = current_workflow.jd_analysis
    match = current_workflow.candidate_match
    if analysis is None or match is None:
        raise ValueError("Current JD analysis and match are required")
    evidence = list(evidence)
    if not match.evidence_version or match.job_revision_id != analysis.job_revision_id:
        raise ValueError("Current job and evidence revisions are required")
    if (current_workflow.job_revision_id != analysis.job_revision_id or
        current_workflow.candidate_profile_version != match.profile_version or
        current_workflow.candidate_evidence_version != match.evidence_version or
        evidence_version(evidence) != match.evidence_version):
        raise ValueError("Assessment inputs differ from the current workflow and canonical evidence set")
    from src.workflow.passport_sections import profile_blockers
    from src.workflow.passport import fact_authority_blockers
    if profile_blockers(store, current_workflow):
        raise ValueError("Current profile authority changed")
    with store._read() as conn:
        for item in evidence:
            row = conn.execute("SELECT payload_json FROM candidate_evidence WHERE evidence_id=?",
                               (item.evidence_id,)).fetchone()
            if row is None:
                raise ValueError("Evidence is absent from the shared store")
            persisted = CandidateEvidence.model_validate_json(row[0])
            if evidence_authority_fingerprint([item]) != evidence_authority_fingerprint([persisted]):
                raise ValueError("Evidence differs from its current shared-store record")
    blockers = fact_authority_blockers(store, [item.evidence_id for item in evidence],
                                       permitted_use="application",
                                       country=current_workflow.destination_country_code or None,
                                       workflow_id=workflow_id)
    if blockers:
        raise ValueError("Evidence authority changed or is outside the workflow scope")
    requirements = {item.requirement_id: item for item in analysis.requirements}
    if len(requirements) != len(analysis.requirements):
        raise ValueError("Requirement IDs must be unique")
    entries = {item.requirement_id: item for item in match.entries}
    if len(entries) != len(match.entries) or set(entries) != set(requirements):
        raise ValueError("Match entries must cover each current requirement exactly once")
    verified = {item.evidence_id: item for item in evidence
                if item.verification_status is EvidenceVerificationStatus.VERIFIED}
    if len({item.evidence_id for item in evidence}) != len(evidence):
        raise ValueError("Evidence IDs must be unique")
    # Reuse the accepted deterministic matcher to check whether a cited fact
    # actually supports the named requirement. Negative declarations never
    # enter that positive-evidence path.
    recomputed = CandidateMatcher().match(
        analysis, [item for item in evidence if item.fact_type != "confirmed_gap"],
        profile_version=match.profile_version, evidence_version=match.evidence_version,
    )
    supported = {item.requirement_id: item for item in recomputed.entries}
    gaps = {}
    for gap in confirmed_gaps:
        gap_fact = verified.get(gap.evidence_id)
        if (gap.requirement_id not in requirements or
            requirements[gap.requirement_id].kind is not RequirementKind.REQUIRED or
            gap_fact is None or gap_fact.fact_type != "confirmed_gap" or
            not gap_fact.source_quote.strip() or not gap.reason.strip() or
            gap.job_revision_id != match.job_revision_id or
            gap.profile_version != match.profile_version or
            gap.evidence_version != match.evidence_version or
            gap.requirement_id in gaps):
            raise ValueError("Confirmed gap must cite a verified fact and exact current revision")
        with store._read() as conn:
            approved = conn.execute(
                "SELECT approval_type,status,workflow_id,request_revision,requested_action,artifact_digest,"
                "context_json,resolved_by,superseded_at,legacy FROM approvals WHERE approval_id=?",
                (gap.approval_id,),
            ).fetchone()
            resolution = conn.execute(
                "SELECT actor_id FROM approval_resolutions WHERE approval_id=? AND action='APPROVE' "
                "ORDER BY resolved_at DESC LIMIT 1", (gap.approval_id,),
            ).fetchone()
        try:
            extra = json.loads(approved["context_json"]).get("extra", {}) if approved else {}
        except (TypeError, ValueError):
            extra = {}
        if (approved is None or resolution is None or not resolution["actor_id"] or
            approved["approval_type"] != "MISSING_INPUT" or approved["status"] != "APPROVED" or
            approved["workflow_id"] != workflow_id or approved["request_revision"] != match.profile_version or
            approved["requested_action"] != f"confirm_eligibility_gap:{gap.requirement_id}" or
            approved["artifact_digest"] != evidence_authority_fingerprint([gap_fact]) or
            not approved["resolved_by"] or approved["superseded_at"] or approved["legacy"] or
            extra.get("evidence_id") != gap.evidence_id or
            not current_workflow.selected_profile_id or
            extra.get("profile_id") != current_workflow.selected_profile_id or
            extra.get("job_revision_id") != match.job_revision_id or
            extra.get("evidence_version") != match.evidence_version or
            extra.get("reason") != gap.reason):
            raise ValueError("Confirmed gap requires an exact current human approval")
        gaps[gap.requirement_id] = gap

    explanations = []
    mandatory_unknown = False
    for requirement in analysis.requirements:
        entry = entries[requirement.requirement_id]
        cited = sorted(set(entry.evidence_ids) & set(verified))
        gap = gaps.get(requirement.requirement_id)
        if gap:
            label = "CONFIRMED_GAP"
            refs = [gap.evidence_id]
            reason = gap.reason
        elif (entry.status in {MatchStatus.STRONG, MatchStatus.PARTIAL} and cited and
              supported[requirement.requirement_id].status in {MatchStatus.STRONG, MatchStatus.PARTIAL} and
              set(cited) & set(supported[requirement.requirement_id].evidence_ids)):
            label = ("STRONG" if entry.status is MatchStatus.STRONG and
                     supported[requirement.requirement_id].status is MatchStatus.STRONG else "PARTIAL")
            refs = sorted(set(cited) & set(supported[requirement.requirement_id].evidence_ids))
            reason = entry.rationale or "Verified evidence supports this requirement."
        else:
            label = "UNKNOWN"
            refs = []
            reason = "No verified, scoped fact establishes this requirement or a confirmed gap."
        if requirement.kind is RequirementKind.REQUIRED and label not in {"STRONG", "CONFIRMED_GAP"}:
            mandatory_unknown = True
        explanations.append({
            "requirement_id": requirement.requirement_id,
            "requirement": requirement.text,
            "kind": requirement.kind.value,
            "label": label,
            "fact_refs": refs,
            "reason": reason,
        })

    eligibility = ("INELIGIBLE" if gaps else "REVIEW" if mandatory_unknown else "ELIGIBLE")
    strong = sum(item["label"] == "STRONG" for item in explanations)
    partial = sum(item["label"] == "PARTIAL" for item in explanations)
    coverage = round((strong + partial * 0.5) / len(explanations), 4) if explanations else 0.0
    revision = {
        "job_revision_id": match.job_revision_id,
        "job_source_hash": analysis.source_hash,
        "profile_version": match.profile_version,
        "evidence_version": match.evidence_version,
    }
    payload = {"revision": revision, "explanations": explanations, "eligibility": eligibility}
    assessment_id = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {
        "assessment_id": assessment_id,
        "revision": revision,
        "eligibility": eligibility,
        "coverage": coverage,
        "relevance": {"strong": strong, "partial": partial, "total": len(explanations)},
        "explanations": explanations,
    }


# ---------------------------------------------------------------------------
# Persistence and revision invalidation (GCE-018 batch 2)
# ---------------------------------------------------------------------------


def _assessment_payload(assessment: dict) -> dict:
    return {
        "revision": assessment.get("revision"),
        "explanations": assessment.get("explanations"),
        "eligibility": assessment.get("eligibility"),
    }


def _assessment_digest(assessment: dict) -> str:
    return hashlib.sha256(
        json.dumps(_assessment_payload(assessment), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _current_revision(workflow: Any) -> dict:
    match = getattr(workflow, "candidate_match", None)
    analysis = getattr(workflow, "jd_analysis", None)
    if match is None or analysis is None:
        raise ValueError("Current JD analysis and match are required")
    return {
        "job_revision_id": match.job_revision_id,
        "job_source_hash": analysis.source_hash,
        "profile_version": match.profile_version,
        "evidence_version": match.evidence_version,
    }


def persist_assessment(store, workflow_id: str, assessment: dict, *, evidence, confirmed_gaps=(), occurred_at: Any = None) -> dict:
    """Persist an eligibility assessment against its exact current revision.

    The assessment is appended to the shared event ledger. A caller cannot
    persist a screenshot of a different revision, a tampered explanation set or
    a fabricated assessment id.
    """
    from dataclasses import asdict
    from src.workflow.question_authority import AtomicStore

    evidence = list(evidence)
    confirmed_gaps = list(confirmed_gaps)
    with store.transaction() as conn:
        bound = AtomicStore(store, conn)
        current = (bound.load_graph_state(workflow_id) or {}).get("workflow")
        if current is None or assessment.get("revision") != _current_revision(current):
            raise ValueError("Assessment revision differs from the current workflow")
        calculated = assess_eligibility(bound, workflow_id, evidence, confirmed_gaps=confirmed_gaps)
        if calculated != assessment:
            raise ValueError("Assessment does not match current authorized evidence")
        return _append_assessment(bound, workflow_id, calculated, sorted(item.evidence_id for item in evidence),
                                  [asdict(gap) for gap in confirmed_gaps], occurred_at)


def _append_assessment(store, workflow_id, assessment, evidence_ids, confirmed_gaps, occurred_at):
    for row in store.list_events(workflow_id=workflow_id):
        if row["event_type"] == ASSESSMENT_EVENT:
            prior = json.loads(row["payload_json"])
            if (prior.get("assessment") == assessment and
                    prior.get("confirmed_gaps") == confirmed_gaps and prior.get("evidence_ids") == evidence_ids):
                return {"ok": True, "assessment_id": assessment["assessment_id"], "written": 0,
                        "recorded_at": prior["recorded_at"]}
    expected_id = assessment["assessment_id"]
    stamp = occurred_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    written = store.record_workflow_events(
        workflow_id,
        [
            {
                "event_type": ASSESSMENT_EVENT,
                "occurred_at": stamp,
                "assessment": assessment,
                "evidence_ids": evidence_ids,
                "confirmed_gaps": confirmed_gaps,
                "recorded_at": stamp,
            }
        ],
    )
    return {"ok": True, "assessment_id": expected_id, "written": int(written), "recorded_at": stamp}


def latest_assessment(store, workflow_id: str) -> dict | None:
    """Return the newest persisted assessment, marked stale after revision change."""
    rows = store.list_events(workflow_id=workflow_id) or []
    latest: dict | None = None
    latest_inputs: dict = {}
    latest_key: tuple[str, int] = ("", -1)
    for index, row in enumerate(rows):
        if str(row.get("event_type") or "") != ASSESSMENT_EVENT:
            continue
        try:
            payload = json.loads(str(row.get("payload_json") or "{}"))
        except (TypeError, ValueError):
            continue
        assessment = payload.get("assessment") if isinstance(payload, dict) else None
        if isinstance(assessment, dict):
            key = (str(payload.get("recorded_at") or row.get("occurred_at") or ""), index)
            if key >= latest_key:
                latest_key = key
                latest = assessment
                latest_inputs = payload
    if latest is None:
        return None
    current = (store.load_graph_state(workflow_id) or {}).get("workflow")
    integrity_ok = str(latest.get("assessment_id") or "") == _assessment_digest(latest)
    stale = True
    reason = "Current workflow is unavailable"
    if current is not None:
        try:
            current_revision = _current_revision(current)
        except ValueError as exc:
            reason = str(exc)
        else:
            stale = not (
                latest.get("revision") == current_revision
                and getattr(current, "job_revision_id", "") == current_revision["job_revision_id"]
                and getattr(current, "candidate_profile_version", None) == current_revision["profile_version"]
                and getattr(current, "candidate_evidence_version", "") == current_revision["evidence_version"]
            )
            reason = "Assessment inputs changed; reassess before reuse" if stale else ""
    if integrity_ok and not stale:
        try:
            identifiers = latest_inputs["evidence_ids"]
            with store._read() as conn:
                evidence = [
                    CandidateEvidence.model_validate_json(conn.execute(
                        "SELECT payload_json FROM candidate_evidence WHERE evidence_id=?", (identifier,)
                    ).fetchone()[0])
                    for identifier in identifiers
                ]
            gaps = [ConfirmedGap(**gap) for gap in latest_inputs["confirmed_gaps"]]
            stale = assess_eligibility(store, workflow_id, evidence, confirmed_gaps=gaps) != latest
        except (KeyError, TypeError, ValueError):
            stale = True
        if stale:
            reason = "Assessment evidence or approval changed; reassess before reuse"
    return {
        "assessment": latest,
        "integrity_ok": integrity_ok,
        "stale": stale,
        "reusable": bool(integrity_ok and not stale),
        "invalidated_reason": reason,
    }


def explanation_payload(store, workflow_id: str) -> dict:
    """Read-only payload for the UI/API; never upgrades a stale assessment."""
    persisted = latest_assessment(store, workflow_id)
    if persisted is None:
        return {"ok": False, "error": "no persisted assessment for this workflow"}
    assessment = persisted["assessment"]
    return {
        "ok": True,
        "workflow_id": workflow_id,
        "assessment_id": assessment.get("assessment_id"),
        "revision": assessment.get("revision"),
        "eligibility": assessment.get("eligibility"),
        "coverage": assessment.get("coverage"),
        "relevance": assessment.get("relevance"),
        "explanations": assessment.get("explanations") or [],
        "stale": persisted["stale"],
        "reusable": persisted["reusable"],
        "integrity_ok": persisted["integrity_ok"],
        "invalidated_reason": persisted["invalidated_reason"],
    }

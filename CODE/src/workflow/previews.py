"""Artifact preview boundary (Phase 9).

Provenance: refactored from ``layoff-pilot/src/layoff_pilot/previews.py``. The
source's legacy job-loader/planner previews are dropped; this module reports only
what the durable store actually holds and marks later-phase capabilities
explicitly **unavailable** instead of fabricating a tailored resume or a score.

Phase 10 (evidence-backed tailoring / base matrix) and Phase 11 (explainable
alignment) are not implemented yet, so :class:`PreviewService` returns structured
unavailable responses. No I/O, no model, no browser.
"""

from __future__ import annotations

from typing import Any


def unavailable(capability: str, phase: str, *, detail: str = "") -> dict[str, Any]:
    """A structured, honest "not available yet" response."""
    return {
        "ok": False,
        "unavailable": True,
        "capability": capability,
        "phase": phase,
        "message": detail or f"{capability} is not available until {phase}.",
    }


def artifact_preview(state: dict[str, Any]) -> dict[str, Any]:
    """Read-only projection of immutable artifact references for a graph state.

    Reports only what exists. A missing tailored resume or alignment report is
    ``False`` (unavailable), never a fabricated artifact or score.
    """
    workflow = state.get("workflow") if isinstance(state, dict) else None
    versions = list(getattr(workflow, "resume_versions", None) or [])
    claim_report = state.get("claim_report") if isinstance(state, dict) else None
    alignment_report = state.get("alignment_report") if isinstance(state, dict) else None

    notes: list[str] = []
    if versions:
        notes.append("Tailored resume versions are bound to an immutable digest.")
    else:
        notes.append(
            "No tailored resume version is bound to this workflow yet "
            "(Phase 10 evidence-backed tailoring is not enabled in this build)."
        )
    if claim_report is None:
        notes.append("Claim validation has not run for this workflow (Phase 10).")
    else:
        notes.append("Claims are evidence-validated; generated text is never treated as evidence.")
    if alignment_report is None:
        notes.append("Explainable alignment (Phase 11) is not available yet; no ATS score is fabricated.")
    else:
        notes.append("Alignment report available.")

    return {
        "immutable_versions": [
            {
                "version_id": version.version_id,
                "parent_id": version.parent_id,
                "kind": version.kind.value,
                "digest": version.digest,
                "claim_report_id": version.claim_report_id,
                "artifact_refs": list(version.artifact_refs),
                "created_at": version.created_at,
            }
            for version in versions
        ],
        "tailored_resume_available": bool(versions),
        "claim_validation_available": claim_report is not None,
        "alignment_available": alignment_report is not None,
        "notes": notes,
    }


def application_plan_review(plan: Any, *, company: str = "", role: str = "", country: str = "") -> dict[str, Any]:
    """Backend final-review projection from the real ApplicationPlan."""
    from src.agents.ats_flow.lever import LEVER_HANDOFF, is_lever_plan
    from src.agents.ats_flow.ashby import ASHBY_HANDOFF, is_ashby_plan

    from src.agents.ats_flow.icims import ICIMS_HANDOFF, is_icims_plan

    manual_reason = next((reason for matches, reason in (
        (is_icims_plan(plan), ICIMS_HANDOFF), (is_ashby_plan(plan), ASHBY_HANDOFF), (is_lever_plan(plan), LEVER_HANDOFF),
    ) if matches), "")
    questions = []
    for field in list(getattr(plan, "prepared_fields", []) or []):
        get = field.get if isinstance(field, dict) else lambda key, default=None: getattr(field, key, default)
        questions.append({
            "label": get("label", ""),
            "canonical_key": get("canonical_key", ""),
            "value": get("answer", None),
            "source": get("source", ""),
            "required": bool(get("required", True)),
            "status": get("validation_state", "RESOLVED"),
        })
    uploads = list(getattr(plan, "uploaded_documents", []) or [])
    resume = ""
    if uploads:
        first = uploads[0]
        ref = first.get("ref", "") if isinstance(first, dict) else getattr(first, "ref", "")
        resume = str(ref).split("\\")[-1].split("/")[-1]
    unresolved = list(getattr(plan, "unresolved_questions", []) or [])
    return {
        "workflow_id": getattr(plan, "workflow_id", ""),
        "job_id": getattr(plan, "job_id", ""),
        "company": company,
        "role": role,
        "country": country,
        "application_url": getattr(plan, "apply_url", ""),
        "resume": resume,
        "resume_digest": getattr(plan, "resume_digest", ""),
        "questions": questions,
        "unresolved_count": len(unresolved),
        "submission_ready": not unresolved and not manual_reason,
        **({"manual_handoff": manual_reason} if manual_reason else {}),
        "plan_id": getattr(plan, "plan_id", ""),
        "plan_version": getattr(plan, "plan_version", 1),
        "plan_digest": getattr(plan, "plan_digest", ""),
    }


class PreviewService:
    """Preview entry points. Phase 10/11/13 capabilities return unavailable."""

    def resume_preview(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return unavailable("resume_preview", "Phase 10")

    def tailored_resume_preview(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return unavailable("tailored_resume_preview", "Phase 10")

    def alignment_preview(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return unavailable("alignment_preview", "Phase 11")

    def outreach_preview(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return unavailable("outreach_preview", "Phase 13")

    def application_plan_review(self, plan: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return application_plan_review(plan, **kwargs)


__all__ = ["unavailable", "artifact_preview", "application_plan_review", "PreviewService"]

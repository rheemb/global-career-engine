"""Shared view-model rules — one definition for UI and Telegram (W9, audit H5).

Before W9 the same business rules lived twice: ``app.js`` computed next
actions, PDF trust and answer display in the browser, and string-sniffed
``"409"``/``"plan changed"`` out of error messages. This module is the single
server-side definition; projections embed the results in their payloads so
*every* channel renders identical language (doc 07: ``presentation.py`` shared
view models, UI + Telegram parity).

All functions are pure and never raise: a presentation helper must not become
a new failure surface.
"""

from __future__ import annotations

from typing import Any

#: Canonical status-phrase table (single source; STATUS_PHRASE in ui_data
#: delegates here so the grid, drawer, cards and pipeline share wording).
STATUS_PHRASE: dict[str, str] = {
    "READY": "queued",
    "SAVED": "queued",
    "RUNNING": "running",
    "WAITING_APPROVAL": "pending approval",
    "HELD": "held",
    "RETRY_SCHEDULED": "retry scheduled",
    "NEEDS_INPUT": "needs input",
    "RECONCILING": "reconciling",
    "COMPLETED": "completed",
    "PDF_GENERATED": "pdf generated",
    "FAILED": "failed",
    "CANCELLED": "cancelled",
    "IGNORED": "ignored",
    "APPLIED": "applied",
    "INTERVIEW": "interview",
    "OFFER": "offer",
    "REJECTED": "rejected",
    "REJECTED_BY_EMPLOYER": "rejected by employer",
    "IMPORTED": "imported",
}

#: Statuses under which the tailored PDF is review-only (never trust-approved).
_UNVERIFIED_STATUSES = {"NEEDS_INPUT", "FAILED"}


def status_phrase(status: Any) -> str:
    key = str(getattr(status, "value", status) or "").upper()
    return STATUS_PHRASE.get(key, key.lower().replace("_", " ") if key else "unknown")


def next_action(detail: dict[str, Any], application: dict[str, Any] | None = None) -> str:
    """The single next-action rule (was duplicated in app.js ``nextAction``).

    Order is contract: questions → stop reason → final review → approval → status.
    """
    if application and application.get("pending_questions"):
        return "Answer application question"
    if str(detail.get("status") or "") in {"NEEDS_INPUT", "FAILED"} and detail.get("workflow_errors"):
        error = detail["workflow_errors"][-1]
        return f"Review {error.get('stage', '')}: {error.get('reason', '')}"
    if application and application.get("final_review") and application["final_review"].get("submission_ready"):
        return "Review final application plan"
    if any(str(a.get("status")) in {"PENDING", "HELD"} for a in (detail.get("approvals") or [])):
        return "Resolve approval"
    return str(detail.get("status_detail") or detail.get("status") or "Monitor")


def discovery_destination(detail: dict[str, Any], application: dict[str, Any], session: dict | None = None) -> dict:
    """Read-only navigation, never permission to run or resolve a gate."""
    from urllib.parse import quote
    workflow_id=str(detail.get('workflow_id') or application.get('workflow_id') or '')
    tab='overview'
    label=next_action(detail,application)
    if (application or {}).get('pending_questions'):
        tab='application'
    elif session and session.get('state') not in {'STOPPED','LATER'}:
        tab='application'
        label='Review browser session: '+str(session.get('state') or 'unavailable')
    elif (application or {}).get('final_review') and application['final_review'].get('submission_ready'):
        tab='application'
    else:
        pending=[a for a in detail.get('approvals',[]) if str(a.get('status')) in {'PENDING','HELD'}]
        kinds={str(a.get('gate_kind') or '') for a in pending}
        if 'FINAL_SUBMIT' in kinds:tab='application';label='Review final application plan'
        elif 'RESUME_PACKAGE' in kinds:tab='resume';label='Review resume package'
        elif 'MATCH' in kinds:label='Review candidate match'
    return {'workflow_id':workflow_id,'stage':str(detail.get('status') or 'unavailable'),
            'next_action':label,'tab':tab,'href':'#workflow:'+quote(workflow_id,safe='')+'/'+tab,
            'destination_country_code':detail.get('destination_country_code') or detail.get('country') or '',
            'base_profile_id':application.get('selected_profile_id') or detail.get('base_resume_profile_id') or '','session_state':(session or {}).get('state')}


def pdf_trust(detail: dict[str, Any]) -> dict[str, Any]:
    """The single PDF-trust rule (was duplicated in app.js ``renderResume``)."""
    obs = detail.get("tailoring_observability") or {}
    try:
        considered = int(obs.get("bullets_considered") or 0)
        meaningful = int(obs.get("meaningful_jd_aligned_changes") or 0)
    except (TypeError, ValueError):
        considered, meaningful = 0, 0
    review_only = bool(
        detail.get("pdf_review_only")
        or str(detail.get("status") or "") in _UNVERIFIED_STATUSES
        or (considered > 0 and meaningful == 0)
    )
    label = "Download PDF for review (not approved as tailored)" if review_only else "Download tailored PDF"
    return {"review_only": review_only, "label": label}


def review_answer(value: Any) -> str:
    """The single answer-display rule (was duplicated in app.js ``reviewAnswer``)."""
    if value is None:
        return ""
    if isinstance(value, dict):
        for key in ("value", "label", "answer", "text", "name"):
            answer = value.get(key)
            if isinstance(answer, str):
                return answer
        return "Needs confirmation"
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value)
    return str(value)


def is_confirmation_needed(value: Any) -> bool:
    """True when a displayed answer still requires the operator's confirmation."""
    return review_answer(value) == "Needs confirmation"


def classify_decision_error(exc: Any) -> dict[str, Any]:
    """Classify an approval-resolution failure into a stable contract.

    Replaces the frontend's ``msg.includes('409') || includes('plan changed')``
    string sniffing: callers pass the exception/message and get a structured
    ``{kind, toast}`` answer. ``kind`` is one of ``plan_changed``,
    ``not_found``, ``conflict``, ``error``.
    """
    message = str(getattr(exc, "message", "") or exc or "")
    lowered = message.lower()
    if "409" in lowered or "plan changed" in lowered:
        kind = "plan_changed"
        toast = "Plan changed; review the latest plan before submitting."
    elif "404" in lowered or "not found" in lowered:
        kind = "not_found"
        toast = "Approval not found; refresh and try again."
    elif "conflict" in lowered:
        kind = "conflict"
        toast = "Conflict: the approval was already resolved."
    else:
        kind = "error"
        toast = f"Decision failed: {message}"
    return {"kind": kind, "toast": toast, "message": message}


def embed_view_models(detail: dict[str, Any], application: dict[str, Any] | None = None) -> dict[str, Any]:
    """Attach the shared view models to a drawer/detail payload (server-side).

    ``next_action`` / ``pdf_trust`` ride in the payload so the frontend renders
    instead of computing; the JS functions remain as display-only fallbacks.
    """
    view = dict(detail or {})
    view["view_models"] = {
        "next_action": next_action(view, application),
        "pdf_trust": pdf_trust(view),
    }
    return view


__all__ = [
    "STATUS_PHRASE",
    "status_phrase",
    "next_action",
    "pdf_trust",
    "review_answer",
    "is_confirmation_needed",
    "classify_decision_error",
    "embed_view_models",
]

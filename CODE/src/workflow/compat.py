"""Legacy dataclass shims and domain converters (Phase 1).

Provenance: refactored from ``layoff-pilot/src/layoff_pilot/types.py``.

W9 (audit M1): this module is a deliberate legacy shim, not dead residue. It
stays because the agent-layer entry points (``agents.jev``,
``agents.outreach_agent``, ``agents.resume_agent``,
``notifications.telegram_transport``, ``workflow.events``,
``workflow.outreach_executor``) and the migration-boundary tests still speak
the frozen-dataclass vocabulary. It is NOT a second authority for workflow
state: :mod:`workflow.domain` remains the single authority, and every
converter imports :mod:`workflow.domain` lazily so importing this module never
pulls Pydantic eagerly and never performs I/O. The boundary records below
(research, outreach, resume selection) are the legacy shapes those entry
points consume; do not add parallel copies of already-validated domain models
here — new code should speak :mod:`workflow.domain` directly.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:  # pragma: no cover - typing only, avoids runtime coupling
    from src.workflow.domain import (
        ApprovalRequest as DomainApprovalRequest,
        ExecutionMode,
        TargetCountry,
    )


DecisionRoute = Literal["proceed", "human_review", "skip", "retry"]
ApprovalDecisionValue = Literal["approve", "reject", "hold"]
WorkflowStatus = Literal["completed", "approval_required", "blocked", "retry_required", "failed"]
ApprovalStatus = Literal["pending", "approved", "rejected", "held", "executed"]


@dataclass(frozen=True)
class JobContext:
    company: str
    title: str
    url: str
    score: str = ""
    stage: str = ""
    jd_text: str = ""
    source: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def as_state(self) -> dict[str, Any]:
        # NOTE: this mirrors the legacy shape, including the historical 4000-char
        # JD truncation, so existing callers are unchanged. New code must carry
        # the full JD via workflow.domain contracts instead.
        return {
            "company": self.company,
            "title": self.title,
            "url": self.url,
            "score": self.score,
            "stage": self.stage,
            "jd_text": self.jd_text[:4000],
            "source": self.source,
            "metadata": self.metadata,
        }


@dataclass(frozen=True)
class JEVDecision:
    route: DecisionRoute
    authorized: bool
    confidence: float | None = None
    risk_score: float | int | None = None
    reason: str = ""
    request_id: str = ""
    raw: Any = None


@dataclass(frozen=True)
class ApprovalRequest:
    request_id: str
    job: JobContext
    action: str
    summary: str
    options: tuple[ApprovalDecisionValue, ...] = ("approve", "reject", "hold")


@dataclass(frozen=True)
class ApprovalDecision:
    request_id: str
    decision: ApprovalDecisionValue
    source: str
    actor: str = ""
    note: str = ""


@dataclass(frozen=True)
class StoredApproval:
    request: ApprovalRequest
    status: ApprovalStatus = "pending"
    decision: ApprovalDecision | None = None
    created_at: str = ""
    updated_at: str = ""

    @property
    def request_id(self) -> str:
        return self.request.request_id


@dataclass(frozen=True)
class WorkflowActionResult:
    status: WorkflowStatus
    action: str
    job: JobContext
    commands_run: tuple[str, ...] = ()
    approval_request: ApprovalRequest | None = None
    decision: JEVDecision | None = None
    message: str = ""
    payload: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == "completed"


# ---------------------------------------------------------------------------
# Domain compatibility bridge (lazy import)
# ---------------------------------------------------------------------------


def target_country_from_country(country: str) -> "TargetCountry | None":
    """Map a destination country/region code to a domain template region.

    Returns ``None`` when the mapping is ambiguous (for example ``gb``/``ch``)
    so callers must ask for an explicit choice rather than silently defaulting.
    """
    from src.workflow.domain import target_country_for_destination

    return target_country_for_destination(country)


def to_domain_approval_request(
    request: "ApprovalRequest",
    *,
    workflow_id: str,
    execution_mode: "ExecutionMode | str",
    target_country: "TargetCountry | str",
    approval_type: Any,
    job_id: str = "",
    application_case_id: str = "",
) -> "DomainApprovalRequest":
    """Convert a legacy :class:`ApprovalRequest` into a domain ApprovalRequest.

    ``workflow_id``, ``execution_mode``, ``target_country`` and
    ``approval_type`` are required because the legacy record does not carry them;
    supplying them explicitly avoids inventing values.
    """
    from src.workflow.domain import (
        ApprovalContext,
        ApprovalRequest as DomainApprovalRequest,
        ApprovalType,
        ExecutionMode,
        TargetCountry,
    )

    mode = execution_mode if isinstance(execution_mode, ExecutionMode) else ExecutionMode(execution_mode)
    region = target_country if isinstance(target_country, TargetCountry) else TargetCountry(target_country)
    atype = approval_type if isinstance(approval_type, ApprovalType) else ApprovalType(approval_type)
    return DomainApprovalRequest(
        approval_id=request.request_id,
        workflow_id=workflow_id,
        job_id=job_id,
        application_case_id=application_case_id,
        approval_type=atype,
        execution_mode=mode,
        target_country=region,
        requested_action=request.action,
        context=ApprovalContext(summary=request.summary),
    )


def from_domain_approval_request(
    request: "DomainApprovalRequest",
    job: "JobContext",
) -> "ApprovalRequest":
    """Project a domain ApprovalRequest back to the legacy dataclass shape.

    The legacy ``options`` tuple only supports approve/reject/hold, so any
    contextual domain action (edit/regenerate/skip/cancel) is intentionally not
    projected here.
    """
    keep = {"approve", "reject", "hold"}
    options = tuple(
        action.value.lower()
        for action in getattr(request, "available_actions", ())
        if action.value.lower() in keep
    ) or ("approve", "reject", "hold")
    return ApprovalRequest(
        request_id=request.approval_id,
        job=job,
        action=request.requested_action,
        summary=request.context.summary,
        options=options,  # type: ignore[arg-type]
    )


@dataclass(frozen=True)
class AgentEvent:
    timestamp: str
    event_type: str
    action: str = ""
    status: str = ""
    request_id: str = ""
    company: str = ""
    title: str = ""
    message: str = ""


@dataclass(frozen=True)
class ResearchSource:
    kind: str
    label: str
    value: str = ""


@dataclass(frozen=True)
class CompanyResearchResult:
    job: JobContext
    company_domain: str = ""
    mission_summary: str = ""
    product_summary: str = ""
    role_context: str = ""
    business_keywords: tuple[str, ...] = ()
    sources: tuple[ResearchSource, ...] = ()
    confidence: float = 0.0
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class OutreachDraft:
    audience: str
    subject: str
    body: str
    draft_only: bool = True


@dataclass(frozen=True)
class OutreachPack:
    job: JobContext
    drafts: tuple[OutreachDraft, ...] = ()
    personalization_notes: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    engine: str = "deterministic"
    llm_used: bool = False

    def draft_for(self, audience: str) -> "OutreachDraft | None":
        for draft in self.drafts:
            if draft.audience == audience:
                return draft
        return None


@dataclass(frozen=True)
class ResumeBulletSelection:
    bullet: str
    matched_keywords: tuple[str, ...] = ()
    score: int = 0


@dataclass(frozen=True)
class ResumeKeywordAssessment:
    matched_keywords: tuple[str, ...] = ()
    missing_keywords: tuple[str, ...] = ()
    ats_score: float = 0.0


@dataclass(frozen=True)
class ResumePlan:
    job: JobContext
    assessment: ResumeKeywordAssessment
    selected_bullets: tuple[ResumeBulletSelection, ...] = ()
    suggested_summary: str = ""
    warnings: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Legacy JSON approval decoding (Phase 7)
# ---------------------------------------------------------------------------
#
# These decoders replace the source's file-backed ``ApprovalStore``. The
# destination has NO second JSON approval authority: legacy files are read-only
# inputs, decoded here, and imported through the durable
# :class:`workflow.approval_service.ApprovalService` (marked immutable). Nothing
# here can authorize an action.


def job_context_from_dict(data: dict[str, Any]) -> JobContext:
    return JobContext(
        company=str(data.get("company", "")),
        title=str(data.get("title", "")),
        url=str(data.get("url", "")),
        score=str(data.get("score", "")),
        stage=str(data.get("stage", "")),
        jd_text=str(data.get("jd_text", "")),
        source=str(data.get("source", "")),
        metadata=dict(data.get("metadata") or {}),
    )


def approval_decision_from_dict(data: dict[str, Any] | None) -> ApprovalDecision | None:
    if not data:
        return None
    return ApprovalDecision(
        request_id=str(data.get("request_id", "")),
        decision=str(data.get("decision", "hold")),  # type: ignore[arg-type]
        source=str(data.get("source", "")),
        actor=str(data.get("actor", "")),
        note=str(data.get("note", "")),
    )


def approval_request_from_dict(data: dict[str, Any]) -> ApprovalRequest:
    return ApprovalRequest(
        request_id=str(data.get("request_id", "")),
        job=job_context_from_dict(dict(data.get("job") or {})),
        action=str(data.get("action", "")),
        summary=str(data.get("summary", "")),
        options=tuple(data.get("options") or ("approve", "reject", "hold")),  # type: ignore[arg-type]
    )


def stored_approval_from_dict(data: dict[str, Any]) -> StoredApproval:
    return StoredApproval(
        request=approval_request_from_dict(dict(data.get("request") or {})),
        status=str(data.get("status", "pending")),  # type: ignore[arg-type]
        decision=approval_decision_from_dict(data.get("decision")),
        created_at=str(data.get("created_at", "")),
        updated_at=str(data.get("updated_at", "")),
    )


def load_legacy_approval_records(path: str | Path) -> list[dict[str, Any]]:
    """Read raw legacy approval records for a non-destructive durable import.

    Returns the raw stored dicts (as ``ApprovalService.import_legacy_records``
    expects); it never writes and never upgrades a legacy record into an
    executable grant.
    """
    file_path = Path(path)
    data = json.loads(file_path.read_text(encoding="utf-8") or "{}")
    approvals = data.get("approvals", {}) if isinstance(data, dict) else {}
    return [raw for raw in approvals.values() if isinstance(raw, dict)]


__all__ = [
    "DecisionRoute",
    "ApprovalDecisionValue",
    "WorkflowStatus",
    "ApprovalStatus",
    "JobContext",
    "JEVDecision",
    "ApprovalRequest",
    "ApprovalDecision",
    "StoredApproval",
    "WorkflowActionResult",
    "AgentEvent",
    "ResearchSource",
    "CompanyResearchResult",
    "OutreachDraft",
    "OutreachPack",
    "ResumeBulletSelection",
    "ResumeKeywordAssessment",
    "ResumePlan",
    "target_country_from_country",
    "to_domain_approval_request",
    "from_domain_approval_request",
    "job_context_from_dict",
    "approval_decision_from_dict",
    "approval_request_from_dict",
    "stored_approval_from_dict",
    "load_legacy_approval_records",
]

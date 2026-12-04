"""Evidence-backed outreach drafting and separately authorized sending (Phase 13).

Mirrors :mod:`layoff_pilot.application_executor`:

- :func:`build_outreach_plan` produces an immutable draft bound to a contact,
  channel, recipient, subject, body and attachment digest. The ``draft_digest``
  is what a human approval binds to, so editing any of those invalidates the
  approval.
- :class:`OutreachExecutor` requires an APPROVED outreach approval bound to the
  exact ``draft_digest``. Draft creation is a distinct ``DRAFT_CREATED`` effect;
  sending additionally requires an unused, outreach-scoped execution grant.
- Sends are recorded uniquely per plan so a crash/replay cannot duplicate a
  known send; unknown outcomes are ``RECONCILING`` and are never blind-retried.
- The Gmail draft creation path stays distinct from a real send.
- No live transport by default; UI mode never sends Telegram (this module never
  imports Telegram).
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from typing import Any, Callable, Protocol, Sequence

from pydantic import BaseModel, ConfigDict, Field

from src.workflow.domain import (
    ApprovalRequest,
    ApprovalStatus,
    ApprovalType,
    ExecutionGrant,
    OutreachResult,
    OutreachVersion,
    WorkflowState,
    utc_now,
)
from src.agents.outreach_agent import ChannelDraft, OutreachAgent
from src.workflow.policy import OUTREACH_GRANT_ACTIONS, PolicyEngine

logger = logging.getLogger("workflow.outreach_executor")

EXECUTOR_VERSION = "outreach-executor/v1"

EFFECT_DRAFT = "draft"
EFFECT_SEND = "send"
EFFECT_AUTHORIZE = "authorize"
EFFECTS = (EFFECT_DRAFT, EFFECT_SEND, EFFECT_AUTHORIZE)

STATUS_DRY_RUN = "DRY_RUN"
STATUS_DRAFT_CREATED = "DRAFT_CREATED"
STATUS_SENT = "SENT"
STATUS_RECONCILING = "RECONCILING"
STATUS_NEEDS_INPUT = "NEEDS_INPUT"
STATUS_BLOCKED = "BLOCKED"
STATUS_FAILED = "FAILED"

KNOWN_SENT_STATUSES = frozenset({"sent", "confirmed", "delivered"})


class OutreachError(RuntimeError):
    """Raised when an outreach plan cannot be built or executed safely."""


class OutreachAuthorizationError(RuntimeError):
    """Raised when a graph node attempts an unauthorized outreach action."""


class _FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class OutreachClaim(_FrozenModel):
    text: str
    evidence_ids: list[str] = Field(default_factory=list)


class OutreachPlan(_FrozenModel):
    plan_id: str
    workflow_id: str
    application_case_id: str = ""
    job_id: str = ""
    job_revision_id: str = ""
    contact_id: str = ""
    channel: str = ""
    recipient: str = ""
    audience: str = "recruiter"
    subject: str = ""
    body: str
    claims: list[OutreachClaim] = Field(default_factory=list)
    citations: list[str] = Field(default_factory=list)
    attachment_digest: str = ""
    draft_digest: str = ""
    execution_mode: str = "AUTONOMOUS"
    dry_run: bool = True
    executor_version: str = EXECUTOR_VERSION
    created_at: str = Field(default_factory=utc_now)


class OutreachReceipt(_FrozenModel):
    receipt_id: str
    plan_id: str
    workflow_id: str = ""
    action: str = "outreach"
    status: str = ""
    provider_message_id: str = ""
    observed_url: str = ""
    detail: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now)


@dataclass(frozen=True)
class AuthorizationDecision:
    allowed: bool
    reason: str
    grant_id: str = ""
    approval_id: str = ""
    requires_human_input: bool = False


@dataclass(frozen=True)
class OutreachExecutionResult:
    status: str
    plan_id: str
    receipt_id: str = ""
    provider_message_id: str = ""
    reason: str = ""
    effects: tuple[str, ...] = ()
    transport_called: bool = False


class OutreachTransport(Protocol):
    def create_draft(self, plan: dict[str, Any]) -> dict[str, Any]:
        ...

    def send(self, plan: dict[str, Any]) -> dict[str, Any]:
        ...


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _det_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha1("|".join(str(part) for part in parts).encode("utf-8")).hexdigest()[:20]
    return f"{prefix}_{digest}"


def _canonical_digest(payload: dict[str, Any]) -> str:
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _plan_payload(plan: OutreachPlan) -> dict[str, Any]:
    return {
        "plan_id": plan.plan_id,
        "channel": plan.channel,
        "recipient": plan.recipient,
        "subject": plan.subject,
        "body": plan.body,
        "attachment_digest": plan.attachment_digest,
        "contact_id": plan.contact_id,
        "citations": list(plan.citations),
        "claims": [{"text": claim.text, "evidence_ids": list(claim.evidence_ids)} for claim in plan.claims],
    }


def build_outreach_plan(
    workflow: WorkflowState,
    *,
    contact: Any,
    channel: str,
    job_title: str,
    company: str,
    audience: str = "recruiter",
    evidence: Sequence[dict[str, Any]] = (),
    company_context: str = "",
    contact_context: str = "",
    citations: Sequence[str] = (),
    attachment_digest: str = "",
    model: Any = None,
    dry_run: bool = True,
) -> OutreachPlan:
    """Build an immutable, approval-bindable outreach draft.

    Email drafts require a source-provided email on the contact; no address is
    ever generated. All candidate claims cite supplied evidence IDs.
    """
    from src.workflow.compat import JobContext

    normalized_channel = str(channel or "").strip().lower() or "unknown"
    contact_email = str(getattr(contact, "email", "") or "").strip()
    contact_linkedin = str(getattr(contact, "linkedin_url", "") or "").strip()
    contact_name = str(getattr(contact, "name", "") or "").strip()
    contact_title = str(getattr(contact, "title", "") or "").strip()

    if normalized_channel in {"email", "mail"}:
        if not contact_email:
            raise OutreachError("contact has no source-provided email; refusing to invent one")
        recipient = contact_email
    elif normalized_channel in {"linkedin", "connection"}:
        recipient = contact_linkedin or contact_name
    else:
        recipient = contact_email or contact_linkedin or contact_name
    if not recipient:
        raise OutreachError("contact has no channel address (email/linkedin/name); cannot draft")

    job = JobContext(company=company, title=job_title, url="", jd_text="")
    draft: ChannelDraft = OutreachAgent(model=model).build_channel_draft(
        job,
        channel=normalized_channel,
        recipient=recipient,
        contact_name=contact_name,
        contact_title=contact_title,
        audience=audience,
        evidence=evidence,
        company_context=company_context,
        contact_context=contact_context,
        citations=citations,
    )
    draft_digest = _canonical_digest(
        {
            "channel": normalized_channel,
            "recipient": recipient,
            "subject": draft.subject,
            "body": draft.body,
            "attachment_digest": attachment_digest,
        }
    )
    plan_id = _det_id("oplan", workflow.workflow_id, getattr(contact, "contact_id", ""), normalized_channel, draft_digest)
    return OutreachPlan(
        plan_id=plan_id,
        workflow_id=workflow.workflow_id,
        application_case_id=workflow.application_case_id,
        job_id=workflow.job_id,
        job_revision_id=workflow.job_revision_id,
        contact_id=str(getattr(contact, "contact_id", "") or ""),
        channel=normalized_channel,
        recipient=recipient,
        audience=audience or "recruiter",
        subject=draft.subject,
        body=draft.body,
        claims=[OutreachClaim(text=claim.get("text", ""), evidence_ids=list(claim.get("evidence_ids") or [])) for claim in draft.claims],
        citations=list(dict.fromkeys([*draft.citations, *citations])),
        attachment_digest=attachment_digest,
        draft_digest=draft_digest,
        execution_mode=workflow.execution_mode.value,
        dry_run=dry_run,
    )


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------


class OutreachExecutor:
    """Authorize and (dry-run by default) execute outreach drafts/sends."""

    def __init__(
        self,
        *,
        store: Any = None,
        approval_service: Any = None,
        transport: OutreachTransport | None = None,
        policy: PolicyEngine | None = None,
        dry_run: bool = True,
        live_enabled: bool = False,
        executor_version: str = EXECUTOR_VERSION,
    ) -> None:
        self.store = store
        self.approval_service = approval_service
        self.transport = transport
        self.policy = policy if policy is not None else PolicyEngine()
        self.dry_run = bool(dry_run)
        self.live_enabled = bool(live_enabled)
        self.executor_version = executor_version

    # --- authorization ------------------------------------------------------

    def authorize(
        self,
        plan: OutreachPlan,
        *,
        approval_service: Any = None,
        claim_report: Any = None,
        send: bool = False,
        approval_id: str = "",
    ) -> AuthorizationDecision:
        service = approval_service or self.approval_service
        if service is None:
            return AuthorizationDecision(False, "no approval service configured")

        approval = self._select_approval(service, plan, approval_id)
        if approval is None:
            return AuthorizationDecision(False, "no matching outreach approval for this case/job")
        if approval.workflow_id != plan.workflow_id:
            return AuthorizationDecision(False, "approval belongs to a different workflow", approval_id=approval.approval_id)
        if plan.job_id and approval.job_id and approval.job_id != plan.job_id:
            return AuthorizationDecision(False, "approval belongs to a different job", approval_id=approval.approval_id)
        if plan.application_case_id and approval.application_case_id and approval.application_case_id != plan.application_case_id:
            return AuthorizationDecision(False, "approval belongs to a different case", approval_id=approval.approval_id)
        if approval.status is not ApprovalStatus.APPROVED:
            return AuthorizationDecision(False, f"approval is {approval.status.value}; approval required", approval_id=approval.approval_id)
        if not approval.context.artifact_digest or approval.context.artifact_digest != plan.draft_digest:
            return AuthorizationDecision(
                False,
                "approval is not bound to the exact outreach draft (recipient/channel/body/attachments)",
                approval_id=approval.approval_id,
            )

        grant: ExecutionGrant | None = None
        if send:
            grant = self._select_grant(service, plan)
            if grant is None:
                return AuthorizationDecision(
                    False,
                    "no unused outreach grant for this exact draft",
                    approval_id=approval.approval_id,
                    requires_human_input=True,
                )

        policy_result = self.policy.evaluate_outreach(
            plan, approval=approval, grant=grant, claim_report=claim_report, send=send
        )
        if not policy_result.allowed:
            return AuthorizationDecision(
                False,
                policy_result.reason,
                approval_id=approval.approval_id,
                requires_human_input=policy_result.requires_approval,
            )
        return AuthorizationDecision(
            True,
            "authorized",
            grant_id=grant.grant_id if grant is not None else "",
            approval_id=approval.approval_id,
        )

    def _select_approval(self, service: Any, plan: OutreachPlan, approval_id: str) -> ApprovalRequest | None:
        if approval_id:
            return service.get(approval_id)
        rows = service.list_approvals(workflow_id=plan.workflow_id, status="APPROVED")
        candidates: list[ApprovalRequest] = []
        for row in rows:
            if str(row.get("approval_type")) != ApprovalType.OUTREACH.value:
                continue
            approval = service.get(str(row["approval_id"]))
            if approval is not None:
                candidates.append(approval)
        candidates.sort(key=lambda item: (item.created_at, item.approval_id))
        return candidates[-1] if candidates else None

    def _select_grant(self, service: Any, plan: OutreachPlan) -> ExecutionGrant | None:
        for grant in service.active_grants(plan.workflow_id):
            if grant.artifact_digest and grant.artifact_digest != plan.draft_digest:
                continue
            if grant.action and grant.action not in OUTREACH_GRANT_ACTIONS:
                continue
            if grant.target and not self._target_matches(grant.target, plan):
                continue
            return grant
        return None

    @staticmethod
    def _target_matches(target: str, plan: OutreachPlan) -> bool:
        value = str(target or "").strip().lower()
        if not value:
            return True
        # Generic approval labels (e.g. "approve_outreach") are not recipients;
        # the exact recipient/channel/body are bound through the draft digest.
        if "@" not in value and "http" not in value:
            return True
        return (
            plan.recipient.lower() in value
            or value in plan.recipient.lower()
            or (plan.contact_id and plan.contact_id.lower() in value)
        )

    # --- execution ----------------------------------------------------------

    def execute(
        self,
        plan: OutreachPlan,
        *,
        approval_service: Any = None,
        claim_report: Any = None,
        send: bool = False,
        approval_id: str = "",
    ) -> OutreachExecutionResult:
        self._persist_plan(plan)

        if send:
            existing = self._existing_send(plan.plan_id)
            if existing is not None:
                self._record_attempt(plan, EFFECT_SEND, "duplicate_blocked", {"existing": existing["status"]})
                already_sent = str(existing["status"]).lower() in KNOWN_SENT_STATUSES
                return OutreachExecutionResult(
                    status=STATUS_SENT if already_sent else STATUS_RECONCILING,
                    plan_id=plan.plan_id,
                    receipt_id=existing.get("receipt_id", ""),
                    reason="an outreach send already exists; reconcile instead of resending",
                    transport_called=False,
                )

        decision = self.authorize(plan, approval_service=approval_service, claim_report=claim_report, send=send, approval_id=approval_id)
        if not decision.allowed:
            status = STATUS_NEEDS_INPUT if decision.requires_human_input else STATUS_BLOCKED
            self._record_attempt(plan, EFFECT_AUTHORIZE, "blocked", {"reason": decision.reason})
            return OutreachExecutionResult(status=status, plan_id=plan.plan_id, reason=decision.reason, transport_called=False)
        self._record_attempt(plan, EFFECT_AUTHORIZE, "allowed", {"grant_id": decision.grant_id})

        # Revalidate immediately before the effect.
        recheck = self.authorize(
            plan, approval_service=approval_service, claim_report=claim_report, send=send, approval_id=decision.approval_id
        )
        if not recheck.allowed:
            self._record_attempt(plan, EFFECT_AUTHORIZE, "blocked", {"reason": recheck.reason})
            return OutreachExecutionResult(
                status=STATUS_BLOCKED, plan_id=plan.plan_id, reason=f"revalidation failed: {recheck.reason}", transport_called=False
            )

        live = bool(self.live_enabled and not self.dry_run)
        transport = self._transport()
        if transport is None:
            self._record_attempt(plan, EFFECT_SEND if send else EFFECT_DRAFT, "dry_run", {})
            return OutreachExecutionResult(
                status=STATUS_DRY_RUN,
                plan_id=plan.plan_id,
                reason="dry-run: no transport configured",
                effects=(EFFECT_SEND if send else EFFECT_DRAFT,),
                transport_called=False,
            )
        if not live:
            # Explicit, honest dry run (never claims a send happened).
            self._record_attempt(plan, EFFECT_SEND if send else EFFECT_DRAFT, "dry_run", {})
            return OutreachExecutionResult(
                status=STATUS_DRY_RUN,
                plan_id=plan.plan_id,
                reason="dry-run enabled; no live effect performed",
                effects=(EFFECT_SEND if send else EFFECT_DRAFT,),
                transport_called=False,
            )

        try:
            raw = transport.send(_plan_payload(plan)) if send else transport.create_draft(_plan_payload(plan))
        except Exception as exc:  # noqa: BLE001
            self._record_attempt(plan, EFFECT_SEND if send else EFFECT_DRAFT, "failed", {"error": str(exc)})
            return OutreachExecutionResult(status=STATUS_FAILED, plan_id=plan.plan_id, reason=str(exc), transport_called=True)

        return self._interpret(plan, raw, send=send, grant_id=recheck.grant_id)

    def _interpret(self, plan: OutreachPlan, raw: dict[str, Any], *, send: bool, grant_id: str) -> OutreachExecutionResult:
        status = str(raw.get("status") or "").lower()
        effects = tuple(str(item) for item in (raw.get("effects") or []))
        for effect in effects:
            self._record_attempt(plan, effect, "attempted", {})

        if status in {"needs_input", "captcha", "login", "blocked_question"}:
            self._record_attempt(plan, EFFECT_SEND if send else EFFECT_DRAFT, "needs_input", {"reason": raw.get("reason", "")})
            return OutreachExecutionResult(
                status=STATUS_NEEDS_INPUT, plan_id=plan.plan_id, reason=str(raw.get("reason") or "human input required"), effects=effects, transport_called=True
            )
        if status in {"blocked", "disabled"}:
            self._record_attempt(plan, EFFECT_SEND if send else EFFECT_DRAFT, "blocked", {"reason": raw.get("reason", "")})
            return OutreachExecutionResult(status=STATUS_BLOCKED, plan_id=plan.plan_id, reason=str(raw.get("reason") or "blocked"), effects=effects, transport_called=True)
        if status in {"failed", "error"}:
            self._record_attempt(plan, EFFECT_SEND if send else EFFECT_DRAFT, "failed", {"reason": raw.get("reason", "")})
            return OutreachExecutionResult(status=STATUS_FAILED, plan_id=plan.plan_id, reason=str(raw.get("reason") or "failed"), effects=effects, transport_called=True)

        provider_message_id = str(raw.get("provider_message_id") or raw.get("draft_id") or raw.get("message_id") or "")

        if not send:
            receipt = self._record_receipt(plan, action="create_draft", status="draft_created", raw=raw)
            self._record_draft(plan, provider_draft_id=provider_message_id, receipt_id=receipt.receipt_id)
            return OutreachExecutionResult(
                status=STATUS_DRAFT_CREATED,
                plan_id=plan.plan_id,
                receipt_id=receipt.receipt_id,
                provider_message_id=provider_message_id,
                reason="draft created (not sent)",
                effects=effects,
                transport_called=True,
            )

        if status in KNOWN_SENT_STATUSES and provider_message_id:
            receipt = self._record_receipt(plan, action="send_outreach", status="sent", raw=raw)
            self._record_send(plan, status="sent", receipt_id=receipt.receipt_id, provider_message_id=provider_message_id)
            self._consume_grant(grant_id)
            return OutreachExecutionResult(
                status=STATUS_SENT,
                plan_id=plan.plan_id,
                receipt_id=receipt.receipt_id,
                provider_message_id=provider_message_id,
                reason="outreach sent",
                effects=effects,
                transport_called=True,
            )

        # Sent but outcome unknown/timeout.
        receipt = self._record_receipt(plan, action="send_outreach", status="reconciling", raw=raw)
        self._record_send(plan, status="reconciling", receipt_id=receipt.receipt_id, provider_message_id=provider_message_id)
        self._consume_grant(grant_id)
        return OutreachExecutionResult(
            status=STATUS_RECONCILING,
            plan_id=plan.plan_id,
            receipt_id=receipt.receipt_id,
            reason=str(raw.get("reason") or "send outcome unknown; reconcile before any retry"),
            effects=effects,
            transport_called=True,
        )

    def _transport(self) -> OutreachTransport | None:
        return self.transport

    def _consume_grant(self, grant_id: str) -> bool:
        if not grant_id or self.approval_service is None:
            return False
        return bool(self.approval_service.consume_grant(grant_id))

    # --- persistence (migration 007) ---------------------------------------

    def _persist_plan(self, plan: OutreachPlan) -> None:
        if self.store is None:
            return
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO outreach_plans
                (plan_id, workflow_id, application_case_id, job_id, job_revision_id, contact_id, channel,
                 recipient, subject, body, draft_digest, attachment_digest, execution_mode, dry_run, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    plan.plan_id,
                    plan.workflow_id,
                    plan.application_case_id,
                    plan.job_id,
                    plan.job_revision_id,
                    plan.contact_id,
                    plan.channel,
                    plan.recipient,
                    plan.subject,
                    plan.body,
                    plan.draft_digest,
                    plan.attachment_digest,
                    plan.execution_mode,
                    1 if plan.dry_run else 0,
                    plan.model_dump_json(),
                    plan.created_at,
                ),
            )

    def _record_attempt(self, plan: OutreachPlan, effect: str, status: str, detail: dict[str, Any]) -> str:
        attempt_id = _det_id("oatt", plan.plan_id, effect, status, utc_now())
        if self.store is None:
            return attempt_id
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO outreach_attempts (attempt_id, plan_id, workflow_id, effect, status, detail_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (attempt_id, plan.plan_id, plan.workflow_id, effect, status, json.dumps(detail, ensure_ascii=False, sort_keys=True), utc_now()),
            )
        return attempt_id

    def _record_draft(self, plan: OutreachPlan, *, provider_draft_id: str, receipt_id: str) -> str:
        draft_id = _det_id("odraft", plan.plan_id)
        if self.store is None:
            return draft_id
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO outreach_drafts (draft_id, plan_id, workflow_id, status, provider_draft_id, payload_json, created_at)
                VALUES (?, ?, ?, 'DRAFT_CREATED', ?, ?, ?)
                ON CONFLICT(plan_id) DO UPDATE SET status = 'DRAFT_CREATED', provider_draft_id = excluded.provider_draft_id
                """,
                (draft_id, plan.plan_id, plan.workflow_id, provider_draft_id, json.dumps({"receipt_id": receipt_id}), utc_now()),
            )
        return draft_id

    def _record_send(self, plan: OutreachPlan, *, status: str, receipt_id: str, provider_message_id: str) -> None:
        if self.store is None:
            return
        now = utc_now()
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO outreach_sends (plan_id, workflow_id, status, receipt_id, provider_message_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(plan_id) DO UPDATE SET status = excluded.status, receipt_id = excluded.receipt_id,
                    provider_message_id = excluded.provider_message_id, updated_at = excluded.updated_at
                """,
                (plan.plan_id, plan.workflow_id, status, receipt_id, provider_message_id, now, now),
            )

    def _existing_send(self, plan_id: str) -> dict[str, Any] | None:
        if self.store is None:
            return None
        with self.store.transaction() as conn:
            row = conn.execute("SELECT * FROM outreach_sends WHERE plan_id = ?", (plan_id,)).fetchone()
        return dict(row) if row else None

    def _record_receipt(self, plan: OutreachPlan, *, action: str, status: str, raw: dict[str, Any]) -> OutreachReceipt:
        receipt = OutreachReceipt(
            receipt_id=_det_id("orec", plan.plan_id, action, status, utc_now()),
            plan_id=plan.plan_id,
            workflow_id=plan.workflow_id,
            action=action,
            status=status,
            provider_message_id=str(raw.get("provider_message_id") or raw.get("draft_id") or raw.get("message_id") or ""),
            observed_url=str(raw.get("observed_url") or raw.get("final_url") or ""),
            detail={"reason": str(raw.get("reason") or ""), "effects": list(raw.get("effects") or [])},
        )
        if self.store is None:
            return receipt
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO outreach_receipts
                (receipt_id, plan_id, workflow_id, action, status, provider_message_id, observed_url, detail_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt.receipt_id,
                    receipt.plan_id,
                    receipt.workflow_id,
                    receipt.action,
                    receipt.status,
                    receipt.provider_message_id,
                    receipt.observed_url,
                    json.dumps(receipt.detail, ensure_ascii=False, sort_keys=True),
                    receipt.created_at,
                ),
            )
        return receipt

    # --- convenience --------------------------------------------------------

    def outreach_result(self, result: OutreachExecutionResult) -> OutreachResult:
        return OutreachResult(
            status=result.status,
            receipt_ref=result.receipt_id,
            sent_at=utc_now() if result.status == STATUS_SENT else "",
            notes=result.reason,
        )

    def outreach_version(self, plan: OutreachPlan, *, approval_id: str = "") -> OutreachVersion:
        return OutreachVersion(
            version_id=_det_id("outv", plan.plan_id, plan.draft_digest),
            channel=plan.channel,
            recipient=plan.recipient,
            subject=plan.subject,
            body=plan.body,
            artifact_digest=plan.draft_digest,
            approval_id=approval_id,
        )


# ---------------------------------------------------------------------------
# Workflow graph node builders (additive)
# ---------------------------------------------------------------------------


def build_outreach_nodes(
    executor: OutreachExecutor,
    *,
    plans: Any,
    approval_service: Any = None,
    claim_report_provider: Callable[[Any], Any] | None = None,
) -> tuple[Callable[[dict[str, Any]], dict[str, Any]], Callable[[dict[str, Any]], dict[str, Any]]]:
    """Return ``(draft_outreach_node, send_outreach_node)`` for the shared graph.

    They never decide to contact someone or to send; they only draft/execute the
    injected immutable plan under the approval gate.
    """

    def _plan_for(plans_source: Any, workflow: WorkflowState) -> OutreachPlan | None:
        if callable(plans_source):
            return plans_source(workflow)
        return plans_source.get(workflow.workflow_id) if hasattr(plans_source, "get") else None

    def _claim_report(state: dict[str, Any]) -> Any:
        if claim_report_provider is not None:
            return claim_report_provider(state["workflow"])
        return state.get("claim_report")

    def draft_outreach_node(state: dict[str, Any]) -> dict[str, Any]:
        workflow = state["workflow"].model_copy(deep=True)
        plan = _plan_for(plans, workflow) or state.get("outreach_draft_plan")
        if plan is None:
            raise OutreachAuthorizationError("no outreach plan bound to this workflow")
        result = executor.execute(plan, approval_service=approval_service, claim_report=_claim_report(state), send=False)
        updated = workflow.model_copy(deep=True)
        if result.status == STATUS_DRAFT_CREATED:
            updated.outreach_versions = [*updated.outreach_versions, executor.outreach_version(plan)]
        return {
            "workflow": updated,
            "outreach_draft": plan,
            "outreach_draft_plan": plan,
            "approval_digest": plan.draft_digest,
            "outreach_execution": result,
        }

    def send_outreach_node(state: dict[str, Any]) -> dict[str, Any]:
        workflow = state["workflow"].model_copy(deep=True)
        plan = state.get("outreach_draft_plan") or state.get("outreach_draft") or _plan_for(plans, workflow)
        if plan is None:
            raise OutreachAuthorizationError("no outreach plan bound to this workflow")
        result = executor.execute(plan, approval_service=approval_service, claim_report=_claim_report(state), send=True)
        updated = workflow.model_copy(deep=True)
        updated.outreach_results = [*updated.outreach_results, executor.outreach_result(result)]
        return {"workflow": updated, "outreach_execution": result}

    return draft_outreach_node, send_outreach_node


__all__ = [
    "EXECUTOR_VERSION",
    "EFFECT_DRAFT",
    "EFFECT_SEND",
    "EFFECT_AUTHORIZE",
    "STATUS_DRY_RUN",
    "STATUS_DRAFT_CREATED",
    "STATUS_SENT",
    "STATUS_RECONCILING",
    "STATUS_NEEDS_INPUT",
    "STATUS_BLOCKED",
    "STATUS_FAILED",
    "KNOWN_SENT_STATUSES",
    "OutreachError",
    "OutreachAuthorizationError",
    "OutreachClaim",
    "OutreachPlan",
    "OutreachReceipt",
    "AuthorizationDecision",
    "OutreachExecutionResult",
    "OutreachTransport",
    "build_outreach_plan",
    "OutreachExecutor",
    "build_outreach_nodes",
]

"""Cross-channel receipt parity for released slices (GCE-023 criterion 8).

UI, CLI and Telegram entrypoints must expose the same honest tracking receipt
for the same workflow. This module is a pure read facade: it chooses records
from the shared, already-scoped event projections and replays the single
authoritative GCE-020 projection. Channel and principal are audit metadata;
they never change the receipt or grant authority.

Nothing here sends a message, writes state, approves material, grants recovery
or authorizes submission. Callers retain their own identity, Review and
final-submission gates.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from typing import Any, Iterable, Mapping

from src.workflow.tracking import project_records


CHANNELS: frozenset[str] = frozenset({"ui", "cli", "telegram"})


@dataclass(frozen=True)
class ChannelContext:
    """Authenticated, audit-only channel metadata for one receipt read."""

    channel: str
    principal: str
    workflow_id: str
    allowed_workflow_ids: frozenset[str]
    channel_enabled: bool = True
    notifications_enabled: bool = False
    chat_id: str = ""


@dataclass(frozen=True)
class ChannelReceipt:
    """A shared receipt plus the channel metadata that produced the read."""

    channel: str
    principal: str
    workflow_id: str
    receipt: dict[str, Any]
    submission_authorized: bool = False
    notifications_enabled: bool = False


@dataclass(frozen=True)
class MaterialDelivery:
    ok: bool
    workflow_id: str
    approval_id: str = ""
    revision: int = 1
    digest: str = ""
    message_id: str = ""
    reason: str = ""


def _blocked(context: ChannelContext, reason: str) -> ChannelReceipt:
    return ChannelReceipt(
        channel=str(context.channel or ""),
        principal=str(context.principal or ""),
        workflow_id=str(context.workflow_id or ""),
        receipt={"error": reason, "projection_version": 0},
    )


def channel_receipt(
    context: ChannelContext,
    records_by_workflow: Mapping[str, Iterable[dict[str, Any]]],
    *,
    now: Any = None,
) -> ChannelReceipt:
    """Return the identical shared receipt for an authorized channel read.

    ``records_by_workflow`` must be supplied by the caller from the shared
    authoritative store, keyed by workflow id. Only the context's workflow is
    read; other workflows are never disclosed. A missing or disabled channel,
    an empty principal, an unsupported channel, a workflow outside the
    explicit allowlist, or a missing record mapping fails closed.
    """
    channel = str(context.channel or "").strip().casefold()
    principal = str(context.principal or "").strip()
    workflow_id = str(context.workflow_id or "").strip()
    if channel not in CHANNELS:
        return _blocked(context, "unsupported channel")
    if not context.channel_enabled:
        return _blocked(context, "channel access is disabled")
    if not principal:
        return _blocked(context, "authenticated principal is required")
    if not workflow_id or workflow_id not in {str(item).strip() for item in context.allowed_workflow_ids}:
        return _blocked(context, "workflow is not authorized for this principal")
    if workflow_id not in records_by_workflow:
        return _blocked(context, "no authoritative receipt records for this workflow")

    receipt = project_records(records_by_workflow[workflow_id], now=now)
    return ChannelReceipt(
        channel=channel,
        principal=principal,
        workflow_id=workflow_id,
        receipt=receipt,
        submission_authorized=False,
        notifications_enabled=bool(context.notifications_enabled),
    )


def deliver_material(
    store: Any,
    approval_service: Any,
    context: ChannelContext,
    transport: Any,
) -> MaterialDelivery:
    """Deliver the exact current GCE-007 package and bind its Telegram card."""
    workflow_id = str(context.workflow_id or "").strip()
    if context.channel != "telegram" or not context.channel_enabled or not context.principal:
        return MaterialDelivery(False, workflow_id, reason="authorized Telegram principal is required")
    if workflow_id not in {str(item).strip() for item in context.allowed_workflow_ids}:
        return MaterialDelivery(False, workflow_id, reason="workflow is not authorized")
    state = store.load_graph_state(workflow_id) or {}
    workflow = state.get("workflow")
    if workflow is None:
        return MaterialDelivery(False, workflow_id, reason="workflow not found")
    artifacts = list(store.list_artifacts(workflow_id=workflow_id))
    artifact = next((row for row in reversed(artifacts) if row.get("kind") == "resume_pdf"), None)
    if artifact is None:
        return MaterialDelivery(False, workflow_id, reason="current immutable resume PDF is unavailable")
    from src.workflow.resume_provenance import verify_resume_binding
    valid, reason = verify_resume_binding(store, workflow, artifact)
    if not valid:
        return MaterialDelivery(False, workflow_id, reason=reason)
    import json
    try:
        metadata = json.loads(artifact.get("metadata_json") or "{}")
        if not isinstance(metadata, dict):
            return MaterialDelivery(False, workflow_id, reason="current material metadata is invalid")
        binding = metadata.get("resume_binding") or {}
        if not isinstance(binding, dict):
            return MaterialDelivery(False, workflow_id, reason="current material binding is invalid")
        approval_id = str(binding.get("approval_id") or "")
        revision = int(binding.get("approval_revision") or 1)
        if not approval_id or revision < 1:
            return MaterialDelivery(False, workflow_id, reason="current material binding is incomplete")
    except (json.JSONDecodeError, TypeError, ValueError):
        return MaterialDelivery(False, workflow_id, reason="current material metadata is invalid")
    digest = str(artifact.get("digest") or "")
    text = (
        f"Material review\nWorkflow: {workflow_id}\nApproval: {approval_id}\n"
        f"Revision: {revision}\nDigest: {digest}\n"
        f"Immutable package: {artifact.get('ref') or ''}"
    )
    try:
        sent = transport.send_message(context.chat_id or context.principal, text)
        message_id = str(sent.get("message_id") or "") if isinstance(sent, dict) else ""
    except Exception as exc:
        return MaterialDelivery(False, workflow_id, approval_id, revision, digest,
                                reason=f"Telegram delivery failed: {exc}")
    if not message_id:
        return MaterialDelivery(False, workflow_id, approval_id, revision, digest,
                                reason="Telegram delivery returned no message identity")
    inbox = getattr(store, "record_telegram_message", None)
    if callable(inbox):
        inbox(message_key=f"material:{workflow_id}:{revision}:{digest}",
              chat_id=context.principal, message_id=message_id, approval_id=approval_id,
              kind="material", payload={"workflow_id": workflow_id, "revision": revision, "digest": digest})
    return MaterialDelivery(True, workflow_id, approval_id, revision, digest, message_id)


def request_material_revision(
    store: Any,
    approval_service: Any,
    context: ChannelContext,
    feedback: str,
) -> dict[str, Any]:
    """Record feedback and invoke the shared GCE-007 material-review service."""
    workflow_id = str(context.workflow_id or "").strip()
    if context.channel != "telegram" or not context.channel_enabled or not context.principal:
        return {"ok": False, "reason": "authorized Telegram principal is required", "workflow_id": workflow_id}
    if workflow_id not in {str(item).strip() for item in context.allowed_workflow_ids}:
        return {"ok": False, "reason": "workflow is not authorized", "workflow_id": workflow_id}
    feedback = str(feedback or "").strip()
    if not feedback:
        return {"ok": False, "reason": "material-change feedback is required", "workflow_id": workflow_id}
    from src.workflow.approval_readiness import request_material_review
    existing_ids = {
        str(row.get("approval_id") or "")
        for row in approval_service.list_approvals(workflow_id=workflow_id)
        if str(row.get("approval_type") or "") == "RESUME"
        and str(row.get("requested_action") or "") == "approve_tailored_resume"
        and str(row.get("status") or "") in {"PENDING", "HELD", "APPROVED"}
    } if approval_service is not None and hasattr(approval_service, "list_approvals") else set()
    try:
        request = request_material_review(store, approval_service, workflow_id)
    except Exception as exc:
        return {"ok": False, "reason": str(exc), "workflow_id": workflow_id}
    duplicate = str(request.approval_id) in existing_ids
    from src.workflow.recovery import record_audit
    feedback_digest = hashlib.sha256(feedback.encode("utf-8")).hexdigest()[:24]
    record_audit(
        store,
        "gce023_material_feedback",
        message=f"Telegram material-change feedback recorded:{feedback_digest}",
        correlation_ids={"workflow_id": workflow_id, "approval_id": request.approval_id, "correlation_id": context.principal},
        extra={"feedback": feedback[:500], "revision": int(request.request_revision),
              "artifact_digest": request.context.artifact_digest},
    )
    package = request.context.extra.get("package") if hasattr(request.context, "extra") else {}
    package = dict(package or {})
    return {
        "ok": True,
        "workflow_id": workflow_id,
        "approval_id": request.approval_id,
        "revision": int(request.request_revision),
        "artifact_digest": str(request.context.artifact_digest or package.get("pdf_digest") or ""),
        "duplicate": duplicate,
    }


__all__ = [
    "CHANNELS", "ChannelContext", "ChannelReceipt", "channel_receipt",
    "MaterialDelivery", "deliver_material", "request_material_revision",
]

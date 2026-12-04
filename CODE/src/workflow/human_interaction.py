"""Human-interaction router for approvals (Phase 7).

Provenance: copied and refactored from
``layoff-pilot/src/layoff_pilot/human_interaction.py``.

The router decides *where* an approval request is surfaced. It is deliberately
dumb about business logic: it never resolves an approval, never executes a
workflow, and never sends Telegram.

Automatic Telegram notification is optional and independent of workflow origin.
When enabled the router records a durable, de-duplicated delivery intent; channel
access is checked separately by the delivery and callback adapter.

This module intentionally does not import the Telegram transport or ``httpx``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from typing import Any, Callable, Protocol

from src.workflow.domain import ApprovalRequest, ExecutionMode

CHANNEL_UI = "ui"
CHANNEL_TELEGRAM = "telegram"
CHANNEL_NONE = "none"

TelegramNotifier = Callable[[ApprovalRequest], Any]


def telegram_notifications_enabled() -> bool:
    """An automatic notification preference, not channel authorization."""
    return os.environ.get("GCE_TELEGRAM_NOTIFICATIONS_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}


class OutboxStore(Protocol):
    def enqueue_outbox(
        self,
        channel: str,
        payload: dict[str, Any],
        *,
        dedupe_key: str = "",
        workflow_id: str = "",
    ) -> str:
        ...


@dataclass(frozen=True)
class InteractionIntent:
    channel: str
    approval_id: str
    execution_mode: ExecutionMode
    telegram: bool = False
    outbox_id: str = ""
    payload: dict[str, Any] = field(default_factory=dict)


def ui_projection(approval: ApprovalRequest) -> dict[str, Any]:
    """A UI-facing, side-effect-free description of a pending approval."""
    return {
        "approval_id": approval.approval_id,
        "workflow_id": approval.workflow_id,
        "job_id": approval.job_id,
        "application_case_id": approval.application_case_id,
        "approval_type": approval.approval_type.value,
        "requested_action": approval.requested_action,
        "status": approval.status.value,
        "summary": approval.context.summary,
        "available_actions": [action.value for action in approval.available_actions],
        "artifact_digest": approval.context.artifact_digest,
        "artifact_refs": list(approval.context.artifact_refs),
        "policy_version": approval.context.policy_version,
        "request_revision": approval.request_revision,
    }


def telegram_projection(approval: ApprovalRequest) -> dict[str, Any]:
    """A compact Telegram callback payload builder's input (delivery is Phase 8)."""
    return {
        "approval_id": approval.approval_id,
        "workflow_id": approval.workflow_id,
        "requested_action": approval.requested_action,
        "actions": [action.value for action in approval.available_actions],
        "summary": approval.context.summary,
    }


class HumanInteractionRouter:
    """Project an approval and optionally enqueue a Telegram notification."""

    def __init__(
        self,
        store: OutboxStore | None = None,
        *,
        telegram_notifier: TelegramNotifier | None = None,
        telegram_enabled: bool = False,
        auto_deliver: bool = False,
    ) -> None:
        self.store = store
        self.telegram_notifier = telegram_notifier
        self.telegram_enabled = bool(telegram_enabled)
        # Phase 7 never delivers live messages by default; transport is Phase 8.
        self.auto_deliver = bool(auto_deliver)

    def route_approval(self, approval: ApprovalRequest) -> InteractionIntent:
        if not self.telegram_enabled and approval.execution_mode is ExecutionMode.UI:
            return InteractionIntent(
                channel=CHANNEL_UI,
                approval_id=approval.approval_id,
                execution_mode=approval.execution_mode,
                telegram=False,
                payload=ui_projection(approval),
            )

        payload = telegram_projection(approval)
        outbox_id = ""
        if self.telegram_enabled and self.store is not None:
            outbox_id = self.store.enqueue_outbox(
                CHANNEL_TELEGRAM,
                payload,
                dedupe_key=f"approval:{approval.approval_id}",
                workflow_id=approval.workflow_id,
            )
            if self.auto_deliver and self.telegram_notifier is not None:
                self.telegram_notifier(approval)
        return InteractionIntent(
            channel=CHANNEL_TELEGRAM if (self.telegram_enabled and self.store is not None) else CHANNEL_NONE,
            approval_id=approval.approval_id,
            execution_mode=approval.execution_mode,
            telegram=bool(self.telegram_enabled and self.store is not None),
            outbox_id=outbox_id,
            payload=payload,
        )


__all__ = [
    "CHANNEL_UI",
    "CHANNEL_TELEGRAM",
    "CHANNEL_NONE",
    "TelegramNotifier",
    "OutboxStore",
    "InteractionIntent",
    "ui_projection",
    "telegram_projection",
    "HumanInteractionRouter",
]

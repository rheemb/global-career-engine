"""Progress-event observation (Phase 8).

Turns correlated workflow events into compact Telegram outbox intents. This is
deliberately **separate from approval callbacks**: enabling progress observation
does not enable inbound callbacks, and vice versa.

Hard rules:
- notification preference, not execution mode, controls automatic intents;
- identical events are de-duplicated by a deterministic outbox key;
- the observer only *enqueues* an intent — it never sends. Delivery is performed
  by the bot's ``deliver_outbox`` (and only for a real transport).
"""

from __future__ import annotations

from typing import Any, Iterable, Protocol

from src.workflow.domain import ExecutionMode

TELEGRAM_CHANNEL = "telegram"

#: Event types worth surfacing as progress notifications.
OBSERVED_EVENTS: frozenset[str] = frozenset(
    {
        "job_created",
        "job_updated",
        "jd_extracted",
        "jd_analyzed",
        "resume_tailored",
        "resume_pdf_ready",
        "workflow_attention",
        "claims_validated",
        "alignment_ready",
        "application_submitted",
        "application_dry_run",
        "application_execution_failed",
        "outreach_sent",
        "workflow_completed",
        "workflow_failed",
    }
)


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


def _mode_value(mode: ExecutionMode | str | None) -> str:
    return mode.value if isinstance(mode, ExecutionMode) else str(mode or "")


class NotificationObserver:
    """Project notable workflow events into durable Telegram outbox intents."""

    def __init__(
        self,
        store: OutboxStore,
        *,
        channel: str = TELEGRAM_CHANNEL,
        enabled: bool | None = None,
        observed_events: Iterable[str] = OBSERVED_EVENTS,
    ) -> None:
        self.store = store
        self.channel = channel
        #: Progress observation is independent of inbound approval callbacks.
        if enabled is None:
            from src.workflow.human_interaction import telegram_notifications_enabled
            enabled = telegram_notifications_enabled()
        self.enabled = bool(enabled)
        self.observed_events = frozenset(str(name) for name in observed_events)

    def observe(
        self,
        *,
        event_type: str,
        workflow_id: str,
        execution_mode: ExecutionMode | str | None,
        summary: str = "",
        correlation_id: str = "",
    ) -> str | None:
        """Enqueue one progress intent, or return ``None`` when nothing is due.

        Returns ``None`` when observation is disabled or the event is not worth notifying.
        """
        if not self.enabled:
            return None
        if str(event_type) not in self.observed_events:
            return None
        key_part = str(correlation_id or summary or event_type)
        dedupe_key = f"observe:{workflow_id}:{event_type}:{key_part}"
        payload = {
            "approval_id": "",  # progress, not an approval
            "event_type": str(event_type),
            "workflow_id": str(workflow_id),
            "summary": str(summary),
            "correlation_id": str(correlation_id),
            "kind": "progress",
        }
        return self.store.enqueue_outbox(
            self.channel,
            payload,
            dedupe_key=dedupe_key,
            workflow_id=str(workflow_id),
        )

    def observe_events(self, events: Iterable[dict[str, Any]]) -> list[str]:
        """Observe a batch of event dicts; return the enqueued outbox ids."""
        enqueued: list[str] = []
        for event in events:
            outbox_id = self.observe(
                event_type=str(event.get("event_type") or ""),
                workflow_id=str(event.get("workflow_id") or ""),
                execution_mode=event.get("execution_mode"),
                summary=str(event.get("summary") or event.get("message") or ""),
                correlation_id=str(event.get("correlation_id") or event.get("event_id") or ""),
            )
            if outbox_id:
                enqueued.append(outbox_id)
        return enqueued


__all__ = ["TELEGRAM_CHANNEL", "OBSERVED_EVENTS", "NotificationObserver"]

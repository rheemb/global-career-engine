from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.paths import EVENT_LOG_PATH
from src.workflow.compat import AgentEvent, JobContext


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def event_from_dict(data: dict[str, Any]) -> AgentEvent:
    return AgentEvent(
        timestamp=str(data.get("timestamp", "")),
        event_type=str(data.get("event_type", "")),
        action=str(data.get("action", "")),
        status=str(data.get("status", "")),
        request_id=str(data.get("request_id", "")),
        company=str(data.get("company", "")),
        title=str(data.get("title", "")),
        message=str(data.get("message", "")),
    )


class EventStore:
    def __init__(self, path: str | Path = EVENT_LOG_PATH) -> None:
        self.path = Path(path)

    def append(self, event: AgentEvent) -> AgentEvent:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(asdict(event), sort_keys=True) + "\n")
        return event

    def record(
        self,
        event_type: str,
        action: str = "",
        status: str = "",
        request_id: str = "",
        job: JobContext | None = None,
        message: str = "",
    ) -> AgentEvent:
        event = AgentEvent(
            timestamp=_now(),
            event_type=event_type,
            action=action,
            status=status,
            request_id=request_id,
            company=job.company if job else "",
            title=job.title if job else "",
            message=message,
        )
        return self.append(event)

    def list(self, limit: int | None = None) -> list[AgentEvent]:
        if not self.path.exists():
            return []
        events = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                events.append(event_from_dict(json.loads(line)))
            except json.JSONDecodeError:
                continue
        if limit is not None:
            return events[-limit:]
        return events

    # --- Phase 15: correlated, structured diagnostics -----------------------

    def record_event(
        self,
        event_type: str,
        *,
        message: str = "",
        correlation: dict[str, Any] | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        """Append a structured event with optional correlation IDs.

        Correlation values are expected to already be redacted by the caller
        (see :func:`layoff_pilot.recovery.redact_payload`); this method stores
        them verbatim so recovery can join events to commands/approvals.
        """
        record: dict[str, Any] = {"timestamp": _now(), "event_type": event_type, "message": message}
        for key, value in fields.items():
            if value is not None:
                record[key] = value
        if correlation:
            record["correlation"] = {str(k): v for k, v in correlation.items() if v not in (None, "")}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        return record

    def list_dicts(self, limit: int | None = None, *, workflow_id: str = "") -> list[dict[str, Any]]:
        """Return raw event dicts (including correlation) for UI/recovery."""
        if not self.path.exists():
            return []
        records: list[dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            if workflow_id and str(record.get("workflow_id") or record.get("correlation", {}).get("workflow_id") or "") != workflow_id:
                continue
            records.append(record)
        if limit is not None:
            return records[-limit:]
        return records


def format_event(event: AgentEvent) -> str:
    subject = " | ".join(part for part in (event.company, event.title) if part)
    prefix = f"{event.event_type}: {event.action}".strip(": ")
    status = f"[{event.status}]" if event.status else ""
    message = event.message or subject or event.request_id
    return " ".join(part for part in (prefix, status, message) if part)

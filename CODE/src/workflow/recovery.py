"""Queue inspection, reconciliation, and idempotent recovery operations (Phase 15).

Recovery is read-mostly and audit-friendly:

- :func:`inspect` returns a redacted, correlated snapshot of queues: queued/
  leased/expired/failed commands (dead letter), held approvals, the
  reconciliation queue (application/outreach unknown outcomes), failed Telegram
  outbox delivery, recent node attempts, and per-source last-success state.
- :func:`requeue_command`, :func:`expire_leases`, :func:`reconcile_application`
  and :func:`reconcile_outreach` are **idempotent** and write a deterministic
  audit event to the durable ``events`` table (and optionally the JSONL event
  log). They never resubmit an application or resend a message.
- :func:`redact_text` / :func:`redact_payload` strip secrets and personal data
  (bot tokens, API keys, emails, phone numbers) before anything is surfaced.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from src.workflow.retry_policy import FailureClass, classify_failure, summarize_failures
from src.db.workflow_store import WorkflowStore, utc_now

# Statuses that are terminal for an application/outreach reconciliation.
TERMINAL_RECONCILIATION_STATUSES = frozenset({"confirmed", "failed", "skipped", "sent", "draft_created"})

_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b"), "[redacted-token]"),  # Telegram bot token
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]+"), "Bearer [redacted]"),
    (
        re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|secret|password|passwd|token|key|credential|bearer)\b\s*[:=]\s*[^\s,;]+"),
        r"\1=[redacted]",
    ),
    (re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"), "[redacted-email]"),
    (re.compile(r"\+?\d[\d\s().\-]{7,}\d"), "[redacted-phone]"),
    (re.compile(r"\b[A-Fa-f0-9]{32,}\b"), "[redacted-hex]"),
    (re.compile(r"\b[A-Za-z0-9+/]{40,}={0,2}\b"), "[redacted-blob]"),
)


def _det_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha1("|".join(str(part) for part in parts).encode("utf-8")).hexdigest()[:20]
    return f"{prefix}_{digest}"


def redact_text(value: Any) -> str:
    """Redact secrets and personal data from a string."""
    text = str(value if value is not None else "")
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def redact_payload(value: Any) -> Any:
    """Recursively redact strings inside dicts/lists."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {str(key): redact_payload(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_payload(item) for item in value]
    return value


# ---------------------------------------------------------------------------
# Correlation
# ---------------------------------------------------------------------------

CORRELATION_KEYS: tuple[str, ...] = (
    "workflow_id",
    "job_id",
    "application_case_id",
    "approval_id",
    "command_id",
    "plan_id",
    "node",
    "attempt_id",
    "correlation_id",
)


def correlation(**ids: Any) -> dict[str, str]:
    """Build a compact correlation dict from non-empty IDs."""
    return {key: str(ids[key]) for key in CORRELATION_KEYS if ids.get(key) not in (None, "")}


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------


def record_audit(
    store: WorkflowStore,
    event_type: str,
    *,
    message: str = "",
    correlation_ids: Mapping[str, Any] | None = None,
    event_store: Any = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Write an idempotent, redacted audit event to the durable events table."""
    correlation_ids = dict(correlation_ids or {})
    safe_message = redact_text(message)
    safe_correlation = redact_payload(correlation_ids)
    payload = {"message": safe_message, "correlation": safe_correlation}
    if extra:
        payload["extra"] = redact_payload(dict(extra))
    event_id = _det_id(
        "evt",
        event_type,
        "|".join(f"{key}={safe_correlation.get(key, '')}" for key in ("workflow_id", "command_id", "plan_id", "approval_id")),
        safe_message,
    )
    with store.transaction() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO events (event_id, event_type, workflow_id, job_id, identity, payload_json, occurred_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                event_type,
                str(safe_correlation.get("workflow_id", "")),
                str(safe_correlation.get("job_id", "")),
                str(safe_correlation.get("correlation_id", "")),
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                utc_now(),
            ),
        )
    if event_store is not None:
        try:
            event_store.record_event(event_type, message=safe_message, correlation=safe_correlation)
        except Exception:
            pass
    return {"event_id": event_id, "event_type": event_type, "message": safe_message, "correlation": safe_correlation}


# ---------------------------------------------------------------------------
# Inspection
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RecoverySnapshot:
    payload: dict[str, Any]

    @property
    def ok(self) -> bool:
        return True


def _rows(store: WorkflowStore, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    with store.transaction() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def inspect(
    store: WorkflowStore,
    *,
    approval_service: Any = None,
    event_store: Any = None,
    now: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Return a redacted, correlated recovery snapshot."""
    now_iso = now or utc_now()
    commands = store.list_commands()

    def _command_item(command: Any) -> dict[str, Any]:
        return correlation(
            workflow_id=command.workflow_id,
            command_id=command.command_id,
            correlation_id=command.dedupe_key,
        ) | {
            "command_type": command.command_type,
            "status": command.status,
            "attempts": command.attempts,
            "max_attempts": command.max_attempts,
            "available_at": command.available_at,
            "lease_expires_at": command.lease_expires_at,
            "error": redact_text(command.error),
            "created_at": command.created_at,
        }

    queued = [c for c in commands if c.status == "pending"]
    leased = [c for c in commands if c.status == "leased"]
    expired = [c for c in leased if c.lease_expires_at and c.lease_expires_at <= now_iso]
    failed = [c for c in commands if c.status == "failed"]

    dead_letter: list[dict[str, Any]] = []
    for command in failed:
        klass = classify_failure(status="failed", effect=command.command_type, message=command.error)
        dead_letter.append({**_command_item(command), "failure_class": klass.value})

    held_approvals: list[dict[str, Any]] = []
    pending_approval_count = 0
    if approval_service is not None:
        for row in approval_service.list_approvals():
            status_value = str(row.get("status"))
            if status_value == "PENDING":
                pending_approval_count += 1
            elif status_value == "HELD":
                held_approvals.append(
                    correlation(
                        workflow_id=row.get("workflow_id"),
                        job_id=row.get("job_id"),
                        application_case_id=row.get("application_case_id"),
                        approval_id=row.get("approval_id"),
                    )
                    | {
                        "approval_type": row.get("approval_type"),
                        "requested_action": row.get("requested_action"),
                        "execution_mode": row.get("execution_mode"),
                        "created_at": row.get("created_at"),
                    }
                )

    reconciliation: list[dict[str, Any]] = []
    for row in _rows(store, "SELECT * FROM application_submissions WHERE status = 'reconciling' LIMIT ?", (int(limit),)):
        reconciliation.append(
            correlation(workflow_id=row.get("workflow_id"), plan_id=row.get("plan_id"))
            | {"kind": "application", "status": row.get("status"), "receipt_id": row.get("receipt_id"), "updated_at": row.get("updated_at")}
        )
    for row in _rows(store, "SELECT * FROM outreach_sends WHERE status = 'reconciling' LIMIT ?", (int(limit),)):
        reconciliation.append(
            correlation(workflow_id=row.get("workflow_id"), plan_id=row.get("plan_id"))
            | {"kind": "outreach", "status": row.get("status"), "receipt_id": row.get("receipt_id"), "updated_at": row.get("updated_at")}
        )

    telegram_outbox = [
        {
            "outbox_id": row.get("outbox_id"),
            "channel": row.get("channel"),
            "workflow_id": row.get("workflow_id"),
            "status": row.get("status"),
            "attempts": row.get("attempts"),
            "delivery_error": redact_text(row.get("delivery_error")),
            "created_at": row.get("created_at"),
        }
        for row in store.list_outbox()
        if str(row.get("channel")) == "telegram" and (str(row.get("status")) in {"failed", "error"} or str(row.get("delivery_error") or ""))
    ]

    sources: list[dict[str, Any]] = []
    for row in _rows(store, "SELECT source, cursor, last_success_at, metadata_json, updated_at FROM source_cursors ORDER BY source"):
        try:
            meta = json.loads(row.get("metadata_json") or "{}")
        except (TypeError, ValueError):
            meta = {}
        watch = meta.get("watch") if isinstance(meta, dict) else {}
        sources.append(
            {
                "source": row.get("source"),
                "cursor": row.get("cursor"),
                "last_success_at": row.get("last_success_at"),
                "lease_owner": redact_text(meta.get("lease_owner", "")) if isinstance(meta, dict) else "",
                "lease_expires_at": meta.get("lease_expires_at", "") if isinstance(meta, dict) else "",
                "watch": redact_payload(watch if isinstance(watch, dict) else {}),
                "updated_at": row.get("updated_at"),
            }
        )

    recent_attempts = [
        correlation(workflow_id=row.get("workflow_id"), command_id=row.get("command_id"), node=row.get("stage"), attempt_id=row.get("attempt_id"))
        | {"attempt": row.get("attempt"), "status": row.get("status"), "finished_at": row.get("finished_at")}
        for row in _rows(store, "SELECT * FROM node_attempts ORDER BY started_at DESC LIMIT ?", (int(limit),))
    ]

    recent_events = [redact_payload(row) for row in store.list_events(limit=limit)]

    report = {
        "ok": True,
        "generated_at": now_iso,
        "counts": {
            "queued_commands": len(queued),
            "leased_commands": len(leased),
            "expired_leases": len(expired),
            "failed_commands": len(failed),
            "held_approvals": len(held_approvals),
            "pending_approvals": pending_approval_count,
            "reconciliation_items": len(reconciliation),
            "failed_telegram_delivery": len(telegram_outbox),
        },
        "queued_commands": [_command_item(c) for c in queued],
        "leased_commands": [_command_item(c) for c in leased],
        "expired_leases": [_command_item(c) for c in expired],
        "dead_letter": dead_letter,
        "held_approvals": held_approvals,
        "reconciliation_queue": reconciliation,
        "failed_telegram_outbox": telegram_outbox,
        "sources": sources,
        "recent_node_attempts": recent_attempts,
        "recent_events": recent_events,
        "failure_classes": summarize_failures(
            [{"status": "failed", "effect": c.command_type, "message": c.error} for c in commands]
        ),
        "notes": [
            "Unknown external outcomes (possibly submitted/sent) are reconciled, never auto-retried.",
            "Diagnostics are redacted: secrets, emails, and phone numbers are removed.",
            "One shared graph and one Telegram bot; UI recovery actions never send Telegram.",
        ],
    }
    return report


# ---------------------------------------------------------------------------
# Idempotent recovery operations
# ---------------------------------------------------------------------------


def expire_leases(store: WorkflowStore, *, actor: str = "", reason: str = "", event_store: Any = None, now: str | None = None) -> dict[str, Any]:
    """Release expired command leases (idempotent: re-running returns 0)."""
    count = store.expire_leases(now=now)
    record_audit(
        store,
        "recovery_expire_leases",
        message=f"expired {count} command lease(s) ({reason})".strip(),
        correlation_ids={"correlation_id": actor},
        event_store=event_store,
        extra={"expired": count},
    )
    return {"ok": True, "expired": count, "actor": actor, "reason": reason}


def requeue_command(
    store: WorkflowStore,
    command_id: str,
    *,
    actor: str = "",
    reason: str = "",
    available_at: str = "",
    event_store: Any = None,
) -> dict[str, Any]:
    """Requeue a single failed command (idempotent)."""
    command = store.get_command(command_id)
    if command is None:
        return {"ok": False, "changed": False, "reason": "command not found", "command_id": command_id}
    if command.status in {"pending", "leased", "done"}:
        return {"ok": True, "changed": False, "status": command.status, "command_id": command_id, "reason": "already active or complete"}
    requeued = store.requeue_command(command_id, available_at=available_at)
    record_audit(
        store,
        "recovery_requeue_command",
        message=f"requeued command {command_id} ({reason})".strip(),
        correlation_ids={"command_id": command_id, "workflow_id": command.workflow_id, "correlation_id": actor},
        event_store=event_store,
    )
    return {
        "ok": True,
        "changed": True,
        "command_id": command_id,
        "status": requeued.status if requeued else "pending",
        "actor": actor,
        "reason": reason,
    }


def _reconcile_row(
    store: WorkflowStore,
    *,
    table: str,
    workflow_id: str,
    plan_id: str,
    status: str,
    receipt_id: str,
    provider_column: str,
    provider_value: str,
) -> tuple[bool, str]:
    now = utc_now()
    with store.transaction() as conn:
        if plan_id:
            row = conn.execute(f"SELECT * FROM {table} WHERE plan_id = ?", (plan_id,)).fetchone()
        elif workflow_id:
            row = conn.execute(
                f"SELECT * FROM {table} WHERE workflow_id = ? AND status = 'reconciling' ORDER BY created_at DESC LIMIT 1",
                (workflow_id,),
            ).fetchone()
        else:
            row = None
        if row is None:
            return False, "no reconciliation item found"
        if str(row["status"]) in TERMINAL_RECONCILIATION_STATUSES:
            return False, f"already {row['status']}"
        columns = f"status = ?, receipt_id = ?, {provider_column} = ?, updated_at = ?"
        conn.execute(
            f"UPDATE {table} SET {columns} WHERE plan_id = ?",
            (status, receipt_id, provider_value, now, row["plan_id"]),
        )
        return True, "reconciled"


def reconcile_application(
    store: WorkflowStore,
    *,
    resolution: str,
    workflow_id: str = "",
    plan_id: str = "",
    actor: str = "",
    reason: str = "",
    receipt_id: str = "",
    event_store: Any = None,
) -> dict[str, Any]:
    """Reconcile an application's unknown outcome (idempotent; never resubmits)."""
    target = {"confirmed": "confirmed", "failed": "failed", "skipped": "skipped", "unknown": "reconciling"}.get(
        str(resolution).strip().lower(), "reconciling"
    )
    changed, message = _reconcile_row(
        store,
        table="application_submissions",
        workflow_id=workflow_id,
        plan_id=plan_id,
        status=target,
        receipt_id=receipt_id,
        provider_column="receipt_id",
        provider_value=receipt_id,
    )
    record_audit(
        store,
        "recovery_reconcile_application",
        message=f"application reconciliation -> {target} ({reason})".strip(),
        correlation_ids={"workflow_id": workflow_id, "plan_id": plan_id, "correlation_id": actor},
        event_store=event_store,
        extra={"resolution": resolution, "changed": changed, "detail": message},
    )
    return {"ok": True, "changed": changed, "kind": "application", "status": target, "message": message, "actor": actor, "reason": reason}


def reconcile_outreach(
    store: WorkflowStore,
    *,
    resolution: str,
    workflow_id: str = "",
    plan_id: str = "",
    actor: str = "",
    reason: str = "",
    receipt_id: str = "",
    event_store: Any = None,
) -> dict[str, Any]:
    """Reconcile an outreach send's unknown outcome (idempotent; never resends)."""
    target = {"sent": "sent", "confirmed": "sent", "failed": "failed", "skipped": "skipped", "unknown": "reconciling"}.get(
        str(resolution).strip().lower(), "reconciling"
    )
    changed, message = _reconcile_row(
        store,
        table="outreach_sends",
        workflow_id=workflow_id,
        plan_id=plan_id,
        status=target,
        receipt_id=receipt_id,
        provider_column="provider_message_id",
        provider_value="",
    )
    record_audit(
        store,
        "recovery_reconcile_outreach",
        message=f"outreach reconciliation -> {target} ({reason})".strip(),
        correlation_ids={"workflow_id": workflow_id, "plan_id": plan_id, "correlation_id": actor},
        event_store=event_store,
        extra={"resolution": resolution, "changed": changed, "detail": message},
    )
    return {"ok": True, "changed": changed, "kind": "outreach", "status": target, "message": message, "actor": actor, "reason": reason}


def summarize(report: Mapping[str, Any]) -> list[str]:
    counts = dict(report.get("counts") or {})
    return [
        f"recovery: queued={counts.get('queued_commands', 0)} leased={counts.get('leased_commands', 0)} "
        f"expired={counts.get('expired_leases', 0)} dead_letter={counts.get('failed_commands', 0)}",
        f"recovery: held_approvals={counts.get('held_approvals', 0)} reconciliation={counts.get('reconciliation_items', 0)} "
        f"failed_telegram={counts.get('failed_telegram_delivery', 0)}",
    ]


__all__ = [
    "RecoverySnapshot",
    "CORRELATION_KEYS",
    "TERMINAL_RECONCILIATION_STATUSES",
    "redact_text",
    "redact_payload",
    "correlation",
    "record_audit",
    "inspect",
    "expire_leases",
    "requeue_command",
    "reconcile_application",
    "reconcile_outreach",
    "summarize",
]

"""Durable Telegram inbox, cursor/lease, and poller (Phase 8).

Provenance: copied and refactored from
``layoff-pilot/src/layoff_pilot/telegram_ingest.py`` (the durable half only; the
legacy JSON-file ingestor is intentionally NOT carried over).

The source's legacy ``TelegramApprovalIngestor`` / ``ingest_payload`` (which read
a JSON approval store) are removed: the destination has no JSON approval
authority. Updates are persisted to the durable inbox BEFORE the polling offset
advances, callbacks resolve through
:class:`workflow.approval_service.ApprovalService`, and delivery references are
de-duplicated in ``telegram_messages``. No network happens unless a real
transport is constructed by the caller.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


def _ensure_src_on_path() -> None:
    """Make top-level packages (`notifications`, `workflow`, ...) importable.

    Mirrors the `src/ui/server.py` launcher: `python -m src.notifications.*`
    only puts the project root on `sys.path`, so the bare intra-package
    imports used by this adapter need `src/` explicitly added. Idempotent and
    a no-op under pytest (where `src` is already present).
    """
    src = str(Path(__file__).resolve().parents[1])
    if src not in sys.path:
        sys.path.insert(0, src)


_ensure_src_on_path()

from src.db.workflow_store import utc_now
from src.notifications.telegram_commands import HandlerOutcome

# ---------------------------------------------------------------------------
# Durable Telegram inbox, cursor/lease, and poller (Phase 8)
# ---------------------------------------------------------------------------


def _lease_expiry(now_iso: str, seconds: float) -> str:
    try:
        base = datetime.fromisoformat(str(now_iso))
    except (TypeError, ValueError):
        base = datetime.now(timezone.utc)
    if base.tzinfo is None:
        base = base.replace(tzinfo=timezone.utc)
    return (base + timedelta(seconds=float(seconds))).isoformat()


def _describe_update(update: dict[str, Any]) -> tuple[str, str, str]:
    callback = update.get("callback_query")
    if isinstance(callback, dict):
        message = callback.get("message") or {}
        chat_id = str((message.get("chat") or {}).get("id") or (callback.get("from") or {}).get("id") or "")
        user_id = str((callback.get("from") or {}).get("id") or "")
        return chat_id, user_id, "callback_query"
    message = update.get("message") or update.get("edited_message")
    if isinstance(message, dict):
        chat_id = str((message.get("chat") or {}).get("id") or "")
        user_id = str((message.get("from") or {}).get("id") or "")
        return chat_id, user_id, "message"
    return "", "", "unknown"


class TelegramInbox:
    """Durable persistence for Telegram updates, cursor/lease, and messages."""

    def __init__(self, store: Any) -> None:
        self.store = store

    # --- inbox --------------------------------------------------------------

    def record_update(self, update: dict[str, Any]) -> bool:
        """Persist the update BEFORE handling. Returns True only if it is new."""
        update_id = int(update["update_id"])
        chat_id, user_id, update_type = _describe_update(update)
        with self.store.transaction() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO telegram_inbox
                (update_id, chat_id, user_id, update_type, payload_json, status, error, received_at, processed_at)
                VALUES (?, ?, ?, ?, ?, 'received', '', ?, '')
                """,
                (
                    update_id,
                    chat_id,
                    user_id,
                    update_type,
                    json.dumps(update, ensure_ascii=False, sort_keys=True),
                    utc_now(),
                ),
            )
            return cursor.rowcount == 1

    def mark_update(self, update_id: int, status: str, error: str = "") -> None:
        with self.store.transaction() as conn:
            conn.execute(
                "UPDATE telegram_inbox SET status = ?, error = ?, processed_at = ? WHERE update_id = ?",
                (status, error, utc_now(), int(update_id)),
            )

    def get_update(self, update_id: int) -> dict[str, Any] | None:
        with self.store.transaction() as conn:
            row = conn.execute("SELECT * FROM telegram_inbox WHERE update_id = ?", (int(update_id),)).fetchone()
        return dict(row) if row else None

    def list_inbox(self) -> list[dict[str, Any]]:
        with self.store.transaction() as conn:
            rows = conn.execute("SELECT * FROM telegram_inbox ORDER BY update_id").fetchall()
        return [dict(row) for row in rows]

    # --- cursor / poller lease ---------------------------------------------

    def get_next_offset(self, bot_key: str = "default") -> int:
        with self.store.transaction() as conn:
            row = conn.execute("SELECT next_offset FROM telegram_cursors WHERE bot_key = ?", (bot_key,)).fetchone()
        return int(row["next_offset"]) if row else 0

    def set_next_offset(self, bot_key: str, offset: int) -> None:
        # Monotonic: a stale/slow poller must never move the cursor backwards.
        now = utc_now()
        target = int(offset)
        with self.store.transaction() as conn:
            row = conn.execute(
                "SELECT next_offset FROM telegram_cursors WHERE bot_key = ?", (bot_key,)
            ).fetchone()
            current = int(row["next_offset"]) if row else 0
            if target <= current and row is not None:
                return
            conn.execute(
                """
                INSERT INTO telegram_cursors (bot_key, next_offset, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(bot_key) DO UPDATE SET next_offset = excluded.next_offset, updated_at = excluded.updated_at
                """,
                (bot_key, target, now),
            )

    def acquire_poller(self, bot_key: str, owner: str, lease_seconds: float = 60.0, now: str | None = None) -> bool:
        now_iso = now or utc_now()
        expires = _lease_expiry(now_iso, lease_seconds)
        with self.store.transaction() as conn:
            row = conn.execute(
                "SELECT lease_owner, lease_expires_at FROM telegram_cursors WHERE bot_key = ?", (bot_key,)
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO telegram_cursors (bot_key, next_offset, lease_owner, lease_expires_at, updated_at) "
                    "VALUES (?, 0, ?, ?, ?)",
                    (bot_key, owner, expires, now_iso),
                )
                return True
            free = (
                (not row["lease_owner"])
                or (not row["lease_expires_at"])
                or (row["lease_expires_at"] <= now_iso)
            )
            if not free:
                return False
            cursor = conn.execute(
                """
                UPDATE telegram_cursors
                SET lease_owner = ?, lease_expires_at = ?, updated_at = ?
                WHERE bot_key = ?
                  AND (lease_owner = '' OR lease_expires_at = '' OR lease_expires_at <= ?)
                """,
                (owner, expires, now_iso, bot_key, now_iso),
            )
            return cursor.rowcount == 1

    def release_poller(self, bot_key: str, owner: str) -> None:
        with self.store.transaction() as conn:
            conn.execute(
                "UPDATE telegram_cursors SET lease_owner = '', lease_expires_at = '', updated_at = ? "
                "WHERE bot_key = ? AND lease_owner = ?",
                (utc_now(), bot_key, owner),
            )

    # --- preferences / pending URL -----------------------------------------

    def get_preference(self, chat_id: str, user_id: str) -> str:
        with self.store.transaction() as conn:
            row = conn.execute(
                "SELECT target_country FROM telegram_preferences WHERE chat_id = ? AND user_id = ?",
                (str(chat_id), str(user_id)),
            ).fetchone()
        return str(row["target_country"]) if row else ""

    def set_preference(self, chat_id: str, user_id: str, country: str) -> None:
        value = str(country or "").strip().upper()
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO telegram_preferences (chat_id, user_id, target_country, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                    target_country = excluded.target_country, updated_at = excluded.updated_at
                """,
                (str(chat_id), str(user_id), value, utc_now()),
            )

    def set_pending_url(self, chat_id: str, user_id: str, url: str, *, update_id: str = "") -> None:
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO telegram_pending_url (chat_id, user_id, url, update_id, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                    url = excluded.url, update_id = excluded.update_id, created_at = excluded.created_at
                """,
                (str(chat_id), str(user_id), str(url), str(update_id), utc_now()),
            )

    def get_pending_url(self, chat_id: str, user_id: str) -> dict[str, Any] | None:
        with self.store.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM telegram_pending_url WHERE chat_id = ? AND user_id = ?",
                (str(chat_id), str(user_id)),
            ).fetchone()
        return dict(row) if row is not None else None

    def pop_pending_url(self, chat_id: str, user_id: str) -> dict[str, Any] | None:
        with self.store.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM telegram_pending_url WHERE chat_id = ? AND user_id = ?",
                (str(chat_id), str(user_id)),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "DELETE FROM telegram_pending_url WHERE chat_id = ? AND user_id = ?",
                (str(chat_id), str(user_id)),
            )
        return dict(row)

    # --- message delivery references ---------------------------------------

    def record_message(
        self,
        *,
        message_key: str,
        chat_id: str,
        message_id: str,
        approval_id: str = "",
        action: str = "",
        status: str = "sent",
        question_id: str = "",
        kind: str = "approval",
        payload: dict[str, Any] | None = None,
    ) -> None:
        now = utc_now()
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO telegram_messages
                (message_key, chat_id, message_id, approval_id, action, status, attempts, last_error, sent_at, created_at, updated_at,
                 question_id, kind, payload_json)
                VALUES (?, ?, ?, ?, ?, ?, 1, '', ?, ?, ?, ?, ?, ?)
                ON CONFLICT(message_key) DO UPDATE SET
                    chat_id = excluded.chat_id, message_id = excluded.message_id, approval_id = excluded.approval_id,
                    action = excluded.action, status = excluded.status,
                    attempts = telegram_messages.attempts + 1, last_error = '', sent_at = excluded.sent_at,
                    updated_at = excluded.updated_at, question_id = excluded.question_id,
                    kind = excluded.kind, payload_json = excluded.payload_json
                """,
                (
                    message_key,
                    str(chat_id),
                    str(message_id),
                    str(approval_id),
                    str(action),
                    str(status),
                    now,
                    now,
                    now,
                    str(question_id),
                    str(kind),
                    json.dumps(payload or {}, ensure_ascii=False, sort_keys=True),
                ),
            )

    def set_message_status(self, message_key: str, status: str, action: str = "", error: str = "") -> None:
        with self.store.transaction() as conn:
            conn.execute(
                "UPDATE telegram_messages SET status = ?, action = COALESCE(NULLIF(?, ''), action), "
                "last_error = ?, updated_at = ? WHERE message_key = ?",
                (str(status), str(action), str(error), utc_now(), message_key),
            )

    def get_message(self, message_key: str) -> dict[str, Any] | None:
        with self.store.transaction() as conn:
            row = conn.execute("SELECT * FROM telegram_messages WHERE message_key = ?", (message_key,)).fetchone()
        return dict(row) if row else None

    def find_question_by_message(self, chat_id: str, message_id: str | int) -> str:
        """Resolve the pending question tied to a replied-to Telegram message."""
        with self.store.transaction() as conn:
            row = conn.execute(
                "SELECT question_id FROM telegram_messages WHERE chat_id = ? AND message_id = ? "
                "AND kind = 'question' AND question_id <> '' ORDER BY updated_at DESC LIMIT 1",
                (str(chat_id), str(message_id)),
            ).fetchone()
        return str(row["question_id"]) if row else ""

    def list_messages(self) -> list[dict[str, Any]]:
        with self.store.transaction() as conn:
            rows = conn.execute("SELECT * FROM telegram_messages ORDER BY created_at, message_key").fetchall()
        return [dict(row) for row in rows]

    def cursor_info(self, bot_key: str = "default") -> dict[str, Any]:
        with self.store.transaction() as conn:
            row = conn.execute(
                "SELECT next_offset, lease_owner, lease_expires_at, updated_at FROM telegram_cursors WHERE bot_key = ?",
                (bot_key,),
            ).fetchone()
        return dict(row) if row else {}


@dataclass(frozen=True)
class TelegramPollResult:
    received: int
    handled: int
    duplicates: int
    skipped: bool
    next_offset: int
    outcomes: tuple[HandlerOutcome, ...] = ()
    errors: tuple[str, ...] = ()


class TelegramPoller:
    """One leased poller: persist inbox -> handle -> advance offset."""

    def __init__(
        self,
        transport: Any,
        inbox: TelegramInbox,
        handler: Any,
        *,
        bot_key: str = "default",
        owner: str = "",
        lease_seconds: float = 60.0,
    ) -> None:
        self.transport = transport
        self.inbox = inbox
        self.handler = handler
        self.bot_key = bot_key
        self.owner = owner or f"poller-{utc_now()}"
        self.lease_seconds = float(lease_seconds)

    def poll_once(self, *, now: str | None = None, limit: int = 100) -> TelegramPollResult:
        if not self.inbox.acquire_poller(self.bot_key, self.owner, self.lease_seconds, now=now):
            return TelegramPollResult(0, 0, 0, True, self.inbox.get_next_offset(self.bot_key))
        outcomes: list[HandlerOutcome] = []
        errors: list[str] = []
        handled = 0
        duplicates = 0
        try:
            offset = self.inbox.get_next_offset(self.bot_key)
            updates = list(self.transport.get_updates(offset=offset or None))
            received = len(updates)
            for update in updates[: max(0, int(limit))]:
                update_id = int(update["update_id"])
                if not self.inbox.record_update(update):
                    existing = self.inbox.get_update(update_id)
                    if existing is not None and existing.get("status") == "received":
                        # Persisted but not handled before a crash: recover it.
                        # Effects are idempotent (duplicate resolutions and URL
                        # enqueues are no-ops), so this cannot double-execute.
                        pass
                    else:
                        # Already fully handled: a duplicate is a strict no-op.
                        duplicates += 1
                        self.inbox.set_next_offset(self.bot_key, max(offset, update_id + 1))
                        continue
                try:
                    outcome = self.handler.handle_update(update, update_id=str(update_id))
                except Exception as exc:  # noqa: BLE001 - record and move on
                    errors.append(str(exc))
                    self.inbox.mark_update(update_id, "error", str(exc))
                    self.inbox.set_next_offset(self.bot_key, max(offset, update_id + 1))
                    continue
                outcomes.append(outcome)
                handled += 1
                self.inbox.mark_update(update_id, outcome.status, outcome.detail)
                self.inbox.set_next_offset(self.bot_key, max(offset, update_id + 1))
            return TelegramPollResult(
                received=received,
                handled=handled,
                duplicates=duplicates,
                skipped=False,
                next_offset=self.inbox.get_next_offset(self.bot_key),
                outcomes=tuple(outcomes),
                errors=tuple(errors),
            )
        finally:
            self.inbox.release_poller(self.bot_key, self.owner)


def _allowed_user_ids_from_env() -> tuple[str, ...]:
    raw = os.environ.get("GCE_TELEGRAM_ALLOWED_USER_IDS", "")
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _telegram_access_enabled_from_env() -> bool:
    return os.environ.get("GCE_TELEGRAM_ACCESS_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}


def _allowed_workflows_from_env() -> tuple[str, ...]:
    return tuple(part.strip() for part in os.environ.get("GCE_TELEGRAM_ALLOWED_WORKFLOW_IDS", "").split(",") if part.strip())


def _job_lookup_from_store(store: Any) -> Any:
    def lookup(job_id: str) -> dict[str, Any] | None:
        if not job_id:
            return None
        for row in getattr(store, "list_jobs", lambda: [])():
            if str(row.get("job_id") or "") == str(job_id):
                try:
                    payload = json.loads(row.get("payload_json") or "{}")
                except (TypeError, ValueError):
                    payload = {}
                payload.setdefault("company", row.get("company") or "")
                payload.setdefault("title", row.get("title") or "")
                payload.setdefault("url", row.get("url") or "")
                payload.setdefault("id", job_id)
                return payload
        return None

    return lookup


def poll_durable_from_env(
    *,
    store: Any = None,
    approval_service: Any = None,
    worker: Any = None,
    bot_key: str = "default",
    application_executor: Any = None,
) -> dict[str, Any]:
    """Operational one-shot durable poll (callbacks + outbox). No workflow inline."""
    from src.paths import workflow_db_path
    from src.db.workflow_store import WorkflowStore
    from src.notifications.telegram_commands import HttpTelegramTransport, TelegramBot

    if not (_telegram_access_enabled_from_env() and os.environ.get("GCE_TELEGRAM_CHAT_ID", "").strip()
            and _allowed_user_ids_from_env() and _allowed_workflows_from_env()):
        return {"ok": False, "skipped": True, "errors": ["Telegram access or identity/workflow configuration is missing"]}
    if store is None:
        store = WorkflowStore(workflow_db_path())
    if approval_service is None:
        from src.workflow.approval_service import ApprovalService

        approval_service = ApprovalService(store)
    inbox = TelegramInbox(store)
    transport = HttpTelegramTransport.from_env()
    bot = TelegramBot(
        transport,
        store=store,
        approval_service=approval_service,
        worker=worker,
        inbox=inbox,
        allowed_chat_id=os.environ.get("GCE_TELEGRAM_CHAT_ID", "").strip(),
        allowed_user_ids=_allowed_user_ids_from_env(),
        access_enabled=_telegram_access_enabled_from_env(),
        allowed_workflow_ids=_allowed_workflows_from_env(),
        bot_key=bot_key,
        application_executor=application_executor,
        job_lookup=_job_lookup_from_store(store),
    )
    poller = TelegramPoller(transport, inbox, bot, bot_key=bot_key)
    result = poller.poll_once()
    delivered = bot.deliver_outbox()
    return {
        "ok": not result.errors,
        "received": result.received,
        "handled": result.handled,
        "duplicates": result.duplicates,
        "skipped": result.skipped,
        "next_offset": result.next_offset,
        "outcomes": [outcome.status for outcome in result.outcomes],
        "delivered": delivered,
        "errors": list(result.errors),
    }


def _build_runtime_bot(store: Any) -> "Any":
    """Build the real Telegram bot + a worker that can enqueue durable commands."""
    from src.paths import workflow_db_path  # noqa: F401 - documents the default DB
    from src.notifications.telegram_commands import HttpTelegramTransport, TelegramBot
    from src.workflow.approval_service import ApprovalService
    from src.workflow.bootstrap import service_for_store
    from src.workflow.worker import WorkflowWorker, _application_preparation_from_env

    approval_service = ApprovalService(store)
    worker = WorkflowWorker(
        store,
        service_for_store(store),
        application_preparation=_application_preparation_from_env(store),
    )
    transport = HttpTelegramTransport.from_env()
    bot = TelegramBot(
        transport,
        store=store,
        approval_service=approval_service,
        worker=worker,
        inbox=TelegramInbox(store),
        allowed_chat_id=os.environ.get("GCE_TELEGRAM_CHAT_ID", "").strip(),
        allowed_user_ids=_allowed_user_ids_from_env(),
        access_enabled=_telegram_access_enabled_from_env(),
        allowed_workflow_ids=_allowed_workflows_from_env(),
        job_lookup=_job_lookup_from_store(store),
    )
    return transport, bot


def _reconcile_pending_approval_outbox(store: Any, approval_service: Any = None) -> int:
    """Ensure autonomous pending approvals have a durable Telegram intent."""
    from src.workflow.approval_service import ApprovalService
    from src.workflow.human_interaction import HumanInteractionRouter, telegram_notifications_enabled

    if not telegram_notifications_enabled():
        return 0
    service = approval_service or ApprovalService(store)
    router = HumanInteractionRouter(store, telegram_enabled=True)
    routed = 0
    for row in service.list_approvals(status="PENDING"):
        request = service.get(str(row.get("approval_id") or ""))
        if request is None:
            continue
        intent = router.route_approval(request)
        routed += bool(intent.outbox_id)
    return routed


def main() -> int:
    """Long-running Telegram poller + outbox delivery process.

    Run alongside the workflow worker:

        python -m src.notifications.telegram_ingest
        python -m src.workflow.worker

    This process only polls, resolves approvals/questions through shared
    services, and delivers outbox intents. It never executes the workflow graph.
    """
    import logging
    import time

    from src.db.workflow_store import WorkflowStore
    from src.paths import load_project_env, workflow_db_path

    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
    logger = logging.getLogger("notifications.telegram_ingest")
    from src.paths import log_state_db_startup

    load_project_env()
    if not (_telegram_access_enabled_from_env() and os.environ.get("GCE_TELEGRAM_CHAT_ID", "").strip()
            and _allowed_user_ids_from_env() and _allowed_workflows_from_env()):
        logger.error("Telegram access or identity/workflow configuration is missing; poller not started")
        return 1
    log_state_db_startup(logger.info, "Telegram")
    store = WorkflowStore(workflow_db_path())
    transport, bot = _build_runtime_bot(store)
    routed = _reconcile_pending_approval_outbox(store, bot.approval_service)
    if routed:
        logger.info("Reconciled %d pending autonomous approval notification(s).", routed)
    inbox = TelegramInbox(store)
    poller = TelegramPoller(transport, inbox, bot)
    logger.info("Telegram poller started.")
    try:
        while True:
            try:
                poller.poll_once()
                bot.deliver_outbox()
            except Exception:  # noqa: BLE001 - keep the poller alive across transient failures
                logger.exception("Telegram poll iteration failed")
            time.sleep(2)
    except KeyboardInterrupt:
        logger.info("Telegram poller stopped.")
        return 0


__all__ = [
    "TelegramInbox",
    "TelegramPollResult",
    "TelegramPoller",
    "poll_durable_from_env",
    "_reconcile_pending_approval_outbox",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())

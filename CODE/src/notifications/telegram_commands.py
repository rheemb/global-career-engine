"""One Telegram bot adapter: durable inline callbacks and ``/url`` intake (Phase 8/5).

This is the single Telegram adapter for the application. It is a **control-plane
adapter**: it never runs the model, the browser, or the workflow inline, and it
contains no business logic of its own. Handlers translate user interaction into
calls against shared backend services:

- approvals resolve through :class:`~workflow.approval_service.ApprovalService`
  (which durably enqueues the resume command), never inline execution;
- Needs-Input answers resolve through the shared ``ApplicationQuestionService``
  (the same service the Web UI uses);
- the final ``APPLICATION_SUBMIT`` approval is bound to the exact
  ``ApplicationPlan`` digest and executes only through the shared authorized
  ``ApplicationExecutor`` path (dry-run by default).

It sends approval/question/final-review/progress messages with compact inline
``callback_data`` (``<action-code>:<approval_id>`` or ``q:<question_id>:<index>``,
<= 64 bytes), persists message references for reply correlation, and delivers
pending Telegram outbox intents with durable retries.

Import direction: this module may import ``approval``/``approval_service`` and the
framework-agnostic ``application_control`` services, but ``telegram_ingest``
imports this module (never the reverse) to avoid a cycle. No live network calls
happen unless a real :class:`HttpTelegramTransport` is constructed.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, Sequence

import httpx


def _ensure_src_on_path() -> None:
    """Make top-level packages (`notifications`, `workflow`, ...) importable.

    Same bootstrap as `telegram_ingest`/`src/ui/server.py`: direct execution
    via `python -m src.notifications.*` only puts the project root on
    `sys.path`. Idempotent; a no-op under pytest.
    """
    src = str(Path(__file__).resolve().parents[1])
    if src not in sys.path:
        sys.path.insert(0, src)


_ensure_src_on_path()

from src.db.workflow_store import utc_now
from src.etl.jd_extraction import is_safe_public_url
from src.notifications import telegram_cards, telegram_transport as approval_mod
from src.workflow import application_control
from src.workflow import daily_use
from src.workflow.approval_service import (
    OUTCOME_CONFLICT,
    OUTCOME_DUPLICATE,
    OUTCOME_HELD,
    OUTCOME_LEGACY,
    OUTCOME_NOT_FOUND,
    OUTCOME_RESOLVED,
    OUTCOME_STALE,
)
from src.workflow.domain import ApprovalRequest, ApprovalStatus, ApprovalType, ExecutionMode

logger = logging.getLogger("notifications.telegram_commands")

TELEGRAM_CHANNEL = "telegram"

#: W10 (release debt): an outbox intent that failed delivery this many times is
#: dead-lettered (status ``failed``) instead of retrying forever.
MAX_OUTBOX_ATTEMPTS = 8

HELP_TEXT = (
    "Global Career Engine commands:\n"
    "/url <job_url> - start an AUTONOMOUS workflow for a public job URL\n"
    "/country us|eu - choose the resume template region\n"
    "/destination <country> - set this job's destination (required for EU)\n"
    "/status - agent and workflow status\n"
    "/pending - actionable approvals and questions\n"
    "/review <approval_id> - review an approval and its available actions\n"
    "/material <workflow_id> - deliver the exact immutable material version\n"
    "/change <workflow_id> <feedback> - record material-change feedback and create/reuse a revision\n"
    "/pause-workflow <workflow_id> - pause one workflow and its live session\n"
    "/resume-workflow <workflow_id> - request guarded resume of one workflow/session\n"
    "/takeover <workflow_id> - request human takeover of the exact live session\n"
    "/pause - pause new autonomous work\n"
    "/resume - resume autonomous work\n"
    "/failures - workflows needing attention\n"
    "/apply <workflow_id> - Go Apply: start the application session (headed browser on your machine)\n"
    "Approvals and questions arrive with buttons."
)


class TelegramApiError(RuntimeError):
    """Raised when the Telegram Bot API returns an error."""


class TelegramTransport(Protocol):
    def get_updates(self, offset: int | None = None, timeout: int = 0) -> list[dict[str, Any]]:
        ...

    def send_message(self, chat_id: str, text: str, reply_markup: dict[str, Any] | None = None) -> dict[str, Any]:
        ...

    def answer_callback_query(self, callback_query_id: str, text: str = "") -> dict[str, Any]:
        ...

    def edit_message_text(
        self,
        chat_id: str,
        message_id: str | int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ...


class HttpTelegramTransport:
    """The single real Telegram Bot API transport (httpx)."""

    def __init__(
        self,
        bot_token: str,
        *,
        base_url: str = "https://api.telegram.org",
        timeout: float = 15.0,
    ) -> None:
        token = str(bot_token or "").strip()
        if not token or ":" not in token:
            raise RuntimeError(
                "TELEGRAM_BOT_TOKEN is required and must look like '123456789:AAH...' "
                "(bot id + colon + auth string). The numeric id alone is not valid."
            )
        self.bot_token = token
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    @classmethod
    def from_env(cls) -> "HttpTelegramTransport":
        return cls(os.environ.get("GCE_TELEGRAM_BOT_TOKEN", ""))

    def _url(self, method: str) -> str:
        return f"{self.base_url}/bot{self.bot_token}/{method}"

    def _call(self, method: str, *, params: dict[str, Any] | None = None, payload: dict[str, Any] | None = None) -> Any:
        try:
            if payload is not None:
                response = httpx.post(self._url(method), json=payload, timeout=self.timeout)
            else:
                response = httpx.get(self._url(method), params=params or {}, timeout=self.timeout)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise TelegramApiError(f"{method} failed: {exc}") from exc
        data = response.json()
        if not isinstance(data, dict) or not data.get("ok"):
            raise TelegramApiError(f"{method} returned not-ok: {data.get('description') if isinstance(data, dict) else data}")
        return data.get("result")

    def get_updates(self, offset: int | None = None, timeout: int = 0) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"timeout": int(timeout)}
        if offset:
            params["offset"] = int(offset)
        return list(self._call("getUpdates", params=params) or [])

    def send_message(self, chat_id: str, text: str, reply_markup: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return dict(self._call("sendMessage", payload=payload) or {})

    def answer_callback_query(self, callback_query_id: str, text: str = "") -> dict[str, Any]:
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        return dict(self._call("answerCallbackQuery", payload=payload) or {})

    def edit_message_text(
        self,
        chat_id: str,
        message_id: str | int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return dict(self._call("editMessageText", payload=payload) or {})


@dataclass(frozen=True)
class TelegramCommand:
    name: str
    arg: str = ""


def parse_telegram_command(text: str) -> TelegramCommand | None:
    """Parse ``/name arg`` (with optional ``@BotName`` mention). Returns None if not a command."""
    stripped = str(text or "").strip()
    if not stripped.startswith("/"):
        return None
    head, _, rest = stripped.partition(" ")
    name = head[1:].split("@", 1)[0].strip().lower()
    if not name:
        return None
    return TelegramCommand(name=name, arg=rest.strip())


@dataclass(frozen=True)
class HandlerOutcome:
    status: str
    detail: str = ""
    action: str = ""
    approval_id: str = ""
    workflow_id: str = ""
    command_id: str = ""
    telegram_calls: int = 0
    question_id: str = ""
    execution_status: str = ""


def build_approval_text(approval: ApprovalRequest) -> str:
    lines = [
        f"Approval needed: {approval.requested_action}",
        f"Approval: {approval.approval_id}",
        f"Workflow: {approval.workflow_id}",
    ]
    if approval.context.summary:
        lines.append(approval.context.summary)
    if approval.context.artifact_digest:
        lines.append(f"Artifact: {approval.context.artifact_digest}")
    lines.append("Choose an action below.")
    return "\n".join(lines)


class TelegramBot:
    """The one Telegram bot: outbound cards, inbound callbacks/replies, commands."""

    def __init__(
        self,
        transport: TelegramTransport,
        *,
        store: Any = None,
        approval_service: Any = None,
        worker: Any = None,
        inbox: Any = None,
        allowed_chat_id: str = "",
        allowed_user_ids: Sequence[str] = (),
        access_enabled: bool = True,
        allowed_workflow_ids: Sequence[str] = (),
        bot_key: str = "default",
        application_executor: Any = None,
        job_lookup: Any = None,
    ) -> None:
        self.transport = transport
        self.store = store
        self.approval_service = approval_service
        self.worker = worker
        self.inbox = inbox
        self.allowed_chat_id = str(allowed_chat_id or "").strip()
        self.allowed_user_ids = {str(uid).strip() for uid in (allowed_user_ids or ()) if uid is not None and str(uid).strip()}
        self.access_enabled = bool(access_enabled)
        self.allowed_workflow_ids = {str(wid).strip() for wid in allowed_workflow_ids if str(wid).strip()}
        self.bot_key = bot_key
        #: Optional authorized executor; ``None`` means the shared control layer
        #: builds a dry-run (never live) executor.
        self.application_executor = application_executor
        self.job_lookup = job_lookup

    # --- authorization ------------------------------------------------------

    def _access_configured(self) -> bool:
        return (self.access_enabled and bool(self.allowed_chat_id) and bool(self.allowed_user_ids)
                and bool(self.allowed_workflow_ids))

    def _authorized(self, chat_id: str, user_id: str) -> bool:
        return (
            self._access_configured()
            and bool(chat_id)
            and bool(user_id)
            and str(chat_id) == self.allowed_chat_id
            and str(user_id) in self.allowed_user_ids
        )

    def _workflow_allowed(self, workflow_id: str, *, allow_pending_start: bool = False) -> bool:
        workflow_id = str(workflow_id or "").strip()
        if not (self._access_configured() and workflow_id and self.store
                and ("*" in self.allowed_workflow_ids or workflow_id in self.allowed_workflow_ids)):
            return False
        if self.store.get_run(workflow_id) is not None:
            return True
        return bool(allow_pending_start and any(
            command.workflow_id == workflow_id and command.command_type == "START_URL_WORKFLOW"
            for command in self.store.list_commands(status="pending")
        ))

    # --- data helpers -------------------------------------------------------

    def _job_meta(self, workflow: Any) -> dict[str, Any]:
        meta: dict[str, Any] = {}
        job_id = getattr(workflow, "job_id", "") if workflow is not None else ""
        if self.job_lookup is not None and job_id:
            try:
                meta = dict(self.job_lookup(job_id) or {})
            except Exception:  # noqa: BLE001
                meta = {}
        if workflow is not None and getattr(workflow, "jd", None) is not None:
            meta.setdefault("company", workflow.jd.content.company)
            meta.setdefault("title", workflow.jd.content.title)
            meta.setdefault("url", workflow.jd.source.original_url)
            meta.setdefault("location", workflow.jd.content.location)
        return meta

    def _workflow(self, workflow_id: str) -> Any:
        if not self.store or not workflow_id:
            return None
        return (self.store.load_graph_state(workflow_id) or {}).get("workflow")

    def _question_payload(self, question_id: str) -> dict[str, Any] | None:
        from src.workflow.application_questions import ApplicationQuestionService

        row = ApplicationQuestionService(self.store).get_question(question_id) if self.store else None
        if row is None:
            return None
        workflow = self._workflow(str(row.get("workflow_id") or ""))
        meta = self._job_meta(workflow)
        try:
            options = json.loads(row.get("options_json") or "[]")
        except (TypeError, ValueError):
            options = []
        from src.workflow.answer_learning import question_reuse_policy
        return {
            "question_id": row.get("question_id", ""),
            "workflow_id": row.get("workflow_id", ""),
            "plan_id": row.get("plan_id", ""),
            "question": row.get("question", ""),
            "canonical_key": row.get("canonical_key", ""),
            "options": list(options or []),
            "required": bool(row.get("required")),
            "control": row.get("control", ""),
            "status": row.get("status", ""),
            "reason": str(row.get("resolution_status") or row.get("kind") or ""),
            "company": meta.get("company", ""),
            "role": meta.get("title", ""),
            'save_policy': question_reuse_policy(self.store,row),
        }

    @staticmethod
    def _offer_question_reuse(question: dict[str, Any]) -> bool:
        policy=question.get('save_policy') or {}
        return bool(question.get('canonical_key') and policy.get('allow_save',True)
                    and policy.get('remembered_mode') not in {'allow','never'})

    def _approval_text(self, approval: ApprovalRequest) -> str:
        if approval.approval_type is ApprovalType.APPLICATION_SUBMIT and self.store is not None:
            review = application_control.final_review(
                self.store, self.approval_service, approval.workflow_id, job_lookup=self.job_lookup
            )
            if review is not None:
                return telegram_cards.format_final_review(review)
        if approval.approval_type is ApprovalType.RESUME and self.store is not None:
            summary = application_control.workflow_review(
                self.store, self.approval_service, approval.workflow_id, job_lookup=self.job_lookup
            )
            if summary.get("ok"):
                return telegram_cards.format_resume_approval(summary)
        return build_approval_text(approval)

    # --- outbound -----------------------------------------------------------

    def send_approval(self, approval: ApprovalRequest, chat_id: str = "", *, principal_id: str = "") -> dict[str, Any]:
        """Send one approval with inline buttons; persists the message reference."""
        if not self._access_configured():
            raise TelegramApiError("Telegram access and owner/chat identity must be configured")
        if not self._workflow_allowed(approval.workflow_id) or self.inbox is None or self.approval_service is None:
            raise TelegramApiError("workflow access and durable approval delivery are required")
        stored = self.approval_service.get(approval.approval_id)
        if stored is None or stored != approval or stored.status not in {ApprovalStatus.PENDING, ApprovalStatus.HELD}:
            raise TelegramApiError("approval is unavailable or no longer current")
        target = str(chat_id or self.allowed_chat_id or "")
        if target != self.allowed_chat_id or (principal_id and not self._authorized(target, principal_id)):
            raise TelegramApiError("approval delivery identity is not authorized")
        keyboard = approval_mod.approval_inline_keyboard(
            approval.approval_id, [action.value.lower() for action in approval.available_actions]
        )
        text = (f"{self._approval_text(approval)}\n\nApproval: {approval.approval_id}"
                f"\nWorkflow: {approval.workflow_id}\nRevision: {approval.request_revision}"
                f"\nArtifact digest: {approval.context.artifact_digest or '(none)'}")
        result = self.transport.send_message(target, text, keyboard)
        message_id = str((result or {}).get("message_id") or "")
        if not message_id:
            raise TelegramApiError("Telegram did not return a message identity")
        if self.inbox is not None:
            kind = "final_review" if approval.approval_type is ApprovalType.APPLICATION_SUBMIT else "approval"
            self.inbox.record_message(
                message_key=f"approval:{approval.approval_id}",
                chat_id=target,
                message_id=message_id,
                approval_id=approval.approval_id,
                status="sent",
                kind=kind,
                payload={"workflow_id": approval.workflow_id, "request_revision": approval.request_revision,
                         "artifact_digest": approval.context.artifact_digest,
                         "actions": [action.value for action in approval.available_actions],
                         "principals": [principal_id] if principal_id else sorted(self.allowed_user_ids)},
            )
        return result

    def deliver_outbox(self, limit: int = 50) -> list[dict[str, Any]]:
        """Deliver pending Telegram outbox intents, with durable retries.

        Access and automatic-notification preference are checked separately.
        Unknown approvals are skipped; inaccessible workflows remain pending.
        Kinds: approval / question / final_review / progress / digest (W22).
        """
        results: list[dict[str, Any]] = []
        from src.workflow.human_interaction import telegram_notifications_enabled
        if self.store is None or not self._access_configured() or not telegram_notifications_enabled():
            return results
        pending = [row for row in self.store.list_outbox(status="pending") if row["channel"] == TELEGRAM_CHANNEL]
        for row in pending[: max(0, int(limit))]:
            payload = json.loads(row["payload_json"] or "{}")
            kind = str(payload.get("kind") or "approval")
            workflow_id = str(row.get("workflow_id") or payload.get("workflow_id") or "")
            if kind == "digest":
                if "*" not in self.allowed_workflow_ids:
                    continue
            elif not self._workflow_allowed(workflow_id) or (
                payload.get("workflow_id") and str(payload["workflow_id"]) != workflow_id
            ):
                continue
            # W10 (release debt): a poison intent must not hot-retry forever.
            # After the cap it is dead-lettered — marked ``failed`` with the
            # last error kept on the row — so the operator sees it in health,
            # the queue stays clean, and the workflow itself is untouched.
            if int(row.get("attempts") or 0) >= MAX_OUTBOX_ATTEMPTS:
                self._set_outbox(row["outbox_id"], "failed", "dead-lettered: " + str(row.get("delivery_error") or "max attempts exceeded"))
                results.append({"outbox_id": row["outbox_id"], "status": "dead_letter", "error": str(row.get("delivery_error") or "")})
                logger.warning("outbox %s dead-lettered after %d attempts: %s", row["outbox_id"], row["attempts"], row.get("delivery_error"))
                continue
            try:
                if kind == "approval" or (payload.get("approval_id") and kind not in {"question", "final_review", "progress"}):
                    delivered = self._deliver_approval(row, payload)
                elif kind == "question":
                    delivered = self._deliver_question(row, payload)
                elif kind == "final_review":
                    delivered = self._deliver_final_review(row, payload)
                elif kind == "progress":
                    delivered = self._deliver_progress(row, payload)
                elif kind == "digest":
                    delivered = self._deliver_digest(row, payload)
                else:
                    self._set_outbox(row["outbox_id"], "skipped", f"unknown kind: {kind}")
                    delivered = {"outbox_id": row["outbox_id"], "status": "skipped"}
            except Exception as exc:  # noqa: BLE001 - keep pending for retry
                attempts_after = int(row.get("attempts") or 0) + 1
                if attempts_after >= MAX_OUTBOX_ATTEMPTS:
                    self._set_outbox(row["outbox_id"], "failed", f"dead-lettered: {exc}")
                    results.append({"outbox_id": row["outbox_id"], "status": "dead_letter", "error": str(exc)})
                    logger.warning("outbox %s dead-lettered after %d attempts: %s", row["outbox_id"], attempts_after, exc)
                else:
                    self._set_outbox(row["outbox_id"], "pending", str(exc), increment_attempts=True)
                    results.append({"outbox_id": row["outbox_id"], "status": "retry", "error": str(exc)})
                continue
            results.append(delivered)
        return results

    def _deliver_approval(self, row: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        approval_id = str(payload.get("approval_id") or "")
        approval = self.approval_service.get(approval_id) if (self.approval_service and approval_id) else None
        if approval is None or approval.workflow_id != str(row.get("workflow_id") or ""):
            self._set_outbox(row["outbox_id"], "skipped", "unknown_approval")
            return {"outbox_id": row["outbox_id"], "status": "skipped"}
        sent = self.send_approval(approval)
        self._set_outbox(row["outbox_id"], "sent", "")
        return {"outbox_id": row["outbox_id"], "status": "sent", "message_id": str((sent or {}).get("message_id") or "")}

    def _deliver_question(self, row: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        question_id = str(payload.get("question_id") or "")
        question = self._question_payload(question_id)
        if question is None or str(question.get("workflow_id") or "") != str(row.get("workflow_id") or ""):
            self._set_outbox(row["outbox_id"], "skipped", "unknown_question")
            return {"outbox_id": row["outbox_id"], "status": "skipped"}
        target = str(self.allowed_chat_id or "")
        if not target:
            self._set_outbox(row["outbox_id"], "skipped", "no_chat")
            return {"outbox_id": row["outbox_id"], "status": "skipped"}
        keyboard = approval_mod.question_options_keyboard(question_id, question.get("options") or []) if question.get("options") else None
        sent = self.transport.send_message(target, telegram_cards.format_needs_input(question), keyboard)
        message_id = str((sent or {}).get("message_id") or "")
        if self.inbox is not None:
            self.inbox.record_message(
                message_key=f"question:{question_id}",
                chat_id=target,
                message_id=message_id,
                question_id=question_id,
                status="sent",
                kind="question",
                payload={"workflow_id": question.get("workflow_id", ""), "canonical_key": question.get("canonical_key", "")},
            )
        self._set_outbox(row["outbox_id"], "sent", "")
        return {"outbox_id": row["outbox_id"], "status": "sent", "message_id": message_id}

    def _deliver_final_review(self, row: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        workflow_id = str(payload.get("workflow_id") or "")
        plan_id = str(payload.get("plan_id") or "")
        target = str(self.allowed_chat_id or "")
        if not target:
            self._set_outbox(row["outbox_id"], "skipped", "no_chat")
            return {"outbox_id": row["outbox_id"], "status": "skipped"}
        if self.approval_service is not None and plan_id:
            from src.workflow.application_plan_builder import ApplicationPlanBuilder
            plan = ApplicationPlanBuilder(self.store).get_plan(plan_id)
            if plan is None or plan.workflow_id != str(row.get("workflow_id") or ""):
                self._set_outbox(row["outbox_id"], "skipped", "plan_workflow_mismatch")
                return {"outbox_id": row["outbox_id"], "status": "skipped"}
            status, result = application_control.request_submit_approval(self.store, self.approval_service, plan_id)
            if status == 200:
                approval = self.approval_service.get(str(result["approval"]["approval_id"]))
                if approval is not None:
                    sent = self.send_approval(approval)
                    self._set_outbox(row["outbox_id"], "sent", "")
                    return {"outbox_id": row["outbox_id"], "status": "sent", "message_id": str((sent or {}).get("message_id") or "")}
            if status == 409:
                self.transport.send_message(
                    target,
                    "Application changed since this approval was created. Please review the updated plan.",
                )
                self._set_outbox(row["outbox_id"], "sent", "")
                return {"outbox_id": row["outbox_id"], "status": "sent"}
        review = application_control.final_review(self.store, self.approval_service, workflow_id, job_lookup=self.job_lookup)
        if review is None:
            self._set_outbox(row["outbox_id"], "skipped", "no_review")
            return {"outbox_id": row["outbox_id"], "status": "skipped"}
        sent = self.transport.send_message(target, telegram_cards.format_final_review(review))
        self._set_outbox(row["outbox_id"], "sent", "")
        return {"outbox_id": row["outbox_id"], "status": "sent", "message_id": str((sent or {}).get("message_id") or "")}

    def _deliver_digest(self, row: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        """W22: send the autopilot morning digest as a plain message.

        Outbound-only (no buttons, no callbacks); ``no_chat`` → skipped, the
        same contract as progress intents.
        """
        target = str(self.allowed_chat_id or "")
        if not target:
            self._set_outbox(row["outbox_id"], "skipped", "no_chat")
            return {"outbox_id": row["outbox_id"], "status": "skipped"}
        sent = self.transport.send_message(target, telegram_cards.format_autopilot_digest(payload))
        self._set_outbox(row["outbox_id"], "sent", "")
        return {"outbox_id": row["outbox_id"], "status": "sent", "message_id": str((sent or {}).get("message_id") or "")}

    def _deliver_progress(self, row: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        target = str(self.allowed_chat_id or "")
        if not target:
            self._set_outbox(row["outbox_id"], "skipped", "no_chat")
            return {"outbox_id": row["outbox_id"], "status": "skipped"}
        workflow = self._workflow(str(payload.get("workflow_id") or ""))
        body = dict(payload)
        meta = self._job_meta(workflow)
        body.setdefault("company", meta.get("company", ""))
        body.setdefault("role", meta.get("title", ""))
        sent = self.transport.send_message(target, telegram_cards.format_progress(body))
        self._set_outbox(row["outbox_id"], "sent", "")
        return {"outbox_id": row["outbox_id"], "status": "sent", "message_id": str((sent or {}).get("message_id") or "")}

    def _set_outbox(self, outbox_id: str, status: str, error: str, *, increment_attempts: bool = False) -> None:
        now = utc_now()
        with self.store.transaction() as conn:
            if increment_attempts:
                conn.execute(
                    "UPDATE outbox SET status = ?, delivery_error = ?, attempts = attempts + 1, updated_at = ? WHERE outbox_id = ?",
                    (status, error, now, outbox_id),
                )
            else:
                conn.execute(
                    "UPDATE outbox SET status = ?, delivery_error = ?, updated_at = ? WHERE outbox_id = ?",
                    (status, error, now, outbox_id),
                )


    # --- inbound dispatch ---------------------------------------------------

    def handle_update(self, update: dict[str, Any], *, update_id: str = "") -> HandlerOutcome:
        resolved_update_id = str(update_id or update.get("update_id") or "")
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            return self.handle_callback_query(callback, update_id=resolved_update_id)
        message = update.get("message") or update.get("edited_message")
        if isinstance(message, dict):
            return self.handle_message(message, update_id=resolved_update_id)
        return HandlerOutcome("ignored", "unsupported update type")

    def handle_callback_query(self, callback: dict[str, Any], *, update_id: str = "") -> HandlerOutcome:
        from_obj = callback.get("from") or {}
        user_id = str(from_obj.get("id") or "")
        message_obj = callback.get("message") or {}
        chat_id = str((message_obj.get("chat") or {}).get("id") or "")
        callback_id = str(callback.get("id") or "")

        if not self._authorized(chat_id, user_id):
            self._answer(callback_id, "unauthorized")
            return HandlerOutcome("unauthorized", "chat/user not allowed")

        daily_use.record_use_safe()  # authorized operator inbound counts toward the daily-use gate (plan 11 §5)

        parsed = approval_mod.parse_callback_data(callback.get("data") or "")
        if parsed is None:
            self._answer(callback_id, "unsupported action")
            return HandlerOutcome("invalid_callback", "unrecognized callback data")

        if parsed.kind == "country":
            return self._select_country(parsed.country, chat_id, user_id, callback_id, message_obj, update_id)
        if parsed.kind == "question":
            return self._answer_question_option(parsed, chat_id, user_id, callback_id, message_obj)
        if parsed.kind == "question_save":
            return self._save_question_answer(parsed.question_id, chat_id, user_id, callback_id, message_obj)

        return self._resolve_approval(parsed.approval_id, parsed.action, chat_id, user_id, callback_id, message_obj)

    def _resolve_approval(
        self,
        approval_id: str,
        action: str,
        chat_id: str,
        user_id: str,
        callback_id: str,
        message_obj: dict[str, Any],
    ) -> HandlerOutcome:
        if self.approval_service is None or self.inbox is None:
            self._answer(callback_id, "approvals unavailable")
            return HandlerOutcome("unavailable", "no durable approval service")
        card = self.inbox.get_message(f"approval:{approval_id}") or {}
        try:
            displayed = json.loads(card.get("payload_json") or "{}")
        except (TypeError, ValueError):
            displayed = {}
        if not isinstance(displayed, dict):
            displayed = {}
        workflow_id = str(displayed.get("workflow_id") or "")
        if (not self._workflow_allowed(workflow_id) or card.get("chat_id") != chat_id
                or not str(message_obj.get("message_id") or "")
                or str(card.get("message_id") or "") != str(message_obj.get("message_id") or "")
                or card.get("approval_id") != approval_id
                or not isinstance(displayed.get("principals"), list)
                or user_id not in displayed["principals"]):
            self._answer(callback_id, "invalid or inaccessible approval card")
            return HandlerOutcome("invalid_callback", "approval card or workflow mismatch")
        approval = self.approval_service.get(approval_id)
        if approval is None:
            self._answer(callback_id, "unknown approval")
            return HandlerOutcome("not_found", "unknown approval", approval_id=approval_id)
        if (approval.workflow_id != workflow_id or displayed.get("request_revision") != approval.request_revision
                or displayed.get("artifact_digest") != approval.context.artifact_digest
                or not isinstance(displayed.get("actions"), list)
                or str(action).upper() not in displayed["actions"]
                or str(action).upper() not in [item.value for item in approval.available_actions]):
            self._answer(callback_id, "stale or invalid approval card")
            return HandlerOutcome("invalid_callback", "displayed approval or action mismatch")
        if approval.status not in {ApprovalStatus.PENDING, ApprovalStatus.HELD}:
            self._answer(callback_id, approval.status.value.lower())
            self._edit(chat_id, message_obj, f"Approval {approval_id} is {approval.status.value}.")
            stale=approval.approval_type is ApprovalType.APPLICATION_SUBMIT and approval.status in {ApprovalStatus.SUPERSEDED, ApprovalStatus.EXPIRED}
            if stale:
                self.transport.send_message(chat_id, telegram_cards.format_result({"status":"STALE","reason":"Application changed since this approval was created. Please review the updated plan."}))
            return HandlerOutcome("terminal", approval.status.value, approval_id=approval_id, execution_status="STALE" if stale else "")

        outcome = self.approval_service.resolve(
            approval_id,
            action,
            actor_id=user_id,
            source="telegram",
            request_revision=displayed["request_revision"],
            expected_workflow_id=workflow_id,
            expected_artifact_digest=displayed["artifact_digest"],
            telegram_card={"chat_id": chat_id, "message_id": str(message_obj["message_id"]), "principal_id": user_id},
        )
        label = {
            OUTCOME_RESOLVED: f"{action.title()} recorded",
            OUTCOME_HELD: "Held; still pending",
            OUTCOME_DUPLICATE: "Already resolved",
            OUTCOME_CONFLICT: "Already resolved",
            OUTCOME_STALE: "Stale decision ignored",
            OUTCOME_NOT_FOUND: "Unknown approval",
            OUTCOME_LEGACY: "Legacy approval is immutable",
            "blocked": "Blocked; readiness changed",
            "invalid": "Action not permitted",
        }.get(outcome.status, outcome.status)

        self._answer(callback_id, label)
        if outcome.status == OUTCOME_RESOLVED:
            self._edit(chat_id, message_obj, telegram_cards.format_approval_footer(action, approval_id))
        if self.inbox is not None and outcome.status in {OUTCOME_RESOLVED, OUTCOME_HELD}:
            self.inbox.set_message_status(f"approval:{approval_id}", outcome.status, action)

        execution_status = ""
        # Side effects (execution + result message) happen exactly once, on the
        # transition that resolves the approval — never on a duplicate replay.
        if outcome.status == OUTCOME_RESOLVED and str(action) == "approve" and approval.approval_type is ApprovalType.APPLICATION_SUBMIT:
            # Final submission: execution is delegated to the shared authorized
            # executor (dry-run unless live execution is explicitly configured).
            row = self.approval_service.get_row(approval_id) or {}
            execution = application_control.execute_approved_application(
                self.store, self.approval_service, row, executor=self.application_executor
            )
            execution_status = str(execution.get("status") or ("STALE" if execution.get("stale") else "BLOCKED"))
            self.transport.send_message(chat_id, telegram_cards.format_result(execution))
            if self.store is not None and self.inbox is not None:
                try:
                    normalized_status = execution_status.upper()
                    if normalized_status in {"VERIFIED", "CONFIRMED", "SUBMITTED"}:
                        event_type = "application_submitted"
                    elif normalized_status == "DRY_RUN":
                        event_type = "application_dry_run"
                    else:
                        event_type = "application_execution_failed"
                    application_control.enqueue_telegram_outbox(
                        self.store,
                        workflow_id=approval.workflow_id,
                        kind="progress",
                        payload={"event_type": event_type, "summary": telegram_cards.format_result(execution)},
                        dedupe_key=f"result:{approval_id}",
                    )
                except Exception:  # noqa: BLE001
                    pass

        return HandlerOutcome(
            status=outcome.status,
            detail=label,
            action=action,
            approval_id=approval_id,
            command_id=outcome.resume_command_id,
            execution_status=execution_status,
        )

    def _answer_question_option(
        self,
        parsed: Any,
        chat_id: str,
        user_id: str,
        callback_id: str,
        message_obj: dict[str, Any],
    ) -> HandlerOutcome:
        question = self._question_payload(parsed.question_id)
        if question is None or not self._workflow_allowed(question.get("workflow_id", "")):
            self._answer(callback_id, "unknown question")
            return HandlerOutcome("not_found", "unknown question", question_id=parsed.question_id)
        options = list(question.get("options") or [])
        if parsed.option_index < 0 or parsed.option_index >= len(options):
            self._answer(callback_id, "invalid option")
            return HandlerOutcome("invalid_option", "option index out of range", question_id=parsed.question_id)
        value = options[parsed.option_index]
        status, payload = application_control.answer_question(
            self.store,
            self.approval_service,
            parsed.question_id,
            {
                "value": value,
                "workflow_id": question.get("workflow_id", ""),
                "actor": user_id,
                "canonical_key": question.get("canonical_key", ""),
                "save_for_future_use": True if parsed.save else None,
            },
        )
        outcome = str(payload.get("status") or ("error" if status != 200 else "resolved"))
        if status != 200:
            self._answer(callback_id,str(payload.get('error') or 'Could not record that answer'))
            return HandlerOutcome('error',str(payload.get('error') or ''),question_id=parsed.question_id)
        label = "Saved for future" if payload.get('reuse_status')=='saved' else "Answer recorded"
        self._answer(callback_id, label)
        self._edit(chat_id, message_obj, f"{label}: {value}")
        if self.inbox is not None:
            self.inbox.set_message_status(f"question:{parsed.question_id}", outcome, str(value))
        # Only a fresh resolution re-queues preparation; a duplicate replay must
        # not queue duplicate work.
        if status == 200 and outcome == "resolved":
            self._resume_preparation(question.get("workflow_id", ""), parsed.question_id)
            if not parsed.save and payload.get('reuse_status')!='saved' and self._offer_question_reuse(question):
                self.transport.send_message(
                    chat_id,
                    "Answer recorded. Save this answer for future applications?",
                    approval_mod.question_save_keyboard(parsed.question_id),
                )
        return HandlerOutcome(
            status=outcome,
            detail=str(value),
            workflow_id=str(question.get("workflow_id", "")),
            question_id=parsed.question_id,
        )

    def _save_question_answer(
        self,
        question_id: str,
        chat_id: str,
        user_id: str,
        callback_id: str,
        message_obj: dict[str, Any],
    ) -> HandlerOutcome:
        from src.workflow.application_questions import ApplicationQuestionError, ApplicationQuestionService

        question = self._question_payload(question_id)
        if question is None or not self._workflow_allowed(question.get("workflow_id", "")):
            self._answer(callback_id, "unknown question")
            return HandlerOutcome("not_found", "unknown question", question_id=question_id)
        try:
            result = ApplicationQuestionService(self.store).mark_saved_for_future(question_id, actor_id=user_id)
        except ApplicationQuestionError as exc:
            self._answer(callback_id, str(exc))
            return HandlerOutcome("error", str(exc), question_id=question_id)
        if result.get('status') != 'saved_for_future':
            self._answer(callback_id,'Answer retained for this application only')
            self._edit(chat_id,message_obj,'Answer recorded for this application; reusable scope or validity is not established.')
            if self.inbox is not None:
                self.inbox.set_message_status(f'question:{question_id}','workflow_only','save')
            return HandlerOutcome('workflow_only',str(result.get('reuse_status') or ''),question_id=question_id)
        self._answer(callback_id, "Saved for future")
        self._edit(chat_id, message_obj, "Saved for future use.")
        if self.inbox is not None:
            self.inbox.set_message_status(f"question:{question_id}", "saved_for_future", "save")
        return HandlerOutcome("saved_for_future", "saved", question_id=question_id)

    def _resume_preparation(self, workflow_id: str, question_id: str) -> None:
        """Durably queue a re-run of application preparation after an answer.

        W5 (G12) batch mode: enqueue only when the workflow has no pending
        questions left — the LAST answered question triggers the single batch
        re-prep, so one browser round-trip covers a whole answer session.
        """
        if not workflow_id or self.worker is None:
            return
        try:
            from src.workflow.application_questions import ApplicationQuestionService

            pending = ApplicationQuestionService(self.store).list_questions(workflow_id)
            remaining = sum(1 for row in pending if str(row.get("status") or "") in {"needs_input", "ambiguous"})
            if remaining:
                return
            if hasattr(self.worker, "enqueue_prepare_application"):
                self.worker.enqueue_prepare_application(workflow_id)
        except Exception:  # noqa: BLE001 - answering remains authoritative
            pass

    def _select_country(
        self,
        country: str,
        chat_id: str,
        user_id: str,
        callback_id: str,
        message_obj: dict[str, Any],
        update_id: str,
    ) -> HandlerOutcome:
        if self.inbox is not None:
            self.inbox.set_preference(chat_id, user_id, country)
        if self.inbox is not None:
            pending = (
                self.inbox.get_pending_url(chat_id, user_id)
                if country == "EU"
                else self.inbox.pop_pending_url(chat_id, user_id)
            )
        else:
            pending = None

        command_id = ""
        workflow_id = ""
        if pending and country == "EU":
            self._answer(callback_id, "Region set to EU")
            self._edit(
                chat_id,
                message_obj,
                "Template region set to EU. Now reply /destination <country code> for this job, e.g. /destination NL.",
            )
            return HandlerOutcome("awaiting_destination", "EU destination required")
        if pending and self.worker is not None:
            if "*" not in self.allowed_workflow_ids:
                self._answer(callback_id, "new workflow access unavailable")
                return HandlerOutcome("unauthorized", "new workflow intake requires full workflow access")
            command = self.worker.enqueue_url_start(
                pending["url"],
                target_country=country,
                destination_country_code="US" if country == "US" else "",
                actor_id=user_id,
                update_id=str(pending.get("update_id") or ""),
                source="telegram_url",
            )
            command_id = command.command_id
            workflow_id = command.workflow_id

        self._answer(callback_id, f"Region set to {country}")
        suffix = "Workflow queued." if command_id else "Send /url <job_url> to start."
        self._edit(chat_id, message_obj, f"Template region set to {country}. {suffix}")
        return HandlerOutcome(
            "country_selected",
            f"region={country}",
            workflow_id=workflow_id,
            command_id=command_id,
        )

    def handle_message(self, message: dict[str, Any], *, update_id: str = "") -> HandlerOutcome:
        chat_id = str((message.get("chat") or {}).get("id") or "")
        user_id = str((message.get("from") or {}).get("id") or "")
        text = message.get("text") or ""

        if not self._authorized(chat_id, user_id):
            return HandlerOutcome("unauthorized", "chat/user not allowed")

        daily_use.record_use_safe()  # authorized operator inbound counts toward the daily-use gate (plan 11 §5)

        command = parse_telegram_command(text)
        if command is None:
            reply_to = message.get("reply_to_message") or {}
            if isinstance(reply_to, dict) and reply_to.get("message_id") is not None:
                return self._handle_question_reply(chat_id, user_id, text, reply_to)
            return HandlerOutcome("ignored", "not a command")
        if command.name == "url":
            return self._handle_url(command.arg, chat_id, user_id, update_id)
        if command.name == "destination":
            return self._handle_destination(command.arg, chat_id, user_id)
        if command.name == "country":
            return self._handle_country(command.arg, chat_id, user_id)
        if command.name in {"start", "help"}:
            self.transport.send_message(chat_id, HELP_TEXT)
            return HandlerOutcome("help", "help sent", telegram_calls=1)
        if command.name == "status":
            return self._handle_status(chat_id)
        if command.name == "pending":
            return self._handle_pending(chat_id)
        if command.name == "review":
            return self._handle_review(command.arg, chat_id, user_id)
        if command.name == "material":
            return self._handle_material(command.arg, chat_id, user_id)
        if command.name in {"change", "revise"}:
            return self._handle_material_change(command.arg, chat_id, user_id)
        if command.name in {"pause-workflow", "pause_workflow"}:
            return self._handle_workflow_pause(command.arg, chat_id, user_id)
        if command.name in {"resume-workflow", "resume_workflow"}:
            return self._handle_workflow_resume(command.arg, chat_id, user_id)
        if command.name == "takeover":
            return self._handle_workflow_takeover(command.arg, chat_id, user_id)
        if command.name in {"pause", "resume"} and "*" not in self.allowed_workflow_ids:
            return HandlerOutcome("unauthorized", "global control requires full workflow access")
        if command.name == "pause":
            return self._handle_pause(chat_id, user_id)
        if command.name == "resume":
            return self._handle_resume(chat_id, user_id)
        if command.name == "failures":
            return self._handle_failures(chat_id)
        if command.name == "apply":
            return self._handle_apply(command.arg, chat_id, user_id)
        return HandlerOutcome("ignored", f"unknown command: {command.name}")

    def _handle_apply(self, arg: str, chat_id: str, user_id: str) -> HandlerOutcome:
        """W11 (T11): ``/apply <workflow_id>`` — the Telegram Go Apply trigger.

        Enqueues exactly the same durable Go Apply command as the UI button
        (idempotent dedupe key); the headed browser runs on the operator's
        machine, Telegram drives decisions only.
        """
        workflow_id = str(arg or "").strip()
        if workflow_id and not self._workflow_allowed(workflow_id):
            return HandlerOutcome("unauthorized", "workflow unavailable")
        if not workflow_id:
            self.transport.send_message(chat_id, "Usage: /apply <workflow_id> — find the id in the UI drawer or /pending.")
            return HandlerOutcome("invalid_apply", "workflow id required", telegram_calls=1)
        if self.worker is None or not hasattr(self.worker, "enqueue_go_apply"):
            self.transport.send_message(chat_id, "Apply is unavailable: no worker is configured.")
            return HandlerOutcome("unavailable", "no worker", telegram_calls=1)
        try:
            command = self.worker.enqueue_go_apply(workflow_id)
        except Exception as exc:  # noqa: BLE001 - report honestly
            self.transport.send_message(chat_id, f"Go Apply failed: {exc}")
            return HandlerOutcome("apply_failed", str(exc), telegram_calls=1)
        already = command.status != "pending"
        self.transport.send_message(
            chat_id,
            (
                "Go Apply already queued — one session per application."
                if already
                else "▶ Go Apply queued — the headed browser starts on your machine when the worker drains it. I'll message milestones here."
            ),
        )
        return HandlerOutcome("apply_queued", "go apply enqueued", workflow_id=workflow_id, command_id=command.command_id, telegram_calls=1)

    def _handle_question_reply(
        self,
        chat_id: str,
        user_id: str,
        text: str,
        reply_to: dict[str, Any],
    ) -> HandlerOutcome:
        if self.inbox is None or self.store is None:
            return HandlerOutcome("unavailable", "no durable inbox")
        question_id = self.inbox.find_question_by_message(chat_id, reply_to.get("message_id"))
        if not question_id:
            return HandlerOutcome("ignored", "reply does not match a pending question")
        value = str(text or "").strip()
        if not value:
            self.transport.send_message(chat_id, "Reply with a non-empty answer.")
            return HandlerOutcome("invalid_answer", "empty answer", question_id=question_id)
        question = self._question_payload(question_id) or {}
        if not self._workflow_allowed(question.get("workflow_id", "")):
            return HandlerOutcome("unauthorized", "workflow unavailable")
        status, payload = application_control.answer_question(
            self.store,
            self.approval_service,
            question_id,
            {
                "value": value,
                "workflow_id": question.get("workflow_id", ""),
                "actor": user_id,
                "canonical_key": question.get("canonical_key", ""),
                "save_for_future_use": None,
            },
        )
        outcome = str(payload.get("status") or ("error" if status != 200 else "resolved"))
        if status != 200:
            self.transport.send_message(chat_id, f"Could not record that answer: {payload.get('error', 'unknown error')}")
            return HandlerOutcome("error", str(payload.get("error") or ""), question_id=question_id)
        if self.inbox is not None:
            self.inbox.set_message_status(f"question:{question_id}", outcome, value)
        if payload.get('reuse_status')!='saved' and self._offer_question_reuse(question):
            self.transport.send_message(chat_id,'Answer recorded. Save this answer for future applications?',
                                        approval_mod.question_save_keyboard(question_id))
        else:
            message = ('Answer recorded and remembered within your approved scope.' if payload.get('reuse_status')=='saved'
                       else 'Answer recorded for this application.')
            self.transport.send_message(chat_id,message)
        if outcome == "resolved":
            self._resume_preparation(question.get("workflow_id", ""), question_id)
        return HandlerOutcome(
            status=outcome,
            detail=value[:120],
            workflow_id=str(question.get("workflow_id", "")),
            question_id=question_id,
            telegram_calls=1,
        )

    # --- operator commands --------------------------------------------------

    def _handle_review(self, approval_id: str, chat_id: str, user_id: str) -> HandlerOutcome:
        approval = self.approval_service.get(str(approval_id or "").strip()) if self.approval_service else None
        if approval is None or not self._workflow_allowed(approval.workflow_id):
            self.transport.send_message(chat_id, "Approval unavailable or inaccessible.")
            return HandlerOutcome("not_found", "approval unavailable")
        if approval.approval_type is ApprovalType.APPLICATION_SUBMIT:
            self.transport.send_message(chat_id, "Final submission approval remains available only through its existing guarded path.")
            return HandlerOutcome("unavailable", "final submission is outside this review slice")
        try:
            self.send_approval(approval, chat_id, principal_id=user_id)
        except TelegramApiError:
            self.transport.send_message(chat_id, "Approval unavailable or no longer current.")
            return HandlerOutcome("unavailable", "approval unavailable")
        return HandlerOutcome("review", "approval card sent", approval_id=approval.approval_id,
                              workflow_id=approval.workflow_id, telegram_calls=1)

    def _channel_context(self, workflow_id: str, user_id: str, chat_id: str = "") -> Any:
        from src.workflow.commands import ChannelContext
        return ChannelContext(
            channel="telegram",
            principal=str(user_id or ""),
            workflow_id=str(workflow_id or ""),
            allowed_workflow_ids=frozenset(self.allowed_workflow_ids),
            channel_enabled=bool(self.access_enabled),
            chat_id=str(chat_id or ""),
        )

    def _handle_material(self, workflow_id: str, chat_id: str, user_id: str) -> HandlerOutcome:
        workflow_id = str(workflow_id or "").strip()
        if not workflow_id or not self._workflow_allowed(workflow_id):
            self.transport.send_message(chat_id, "Material unavailable or workflow inaccessible.")
            return HandlerOutcome("not_found", "material workflow unavailable")
        from src.workflow.commands import deliver_material
        result = deliver_material(
            self.store, self.approval_service, self._channel_context(workflow_id, user_id, chat_id), self.transport,
        )
        if not result.ok:
            self.transport.send_message(chat_id, f"Material delivery failed: {result.reason}")
            return HandlerOutcome("delivery_failed", result.reason, workflow_id=workflow_id, telegram_calls=1)
        if self.inbox is not None:
            self.inbox.record_message(
                message_key=f"material:{workflow_id}:{result.revision}:{result.digest}",
                chat_id=chat_id, message_id=result.message_id, approval_id=result.approval_id,
                kind="material",
                payload={"workflow_id": workflow_id, "revision": result.revision, "digest": result.digest},
            )
        return HandlerOutcome("material_delivered", "exact material version delivered", approval_id=result.approval_id,
                              workflow_id=workflow_id, telegram_calls=1)

    def _handle_material_change(self, arg: str, chat_id: str, user_id: str) -> HandlerOutcome:
        parts = str(arg or "").strip().split(None, 1)
        if len(parts) != 2:
            self.transport.send_message(chat_id, "Usage: /change <workflow_id> <feedback>")
            return HandlerOutcome("invalid_feedback", "workflow and feedback required", telegram_calls=1)
        workflow_id, feedback = parts
        if not self._workflow_allowed(workflow_id):
            self.transport.send_message(chat_id, "Material revision unavailable or workflow inaccessible.")
            return HandlerOutcome("not_found", "material workflow unavailable")
        from src.workflow.commands import request_material_revision
        result = request_material_revision(
            self.store, self.approval_service, self._channel_context(workflow_id, user_id, chat_id), feedback,
        )
        if not result.get("ok"):
            self.transport.send_message(chat_id, f"Material revision failed: {result.get('reason')}")
            return HandlerOutcome("revision_failed", str(result.get("reason") or ""), workflow_id=workflow_id, telegram_calls=1)
        if result.get("duplicate"):
            message = (
                f"Material feedback recorded against the existing revision.\nRevision: {result['revision']}\n"
                f"Approval: {result['approval_id']}\nDigest: {result['artifact_digest']}"
            )
            status = "revision_reused"
        else:
            message = (
                f"Material feedback recorded; a new revision is ready.\nRevision: {result['revision']}\n"
                f"Approval: {result['approval_id']}\nDigest: {result['artifact_digest']}"
            )
            status = "revision_created"
        self.transport.send_message(chat_id, message)
        return HandlerOutcome(status, "material revision ready for review",
                              approval_id=str(result["approval_id"]), workflow_id=workflow_id, telegram_calls=1)

    def _handle_workflow_pause(self, workflow_id: str, chat_id: str, user_id: str) -> HandlerOutcome:
        workflow_id = str(workflow_id or "").strip()
        if not workflow_id or not self._workflow_allowed(workflow_id):
            self.transport.send_message(chat_id, "Workflow unavailable or inaccessible.")
            return HandlerOutcome("not_found", "workflow unavailable")
        from src.workflow.application_control import pause_workflow
        result = pause_workflow(self.store, workflow_id, actor=user_id, reason="Telegram per-workflow pause")
        if not result.get("ok"):
            self.transport.send_message(chat_id, f"Pause failed: {result.get('reason')}")
            return HandlerOutcome("pause_failed", str(result.get("reason") or ""), workflow_id=workflow_id, telegram_calls=1)
        session_control = dict(result.get("session_control") or {})
        if (session_control.get("status") == "no_live_session"
                or session_control.get("result") == "no_live_tab"):
            message = f"Paused workflow {workflow_id}. No live owned session was available; global worker state is unchanged."
        else:
            message = f"Paused workflow {workflow_id}. Its live session is held; global worker state is unchanged."
        self.transport.send_message(chat_id, message)
        return HandlerOutcome("paused", "per-workflow pause requested", workflow_id=workflow_id, telegram_calls=1)

    def _handle_workflow_resume(self, workflow_id: str, chat_id: str, user_id: str) -> HandlerOutcome:
        workflow_id = str(workflow_id or "").strip()
        if not workflow_id or not self._workflow_allowed(workflow_id):
            self.transport.send_message(chat_id, "Workflow unavailable or inaccessible.")
            return HandlerOutcome("not_found", "workflow unavailable")
        from src.workflow.application_control import resume_workflow
        result = resume_workflow(self.store, workflow_id, actor=user_id, reason="Telegram per-workflow resume")
        if not result.get("ok"):
            self.transport.send_message(chat_id, f"Resume failed: {result.get('reason')}")
            return HandlerOutcome("resume_failed", str(result.get("reason") or ""), workflow_id=workflow_id, telegram_calls=1)
        self.transport.send_message(chat_id, f"Resume requested for workflow {workflow_id}. Live takeover/re-observation is required before a worker resumes its browser.")
        return HandlerOutcome("resume_requested", "per-workflow resume requested", workflow_id=workflow_id, telegram_calls=1)

    def _handle_workflow_takeover(self, workflow_id: str, chat_id: str, user_id: str) -> HandlerOutcome:
        workflow_id = str(workflow_id or "").strip()
        if not workflow_id or not self._workflow_allowed(workflow_id):
            self.transport.send_message(chat_id, "Workflow unavailable or inaccessible.")
            return HandlerOutcome("not_found", "workflow unavailable")
        from src.workflow.application_control import takeover_workflow
        result = takeover_workflow(self.store, workflow_id, actor=user_id, reason="Telegram takeover")
        if not result.get("ok"):
            if result.get("outcome") == "no_live_session":
                message = "No live owned session is available. Operator review is required; no new workflow or application was started."
                outcome_status = "no_live_session"
            else:
                message = f"Recovery handoff: {result.get('reason')} — {result.get('handoff', 'operator review required')}"
                outcome_status = "unsupported_recovery"
            self.transport.send_message(chat_id, message)
            return HandlerOutcome(outcome_status, str(result.get("reason") or ""), workflow_id=workflow_id, telegram_calls=1)
        self.transport.send_message(chat_id, f"Takeover requested for workflow {workflow_id}. {result.get('handoff')}")
        return HandlerOutcome("takeover_requested", "exact-session takeover requested", workflow_id=workflow_id, telegram_calls=1)

    def _handle_status(self, chat_id: str) -> HandlerOutcome:
        if "*" not in self.allowed_workflow_ids:
            self.transport.send_message(chat_id, "Global status requires access to all workflows.")
            return HandlerOutcome("unauthorized", "global status requires full workflow access")
        if self.store is None:
            self.transport.send_message(chat_id, "Status unavailable.")
            return HandlerOutcome("unavailable", "no store", telegram_calls=1)
        status = application_control.agent_status(self.store, self.approval_service)
        status["command_samples"] = [item for item in status.get("command_samples", []) if self._workflow_allowed(item.get("workflow_id", ""))]
        status["recent_failures"] = []
        self.transport.send_message(chat_id, telegram_cards.format_status(status))
        return HandlerOutcome("status", "status sent", telegram_calls=1)

    def _handle_pending(self, chat_id: str) -> HandlerOutcome:
        if self.store is None:
            self.transport.send_message(chat_id, "Pending list unavailable.")
            return HandlerOutcome("unavailable", "no store", telegram_calls=1)
        pending = application_control.pending_actions(self.store, self.approval_service, job_lookup=self.job_lookup)
        for key in ("approvals", "questions", "commands"):
            pending[key] = [item for item in pending.get(key, []) if self._workflow_allowed(item.get("workflow_id", ""))]
        self.transport.send_message(chat_id, telegram_cards.format_pending(pending))
        return HandlerOutcome("pending", "pending sent", telegram_calls=1)

    def _handle_pause(self, chat_id: str, user_id: str) -> HandlerOutcome:
        from src.workflow import agent_control

        agent_control.set_paused(True, actor=user_id, source="telegram")
        self.transport.send_message(chat_id, "Paused. New autonomous work will not start until /resume.")
        return HandlerOutcome("paused", "agent paused", telegram_calls=1)

    def _handle_resume(self, chat_id: str, user_id: str) -> HandlerOutcome:
        from src.workflow import agent_control

        agent_control.set_paused(False, actor=user_id, source="telegram")
        self.transport.send_message(chat_id, "Resumed. Autonomous work will continue.")
        return HandlerOutcome("resumed", "agent resumed", telegram_calls=1)

    def _handle_failures(self, chat_id: str) -> HandlerOutcome:
        if self.store is None:
            self.transport.send_message(chat_id, "Failure list unavailable.")
            return HandlerOutcome("unavailable", "no store", telegram_calls=1)
        failures = application_control.recent_failures(self.store, job_lookup=self.job_lookup)
        failures = [item for item in failures if self._workflow_allowed(item.get("workflow_id", ""))]
        self.transport.send_message(chat_id, telegram_cards.format_failures(failures))
        return HandlerOutcome("failures", "failures sent", telegram_calls=1)

    def _handle_url(self, url: str, chat_id: str, user_id: str, update_id: str) -> HandlerOutcome:
        if "*" not in self.allowed_workflow_ids:
            return HandlerOutcome("unauthorized", "new workflow intake requires full workflow access")
        candidate = str(url or "").strip()
        if not candidate or not is_safe_public_url(candidate):
            self.transport.send_message(
                chat_id, "Please send /url <job_url> with a public http(s) job URL."
            )
            return HandlerOutcome("invalid_url", "unsafe or invalid URL", telegram_calls=1)

        country = self.inbox.get_preference(chat_id, user_id) if self.inbox is not None else ""
        if not country:
            if self.inbox is not None:
                self.inbox.set_pending_url(chat_id, user_id, candidate, update_id=update_id)
            self.transport.send_message(
                chat_id,
                "Choose a resume template region for this job:",
                approval_mod.country_inline_keyboard(),
            )
            return HandlerOutcome("awaiting_country", "no region preference", telegram_calls=1)

        if country == "EU":
            if self.inbox is not None:
                self.inbox.set_pending_url(chat_id, user_id, candidate, update_id=update_id)
            self.transport.send_message(
                chat_id,
                "EU template selected. Reply /destination <country code> for this job, e.g. /destination NL.",
            )
            return HandlerOutcome("awaiting_destination", "EU destination required", telegram_calls=1)

        if self.worker is None:
            self.transport.send_message(chat_id, "The autonomous worker is not configured; URL intake is unavailable.")
            return HandlerOutcome("workflow_unavailable", "no worker configured", telegram_calls=1)

        try:
            command = self.worker.enqueue_url_start(
                candidate,
                target_country=country,
                destination_country_code="US" if country == "US" else "",
                actor_id=user_id,
                update_id=update_id,
                source="telegram_url",
            )
        except Exception as exc:  # noqa: BLE001 - report but do not crash the handler
            self.transport.send_message(chat_id, "Could not queue this URL; please retry later.")
            return HandlerOutcome("error", str(exc), telegram_calls=1)

        self.transport.send_message(chat_id, f"Queued in AUTONOMOUS mode for region {country}.")
        return HandlerOutcome(
            "url_queued",
            "queued",
            workflow_id=command.workflow_id,
            command_id=command.command_id,
            telegram_calls=1,
        )

    def _handle_country(self, arg: str, chat_id: str, user_id: str) -> HandlerOutcome:
        country = str(arg or "").strip().upper()
        if country not in {"US", "EU"}:
            self.transport.send_message(chat_id, "Usage: /country us|eu")
            return HandlerOutcome("invalid_country", "expected us or eu", telegram_calls=1)
        if self.inbox is not None:
            self.inbox.set_preference(chat_id, user_id, country)
        self.transport.send_message(chat_id, f"Template region set to {country}.")
        return HandlerOutcome("country_set", f"region={country}", telegram_calls=1)

    def _handle_destination(self, arg: str, chat_id: str, user_id: str) -> HandlerOutcome:
        from src.workflow.domain import TargetCountry, target_country_for_destination

        parts = str(arg or "").split()
        if len(parts) not in {1, 2}:
            self.transport.send_message(chat_id, "Usage: /destination <country code> or /destination <workflow_id> <country code>.")
            return HandlerOutcome("invalid_destination", "invalid syntax", telegram_calls=1)
        workflow_id = parts[0] if len(parts) == 2 else ""
        country_code = (parts[-1] or "").strip().upper()
        mapped_region = target_country_for_destination(country_code)
        if len(country_code) != 2 or country_code == "EU" or mapped_region is None:
            self.transport.send_message(chat_id, "Use a supported two-letter destination country code, such as NL, DE, IE, or US.")
            return HandlerOutcome("invalid_destination", f"unsupported country={country_code}", telegram_calls=1)

        region = self.inbox.get_preference(chat_id, user_id) if self.inbox is not None else ""
        if not region or mapped_region.value != region:
            self.transport.send_message(chat_id, f"Destination {country_code} does not match the selected template region {region or '(unset)'}.")
            return HandlerOutcome("destination_region_mismatch", country_code, telegram_calls=1)
        if self.worker is None or self.store is None:
            self.transport.send_message(chat_id, "The workflow worker is unavailable; destination was not applied.")
            return HandlerOutcome("workflow_unavailable", "no worker configured", telegram_calls=1)

        pending_url = self.inbox.get_pending_url(chat_id, user_id) if self.inbox is not None else None
        if pending_url is not None and not workflow_id:
            if "*" not in self.allowed_workflow_ids:
                return HandlerOutcome("unauthorized", "new workflow intake requires full workflow access")
            command = self.worker.enqueue_url_start(
                str(pending_url.get("url") or ""),
                target_country=region,
                destination_country_code=country_code,
                actor_id=user_id,
                update_id=str(pending_url.get("update_id") or ""),
                source="telegram_url",
            )
            self.inbox.pop_pending_url(chat_id, user_id)
            self.transport.send_message(chat_id, f"Queued in AUTONOMOUS mode for destination {country_code}.")
            return HandlerOutcome(
                "url_queued",
                f"destination={country_code}",
                workflow_id=command.workflow_id,
                command_id=command.command_id,
                telegram_calls=1,
            )

        commands = [
            command
            for command in self.store.list_commands(status="pending")
            if command.command_type == "START_URL_WORKFLOW"
            and str(command.payload.get("target_country") or "").upper() == region
            and not str(command.payload.get("destination_country_code") or "").strip()
            and (not workflow_id or command.workflow_id == workflow_id)
        ]
        commands = [command for command in commands if self._workflow_allowed(command.workflow_id, allow_pending_start=True)]
        if len(commands) != 1:
            detail = "Include the workflow ID from /pending." if len(commands) > 1 else "No matching pending URL workflow was found."
            self.transport.send_message(chat_id, detail)
            return HandlerOutcome("destination_not_found", detail, telegram_calls=1)

        command = commands[0]
        payload = dict(command.payload)
        payload["destination_country_code"] = country_code
        if not self.store.update_pending_command_payload(command.command_id, payload):
            self.transport.send_message(chat_id, "That URL workflow is no longer pending; destination was not changed.")
            return HandlerOutcome("destination_stale", command.workflow_id, telegram_calls=1)
        self.transport.send_message(chat_id, f"Destination {country_code} saved for workflow {command.workflow_id}.")
        return HandlerOutcome("destination_saved", f"destination={country_code}", workflow_id=command.workflow_id, telegram_calls=1)

    # --- small transport wrappers ------------------------------------------

    def _answer(self, callback_id: str, text: str) -> None:
        if not callback_id:
            return
        try:
            self.transport.answer_callback_query(callback_id, text)
        except Exception as exc:  # noqa: BLE001 - acknowledgement is best effort
            logger.warning("answerCallbackQuery failed: %s", exc)

    def _edit(self, chat_id: str, message_obj: dict[str, Any], text: str) -> None:
        message_id = message_obj.get("message_id")
        if not chat_id or message_id in (None, ""):
            return
        try:
            self.transport.edit_message_text(chat_id, message_id, text)
        except Exception as exc:  # noqa: BLE001 - message edit is best effort
            logger.warning("editMessageText failed: %s", exc)


__all__ = [
    "TELEGRAM_CHANNEL",
    "HELP_TEXT",
    "TelegramApiError",
    "TelegramTransport",
    "HttpTelegramTransport",
    "TelegramCommand",
    "parse_telegram_command",
    "HandlerOutcome",
    "build_approval_text",
    "TelegramBot",
]

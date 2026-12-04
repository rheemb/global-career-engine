from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any, Protocol, Sequence

import httpx

from src.workflow.compat import ApprovalDecision, ApprovalRequest


# ---------------------------------------------------------------------------
# Inline button / callback data helpers (Phase 8)
# ---------------------------------------------------------------------------
#
# Telegram inline buttons carry an opaque ``callback_data`` string limited to
# 64 bytes. We encode approval callbacks as ``<code>:<approval_id>`` where the
# code is a single character per action, and country selection as ``c:<cc>``.
# The candidate data itself is never embedded; the persisted approval is looked
# up by id, and the revision comes from the stored request.

MAX_CALLBACK_BYTES = 64

_ACTION_CODES = {"approve": "a", "reject": "r", "hold": "h"}
_CODE_ACTIONS = {code: action for action, code in _ACTION_CODES.items()}
_ACTION_LABELS = {"approve": "Approve", "reject": "Reject", "hold": "Hold"}
DEFAULT_APPROVAL_ACTIONS: tuple[str, ...] = ("approve", "reject", "hold")


@dataclass(frozen=True)
class CallbackData:
    kind: str
    action: str = ""
    approval_id: str = ""
    country: str = ""
    question_id: str = ""
    option_index: int = -1
    save: bool = False


#: Maximum number of constrained options rendered as inline buttons.
MAX_QUESTION_OPTIONS = 8


def encode_approval_callback(approval_id: str, action: str) -> str:
    """Encode an approval callback; raises if it exceeds Telegram's 64 bytes."""
    code = _ACTION_CODES.get(str(action or "").strip().lower())
    if not code:
        raise ValueError(f"unsupported approval action: {action!r}")
    token = f"{code}:{approval_id}"
    if len(token.encode("utf-8")) > MAX_CALLBACK_BYTES:
        raise ValueError("callback data exceeds Telegram's 64-byte limit")
    return token


def encode_country_callback(country: str) -> str:
    value = str(country or "").strip().upper()
    if value not in {"US", "EU"}:
        raise ValueError(f"unsupported template region: {country!r}")
    return f"c:{value.lower()}"


def encode_question_callback(question_id: str, option_index: int, *, save: bool = False) -> str:
    """Encode a constrained-answer callback: ``q:<id>:<i>`` (once) or ``Q`` (save)."""
    prefix = "Q" if save else "q"
    try:
        index = int(option_index)
    except (TypeError, ValueError):
        raise ValueError(f"invalid option index: {option_index!r}")
    token = f"{prefix}:{question_id}:{index}"
    if len(token.encode("utf-8")) > MAX_CALLBACK_BYTES:
        raise ValueError("callback data exceeds Telegram's 64-byte limit")
    return token


def encode_question_save_callback(question_id: str) -> str:
    """Encode a "save this free-text answer for future use" callback."""
    token = f"s:{question_id}"
    if len(token.encode("utf-8")) > MAX_CALLBACK_BYTES:
        raise ValueError("callback data exceeds Telegram's 64-byte limit")
    return token


def parse_callback_data(token: str) -> CallbackData | None:
    """Parse inline callback data back into a typed value, or ``None``."""
    text = str(token or "").strip()
    if text.startswith("c:"):
        country = text[2:].upper()
        if country in {"US", "EU"}:
            return CallbackData(kind="country", country=country)
        return None
    if text.startswith("s:"):
        question_id = text[2:]
        if question_id:
            return CallbackData(kind="question_save", question_id=question_id)
        return None
    if text.startswith(("q:", "Q:")):
        save = text[0] == "Q"
        _, _, remainder = text.partition(":")
        question_id, sep, raw_index = remainder.rpartition(":")
        if question_id and sep:
            try:
                index = int(raw_index)
            except ValueError:
                return None
            return CallbackData(kind="question", question_id=question_id, option_index=index, save=save)
        return None
    if len(text) >= 3 and ":" in text:
        code, _, approval_id = text.partition(":")
        action = _CODE_ACTIONS.get(code)
        if action and approval_id:
            return CallbackData(kind="approval", action=action, approval_id=approval_id)
    return None


def build_inline_keyboard(buttons: Sequence[tuple[str, str]]) -> dict[str, Any]:
    """Build a one-row Telegram inline keyboard from ``(label, callback_data)``."""
    return {"inline_keyboard": [[{"text": label, "callback_data": data} for label, data in buttons]]}


def build_inline_keyboard_rows(rows: Sequence[Sequence[tuple[str, str]]]) -> dict[str, Any]:
    """Build a multi-row inline keyboard from ``(label, callback_data)`` pairs."""
    keyboard = []
    for row in rows:
        buttons = [{"text": label, "callback_data": data} for label, data in row]
        if buttons:
            keyboard.append(buttons)
    return {"inline_keyboard": keyboard}


def question_options_keyboard(question_id: str, options: Sequence[str]) -> dict[str, Any]:
    """One row per constrained option, each answering the question once."""
    rows: list[list[tuple[str, str]]] = []
    for index, option in enumerate(list(options)[:MAX_QUESTION_OPTIONS]):
        rows.append([(str(option), encode_question_callback(question_id, index))])
    return build_inline_keyboard_rows(rows)


def question_save_keyboard(question_id: str) -> dict[str, Any]:
    return build_inline_keyboard([("Save for future", encode_question_save_callback(question_id))])


def approval_inline_keyboard(approval_id: str, actions: Sequence[str] | None = None) -> dict[str, Any]:
    """[Approve] [Reject] [Hold] inline keyboard for an approval."""
    wanted = [str(action).lower() for action in (actions or DEFAULT_APPROVAL_ACTIONS)]
    buttons = [
        (_ACTION_LABELS[action], encode_approval_callback(approval_id, action))
        for action in wanted
        if action in _ACTION_LABELS
    ]
    return build_inline_keyboard(buttons)


def country_inline_keyboard() -> dict[str, Any]:
    """[US] [EU] inline keyboard for explicit template-region selection."""
    return build_inline_keyboard([("US", encode_country_callback("US")), ("EU", encode_country_callback("EU"))])


class ApprovalChannel(Protocol):
    def send_request(self, request: ApprovalRequest) -> dict[str, Any]:
        ...


def build_approval_message(request: ApprovalRequest) -> str:
    job = request.job
    option_text = " / ".join(request.options)
    return (
        f"Approval needed: {request.action}\n"
        f"Request: {request.request_id}\n"
        f"Company: {job.company}\n"
        f"Role: {job.title}\n"
        f"Stage: {job.stage or 'unknown'}\n"
        f"URL: {job.url}\n\n"
        f"{request.summary}\n\n"
        f"Reply with: {option_text} {request.request_id} [note]"
    )


def parse_approval_text(text: str, source: str = "message", actor: str = "") -> ApprovalDecision | None:
    match = re.match(r"^\s*(approve|reject|hold)\s+([a-zA-Z0-9_.:-]+)(?:\s+(.*))?\s*$", text or "", re.I)
    if not match:
        return None
    return ApprovalDecision(
        request_id=match.group(2),
        decision=match.group(1).lower(),  # type: ignore[arg-type]
        source=source,
        actor=actor,
        note=(match.group(3) or "").strip(),
    )


class TelegramApprovalChannel:
    def __init__(self, bot_token: str, chat_id: str, base_url: str = "https://api.telegram.org") -> None:
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.base_url = base_url.rstrip("/")

    @classmethod
    def from_env(cls) -> "TelegramApprovalChannel":
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        if not token or not chat_id:
            raise RuntimeError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required for Telegram approvals.")
        if ":" not in token:
            raise RuntimeError(
                "TELEGRAM_BOT_TOKEN looks invalid. Use the full token from @BotFather, "
                "which looks like '123456789:AAH...' (bot id + colon + auth string). "
                "The numeric id alone is not a valid token."
            )
        return cls(token, chat_id)

    def send_request(self, request: ApprovalRequest) -> dict[str, Any]:
        url = f"{self.base_url}/bot{self.bot_token}/sendMessage"
        response = httpx.post(
            url,
            json={
                "chat_id": self.chat_id,
                "text": build_approval_message(request),
                "disable_web_page_preview": True,
                "reply_markup": approval_inline_keyboard(request.request_id, request.options),
            },
            timeout=15.0,
        )
        response.raise_for_status()
        return response.json()

    def fetch_decisions(self, offset: int | None = None) -> list[ApprovalDecision]:
        url = f"{self.base_url}/bot{self.bot_token}/getUpdates"
        params: dict[str, Any] = {"timeout": 0}
        if offset is not None:
            params["offset"] = offset
        response = httpx.get(url, params=params, timeout=15.0)
        response.raise_for_status()

        decisions: list[ApprovalDecision] = []
        for update in response.json().get("result", []):
            message = update.get("message") or update.get("edited_message") or {}
            actor_info = message.get("from") or {}
            actor = str(actor_info.get("username") or actor_info.get("id") or "")
            decision = parse_approval_text(message.get("text") or "", source="telegram", actor=actor)
            if decision:
                decisions.append(decision)
        return decisions


def notify_approval(request: ApprovalRequest, channel: ApprovalChannel | None = None) -> tuple[bool, str]:
    """Best-effort push of an approval request to Telegram.

    Returns (sent, message). Never raises; a no-op when Telegram is not configured.
    """
    if channel is None:
        try:
            channel = TelegramApprovalChannel.from_env()
        except RuntimeError as exc:
            return False, str(exc)
    try:
        channel.send_request(request)
        return True, "sent"
    except Exception as exc:  # network / API error
        return False, f"telegram send failed: {exc}"

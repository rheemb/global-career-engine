"""Typed browser models for the Phase 2 application-browser layer.

These are the MCP-style structured schemas for the bounded browser-tool
boundary (``src/document-processor/browser-tools.mjs`` <-> Python). Control
types always come from DOM/ARIA evidence collected in the page; nothing here
guesses control semantics. Fingerprints are deterministic digests over stable
page facts (no random DOM ids), so URL-stable SPA mutations are detectable.
"""

from __future__ import annotations

import hashlib
import json
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ControlType(str, Enum):
    TEXTBOX = "textbox"
    TEXTAREA = "textarea"
    RADIO = "radio"
    CHECKBOX = "checkbox"
    SELECT = "select"
    MULTISELECT = "multiselect"
    COMBOBOX = "combobox"
    LISTBOX = "listbox"
    TOGGLE = "toggle"
    BUTTON = "button"
    BUTTON_GROUP = "button_group"
    FILE_UPLOAD = "file_upload"
    UNKNOWN = "unknown"


class BlockerKind(str, Enum):
    CAPTCHA_REQUIRED = "CAPTCHA_REQUIRED"
    LOGIN_REQUIRED = "LOGIN_REQUIRED"
    VERIFICATION_REQUIRED = "VERIFICATION_REQUIRED"
    ACCESS_BLOCKED = "ACCESS_BLOCKED"
    SESSION_EXPIRED = "SESSION_EXPIRED"
    UNKNOWN_BLOCKER = "UNKNOWN_BLOCKER"


class OptionItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    value: str = ""
    label: str = ""
    selected: bool = False
    disabled: bool = False


class BrowserField(BaseModel):
    """One normalized, interactable-or-informative page control."""

    model_config = ConfigDict(extra="ignore")

    field_id: str = Field(min_length=1)
    label: str = ""
    control: str = ControlType.UNKNOWN.value
    input_type: str | None = None
    role: str | None = None
    required: bool = False
    disabled: bool = False
    readonly: bool = False
    visible: bool = True
    value: Any = None
    prompt_committed: bool | None = None
    history_field: str | None = None
    checked: bool = False
    options: list[OptionItem] = Field(default_factory=list)
    options_complete: bool = True
    placeholder: str | None = None
    name: str | None = None
    group: str | None = None
    group_label: str | None = None
    date_component: str | None = None
    date_group: str | None = None
    date_order: str | None = None
    # F1 (Phase 8C review): nearest content-section heading in DOM order, set
    # by the browser collector. Lets the answer policy see section-carried
    # meaning (e.g. a bare "First name" inside an Electronic Signature
    # section) that the field's own accessible name does not carry.
    section: str | None = None
    form_scoped: bool = False
    active_dialog: bool = False
    frame: str = "main"
    multiple: bool = False
    accept: str | None = None
    invalid: bool = False
    history_section: str | None = None
    history_key: str | None = None
    min: str | float | None = None
    max: str | float | None = None
    step: str | float | None = None


class ValidationIssue(BaseModel):
    model_config = ConfigDict(extra="ignore")

    field_id: str | None = None
    label: str = ""
    message: str = ""
    frame: str = "main"


class Blocker(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: str = BlockerKind.UNKNOWN_BLOCKER.value
    hint: str = ""


class PageState(BaseModel):
    model_config = ConfigDict(extra="ignore")

    session_id: str = ""
    url: str = ""
    title: str = ""
    headings: list[str] = Field(default_factory=list)
    # None denotes a legacy transport; [] positively observes no content heading.
    active_headings: list[str] | None = None
    field_labels: list[str] = Field(default_factory=list)
    buttons: list[str] = Field(default_factory=list)
    submit_buttons: list[str] = Field(default_factory=list)
    continue_buttons: list[str] = Field(default_factory=list)
    dialogs: list[str] = Field(default_factory=list)
    validation_messages: list[str] = Field(default_factory=list)
    blockers: list[Blocker] = Field(default_factory=list)
    loading: bool = False
    unverified_lever: bool = False
    unverified_icims: bool = False
    fingerprint: str = ""


class BrowserToolErrorModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    code: str = "browser_error"
    message: str = ""
    details: dict[str, Any] = Field(default_factory=dict)


_SUBMIT_HINTS = (
    "submit application", "send application", "complete application",
    "finish and submit", "apply now", "submit resume", "submit",
)
_CONTINUE_HINTS = (
    "continue", "next", "save and continue", "save & continue", "proceed",
    "review application", "review",
)


def _norm(label: str) -> str:
    return " ".join(str(label or "").lower().split())


def is_submit_label(label: str) -> bool:
    """Agent-side pre-check mirror of the Node guard (Node remains authoritative)."""
    text = _norm(label)
    # W13: the bare "Apply" entry is submit-class without allowEntryApply
    # (mirrors the Node guard's refusal asymmetry).
    if text == "apply":
        return True
    # G4 session 2 (TRI/Lever live, 2026-10-11): the Lever entry anchor text
    # "Apply for this job" previously matched the submit hint "apply" via
    # substring; entry-apply is the click path now, so it must not read as a
    # final submission. "Apply now" stays in the submit class (Node parity).
    if text in ("apply for this job", "apply for this role", "apply for this position"):
        return False
    # G4 session 2 (live cookie banner): consent-banner controls are not
    # submission controls — never block a banner dismissal on the submit
    # class, and never let a banner click reach a submit decision.
    if text in {"dismiss", "accept", "accept all", "accept all cookies", "i accept", "got it", "ok", "agree", "allow all", "reject all", "deny", "reject"}:
        return False
    return any(text == hint or (hint in text and "continue" not in text and "next" not in text and "review" not in text and "save" not in text) for hint in _SUBMIT_HINTS)


# Account-creation wording is never a continue control on the generic path: the
# account step (attempt log + decision table) owns every signup click.
_SIGNUP_HINTS = (
    "create account", "create an account", "create your account", "create workday account",
    "sign up", "sign-up", "register", "new user",
)


# Sign-in wording is never a continue control either, even when it also says
# "continue" ("Sign In to continue"). Mirrors SIGNIN_HINTS in label-rules.mjs.
_SIGNIN_HINTS = ("sign in", "sign-in", "signin", "log in", "log-in", "login")


def is_continue_label(label: str) -> bool:
    text = _norm(label)
    if is_submit_label(text):
        return False
    if any(hint in text for hint in _SIGNUP_HINTS):
        return False
    if any(hint in text for hint in _SIGNIN_HINTS):
        return False
    return any(text == hint or hint in text for hint in _CONTINUE_HINTS)


def page_fingerprint(payload: dict[str, Any]) -> str:
    """Deterministic digest over stable page facts (mirrors the Node algorithm)."""
    fields: list[str] = []
    for frame in payload.get("frames") or []:
        for field in frame.get("fields") or []:
            if not field.get("visible"):
                continue
            options = "|".join(str(o.get("label") or "") for o in field.get("options") or [])
            fields.append("|".join([
                str(field.get("label") or ""), str(field.get("control") or ""),
                str(field.get("name") or ""), str(field.get("tag") or ""), options,
            ]))
    canonical = {
        "url": str(payload.get("url") or ""),
        "headings": list(payload.get("headings") or []),
        "fields": fields,
        "buttons": list(payload.get("buttons") or []),
        "dialogs": list(payload.get("dialogs") or []),
        "validation": list(payload.get("validation") or []),
    }
    blob = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


__all__ = [
    "Blocker",
    "BlockerKind",
    "BrowserField",
    "BrowserToolErrorModel",
    "ControlType",
    "OptionItem",
    "PageState",
    "ValidationIssue",
    "is_continue_label",
    "is_submit_label",
    "page_fingerprint",
]

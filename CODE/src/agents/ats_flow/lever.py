"""GCE-011 Lever hosted-form capability decisions (local/synthetic slice).

Pure decision helpers only: no browser, network, credential, approval or submit
action. The caller supplies freshly observed page evidence. Every guard is
fail-closed — an unknown host, changed posting identity, consent-like control,
incomplete options or unproven attachment yields ``blocked``, never a write
path. Public feed fields (``hostedUrl``/``applyUrl``) are hints, not authority.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import re
from typing import Any
from urllib.parse import urlparse

from src.etl.url_trust import is_trusted_ats_url

LEVER_HOST = "jobs.lever.co"
_SUPPORTED_CONTROLS = frozenset({"textbox", "textarea", "radio", "checkbox", "select"})
_CONSENT_MARKERS = ("terms", "agree", "consent", "signature", "e-sign", "certif", "attest",
                    "acknowledg", "perjury", "privacy policy", "opt-in", "opt in", "optin")
LEVER_HANDOFF = "Open the exact Lever application and finish review manually. Browser-only answers may need re-entry."
_FORM_MARKERS = ("submit application", "apply for this job", "application form", "apply for this role", "apply")


@dataclass(frozen=True)
class LeverFormDecision:
    """What this observed Lever form permits, and why."""

    action: str  # prepare | blocked
    reason: str
    posting_id: str = ""
    supported_field_ids: tuple[str, ...] = ()
    unsupported: tuple[tuple[str, str], ...] = ()
    needs_readback: tuple[str, ...] = ()
    save_capability: str = "none_observed"

    @property
    def permitted(self) -> bool:
        return self.action == "prepare" and bool(self.supported_field_ids)


def _blocked(reason: str, *, posting_id: str = "") -> LeverFormDecision:
    return LeverFormDecision("blocked", reason, posting_id=posting_id)


def lever_route(url: str) -> tuple[str, str, str] | None:
    """Parse the supported hosted route without normalizing away suspicious path segments."""
    if not isinstance(url, str) or not url or "\\" in url or any(char.isspace() or ord(char) < 32 for char in url):
        return None
    try:
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.netloc.lower() != LEVER_HOST or parsed.params:
            return None
    except ValueError:
        return None
    match = re.fullmatch(r"/([a-zA-Z0-9_-]+)/([a-zA-Z0-9_-]+)(?:/(apply|thanks|thank-you))?/?", parsed.path)
    if match is None:
        return None
    board, posting, stage = match.groups()
    return board, posting, "posting" if stage is None else "apply" if stage == "apply" else "confirmation"


def lever_form_identity(url: str, expected_posting_id: str) -> str:
    """Return the exact Lever posting identity, or empty when not proven."""
    route = lever_route(url)
    if route and route[2] in {"posting", "apply"} and route[1] == expected_posting_id:
        return route[1]
    return ""


def lever_field_binding(field: dict[str, Any]) -> str:
    """Fingerprint the owned question and its exact native option catalog."""
    fields = ("label", "name", "control", "input_type", "group_label", "section", "placeholder", "required")
    payload = [field.get(key) for key in fields]
    payload.append(sorted(
        (option.get("label", ""), option.get("value", ""), bool(option.get("disabled")))
        for option in field.get("options", [])
    ))
    return sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()


def lever_field_capability(field: Any) -> tuple[bool, str]:
    """Classify one observed field. Consent/attachments are never automated."""
    from src.agents.answer_resolver import _is_signature_text, _legal_agreement_text, normalize_question
    label = str(getattr(field, "label", "") or "")
    lowered = " ".join(str(value or "") for value in (
        label, getattr(field, "group_label", ""), getattr(field, "name", ""),
        getattr(field, "section", ""), getattr(field, "placeholder", ""),
        *(value for option in (getattr(field, "options", None) or [])
          for value in (getattr(option, "label", ""), getattr(option, "value", ""))),
    )).lower()
    control = str(getattr(field, "control", "") or "").lower()
    if not getattr(field, "visible", False) or getattr(field, "disabled", False) or getattr(field, "readonly", False):
        return False, "field is not interactable"
    normalized = normalize_question(lowered)
    if (any(marker in lowered or marker in normalized for marker in _CONSENT_MARKERS)
            or _legal_agreement_text(lowered) or _is_signature_text(normalized)):
        return False, "consent or signature requires its own decision surface"
    if control == "file_upload":
        return False, "attachment requires exact upload proof"
    if control not in _SUPPORTED_CONTROLS:
        return False, "unsupported control"
    field_id = str(getattr(field, "field_id", "") or "")
    if not field_id:
        return False, "field identity is missing"
    if control in {"radio", "select", "checkbox"}:
        options = list(getattr(field, "options", []) or [])
        if not options or getattr(field, "options_complete", False) is not True:
            return False, "options are missing or incomplete"
    return True, "supported"


def _has_form_marker(page_state: Any) -> bool:
    texts = [str(value or "") for value in (
        list(getattr(page_state, "headings", []) or [])
        + list(getattr(page_state, "buttons", []) or [])
    )]
    joined = " ".join(texts).lower()
    return any(marker in joined for marker in _FORM_MARKERS)


def lever_preparation_decision(
    url: str,
    *,
    expected_posting_id: str,
    page_state: Any,
    fields: list[Any],
    attachment_filename: str = "",
    attachment_verified: bool = False,
    save_observed: bool = False,
) -> LeverFormDecision:
    """Decide whether a freshly observed Lever form may be prepared.

    Supported fields still require value read-back by the caller. No Save is
    claimed unless a real Save control was observed; submission is never part
    of this decision.
    """
    posting = lever_form_identity(url, expected_posting_id)
    if not posting:
        return _blocked("exact trusted Lever posting identity is required")
    if not _has_form_marker(page_state):
        return _blocked("Lever form marker is absent; adapter abstains on drift", posting_id=posting)

    supported: list[str] = []
    unsupported: list[tuple[str, str]] = []
    uploads = 0
    for field in fields or []:
        if str(getattr(field, "control", "") or "").lower() == "file_upload":
            uploads += 1
        ok, reason = lever_field_capability(field)
        identifier = str(getattr(field, "field_id", "") or "")
        if ok and identifier in supported:
            ok, reason = False, "duplicate field identity"
        if ok:
            supported.append(identifier)
        else:
            unsupported.append((identifier, reason))
    if uploads:
        if not attachment_verified or not attachment_filename:
            return _blocked("exact attachment proof is required", posting_id=posting)
        if not any(
            str(getattr(field, "control", "")) == "file_upload"
            and str(getattr(field, "value", "") or "") == attachment_filename
            for field in fields or []
        ):
            return _blocked("attachment filename does not match the verified upload", posting_id=posting)
    if not supported:
        return _blocked("no supported Lever fields were observed", posting_id=posting)
    return LeverFormDecision(
        action="prepare", reason="Lever capability-gated preparation; read-back required",
        posting_id=posting, supported_field_ids=tuple(supported),
        unsupported=tuple(unsupported), needs_readback=tuple(supported),
        save_capability="observed" if save_observed else "none_observed",
    )


def is_lever_plan(plan: Any) -> bool:
    return str(getattr(plan, "ats", "") or "").casefold() == "lever" or is_trusted_ats_url(
        getattr(plan, "apply_url", ""), "lever",
    )


def valid_lever_review(plan: Any) -> bool:
    context = plan.browser_context
    review = context.get("lever_review")
    observation = context.get("final_observation")
    if not isinstance(review, dict) or not isinstance(observation, dict):
        return False
    target = lever_route(plan.apply_url)
    observed = lever_route(review.get("url", ""))
    fingerprint = review.get("fingerprint")
    attached = review.get("attachment_digest")
    return bool(
        target and target[2] in {"posting", "apply"} and observed == (*target[:2], "apply")
        and review.get("version") == 1 and isinstance(fingerprint, str)
        and re.fullmatch(r"[0-9a-f]{64}", fingerprint)
        and observation.get("review_verified") is True
        and observation.get("fingerprint") == fingerprint
        and review.get("save_capability") in ("none_observed", "observed")
        and bool(attached) and attached == plan.resume_digest
    )


__all__ = ["LeverFormDecision", "lever_form_identity", "lever_field_capability",
           "lever_preparation_decision"]

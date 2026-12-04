"""GCE-012 Ashby hosted-form capability decisions (local/synthetic slice).

Pure decision helpers only: no browser, network, credential, approval or submit
action. The caller supplies freshly observed page evidence. Every guard is
fail-closed — an unknown host, changed posting identity, hidden conditional
field, incomplete searchable option catalog, consent-like control or unproven
attachment yields ``blocked`` (or a refusal), never a write path. Public feed
fields (``jobUrl``/``applyUrl``) are hints, not authority.

This module is copied/adapted from the accepted ``lever.py`` seam. Ashby-specific
additions: a hidden-field reason, searchable-select bounds, country-null
preservation, conditional reveal/hide decisions and active-content-only
confirmation classification.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import re
from typing import Any
from urllib.parse import urlparse

from src.etl.url_trust import is_trusted_ats_url

ASHBY_HOST = "jobs.ashbyhq.com"
_SUPPORTED_CONTROLS = frozenset({
    "textbox", "textarea", "radio", "checkbox", "select", "searchable_select",
})
_CONSENT_MARKERS = ("terms", "agree", "consent", "signature", "e-sign", "certif", "attest",
                     "acknowledg", "perjury", "privacy policy", "opt-in", "opt in", "optin")
ASHBY_HANDOFF = (
    "Open the exact Ashby application and finish review manually. "
    "Browser-only answers and conditional questions may need re-entry."
)
_FORM_MARKERS = ("submit application", "apply for this job", "application form", "apply for this role")
_HIDDEN_REASON = "field is hidden by a condition; re-observe before use"
_INCOMPLETE_OPTIONS = "options are missing or incomplete"
_SEARCHABLE_INCOMPLETE = "searchable select options are incomplete; re-observe before use"
_CONFIRMATION_MARKERS = ("application submitted", "application was submitted",
                          "thanks for applying", "thank you for applying")
_SENTINEL_COUNTRIES = frozenset({"EU", "ZZ", "N/A", "NA", "NONE", "UNKNOWN", "NAN"})


def _read(field: Any, key: str, default: Any = None) -> Any:
    """Read an owned fact from a mapping or a model without guessing."""
    if isinstance(field, dict):
        return field.get(key, default)
    return getattr(field, key, default)


def _field_id(field: Any) -> str:
    return str(_read(field, "field_id", "") or "")


def _is_visible(field: Any) -> bool:
    return _read(field, "visible", False) is True


@dataclass(frozen=True)
class AshbyFormDecision:
    """What this observed Ashby form permits, and why."""

    action: str  # prepare | blocked
    reason: str
    board: str = ""
    posting: str = ""
    supported_field_ids: tuple[str, ...] = ()
    unsupported: tuple[tuple[str, str], ...] = ()
    needs_readback: tuple[str, ...] = ()
    save_capability: str = "none_observed"
    country: str = "unknown"

    @property
    def permitted(self) -> bool:
        return self.action == "prepare" and bool(self.supported_field_ids)


# The preparation decision is the public name; the alias keeps the Lever-shaped
# spelling available to callers without introducing a second authority.
AshbyPreparationDecision = AshbyFormDecision


def _blocked(reason: str, *, board: str = "", posting: str = "") -> AshbyFormDecision:
    return AshbyFormDecision("blocked", reason, board=board, posting=posting)


def ashby_route(url: str) -> tuple[str, str, str] | None:
    """Parse the exact trusted hosted route without normalizing suspicious input.

    ``https://jobs.ashbyhq.com/<board>/<posting>`` (posting), its ``/apply`` and
    ``/review`` steps (apply), and its ``/confirmation`` step (confirmation).
    Credentials, ports, lookalikes, subdomains, backslashes and whitespace are
    rejected, never repaired.
    """
    if not isinstance(url, str) or not url or "\\" in url or any(
            char.isspace() or ord(char) < 32 for char in url):
        return None
    try:
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.netloc.lower() != ASHBY_HOST or parsed.params:
            return None
    except ValueError:
        return None
    match = re.fullmatch(
        r"/([a-zA-Z0-9_-]+)/([a-zA-Z0-9_-]+)(?:/(apply|review|confirmation))?/?",
        parsed.path,
    )
    if match is None:
        return None
    board, posting, stage = match.groups()
    return board, posting, "posting" if stage is None else "confirmation" if stage == "confirmation" else "apply"


def ashby_form_identity(url: str, expected_posting_id: str) -> str:
    """Return the exact Ashby posting identity, or empty when not proven."""
    route = ashby_route(url)
    if route and route[2] in {"posting", "apply"} and route[1] == expected_posting_id:
        return route[1]
    return ""


def _field_snapshot(field: Any) -> dict[str, Any]:
    """Stable mapping of the owned question identity plus native option catalog."""
    keys = ("label", "name", "control", "input_type", "group_label", "section", "placeholder", "required")
    snapshot = {key: _read(field, key) for key in keys}
    snapshot["options"] = [
        {"label": str(_read(option, "label", "") or ""),
         "value": str(_read(option, "value", "") or ""),
         "disabled": bool(_read(option, "disabled", False))}
        for option in (_read(field, "options", None) or [])
    ]
    return snapshot


def ashby_field_binding(field: Any) -> str:
    """SHA-256 fingerprint of the owned question and its exact option catalog."""
    snapshot = _field_snapshot(field)
    payload = [snapshot[key] for key in
               ("label", "name", "control", "input_type", "group_label", "section", "placeholder", "required")]
    payload.append(sorted(
        (option["label"], option["value"], option["disabled"])
        for option in snapshot["options"]
    ))
    return sha256(json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()


def _is_searchable_select(field: Any) -> bool:
    """Typeahead/searchable selects expose a partial catalog while typing."""
    if str(_read(field, "control", "") or "").lower() not in {"select", "searchable_select"}:
        return False
    return bool(_read(field, "searchable", False)) or str(_read(field, "role", "") or "").lower() in {
        "combobox", "searchbox",
    } or str(_read(field, "input_type", "") or "").lower() in {"search", "combobox"}


def ashby_field_capability(field: Any) -> tuple[bool, str]:
    """Classify one observed Ashby field. Consent/attachments are never automated."""
    from src.agents.answer_resolver import _is_signature_text, _legal_agreement_text, normalize_question

    label = str(_read(field, "label", "") or "")
    lowered = " ".join(str(value or "") for value in (
        label, _read(field, "group_label", ""), _read(field, "name", ""),
        _read(field, "section", ""), _read(field, "placeholder", ""),
        *(value for option in (_read(field, "options", None) or [])
          for value in (str(_read(option, "label", "") or ""), str(_read(option, "value", "") or ""))),
    )).lower()
    control = str(_read(field, "control", "") or "").lower()
    # Ashby conditional questions hide a field instead of removing it. A hidden
    # field must never be written, and the reason names the re-observation duty.
    if not _is_visible(field):
        return False, _HIDDEN_REASON
    if bool(_read(field, "disabled", False)) or bool(_read(field, "readonly", False)):
        return False, "field is not interactable"
    normalized = normalize_question(lowered)
    if (any(marker in lowered or marker in normalized for marker in _CONSENT_MARKERS)
            or _legal_agreement_text(lowered) or _is_signature_text(normalized)):
        return False, "consent or signature requires its own decision surface"
    if control == "file_upload":
        return False, "attachment requires exact upload proof"
    if control not in _SUPPORTED_CONTROLS:
        return False, "unsupported control"
    if not _field_id(field):
        return False, "field identity is missing"
    if control in {"radio", "select", "checkbox", "searchable_select"}:
        options = list(_read(field, "options", None) or [])
        if not options or _read(field, "options_complete", False) is not True:
            if control == "select" and options and _is_searchable_select(field):
                return False, _SEARCHABLE_INCOMPLETE
            return False, _INCOMPLETE_OPTIONS
    return True, "supported"


@dataclass(frozen=True)
class AshbyConditionalDecision:
    """Result of comparing two fresh observations around a conditional mutation."""

    action: str  # reobserve | blocked | stable
    reason: str
    newly_visible: tuple[str, ...] = ()
    newly_hidden: tuple[str, ...] = ()
    changed_bindings: tuple[str, ...] = ()
    disappeared: tuple[str, ...] = ()
    writable_field_ids: tuple[str, ...] = ()


def ashby_conditional_decision(before_fields: Any, after_fields: Any) -> AshbyConditionalDecision:
    """Detect conditional reveal/hide and stale writes between observations.

    Every field visible in the before observation is treated as potentially
    written. If one disappears, becomes hidden, or its binding/options change,
    the only safe action is ``blocked``. Newly revealed fields require a fresh
    observation (``reobserve``). Hidden fields are never in ``writable_field_ids``.
    """
    before = list(before_fields or [])
    after = list(after_fields or [])
    before_by_id: dict[str, Any] = {}
    for item in before:
        identifier = _field_id(item)
        if not identifier:
            return AshbyConditionalDecision("blocked", "field identity is missing in before observation")
        before_by_id[identifier] = item
    after_by_id: dict[str, Any] = {}
    for item in after:
        identifier = _field_id(item)
        if identifier:
            after_by_id[identifier] = item

    before_visible = {fid for fid, item in before_by_id.items() if _is_visible(item)}
    disappeared = tuple(fid for fid in before_by_id if fid not in after_by_id)
    newly_hidden = tuple(
        fid for fid, item in after_by_id.items()
        if not _is_visible(item) and (fid not in before_by_id or fid in before_visible)
    )
    changed = tuple(
        fid for fid, item in before_by_id.items()
        if fid in after_by_id
        and ashby_field_binding(_field_snapshot(item)) != ashby_field_binding(_field_snapshot(after_by_id[fid]))
    )
    newly_visible = tuple(
        fid for fid, item in after_by_id.items()
        if _is_visible(item) and fid not in before_visible
    )
    writable = tuple(
        fid for fid, item in after_by_id.items()
        if _is_visible(item) and ashby_field_capability(item)[0]
    )

    if disappeared:
        return AshbyConditionalDecision(
            "blocked", "previously written field disappeared: " + ", ".join(disappeared),
            newly_visible=newly_visible, newly_hidden=newly_hidden, changed_bindings=changed,
            disappeared=disappeared, writable_field_ids=writable,
        )
    hidden_written = tuple(fid for fid in newly_hidden if fid in before_visible)
    if hidden_written:
        return AshbyConditionalDecision(
            "blocked", _HIDDEN_REASON + ": " + ", ".join(hidden_written),
            newly_visible=newly_visible, newly_hidden=newly_hidden, changed_bindings=changed,
            disappeared=disappeared, writable_field_ids=writable,
        )
    if changed:
        return AshbyConditionalDecision(
            "blocked", "previously written field binding or options changed: " + ", ".join(changed),
            newly_visible=newly_visible, newly_hidden=newly_hidden, changed_bindings=changed,
            disappeared=disappeared, writable_field_ids=writable,
        )
    if newly_visible:
        return AshbyConditionalDecision(
            "reobserve", "new conditional fields revealed; re-observe before use",
            newly_visible=newly_visible, newly_hidden=newly_hidden, changed_bindings=changed,
            disappeared=disappeared, writable_field_ids=writable,
        )
    return AshbyConditionalDecision(
        "stable", "observed Ashby form is stable",
        newly_visible=newly_visible, newly_hidden=newly_hidden, changed_bindings=changed,
        disappeared=disappeared, writable_field_ids=writable,
    )


def ashby_country_decision(value: Any) -> str:
    """Return 'US' only for an explicitly known country; never default to US."""
    from src.agents.answer_resolver import _country_group

    text = str(value or "").strip()
    if not text or text.upper() in _SENTINEL_COUNTRIES:
        return "unknown"
    return "US" if _country_group(text) == "united states" else "unknown"


def _has_form_marker(page_state: Any) -> bool:
    texts = [str(value or "") for value in (
        list(_read(page_state, "headings", None) or [])
        + list(_read(page_state, "buttons", None) or [])
    )]
    joined = " ".join(texts).lower()
    return any(marker in joined for marker in _FORM_MARKERS)


def ashby_preparation_decision(
    url: str,
    expected_posting_id: str,
    page_state: Any,
    fields: list[Any],
    *,
    attachment_filename: str = "",
    attachment_verified: bool = False,
    save_observed: bool = False,
    country: str = "",
) -> AshbyFormDecision:
    """Decide whether a freshly observed Ashby form may be prepared.

    Supported fields still require value read-back by the caller. No Save is
    claimed unless a real Save control was observed; submission is never part
    of this decision. An absent/unknown country stays unknown.
    """
    route = ashby_route(url)
    board = route[0] if route else ""
    posting = route[1] if route else ""
    if not route or route[2] not in {"posting", "apply"} or posting != expected_posting_id:
        return _blocked("exact trusted Ashby posting identity is required", board=board, posting=posting)
    if not _has_form_marker(page_state):
        return _blocked("Ashby form marker is absent; adapter abstains on drift", board=board, posting=posting)

    supported: list[str] = []
    unsupported: list[tuple[str, str]] = []
    uploads = 0
    for item in fields or []:
        if str(_read(item, "control", "") or "").lower() == "file_upload":
            uploads += 1
        ok, reason = ashby_field_capability(item)
        identifier = _field_id(item)
        if ok and identifier in supported:
            ok, reason = False, "duplicate field identity"
        if ok:
            supported.append(identifier)
        else:
            unsupported.append((identifier, reason))
    if uploads:
        if not attachment_verified or not attachment_filename:
            return _blocked("exact attachment proof is required", board=board, posting=posting)
        if not any(
            str(_read(item, "control", "") or "").lower() == "file_upload"
            and str(_read(item, "value", "") or "") == attachment_filename
            for item in fields or []
        ):
            return _blocked("attachment filename does not match the verified upload", board=board, posting=posting)
    if not supported:
        return _blocked("no supported Ashby fields were observed", board=board, posting=posting)
    return AshbyFormDecision(
        action="prepare", reason="Ashby capability-gated preparation; read-back required",
        board=board, posting=posting, supported_field_ids=tuple(supported),
        unsupported=tuple(unsupported), needs_readback=tuple(supported),
        save_capability="observed" if save_observed else "none_observed",
        country=ashby_country_decision(country),
    )


def ashby_confirmation_decision(page_state: Any) -> bool:
    """Classify submission only from ACTIVE content, never from a URL alone."""
    active = _read(page_state, "active_headings", None)
    if active is not None:
        texts = [active] if isinstance(active, str) else [str(value or "") for value in list(active or [])]
    else:
        texts = [str(value or "") for value in (
            list(_read(page_state, "headings", None) or [])
            + list(_read(page_state, "buttons", None) or [])
        )]
    joined = " ".join(texts).lower()
    return any(marker in joined for marker in _CONFIRMATION_MARKERS)


def is_ashby_plan(plan: Any) -> bool:
    return str(_read(plan, "ats", "") or "").casefold() == "ashby" or is_trusted_ats_url(
        _read(plan, "apply_url", ""), "ashby",
    )


def valid_ashby_review(plan: Any) -> bool:
    context = _read(plan, "browser_context", None)
    if not isinstance(context, dict):
        return False
    review = context.get("ashby_review")
    observation = context.get("final_observation")
    if not isinstance(review, dict) or not isinstance(observation, dict):
        return False
    target = ashby_route(_read(plan, "apply_url", ""))
    observed = ashby_route(review.get("url", ""))
    fingerprint = review.get("fingerprint")
    attached = review.get("attachment_digest")
    return bool(
        target and target[2] in {"posting", "apply"} and observed == (*target[:2], "apply")
        and review.get("version") == 1 and isinstance(fingerprint, str)
        and re.fullmatch(r"[0-9a-f]{64}", fingerprint)
        and observation.get("review_verified") is True
        and observation.get("fingerprint") == fingerprint
        and review.get("save_capability") in ("none_observed", "observed")
        and bool(attached) and attached == _read(plan, "resume_digest", None)
    )


__all__ = [
    "ASHBY_HANDOFF",
    "AshbyConditionalDecision",
    "AshbyFormDecision",
    "AshbyPreparationDecision",
    "ashby_country_decision",
    "ashby_conditional_decision",
    "ashby_confirmation_decision",
    "ashby_field_binding",
    "ashby_field_capability",
    "ashby_form_identity",
    "ashby_preparation_decision",
    "ashby_route",
    "is_ashby_plan",
    "valid_ashby_review",
]

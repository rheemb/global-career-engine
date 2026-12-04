"""Bounded Workday account/draft identity seam (GCE-009).

Pure decision helpers: callers supply freshly observed page evidence, and the
module never opens a browser, signs in, writes state, or actuates a control.
It composes the existing target-row duplicate check and exact draft-Continue
verification with an explicit account and draft-row identity binding, so a
cookie saved for one account or a draft observed in an earlier process cannot
clear another account's or another row's write path.

Every guard is fail-closed: missing or mismatched identity yields a
``blocked`` result with a reason, never a draft URL.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

from src.workflow.workday_duplicate import assess_applications, verified_draft_entry_url, workday_posting_identity


@dataclass(frozen=True)
class DraftClearance:
    """Result of a bounded, identity-bound draft clearance decision."""

    action: str  # resume_draft | blocked
    reason: str
    resume_url: str = ""

    @property
    def cleared(self) -> bool:
        return self.action == "resume_draft" and bool(self.resume_url)


def _blocked(reason: str) -> DraftClearance:
    return DraftClearance("blocked", reason)


def _same_identity(left: Any, right: Any) -> bool:
    """Exact opaque identity (used for the authenticated account only)."""
    a, b = str(left or "").strip().casefold(), str(right or "").strip().casefold()
    return bool(a) and a == b


def _requisition_identity(value: Any) -> str:
    """Canonical requisition row ID, mirroring the Node contract's normReq.

    Returns an empty string for anything that is not a requisition ID, so an
    opaque row ID can never be aliased to a requisition (fail closed).
    """
    match = re.fullmatch(r"(JR-?|R-?)?0*(\d+)(?:-\d+)?", str(value or "").strip(), re.IGNORECASE)
    if not match:
        return ""
    prefix = "JR" if (match.group(1) or "").upper().startswith("JR") else (
        "R-" if match.group(1) else "")
    return prefix + re.sub(r"^0+(?=\d)", "", match.group(2))


def _same_row_identity(left: Any, right: Any) -> bool:
    """Compare row IDs without under-blocking on raw vs normalized forms.

    Exact opaque IDs keep their old behavior. Otherwise both sides must be
    recognizable requisition IDs with the same canonical prefix and digits.
    A non-requisition value, an unknown prefix or different digits stays
    blocked.
    """
    a, b = str(left or "").strip(), str(right or "").strip()
    if not a or not b:
        return False
    if a.casefold() == b.casefold():
        return True
    left_id, right_id = _requisition_identity(a), _requisition_identity(b)
    return bool(left_id) and left_id == right_id


def _row_identity(snapshot: dict[str, Any]) -> str:
    """The stable target-row identity from a fresh applications observation."""
    return str(snapshot.get("target_row_id") or snapshot.get("draft_row_id") or "").strip()


def account_bound_draft_clearance(
    target_url: str,
    *,
    expected_account: str,
    snapshot: dict[str, Any],
    entry: dict[str, Any],
    expected_row_id: str = "",
) -> DraftClearance:
    """Clear an existing draft only from fresh, account- and row-bound evidence.

    ``snapshot`` must come from a newly opened, authenticated My Applications
    view and carry ``account_identity``, ``account_verified`` and a stable
    ``target_row_id``. ``entry`` must be the owned exact-draft Continue
    observation (with ``entry_verified`` and its own ``draft_row_id``). A
    restarted process reuses the same URL only after both identities have been
    re-observed; ``tab_stale`` rejects a cached tab/return state.

    This function performs no I/O and makes no state change. It cannot submit,
    save, or approve anything; callers must still apply their own Review and
    final-submission gates after following the returned ``resume_url``.
    """
    if not str(expected_account or "").strip():
        return _blocked("an expected account identity is required for draft clearance")
    if snapshot.get("account_verified") is not True:
        return _blocked("authenticated account identity was not freshly verified")
    if not _same_identity(snapshot.get("account_identity"), expected_account):
        return _blocked("authenticated account does not match the expected account")

    check = assess_applications(target_url, snapshot)
    if check.action != "resume_draft":
        return _blocked(check.reason or "a unique owned Not Submitted draft is required")

    row_id = _row_identity(snapshot)
    if not row_id:
        return _blocked("target draft row identity was not freshly observed")
    if expected_row_id and not _same_row_identity(row_id, expected_row_id):
        return _blocked("target draft row changed since the saved observation")
    entry_row = str(entry.get("draft_row_id") or "").strip()
    if not entry_row:
        return _blocked("draft Continue row identity was not observed")
    if not _same_row_identity(row_id, entry_row):
        return _blocked("draft Continue belongs to a different row than the fresh snapshot")
    if entry.get("tab_stale") is True:
        return _blocked("stale tab cannot clear a draft after restart")
    if entry.get("tab_stale") is not False:
        return _blocked("fresh tab identity is required; stale or unknown tab evidence is blocked")

    resume_url = verified_draft_entry_url(target_url, entry)
    if not resume_url:
        return _blocked("draft Continue route failed exact requisition/site verification")
    return DraftClearance("resume_draft", "fresh account- and row-bound draft clearance", resume_url)


def workday_replaces_saved_employment(url: str) -> bool:
    """The recorded CRC career site requires real input replay on saved roles."""
    identity = workday_posting_identity(url)
    return bool(identity and identity[:2] == ('tihinsurance.wd1.myworkdayjobs.com', 'crc_careers'))


__all__ = ["DraftClearance", "account_bound_draft_clearance", "workday_replaces_saved_employment"]

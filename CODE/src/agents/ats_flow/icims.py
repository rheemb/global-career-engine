"""Pure capability decisions for the bounded iCIMS hosted form."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from src.agents.ats_flow.lever import lever_field_capability
from src.etl.url_trust import icims_route, is_trusted_ats_url

ICIMS_HANDOFF = "Open the exact iCIMS application for manual final review. Browser-only answers may need re-entry."


@dataclass(frozen=True)
class IcimsDecision:
    permitted: bool
    reason: str
    save_capability: str = "none_observed"


def icims_same_posting(observed: tuple | None, expected: tuple | None) -> bool:
    return bool(observed and expected and observed[:2] == expected[:2] and observed[3] == expected[3])


def icims_preparation_decision(snapshot: dict, *, target: tuple, fields: list,
                               attachment_filename: str) -> IcimsDecision:
    route = icims_route(snapshot.get("url", ""))
    if not icims_same_posting(route, target) or route[2] != "apply" or snapshot.get("kind") != "form":
        return IcimsDecision(False, "the exact tenant and application form are unverified")
    if snapshot.get("review_observed") is not True or snapshot.get("validation") != []:
        return IcimsDecision(False, "an owned Review section without visible validation is required")
    uploads = [field for field in fields if field.control == "file_upload"]
    if (len(uploads) != 1 or uploads[0].field_id != snapshot.get("resume_field_id")
            or not attachment_filename or uploads[0].value != attachment_filename):
        return IcimsDecision(False, "the approved resume read-back is missing")
    if not any(lever_field_capability(field)[0] for field in fields):
        return IcimsDecision(False, "no supported questions were observed")
    return IcimsDecision(True, "owned form and Review section verified",
                         "observed" if snapshot.get("save_observed") is True else "none_observed")


def is_icims_plan(plan: Any) -> bool:
    return str(getattr(plan, "ats", "") or "").casefold() == "icims" or is_trusted_ats_url(
        getattr(plan, "apply_url", ""), "icims",
    )

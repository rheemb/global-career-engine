"""Gmail draft provider boundary (Phase 13).

Provenance: reduced from ``career-voyage/src/career_voyage/gmail_drafts.py``.
Only the provider-call boundary is kept, behind an injectable client and
**disabled by default**. No OAuth credentials, no Google API import, and no
network happen at import time or without an explicit provider client.

Draft creation is deliberately distinct from sending: this module exposes only
``create_draft`` (a ``DRAFT_CREATED`` effect), never a send.
"""

from __future__ import annotations

from dataclasses import dataclass, field


class GmailDraftsDisabled(RuntimeError):
    """Raised when draft creation is attempted without a provider client."""


class GmailDraftError(RuntimeError):
    """Raised when the provider client fails."""


@dataclass(frozen=True)
class DraftMessage:
    recipient: str = ""
    subject: str = ""
    body: str = ""
    attachment_digest: str = ""


@dataclass
class GmailDraftReceipt:
    status: str = "draft_created"
    draft_id: str = ""
    detail: dict = field(default_factory=dict)


class GmailDraftClient:
    """Injected provider. Implementations create (never send) drafts."""

    def create_draft(self, message: DraftMessage) -> str:
        raise NotImplementedError


class DisabledGmailDraftClient(GmailDraftClient):
    """Default: no provider configured. Never contacts Google."""

    def create_draft(self, message: DraftMessage) -> str:
        raise GmailDraftsDisabled(
            "Gmail drafts are disabled; inject a provider client to enable draft creation."
        )


def create_draft(client: GmailDraftClient | None, message: DraftMessage) -> GmailDraftReceipt:
    active = client if client is not None else DisabledGmailDraftClient()
    draft_id = active.create_draft(message)
    return GmailDraftReceipt(status="draft_created", draft_id=str(draft_id))


__all__ = [
    "GmailDraftsDisabled",
    "GmailDraftError",
    "DraftMessage",
    "GmailDraftReceipt",
    "GmailDraftClient",
    "DisabledGmailDraftClient",
    "create_draft",
]

"""Phase 13 tests for contact intake, cited research, and the Gmail boundary.

Refactored from career-voyage tests/test_contacts.py + test_verified_outreach.py
into a focused, dependency-free suite over the destination modules.
Hermetic: temp CSVs and fake providers only. No network, no credentials.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agents.contact_research import (
    ContactResearchError,
    candidate_from_fields,
    contacts_from_csv,
    provider_allowed,
    reject_blocked_provider,
)
from etl.contact_import import import_contacts_csv
from etl.staffspy_import import import_staffspy_csv
from notifications.gmail_drafts import (
    DisabledGmailDraftClient,
    DraftMessage,
    GmailDraftClient,
    GmailDraftsDisabled,
    create_draft,
)


def _csv(tmp: str, name: str, header: str, row: str) -> Path:
    path = Path(tmp) / name
    path.write_text(header + "\n" + row + "\n", encoding="utf-8")
    return path


class ContactIntakeTests(unittest.TestCase):
    def test_manual_csv_import_keeps_source_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _csv(tmp, "contacts.csv", "company_name,name,title,email,linkedin_url",
                       "Acme,Jane Recruiter,Talent Partner,jane@acme.com,https://linkedin.com/in/jane")
            records = import_contacts_csv(path)
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record.company_name, "Acme")
        self.assertEqual(record.email, "jane@acme.com")  # copied, not generated
        self.assertEqual(record.source_records[0].source_type, "manual_csv")

    def test_staffspy_csv_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _csv(tmp, "staff.csv", "company,name,email", "Beta,Joe,joe@beta.com")
            records = import_staffspy_csv(path, default_company="Beta")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].company_name, "Beta")
        self.assertEqual(records[0].email, "joe@beta.com")


class CitedResearchTests(unittest.TestCase):
    def test_contacts_from_csv_are_cited_and_uncertain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _csv(tmp, "contacts.csv", "company_name,name,title,email",
                       "Acme,Jane,Talent Partner,jane@acme.com")
            candidates = contacts_from_csv(path, workflow_id="wf-1")
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertTrue(candidate.citations)
        self.assertFalse(candidate.email_verified)  # never inferred
        self.assertEqual(candidate.email, "jane@acme.com")

    def test_candidate_without_name_is_uncertain(self) -> None:
        candidate = candidate_from_fields(company="Acme", source_type="manual_csv")
        self.assertTrue(candidate.uncertain)
        self.assertFalse(candidate.email_verified)

    def test_apollo_live_sourcing_is_blocked(self) -> None:
        self.assertFalse(provider_allowed("apollo"))
        with self.assertRaises(ContactResearchError):
            reject_blocked_provider("apollo")
        self.assertTrue(provider_allowed("manual_csv"))


class _FakeGmailClient(GmailDraftClient):
    def __init__(self) -> None:
        self.created: list[DraftMessage] = []
        self.sent = 0

    def create_draft(self, message: DraftMessage) -> str:
        self.created.append(message)
        return "draft-123"


class GmailBoundaryTests(unittest.TestCase):
    def test_drafting_is_disabled_by_default(self) -> None:
        with self.assertRaises(GmailDraftsDisabled):
            create_draft(None, DraftMessage(recipient="a@b.com", subject="Hi", body="Hello"))

    def test_injected_client_creates_draft_and_never_sends(self) -> None:
        client = _FakeGmailClient()
        receipt = create_draft(client, DraftMessage(recipient="a@b.com", subject="Hi", body="Hello"))
        self.assertEqual(receipt.status, "draft_created")
        self.assertEqual(receipt.draft_id, "draft-123")
        self.assertEqual(len(client.created), 1)
        self.assertEqual(client.sent, 0)
        self.assertFalse(hasattr(client, "send"))  # no send path exists

    def test_disabled_client_raises(self) -> None:
        with self.assertRaises(GmailDraftsDisabled):
            DisabledGmailDraftClient().create_draft(DraftMessage())


if __name__ == "__main__":
    unittest.main()

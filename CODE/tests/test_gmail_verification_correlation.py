"""Gmail verification-message classification + recipient correlation unit tests.

Mocked reader only; no network, no OAuth. Extends test_gmail_otp without
touching its fixtures.
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.notifications.gmail_otp import (  # noqa: E402
    GmailOtpNotFound,
    _allowed_sender,
    _application_hints,
    _message_matches_job,
    classify_verification_message,
    find_verification_link,
)


class _Reader:
    def __init__(self, messages: list[dict], senders: tuple[str, ...] = ("myworkday.com",)) -> None:
        self.messages = messages
        self.allowed_senders = senders
        self.calls: list[tuple[str, int]] = []

    def search(self, query: str, n: int):
        self.calls.append((query, n))
        return self.messages


class ClassifyTest(unittest.TestCase):
    def test_otp_code_detected(self) -> None:
        self.assertEqual(classify_verification_message({
            "subject": "Your Workday verification code",
            "body": "Your verification code is 482913. It expires soon.",
        }), "otp_code")

    def test_link_detected(self) -> None:
        self.assertEqual(classify_verification_message({
            "subject": "Confirm your email",
            "body": "Welcome! Activate your account: https://sso.material.com/verify?token=abc",
        }), "email_link")

    def test_both_detected(self) -> None:
        self.assertEqual(classify_verification_message({
            "subject": "Verify",
            "body": "Code 552211 or click https://materialocal.com/activate/x",
        }), "both")

    def test_unrelated_mail_is_neither(self) -> None:
        self.assertEqual(classify_verification_message({
            "subject": "50% off widgets",
            "body": "Buy now at https://shop.example.com/sale",
        }), "neither")


class CorrelationTest(unittest.TestCase):
    URL = "https://material.wd1.myworkdayjobs.com/Material_External_Career_Site/job/x"
    RECIPIENT = "morgan@example.com"

    def test_unique_matching_link_returned(self) -> None:
        reader = _Reader([{
            "sender": "no-reply@myworkday.com",
            "to": self.RECIPIENT,
            "subject": "Activate your Material Workday account",
            "body": "Welcome — verify your email: https://material.wd1.myworkdayjobs.com/verify?u=1",
        }])
        link = find_verification_link(reader, application_url=self.URL, company="Material",
                                      recipient_hint=self.RECIPIENT)
        self.assertIn("verify", link)

    def test_unmatched_recipient_is_skipped(self) -> None:
        reader = _Reader([{
            "sender": "no-reply@myworkday.com",
            "to": "other@example.com",
            "subject": "Activate your Material Workday account",
            "body": "verify: https://material.wd1.myworkdayjobs.com/verify?u=1",
        }])
        with self.assertRaises(GmailOtpNotFound):
            find_verification_link(reader, application_url=self.URL, company="Material",
                                   recipient_hint=self.RECIPIENT)

    def test_non_allowlisted_sender_is_refused(self) -> None:
        reader = _Reader([{
            "sender": "phish@evil.example",
            "to": self.RECIPIENT,
            "subject": "Activate your Material account",
            "body": "verify: https://material.wd1.myworkdayjobs.com/verify?u=1",
        }], senders=("myworkday.com",))
        with self.assertRaises(GmailOtpNotFound):
            find_verification_link(reader, application_url=self.URL, company="Material",
                                   recipient_hint=self.RECIPIENT)

    def test_two_candidate_links_are_ambiguous(self) -> None:
        reader = _Reader([{
            "sender": "no-reply@myworkday.com",
            "to": self.RECIPIENT,
            "subject": "Activate",
            "body": "verify: https://a.material.com/verify?u=1 and https://b.material.com/verify?u=2",
        }])
        with self.assertRaises(GmailOtpNotFound):
            find_verification_link(reader, application_url=self.URL, company="Material",
                                   recipient_hint=self.RECIPIENT)

    def test_company_hint_correlation(self) -> None:
        hints = _application_hints(self.URL, "Material Security")
        self.assertTrue(any("material" in h for h in hints))
        msg = {"subject": "Workday account", "body": "Material Security invited you…", "to": self.RECIPIENT}
        self.assertTrue(_message_matches_job(msg, hints))
        self.assertTrue(_allowed_sender("no-reply@myworkday.com", ("myworkday.com",)))
        self.assertFalse(_allowed_sender("no-reply@myworkday.com", ("priceline.com",)))


if __name__ == "__main__":
    unittest.main()

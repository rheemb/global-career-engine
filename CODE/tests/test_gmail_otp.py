from __future__ import annotations

import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agents.application_browser import NeedsInputForField
from workflow.browser_models import BrowserField, PageState
from workflow.application_preparation import _OtpAwareAnswerProvider
from notifications.gmail_otp import GmailOtpNotFound, GmailOtpReader


class GmailOtpReaderTests(unittest.TestCase):
    def test_otp_code_is_intercepted_before_durable_answer_provider(self) -> None:
        base_provider = Mock(side_effect=AssertionError("OTP must not reach the durable answer provider"))
        otp_reader = Mock()
        otp_reader.find_code.return_value = "483920"
        provider = _OtpAwareAnswerProvider(
            base_provider,
            otp_reader,
            application_url="https://careers.acme.com/jobs/123",
            company="Acme",
        )

        answer = provider(BrowserField(field_id="otp", label="Verification code", control="textbox"), PageState())

        self.assertEqual(answer, "483920")
        base_provider.assert_not_called()

    def test_missing_otp_is_not_sent_to_durable_answer_provider(self) -> None:
        base_provider = Mock(side_effect=AssertionError("OTP must not reach the durable answer provider"))
        provider = _OtpAwareAnswerProvider(
            base_provider,
            None,
            application_url="https://careers.acme.com/jobs/123",
            company="Acme",
        )
        with self.assertRaises(NeedsInputForField):
            provider(BrowserField(field_id="otp", label="One-time passcode", control="textbox"), PageState())
        base_provider.assert_not_called()

    def test_returns_one_recent_code_from_an_allowlisted_job_message(self) -> None:
        calls: list[tuple[str, int]] = []

        def search(query: str, limit: int) -> list[dict[str, str]]:
            calls.append((query, limit))
            return [{
                "sender": "Acme Hiring <no-reply@jobs.acme.com>",
                "subject": "Acme verification code",
                "body": "Your verification code is 483920. It expires soon.",
            }]

        reader = GmailOtpReader(search=search, allowed_senders=("jobs.acme.com",))
        self.assertEqual(
            reader.find_code(application_url="https://careers.acme.com/jobs/123", company="Acme"),
            "483920",
        )
        self.assertIn("newer_than:10m", calls[0][0])
        self.assertLessEqual(calls[0][1], 20)

    def test_rejects_messages_from_non_allowlisted_senders(self) -> None:
        reader = GmailOtpReader(
            search=lambda *_: [{
                "sender": "Acme <attacker@example.net>",
                "subject": "Acme verification code",
                "body": "Your verification code is 483920.",
            }],
            allowed_senders=("jobs.acme.com",),
        )
        with self.assertRaises(GmailOtpNotFound):
            reader.find_code(application_url="https://careers.acme.com/jobs/123", company="Acme")

    def test_rejects_code_unrelated_to_active_job(self) -> None:
        reader = GmailOtpReader(
            search=lambda *_: [{
                "sender": "Acme <no-reply@jobs.acme.com>",
                "subject": "Acme verification code",
                "body": "Your verification code is 483920.",
            }],
            allowed_senders=("jobs.acme.com",),
        )
        with self.assertRaises(GmailOtpNotFound):
            reader.find_code(application_url="https://careers.other-company.com/jobs/123", company="Other Company")

    def test_ambiguous_codes_are_not_returned(self) -> None:
        reader = GmailOtpReader(
            search=lambda *_: [
                {"sender": "Acme <no-reply@jobs.acme.com>", "subject": "Acme security code", "body": "Your security code is 483920."},
                {"sender": "Acme <no-reply@jobs.acme.com>", "subject": "Acme verification code", "body": "Your verification code is 774411."},
            ],
            allowed_senders=("jobs.acme.com",),
        )
        with self.assertRaises(GmailOtpNotFound):
            reader.find_code(application_url="https://careers.acme.com/jobs/123", company="Acme")

    def test_no_application_or_company_hint_is_an_error_without_search(self) -> None:
        search = Mock()
        reader = GmailOtpReader(search=search, allowed_senders=("jobs.acme.com",))
        with self.assertRaisesRegex(GmailOtpNotFound, "no safe email-matching hint"):
            reader.find_code(application_url="", company="")
        search.assert_not_called()

    def test_no_matching_email_raises_not_found(self) -> None:
        reader = GmailOtpReader(search=lambda *_: [], allowed_senders=("jobs.acme.com",))
        with self.assertRaises(GmailOtpNotFound):
            reader.find_code(application_url="https://careers.acme.com", company="Acme")

    def test_invalid_candidate_strings_are_ignored(self) -> None:
        reader = GmailOtpReader(
            search=lambda *_: [{
                "sender": "Acme <no-reply@jobs.acme.com>",
                "subject": "Acme verification code",
                "body": "Your verification code is pending. Ref: ABCDEF. Code: 123.",
            }],
            allowed_senders=("jobs.acme.com",),
        )
        with self.assertRaises(GmailOtpNotFound):
            reader.find_code(application_url="https://careers.acme.com", company="Acme")

    def test_max_results_is_clamped_and_results_are_capped(self) -> None:
        calls: list[tuple[str, int]] = []

        def search(query: str, limit: int) -> list[dict[str, str]]:
            calls.append((query, limit))
            return [{
                "sender": "Acme <no-reply@jobs.acme.com>",
                "subject": "Acme verification code",
                "body": "Your verification code is 483920.",
            }]

        reader = GmailOtpReader(search=search, allowed_senders=("jobs.acme.com",), max_results=500)
        self.assertEqual(reader.find_code(application_url="https://careers.acme.com", company="Acme"), "483920")
        self.assertEqual(calls[0][1], 20)

    def test_search_exception_does_not_expose_body_or_otp(self) -> None:
        secret = "BODY-SECRET 483920"

        def fail(*_args):
            raise RuntimeError(secret)

        reader = GmailOtpReader(search=fail, allowed_senders=("jobs.acme.com",))
        with self.assertRaises(GmailOtpNotFound) as caught:
            reader.find_code(application_url="https://careers.acme.com", company="Acme")
        self.assertNotIn(secret, str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)

    def _install_google_gmail_fakes(self, *, get_credentials: Mock, build_service: Mock, tool_cls: type) -> None:
        modules = {
            "langchain_google_community": types.ModuleType("langchain_google_community"),
            "langchain_google_community.gmail": types.ModuleType("langchain_google_community.gmail"),
            "langchain_google_community.gmail.search": types.ModuleType("langchain_google_community.gmail.search"),
            "langchain_google_community.gmail.utils": types.ModuleType("langchain_google_community.gmail.utils"),
        }
        modules["langchain_google_community.gmail.search"].GmailSearch = tool_cls
        modules["langchain_google_community.gmail.utils"].get_google_credentials = get_credentials
        modules["langchain_google_community.gmail.utils"].build_gmail_service = build_service
        patcher = patch.dict(sys.modules, modules)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_from_env_uses_new_search_helpers_readonly_scope_only(self) -> None:
        from notifications.gmail_otp import GMAIL_READONLY_SCOPE

        with tempfile.TemporaryDirectory() as tmp:
            client = Path(tmp) / "client.json"
            token = Path(tmp) / "token.json"
            client.touch()
            token.touch()
            credentials = object()
            service = object()
            get_credentials = Mock(return_value=credentials)
            build_service = Mock(return_value=service)
            instances = []

            class SearchTool:
                def __init__(self, *, api_resource):
                    self.api_resource = api_resource
                    instances.append(self)

                def invoke(self, payload):
                    self.payload = payload
                    return []

            self._install_google_gmail_fakes(
                get_credentials=get_credentials,
                build_service=build_service,
                tool_cls=SearchTool,
            )
            env = {
                "GCE_GMAIL_CLIENT_SECRETS_FILE": str(client),
                "GCE_GMAIL_TOKEN_FILE": str(token),
                "GCE_GMAIL_OTP_ALLOWED_SENDERS": "jobs.acme.com",
            }
            with patch.dict(os.environ, env, clear=False), patch(
                "notifications.gmail_otp.is_synced_or_project_path", return_value=False
            ):
                reader = GmailOtpReader.from_env()
                self.assertEqual(reader.search("newer_than:10m subject:verification", 7), [])

            get_credentials.assert_called_once_with(
                token_file=str(token),
                client_secrets_file=str(client),
                scopes=[GMAIL_READONLY_SCOPE],
            )
            build_service.assert_called_once_with(credentials=credentials, scopes=[GMAIL_READONLY_SCOPE])
            self.assertEqual(reader.allowed_senders, ("jobs.acme.com",))
            self.assertEqual(instances[0].api_resource, service)
            self.assertEqual(instances[0].payload, {"query": "newer_than:10m subject:verification", "max_results": 7})
            # Only GmailSearch is constructed; no toolkit with send/draft tools.
            self.assertIsNotNone(reader.search)

    def test_authorize_uses_readonly_scope_and_preserves_cli_public_api(self) -> None:
        from notifications.gmail_otp import GMAIL_READONLY_SCOPE, authorize_gmail_from_env, main

        with tempfile.TemporaryDirectory() as tmp:
            client = Path(tmp) / "client.json"
            token = Path(tmp) / "nested" / "token.json"
            client.touch()
            get_credentials = Mock()
            self._install_google_gmail_fakes(
                get_credentials=get_credentials,
                build_service=Mock(),
                tool_cls=type("SearchTool", (), {}),
            )
            with patch.dict(os.environ, {
                "GCE_GMAIL_CLIENT_SECRETS_FILE": str(client),
                "GCE_GMAIL_TOKEN_FILE": str(token),
            }, clear=False), patch("notifications.gmail_otp.is_synced_or_project_path", return_value=False):
                self.assertEqual(authorize_gmail_from_env(), token)
                self.assertEqual(main(["auth"]), 0)
            self.assertEqual(get_credentials.call_count, 2)
            self.assertEqual(get_credentials.call_args.kwargs["scopes"], [GMAIL_READONLY_SCOPE])

    def test_google_gmail_search_error_is_safe_when_configuration_missing(self) -> None:
        with patch.dict("os.environ", {
            "GCE_GMAIL_CLIENT_SECRETS_FILE": "",
            "GCE_GMAIL_TOKEN_FILE": "",
            "GCE_GMAIL_OTP_ALLOWED_SENDERS": "",
        }, clear=False):
            with self.assertRaisesRegex(RuntimeError, "GCE_GMAIL_OTP_ALLOWED_SENDERS"):
                GmailOtpReader.from_env()

    def test_oauth_file_configuration_errors_are_safe_and_descriptive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = Path(tmp) / "client.json"
            token = Path(tmp) / "token.json"
            env = {
                "GCE_GMAIL_CLIENT_SECRETS_FILE": str(client),
                "GCE_GMAIL_TOKEN_FILE": str(token),
                "GCE_GMAIL_OTP_ALLOWED_SENDERS": "jobs.acme.com",
            }
            with patch.dict(os.environ, env, clear=False):
                with self.assertRaisesRegex(RuntimeError, "CLIENT_SECRETS_FILE"):
                    GmailOtpReader.from_env()
                client.touch()
                with self.assertRaisesRegex(RuntimeError, "not authorized yet"):
                    GmailOtpReader.from_env()
                token.touch()
                with patch("notifications.gmail_otp.is_synced_or_project_path", return_value=True):
                    with self.assertRaisesRegex(RuntimeError, "outside the repository"):
                        GmailOtpReader.from_env()

    def test_parses_langchain_tool_json_output(self) -> None:
        reader = GmailOtpReader(
            search=lambda *_: json.dumps([{
                "sender": "Acme <no-reply@jobs.acme.com>",
                "subject": "Acme security code",
                "body": "Your security code is 483920.",
            }]),
            allowed_senders=("no-reply@jobs.acme.com",),
        )
        self.assertEqual(reader.find_code(application_url="https://careers.acme.com", company="Acme"), "483920")



class ActivationFreshnessTests(unittest.TestCase):
    """Plan 7: an activation mail must be dated after the recorded creation submit."""

    ANCHOR = 1_800_000_000.0  # epoch seconds of the creation submit

    def _reader(self, *messages):
        class Reader:
            allowed_senders = ("noreply@workday.com",)

            def __init__(self):
                self.queries = []

            def search(self, query, n):
                self.queries.append(query)
                return json.dumps(list(messages))

        return Reader()

    def _message(self, when, token="abc"):
        from datetime import datetime, timezone

        message = {
            "sender": "Workday <noreply@workday.com>",
            "subject": "Activate your account",
            "body": f"Activate here: https://myworkday.com/activate?token={token}",
        }
        if when is not None:
            message["date"] = datetime.fromtimestamp(when, tz=timezone.utc).isoformat()
        return message

    def _find(self, reader):
        from notifications.gmail_otp import find_activation_link

        return find_activation_link(
            reader, application_url="https://myworkday.com/jobs/123", company="myworkday", not_before=self.ANCHOR,
        )

    def test_mail_after_the_creation_submit_is_accepted(self) -> None:
        self.assertEqual(self._find(self._reader(self._message(self.ANCHOR + 120))), "https://myworkday.com/activate?token=abc")

    def test_mail_sent_before_the_creation_submit_is_ignored(self) -> None:
        with self.assertRaises(GmailOtpNotFound):
            self._find(self._reader(self._message(self.ANCHOR - 3600)))

    def test_clock_skew_within_a_minute_is_tolerated(self) -> None:
        self.assertEqual(self._find(self._reader(self._message(self.ANCHOR - 30))), "https://myworkday.com/activate?token=abc")

    def test_freshness_is_a_server_side_receipt_filter_in_the_query(self) -> None:
        # GmailSearch results carry no date field, so the after: filter in the query is the guarantee.
        reader = self._reader(self._message(None))
        self.assertEqual(self._find(reader), "https://myworkday.com/activate?token=abc")
        self.assertIn(f"after:{int(self.ANCHOR - 60)}", reader.queries[0])

    def test_no_anchor_means_no_after_filter(self) -> None:
        from notifications.gmail_otp import find_activation_link

        reader = self._reader(self._message(None))
        find_activation_link(reader, application_url="https://myworkday.com/jobs/123", company="myworkday")
        self.assertNotIn("after:", reader.queries[0])

    def test_a_stale_duplicate_does_not_make_the_fresh_link_ambiguous(self) -> None:
        reader = self._reader(self._message(self.ANCHOR - 3600, token="old"), self._message(self.ANCHOR + 60, token="new"))
        self.assertEqual(self._find(reader), "https://myworkday.com/activate?token=new")


if __name__ == "__main__":
    unittest.main()

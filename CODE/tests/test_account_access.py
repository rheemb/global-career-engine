"""Account-access decision table and durable creation-attempt log (no browser)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from src.workflow.account_access import (
    AccountKnowledge,
    Route,
    decide_route,
    registration_knowledge,
    registration_refusal,
)
from src.workflow.account_attempts import AttemptLog, main
from src.workflow.apply_session import tenant_key


class DecisionTableTests(unittest.TestCase):
    def test_application_visible_is_the_checkpoint(self) -> None:
        self.assertIs(decide_route(AccountKnowledge.UNKNOWN, "application"), Route.CHECKPOINT)

    def test_loading_waits_and_verification_routes_to_verification(self) -> None:
        self.assertIs(decide_route(AccountKnowledge.UNKNOWN, "loading"), Route.WAIT)
        self.assertIs(decide_route(AccountKnowledge.VERIFICATION_PENDING, "verification"), Route.VERIFY)

    def test_existing_account_signs_in_and_never_registers(self) -> None:
        self.assertIs(decide_route(AccountKnowledge.OPERATOR_REPORTS_EXISTING, "sign_in"), Route.SIGN_IN)
        self.assertIs(decide_route(AccountKnowledge.OPERATOR_REPORTS_EXISTING, "create_account"), Route.SELECT_SIGN_IN)

    def test_no_account_with_sign_in_wall_opens_registration_for_inspection(self) -> None:
        self.assertIs(decide_route(AccountKnowledge.OPERATOR_REPORTS_NO_ACCOUNT, "sign_in"), Route.OPEN_REGISTRATION)

    def test_no_account_with_explicit_signup_form_registers_only_when_authorized(self) -> None:
        self.assertIs(decide_route(AccountKnowledge.OPERATOR_REPORTS_NO_ACCOUNT, "create_account"), Route.REGISTER)

    def test_unknown_account_with_signup_form_asks_for_permission_first(self) -> None:
        self.assertIs(decide_route(AccountKnowledge.UNKNOWN, "create_account"), Route.STOP_NEEDS_PERMISSION)

    def test_wrong_password_never_switches_to_registration(self) -> None:
        self.assertIs(decide_route(AccountKnowledge.OPERATOR_REPORTS_NO_ACCOUNT, "wrong_password"), Route.STOP_OPERATOR_CORRECTION)

    def test_account_exists_never_registers_again(self) -> None:
        self.assertIs(decide_route(AccountKnowledge.OPERATOR_REPORTS_NO_ACCOUNT, "account_exists"), Route.SIGN_IN)

    def test_account_not_found_allows_registration_only_for_unknown_or_no_account(self) -> None:
        self.assertIs(decide_route(AccountKnowledge.OPERATOR_REPORTS_NO_ACCOUNT, "account_not_found"), Route.REGISTER)
        self.assertIs(decide_route(AccountKnowledge.OPERATOR_REPORTS_EXISTING, "account_not_found"), Route.STOP_OPERATOR_CORRECTION)

    def test_lockout_and_captcha_stop_authentication(self) -> None:
        self.assertIs(decide_route(AccountKnowledge.UNKNOWN, "locked"), Route.STOP_LOCKED)
        self.assertIs(decide_route(AccountKnowledge.UNKNOWN, "captcha"), Route.TAKEOVER)

    def test_uncertain_creation_stops_on_every_auth_page(self) -> None:
        for observed in ("sign_in", "create_account", "account_not_found", "account_exists", "verification"):
            with self.subTest(observed=observed):
                self.assertIs(
                    decide_route(AccountKnowledge.CREATION_OUTCOME_UNKNOWN, observed),
                    Route.STOP_UNCERTAIN,
                )

    def test_unrecognised_page_stops_instead_of_guessing(self) -> None:
        self.assertIs(decide_route(AccountKnowledge.UNKNOWN, "something_new"), Route.STOP_UNKNOWN)


class AttemptLogTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.path = Path(self._dir.name) / "account_attempts.jsonl"
        self.log = AttemptLog(self.path)

    def tearDown(self) -> None:
        self._dir.cleanup()

    def test_fresh_tenant_may_create(self) -> None:
        self.assertEqual(self.log.may_create("pax8"), (True, ""))

    def test_submitted_creation_without_outcome_blocks_retries(self) -> None:
        self.log.record("pax8", "create_submitted")
        allowed, reason = self.log.may_create("pax8")
        self.assertFalse(allowed)
        self.assertIn("uncertain", reason)

    def test_the_block_survives_a_new_process(self) -> None:
        self.log.record("pax8", "create_submitted")
        again = AttemptLog(self.path)
        self.assertFalse(again.may_create("pax8")[0])

    def test_confirmed_creation_means_no_further_creation(self) -> None:
        self.log.record("pax8", "create_submitted")
        self.log.record("pax8", "create_confirmed")
        allowed, reason = self.log.may_create("pax8")
        self.assertFalse(allowed)
        self.assertIn("already", reason)

    def test_other_tenants_are_not_affected(self) -> None:
        self.log.record("pax8", "create_submitted")
        self.assertTrue(self.log.may_create("dtn")[0])

    def test_only_an_explicit_operator_reset_reopens_an_uncertain_tenant(self) -> None:
        self.log.record("pax8", "create_submitted")
        self.log.record("pax8", "operator_reset", note="operator verified no account exists")
        self.assertTrue(self.log.may_create("pax8")[0])

    def test_records_hold_no_secret_values(self) -> None:
        self.log.record("pax8", "create_submitted", note="password=hunter2 email=a@b.com")
        text = self.path.read_text(encoding="utf-8")
        self.assertNotIn("hunter2", text)
        self.assertNotIn("a@b.com", text)


class RegistrationKnowledgeTests(unittest.TestCase):
    def test_authorized_fresh_tenant_may_register(self) -> None:
        self.assertIs(
            registration_knowledge(authorized=True, log_state="fresh"),
            AccountKnowledge.REGISTRATION_AUTHORIZED,
        )

    def test_missing_authorization_or_log_is_unknown(self) -> None:
        self.assertIs(registration_knowledge(authorized=False, log_state="fresh"), AccountKnowledge.UNKNOWN)
        self.assertIs(registration_knowledge(authorized=True, log_state="missing"), AccountKnowledge.UNKNOWN)

    def test_log_state_overrides_authorization(self) -> None:
        self.assertIs(
            registration_knowledge(authorized=True, log_state="uncertain"),
            AccountKnowledge.CREATION_OUTCOME_UNKNOWN,
        )
        self.assertIs(
            registration_knowledge(authorized=True, log_state="confirmed"),
            AccountKnowledge.ACCOUNT_CONFIRMED,
        )


class AuthorizedRoutingTests(unittest.TestCase):
    def test_authorized_registration_routes_to_register(self) -> None:
        known = AccountKnowledge.REGISTRATION_AUTHORIZED
        self.assertIs(decide_route(known, "create_account"), Route.REGISTER)
        self.assertIs(decide_route(known, "account_not_found"), Route.REGISTER)
        self.assertIs(decide_route(known, "sign_in"), Route.SIGN_IN)

    def test_unauthorized_not_found_stops_for_permission(self) -> None:
        self.assertIs(decide_route(AccountKnowledge.UNKNOWN, "account_not_found"), Route.STOP_NEEDS_PERMISSION)

    def test_confirmed_account_is_never_registered_again(self) -> None:
        confirmed = AccountKnowledge.ACCOUNT_CONFIRMED
        self.assertIs(decide_route(confirmed, "create_account"), Route.SELECT_SIGN_IN)
        self.assertIs(decide_route(confirmed, "account_not_found"), Route.STOP_OPERATOR_CORRECTION)


class RefusalReasonTests(unittest.TestCase):
    def test_register_has_no_refusal(self) -> None:
        self.assertEqual(registration_refusal(Route.REGISTER, log_missing=False), "")

    def test_missing_log_is_named_first(self) -> None:
        reason = registration_refusal(Route.STOP_NEEDS_PERMISSION, log_missing=True)
        self.assertIn("attempt log", reason)

    def test_uncertain_and_confirmed_reasons_are_distinct(self) -> None:
        uncertain = registration_refusal(Route.STOP_UNCERTAIN, log_missing=False)
        confirmed = registration_refusal(Route.SELECT_SIGN_IN, log_missing=False)
        self.assertIn("uncertain", uncertain)
        self.assertIn("sign in", confirmed)


class StatusAndOperatorResetTests(unittest.TestCase):
    URL = "https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/Senior-Data-Engineer"

    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.path = Path(self._dir.name) / "account_attempts.jsonl"
        self.log = AttemptLog(self.path)
        self.tenant = tenant_key(self.URL)

    def tearDown(self) -> None:
        self._dir.cleanup()

    def test_status_reports_fresh_uncertain_and_confirmed(self) -> None:
        self.assertEqual(self.log.status(self.tenant), "fresh")
        self.log.record(self.tenant, "create_submitted")
        self.assertEqual(self.log.status(self.tenant), "uncertain")
        self.log.record(self.tenant, "create_confirmed")
        self.assertEqual(self.log.status(self.tenant), "confirmed")

    def test_reset_requires_a_note(self) -> None:
        self.log.record(self.tenant, "create_submitted")
        self.assertEqual(main(["reset", "--url", self.URL, "--note", "  "], log=self.log), 2)
        self.assertEqual(self.log.status(self.tenant), "uncertain")

    def test_reset_with_note_reopens_the_tenant(self) -> None:
        self.log.record(self.tenant, "create_submitted")
        code = main(["reset", "--url", self.URL, "--note", "checked portal: no account exists"], log=self.log)
        self.assertEqual(code, 0)
        self.assertEqual(self.log.status(self.tenant), "fresh")
        self.assertTrue(self.log.may_create(self.tenant)[0])

    def test_status_command_reads_the_tenant_for_a_url(self) -> None:
        self.log.record(self.tenant, "create_submitted")
        self.assertEqual(main(["status", "--url", self.URL], log=self.log), 0)



class AttemptLogAnchorTests(unittest.TestCase):
    def test_last_event_time_is_the_latest_event_for_the_tenant(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = AttemptLog(Path(tmp) / "attempts.jsonl")
            self.assertIsNone(log.last_event_time("t", "create_submitted"))
            log.record("t", "create_submitted")
            first = log.last_event_time("t", "create_submitted")
            log.record("t", "create_submitted")
            second = log.last_event_time("t", "create_submitted")
            self.assertIsNotNone(first)
            self.assertGreaterEqual(second, first)
            self.assertIsNone(log.last_event_time("other", "create_submitted"))
            self.assertIsNone(log.last_event_time("t", "create_confirmed"))


class SignInAttemptLogTests(unittest.TestCase):
    URL = "https://pax8inc.wd12.myworkdayjobs.com/en-US/pax8careers/job/Remote---US/Sr-Software-Engineer_R-102283"

    def test_sign_in_events_are_recorded_and_do_not_change_the_creation_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = AttemptLog(Path(tmp) / "attempts.jsonl")
            tenant = tenant_key(self.URL)
            log.record(tenant, "sign_in_submitted")
            log.record(tenant, "sign_in_not_actuated", "router issued no submit click")
            self.assertEqual(log.status(tenant), "fresh")
            self.assertTrue(log.may_create(tenant)[0])
            self.assertIsNone(log.last_event_time(tenant, "create_submitted"))
            self.assertIsNotNone(log.last_event_time(tenant, "sign_in_submitted"))

    def test_unknown_event_kinds_are_still_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = AttemptLog(Path(tmp) / "attempts.jsonl")
            with self.assertRaises(ValueError):
                log.record(tenant_key(self.URL), "sign_in_password_typed")


class ActivationFailClosedTests(unittest.TestCase):
    URL = "https://pax8inc.wd12.myworkdayjobs.com/en-US/pax8careers/job/Remote---US/Sr-Software-Engineer_R-102283/apply/applyManually"

    def _provider(self):
        from src.workflow.application_preparation import _EmptyAnswerProvider, _OtpAwareAnswerProvider

        return _OtpAwareAnswerProvider(
            _EmptyAnswerProvider(),
            object(),
            application_url=self.URL,
            company="pax8",
            portal_credentials={"email": "operator@example.com"},
        )

    def test_no_recorded_creation_submit_opens_no_link(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            log = AttemptLog(Path(tmp) / "attempts.jsonl")
            bridge = mock.Mock()
            with mock.patch("src.workflow.account_attempts.default_attempt_log", return_value=log), mock.patch(
                "src.notifications.gmail_otp.find_activation_link"
            ) as finder:
                self.assertFalse(self._provider().handle_activation(bridge))
            finder.assert_not_called()
            bridge.navigate.assert_not_called()

    def test_recorded_creation_submit_is_passed_as_the_freshness_anchor(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            log = AttemptLog(Path(tmp) / "attempts.jsonl")
            log.record(tenant_key(self.URL), "create_submitted")
            anchor = log.last_event_time(tenant_key(self.URL), "create_submitted")
            bridge = mock.Mock()
            bridge.navigate.return_value = {"url": "https://pax8inc.wd12.myworkdayjobs.com/activate"}
            with mock.patch("src.workflow.account_attempts.default_attempt_log", return_value=log), mock.patch(
                "src.notifications.gmail_otp.find_activation_link", return_value="https://pax8inc.wd12.myworkdayjobs.com/activate"
            ) as finder:
                self.assertTrue(self._provider().handle_activation(bridge))
            self.assertEqual(finder.call_args.kwargs.get("not_before"), anchor)
            bridge.navigate.assert_called_once()


if __name__ == "__main__":
    unittest.main()

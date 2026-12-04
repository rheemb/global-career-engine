"""The account driver's create step is gated by the durable attempt log."""
from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("create_workday_account", ROOT / "scripts" / "create_workday_account.py")
driver = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
# The driver calls load_dotenv() at import time. Restore the environment afterwards so
# values from a local .env cannot leak into other test modules.
_saved_environ = dict(os.environ)
try:
    _spec.loader.exec_module(driver)
finally:
    os.environ.clear()
    os.environ.update(_saved_environ)

from src.workflow.account_attempts import AttemptLog  # noqa: E402

CREDS = {"email": "candidate@example.com", "password": "Sample-Pass1", "allow_account_creation": "true"}
SENT_TEXT = "Create Account. Please check your email to activate your account."
AMBIGUOUS_TEXT = "Something went wrong. Try again later."


class _FakeBridge:
    def __init__(self, after_submit_text: str) -> None:
        self._after = after_submit_text
        self._submitted = False
        self.clicks: list[str] = []
        self.answers: list[tuple[str, str]] = []

    def list_fields(self):
        return [
            SimpleNamespace(field_id="e", visible=True, input_type="text", label="Email Address",
                            group_label="", name="email", control="textbox"),
            SimpleNamespace(field_id="p", visible=True, input_type="password", label="Password",
                            group_label="", name="password", control="textbox"),
            SimpleNamespace(field_id="v", visible=True, input_type="password", label="Verify New Password",
                            group_label="", name="verify", control="textbox"),
        ]

    def answer_field(self, field_id: str, value: str) -> None:
        self.answers.append((field_id, value))

    def click(self, label: str, exact: bool = False) -> None:
        self.clicks.append(label)
        if label == "Create Account" and self.answers:
            self._submitted = True

    def page_state(self):
        return SimpleNamespace(fingerprint="fp", buttons=["Create Account"])

    def wait_for_change(self, before, timeout_ms: int = 0) -> None:
        return None

    def page_text(self) -> str:
        return self._after if self._submitted else "Create Account form"

    def current_url(self) -> str:
        return "https://example.wd12.myworkdayjobs.com/en-US/x/login"


class CreateStepGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.log = AttemptLog(Path(self._dir.name) / "account_attempts.jsonl")

    def tearDown(self) -> None:
        self._dir.cleanup()

    def test_confirmed_creation_is_recorded_and_not_repeated(self) -> None:
        bridge = _FakeBridge(SENT_TEXT)
        text = driver._create_step(bridge, CREDS, self.log, "pax8")
        self.assertIn("activate", text)
        # The dialog already shows the password pair, so only the final submit is clicked.
        self.assertEqual(bridge.clicks, ["Create Account"])
        self.assertFalse(self.log.may_create("pax8")[0])

        again = _FakeBridge(SENT_TEXT)
        with self.assertRaises(driver._CreationBlocked):
            driver._create_step(again, CREDS, self.log, "pax8")
        self.assertEqual(again.clicks, [])

    def test_ambiguous_submission_stays_uncertain_and_blocks_retry(self) -> None:
        bridge = _FakeBridge(AMBIGUOUS_TEXT)
        driver._create_step(bridge, CREDS, self.log, "pax8")
        allowed, reason = self.log.may_create("pax8")
        self.assertFalse(allowed)
        self.assertIn("uncertain", reason)

        retry = _FakeBridge(AMBIGUOUS_TEXT)
        with self.assertRaises(driver._CreationBlocked):
            driver._create_step(retry, CREDS, self.log, "pax8")
        self.assertEqual(retry.clicks, [])

    def test_unauthorized_credentials_refuse_before_any_click(self) -> None:
        bridge = _FakeBridge(SENT_TEXT)
        unauthorized = {"email": CREDS["email"], "password": CREDS["password"]}
        with self.assertRaises(driver._CreationBlocked) as raised:
            driver._create_step(bridge, unauthorized, self.log, "pax8")
        self.assertIn("not authorized", str(raised.exception))
        self.assertEqual(bridge.clicks, [])
        self.assertFalse(self.log.path.exists() and "create_submitted" in self.log.path.read_text(encoding="utf-8"))

    def test_submit_is_recorded_before_the_final_click(self) -> None:
        events: list[str] = []
        bridge = _FakeBridge(AMBIGUOUS_TEXT)
        original_click = bridge.click

        def recording_click(label: str, exact: bool = False) -> None:
            if label == "Create Account" and bridge.answers:
                events.append("click")
            original_click(label, exact=exact)

        bridge.click = recording_click  # type: ignore[assignment]
        original_record = self.log.record

        def recording_record(tenant: str, event: str, note: str = "") -> None:
            events.append(event)
            original_record(tenant, event, note)

        self.log.record = recording_record  # type: ignore[assignment]
        driver._create_step(bridge, CREDS, self.log, "pax8")
        self.assertEqual(events[-2:], ["create_submitted", "click"])


if __name__ == "__main__":
    unittest.main()

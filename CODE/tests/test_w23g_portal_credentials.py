"""W23g (Rehearsal B form-walk) — the operator's credential file must reach the sign-in wall.

Two designed-but-unwired paths would stall Rehearsal B at the wall even
with `GCE_PORTAL_CREDENTIALS_FILE` present:

1. `worker._application_preparation_from_env` reads the file and then drops
   it — `ApplicationPreparationService(..., portal_credentials=…)` is never
   passed, so the service runs with `{}` (W13's loader tests covered the
   loader, not the wiring).
2. Only `password` is ever consumed (`_OtpAwareAnswerProvider`); the
   documented `email` key (RUNBOOK §1.3 — "the sign-in router only pulls
   values through the credential provider at the moment it fills the wall")
   flows nowhere, and the approved-answer chain has no usable email, so
   `_workday_handle_wall` stops `no email value available`.

Contracts asserted here:
- the built preparation service carries the file's keys (red: `{}`);
- a Workday sign-in wall is crossed using ONLY the provider-injected
  `portal_credentials` email (the approved chain raises for it) → the run
  reaches READY, password never in the trail (red: stops at the wall);
- guard: a file without an `email` key keeps today's honest takeover.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.agents.application_browser import (
    STATUS_READY,
    ApplicationBrowserAgent,
    NeedsInputForField,
)
from src.workflow.browser_bridge import BrowserBridge, BrowserToolError
from src.workflow.browser_models import BrowserField, PageState

WORKDAY_URL = "https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/Senior-Data-Engineer"
PORTAL_EMAIL = "ops-portal@example.com"
PORTAL_PASSWORD = "Synthetic-Fake-Password-42!"


def _field(fid, label, control="textbox", **extra):
    base = {
        "field_id": fid, "label": label, "control": control,
        "required": False, "disabled": False, "readonly": False,
        "visible": True, "value": None, "checked": False,
        "options": [], "frame": "main", "invalid": False,
    }
    base.update(extra)
    return BrowserField(**base)


class _WallTransport:
    """Sign-in wall (email + password + sign-in control) → review page."""

    def __init__(self) -> None:
        self.state = "signform"
        self.values: dict[str, object] = {}
        self.submitted = False

    def _page(self) -> PageState:
        shapes = {
            "signform": (["Sign in"], ["Sign in"], []),
            "review": (["Review your application"], ["Save and submit"], ["Save and submit"]),
        }
        headings, buttons, submit = shapes[self.state]
        return PageState(
            url=WORKDAY_URL,
            headings=headings,
            buttons=buttons,
            submit_buttons=submit,
            blockers=[],
            fingerprint=f"fp_{self.state}",
        )

    def _fields(self) -> list[BrowserField]:
        if self.state == "signform":
            return [
                _field("email", "Email address", "textbox", input_type="email"),
                _field("password", "Password", "textbox", input_type="password"),
            ]
        return []

    def call(self, tool: str, params: dict) -> dict:
        if tool == "open":
            return {"session_id": "fake", "url": params.get("url", ""), "fingerprint": f"fp_{self.state}"}
        if tool == "page_state":
            return self._page().model_dump()
        if tool == "list_fields":
            return {"fields": [f.model_copy(update={"value": self.values[f.field_id]}).model_dump() if f.field_id in self.values else f.model_dump() for f in self._fields()], "fingerprint": f"fp_{self.state}"}
        if tool == "answer_field":
            self.values[str(params.get("field_id"))] = params.get("value")
            return {"field_id": params.get("field_id"), "control": "textbox", "value_set": params.get("value"), "fingerprint": f"fp_{self.state}"}
        if tool == "click":
            label = str(params.get("label", ""))
            text = " ".join(label.lower().split())
            if "save and submit" in text:
                self.submitted = True
                raise BrowserToolError("submit_not_allowed", "refusing to click final-submission control", details={"ready_for_final_review": True})
            if self.state == "signform" and "sign in" in text:
                if not self.values.get("email") or not self.values.get("password"):
                    raise BrowserToolError("control_not_found", f"button not found: {label}")
                self.state = "review"
                return {"clicked": label, "fingerprint": "fp_review"}
            raise BrowserToolError("control_not_found", f"button not found: {label}")
        if tool == "continue":
            if self.state == "review":
                return {"clicked": None, "ready_for_final_review": True, "submit_buttons": ["Save and submit"], "fingerprint": "fp_review"}
            raise BrowserToolError("no_continue_control", "no continue/next control found")
        if tool == "validation_errors":
            return {"issues": []}
        if tool == "wait_for_change":
            return {"changed": False, "fingerprint": f"fp_{self.state}"}
        if tool == "close":
            return {"closed": True}
        raise BrowserToolError("unknown_tool", tool)


class _ChainDeadProvider:
    """Production shape once wired: password served from the injected file;
    the approved-answer chain has NOTHING (matches the live DB — only the
    Kin drill prose exists, not save-for-future)."""

    handles_verification_blocker = True

    def __init__(self, creds: dict[str, str]) -> None:
        self.portal_credentials = dict(creds)

    def __call__(self, field: BrowserField, state: PageState):
        if str(getattr(field, "input_type", "") or "").lower() == "password":
            return self.portal_credentials["password"]
        raise NeedsInputForField(field, f"no approved answer for field: {field.label}")


class PortalCredentialsWiringTest(unittest.TestCase):
    def test_preparation_service_carries_the_credentials_file(self) -> None:
        from src.db.workflow_store import WorkflowStore
        from src.workflow.worker import _application_preparation_from_env

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "creds.json"
            path.write_text(
                json.dumps({"email": PORTAL_EMAIL, "password": PORTAL_PASSWORD}),
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ,
                {
                    "GCE_ENABLE_APPLICATION_PREP": "1",
                    "GCE_PORTAL_CREDENTIALS_FILE": str(path),
                },
            ):
                os.environ.pop("GCE_GMAIL_OTP_ENABLED", None)
                service = _application_preparation_from_env(WorkflowStore(Path(tmp) / "s.sqlite"))

        self.assertIsNotNone(service)
        # RED pre-fix: the file is read and then dropped → {}.
        self.assertEqual(
            getattr(service, "portal_credentials", None),
            {"email": PORTAL_EMAIL, "password": PORTAL_PASSWORD},
        )


class WallEmailFromCredentialFileTest(unittest.TestCase):
    def _agent(self, creds: dict[str, str], transport: _WallTransport) -> ApplicationBrowserAgent:
        return ApplicationBrowserAgent(
            BrowserBridge(transport=transport), _ChainDeadProvider(creds)
        )

    def test_wall_crosses_with_file_only_email(self) -> None:
        transport = _WallTransport()
        agent = self._agent({"email": PORTAL_EMAIL, "password": PORTAL_PASSWORD}, transport)
        result = agent.prepare(WORKDAY_URL)

        # RED pre-fix: chain raises for email → takeover → NEEDS_INPUT/BLOCKED.
        self.assertEqual(result.status, STATUS_READY, result.reason)
        self.assertEqual(transport.values.get("email"), PORTAL_EMAIL)
        self.assertEqual(transport.values.get("password"), PORTAL_PASSWORD)
        names = [e["event"] for e in result.events]
        self.assertNotIn("takeover_required", names)
        self.assertIn("sign_in_submitted", names)
        # G16: credential values never reach the trail.
        self.assertNotIn(PORTAL_PASSWORD, repr(result.events))

    def test_file_without_email_key_keeps_honest_takeover(self) -> None:
        transport = _WallTransport()
        agent = self._agent({"password": PORTAL_PASSWORD}, transport)
        result = agent.prepare(WORKDAY_URL)

        self.assertNotEqual(result.status, STATUS_READY)
        names = [e["event"] for e in result.events]
        self.assertIn("takeover_required", names)
        self.assertFalse(transport.submitted)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

"""Local fixture matrix for the account-access wall (plan 10, step 5).

One scripted sign-in transport, driven through a table of scenarios. Each row
sets how the page behaves: how long the sign-in panel takes to paint, whether
field ids rotate after the password fill, whether the password value reads
back, whether the modal closes after the fill, and what the page does after
the submit click. Every row asserts the same invariant: at most one credential
submit, and no submit at all when the credentials cannot be read back.
"""

from __future__ import annotations

import unittest

from src.agents.application_browser import STATUS_READY, ApplicationBrowserAgent, NeedsInputForField
from src.workflow.browser_bridge import BrowserBridge, BrowserToolError
from src.workflow.browser_models import BrowserField, PageState

WORKDAY_URL = "https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/Senior-Data-Engineer"
PORTAL_EMAIL = "candidate@example.com"
PORTAL_PASSWORD = "local-test-password"


def _field(fid: str, label: str, control: str = "textbox", **extra) -> BrowserField:
    base = {
        "field_id": fid, "label": label, "control": control,
        "required": False, "disabled": False, "readonly": False,
        "visible": True, "value": None, "checked": False,
        "options": [], "frame": "main", "invalid": False,
    }
    base.update(extra)
    return BrowserField(**base)


class _Provider:
    handles_verification_blocker = True

    def __init__(self) -> None:
        self.portal_credentials = {"email": PORTAL_EMAIL, "password": PORTAL_PASSWORD}

    def __call__(self, field: BrowserField, state: PageState):
        if str(getattr(field, "input_type", "") or "").lower() == "password":
            return self.portal_credentials["password"]
        raise NeedsInputForField(field, f"no approved answer for field: {field.label}")


class _SignInMatrixTransport:
    """Entry toggle -> slow sign-in panel -> filled form -> submit -> outcome."""

    def __init__(
        self,
        *,
        delay_waits: int = 0,
        rotate_ids: bool = False,
        password_sticks: bool = True,
        modal_closes_after_fill: bool = False,
        outcome: str = "success",
    ) -> None:
        self.delay_waits = delay_waits
        self.rotate_ids = rotate_ids
        self.password_sticks = password_sticks
        self.modal_closes_after_fill = modal_closes_after_fill
        self.outcome = outcome
        self.state = "entry"
        self.waits = 0
        self.entry_clicks = 0
        self.sign_in_clicks = 0
        self.rotated = False
        self.values: dict[str, str] = {}

    # ids are stable until the password fill re-renders the panel
    def _ids(self) -> dict[str, str]:
        if self.rotated:
            return {"email": "email_r", "password": "password_r", "submit": "submit_r"}
        return {"email": "email", "password": "password", "submit": "submit"}

    def _fields(self) -> list[BrowserField]:
        if self.state != "form":
            return []
        ids = self._ids()
        fields = [
            _field(ids["email"], "Email address", input_type="email"),
            _field(ids["password"], "Password", input_type="password"),
            _field(ids["submit"], "Sign In", control="button", form_scoped=True),
        ]
        out = []
        for f in fields:
            # Base ids are the logical names; the stored value follows the logical name.
            logical = next(k for k, v in ids.items() if v == f.field_id)
            value = self.values.get(logical)
            if logical == "password" and not self.password_sticks:
                value = None  # the typed value does not read back
            out.append(f.model_copy(update={"value": value}) if value is not None else f)
        return out

    def _page(self) -> PageState:
        if self.state == "review":
            return PageState(url=WORKDAY_URL, headings=["Review your application"], buttons=["Save and submit"],
                             submit_buttons=["Save and submit"], blockers=[], fingerprint="fp_review")
        if self.state == "locked":
            return PageState(url=WORKDAY_URL, headings=["Sign In"], buttons=["Sign In", "Forgot Password?"],
                             blockers=["Your account is locked. Try again later."], fingerprint="fp_locked")
        return PageState(url=WORKDAY_URL, headings=["Sign In"], buttons=["Sign In"],
                         blockers=[], fingerprint=f"fp_{self.state}")

    def call(self, tool, params):
        if tool == "open":
            return {"session_id": "fake", "url": WORKDAY_URL, "fingerprint": f"fp_{self.state}"}
        if tool == "page_state":
            return self._page().model_dump()
        if tool == "list_fields":
            return {"fields": [f.model_dump() for f in self._fields()], "fingerprint": f"fp_{self.state}"}
        if tool == "answer_field":
            fid = str(params.get("field_id", ""))
            ids = self._ids()
            logical = next((k for k, v in ids.items() if v == fid), None)
            if logical is None:
                raise BrowserToolError("stale_field", f"element for {fid} disappeared")
            self.values[logical] = str(params.get("value", ""))
            if logical == "password" and self.rotate_ids:
                self.rotated = True  # the panel re-renders once the password is filled
            if logical == "password" and self.modal_closes_after_fill:
                self.state = "entry"  # the dialog collapses before submit
            return {"field_id": fid, "control": "textbox", "value_set": params.get("value"), "fingerprint": f"fp_{self.state}"}
        if tool == "click":
            label = str(params.get("label", ""))
            fid = str(params.get("field_id", "") or "")
            if self.state == "entry" and label == "Sign In":
                self.entry_clicks += 1
                self.state = "panel_pending" if self.delay_waits else "form"
                return {"clicked": "Sign In", "fingerprint": f"fp_{self.state}"}
            if self.state == "form" and fid == self._ids()["submit"]:
                self.sign_in_clicks += 1
                if self.outcome == "success":
                    self.state = "review"
                elif self.outcome == "lockout":
                    self.state = "locked"
                # "ambiguous": nothing changes, the form stays on screen
                return {"clicked": "Sign In", "fingerprint": f"fp_{self.state}"}
            if self.state == "form" and label == "Sign In":
                self.sign_in_clicks += 1
                if self.outcome == "success":
                    self.state = "review"
                elif self.outcome == "lockout":
                    self.state = "locked"
                return {"clicked": "Sign In", "fingerprint": f"fp_{self.state}"}
            raise BrowserToolError("control_not_found", f"button not found: {label}")
        if tool == "wait_for_change":
            if self.state == "panel_pending":
                self.waits += 1
                if self.waits >= self.delay_waits:
                    self.state = "form"
                    return {"changed": True, "fingerprint": "fp_form"}
            return {"changed": False, "fingerprint": f"fp_{self.state}"}
        if tool == "continue":
            if self.state == "review":
                return {"ready_for_final_review": True, "submit_buttons": ["Save and submit"], "fingerprint": "fp_review"}
            raise BrowserToolError("no_continue_control", "no continue control")
        if tool == "validation_errors":
            return {"issues": []}
        if tool == "close":
            return {"closed": True}
        raise BrowserToolError("unknown_tool", tool)


# scenario name -> (transport kwargs, expected status is READY, expected sign-in submits)
SCENARIOS: dict[str, tuple[dict, bool, int]] = {
    "happy_path": ({}, True, 1),
    "slow_panel_paints_after_one_wait": ({"delay_waits": 1}, True, 1),
    "slow_panel_paints_after_several_waits": ({"delay_waits": 3}, True, 1),
    # Bounded polling (plan 8) gives up after its attempts; no extra click, no submit.
    "panel_never_appears_stops_without_a_click": ({"delay_waits": 10**6}, False, 0),
    "ids_rotate_after_password_fill": ({"rotate_ids": True}, True, 1),
    "password_does_not_read_back": ({"password_sticks": False}, False, 0),
    "modal_closes_after_fill": ({"modal_closes_after_fill": True}, False, 0),
    "ambiguous_outcome_after_submit": ({"outcome": "ambiguous"}, False, 1),
    "lockout_after_submit": ({"outcome": "lockout"}, False, 1),
}


class AccountAccessMatrixTest(unittest.TestCase):
    def test_matrix(self) -> None:
        for name, (kwargs, expect_ready, expect_submits) in SCENARIOS.items():
            with self.subTest(scenario=name):
                transport = _SignInMatrixTransport(**kwargs)
                agent = ApplicationBrowserAgent(BrowserBridge(transport=transport), _Provider())
                result = agent.prepare(WORKDAY_URL)
                self.assertLessEqual(transport.sign_in_clicks, 1, "a second credential submit must never happen")
                self.assertEqual(transport.sign_in_clicks, expect_submits, result.reason)
                self.assertEqual(result.status == STATUS_READY, expect_ready, f"{result.status}: {result.reason}")
                if transport.entry_clicks:
                    self.assertEqual(transport.entry_clicks, 1, "the header toggle must not be re-clicked")



class SignInAfterCreationGateTest(unittest.TestCase):
    """Plan 4/6: an uncertain creation blocks sign-in too; a confirmed account may sign in."""

    def _run(self, events):
        import tempfile
        from pathlib import Path

        from src.workflow.account_attempts import AttemptLog
        from src.workflow.apply_session import tenant_key

        with tempfile.TemporaryDirectory() as tmp:
            log = AttemptLog(Path(tmp) / "attempts.jsonl")
            tenant = tenant_key(WORKDAY_URL)
            for event in events:
                log.record(tenant, event)
            transport = _SignInMatrixTransport()
            agent = ApplicationBrowserAgent(
                BrowserBridge(transport=transport), _Provider(), attempt_log=log, attempt_tenant=tenant,
            )
            return transport, agent.prepare(WORKDAY_URL)

    def test_uncertain_creation_blocks_sign_in(self) -> None:
        transport, result = self._run(["create_submitted"])
        self.assertEqual(transport.sign_in_clicks, 0)
        self.assertNotEqual(result.status, STATUS_READY)

    def test_confirmed_account_signs_in_once(self) -> None:
        transport, result = self._run(["create_submitted", "create_confirmed"])
        self.assertEqual(transport.sign_in_clicks, 1)
        self.assertEqual(result.status, STATUS_READY)


if __name__ == "__main__":
    unittest.main()

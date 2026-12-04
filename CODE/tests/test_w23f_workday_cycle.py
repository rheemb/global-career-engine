"""W23f (Q9) Workday sign-in cycle tests — the router must stop for a human, not race the step budget.

The Cvshealth auto-prep run (wf_6e74bd2862e643e7bc60c8af6ecb503a, no
GCE_PORTAL_CREDENTIALS_FILE) cycled sign_in(entry) -> job_description ->
apply_modal -> sign_in -> ... until ``step budget exhausted (25)`` -> FAILED.
Two structural causes, both addressed by cumulative per-state visit counts
that survive navigation (unlike ``_workday_attempts``, which ``prepare()``
clears on every fingerprint change):

1. ``_WORKDAY_ATTEMPT_LIMIT`` can never trip in a multi-page cycle — every
   arrival follows a navigation, so every state is reset to attempt 1;
2. even when the wall limit trips it only *emits* ``takeover_required`` and
   falls through to the generic loop, whose stall detector is likewise
   reset by every page change — the run is structurally guaranteed to burn
   the budget on any cross-page sign-in cycle.

Contracts asserted here:
- the Cvshealth sequence ends BLOCKED + LOGIN_REQUIRED (tape TAKEOVER,
  workflow NEEDS_INPUT — the designed §8.1 B honest stop) *before* budget;
- a non-wall cycle (jd <-> modal) ends NEEDS_INPUT with an honest loop
  reason, not FAILED;
- legitimate revisits below the bound (entry wall -> sign-in form -> review)
  never trip — the guard that keeps the hermetic W13 journey green.
"""

from __future__ import annotations

import unittest

from src.agents.application_browser import (
    STATUS_BLOCKED,
    STATUS_FAILED,
    STATUS_NEEDS_INPUT,
    STATUS_READY,
    ApplicationBrowserAgent,
    NeedsInputForField,
)
from src.workflow.browser_bridge import BrowserBridge, BrowserToolError
from src.workflow.browser_models import BrowserField, PageState

WORKDAY_URL = "https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/Senior-Data-Engineer"
EMAIL = "morgan@example.com"
PASSWORD = "Synthetic-Fake-Password-42!"


def _field(fid, label, control="textbox", **extra):
    base = {
        "field_id": fid, "label": label, "control": control,
        "required": False, "disabled": False, "readonly": False,
        "visible": True, "value": None, "checked": False,
        "options": [], "frame": "main", "invalid": False,
    }
    base.update(extra)
    return BrowserField(**base)


class _CycleTransport:
    """Hermetic Workday tenant that bounces back like the live CVS run.

    ``cycle`` mode mirrors the Cvshealth tape:
      hdr (entry-only sign-in) -> jd -> modal -> hdr -> ...
    ``entry_loop`` mode has no sign-in wall at all: jd <-> modal.
    ``happy`` mode walks hdr -> sign-in form -> review (legit double visit).
    """

    def __init__(self, mode: str = "cycle") -> None:
        self.mode = mode
        self.state = "hdr" if mode in {"cycle", "happy"} else "jd"
        self.values: dict[str, object] = {}
        self.submitted = False
        self.closed = False
        self.calls: list[tuple[str, dict]] = []

    def _page(self) -> PageState:
        shapes = {
            "hdr": (["Sign in to apply"], ["Sign In"], []),
            "jd": (["Senior Data Engineer"], ["Apply"], []),
            "modal": (["Apply for this job"], ["Apply with my resume", "Apply manually"], []),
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
        self.calls.append((tool, dict(params)))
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
            if self.state == "hdr" and "sign in" in text:
                # The CVS bounce: the entry click lands back on the job page.
                # In happy mode it opens the real sign-in form instead (the
                # legitimate second visit to the same classified state).
                self.state = "signform" if self.mode == "happy" else "jd"
                return {"clicked": label, "fingerprint": f"fp_{self.state}"}
            if self.state == "signform" and "sign in" in text:
                if not self.values.get("email") or not self.values.get("password"):
                    raise BrowserToolError("control_not_found", f"button not found: {label}")
                self.state = "review"
                return {"clicked": label, "fingerprint": "fp_review"}
            if self.state == "jd" and text == "apply":
                self.state = "modal"
                return {"clicked": label, "fingerprint": "fp_modal"}
            if self.state == "modal" and ("apply with" in text or "apply manually" in text):
                # Current router policy selects Apply Manually when offered;
                # both modal choices enter the same account/wizard transition
                # in this cycle fixture.
                self.state = "hdr" if self.mode == "cycle" else "jd"
                return {"clicked": label, "fingerprint": f"fp_{self.state}"}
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
            self.closed = True
            return {"closed": True}
        raise BrowserToolError("unknown_tool", tool)


class _Provider:
    handles_verification_blocker = True

    def __call__(self, field: BrowserField, state: PageState):
        if str(field.input_type or "").lower() == "password":
            return PASSWORD
        text = " ".join([field.label, field.group_label or "", field.name or ""]).lower()
        if "email" in text:
            return EMAIL
        raise NeedsInputForField(field, f"no approved answer for field: {field.label}")


def _agent(transport: _CycleTransport) -> ApplicationBrowserAgent:
    return ApplicationBrowserAgent(BrowserBridge(transport=transport), _Provider())


class SignInCycleStopTest(unittest.TestCase):
    def test_cvshealth_cycle_stops_takeover_before_the_step_budget(self) -> None:
        transport = _CycleTransport("cycle")
        result = _agent(transport).prepare(WORKDAY_URL)

        # RED pre-fix: FAILED — step budget exhausted (25).
        self.assertNotIn("step budget exhausted", str(result.reason or ""))
        self.assertNotEqual(result.status, STATUS_FAILED)
        # The designed §8.1 B honest stop: BLOCKED + LOGIN_REQUIRED →
        # tape TAKEOVER, workflow NEEDS_INPUT (application_preparation mapping).
        self.assertEqual(result.status, STATUS_BLOCKED, result.reason)
        self.assertEqual(result.blocker, "LOGIN_REQUIRED")
        self.assertIn("sign-in wall", str(result.reason or ""))
        names = [e["event"] for e in result.events]
        self.assertIn("takeover_required", names)
        takeover = result.events[names.index("takeover_required")]
        self.assertIn("sign-in wall", str(takeover.get("reason") or ""))
        # Stopped for a human well before the budget ran out.
        self.assertLess(result.steps, 25)
        # The loop was cut on the third sign-in visit, mid-cycle.
        self.assertFalse(transport.submitted)

    def test_non_wall_cycle_stops_needs_input_not_failed(self) -> None:
        transport = _CycleTransport("entry_loop")
        result = _agent(transport).prepare(WORKDAY_URL)

        self.assertNotIn("step budget exhausted", str(result.reason or ""))
        self.assertEqual(result.status, STATUS_NEEDS_INPUT, result.reason)
        self.assertIn("loop", str(result.reason or ""))
        self.assertLess(result.steps, 25)

    def test_legitimate_signin_twice_does_not_trip(self) -> None:
        # Entry wall -> sign-in form (same state value, second visit) -> review.
        # Two visits are under the bound: the W13 journey contract stays green.
        transport = _CycleTransport("happy")
        result = _agent(transport).prepare(WORKDAY_URL)

        self.assertEqual(result.status, STATUS_READY, result.reason)
        self.assertNotIn("takeover_required", [e["event"] for e in result.events])
        self.assertEqual(transport.values.get("email"), EMAIL)
        self.assertEqual(transport.values.get("password"), PASSWORD)
        self.assertFalse(transport.submitted)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

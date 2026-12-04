"""W23g — the Workday router must wait for navigation after its clicks (live GE evidence).

Rehearsal B on GE Aerospace (wf_bc542ca5…): the wall was filled from the
credential file and submitted, but the ENTIRE post-submit sequence
(sign_in → job_description → apply_modal → sign_in ×3 → cycle trip) ran in
~1 second — real Workday navigation cannot complete that fast. The router
returns True right after `bridge.click(...)` and the next step re-observes
WHILE THE NAVIGATION IS STILL IN FLIGHT, so it classifies stale DOM, counts
visits against the wrong page, and trips the W23f cycle stop prematurely.

The generic loop already waits (`wait_for_change`) after every successful
`continue_` click (W6 G15); the router never did. Fix: one bounded
`wait_for_change` after a successful router click (non-fatal on timeout —
the existing honest stops stay the floor).

Contracts asserted here:
- a delayed login transition is observed ONCE (wait applies it) → the run
  reaches READY, the sign-in form is submitted exactly once
  (red: stale re-observation re-fills and trips the cycle stop → BLOCKED);
- guard: a click with no navigation still ends honestly (timeout wait is
  non-fatal — the wall's attempt limit / honest stop still fires).

Plus the two GE-Rehearsal-B defects the live diagnostic (in-process run,
full event capture) isolated after the wait fix landed:
- GE's apply-modal resume choice is **"Autofill with Resume"** — matches
  none of the W13 choice hints, so `pick_choice` found nothing and the
  fallback clicked "Apply Manually" (the silent manual downgrade W2 forbids);
- the page opened by that click was a **chrome-only loading shell**
  (headings `[]`, header buttons only) — classified as an entry-only
  sign-in wall mid-hydration and tripped the cycle stop. The router now
  waits once per fingerprint on chrome-only classified pages before acting
  (wait does not consume a visit).

W23g step-walk defect (live: the seeded-session run stopped 15ms after the
choice click with `NEEDS_INPUT — no continue control and form is not
submittable`): GE's autofill step-1 page renders its **footer last** —
probe timeline: chrome-only at +0.4s, headings + step indicators at +2s,
`Select file`/`Continue` only at +4s. `continue_()` therefore throws
`no_continue_control` on a page that already shows OTHER buttons (step
indicators, "Back to Job Posting"), and `_wait_initial_render` declined the
hydration wait because "controls exist: nothing to wait for" (W23d) — a
dead-end declared while the page was still hydrating. The wait now runs
regardless of unrelated controls: one bounded wait per fingerprint, and an
unchanged page keeps the honest stop (the W23d floor is asserted below).
"""

from __future__ import annotations

import unittest

from src.agents.application_browser import (
    STATUS_NEEDS_INPUT,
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


class _SlowLoginTransport:
    """Sign-in wall whose submit navigates only when the page is *waited* on.

    Mirrors the live GE run: `click` returns immediately (the real page is
    still navigating), `page_state` keeps serving the stale wall until
    `wait_for_change` lands the transition.
    """

    def __init__(self, *, navigates: bool = True) -> None:
        self.state = "signform"
        self.navigates = navigates
        self.pending: str | None = None
        self.values: dict[str, object] = {}
        self.signin_submits = 0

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
                raise BrowserToolError("submit_not_allowed", "refusing to click final-submission control", details={"ready_for_final_review": True})
            if self.state == "signform" and "sign in" in text:
                self.signin_submits += 1
                if self.values.get("email") and self.values.get("password") and self.navigates:
                    self.pending = "review"  # navigation in flight — NOT landed yet
                return {"clicked": label, "fingerprint": "fp_signform"}  # stale fp: still navigating
            raise BrowserToolError("control_not_found", f"button not found: {label}")
        if tool == "continue":
            if self.state == "review":
                return {"clicked": None, "ready_for_final_review": True, "submit_buttons": ["Save and submit"], "fingerprint": "fp_review"}
            raise BrowserToolError("no_continue_control", "no continue/next control found")
        if tool == "validation_errors":
            return {"issues": []}
        if tool == "wait_for_change":
            # The only place the in-flight navigation lands.
            if self.pending:
                self.state = self.pending
                self.pending = None
                return {"changed": True, "fingerprint": f"fp_{self.state}"}
            return {"changed": False, "fingerprint": f"fp_{self.state}"}
        if tool == "close":
            return {"closed": True}
        raise BrowserToolError("unknown_tool", tool)


class _Provider:
    handles_verification_blocker = True

    def __init__(self) -> None:
        self.portal_credentials = {"email": PORTAL_EMAIL, "password": PORTAL_PASSWORD}

    def __call__(self, field: BrowserField, state: PageState):
        if str(getattr(field, "input_type", "") or "").lower() == "password":
            return self.portal_credentials["password"]
        raise NeedsInputForField(field, f"no approved answer for field: {field.label}")


class _AuthResultAfterSecondWait(_SlowLoginTransport):
    def __init__(self):
        super().__init__()
        self.auth_waits = 0

    def call(self, tool, params):
        if tool == 'wait_for_change' and self.pending == 'review':
            self.auth_waits += 1
            if self.auth_waits == 1:
                return {'changed': False, 'fingerprint': 'fp_signform'}
        return super().call(tool, params)


class RouterWaitsForNavigationTest(unittest.TestCase):
    def test_pending_auth_without_validation_waits_for_outcome_once(self) -> None:
        transport = _AuthResultAfterSecondWait()
        result = ApplicationBrowserAgent(BrowserBridge(transport=transport), _Provider()).prepare(WORKDAY_URL)
        self.assertEqual(result.status, STATUS_READY, result.reason)
        self.assertEqual(transport.signin_submits, 1)
        self.assertEqual(transport.auth_waits, 2)

    def test_delayed_login_navigation_is_observed_after_the_click(self) -> None:
        transport = _SlowLoginTransport()
        agent = ApplicationBrowserAgent(BrowserBridge(transport=transport), _Provider())
        result = agent.prepare(WORKDAY_URL)

        # RED pre-fix: stale re-observation → wall visited 3× → cycle trip →
        # BLOCKED/takeover instead of READY.
        self.assertEqual(result.status, STATUS_READY, result.reason)
        # The login was submitted exactly once — no stale re-fill.
        self.assertEqual(transport.signin_submits, 1)
        self.assertEqual(transport.state, "review")

    def test_no_navigation_after_click_still_stops_honestly(self) -> None:
        # Guard: wait_for_change never lands (submit does nothing) — the wait
        # is non-fatal and the wall's bounded stops still end the run honestly
        # (no budget race, no READY).
        transport = _SlowLoginTransport(navigates=False)
        agent = ApplicationBrowserAgent(BrowserBridge(transport=transport), _Provider())
        result = agent.prepare(WORKDAY_URL)

        self.assertNotEqual(result.status, STATUS_READY)
        self.assertNotIn("step budget exhausted", str(result.reason or ""))
        self.assertLess(result.steps, 25)


class GeChoiceAndShellTest(unittest.TestCase):
    """The live GE run's two defects (wf_bc542ca5… Rehearsal B attempt)."""

    GE_MODAL_BUTTONS = ["Close", "Autofill with Resume", "Apply Manually", "Use My Last Application"]

    def test_pick_choice_prefers_manual_application(self) -> None:
        agent = ApplicationBrowserAgent(BrowserBridge(transport=_SlowLoginTransport()), _Provider())
        self.assertEqual(agent._workday_pick_choice(self.GE_MODAL_BUTTONS), "Apply Manually")

    def test_manual_entry_waits_for_signup_before_clicking_header_signin(self) -> None:
        class Transport:
            clicks = 0
            waits = 0
            def call(self, tool, params):
                if tool == 'wait_for_change':
                    self.waits += 1
                    return {'changed': True, 'fingerprint': 'fp_signup'}
                if tool == 'click':
                    self.clicks += 1
                    return {'clicked': 'Sign In', 'fingerprint': 'fp_guest'}
                raise BrowserToolError('unknown_tool', tool)
        from src.agents.application_browser import BrowserPreparation
        transport = Transport()
        agent = ApplicationBrowserAgent(BrowserBridge(transport=transport), _Provider(), current_url=WORKDAY_URL)
        agent._workday_manual_selected = True
        agent._workday_account_creation_authorized = True
        state = PageState(url=WORKDAY_URL + '/apply/applyManually', headings=['Example role'],
                          buttons=['Sign In'], fingerprint='fp_guest')
        preparation = BrowserPreparation(status='FAILED')
        self.assertTrue(agent._workday_route(state, [], preparation))
        self.assertEqual(transport.clicks, 0)
        self.assertEqual(transport.waits, 1)

    def test_chrome_only_shell_waits_for_content_before_acting(self) -> None:
        transport = _GeShellTransport()
        agent = ApplicationBrowserAgent(BrowserBridge(transport=transport), _Provider())
        result = agent.prepare(WORKDAY_URL)

        # RED pre-fix: the loading shell classifies as an entry-only sign-in
        # wall (header button) → the inert control fails / visit counts trip
        # → NEEDS_INPUT instead of the full form-walk.
        self.assertEqual(result.status, STATUS_READY, result.reason)
        names = [e["event"] for e in result.events]
        self.assertIn("router_render_waited", names)
        self.assertEqual(transport.autofill_clicks, 0)
        self.assertEqual(transport.manual_clicks, 1)

    def test_partial_modal_waits_once_for_exact_manual_choice(self) -> None:
        transport = _LateManualModalTransport()
        result = ApplicationBrowserAgent(BrowserBridge(transport=transport), _Provider()).prepare(WORKDAY_URL)
        self.assertEqual(result.status, STATUS_READY, result.reason)
        self.assertEqual(transport.manual_clicks, 1)
        self.assertEqual(transport.autofill_clicks, 0)
        self.assertEqual(transport.modal_waits, 1)

    def test_modal_without_manual_stops_after_bounded_wait(self) -> None:
        transport = _LateManualModalTransport(hydrates=False)
        result = ApplicationBrowserAgent(BrowserBridge(transport=transport), _Provider()).prepare(WORKDAY_URL)
        self.assertNotEqual(result.status, STATUS_READY)
        self.assertEqual(transport.manual_clicks, 0)
        self.assertEqual(transport.autofill_clicks, 0)
        self.assertEqual(transport.modal_waits, 1)


class _GeShellTransport:
    """GE shape: chrome-only shell hydrates → jd → modal with GE's real
    buttons (Autofill with Resume / Apply Manually / Use My Last
    Application) → review. Header 'Sign In' on the shell is inert (content
    not mounted) — clicking it raises control_not_found, as live."""

    def __init__(self) -> None:
        self.state = "shell"
        self.pending: str | None = None
        self.autofill_clicks = 0
        self.manual_clicks = 0

    def _page(self) -> PageState:
        shapes = {
            "shell": ([], ["Decline", "Accept Cookies", "Sign In", "GE Aerospace Careers"]),
            "jd": (["Sr AI Data Engineer", "Job Description"], ["Apply"]),
            "modal": (["Sr AI Data Engineer"], ["Close", "Autofill with Resume", "Apply Manually", "Use My Last Application"]),
            "review": (["Review your application"], ["Save and submit"]),
        }
        headings, buttons = shapes[self.state]
        return PageState(
            url=WORKDAY_URL,
            headings=headings,
            buttons=buttons,
            submit_buttons=["Save and submit"] if self.state == "review" else [],
            blockers=[],
            fingerprint=f"fp_{self.state}",
        )

    def call(self, tool: str, params: dict) -> dict:
        if tool == "open":
            return {"session_id": "fake", "url": params.get("url", ""), "fingerprint": "fp_shell"}
        if tool == "page_state":
            return self._page().model_dump()
        if tool == "list_fields":
            return {"fields": [], "fingerprint": f"fp_{self.state}"}
        if tool == "click":
            label = str(params.get("label", ""))
            text = " ".join(label.lower().split())
            if "save and submit" in text:
                raise BrowserToolError("submit_not_allowed", "refusing to click final-submission control", details={"ready_for_final_review": True})
            if self.state == "shell":
                raise BrowserToolError("control_not_found", f"button not found: {label}")  # content not mounted
            if self.state == "jd" and text == "apply":
                self.state = "modal"
                return {"clicked": label, "fingerprint": "fp_modal"}
            if self.state == "modal" and "autofill with resume" in text:
                self.autofill_clicks += 1
                self.state = "review"
                return {"clicked": label, "fingerprint": "fp_review"}
            if self.state == "modal" and "apply manually" in text:
                self.manual_clicks += 1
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
            if self.pending:
                self.state = self.pending
                self.pending = None
                return {"changed": True, "fingerprint": f"fp_{self.state}"}
            if self.state == "shell":
                # The router's chrome-only render wait lands the hydration.
                self.state = "jd"
                return {"changed": True, "fingerprint": "fp_jd"}
            return {"changed": False, "fingerprint": f"fp_{self.state}"}
        if tool == "close":
            return {"closed": True}
        raise BrowserToolError("unknown_tool", tool)


class _LateManualModalTransport(_GeShellTransport):
    def __init__(self, *, hydrates: bool = True) -> None:
        super().__init__()
        self.hydrates = hydrates
        self.hydrated = False
        self.modal_waits = 0
        self.modal_calls = 0

    def _page(self) -> PageState:
        if self.state == "modal" and not self.hydrated:
            return PageState(url=WORKDAY_URL, headings=["Senior Data Engineer"],
                             buttons=["Close", "Autofill with Resume"], blockers=[], fingerprint="fp_partial_modal")
        return super()._page()

    def call(self, tool: str, params: dict) -> dict:
        if tool == "wait_for_change" and self.state == "modal" and not self.hydrated:
            self.modal_calls += 1
            if self.modal_calls == 1:
                # The job-entry click's wait completes before modal hydration.
                return {"changed": False, "fingerprint": "fp_partial_modal"}
            self.modal_waits += 1
            if self.hydrates:
                self.hydrated = True
                return {"changed": True, "fingerprint": "fp_modal"}
            return {"changed": False, "fingerprint": "fp_partial_modal"}
        return super().call(tool, params)


class _GeStepHydrationTransport:
    """GE step-walk shape (live + probe timings): shell → jd → modal →

    autofill click navigates (in flight) to step1, whose footer `Continue`
    renders ~4s AFTER the page content. `continue_` throws
    `no_continue_control` while other buttons already exist — the exact
    live stop. With ``hydrates=False`` the footer never appears (a genuine
    dead-end) and the honest stop must survive.
    """

    def __init__(self, *, hydrates: bool = True) -> None:
        self.state = "shell"
        self.pending: str | None = None
        self.hydrates = hydrates
        self.hydrated = False
        self.autofill_clicks = 0
        self.manual_clicks = 0
        self.footer_waits = 0

    def _page(self) -> PageState:
        shapes = {
            "shell": ([], ["Decline", "Accept Cookies", "Sign In", "GE Aerospace Careers"]),
            "jd": (["Sr AI Data Engineer", "Job Description"], ["Apply"]),
            "modal": (["Sr AI Data Engineer"], ["Close", "Autofill with Resume", "Apply Manually", "Use My Last Application"]),
            "step1": (
                ["Sr AI Data Engineer", "Autofill with Resume"],
                ["Back to Job Posting", "Select file"] + (["Continue"] if self.hydrated else []),
            ),
            "review": (["Review your application"], ["Save and submit"]),
        }
        headings, buttons = shapes[self.state]
        if self.state == "step1":
            fp = "fp_step1h" if self.hydrated else "fp_step1"
        else:
            fp = f"fp_{self.state}"
        return PageState(
            url=WORKDAY_URL,
            headings=headings,
            buttons=buttons,
            submit_buttons=["Save and submit"] if self.state == "review" else [],
            blockers=[],
            fingerprint=fp,
        )

    def call(self, tool: str, params: dict) -> dict:
        if tool == "open":
            return {"session_id": "fake", "url": params.get("url", ""), "fingerprint": "fp_shell"}
        if tool == "page_state":
            return self._page().model_dump()
        if tool == "list_fields":
            return {"fields": [], "fingerprint": self._page().fingerprint}
        if tool == "click":
            label = str(params.get("label", ""))
            text = " ".join(label.lower().split())
            if "save and submit" in text:
                raise BrowserToolError("submit_not_allowed", "refusing to click final-submission control", details={"ready_for_final_review": True})
            if self.state == "shell":
                raise BrowserToolError("control_not_found", f"button not found: {label}")  # content not mounted
            if self.state == "jd" and text == "apply":
                self.state = "modal"
                return {"clicked": label, "fingerprint": "fp_modal"}
            if self.state == "modal" and "autofill with resume" in text:
                self.autofill_clicks += 1
                self.pending = "step1"  # navigation in flight — not landed yet
                return {"clicked": label, "fingerprint": "fp_modal"}  # stale fp
            if self.state == "modal" and "apply manually" in text:
                self.manual_clicks += 1
                self.pending = "step1"
                return {"clicked": label, "fingerprint": "fp_modal"}
            raise BrowserToolError("control_not_found", f"button not found: {label}")
        if tool == "continue":
            if self.state == "review":
                return {"clicked": None, "ready_for_final_review": True, "submit_buttons": ["Save and submit"], "fingerprint": "fp_review"}
            if self.state == "step1" and self.hydrated:
                self.state = "review"  # footer click advances the step
                return {"clicked": "Continue", "changed": True, "fingerprint": "fp_review"}
            raise BrowserToolError("no_continue_control", "no continue/next control found")
        if tool == "validation_errors":
            return {"issues": []}
        if tool == "wait_for_change":
            if self.pending:
                self.state = self.pending
                self.pending = None
                return {"changed": True, "fingerprint": self._page().fingerprint}
            if self.state == "shell":
                self.state = "jd"  # the router's chrome-only render wait lands it
                return {"changed": True, "fingerprint": "fp_jd"}
            if self.state == "step1" and not self.hydrated:
                self.footer_waits += 1
                if self.hydrates:
                    self.hydrated = True  # the footer finally renders
                    return {"changed": True, "fingerprint": "fp_step1h"}
                return {"changed": False, "fingerprint": "fp_step1"}
            return {"changed": False, "fingerprint": self._page().fingerprint}
        if tool == "close":
            return {"closed": True}
        raise BrowserToolError("unknown_tool", tool)


class GeStepFooterHydrationTest(unittest.TestCase):
    """GE live stop: the footer renders after other controls already exist."""

    def test_footer_hydration_wait_lands_continue_and_walks_to_review(self) -> None:
        transport = _GeStepHydrationTransport()
        agent = ApplicationBrowserAgent(BrowserBridge(transport=transport), _Provider())
        result = agent.prepare(WORKDAY_URL)

        # RED pre-fix: buttons exist on step1 → `_wait_initial_render`
        # declines ("controls exist") → NEEDS_INPUT while the page is
        # still hydrating, instead of the walk reaching final review.
        self.assertEqual(result.status, STATUS_READY, result.reason)
        self.assertEqual(transport.autofill_clicks, 0)
        self.assertEqual(transport.manual_clicks, 1)
        self.assertTrue(transport.hydrated)
        self.assertGreaterEqual(transport.footer_waits, 1)

    def test_dead_end_with_buttons_still_stops_honestly_after_one_wait(self) -> None:
        transport = _GeStepHydrationTransport(hydrates=False)
        agent = ApplicationBrowserAgent(BrowserBridge(transport=transport), _Provider())
        result = agent.prepare(WORKDAY_URL)

        # The W23d floor survives: an unchanged page keeps the honest stop,
        # and the wait stays bounded to one per fingerprint.
        self.assertEqual(result.status, STATUS_NEEDS_INPUT)
        self.assertEqual(result.reason, "no continue control and form is not submittable")
        self.assertEqual(transport.footer_waits, 1, "exactly one bounded hydration wait")


class WallSubmitTargetsThePanelControlTest(unittest.TestCase):
    """GE wall: the site header and the panel both expose 'Sign In'.

    `findButtonHandle` picks the FIRST visible label match in DOM order —
    the header chrome toggle — so the login form was never actually
    submitted (live: auth never persisted across three runs). The panel's
    submit is the *button field* carrying that exact label (field_id), and
    a sign-in page must never fall through to the create-account markers.
    """

    def _run(self, transport):
        agent = ApplicationBrowserAgent(BrowserBridge(transport=transport), _Provider())
        return agent, agent.prepare(WORKDAY_URL)

    def test_submit_clicks_the_panel_button_field_not_the_header(self) -> None:
        transport = _AmbigWallTransport(with_labeled_submit=True)
        agent, result = self._run(transport)

        # RED pre-fix: label click hits the header toggle → no navigation →
        # wall revisited → cycle trip → BLOCKED instead of READY.
        self.assertEqual(result.status, STATUS_READY, result.reason)
        self.assertEqual(transport.submit_clicks, 1)
        self.assertEqual(transport.header_toggles, 0)
        self.assertEqual(transport.create_clicks, 0)

    def test_duplicate_sign_in_labels_choose_only_form_scoped_button(self) -> None:
        transport = _AmbigWallTransport(with_labeled_submit=True)
        original = transport._fields
        def fields_with_header():
            fields = original()
            if transport.state == 'wall':
                fields.insert(0, _field('header', 'Sign In', control='button'))
                fields[-1] = _field('f14', 'Sign In', control='button', form_scoped=True)
            return fields
        transport._fields = fields_with_header
        result = ApplicationBrowserAgent(BrowserBridge(transport=transport), _Provider()).prepare(WORKDAY_URL)
        self.assertEqual(result.status, STATUS_READY, result.reason)
        self.assertEqual(transport.submit_clicks, 1)

    def test_active_login_dialog_does_not_fill_background_signup(self) -> None:
        transport = _AmbigWallTransport(with_labeled_submit=True)
        original = transport._fields
        def dual_forms():
            fields = original()
            if transport.state == 'wall':
                fields = [
                    _field('signup_email', 'Email address'),
                    _field('signup_password', 'Password', input_type='password'),
                    _field('signup_confirm', 'Confirm password', input_type='password'),
                    *[f.model_copy(update={'active_dialog': True}) for f in fields],
                ]
            return fields
        transport._fields = dual_forms
        result = ApplicationBrowserAgent(BrowserBridge(transport=transport), _Provider()).prepare(WORKDAY_URL)
        self.assertEqual(result.status, STATUS_READY, result.reason)
        self.assertFalse(any(key.startswith('signup_') for key in transport.values))
        self.assertEqual(transport.create_clicks, 0)

    def test_sign_in_page_never_falls_through_to_create_account(self) -> None:
        transport = _AmbigWallTransport(with_labeled_submit=False)
        agent, result = self._run(transport)

        # RED pre-fix: all sign-in label clicks fail → markers fall through
        # to "create account" → navigates away from the login form.
        self.assertEqual(transport.create_clicks, 0)
        self.assertNotEqual(result.status, STATUS_READY)


class _AmbigWallTransport:
    """GE wall shape: header 'Sign In' (chrome) + panel 'Sign In' submit.

    With ``with_labeled_submit`` the panel submit is a labeled button field
    (click-by-id works; click-by-label hits the inert header toggle).
    Without it, every sign-in label click fails (control_not_found) while a
    create-account button would succeed — the fall-through case.
    """

    def __init__(self, *, with_labeled_submit: bool) -> None:
        self.with_labeled_submit = with_labeled_submit
        self.state = "wall"
        self.values: dict[str, object] = {}
        self.header_toggles = 0
        self.submit_clicks = 0
        self.create_clicks = 0

    def _page(self) -> PageState:
        shapes = {
            "wall": (["Sr AI Data Engineer", "Sign In"], ["Sign In", "GE Aerospace Careers", "Close", "Sign In", "Create Account"]),
            "review": (["Review your application"], ["Save and submit"]),
            "create": (["Create Account"], ["Create Account"]),
        }
        headings, buttons = shapes[self.state]
        return PageState(
            url=WORKDAY_URL,
            headings=headings,
            buttons=buttons,
            submit_buttons=["Save and submit"] if self.state == "review" else [],
            blockers=[],
            fingerprint=f"fp_{self.state}",
        )

    def _fields(self) -> list[BrowserField]:
        if self.state != "wall":
            return []
        fields = [
            _field("f12", "Email Address*", input_type="text"),
            _field("f13", "Password*", input_type="password"),
        ]
        if self.with_labeled_submit:
            fields.append(_field("f14", "Sign In", control="button"))
        return fields

    def call(self, tool: str, params: dict) -> dict:
        if tool == "open":
            return {"session_id": "fake", "url": params.get("url", ""), "fingerprint": "fp_wall"}
        if tool == "page_state":
            return self._page().model_dump()
        if tool == "list_fields":
            return {"fields": [f.model_copy(update={"value": self.values[f.field_id]}).model_dump() if f.field_id in self.values else f.model_dump() for f in self._fields()], "fingerprint": f"fp_{self.state}"}
        if tool == "answer_field":
            self.values[str(params.get("field_id"))] = params.get("value")
            return {"field_id": params.get("field_id"), "control": "textbox", "value_set": params.get("value"), "fingerprint": f"fp_{self.state}"}
        if tool == "click":
            fid = str(params.get("field_id") or "")
            label = str(params.get("label") or "")
            text = " ".join((fid if fid and not label else label).lower().split())
            if fid == "f14":
                # The exact panel submit: only actuates when filled.
                if self.values.get("f12") and self.values.get("f13"):
                    self.submit_clicks += 1
                    self.state = "review"
                    return {"clicked": "Sign In", "fingerprint": "fp_review"}
                raise BrowserToolError("control_not_found", f"button not found: {fid}")
            if label and "sign in" in text:
                if not self.with_labeled_submit:
                    raise BrowserToolError("control_not_found", f"button not found: {label}")
                self.header_toggles += 1  # chrome toggle: NO navigation
                return {"clicked": label, "fingerprint": f"fp_{self.state}"}
            if label and "create account" in text:
                self.create_clicks += 1
                self.state = "create"
                return {"clicked": label, "fingerprint": "fp_create"}
            if label and "save and submit" in text:
                raise BrowserToolError("submit_not_allowed", "refusing to click final-submission control", details={"ready_for_final_review": True})
            raise BrowserToolError("control_not_found", f"button not found: {label or fid}")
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


class RerenderWallSubmitTest(unittest.TestCase):
    def test_submit_reobserves_after_the_panel_rerenders(self) -> None:
        # The GE panel re-renders once the form is filled: the submit's
        # cached field id goes stale (live: `stale_field` escaped prepare).
        # The wall re-lists fields after filling and clicks the FRESH id.
        transport = _RerenderWallTransport()
        agent = ApplicationBrowserAgent(BrowserBridge(transport=transport), _Provider())
        result = agent.prepare(WORKDAY_URL)

        # RED pre-fix: stale_field raised out of _workday_click → prepare crashes.
        self.assertEqual(result.status, STATUS_READY, result.reason)
        self.assertEqual(transport.submit_clicks, 1)
        self.assertEqual(transport.header_toggles, 0)


class DelayedSignInPanelTest(unittest.TestCase):
    def test_waits_for_email_form_instead_of_reclicking_header(self) -> None:
        transport = _DelayedSignInPanelTransport()
        agent = ApplicationBrowserAgent(BrowserBridge(transport=transport), _Provider())
        result = agent.prepare(WORKDAY_URL)
        self.assertEqual(result.status, STATUS_READY, f"{result.reason}; entry={transport.entry_clicks} waits={transport.waits} state={transport.state}")
        self.assertEqual(transport.entry_clicks, 1)
        self.assertEqual(transport.submit_clicks, 1)


class _DelayedSignInPanelTransport:
    """Workday entry toggle paints sign-in controls after its click wait."""

    def __init__(self):
        self.state = 'entry'
        self.waits = 0
        self.entry_clicks = 0
        self.submit_clicks = 0
        self.values = {}

    def call(self, tool, params):
        fp = 'fp_' + self.state
        if tool == 'open':
            return {'session_id': 'fake', 'url': WORKDAY_URL, 'fingerprint': fp}
        if tool == 'page_state':
            buttons = ['Sign In'] if self.state in {'entry', 'form'} else ['Save and submit']
            return PageState(url=WORKDAY_URL, headings=['Sign In'] if self.state != 'review' else ['Review your application'],
                             buttons=buttons, submit_buttons=buttons if self.state == 'review' else [],
                             blockers=[], fingerprint=fp).model_dump()
        if tool == 'list_fields':
            fields = [] if self.state != 'form' else [
                _field('email', 'Email address', input_type='email'),
                _field('password', 'Password', input_type='password'),
                _field('submit', 'Sign In', control='button', form_scoped=True),
            ]
            return {'fields': [f.model_copy(update={'value': self.values[f.field_id]}).model_dump() if f.field_id in self.values else f.model_dump() for f in fields], 'fingerprint': fp}
        if tool == 'answer_field':
            self.values[params['field_id']] = params['value']
            return {'field_id': params['field_id'], 'control': 'textbox', 'fingerprint': fp}
        if tool == 'click':
            if params.get('field_id') == 'submit' and self.state == 'form':
                self.submit_clicks += 1
                self.state = 'review'
                return {'clicked': 'Sign In', 'fingerprint': 'fp_review'}
            if self.state == 'entry' and params.get('label') == 'Sign In':
                self.entry_clicks += 1
                return {'clicked': 'Sign In', 'fingerprint': fp}
            raise BrowserToolError('control_not_found', 'control unavailable')
        if tool == 'wait_for_change':
            if self.state == 'entry' and self.entry_clicks:
                self.waits += 1
                if self.waits >= 2:
                    self.state = 'form'
                    return {'changed': True, 'fingerprint': 'fp_form'}
            return {'changed': False, 'fingerprint': 'fp_' + self.state}
        if tool == 'continue':
            if self.state == 'review':
                return {'ready_for_final_review': True, 'submit_buttons': ['Save and submit'], 'fingerprint': 'fp_review'}
            raise BrowserToolError('no_continue_control', 'no continue control')
        if tool == 'validation_errors':
            return {'issues': []}
        if tool == 'close':
            return {'closed': True}
        raise BrowserToolError('unknown_tool', tool)


class _RerenderWallTransport:
    """Wall whose field ids rotate after the password fill (React re-render)."""

    def __init__(self) -> None:
        self.state = "wall"
        self.rerendered = False
        self.fills: list[str] = []
        self.submit_clicks = 0
        self.header_toggles = 0
        self.values: dict[str, str] = {}

    def _mapping(self) -> dict[str, tuple[str, str]]:
        # id -> (role, label)
        if not self.rerendered:
            return {"f12": ("email", "Email Address*"), "f13": ("password", "Password*"), "f14": ("submit", "Sign In")}
        return {"f22": ("email", "Email Address*"), "f23": ("password", "Password*"), "f24": ("submit", "Sign In")}

    def _page(self) -> PageState:
        shapes = {
            "wall": (["Sr AI Data Engineer", "Sign In"], ["Sign In", "GE Aerospace Careers", "Close", "Sign In", "Create Account"]),
            "review": (["Review your application"], ["Save and submit"]),
        }
        headings, buttons = shapes[self.state]
        return PageState(
            url=WORKDAY_URL,
            headings=headings,
            buttons=buttons,
            submit_buttons=["Save and submit"] if self.state == "review" else [],
            blockers=[],
            fingerprint=f"fp_{self.state}",
        )

    def _fields(self) -> list[BrowserField]:
        if self.state != "wall":
            return []
        out = []
        for fid, (role, label) in self._mapping().items():
            if role == "submit":
                out.append(_field(fid, label, control="button"))
            elif role == "password":
                out.append(_field(fid, label, input_type="password"))
            else:
                out.append(_field(fid, label, input_type="text"))
        return out

    def call(self, tool: str, params: dict) -> dict:
        if tool == "open":
            return {"session_id": "fake", "url": params.get("url", ""), "fingerprint": "fp_wall"}
        if tool == "page_state":
            return self._page().model_dump()
        if tool == "list_fields":
            return {"fields": [f.model_copy(update={"value": self.values[self._mapping()[f.field_id][0]]}).model_dump() if f.field_id in self._mapping() and self._mapping()[f.field_id][0] in self.values else f.model_dump() for f in self._fields()], "fingerprint": f"fp_{self.state}"}
        if tool == "answer_field":
            fid = str(params.get("field_id"))
            role, _label = self._mapping().get(fid, ("", ""))
            if not role:
                raise BrowserToolError("stale_field", f"field {fid} changed since snapshot (stale reference)")
            self.values[role] = str(params.get("value"))
            self.fills.append(role)
            if role == "password":
                self.rerendered = True  # panel re-renders after the form completes
            return {"field_id": fid, "control": "textbox", "value_set": params.get("value"), "fingerprint": f"fp_{self.state}"}
        if tool == "click":
            fid = str(params.get("field_id") or "")
            label = str(params.get("label") or "")
            if fid:
                role, _label = self._mapping().get(fid, ("", ""))
                if not role:
                    raise BrowserToolError("stale_field", f"field {fid} changed since snapshot (stale reference)")
                if role == "submit":
                    if self.values.get("email") and self.values.get("password"):
                        self.submit_clicks += 1
                        self.state = "review"
                        return {"clicked": "Sign In", "fingerprint": "fp_review"}
                    raise BrowserToolError("control_not_found", f"button not found: {fid}")
                raise BrowserToolError("control_not_found", f"button not found: {fid}")
            if "sign in" in label.lower():
                self.header_toggles += 1  # chrome toggle: no navigation
                return {"clicked": label, "fingerprint": f"fp_{self.state}"}
            if "save and submit" in label.lower():
                raise BrowserToolError("submit_not_allowed", "refusing to click final-submission control", details={"ready_for_final_review": True})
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


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

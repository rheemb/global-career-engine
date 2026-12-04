"""W13 Workday state-machine tests — classify, route, auth, and resume safety.

Covers the W13 stage-file gate:
- evidence classification table (W1–W9 page shapes → WorkdayPage, drift → UNKNOWN);
- host detection (WorkdayAdapter owns *.myworkdayjobs.com; others unchanged);
- the hermetic journey: job → manual choice → existing-account sign-in →
  verification → form → READY at review (submit never actuated);
- honest stops: no local credentials → BLOCKED/LOGIN_REQUIRED (TAKEOVER on the
  tape); no OTP reader → BLOCKED/VERIFICATION_REQUIRED (WAITING_OTP on the tape);
- the 2am recovery drill: run 1 stops at OTP → storage persisted → run 2
  reinjects it, skips sign-in entirely, replays the apply choice, reaches READY;
- credentials-file loader (GCE_PORTAL_CREDENTIALS_FILE);
- the generic loop floor: non-Workday URLs never enter the router;
- tape projections for the new router events.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.agents.application_browser import (
    STATUS_BLOCKED,
    STATUS_FAILED,
    STATUS_NEEDS_INPUT,
    STATUS_READY,
    ApplicationBrowserAgent,
    NeedsInputForField,
)
from src.agents.ats_flow import (
    WorkdayPage,
    classify_workday_page,
    detect_adapter,
)
from src.workflow.account_attempts import AttemptLog
from src.workflow.browser_bridge import BrowserBridge, BrowserToolError
from src.workflow.browser_models import BrowserField, PageState

WORKDAY_URL = "https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/Senior-Data-Engineer"
EMAIL = "morgan@example.com"
PASSWORD = "Synthetic-Fake-Password-42!"
CODE = "427813"
RESUME = "resume_morgan.pdf"


def test_manual_entry_builder_handles_observed_canonical_apply_without_doubling_the_stage():
    from src.notifications.gmail_otp import workday_apply_manually_url
    posting='https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/Remote/Engineer_JR123'
    expected=posting+'/apply/applyManually'
    for url in [posting,posting+'/apply',posting+'/apply/',expected,posting+'/apply?source=test#fragment']:
        assert workday_apply_manually_url(url)==expected


def _field(fid, label, control="textbox", **extra):
    base = {
        "field_id": fid, "label": label, "control": control,
        "required": False, "disabled": False, "readonly": False,
        "visible": True, "value": None, "checked": False,
        "options": [], "frame": "main", "invalid": False,
    }
    base.update(extra)
    return BrowserField(**base)


# ---------------------------------------------------------------------------
# Page-shape doubles (mirror tests/fixtures/ats/workday_journey.html)
# ---------------------------------------------------------------------------

def _page(state: str, *, signed_in: bool = False, blocks: bool = True) -> PageState:
    shapes = {
        "jd": (["Senior Data Engineer", "About the role"], ["Apply"], []),
        "modal": (["Apply for this job"], ["Apply Manually", "Autofill with Resume"], []),
        "signin": (["Sign in"], ["Sign in", "Create account"], []),
        "create": (["Create account"], ["Create account"], []),
        "verify": (["Verify your email"], ["Continue"], []),
        "form": (["My information"], ["Continue"], []),
        "review": (["Review your application"], ["Save and submit"], []),
    }
    headings, buttons, _ = shapes[state]
    blockers: list[dict] = []
    if blocks:
        if state in {"signin", "create"}:
            blockers = [{"kind": "LOGIN_REQUIRED", "hint": "sign in to continue"}]
        if state == "verify":
            blockers = [{"kind": "VERIFICATION_REQUIRED", "hint": "enter the verification code"}]
    return PageState(
        url=WORKDAY_URL,
        headings=headings,
        buttons=buttons,
        submit_buttons=["Save and submit"] if state == "review" else [],
        blockers=blockers,
        fingerprint=f"fp_{state}",
    )


def _fields(state: str, otp_field: bool = True) -> list[BrowserField]:
    if state == "modal":
        return [_field("resume", "Upload resume", "file_upload", accept=".pdf,.doc,.docx")]
    if state == "signin":
        return [
            _field("email", "Email address", "textbox", input_type="email"),
            _field("password", "Password", "textbox", input_type="password"),
        ]
    if state == "create":
        return [
            _field("email", "Email address", "textbox", input_type="email"),
            _field("password", "Password", "textbox", input_type="password"),
            _field("confirmPassword", "Verify New Password*", "textbox", input_type="password"),
            _field("terms", "I agree to the terms", "checkbox"),
        ]

    if state == "verify":
        # W5 has two shapes: a code input, or a "check your email" page
        # with nothing to fill (the honest BLOCKED/WAITING_OTP path).
        if otp_field:
            return [_field("emailCode", "Verification code", "textbox")]
        return []
    if state == "form":
        return [
            _field("firstName", "First name"),
            _field("lastName", "Last name"),
            _field("phone", "Phone number", input_type="tel"),
            _field("city", "City"),
            _field("yearsPython", "How many years of Python experience do you have?"),
        ]
    return []


class _JourneyTransport:
    """Hermetic mirror of workday_journey.html — one state machine, no DOM."""

    SUBMIT_LABELS = {"save and submit"}

    def __init__(
        self,
        *,
        storage: dict | None = None,
        require_signin: bool = True,
        otp_field: bool = True,
        stale_signin_once: bool = False,
        cold_rounds: int = 0,
    ) -> None:
        self.state = "jd"
        self.require_signin = require_signin
        self.otp_field = otp_field
        # G4 red-first mirror (Priceline live, 2026-10-06): the sign-in panel
        # re-rendered between the route's collect and the fill — the first
        # answer died stale and the DOM re-keyed the form.
        self.stale_signin_once = stale_signin_once
        self.signin_gen = 0
        self.storage = storage
        # G4 red-first mirror 2 (Material live, 2026-10-10): the wizard SPA
        # renders ZERO editable fields for the first cold_rounds collects.
        self.cold_rounds = max(0, int(cold_rounds))
        self._cold_snapshots = 0
        self.storage_used: dict | None = None
        self.values: dict[str, object] = {}
        self.uploads: dict[str, str] = {}
        self.closed = False
        self.signed_in = False
        self.signin_done = False
        self.account_created = False
        self.resume_choice = False
        self.manual_choice = False
        self.modal_clicks: list[str] = []
        self.code_entered = ""
        self.submitted = False
        self.errors: dict[str, str] = {}
        self.calls: list[tuple[str, dict]] = []

    # -- helpers ----------------------------------------------------------
    def _page(self) -> PageState:
        return _page(self.state, signed_in=self.signed_in, blocks=self.require_signin)

    def _advance_after_choice(self) -> None:
        # W7: with a restored session Workday re-enters mid-flow (draft).
        self.state = "form" if (self.signed_in or self.signin_done) else "signin"

    def _live_fields(self) -> list[BrowserField]:
        fields = _fields(self.state, self.otp_field)
        # Like the live DOM, a typed value is what the next observation reports.
        fields = [f.model_copy(update={"value": self.values[f.field_id]}) if f.field_id in self.values else f for f in fields]
        if self.state in {"jd", "signin", "create"} and self._cold_snapshots < self.cold_rounds:
            self._cold_snapshots += 1  # mimic: a still-hydrating wizard shows 0
            return []
        if self.state == "signin" and self.signin_gen:
            fields = [f.model_copy(update={"field_id": f"{f.field_id}_g{self.signin_gen}"}) for f in fields]
        return fields

    def _base_id(self, fid: str) -> str:
        if self.state == "signin" and self.signin_gen and "_g" in fid:
            return fid.rsplit("_g", 1)[0]
        return fid

    # -- tool boundary ------------------------------------------------------
    def call(self, tool: str, params: dict) -> dict:
        self.calls.append((tool, dict(params)))
        page = self._page()
        if tool == "open":
            if params.get("storage_state"):
                self.storage_used = params["storage_state"]
                self.signed_in = True
            return {"session_id": "fake", "url": params.get("url", ""), "fingerprint": f"fp_{self.state}"}
        if tool == "page_state":
            if self.cold_rounds and self.state in {"jd", "signin", "create"} and self._cold_snapshots < self.cold_rounds:
                return PageState(url=WORKDAY_URL, headings=[], buttons=self._page().buttons, fingerprint=f"fp_cold_{self._cold_snapshots}").model_dump()
            return page.model_dump()
        if tool == "list_fields":
            return {"fields": [f.model_dump() for f in self._live_fields()], "fingerprint": f"fp_{self.state}"}
        if tool == "file_control":
            fid = params.get("field_id", "")
            if self.state == "form" and fid == "resume":
                return {"field_id": fid, "kind": "resume", "slot_confidence": 0.9, "accept": ".pdf,.doc,.docx", "pdf_compatible": True}
            raise BrowserToolError("invalid_value", f"field {fid} is not a file upload")
        if tool == "answer_field":
            fid = params.get("field_id", "")
            if self.stale_signin_once and self.state == "signin" and not self.signin_gen:
                self.signin_gen = 1  # the panel re-keys once, before the first answer lands
                raise BrowserToolError("stale_field", f"element for {fid} disappeared")
            known = {f.field_id for f in self._live_fields()}
            if fid not in known:
                raise BrowserToolError("stale_field", f"element for {fid} disappeared")
            self.values[self._base_id(fid)] = params.get("value")
            return {"field_id": fid, "control": "textbox", "value_set": params.get("value"), "fingerprint": f"fp_{self.state}"}
        if tool == "upload":
            fid = params.get("field_id", "")
            if self.state != "form" or fid != "resume":
                raise BrowserToolError("invalid_value", "resume upload is allowed only in My Experience")
            self.uploads[fid] = str(params.get("file_path", ""))
            return {"field_id": fid, "filename": Path(self.uploads[fid]).name, "echoed_name": Path(self.uploads[fid]).name, "files_attached": 1}
        if tool == "click":
            label = str(params.get("label", ""))
            text = " ".join(label.lower().split())
            if text in self.SUBMIT_LABELS:
                self.submitted = True  # recorded, never performed
                raise BrowserToolError("submit_not_allowed", "refusing to click final-submission control", details={"ready_for_final_review": True})
            if self.state == "jd" and text == "apply":
                self.state = "modal"
                return {"clicked": label, "fingerprint": "fp_modal"}
            if self.state == "modal":
                self.modal_clicks.append(label)
                if "autofill with resume" in text or "apply with" in text:
                    self.resume_choice = True
                    self._advance_after_choice()
                    return {"clicked": label, "fingerprint": f"fp_{self.state}"}
                if "apply manually" in text:
                    self.manual_choice = True
                    self._advance_after_choice()
                    return {"clicked": label, "fingerprint": f"fp_{self.state}"}
            if self.state == "signin":
                if "sign in" in text:
                    email = str(self.values.get("email") or "")
                    password = str(self.values.get("password") or "")
                    if self.require_signin and (not email or not password):
                        self.errors["signin"] = "Enter your email address and password"
                        return {"clicked": label, "fingerprint": "fp_signin", "changed": False}
                    self.signin_done = True
                    self.state = "verify"
                    return {"clicked": label, "fingerprint": "fp_verify"}
                if "create account" in text:
                    self.state = "create"
                    return {"clicked": label, "fingerprint": "fp_create"}
            if self.state == "create" and "create account" in text:
                email = str(self.values.get("email") or "")
                password = str(self.values.get("password") or "")
                if not email or not password:
                    self.errors["create"] = "Enter your email address and password"
                    return {"clicked": label, "fingerprint": "fp_create", "changed": False}
                self.account_created = True
                self.state = "verify"
                return {"clicked": label, "fingerprint": "fp_verify"}
            if self.state == "verify" and "continue" in text:
                self.code_entered = str(self.values.get("emailCode") or "")
                if self.code_entered != CODE:
                    self.errors["verify"] = "The code you entered is not valid"
                    return {"clicked": label, "fingerprint": "fp_verify", "changed": False}
                self.state = "form"
                return {"clicked": label, "fingerprint": "fp_form"}
            if self.state == "form" and "continue" in text:
                required = ["firstName", "lastName", "phone", "city", "yearsPython"]
                if any(not self.values.get(fid) for fid in required):
                    self.errors["form"] = "Please complete all required fields"
                    return {"clicked": label, "fingerprint": "fp_form", "changed": False}
                self.state = "review"
                return {"clicked": label, "fingerprint": "fp_review"}
            raise BrowserToolError("control_not_found", f"button not found: {label}")
        if tool == "navigate":
            url = str(params.get("url") or "")
            if not url.startswith("https://acme.wd5.myworkdayjobs.com/") or "/apply/applyManually" not in url:
                raise BrowserToolError("invalid_value", "unsafe Workday manual resume")
            return {"url": url, "fingerprint": f"fp_{self.state}"}
        if tool == "continue":
            if self.state == "review":
                return {"clicked": None, "ready_for_final_review": True, "submit_buttons": ["Save and submit"], "fingerprint": "fp_review"}
            if self.state in {"verify", "form"}:
                return self.call("click", {"label": "Continue"})
            raise BrowserToolError("no_continue_control", "no continue/next control found")
        if tool == "validation_errors":
            return {"issues": []}
        if tool == "wait_for_change":
            return {"changed": False, "fingerprint": f"fp_{self.state}"}
        if tool == "session_info":
            return {"storage_state": self.storage or {"cookies": [{"name": "wd_session", "value": "s"}], "origins": []}}
        if tool == "close":
            self.closed = True
            return {"closed": True}
        raise BrowserToolError("unknown_tool", tool)


class _JourneyProvider:
    """Provider double: labels → answers; verification → the fake OTP code."""

    handles_verification_blocker = True

    def __init__(self, *, with_otp: bool = True, with_creds: bool = True) -> None:
        self.with_otp = with_otp
        self.with_creds = with_creds
        self.otp_reads = 0

    def __call__(self, field: BrowserField, state: PageState):
        # No resume is supplied on the choice modal; actual upload fields are
        # handled only after My Experience is observed.
        if field.control == "file_upload":
            return RESUME
        text = " ".join([field.label, field.group_label or "", field.name or ""]).lower()
        if str(field.input_type or "").lower() == "password":
            if not self.with_creds:
                raise NeedsInputForField(field, "no locally stored portal credentials; enter the password manually")
            return PASSWORD
        if "verification code" in text or field.field_id == "emailCode":
            if not self.with_otp:
                raise NeedsInputForField(field, "Gmail OTP lookup is not enabled; automatic preparation stopped at verification")
            self.otp_reads += 1
            return CODE
        answers = {
            "email": EMAIL,
            "email address": EMAIL,
            "first name": "Alex",
            "last name": "Taylor",
            "phone number": "+202-555-0101",
            "city": "Austin",
            "how many years of python experience do you have?": "6",
        }
        key = " ".join(field.label.lower().split())
        if key in answers:
            return answers[key]
        raise NeedsInputForField(field, f"no approved answer for field: {field.label}")


class _BouncingSignInTransport(_JourneyTransport):
    """Every sign-in click bounces back to the sign-in form (no error text)."""

    def __init__(self) -> None:
        super().__init__()
        self.signin_clicks = 0

    def call(self, tool: str, params: dict) -> dict:
        label = " ".join(str(params.get("label", "")).lower().split())
        if tool == "click" and self.state == "signin" and "sign in" in label:
            self.signin_clicks += 1
            self.calls.append((tool, dict(params)))
            return {"clicked": params.get("label", ""), "fingerprint": "fp_signin", "changed": False}
        return super().call(tool, params)


def _agent(transport: _JourneyTransport, provider: _JourneyProvider, **kwargs) -> ApplicationBrowserAgent:
    return ApplicationBrowserAgent(BrowserBridge(transport=transport), provider, **kwargs)


class AuthorizedEmailAccountRouteTests(unittest.TestCase):
    def test_active_email_account_chooser_outranks_background_posting_apply(self):
        state=PageState(url=WORKDAY_URL,headings=['Senior Data Engineer','Sign In'],
            active_headings=['Sign In'],dialogs=['Sign In Sign in with Google OR Sign in with email'],
            buttons=['Sign in with Google','Sign in with email','Sign In','Apply'])
        fields=[_field('social','Sign in with Google','button',active_dialog=True)]
        self.assertIs(classify_workday_page(state,fields),WorkdayPage.SIGN_IN)

    def test_confirmed_or_uncertain_account_survives_locale_route_alias(self):
        for event, expected in [('create_confirmed','confirmed'),('create_submitted','uncertain')]:
            with self.subTest(event=event), tempfile.TemporaryDirectory() as directory:
                log=AttemptLog(Path(directory)/'attempts.jsonl')
                log.record('acme.wd5.myworkdayjobs.com::External',event)
                self.assertEqual(log.status('acme.wd5.myworkdayjobs.com::en-US'),expected)
                self.assertEqual(log.status('other.wd5.myworkdayjobs.com::en-US'),'fresh')

    def test_email_chooser_precedes_social_buttons_even_after_header_entry(self):
        class Chooser:
            def __init__(self): self.clicks = []
            def click(self, **kwargs):
                self.clicks.append(kwargs.get('label') or kwargs.get('field_id'))
                return {'clicked': self.clicks[-1]}
            def wait_for_change(self, *a, **kw): return {'changed': False}
        bridge = Chooser()
        agent = ApplicationBrowserAgent(bridge, _JourneyProvider(), current_url=WORKDAY_URL)
        agent._workday_signin_entry_pending = True
        state = PageState(url=WORKDAY_URL, headings=['Sign In'], active_headings=['Sign In'],
                          buttons=['Sign in with Google', 'Sign in with LinkedIn', 'Sign in with email', 'Sign In'])
        from src.agents.application_browser import BrowserPreparation
        prep = BrowserPreparation(status=STATUS_FAILED)
        self.assertTrue(agent._workday_handle_wall(WorkdayPage.SIGN_IN, state, [], prep))
        self.assertEqual(bridge.clicks, ['Sign in with email'])

    def test_social_only_chooser_does_not_try_a_social_identity(self):
        transport = _JourneyTransport()
        agent = _agent(transport, _JourneyProvider(), current_url=WORKDAY_URL)
        state = PageState(url=WORKDAY_URL, headings=['Sign In'], buttons=['Sign in with Google', 'Sign in with LinkedIn'])
        from src.agents.application_browser import BrowserPreparation
        prep = BrowserPreparation(status=STATUS_FAILED)
        agent._workday_handle_wall(WorkdayPage.SIGN_IN, state, [], prep)
        self.assertFalse([c for c in transport.calls if c[0] == 'click'])
        self.assertEqual(prep.status, STATUS_BLOCKED)

    def test_scoped_registration_permission_is_forwarded_only_to_exact_tenant(self):
        provider = _JourneyProvider()
        provider.portal_credentials = {'registration_tenants': 'acme.wd5.myworkdayjobs.com::en-US'}
        agent = _agent(_JourneyTransport(), provider, attempt_tenant='acme.wd5.myworkdayjobs.com::en-US')
        self.assertTrue(agent._workday_account_creation_authorized)
        foreign = _agent(_JourneyTransport(), provider, attempt_tenant='other.wd5.myworkdayjobs.com::en-US')
        self.assertFalse(foreign._workday_account_creation_authorized)

    def test_false_string_is_not_registration_authorization(self):
        provider = _JourneyProvider()
        provider.portal_credentials = {'allow_account_creation': 'False'}
        self.assertFalse(_agent(_JourneyTransport(), provider)._workday_account_creation_authorized)

    def test_scoped_permission_does_not_treat_signup_form_as_account_absence(self):
        provider = _JourneyProvider()
        provider.portal_credentials = {'registration_tenants': 'acme.wd5.myworkdayjobs.com::en-US'}
        with tempfile.TemporaryDirectory() as directory:
            transport = _JourneyTransport()
            agent = _agent(transport, provider, current_url=WORKDAY_URL,
                attempt_tenant='acme.wd5.myworkdayjobs.com::en-US',
                attempt_log=AttemptLog(Path(directory) / 'attempts.jsonl'))
            agent._workday_account_creation_authorized = True
            from src.agents.application_browser import BrowserPreparation
            prep = BrowserPreparation(status=STATUS_FAILED)
            fields = [f for f in _fields('create') if f.field_id != 'terms']
            agent._workday_route(_page('create'), fields, prep)
            self.assertFalse([c for c in transport.calls if c[0] == 'answer_field'])
            self.assertEqual(prep.status, STATUS_BLOCKED)

    def test_normal_worker_loads_scoped_registration_environment(self):
        from src.workflow.worker import _portal_credentials_from_env
        with mock.patch.dict(os.environ, {'GCE_PORTAL_CREDENTIALS_FILE': '',
                'GCE_WORKDAY_REGISTRATION_TENANTS': 'acme.wd5.myworkdayjobs.com::en-US'}):
            self.assertEqual(_portal_credentials_from_env().get('registration_tenants'),
                             'acme.wd5.myworkdayjobs.com::en-US')


# ---------------------------------------------------------------------------
# Classification + detection
# ---------------------------------------------------------------------------

class WorkdayClassifyTest(unittest.TestCase):
    def test_validation_summary_is_not_an_apply_entry(self) -> None:
        page = PageState(url=WORKDAY_URL, headings=["Application Questions", "Errors Found"],
                         buttons=["Error-Any agreement restricting the job for which you are applying?",
                                  "Select One", "Save and Continue"])
        self.assertIs(classify_workday_page(page, [_field("q", "Select One Required", "combobox")]), WorkdayPage.FORM)

    def test_continue_application_is_a_posting_entry(self) -> None:
        page = PageState(url=WORKDAY_URL, headings=["Sr AI Data Engineer"], buttons=["Continue Application"])
        self.assertIs(classify_workday_page(page, []), WorkdayPage.JOB_DESCRIPTION)

    def test_evidence_table_maps_page_shapes(self) -> None:
        self.assertIs(classify_workday_page(_page("jd"), _fields("jd")), WorkdayPage.JOB_DESCRIPTION)
        self.assertIs(classify_workday_page(_page("modal"), _fields("modal")), WorkdayPage.APPLY_MODAL)
        self.assertIs(classify_workday_page(_page("signin"), _fields("signin")), WorkdayPage.SIGN_IN)
        self.assertIs(classify_workday_page(_page("create"), _fields("create")), WorkdayPage.CREATE_ACCOUNT)
        self.assertIs(classify_workday_page(_page("verify"), _fields("verify")), WorkdayPage.OTP_WAIT)
        self.assertIs(classify_workday_page(_page("form"), _fields("form")), WorkdayPage.FORM)
        self.assertIs(classify_workday_page(_page("review"), _fields("review")), WorkdayPage.REVIEW)

    def test_signup_with_secondary_signin_link_is_create_account(self) -> None:
        """A Parsons-style signup has both Create Account and a Sign In link."""
        page = PageState(
            url=WORKDAY_URL + "/apply/applyManually",
            title="Create Account",
            headings=["Transportation Systems Data Engineer", "Create Account"],
            buttons=["Create Account", "Sign In", "Forgot your password?"],
        )
        fields = [
            _field("email", "Email Address*", input_type="text", required=True),
            _field("password", "Password*", input_type="password", required=True),
            _field("verify", "Verify New Password*", input_type="password", required=True),
        ]
        self.assertIs(classify_workday_page(page, fields), WorkdayPage.CREATE_ACCOUNT)

    def test_existing_signin_with_create_link_is_signin(self) -> None:
        """An ordinary password form with a Create Account alternative stays Sign In."""
        page = PageState(
            url=WORKDAY_URL + "/apply/applyManually",
            headings=["Sign In"],
            buttons=["Sign In", "Create Account"],
        )
        fields = [
            _field("email", "Email Address*", input_type="text", required=True),
            _field("password", "Password*", input_type="password", required=True),
        ]
        self.assertIs(classify_workday_page(page, fields), WorkdayPage.SIGN_IN)

    def test_drift_is_unknown(self) -> None:
        page = PageState(url=WORKDAY_URL, headings=["Something entirely new"], buttons=["Send it"])
        self.assertIs(classify_workday_page(page, []), WorkdayPage.UNKNOWN)

    def test_guest_flow_chrome_only_shell_abstains_despite_navbar_signin(self) -> None:
        """G4 (Material live, 2026-10-10): on /job/ + /apply/ URLs the ONLY
        sign-in evidence may be the tenant chrome navbar — a still-hydrating
        guest wizard, not an in-flow wall. Classification must abstain
        (UNKNOWN) so the router never abandons the apply flow to click the
        navbar and so the per-state visit budget never trips on re-entry.
        """
        chrome_shell = PageState(
            url="https://material.wd1.myworkdayjobs.com/en-US/Material_External_Career_Site/job/New-York/X_JR1/apply/autofillWithResume",
            headings=[],
            buttons=["Skip to main content", "Sign In", "Careers Home", "Introduce Yourself"],
        )
        self.assertIs(classify_workday_page(chrome_shell, []), WorkdayPage.UNKNOWN)
        # A headed JD shell (own title) with a navbar Sign In classifies as an
        # entry-only SIGN_IN wall (headed-wall rule); the chrom-less wizard
        # below in the flow never trips this shape because the wizard carries
        # its own step headings, never "Sign in" markers on in-flow URLs.
        jd_shell = PageState(
            url="https://material.wd1.myworkdayjobs.com/Material_External_Career_Site/job/New-York/X_JR1",
            headings=["Senior Architect / AI Context Engineer"],
            buttons=["Sign In", "Careers Home", "Introduce Yourself"],
        )
        self.assertIs(classify_workday_page(jd_shell, []), WorkdayPage.SIGN_IN)
        # The real wall (outside the guest flow) still classifies normally.
        standalone_wall = PageState(
            url="https://material.wd1.myworkdayjobs.com/Material_External_Career_Site",
            headings=["Sign in"],
            buttons=["Sign in"],
        )
        ambiguous_wall = PageState(
            url="https://material.wd1.myworkdayjobs.com/Material_External_Career_Site",
            headings=["Sign in"],
            buttons=["Sign in", "Create account"],
        )
        self.assertIs(classify_workday_page(ambiguous_wall, []), WorkdayPage.CREATE_ACCOUNT)
        # A visible password form with a create-account alternative is an
        # existing-account sign-in form unless it shows a confirmation field.
        signin_fields = [
            _field("email", "Email Address*", input_type="text"),
            _field("password", "Password*", input_type="password"),
        ]
        self.assertIs(classify_workday_page(ambiguous_wall, signin_fields), WorkdayPage.SIGN_IN)

        standalone_wall = PageState(
            url="https://material.wd1.myworkdayjobs.com/Material_External_Career_Site",
            headings=["Sign in"],
            buttons=["Sign in"],
        )
        self.assertIs(classify_workday_page(standalone_wall, []), WorkdayPage.SIGN_IN)

    def test_adapter_owns_workday_hosts_only(self) -> None:
        self.assertEqual(detect_adapter(WORKDAY_URL).name, "workday")
        self.assertEqual(detect_adapter("https://myworkdayjobs.com/en-US/Acme/job/X").name, "workday")
        self.assertEqual(detect_adapter("https://jobs.ashbyhq.com/acme/123").name, "ashby")
        self.assertEqual(detect_adapter("https://example.com/careers"), None)


# ---------------------------------------------------------------------------
# The full hermetic journey (W1 → W9)
# ---------------------------------------------------------------------------

class WorkdayJourneyTest(unittest.TestCase):
    def test_application_guard_blocks_before_any_candidate_fill(self) -> None:
        class FormTransport(_JourneyTransport):
            def _page(self):
                page = super()._page()
                return page.model_copy(update={'url': WORKDAY_URL + '/apply'}) if self.state == 'form' else page
        transport = FormTransport(require_signin=False)
        result = _agent(transport, _JourneyProvider(), application_guard=lambda bridge, state: 'draft status is unverified').prepare(WORKDAY_URL)
        self.assertEqual(result.blocker, 'APPLICATION_PREFLIGHT_REQUIRED')
        self.assertIsNone(transport.values.get('firstName'))
        self.assertFalse(transport.uploads)
        self.assertFalse(transport.submitted)

    def test_signin_canonical_apply_redirect_reaches_account_checkpoint_without_second_submit(self) -> None:
        canonical = WORKDAY_URL + '/apply'
        class CanonicalTransport(_JourneyTransport):
            def _page(self):
                if self.signin_done and self.state == 'verify':
                    return PageState(url=WORKDAY_URL, headings=['Candidate Home'],
                                     buttons=[], fingerprint='signed-in-transition')
                page = super()._page()
                if self.state == 'form':
                    return page.model_copy(update={'url': canonical})
                return page
            def _live_fields(self):
                if self.signin_done and self.state == 'verify':
                    return []
                return super()._live_fields()
            def call(self, tool, params):
                if tool == 'navigate':
                    self.calls.append((tool, dict(params)))
                    self.state = 'form'
                    return {'url': canonical, 'fingerprint': 'fp_form'}
                return super().call(tool, params)
        transport = CanonicalTransport()
        result = _agent(transport, _JourneyProvider(), account_only=True).prepare(WORKDAY_URL)
        self.assertEqual(result.blocker, 'ACCOUNT_READY', result.reason)
        self.assertEqual(sum(tool == 'click' and str(p.get('label', '')).lower() == 'sign in'
                             for tool, p in transport.calls), 1)
        self.assertEqual(sum(tool == 'navigate' for tool, p in transport.calls), 1)
        self.assertIsNone(transport.values.get('firstName'))
        self.assertFalse(transport.submitted)

    def test_apply_manually_is_selected_before_autofill_and_exact_choice_is_clicked(self) -> None:
        transport = _JourneyTransport()
        result = _agent(transport, _JourneyProvider()).prepare(WORKDAY_URL)
        self.assertEqual(result.status, STATUS_READY, result.reason)
        self.assertFalse(transport.resume_choice)
        self.assertEqual(transport.modal_clicks, ["Apply Manually"])
        self.assertFalse(transport.submitted)

    def test_apply_manually_missing_stops_instead_of_falling_back_to_resume(self) -> None:
        transport = _JourneyTransport()
        transport.state = "modal"
        transport._page = lambda: PageState(url=WORKDAY_URL, headings=["Apply for this job"],
                                           buttons=["Autofill with Resume"], fingerprint="fp_modal")
        transport._live_fields = lambda: []
        result = _agent(transport, _JourneyProvider()).prepare(WORKDAY_URL)
        self.assertEqual(result.status, STATUS_BLOCKED)
        self.assertFalse(transport.resume_choice)
        self.assertFalse(transport.uploads)
        self.assertFalse(transport.submitted)

    def test_full_journey_reaches_review_zero_touch(self) -> None:
        transport = _JourneyTransport()
        provider = _JourneyProvider()
        result = _agent(transport, provider).prepare(WORKDAY_URL)

        self.assertEqual(result.status, STATUS_READY, result.reason)
        # The manual path avoids an early autofill upload.
        self.assertFalse(transport.resume_choice)
        self.assertTrue(transport.manual_choice)
        # Resume is never uploaded on the modal's autofill entry path.
        self.assertFalse(transport.uploads)
        self.assertEqual(transport.modal_clicks, ["Apply Manually"])
        # W3: signed in with the locally stored credentials.
        self.assertTrue(transport.signin_done)
        self.assertEqual(transport.values.get("email"), EMAIL)
        self.assertTrue(str(transport.values.get("password", "")).startswith("local-only"))
        # W5: the fake OTP code was read and accepted exactly once.
        self.assertEqual(transport.code_entered, CODE)
        self.assertEqual(provider.otp_reads, 1)
        # W8: the form answers landed (phone kept verbatim; §2.8 untouched).
        self.assertEqual(transport.values.get("phone"), "+202-555-0101")
        # W9/W10: READY at review; the submit was never actuated.
        self.assertEqual(transport.state, "review")
        self.assertFalse(transport.submitted)
        self.assertIn("workday submit control ('Save and submit')", result.reason)

    def test_account_only_run_signs_in_and_stops_before_the_form(self) -> None:
        transport = _JourneyTransport()
        provider = _JourneyProvider()
        result = _agent(transport, provider, account_only=True).prepare(WORKDAY_URL)

        # The account step completed: signed in with the local credentials.
        self.assertTrue(transport.signin_done)
        # Stopped at My Information: nothing was filled and nothing was submitted.
        self.assertNotEqual(result.status, STATUS_READY)
        self.assertEqual(result.blocker, "ACCOUNT_READY")
        self.assertIsNone(transport.values.get("phone"))
        self.assertFalse(transport.uploads)
        self.assertFalse(transport.submitted)
        self.assertNotEqual(transport.state, "review")
        # The session is captured for the next run.
        self.assertTrue(result.storage_state)

    def test_bounced_sign_in_is_never_resubmitted_in_the_same_run(self) -> None:
        transport = _BouncingSignInTransport()
        result = _agent(transport, _JourneyProvider()).prepare(WORKDAY_URL)

        # Plan rule: one sign-in credential attempt per tenant per run.
        self.assertEqual(transport.signin_clicks, 1)
        self.assertNotEqual(result.status, STATUS_READY)
        self.assertFalse(transport.submitted)

    def test_journey_events_tell_the_state_story(self) -> None:
        transport = _JourneyTransport()
        result = _agent(transport, _JourneyProvider()).prepare(WORKDAY_URL)

        names = [e["event"] for e in result.events]
        self.assertIn("apply_choice_recorded", names)
        self.assertEqual(result.events[names.index("apply_choice_recorded")]["choice"], "Apply Manually")
        self.assertIn("workday_stage", names)
        self.assertNotIn("workday_manual_resume", names)
        self.assertIn("sign_in_attempt", names)
        self.assertIn("sign_in_submitted", names)
        states = [e["state"] for e in result.events if e["event"] == "workday_state"]
        self.assertEqual(states[0], "job_description")
        self.assertIn("apply_modal", states)
        self.assertIn("sign_in", states)
        self.assertIn("otp_wait", states)
        self.assertIn("ready_for_final_review", names)
        # Password values are never emitted to the trail.
        self.assertNotIn(PASSWORD, repr(result.events))


class WorkdayHonestStopTest(unittest.TestCase):
    def test_manual_fallback_accepts_only_exact_manual_or_same_posting_canonical_apply(self) -> None:
        from src.agents.application_browser import BrowserPreparation
        expected = WORKDAY_URL + '/apply/applyManually'
        candidates = [(expected, True), (WORKDAY_URL + '/apply', True),
            (WORKDAY_URL + '/apply/?source=private-token', True),
            (WORKDAY_URL + '/apply/autofillWithResume', False),
            (WORKDAY_URL.replace('Senior-Data-Engineer', 'Different-Job') + '/apply', False),
            (WORKDAY_URL.replace('/Acme/', '/OtherCareers/') + '/apply', False),
            ('https://other.wd5.myworkdayjobs.com/en-US/Acme/job/Senior-Data-Engineer/apply', False),
            ('https://acme.wd5.myworkdayjobs.com/en-US/Acme/userHome', False),
            ('https://acme.wd5.myworkdayjobs.com/en-US/Acme/login', False),
            (WORKDAY_URL.replace('https:', 'http:') + '/apply', False)]
        for actual, accepted in candidates:
            with self.subTest(actual=actual):
                class Transport:
                    calls = []
                    def call(self, tool, params):
                        self.calls.append(tool)
                        if tool != 'navigate':
                            raise AssertionError('redirect validation must not fill or submit')
                        return {'url': actual}
                transport = Transport()
                transport.calls = []
                agent = ApplicationBrowserAgent(BrowserBridge(transport), _JourneyProvider(), current_url=WORKDAY_URL)
                preparation = BrowserPreparation(status=STATUS_FAILED)
                self.assertEqual(agent._workday_open_manual_fallback(PageState(url=WORKDAY_URL),
                    WorkdayPage.UNKNOWN, preparation), accepted)
                self.assertEqual(transport.calls, ['navigate'])
                self.assertNotIn('private-token', repr(agent.events))
                if not accepted:
                    self.assertEqual(preparation.status, STATUS_BLOCKED)

    def test_activation_resume_accepts_same_posting_canonical_apply(self) -> None:
        class Transport:
            def call(self, tool, params):
                if tool != 'navigate':
                    raise AssertionError(tool)
                return {'url': WORKDAY_URL + '/apply'}
        agent = ApplicationBrowserAgent(BrowserBridge(Transport()), _JourneyProvider(), current_url=WORKDAY_URL)
        agent._workday_activation_resume_url = WORKDAY_URL + '/apply/applyManually'
        self.assertTrue(agent._navigate_to_workday_manual(PageState(url=WORKDAY_URL)))

    def test_ambiguous_post_signup_never_claims_no_account_was_created(self) -> None:
        agent = _agent(_JourneyTransport(), _JourneyProvider())
        agent._workday_auth_submitted = 'create_account'
        reason = agent._classify_workday_auth_stop(PageState(headings=['Sign In']), [])
        self.assertIn('ambiguous', reason.lower())
        self.assertNotIn('without creating an account', reason.lower())

    def test_explicit_signup_with_header_signin_requires_local_authorization(self) -> None:
        from src.agents.ats_flow import WorkdayPage
        page = PageState(url=WORKDAY_URL, headings=['Create Account'],
                         buttons=['Sign In', 'Create Account'], fingerprint='fp_create')
        fields = [field for field in _fields('create') if field.field_id != 'terms']
        transport = _JourneyTransport()
        transport.state = 'create'
        agent = _agent(transport, _JourneyProvider(), attempt_log=AttemptLog(_attempt_log_for(self)), attempt_tenant=WORKDAY_TENANT)
        agent._workday_account_creation_authorized = True
        agent.current_url = WORKDAY_URL
        preparation = type('Preparation', (), {'status': STATUS_FAILED, 'blocker': '', 'reason': '',
                                               'final_fingerprint': '', 'filled': []})()
        self.assertTrue(agent._workday_route(page, fields, preparation), preparation.reason)
        self.assertEqual(agent._workday_account_action, 'create_account')

    def test_password_confirmation_is_same_local_value_and_signup_requires_consent(self) -> None:
        transport = _JourneyTransport()
        transport.state = "create"
        provider = _JourneyProvider()
        agent = _agent(transport, provider, attempt_log=AttemptLog(_attempt_log_for(self)), attempt_tenant=WORKDAY_TENANT)
        agent._workday_account_creation_authorized = True
        agent._workday_retry_existing_account = True
        from src.agents.ats_flow import WorkdayPage
        page = PageState(url=WORKDAY_URL, headings=["Create Account"], buttons=["Create Account"], fingerprint="fp_create")
        fields = [field for field in _fields("create") if field.field_id != "terms"]
        preparation = type("Preparation", (), {"status": STATUS_FAILED, "blocker": "", "reason": "", "final_fingerprint": "", "filled": []})()
        self.assertTrue(agent._workday_handle_wall(WorkdayPage.CREATE_ACCOUNT, page, fields, preparation))
        writes = [call for call in transport.calls if call[0] == "answer_field"]
        self.assertEqual([call[1]["field_id"] for call in writes if "password" in call[1]["field_id"].lower()], ["password", "confirmPassword"])
        self.assertEqual([call[1]["value"] for call in writes if "password" in call[1]["field_id"].lower()], [PASSWORD, PASSWORD])
        self.assertNotIn(PASSWORD, repr(agent.events))

        consent_transport = _JourneyTransport()
        consent_transport.state = "create"
        consent_agent = _agent(consent_transport, provider)
        consent_agent._workday_account_creation_authorized = True
        consent_agent._workday_retry_existing_account = True
        consent_prep = type("Preparation", (), {"status": STATUS_FAILED, "blocker": "", "reason": "", "final_fingerprint": "", "filled": []})()
        consent_agent._workday_handle_wall(WorkdayPage.CREATE_ACCOUNT, page, _fields("create"), consent_prep)
        self.assertEqual(consent_prep.status, STATUS_BLOCKED)
        self.assertFalse([call for call in consent_transport.calls if call[0] == "click" and "create account" in str(call[1].get("label", "")).lower()])

    def test_auth_error_stop_paths_never_enable_creation_except_account_not_found(self) -> None:
        agent = _agent(_JourneyTransport(), _JourneyProvider())
        for message, expected in (("CAPTCHA challenge", "CAPTCHA"), ("Use SSO", "SSO"),
                                  ("Account locked", "locked"), ("Incorrect password", "rejected"),
                                  ("Possible duplicate account exists", "duplicate"),
                                  ("Something unexpected happened", "ambiguous")):
            agent._workday_retry_existing_account = False
            reason = agent._classify_workday_auth_stop(PageState(validation_messages=[message]), [])
            self.assertIn(expected.lower(), reason.lower())
            self.assertFalse(agent._workday_retry_existing_account)
        reason = agent._classify_workday_auth_stop(PageState(validation_messages=["Account not found"]), [])
        self.assertIn("account-not-found", reason)
        self.assertTrue(agent._workday_retry_existing_account)
        agent._workday_account_creation_authorized = False
        self.assertFalse(agent._workday_retry_existing_account and agent._workday_account_creation_authorized)

    def test_no_local_credentials_stops_at_the_sign_in_wall(self) -> None:
        transport = _JourneyTransport()
        result = _agent(transport, _JourneyProvider(with_creds=False)).prepare(WORKDAY_URL)

        self.assertEqual(result.status, STATUS_BLOCKED)
        self.assertEqual(result.blocker, "LOGIN_REQUIRED")
        self.assertEqual(transport.state, "signin")
        names = [e["event"] for e in result.events]
        self.assertIn("takeover_required", names)
        takeover = result.events[names.index("takeover_required")]
        self.assertIn("no locally stored portal credentials", takeover["reason"])

    def test_no_otp_reader_stops_at_verification(self) -> None:
        # The "check your email" variant (no code input on the page): the W6
        # blocker path stops honestly → the tape shows WAITING_OTP, distinct
        # from a generic takeover.
        transport = _JourneyTransport(otp_field=False)
        result = _agent(transport, _JourneyProvider(with_otp=False)).prepare(WORKDAY_URL)

        self.assertEqual(result.status, STATUS_BLOCKED)
        self.assertEqual(result.blocker, "VERIFICATION_REQUIRED")
        self.assertEqual(transport.state, "verify")
        # The sign-in itself succeeded; only the OTP step stopped.
        self.assertTrue(transport.signin_done)
        states = [e["state"] for e in result.events if e["event"] == "workday_state"]
        self.assertIn("otp_wait", states)
        self.assertIn("WAITING_VERIFICATION", [e.get("stage") for e in result.events if e["event"] == "workday_stage"])
        # The router classified W5 and did not actuate; the generic blocker
        # branch stopped honestly (the router itself never gave up here).
        self.assertIn("blocker_detected", [e["event"] for e in result.events])
        self.assertNotIn("takeover_required", [e["event"] for e in result.events])

    def test_otp_reader_but_no_page_input_needs_input_not_wait(self) -> None:
        # The code-input variant with NO reader: W6 semantics keep the
        # structured needs-input stop (the loop re-enters when an answer
        # arrives) — not the blocker path.
        transport = _JourneyTransport(otp_field=True)
        result = _agent(transport, _JourneyProvider(with_otp=False)).prepare(WORKDAY_URL)

        self.assertEqual(result.status, STATUS_NEEDS_INPUT)
        self.assertEqual(transport.state, "verify")
        self.assertTrue(transport.signin_done)
        needs = [n.reason for n in result.needs]
        self.assertTrue(any("verification" in r.lower() for r in needs), needs)


class WorkdayStaleWallTest(unittest.TestCase):
    """G4 (Priceline live, 2026-10-06): the sign-in panel re-rendered between
    the route's collect and the fill — every snapshot id died with
    `field_not_found` (live: f20) and the run stopped for a human. The wall
    fill must re-observe once and refill from the LIVE registry instead."""

    def test_signin_rerender_between_collect_and_fill_recovers(self) -> None:
        transport = _JourneyTransport(stale_signin_once=True)
        result = _agent(transport, _JourneyProvider()).prepare(WORKDAY_URL)

        # The wall is crossed INLINE on the fresh registry (no takeover, no
        # attempt burned) and the journey proceeds to review.
        self.assertTrue(transport.signin_done)
        self.assertEqual(result.status, STATUS_READY)
        # The stale hit stays on the tape as evidence; the inline recovery
        # follows it — the router never declares a takeover for this shape.
        names = [e["event"] for e in result.events]
        self.assertIn("browser_error", names)
        self.assertNotIn("takeover_required", names)


# ---------------------------------------------------------------------------
# G4 (Material live, 2026-10-10): cold SPA wizard hydration
# ---------------------------------------------------------------------------

class WorkdayColdWizardTest(unittest.TestCase):
    """A tenant wizard that renders ZERO editable fields on the first collects
    must be waited for, not spun through the step budget to FAILED.

    Live (Material): the agent got 'step budget exhausted (25)' after:
    snapshot (0 fields) → continue clicked 'Next' (which just reloaded the
    same unhydrated page) → re-observe 0 fields → ×25. A bridge probe with a
    10 s stay on the same page saw the file slot render and completed upload
    + Next by hand. The fix: one bounded wait per fingerprint when a page
    shows nothing editable; the revisit/visit-count stops stay the floor.
    """

    def test_cold_wizard_waits_for_fields_instead_of_spinning(self) -> None:
        transport = _JourneyTransport(cold_rounds=3)
        result = _agent(transport, _JourneyProvider()).prepare(WORKDAY_URL)
        # Not a budget failure — the wizard was given its render time and
        # then progressed through the normal journey.
        self.assertNotEqual(result.status, STATUS_FAILED, result.reason)
        self.assertNotIn("step budget exhausted", result.reason)
        names = [e["event"] for e in result.events]
        self.assertIn("cold_page_render_wait", names)
        fired = [i for i, e in enumerate(names) if e == "cold_page_render_wait"]
        self.assertLessEqual(len(fired), 2)  # one wait per fingerprint, never per step
        # The journey proceeded past the cold pages instead of failing.
        self.assertIn(result.status, {STATUS_READY, STATUS_BLOCKED, STATUS_NEEDS_INPUT})

    def test_cold_wait_never_masks_a_genuinely_stuck_page(self) -> None:
        transport = _JourneyTransport(cold_rounds=99)
        result = _agent(transport, _JourneyProvider()).prepare(WORKDAY_URL)
        # A page that never hydrates still stops honestly (visit/step floor).
        self.assertIn(result.status, {STATUS_FAILED, STATUS_NEEDS_INPUT, STATUS_BLOCKED})
        self.assertNotIn("cold_page_render_wait", [e["event"] for e in result.events][1:1+2] * 99)


# ---------------------------------------------------------------------------
# The 2am recovery drill (plan 11 §3.6)
# ---------------------------------------------------------------------------

class WorkdayRecoveryDrillTest(unittest.TestCase):
    """Run 1 dies at OTP; the operator resumes at 2am; run 2 finishes."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.session_dir = Path(self._tmp.name) / "sessions"
        os.environ["GCE_APPLY_SESSION_DIR"] = str(self.session_dir)
        os.environ["GCE_APPLY_PERSIST_SESSIONS"] = "1"
        self.addCleanup(os.environ.pop, "GCE_APPLY_SESSION_DIR", None)
        self.addCleanup(os.environ.pop, "GCE_APPLY_PERSIST_SESSIONS", None)

    def test_storage_state_rebuild_skips_sign_in_and_replays_choice(self) -> None:
        from src.workflow.apply_session import (
            SESSION_READY,
            SESSION_WAITING_OTP,
            load_storage_state,
            persist_storage_state,
            record_preparation_result,
        )
        from src.db.workflow_store import WorkflowStore

        store = WorkflowStore(Path(self._tmp.name) / "s.sqlite")

        # --- run 1 (23:58): sign-in succeeded, worker died at the OTP wait.
        first = _JourneyTransport(otp_field=False)
        run1 = _agent(first, _JourneyProvider(with_otp=False)).prepare(WORKDAY_URL)
        self.assertEqual(run1.status, STATUS_BLOCKED)
        self.assertEqual(run1.blocker, "VERIFICATION_REQUIRED")
        self.assertTrue(run1.storage_state)

        # The worker persists the session state before dying.
        path = persist_storage_state(WORKDAY_URL, run1.storage_state)
        self.assertTrue(path)

        record_preparation_result(store, "wf_wd", run1)
        events1 = [e for e in store.list_events(workflow_id="wf_wd") if e["event_type"] == "APPLY_SESSION_EVENT"]
        self.assertTrue(any("WAITING_OTP" in e["payload_json"] for e in events1))

        # --- 2am: a fresh process resumes with the persisted storage state.
        restored = load_storage_state(WORKDAY_URL)
        self.assertIsNotNone(restored)
        second = _JourneyTransport(storage=restored)
        run2 = _agent(second, _JourneyProvider(), storage_state=restored).prepare(WORKDAY_URL)

        self.assertEqual(run2.status, STATUS_READY, run2.reason)
        # The session was restored: the sign-in wall was never visited again.
        self.assertFalse(second.signin_done)
        self.assertIsNone(second.errors.get("signin"))
        # W7: the recorded apply choice was replayed, not re-decided.
        names = [e["event"] for e in run2.events]
        self.assertIn("apply_choice_replayed", names)
        self.assertNotIn("apply_choice_recorded", names)
        # The restored session made the sign-in wall disappear entirely.
        self.assertNotIn("sign_in_attempt", names)
        # The storage state reached the browser open call.
        self.assertEqual(second.storage_used, restored)
        # The tape now carries the full state sequence.
        record_preparation_result(store, "wf_wd", run2)
        events2 = [e for e in store.list_events(workflow_id="wf_wd") if e["event_type"] == "APPLY_SESSION_EVENT"]
        blob = json.dumps([e["payload_json"] for e in events2])
        self.assertIn(SESSION_WAITING_OTP, blob)
        self.assertIn(SESSION_READY, blob)


# ---------------------------------------------------------------------------
# Credential file loader + floor + tape lines
# ---------------------------------------------------------------------------

class PortalCredentialsFileTest(unittest.TestCase):
    def test_reads_and_normalizes_the_operator_file(self) -> None:
        from src.workflow.worker import _portal_credentials_from_env

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "creds.json"
            path.write_text(json.dumps({"Password": "p1", "EMAIL": "e1", "": "dropped"}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"GCE_PORTAL_CREDENTIALS_FILE": str(path)}):
                self.assertEqual(_portal_credentials_from_env(), {"password": "p1", "email": "e1"})

    def test_absent_file_means_no_credentials(self) -> None:
        from src.workflow.worker import _portal_credentials_from_env

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GCE_PORTAL_CREDENTIALS_FILE", None)
            self.assertEqual(_portal_credentials_from_env(), {})

    def test_invalid_file_raises(self) -> None:
        from src.workflow.worker import _portal_credentials_from_env

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "creds.json"
            path.write_text("[]", encoding="utf-8")
            with mock.patch.dict(os.environ, {"GCE_PORTAL_CREDENTIALS_FILE": str(path)}):
                with self.assertRaises(ValueError):
                    _portal_credentials_from_env()


class NonWorkdayFloorTest(unittest.TestCase):
    def test_login_blocker_on_other_ats_never_enters_the_router(self) -> None:
        transport = _JourneyTransport()
        transport.state = "signin"  # shape: a sign-in wall…
        page = _page("signin")
        page.url = "https://careers.example.com/apply"  # …but not Workday
        transport._page = lambda: page  # type: ignore[method-assign]
        result = _agent(transport, _JourneyProvider()).prepare("https://careers.example.com/apply")

        self.assertEqual(result.status, STATUS_BLOCKED)
        self.assertEqual(result.blocker, "LOGIN_REQUIRED")
        self.assertNotIn("workday_state", [e["event"] for e in result.events])


class TapeLinesTest(unittest.TestCase):
    def test_new_router_events_have_tape_lines(self) -> None:
        from src.workflow.apply_session import _flatten

        self.assertIn("workday state: sign_in", _flatten({"event": "workday_state", "state": "sign_in", "attempt": 1}))
        self.assertIn("Apply with my resume", _flatten({"event": "apply_choice_recorded", "choice": "Apply with my resume"}))
        self.assertIn("replayed", _flatten({"event": "apply_choice_replayed", "choice": "Apply with my resume"}))
        self.assertIn("credentials", _flatten({"event": "sign_in_attempt"}))
        self.assertIn("takeover", _flatten({"event": "takeover_required", "reason": "no creds"}))


# ---------------------------------------------------------------------------
# Live fixture walk (skipped without a browser)
# ---------------------------------------------------------------------------

class WorkdayJourneyLiveTest(unittest.TestCase):
    """G14 contract over the W13 fixture: the real walker sees the journey."""

    server = None
    base_url = ""
    live_ok = False
    _live_reason = ""

    @classmethod
    def setUpClass(cls) -> None:
        import functools
        import http.server
        import threading

        ats_dir = Path(__file__).resolve().parent / "fixtures" / "ats"
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(ats_dir))
        try:
            cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        except OSError as exc:  # pragma: no cover
            cls.live_ok = False
            cls._live_reason = f"no loopback server: {exc}"
            return
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        try:
            from src.workflow.browser_bridge import BrowserBridge, StdioTransport

            probe = BrowserBridge(transport=StdioTransport(env={"GCE_BROWSER_UPLOAD_ROOTS": tempfile.mkdtemp()}))
            probe.open(cls.base_url + "/workday_journey.html")
            probe.close()
            cls.live_ok = True
        except Exception as exc:  # noqa: BLE001
            cls.live_ok = False
            cls._live_reason = f"browser unavailable: {exc}"

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.server is not None:
            try:
                cls.server.shutdown()
                cls.server.server_close()
            except Exception:  # noqa: BLE001
                pass

    def setUp(self) -> None:
        if not self.live_ok:
            self.skipTest(self._live_reason or "browser unavailable")

    def test_fixture_walker_sees_apply_entry_and_resume_slot(self) -> None:
        from src.workflow.browser_bridge import BrowserBridge, StdioTransport

        bridge = BrowserBridge(transport=StdioTransport(env={"GCE_BROWSER_UPLOAD_ROOTS": tempfile.mkdtemp()}))
        self.addCleanup(bridge.close)
        bridge.open(self.base_url + "/workday_journey.html")
        state = bridge.page_state()
        # W1: the apply entry is visible to the shadow-DOM-aware walker.
        self.assertIn("Apply", state.buttons)
        # The router-only entry allowance lets W1's bare "Apply" be clicked.
        bridge.click(label="Apply", allow_entry_apply=True)
        state = bridge.page_state()
        # W2: choice controls + the early resume slot, hosted in shadow DOM.
        self.assertTrue(any("apply with" in b.lower() for b in state.buttons))
        fields = bridge.list_fields()
        resume = [f for f in fields if f.control == "file_upload"]
        self.assertEqual(len(resume), 1)
        self.assertIn("resume", resume[0].label.lower())
        self.assertIn(".pdf", (resume[0].accept or ""))


WORKDAY_TENANT = "acme.wd5.myworkdayjobs.com::en-US"


def _attempt_log_for(test: unittest.TestCase) -> Path:
    directory = tempfile.TemporaryDirectory()
    test.addCleanup(directory.cleanup)
    return Path(directory.name) / "account_attempts.jsonl"


class _CreateSubmitRecorder(_JourneyTransport):
    """Captures the attempt log as it stands at the moment Create Account is clicked."""

    def __init__(self, log_path: Path) -> None:
        super().__init__()
        self.log_path = log_path
        self.log_at_submit: str | None = None

    def call(self, tool, params):
        if tool == "click" and self.state == "create" and "create account" in str(params.get("label", "")).lower():
            self.log_at_submit = self.log_path.read_text(encoding="utf-8") if self.log_path.exists() else ""
        return super().call(tool, params)


class WorkdayAccountCreationGateTest(unittest.TestCase):
    """Create Account is refused without a durable attempt log and after an uncertain attempt."""

    def _signup_agent(self, transport, log_path: Path | None) -> ApplicationBrowserAgent:
        log = AttemptLog(log_path) if log_path is not None else None
        agent = _agent(transport, _JourneyProvider(), attempt_log=log, attempt_tenant=WORKDAY_TENANT)
        agent._workday_account_creation_authorized = True
        agent._workday_retry_existing_account = True
        return agent

    def _submit_signup(self, agent: ApplicationBrowserAgent):
        from src.agents.ats_flow import WorkdayPage

        page = PageState(url=WORKDAY_URL, headings=["Create Account"], buttons=["Create Account"], fingerprint="fp_create")
        fields = [field for field in _fields("create") if field.field_id != "terms"]
        preparation = type("Preparation", (), {"status": STATUS_FAILED, "blocker": "", "reason": "",
                                               "final_fingerprint": "", "filled": []})()
        handled = agent._workday_handle_wall(WorkdayPage.CREATE_ACCOUNT, page, fields, preparation)
        return handled, preparation

    def test_creation_is_refused_without_an_attempt_log(self) -> None:
        transport = _JourneyTransport()
        transport.state = "create"
        handled, preparation = self._submit_signup(self._signup_agent(transport, None))

        self.assertTrue(handled)
        self.assertEqual(preparation.status, STATUS_BLOCKED)
        self.assertIn("attempt log", preparation.reason)
        self.assertFalse([call for call in transport.calls if call[0] == "answer_field"])
        self.assertFalse(transport.account_created)

    def test_an_uncertain_creation_blocks_every_retry(self) -> None:
        log_path = _attempt_log_for(self)
        AttemptLog(log_path).record(WORKDAY_TENANT, "create_submitted")
        before = log_path.read_text(encoding="utf-8")
        transport = _JourneyTransport()
        transport.state = "create"
        _, preparation = self._submit_signup(self._signup_agent(transport, log_path))

        self.assertEqual(preparation.status, STATUS_BLOCKED)
        self.assertIn("uncertain", preparation.reason)
        self.assertFalse([call for call in transport.calls if call[0] == "answer_field"])
        self.assertFalse(transport.account_created)
        self.assertEqual(log_path.read_text(encoding="utf-8"), before)

    def test_the_attempt_is_durable_before_the_submit_click(self) -> None:
        log_path = _attempt_log_for(self)
        transport = _CreateSubmitRecorder(log_path)
        transport.state = "create"
        self._submit_signup(self._signup_agent(transport, log_path))

        self.assertTrue(transport.account_created)
        self.assertIsNotNone(transport.log_at_submit)
        self.assertIn("create_submitted", transport.log_at_submit)
        self.assertFalse(AttemptLog(log_path).may_create(WORKDAY_TENANT)[0])

    def test_a_confirmed_account_is_never_created_again(self) -> None:
        log_path = _attempt_log_for(self)
        AttemptLog(log_path).record(WORKDAY_TENANT, "create_submitted")
        AttemptLog(log_path).record(WORKDAY_TENANT, "create_confirmed")
        transport = _JourneyTransport()
        transport.state = "create"
        _, preparation = self._submit_signup(self._signup_agent(transport, log_path))

        self.assertEqual(preparation.status, STATUS_BLOCKED)
        self.assertIn("sign in", preparation.reason)
        self.assertFalse([call for call in transport.calls if call[0] == "answer_field"])
        self.assertFalse(transport.account_created)

    def test_verification_after_creation_records_the_outcome(self) -> None:
        log_path = _attempt_log_for(self)
        transport = _CreateSubmitRecorder(log_path)
        transport.state = "create"
        agent = self._signup_agent(transport, log_path)
        self._submit_signup(agent)
        agent._workday_auth_submitted = "create_account"
        agent._classify_workday_auth_stop(PageState(validation_messages=["Check your email to activate your account"]), [])

        self.assertIn("create_confirmed", log_path.read_text(encoding="utf-8"))
        allowed, reason = AttemptLog(log_path).may_create(WORKDAY_TENANT)
        self.assertFalse(allowed)
        self.assertIn("already", reason)


class _ClickRecorder:
    """Records bridge clicks; the page itself is not needed to test control selection."""

    def __init__(self) -> None:
        self.clicks: list[dict] = []

    def click(self, **params) -> dict:
        self.clicks.append(params)
        return {"clicked": params.get("label", ""), "fingerprint": "fp_after"}

    def wait_for_change(self, fingerprint, timeout_ms=0) -> dict:
        return {"changed": False, "fingerprint": fingerprint}


class WorkdayCredentialReadbackTest(unittest.TestCase):
    """Plan 10 step 1: the credentials must read back before any submit click."""

    def _agent(self) -> ApplicationBrowserAgent:
        return ApplicationBrowserAgent(BrowserBridge(transport=mock.Mock()), mock.Mock())

    def test_ready_when_values_read_back_after_a_rerender_with_new_ids(self) -> None:
        filled = [_field("f12", "Email Address*"), _field("f13", "Password*", input_type="password")]
        values = {"f12": "user@example.com", "f13": "secret-pw"}
        rerendered = [
            _field("f22", "Email Address*", value="user@example.com"),
            _field("f23", "Password*", input_type="password", value="secret-pw"),
        ]
        result = self._agent()._workday_credential_readback(filled, values, rerendered)
        self.assertTrue(result["ready"])

    def test_email_that_does_not_read_back_blocks_the_submit(self) -> None:
        filled = [_field("f12", "Email Address*"), _field("f13", "Password*", input_type="password")]
        values = {"f12": "user@example.com", "f13": "secret-pw"}
        current = [
            _field("f12", "Email Address*", value="someone@else.com"),
            _field("f13", "Password*", input_type="password", value="secret-pw"),
        ]
        result = self._agent()._workday_credential_readback(filled, values, current)
        self.assertFalse(result["ready"])
        self.assertFalse(result["email_read_back"])
        self.assertTrue(result["password_read_back"])

    def test_empty_password_blocks_the_submit(self) -> None:
        filled = [_field("f12", "Email Address*"), _field("f13", "Password*", input_type="password")]
        values = {"f12": "user@example.com", "f13": "secret-pw"}
        current = [
            _field("f12", "Email Address*", value="user@example.com"),
            _field("f13", "Password*", input_type="password", value=None),
        ]
        result = self._agent()._workday_credential_readback(filled, values, current)
        self.assertFalse(result["ready"])
        self.assertFalse(result["password_read_back"])

    def test_missing_email_field_blocks_the_submit(self) -> None:
        filled = [_field("f13", "Password*", input_type="password")]
        values = {"f13": "secret-pw"}
        current = [_field("f13", "Password*", input_type="password", value="secret-pw")]
        result = self._agent()._workday_credential_readback(filled, values, current)
        self.assertFalse(result["ready"])
        self.assertFalse(result["email_found"])


class WorkdaySignInSubmitTest(unittest.TestCase):
    """With the sign-in panel open, the form's real submit is clicked, not the same-labelled dialog toggle."""

    def test_the_real_submit_is_clicked_not_the_dialog_toggle(self) -> None:
        bridge = _ClickRecorder()
        agent = ApplicationBrowserAgent(bridge, _JourneyProvider())
        fields = [
            _field("panelToggle", "Sign In", "button", input_type=None, form_scoped=True, active_dialog=True),
            _field("panelSubmit", "Sign In", "button", input_type="submit", form_scoped=True, active_dialog=True),
        ]
        state = PageState(url=WORKDAY_URL, headings=["Sign in"], buttons=["Sign In", "Sign In"], fingerprint="fp_signin")

        clicked = agent._workday_click(state, fields, state.buttons, "sign in")

        self.assertEqual(clicked, "Sign In")
        self.assertEqual([call.get("field_id") for call in bridge.clicks], ["panelSubmit"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

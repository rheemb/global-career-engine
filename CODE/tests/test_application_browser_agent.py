"""Phase 2 agent tests: observe/act/observe behavior with a scripted transport.

Hermetic: no Chromium, no network. A FakeTransport emulates the MCP-style
tool boundary with scripted pages (conditional fields, multi-step flows,
blockers, validation, stale references, submit refusal).
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from typing import Any

from agents.application_browser import (
    STATUS_BLOCKED,
    STATUS_FAILED,
    STATUS_NEEDS_INPUT,
    STATUS_READY,
    ApplicationBrowserAgent,
    FixtureAnswerProvider,
)
from workflow.browser_bridge import BrowserBridge, BrowserToolError


def _field(fid, label, control, **extra):
    base = {
        "field_id": fid, "label": label, "control": control,
        "required": False, "disabled": False, "readonly": False,
        "visible": True, "value": None, "checked": False,
        "options": [], "frame": "main", "invalid": False,
    }
    base.update(extra)
    return base


class FakeTransport:
    """Scripted pages: each page has fields/buttons; answering can swap pages."""

    SUBMIT_LABELS = {"submit application", "apply"}

    def __init__(self, pages: list[dict[str, Any]], *, start: int = 0) -> None:
        self.pages = pages
        self.index = start
        self.calls: list[tuple[str, dict]] = []
        self.submit_attempts = 0
        self.closed = False
        self.values: dict[str, Any] = {}

    def _page(self) -> dict[str, Any]:
        return self.pages[self.index]

    def call(self, tool: str, params: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((tool, dict(params)))
        page = self._page()
        if tool == "open":
            return {"session_id": "fake", "url": params.get("url", ""), "fingerprint": page["fp"]}
        if tool == "page_state":
            return {
                "session_id": "fake", "url": "http://fake/", "title": "Fake",
                "headings": page.get("headings", []),
                "field_labels": [f["label"] for f in page.get("fields", [])],
                "buttons": page.get("buttons", []),
                "submit_buttons": [b for b in page.get("buttons", []) if b.lower() in self.SUBMIT_LABELS],
                "continue_buttons": [b for b in page.get("buttons", []) if b.lower() in ("next", "continue")],
                "dialogs": [], "validation_messages": page.get("validation", []),
                "blockers": page.get("blockers", []), "loading": False,
                "fingerprint": page["fp"],
            }
        if tool == "list_fields":
            return {"fields": page.get("fields", []), "fingerprint": page["fp"]}
        if tool == "answer_field":
            fid = params.get("field_id", "")
            known = {f["field_id"] for f in page.get("fields", [])}
            if fid not in known:
                raise BrowserToolError("stale_field", f"element for {fid} disappeared")
            if page.get("missing_option_for") == fid:
                raise BrowserToolError("option_not_found", "option not available")
            self.values[fid] = params.get("value")
            # Model committed browser state, not just an actuation log. Review
            # verification must see real values/checked state on re-observation.
            target = next(f for f in page.get('fields', []) if f['field_id'] == fid)
            target['value'] = params.get('value')
            if target.get('control') in {'radio', 'checkbox', 'toggle'}:
                target['checked'] = (True if target.get('control') == 'radio' else
                                     str(params.get('value')).lower() in {'yes', 'true', '1', 'on', 'checked'})
            if page.get("reveal"):
                name, target = page["reveal"]
                if fid == name:
                    self.index = target
            return {"field_id": fid, "control": "textbox", "value_set": params.get("value"), "fingerprint": self._page()["fp"]}
        if tool == "upload":
            self.values[params.get("field_id", "")] = params.get("file_path")
            return {"field_id": params.get("field_id", ""), "filename": "resume.pdf"}
        if tool == "click":
            label = str(params.get("label", "")).lower()
            if label in self.SUBMIT_LABELS:
                self.submit_attempts += 1
                raise BrowserToolError("submit_not_allowed", "refusing to click final-submission control",
                                       details={"ready_for_final_review": True})
            return {"clicked": label, "fingerprint": page["fp"]}
        if tool == "continue":
            if any(b.lower() in self.SUBMIT_LABELS for b in page.get("buttons", [])):
                return {"clicked": None, "ready_for_final_review": True,
                        "submit_buttons": page.get("buttons", []), "fingerprint": page["fp"]}
            if "Next" in page.get("buttons", []) or "Continue" in page.get("buttons", []):
                if self.index + 1 < len(self.pages):
                    self.index += 1
                    return {"clicked": "Next", "changed": True, "fingerprint": self._page()["fp"]}
                # Continue exists but advances nowhere (e.g. validation blocks it).
                return {"clicked": "Continue", "changed": False, "fingerprint": page["fp"]}
            raise BrowserToolError("no_continue_control", "no continue/next control found")
        if tool == "validation_errors":
            return {"issues": [{"field_id": None, "label": "", "message": m, "frame": "main"} for m in page.get("validation", [])]}
        if tool == "wait_for_change":
            return {"changed": False, "fingerprint": page["fp"]}
        if tool == "close":
            self.closed = True
            return {"closed": True}
        raise BrowserToolError("unknown_tool", tool)


def _approved_employment(employer, title, start, summary):
    """One resume-backed employment record whose fields a human has approved."""
    names = ('employer', 'title', 'start_date', 'is_current', 'summary')
    return {'record_id': 'job-1', 'employer': employer, 'title': title, 'start_date': start,
            'is_current': True, 'summary': summary,
            'provenance': {name: {'user_approved': True} for name in names}}


def _agent(transport, answers, **kwargs):
    bridge = BrowserBridge(transport=transport)
    return ApplicationBrowserAgent(bridge, FixtureAnswerProvider(answers), **kwargs)


class ConditionalTests(unittest.TestCase):
    def test_conditional_field_detected_and_filled(self) -> None:
        pages = [
            {"fp": "p1", "headings": ["Auth"], "buttons": ["Continue"],
             "fields": [_field("f1", "Do you require sponsorship?", "radio")],
             "reveal": ("f1", 1)},
            {"fp": "p2", "headings": ["Auth"], "buttons": ["Submit application"],
             "fields": [_field("f1", "Do you require sponsorship?", "radio"),
                        _field("f2", "What type of sponsorship will you require?", "select",
                               options=[{"value": "h1b", "label": "H-1B"}])]},
        ]
        transport = FakeTransport(pages)
        agent = _agent(transport, {"Do you require sponsorship?": "Yes", "What type of sponsorship will you require?": "H-1B"})
        result = agent.prepare("http://fake/conditional")
        self.assertEqual(result.status, STATUS_READY)
        labels = [f.label for f in result.filled]
        self.assertIn("Do you require sponsorship?", labels)
        self.assertIn("What type of sponsorship will you require?", labels)
        self.assertFalse(result.submitted)
        self.assertEqual(transport.submit_attempts, 0)


class MultiStepTests(unittest.TestCase):
    def _history_transport(self, cards):
        workday_url = 'https://other-tenant.wd5.myworkdayjobs.com/en-US/job/123'

        class HistoryTransport(FakeTransport):
            def __init__(self, pages):
                super().__init__(pages)
                self.acts: list[dict[str, Any]] = []

            def call(self, tool, params):
                if tool == 'workday_history_snapshot':
                    self.calls.append((tool, dict(params)))
                    return {'supported': True, 'sections': {
                        'employment': {'present': True, 'add_available': True, 'cards': [dict(c) for c in cards]},
                        'education': {'present': False, 'add_available': False, 'cards': []}}}
                if tool == 'workday_history_act':
                    self.calls.append((tool, dict(params)))
                    self.acts.append(dict(params))
                    if params['op'] == 'add':
                        key = f'workExperience-{41 + len(cards)}'
                        cards.append({'key': key, 'values': {}, 'has': {name: True for name in (
                            'employer', 'title', 'location', 'summary', 'start', 'end', 'current')},
                                      'required': {}})
                        return {'key': key, 'section': 'employment', 'committed': True}
                    target = next(c for c in cards if c['key'] == params['key'])['values']
                    if params['op'] == 'set':
                        target[params['field']] = params['value']
                    elif params['op'] == 'date':
                        target[f"{params['which']}_month"] = str(params['month'])
                        target[f"{params['which']}_year"] = str(params['year'])
                    elif params['op'] == 'current':
                        target['current'] = bool(params['checked'])
                    else:
                        raise BrowserToolError('invalid_value', 'unexpected op')
                    return {'committed': True}
                result = super().call(tool, params)
                if tool == 'page_state':
                    result['url'] = workday_url
                return result

        pages = [
            {'fp': 'experience', 'headings': ['My Experience'], 'buttons': ['Continue'], 'fields': []},
            {'fp': 'review', 'headings': ['Review'], 'buttons': ['Submit application'], 'fields': []},
        ]
        return HistoryTransport(pages), workday_url

    def test_unapproved_resume_employment_is_never_written_to_workday(self) -> None:
        transport, url = self._history_transport([])
        provider = FixtureAnswerProvider({})
        provider.employment = [{'record_id': 'job-1', 'employer': 'Example Company', 'title': 'Engineer',
                                'start_date': '08/2025', 'end_date': '', 'summary': 'Resume evidence'}]
        result = ApplicationBrowserAgent(BrowserBridge(transport=transport), provider).prepare(url)
        self.assertEqual(result.status, STATUS_NEEDS_INPUT, result.reason)
        self.assertEqual(transport.acts, [])
        self.assertTrue(any('record to approve' in n.label for n in result.needs))
        self.assertFalse(result.submitted)

    def test_approved_resume_employment_uses_section_scoped_history_tools(self) -> None:
        transport, url = self._history_transport([])
        provider = FixtureAnswerProvider({})
        provider.employment = [{'record_id': 'job-1', 'employer': 'Example Company', 'title': 'Engineer',
                                'start_date': '08/2025', 'is_current': True, 'summary': 'Resume evidence',
                                'provenance': {name: {'user_approved': True} for name in (
                                    'employer', 'title', 'start_date', 'is_current', 'summary')}}]
        result = ApplicationBrowserAgent(BrowserBridge(transport=transport), provider).prepare(url)
        self.assertEqual(result.status, STATUS_READY, result.reason)
        ops = [(a['op'], a.get('section') or a.get('field')) for a in transport.acts]
        self.assertEqual(ops[0], ('add', 'employment'))
        self.assertIn(('set', 'employer'), ops)
        self.assertIn(('current', None), [(op, sec) for op, sec in ops])
        self.assertFalse(result.submitted)
        self.assertEqual(transport.submit_attempts, 0)

    def test_saved_workday_experience_is_not_rewritten_and_prefix_is_skipped(self) -> None:
        class WorkdayTransport(FakeTransport):
            def call(self, tool, params):
                result = super().call(tool, params)
                if tool == 'page_state':
                    result['url'] = 'https://company.wd5.myworkdayjobs.com/en-US/job/123'
                return result

        pages = [
            {"fp": "information", "headings": ["My Information"], "buttons": ["Continue"],
             "fields": [_field("prefix", "Prefix Select One", "combobox", required=False)]},
            {"fp": "experience", "headings": ["My Experience"], "buttons": ["Continue"],
             "fields": [_field("title", "Job Title*", "textbox", required=True, value="AVP - Senior Software Engineer"),
                        _field("company", "Company*", "textbox", required=True, value="Wells Fargo Bank"),
                        _field("date", "Month", "textbox", required=True, value="08"),
                        _field("description", "Role Description", "textarea", value="Resume bullets"),
                        _field("current", "I currently work here", "checkbox", checked=True)]},
            {"fp": "review", "headings": ["Review"], "buttons": ["Submit application"], "fields": []},
        ]
        saved_card = {'key': 'workExperience-7', 'values': {'employer': 'Wells Fargo Bank',
                      'title': 'AVP - Senior Software Engineer', 'location': '', 'summary': 'Resume bullets',
                      'current': True, 'start_month': '8', 'start_year': '2025', 'end_month': '', 'end_year': ''},
                      'has': {n: True for n in ('employer', 'title', 'location', 'summary', 'start', 'end', 'current')},
                      'required': {}}

        class SavedHistory(WorkdayTransport):
            def call(self, tool, params):
                if tool == 'workday_history_snapshot':
                    self.calls.append((tool, dict(params)))
                    return {'supported': True, 'sections': {
                        'employment': {'present': True, 'add_available': True, 'cards': [saved_card]},
                        'education': {'present': False, 'add_available': False, 'cards': []}}}
                if tool == 'workday_history_act':
                    self.calls.append((tool, dict(params)))
                    return {'committed': True}
                return super().call(tool, params)

        transport = SavedHistory(pages)
        provider = FixtureAnswerProvider({})
        provider.employment = [_approved_employment('Wells Fargo Bank', 'AVP - Senior Software Engineer', '08/2025', 'Resume bullets')]
        result = ApplicationBrowserAgent(BrowserBridge(transport=transport), provider).prepare(
            'https://company.wd5.myworkdayjobs.com/en-US/job/123')
        self.assertEqual(result.status, STATUS_READY, result.reason)
        self.assertFalse([call for call in transport.calls if call[0] == 'answer_field'])
        self.assertFalse([call for call in transport.calls if call[0] == 'workday_history_act'])

    def test_workday_draft_does_not_reupload_verified_resume(self) -> None:
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from src.db.workflow_store import WorkflowStore
        class WorkdayTransport(FakeTransport):
            def call(self, tool, params):
                if tool == 'file_control':
                    return {'kind': 'resume', 'pdf_compatible': True}
                result = super().call(tool, params)
                if tool == 'page_state':
                    result['url'] = 'https://company.wd5.myworkdayjobs.com/en-US/job/123'
                return result

        transport = WorkdayTransport([
            {'fp': 'draft', 'headings': ['My Information'],
             'buttons': ['Delete approved-resume.pdf', 'Continue'],
             'fields': [_field('resume', 'Resume/CV', 'file_upload', required=True, accept='.pdf')]},
            {'fp': 'review', 'headings': ['Review'], 'buttons': ['Submit application'], 'fields': []},
        ])
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = WorkflowStore(Path(tmp) / 'state.sqlite')
            store.record_workflow_events('wf-resume', [{'event_type': 'RESUME_ATTACHMENT_VERIFIED',
                                                        'digest': 'sha256:approved', 'filename': 'approved-resume.pdf'}])
            provider = FixtureAnswerProvider({})
            provider.resume_path = 'C:/resumes/approved-resume.pdf'
            provider.resume_digest = 'sha256:approved'
            provider.workflow_id = 'wf-resume'
            provider.question_service = SimpleNamespace(store=store)
            agent = ApplicationBrowserAgent(BrowserBridge(transport=transport), provider)
            result = agent.prepare('https://company.wd5.myworkdayjobs.com/en-US/job/123')
            self.assertEqual(result.status, STATUS_READY, result.reason)
            self.assertFalse([call for call in transport.calls if call[0] == 'upload'])
            provider.resume_digest = 'sha256:regenerated-different-bytes'
            self.assertFalse(agent._previously_attached_resume('approved-resume.pdf'))

    def test_multistep_reaches_review_without_submit(self) -> None:
        pages = [
            {"fp": "s1", "headings": ["Step 1"], "buttons": ["Next"],
             "fields": [_field("f1", "First name", "textbox")]},
            {"fp": "s2", "headings": ["Step 2"], "buttons": ["Next"],
             "fields": [_field("f2", "Years of experience", "textbox")]},
            {"fp": "s3", "headings": ["Step 3 — Review"], "buttons": ["Submit application"], "fields": []},
        ]
        transport = FakeTransport(pages)
        agent = _agent(transport, {"First name": "Alex", "Years of experience": "5"})
        result = agent.prepare("http://fake/multi")
        self.assertEqual(result.status, STATUS_READY)
        self.assertEqual(result.steps, 3)
        self.assertFalse(result.submitted)
        self.assertEqual(transport.submit_attempts, 0)
        self.assertEqual(transport.index, 2)

    def test_agent_has_no_submit_capability(self) -> None:
        transport = FakeTransport([{"fp": "s1", "buttons": ["Submit application"], "fields": []}])
        agent = _agent(transport, {})
        self.assertFalse(hasattr(agent, "submit"))
        result = agent.prepare("http://fake/review-only")
        self.assertEqual(result.status, STATUS_READY)
        self.assertFalse(result.submitted)


class VerificationCodeTests(unittest.TestCase):
    def test_verification_blocker_only_proceeds_with_otp_aware_provider(self) -> None:
        pages = [
            {
                "fp": "v1",
                "headings": ["Verify your email"],
                "buttons": ["Continue"],
                "blockers": [{"kind": "VERIFICATION_REQUIRED", "hint": "verification code"}],
                "fields": [_field("otp", "Verification code", "textbox", required=True)],
            },
            {"fp": "v2", "headings": ["Review"], "buttons": ["Submit application"], "fields": []},
        ]
        transport = FakeTransport(pages)

        class OtpProvider:
            handles_verification_blocker = True

            def __call__(self, field, state):
                self.field_id = field.field_id
                return "483920"

        provider = OtpProvider()
        result = ApplicationBrowserAgent(BrowserBridge(transport=transport), provider).prepare("http://fake/verify")

        self.assertEqual(result.status, STATUS_READY)
        self.assertEqual(provider.field_id, "otp")
        self.assertEqual(transport.values["otp"], "483920")
        self.assertEqual(transport.submit_attempts, 0)

    def test_verification_blocker_stays_blocked_without_otp_provider(self) -> None:
        transport = FakeTransport([{
            "fp": "v1",
            "buttons": ["Continue"],
            "blockers": [{"kind": "VERIFICATION_REQUIRED", "hint": "verification code"}],
            "fields": [_field("otp", "Verification code", "textbox", required=True)],
        }])
        result = _agent(transport, {}).prepare("http://fake/verify")
        self.assertEqual(result.status, STATUS_BLOCKED)
        self.assertEqual(transport.values, {})


class NeedsInputTests(unittest.TestCase):
    def test_unknown_question_returns_needs_input(self) -> None:
        pages = [{"fp": "p1", "buttons": ["Continue"],
                  "fields": [_field("f1", "Expected salary", "textbox", required=True)]}]
        transport = FakeTransport(pages)
        agent = _agent(transport, {})
        result = agent.prepare("http://fake/salary")
        self.assertEqual(result.status, STATUS_NEEDS_INPUT)
        self.assertEqual(len(result.needs), 1)
        self.assertEqual(result.needs[0].label, "Expected salary")

    def test_persistent_validation_returns_needs_input(self) -> None:
        pages = [{"fp": "p1", "buttons": ["Continue"], "validation": ["Email is required."],
                  "fields": [_field("f1", "Email address", "textbox", required=True, invalid=True)]}]
        transport = FakeTransport(pages)
        agent = _agent(transport, {"Email address": "not-an-email"})
        result = agent.prepare("http://fake/validation")
        self.assertEqual(result.status, STATUS_NEEDS_INPUT)
        self.assertIn("validation", result.reason)


class BlockerTests(unittest.TestCase):
    def test_captcha_blocks(self) -> None:
        pages = [{"fp": "b1", "buttons": [], "fields": [],
                  "blockers": [{"kind": "CAPTCHA_REQUIRED", "hint": "recaptcha"}]}]
        agent = _agent(FakeTransport(pages), {})
        result = agent.prepare("http://fake/captcha")
        self.assertEqual(result.status, STATUS_BLOCKED)
        self.assertEqual(result.blocker, "CAPTCHA_REQUIRED")

    def test_login_blocks(self) -> None:
        pages = [{"fp": "b2", "buttons": ["Log in"], "fields": [],
                  "blockers": [{"kind": "LOGIN_REQUIRED", "hint": "sign in"}]}]
        agent = _agent(FakeTransport(pages), {})
        result = agent.prepare("http://fake/login")
        self.assertEqual(result.status, STATUS_BLOCKED)

    def test_login_first_paint_settles_before_blocking(self) -> None:
        # W23g (GE live): the SPA paints a signed-out skeleton ("sign in …
        # loading") for ~3 s before the session-aware header swaps in. A
        # LOGIN_REQUIRED on first paint must trigger ONE bounded wait and a
        # re-read — only a wall that survives its own fingerprint blocks.
        pages = [
            {"fp": "skeleton", "buttons": ["Sign in"], "fields": [],
             "blockers": [{"kind": "LOGIN_REQUIRED", "hint": "sign in"}]},
            {"fp": "hydrated", "buttons": ["Submit application"],
             "fields": [_field("f1", "First name", "textbox")]},
        ]

        class Settling(FakeTransport):
            def call(self, tool: str, params: dict[str, Any]) -> dict[str, Any]:
                if tool == "wait_for_change":
                    self.index = 1  # hydration lands during the wait
                    return {"changed": True, "fingerprint": pages[1]["fp"]}
                return super().call(tool, params)

        agent = _agent(Settling(pages), {"first name": "Alex"})
        result = agent.prepare("http://fake/job")
        self.assertNotEqual(result.status, STATUS_BLOCKED)
        self.assertNotEqual(result.blocker, "LOGIN_REQUIRED")
        self.assertEqual(result.status, STATUS_READY)


class RobustnessTests(unittest.TestCase):
    def test_field_reference_disappearing_mid_render_is_retried(self) -> None:
        pages = [{"fp": "p1", "buttons": ["Submit application"],
                  "fields": [_field("f1", "First name", "textbox", required=True),
                             _field("f2", "Last name", "textbox", required=True)]}]

        class Repainting(FakeTransport):
            missing_once = True

            def call(self, tool, params):
                if tool == 'answer_field' and params.get('field_id') == 'f1' and self.missing_once:
                    self.missing_once = False
                    raise BrowserToolError('field_not_found', 'field reference disappeared during hydration')
                return super().call(tool, params)

        transport = Repainting(pages)
        result = _agent(transport, {'First name': 'Alex', 'Last name': 'Doe'}).prepare('http://fake/painting')
        self.assertEqual(result.status, STATUS_READY, result.reason)
        self.assertEqual(transport.values, {'f1': 'Alex', 'f2': 'Doe'})

    def test_stale_field_does_not_abort_run(self) -> None:
        pages = [{"fp": "p1", "buttons": ["Submit application"],
                  "fields": [_field("gone", "First name", "textbox"),
                             _field("f2", "Last name", "textbox")]}]

        class Vanishing(FakeTransport):
            def call(self, tool, params):
                if tool == "list_fields":
                    # First snapshot sees both; the field vanishes before act.
                    page = dict(self._page())
                    page["fields"] = [_field("f2", "Last name", "textbox")]
                    return {"fields": page["fields"], "fingerprint": page["fp"]}
                return super().call(tool, params)

        transport = Vanishing(pages)
        agent = _agent(transport, {"First name": "Alex", "Last name": "Doe"})
        result = agent.prepare("http://fake/stale")
        # "First name" became NEEDS_INPUT (unknown at act time), "Last name" filled.
        self.assertIn(result.status, {STATUS_READY, STATUS_NEEDS_INPUT})
        self.assertTrue(any(f.label == "Last name" for f in result.filled))

    def test_missing_option_is_structured(self) -> None:
        pages = [{"fp": "p1", "buttons": ["Submit application"],
                  "fields": [_field("f1", "Location", "select", required=True)], "missing_option_for": "f1"}]
        transport = FakeTransport(pages)
        agent = _agent(transport, {"Location": "Mars"})
        result = agent.prepare("http://fake/option")
        # option_not_found is not fatal — but an unselectable REQUIRED field
        # becomes an answerable need, so the run stops for the human instead
        # of claiming READY with an unfilled required control (W23g).
        self.assertEqual(result.status, STATUS_NEEDS_INPUT)
        self.assertTrue(any(n.field_id == "f1" for n in result.needs))

    def test_option_miss_demotes_question_to_answerable_need(self) -> None:
        # W23g (GE): an approved value that this control does not offer must
        # surface as an answerable needs-input question (record_needs_for),
        # never a silent stall or a run-killing crash.
        pages = [{"fp": "p1", "buttons": ["Submit application"],
                  "fields": [_field("f1", "Location", "select", required=True)], "missing_option_for": "f1"}]

        class RecordingProvider(FixtureAnswerProvider):
            def record_needs_for(self, field, reason, *, options=None):
                self.recorded.append((field.field_id, reason, list(options or [])))

        provider = RecordingProvider({"Location": "Mars"})
        provider.recorded = []
        agent = ApplicationBrowserAgent(BrowserBridge(transport=FakeTransport(pages)), provider)
        result = agent.prepare("http://fake/option-demote")
        self.assertTrue(provider.recorded, "record_needs_for was not called")
        field_id, reason, _options = provider.recorded[0]
        self.assertEqual(field_id, "f1")
        self.assertIn("does not match", reason)
        self.assertTrue(any(n.field_id == "f1" for n in result.needs))
        self.assertEqual(result.status, STATUS_NEEDS_INPUT)

    def test_optional_unknown_does_not_block_progress(self) -> None:
        # W23g (GE): the optional Suffix dropdown parked the whole run before
        # Save. Optional unknowns stay visible/answerable but never block.
        pages = [{"fp": "p1", "buttons": ["Submit application"],
                  "fields": [_field("f1", "Suffix", "select")]}]
        agent = _agent(FakeTransport(pages), {})
        result = agent.prepare("http://fake/optional-unknown")
        self.assertEqual(result.status, STATUS_READY)
        self.assertTrue(any(n.field_id == "f1" and not n.required for n in result.needs))
        self.assertEqual(result.filled, [])

    def test_duplicate_answer_is_idempotent(self) -> None:
        pages = [{"fp": "p1", "buttons": ["Submit application"],
                  "fields": [_field("f1", "First name", "textbox")]}]
        transport = FakeTransport(pages)
        agent = _agent(transport, {"First name": "Alex"})
        result = agent.prepare("http://fake/dup")
        answer_calls = [c for c in transport.calls if c[0] == "answer_field"]
        self.assertEqual(len(answer_calls), 1)
        self.assertEqual(result.status, STATUS_READY)


class UploadVerificationTests(unittest.TestCase):
    """W12 upload seam: verified success, bounded retry, honest failure, digest.

    Hermetic: a recording bridge scripts exact upload outcomes so the gate
    pins the retry/verification contract without Chromium.
    """

    RESUME = "C:/uploads/approved-resume.pdf"
    DIGEST = "sha256:approved-bytes"

    class RecordingBridge:
        def __init__(self, outcomes):
            self.outcomes = list(outcomes)
            self.calls: list[dict[str, Any]] = []

        def upload(self, field_id, file_path, *, approved_digest=""):
            self.calls.append({"field_id": field_id, "file_path": file_path,
                               "approved_digest": approved_digest})
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    def _agent(self, outcomes, *, digest=DIGEST, authority=None, question_service=None):
        bridge = self.RecordingBridge(outcomes)
        provider = FixtureAnswerProvider({})
        provider.resume_path = self.RESUME
        provider.resume_digest = digest
        provider.resume_upload_authority = authority
        if question_service is not None:
            provider.question_service = question_service
            provider.workflow_id = "wf-upload"
        agent = ApplicationBrowserAgent(bridge, provider)
        return agent, bridge

    @staticmethod
    def _field():
        return SimpleNamespace(field_id="resume")

    def test_approved_upload_success_verifies_echo_and_digest_then_records(self) -> None:
        class Store:
            def __init__(self):
                self.events: list[dict[str, Any]] = []

            def record_workflow_events(self, workflow_id, events):
                self.events.extend(events)

        store = Store()
        agent, bridge = self._agent(
            [{"attached_digest": self.DIGEST, "echoed_name": "approved-resume.pdf"}],
            question_service=SimpleNamespace(store=store),
        )
        attached, reason = agent._upload_with_verification(self._field(), self.RESUME)
        self.assertEqual((attached, reason), (True, ""))
        self.assertEqual(len(bridge.calls), 1)
        self.assertEqual(bridge.calls[0]["approved_digest"], self.DIGEST)
        self.assertEqual(store.events, [{"event_type": "RESUME_ATTACHMENT_VERIFIED",
                                         "digest": self.DIGEST,
                                         "filename": "approved-resume.pdf"}])

    def test_transient_attach_failure_retries_once_then_succeeds(self) -> None:
        agent, bridge = self._agent([
            BrowserToolError("attach_failed", "connection reset"),
            {"attached_digest": self.DIGEST, "echoed_name": "approved-resume.pdf"},
        ])
        attached, reason = agent._upload_with_verification(self._field(), self.RESUME)
        self.assertEqual((attached, reason), (True, ""))
        self.assertEqual(len(bridge.calls), 2)
        retries = [e for e in agent.events if e["event"] == "upload_retry"]
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries[0]["attempt"], 1)

    def test_transient_echo_mismatch_retries_once_then_succeeds(self) -> None:
        agent, bridge = self._agent([
            {"attached_digest": self.DIGEST, "echoed_name": "someone-else.pdf"},
            {"attached_digest": self.DIGEST, "echoed_name": "approved-resume.pdf"},
        ])
        attached, reason = agent._upload_with_verification(self._field(), self.RESUME)
        self.assertEqual((attached, reason), (True, ""))
        self.assertEqual(len(bridge.calls), 2)
        self.assertTrue(any(e["event"] == "upload_echo_mismatch" for e in agent.events))

    def test_transient_retry_exhaustion_stops_after_two_attempts_with_reason(self) -> None:
        agent, bridge = self._agent([
            BrowserToolError("attach_failed", "connection reset"),
            BrowserToolError("attach_failed", "connection reset"),
        ])
        attached, reason = agent._upload_with_verification(self._field(), self.RESUME)
        self.assertFalse(attached)
        self.assertIn("attach failed", reason)
        self.assertEqual(len(bridge.calls), 2)

    def test_approved_digest_mismatch_is_rejected_without_retry(self) -> None:
        def authority(*, bytes_changed=False):
            if bytes_changed:
                return False, "Resume bytes changed after approval; re-approve the file."
            return True, ""

        agent, bridge = self._agent(
            [BrowserToolError("upload_digest_mismatch", "bytes changed")],
            authority=authority,
        )
        attached, reason = agent._upload_with_verification(self._field(), self.RESUME)
        self.assertFalse(attached)
        self.assertIn("re-approve", reason)
        self.assertEqual(len(bridge.calls), 1)

    def test_unverified_attached_digest_is_rejected_without_retry(self) -> None:
        agent, bridge = self._agent(
            [{"attached_digest": "sha256:different-bytes", "echoed_name": "approved-resume.pdf"}])
        attached, reason = agent._upload_with_verification(self._field(), self.RESUME)
        self.assertFalse(attached)
        self.assertIn("did not verify the approved resume bytes", reason)
        self.assertEqual(len(bridge.calls), 1)

    def test_pending_acknowledgement_retains_item_without_reupload(self) -> None:
        agent, bridge = self._agent([BrowserToolError("upload_pending", "still scanning")])
        attached, reason = agent._upload_with_verification(self._field(), self.RESUME)
        self.assertFalse(attached)
        self.assertIn("upload_pending", reason)
        self.assertEqual(len(bridge.calls), 1)
        self.assertTrue(any(e["event"] == "upload_unverified" for e in agent.events))

    def test_upload_failure_surfaces_actionable_manual_handoff_payload(self) -> None:
        class FailingTransport(FakeTransport):
            def call(self, tool, params):
                if tool == "upload":
                    self.calls.append((tool, dict(params)))
                    raise BrowserToolError("attach_failed", "connection reset")
                return super().call(tool, params)

        pages = [{"fp": "p1", "headings": ["Application"], "buttons": ["Continue"],
                  "fields": [_field("resume", "Resume", "file_upload", required=True)]}]
        transport = FailingTransport(pages)
        provider = FixtureAnswerProvider({"Resume": self.RESUME})
        provider.resume_path = self.RESUME
        provider.resume_digest = self.DIGEST
        agent = ApplicationBrowserAgent(BrowserBridge(transport=transport), provider,
                                        max_field_attempts=1)
        result = agent.prepare("http://fake/upload")
        self.assertEqual(result.status, STATUS_NEEDS_INPUT)
        self.assertFalse(result.submitted)
        self.assertEqual(transport.submit_attempts, 0)
        needs = [n for n in result.needs if n.field_id == "resume"]
        self.assertEqual(len(needs), 1)
        self.assertEqual(needs[0].control, "file_upload")
        self.assertIn("attach failed", needs[0].reason)
        self.assertEqual(len([c for c in transport.calls if c[0] == "upload"]), 2)


if __name__ == "__main__":
    unittest.main()

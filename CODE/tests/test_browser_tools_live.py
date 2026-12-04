"""Phase 2 live browser tests: real Chromium against deterministic local fixtures.

Each test opens a loopback-served fixture page and drives the MCP-style tool
boundary end to end. Skipped ONLY when no browser can launch (explicit reason);
fixture failures always fail loudly. Covers fixtures A-G plus the full
preparation smoke (no final submit side effect).
"""

from __future__ import annotations

import functools
import http.server
import threading
import unittest
from pathlib import Path

from agents.application_browser import (
    STATUS_BLOCKED,
    STATUS_NEEDS_INPUT,
    STATUS_READY,
    ApplicationBrowserAgent,
    FixtureAnswerProvider,
)
from workflow.browser_bridge import BrowserBridge, BrowserToolError, StdioTransport
from workflow.browser_models import PageState

ATS_DIR = Path(__file__).resolve().parent / "fixtures" / "ats"
UPLOAD_FIXTURE = ATS_DIR / "upload_fixture.pdf"

_live_reason = ""


def _serve():
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(ATS_DIR))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class LiveBase(unittest.TestCase):
    server = None
    base_url = ""
    live_ok = False

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = _serve()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        global _live_reason
        try:
            probe = cls._bridge()
            probe.open(cls.base_url + "/basic.html")
            probe.close()
            cls.live_ok = True
        except BrowserToolError as exc:
            cls.live_ok = False
            _live_reason = f"browser unavailable: {exc}"

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.server.shutdown()
            cls.server.server_close()
        except Exception:  # noqa: BLE001
            pass

    @classmethod
    def _tmp(cls) -> Path:
        tmp = Path(cls._tmp_root) if hasattr(cls, "_tmp_root") else None
        assert tmp is not None
        return tmp

    def setUp(self) -> None:
        import tempfile

        if not self.live_ok:
            self.skipTest(_live_reason or "browser unavailable")
        self._tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmpdir.cleanup)
        type(self)._tmp_root = self._tmpdir.name
        self.bridge = self._bridge()

    def tearDown(self) -> None:
        try:
            self.bridge.close()
        except Exception:  # noqa: BLE001
            pass

    @classmethod
    def _bridge(cls) -> BrowserBridge:
        import tempfile

        root = getattr(cls, "_tmp_root", tempfile.gettempdir())
        transport = StdioTransport(env={"GCE_BROWSER_UPLOAD_ROOTS": root})
        return BrowserBridge(transport=transport)

    def _open(self, page: str) -> dict:
        return self.bridge.open(self.base_url + "/" + page)


class WorkdayAnswerReuseTests(LiveBase):
    def test_explicit_empty_optional_extension_clears_without_touching_phone_or_neighbor_popup(self):
        self._open('workday_answer_reuse.html')
        extension=next(f for f in self.bridge.list_fields() if f.name=='phoneExtension')
        self.bridge.answer_field(extension.field_id,'')
        current=next(f for f in self.bridge.list_fields() if f.field_id==extension.field_id)
        self.assertEqual(current.value,'')
        self.assertIn('LinkedIn',self.bridge.page_text())

    def test_plain_contact_inputs_never_consume_a_neighbor_popup(self) -> None:
        self._open('workday_answer_reuse.html')
        for label, answer in [('Postal Code', '12345'), ('Phone Number*', '5550100')]:
            field = next(f for f in self.bridge.list_fields() if f.label == label)
            self.bridge.answer_field(field.field_id, answer)
            current = next(f for f in self.bridge.list_fields() if f.field_id == field.field_id)
            self.assertEqual(current.value, answer)

    def test_nameless_radio_choice_stays_in_its_question(self) -> None:
        self._open('workday_answer_reuse.html')
        field = next(f for f in self.bridge.list_fields()
                     if f.control == 'radio' and f.label == 'Yes' and 'subsidiaries' in (f.group_label or ''))
        self.bridge.answer_field(field.field_id, 'No')
        checked = [f for f in self.bridge.list_fields() if f.control == 'radio' and f.checked]
        self.assertEqual(len(checked), 1)
        self.assertEqual(checked[0].label, 'No')
        self.assertIn('subsidiaries', checked[0].group_label)

    def test_no_does_not_match_notifications_by_substring(self) -> None:
        self._open('workday_answer_reuse.html')
        field = next(f for f in self.bridge.list_fields() if f.control == 'radio' and f.label == 'Notifications')
        self.bridge.answer_field(field.field_id, 'No')
        checked = [f for f in self.bridge.list_fields() if f.control == 'radio' and f.checked]
        self.assertEqual([f.label for f in checked], ['No'])
        self.assertEqual(checked[0].group_label, 'Notification preference')

    def test_agent_fills_each_radio_question_once_without_collapsing_yes_no_labels(self) -> None:
        from src.agents.application_browser import BrowserPreparation

        self._open('workday_answer_reuse.html')
        fields = [f for f in self.bridge.list_fields() if f.control == 'radio'
                  and not any(term in (f.group_label or '') for term in ('Styled', 'Rejected'))]
        prior = next(f.group_label for f in fields if 'subsidiaries' in (f.group_label or ''))
        agent = ApplicationBrowserAgent(self.bridge, FixtureAnswerProvider({
            prior: 'No', 'May we contact your manager?': 'Yes', 'Notification preference': 'No',
        }))
        agent._fill_round(fields, self.bridge.page_state(), {}, {}, BrowserPreparation(status='FAILED'))
        checked = [(f.group_label, f.label) for f in self.bridge.list_fields() if f.control == 'radio' and f.checked]
        self.assertCountEqual(checked, [(prior, 'No'), ('May we contact your manager?', 'Yes'), ('Notification preference', 'No')])

    def test_styled_radio_uses_its_visible_label_and_reads_back_checked_state(self) -> None:
        self._open('workday_answer_reuse.html')
        field = next(f for f in self.bridge.list_fields() if f.control == 'radio'
                     and f.label == 'Yes' and 'Styled' in (f.group_label or ''))
        self.assertTrue(field.visible)
        self.assertEqual([o.label for o in field.options], ['Yes', 'No'])
        self.bridge.answer_field(field.field_id, 'No')
        checked = [f for f in self.bridge.list_fields() if f.control == 'radio' and f.checked]
        self.assertEqual([(f.group_label, f.label) for f in checked], [('Were you previously employed by Styled Example?', 'No')])

    def test_radio_rejected_by_input_handler_does_not_report_success(self) -> None:
        self._open('workday_answer_reuse.html')
        field = next(f for f in self.bridge.list_fields() if f.control == 'radio'
                     and f.label == 'Yes' and 'Rejected' in (f.group_label or ''))
        with self.assertRaises(BrowserToolError) as raised:
            self.bridge.answer_field(field.field_id, 'No')
        self.assertEqual(raised.exception.code, 'commit_failed')


class WorkdayApplicationsSnapshotTests(LiveBase):
    def test_counted_inventory_reads_owned_requisition_links_without_weakening_missing_total(self):
        from src.workflow.workday_duplicate import assess_applications
        target='https://acme.wd5.myworkdayjobs.com/Careers/job/Remote/Role_JR9999'
        for mode,complete in [('',True),('tabs',True),('no-total',False),('wrong-total',False)]:
            with self.subTest(mode=mode):
                self._open('workday_inventory_totals.html?mode='+mode)
                snapshot=self.bridge.workday_applications_snapshot(target,expected_email='operator@example.test')
                self.assertEqual(snapshot['complete'],complete,snapshot)
                self.assertEqual(snapshot['rows'][0]['requisition_id'],'JR2027678')
                self.assertEqual(assess_applications(target,snapshot).action,'new_application' if complete else 'unknown')

    def test_configured_owner_cannot_be_replaced_by_some_other_accounts_rows(self):
        self._open('workday_applications.html')
        snapshot=self.bridge.workday_applications_snapshot('https://acme.wd5.myworkdayjobs.com/Careers/job/Remote/Role_R-456',expected_email='different@example.test')
        self.assertFalse(snapshot['authenticated'])

    def test_checkbox_grid_retains_question_options_and_neighbor_ownership(self):
        self._open('workday_checkbox_grid.html')
        fields = [f for f in self.bridge.list_fields() if f.control == 'checkbox']
        choices = fields[:3]
        self.assertEqual([f.label for f in choices], ['Email', 'Phone', 'SMS'])
        for field in choices:
            self.assertEqual(field.group_label, 'How should we send updates? (select all that apply)*')
            self.assertTrue(field.multiple)
            self.assertEqual([o.label for o in field.options], ['Email', 'Phone', 'SMS'])
        self.assertFalse(fields[-1].multiple)
        self.assertNotEqual(fields[-1].group_label, choices[0].group_label)

    def test_jr_row_is_read_without_losing_the_prefix(self):
        from src.workflow.workday_duplicate import assess_applications
        self._open('workday_applications.html?mode=jr')
        target = 'https://acme.wd5.myworkdayjobs.com/Careers/job/Remote/Engineer_jr2027678'
        snapshot = self.bridge.workday_applications_snapshot(target)
        self.assertTrue(snapshot['complete'])
        self.assertEqual(snapshot['rows'][0]['requisition_id'], 'JR2027678')
        self.assertEqual(assess_applications(target, snapshot).action, 'resume_draft')

    def test_loading_application_rows_are_not_ready_for_a_draft_decision(self):
        from src.workflow.workday_duplicate import assess_applications
        self._open('workday_applications.html?mode=busy')
        target = 'https://acme.wd1.myworkdayjobs.com/en-US/Careers/job/Role_R-123'
        snapshot = self.bridge.workday_applications_snapshot(target)
        self.assertFalse(snapshot['ready'])
        self.assertEqual(assess_applications(target, snapshot).action, 'unknown')

    def test_discovered_history_shape_exposes_two_distinct_sections_without_filling(self):
        self._open('workday_phase1_history_shape.html')
        fields = self.bridge.list_fields()
        self.assertTrue(any(f.label == 'Job Title*' and f.required for f in fields))
        self.assertTrue(any(f.label == 'School or University*' and f.required for f in fields))
        self.assertTrue(any(f.label == 'Degree*' and f.control == 'combobox' and f.required for f in fields))
        self.assertEqual(self.bridge.page_state().buttons.count('Add Another'), 2)
        self.assertTrue(all(not f.value for f in fields if f.control in ('textbox', 'textarea')))

    def test_svg_logo_anchor_cannot_erase_the_signin_form_inventory(self):
        from src.agents.ats_flow import classify_workday_page, WorkdayPage
        self._open('workday_svg_signin.html')
        fields = self.bridge.list_fields()
        self.assertTrue(any(f.input_type == 'password' for f in fields))
        self.assertTrue(any(f.label == 'Email address' for f in fields))
        self.assertEqual(classify_workday_page(self.bridge.page_state(), fields), WorkdayPage.SIGN_IN)

    def test_row_statuses_are_correlated_without_navigating_the_application(self):
        from src.workflow.workday_duplicate import assess_applications
        self._open('workday_applications.html')
        before = self.bridge.current_url()
        target = 'https://acme.wd1.myworkdayjobs.com/en-US/Careers/job/Role_R-123'
        snapshot = self.bridge.workday_applications_snapshot(target)
        self.assertTrue(snapshot['authenticated'])
        self.assertTrue(snapshot['complete'])
        self.assertEqual(assess_applications(target, snapshot).action, 'resume_draft')
        self.assertEqual(self.bridge.current_url(), before)
        self.assertNotIn('operator@example.test', repr(snapshot))

    def test_login_and_missing_total_are_not_duplicate_clearance(self):
        target = 'https://acme.wd1.myworkdayjobs.com/en-US/Careers/job/Role_R-456'
        self._open('workday_applications.html?mode=incomplete')
        snapshot = self.bridge.workday_applications_snapshot(target)
        self.assertFalse(snapshot['complete'])
        self._open('workday_applications.html?mode=login')
        snapshot = self.bridge.workday_applications_snapshot(target)
        self.assertFalse(snapshot['authenticated'])


class WorkdayUploadAcknowledgementTests(LiveBase):
    def test_saved_attachment_inventory_is_owned_and_independent_of_delete_label(self):
        self._open('workday_upload_ack.html?mode=existing')
        field = next(f for f in self.bridge.list_fields() if f.control == 'file_upload')
        inventory = self.bridge.file_control(field.field_id)['attachments']
        self.assertTrue(inventory['supported'])
        self.assertTrue(inventory['complete'])
        self.assertEqual(inventory['items'], [{'filename': 'resume.pdf', 'successful': True}])

    def test_saved_attachment_inventory_survives_absent_picker(self):
        self._open('workday_upload_ack.html?mode=existing-no-picker')
        self.assertFalse([f for f in self.bridge.list_fields() if f.control == 'file_upload'])
        snapshot = self.bridge.workday_attachments_snapshot()
        resume = [w for w in snapshot['widgets'] if w['kind'] == 'resume']
        self.assertEqual(len(resume), 1)
        self.assertTrue(resume[0]['complete'])
        self.assertEqual(resume[0]['items'], [{'filename': 'resume.pdf', 'successful': True}])

    def _upload(self, mode):
        self._open('workday_upload_ack.html?mode=' + mode)
        field = next(f for f in self.bridge.list_fields() if f.control == 'file_upload')
        pdf = Path(self._tmpdir.name) / 'resume.pdf'
        pdf.write_bytes(UPLOAD_FIXTURE.read_bytes())
        return self.bridge.upload(field.field_id, str(pdf))

    def test_explicit_duplicate_recovery_is_owned_count_guarded_and_keeps_one(self):
        self._open('workday_upload_ack.html?mode=duplicates')
        widget = next(w for w in self.bridge.workday_attachments_snapshot()['widgets'] if w['kind'] == 'resume')
        for filename, count in [('other.pdf', 3), ('resume.pdf', 4)]:
            with self.assertRaises(BrowserToolError):
                self.bridge.remove_duplicate_attachment(widget['widget_id'], filename, expected_count=count)
        for count in [3, 2]:
            result = self.bridge.remove_duplicate_attachment(widget['widget_id'], 'resume.pdf', expected_count=count)
            self.assertEqual(result['remaining'], count - 1)
        with self.assertRaises(BrowserToolError):
            self.bridge.remove_duplicate_attachment(widget['widget_id'], 'resume.pdf', expected_count=1)
        snapshot = self.bridge.workday_attachments_snapshot()
        self.assertEqual([len(w['items']) for w in snapshot['widgets']], [1, 1])
        self.assertIn('Upload events: 0', self.bridge.page_text())

    def test_cleared_picker_waits_for_exact_owned_server_acknowledgement(self):
        result = self._upload('success')
        self.assertEqual(result['files_attached'], 1)
        self.assertEqual(result['echoed_name'], 'resume.pdf')
        self.assertIn('+echo', result['attach_mode'])
        self.assertIn('Upload events: 1', self.bridge.page_text())

    def test_pending_filename_and_neighbor_success_do_not_prove_upload(self):
        with self.assertRaises(BrowserToolError) as raised:
            self._upload('pending')
        self.assertEqual(raised.exception.code, 'upload_pending')

    def test_preexisting_success_does_not_verify_a_new_pending_duplicate(self):
        with self.assertRaises(BrowserToolError) as raised:
            self._upload('existing')
        self.assertEqual(raised.exception.code, 'upload_pending')

    def test_different_acknowledged_filename_does_not_prove_this_upload(self):
        with self.assertRaises(BrowserToolError) as raised:
            self._upload('wrong-name')
        self.assertEqual(raised.exception.code, 'upload_unverified')


class FixtureHygieneTests(unittest.TestCase):
    def test_fixtures_are_self_contained(self) -> None:
        for name in ("basic.html", "conditional.html", "combobox.html", "multistep.html",
                     "validation.html", "iframe.html", "iframe_inner.html",
                     "blocker_captcha.html", "blocker_login.html", "typeahead.html",
                     "select_one.html", "workday_experience.html", "workday_popup_chrome.html",
                     "phone_same_name.html", "workday_select_one.html",
                      "workday_prompt_options.html", "workday_upload_ack.html",
                      "workday_applications.html", "workday_svg_signin.html", "workday_phase1_history_shape.html",
                      "workday_history_cards.html", "degree_neighbor.html", "late_typeahead.html",
                      "virtual_degree.html"):
            text = (ATS_DIR / name).read_text(encoding="utf-8")
            self.assertNotIn("http://", text, name)
            self.assertNotIn("https://", text, name)
            self.assertNotIn("<script src", text.lower(), name)


class WorkdayLegionFallbackTests(LiveBase):
    def test_email_method_is_scoped_to_active_dialog_and_rejects_duplicates_inside_it(self):
        self._open('workday_duplicate_email_chooser.html')
        self.bridge.click(label='Sign in with email',exact=True)
        self.assertIn('Dialog chosen',self.bridge.page_text())
        self.assertNotIn('Background chosen',self.bridge.page_text())
        self._open('workday_duplicate_email_chooser.html?ambiguous=1')
        with self.assertRaises(BrowserToolError):
            self.bridge.click(label='Sign in with email',exact=True)

    def test_owned_authentication_overlay_uses_native_action_without_force(self):
        for mode in ('signin','create'):
            with self.subTest(mode=mode):
                self._open('workday_owned_auth_overlay.html?mode='+mode)
                for field in self.bridge.list_fields():
                    if field.visible and field.control=='textbox':
                        self.bridge.answer_field(field.field_id,'synthetic@example.test' if field.input_type=='email' else 'synthetic-local-secret')
                label='Create Account' if mode=='create' else 'Sign In'
                native=next(f for f in self.bridge.list_fields() if f.label==label and f.input_type=='submit')
                self.bridge.click(field_id=native.field_id)
                self.assertIn('Native authentication action completed',self.bridge.page_text())
                self.assertNotIn('Wrong pointer target clicked',self.bridge.page_text())

    def test_hidden_social_controls_are_not_exposed_as_current_actions(self):
        self._open('workday_owned_auth_overlay.html')
        self.assertNotIn('Sign in with Google',self.bridge.page_state().buttons)

    def test_unknown_or_mixed_overlay_does_not_authorize_native_auth_dispatch(self):
        for mode in ('unknown','mixed'):
            with self.subTest(mode=mode):
                self._open('workday_owned_auth_overlay.html?mode='+mode)
                for field in self.bridge.list_fields():
                    if field.visible and field.control=='textbox' and field.name!='jobTitle':
                        self.bridge.answer_field(field.field_id,'synthetic@example.test' if field.input_type=='email' else 'synthetic-local-secret')
                native=next(f for f in self.bridge.list_fields() if f.label=='Sign In' and f.input_type=='submit')
                with self.assertRaises(BrowserToolError): self.bridge.click(field_id=native.field_id)
                self.assertNotIn('Native authentication action completed',self.bridge.page_text())

    def test_signin_wrapper_does_not_intercept_real_panel_submit(self) -> None:
        self._open('workday_legion_signin.html')
        self.bridge.click(label='Sign In', exact=True)
        self.assertIn('My Information', self.bridge.page_state().headings)

    def test_workday_auth_fill_does_not_escape_or_close_inline_form(self) -> None:
        self._open('workday_auth_escape.html')
        email = next(f for f in self.bridge.list_fields() if f.label == 'Email address')
        result = self.bridge.answer_field(email.field_id, 'synthetic')
        self.assertEqual(result['control'], 'textbox')
        password = next(f for f in self.bridge.list_fields() if f.label == 'Password')
        self.assertEqual(self.bridge.answer_field(password.field_id, 'synthetic')['control'], 'textbox')
        self.assertTrue(any(f.label == 'Email address' for f in self.bridge.list_fields()))

    def test_signup_wrapper_never_masks_exact_form_submit(self) -> None:
        from src.agents.application_browser import ApplicationBrowserAgent, FixtureAnswerProvider
        self._open("workday_legion_create_account.html")
        agent = ApplicationBrowserAgent(self.bridge, FixtureAnswerProvider({}))
        state = self.bridge.page_state()
        fields = self.bridge.list_fields()
        self.assertEqual(agent._workday_click(state, fields, state.buttons, 'create account'), 'Create Account')
        self.assertIn('Verification required', self.bridge.page_state().headings,
                      [(f.label, f.control, f.input_type, f.form_scoped) for f in fields])

    def test_collapsed_signin_dialog_never_fills_background_password(self) -> None:
        import time
        self._open("workday_dialog_collapse.html")
        fields = self.bridge.list_fields()
        password = next(f for f in fields if f.active_dialog and f.label == 'Password')
        time.sleep(2.7)
        with self.assertRaises(BrowserToolError) as raised:
            self.bridge.answer_field(password.field_id, 'not-a-credential')
        self.assertEqual(raised.exception.code, 'stale_field')
        self.assertFalse(any(f.value for f in self.bridge.list_fields() if f.input_type == 'password'))

    def test_active_signin_dialog_wins_over_background_signup(self) -> None:
        from src.agents.ats_flow import classify_workday_page, WorkdayPage
        self._open("workday_dual_auth.html")
        fields = self.bridge.list_fields()
        self.assertEqual(classify_workday_page(self.bridge.page_state(), fields), WorkdayPage.SIGN_IN,
                         [(f.control, f.label, f.active_dialog) for f in fields])
        self.assertEqual(sum(f.active_dialog for f in fields if f.control == 'textbox'), 2)

    def test_active_workday_modal_choices_survive_chrome_button_limit(self) -> None:
        self._open("workday_legion_modal.html")
        state = self.bridge.page_state()
        self.assertIn("Apply Manually", state.buttons)
        self.assertIn("Autofill with Resume", state.buttons)
        self.assertEqual(state.buttons.count("Apply Manually"), 1)
        clicked = self.bridge.click(label="Apply Manually", allow_entry_apply=True, exact=True)
        self.assertEqual(clicked.get("clicked"), "Apply Manually")

    def test_guest_shell_submit_chrome_does_not_prove_final_review(self) -> None:
        self._open("workday_guest_shell.html")
        with self.assertRaises(BrowserToolError) as raised:
            self.bridge.continue_()
        self.assertEqual(raised.exception.code, "no_continue_control")

    def test_unlabeled_signin_inputs_and_panel_submit(self) -> None:
        self._open("workday_legion_signin.html")
        fields = self.bridge.list_fields()
        self.assertEqual(len([f for f in fields if f.label == "Email address"]), 1)
        self.assertEqual(len([f for f in fields if f.label == "Password"]), 1)
        submit = [f for f in fields if f.control == "button" and f.label == "Sign In" and f.field_id != ""]
        self.assertGreaterEqual(len(submit), 1)
        panel = submit[-1]
        self.bridge.click(field_id=panel.field_id)
        self.assertIn("My Information", self.bridge.page_state().headings)

    def test_unlabeled_next_is_scoped_to_wizard_form(self) -> None:
        self._open("workday_legion_next.html")
        self.assertIn("Save and Continue", self.bridge.page_state().continue_buttons)
        result = self.bridge.continue_()
        self.assertTrue(result.get("changed"))
        self.assertIn("My Experience", self.bridge.page_state().headings)


class BasicFormTests(LiveBase):
    def test_open_snapshot_fields(self) -> None:
        opened = self._open("basic.html")
        self.assertIn("basic.html", opened["url"])
        state = self.bridge.page_state()
        self.assertIsInstance(state, PageState)
        self.assertIn("Job Application", " ".join(state.headings))
        fields = self.bridge.list_fields()
        controls = {f.control for f in fields}
        for expected in ("textbox", "select", "radio", "checkbox", "file_upload", "button"):
            self.assertIn(expected, controls)
        labels = [f.label for f in fields]
        self.assertIn("First name", labels)

    def test_answer_text_radio_checkbox_select(self) -> None:
        self._open("basic.html")
        by_label = {f.label: f for f in self.bridge.list_fields()}
        self.assertEqual(self.bridge.answer_field(by_label["First name"].field_id, "Alex")["control"], "textbox")
        radio_id = by_label["Yes"].field_id
        self.assertEqual(self.bridge.answer_field(radio_id, "Yes")["control"], "radio")
        self.assertEqual(self.bridge.answer_field(by_label["Preferred location"].field_id, "Berlin")["control"], "select")
        self.assertEqual(self.bridge.answer_field(by_label["Willing to relocate"].field_id, "yes")["control"], "checkbox")

    def test_upload_fixture_document(self) -> None:
        self._open("basic.html")
        by_label = {f.label: f for f in self.bridge.list_fields()}
        upload = by_label["Resume (PDF)"]
        self.assertEqual(upload.accept, ".pdf")
        staged = Path(self._tmpdir.name) / "resume.pdf"
        staged.write_bytes(UPLOAD_FIXTURE.read_bytes())
        result = self.bridge.upload(upload.field_id, str(staged))
        self.assertEqual(result["filename"], "resume.pdf")

    def test_approved_resume_upload_checks_exact_bytes_at_actuation(self) -> None:
        from pytest import MonkeyPatch
        from s5_test_support import package_case
        from src.agents.application_browser import ResolverAnswerProvider
        from src.workflow.artifacts import generate_resume_pdf
        from src.workflow.approval_readiness import request_material_review
        from src.workflow.resume_provenance import retire_changed_material, verify_resume_binding
        import json

        self._open("approved_material.html")
        with MonkeyPatch.context() as patch:
            store, workflow, _, approvals, request = package_case(Path(self._tmpdir.name), patch, real_pdf=True)
            old_package = {key: value for key, value in request.context.extra["package"].items()
                           if key not in {"material_qa", "review_artifact_id"}}
            with store.transaction() as conn:
                conn.execute("UPDATE approvals SET status='APPROVED',context_json=? WHERE approval_id=?",
                             (json.dumps({"extra": {"package": old_package}}), request.approval_id))
            old_id = store.record_artifact(workflow.workflow_id, "resume_pdf", ref=old_package["ref"],
                                           digest=old_package["pdf_digest"])
            historical = next(row for row in store.list_artifacts(workflow.workflow_id) if row["artifact_id"] == old_id)
            self.assertIn("fresh material review", verify_resume_binding(store, workflow, historical)[1])
            self.assertIn("fresh material review", generate_resume_pdf(store, workflow.workflow_id)["error"])
            old_bytes = Path(old_package["ref"]).read_bytes()
            fresh = request_material_review(store, approvals, workflow.workflow_id)
            self.assertNotEqual(fresh.approval_id, request.approval_id)
            self.assertEqual(approvals.get(request.approval_id).context.extra["package"], old_package)
            self.assertEqual(Path(old_package["ref"]).read_bytes(), old_bytes)
            package = fresh.context.extra["package"]
            self.assertTrue(package["material_qa"]["text_match"])
            self.assertEqual(approvals.get(fresh.approval_id).status.value, "PENDING")
            self.assertEqual(approvals.resolve(fresh.approval_id, "APPROVE").status, "resolved")
            result = generate_resume_pdf(store, workflow.workflow_id)
            self.assertTrue(result["reused_approved_bytes"])
            artifact = next(a for a in store.list_artifacts(workflow.workflow_id)
                            if a["kind"] == "resume_pdf" and a["ref"] == result["pdf_path"])
            self.assertEqual(verify_resume_binding(store, workflow, artifact), (True, ""))
            self.assertEqual(artifact["digest"], package["pdf_digest"])
            self.assertEqual(artifact["ref"], package["ref"])
            uploaded_file = Path(artifact["ref"])
            approved = uploaded_file.read_bytes()
            binding = json.loads(artifact["metadata_json"])["resume_binding"]

            def authority(*, bytes_changed=False):
                if bytes_changed:
                    retire_changed_material(store, workflow.workflow_id, binding)
                    return False, "Resume bytes changed after approval. Request a fresh material review."
                return verify_resume_binding(store, workflow, artifact, retire_changed=True)

            provider = ResolverAnswerProvider(None, resume_path=artifact["ref"], resume_digest=artifact["digest"],
                                              resume_upload_authority=authority)
            agent = ApplicationBrowserAgent(self.bridge, provider)
            upload = next(f for f in self.bridge.list_fields() if f.control == "file_upload")

            def swap_during_upload(*args, **kwargs):
                uploaded_file.write_bytes(approved + b" replacement")
                return actual_upload(*args, **kwargs)

            actual_upload = self.bridge.upload
            patch.setattr(self.bridge, "upload", swap_during_upload)
            attached, reason = agent._upload_with_verification(upload, artifact["ref"])
            self.assertFalse(attached)
            self.assertIn("fresh material review", reason)
            self.assertIn("No attachment", self.bridge.page_text())
            self.assertEqual(approvals.get(fresh.approval_id).status.value, "SUPERSEDED")

            uploaded_file.write_bytes(approved)
            patch.setattr(self.bridge, "upload", actual_upload)
            self.assertFalse(agent._upload_with_verification(upload, artifact["ref"])[0])
            self.assertIn("No attachment", self.bridge.page_text())
            replacement = request_material_review(store, approvals, workflow.workflow_id)
            self.assertNotEqual(replacement.approval_id, fresh.approval_id)
            self.assertEqual(approvals.resolve(replacement.approval_id, "APPROVE").status, "resolved")
            promoted = generate_resume_pdf(store, workflow.workflow_id)
            new_artifact = next(a for a in store.list_artifacts(workflow.workflow_id)
                                if a["kind"] == "resume_pdf" and a["ref"] == promoted["pdf_path"])
            provider.resume_path = new_artifact["ref"]
            provider.resume_digest = new_artifact["digest"]
            provider.resume_upload_authority = lambda: verify_resume_binding(store, workflow, new_artifact)
            self.assertEqual(agent._upload_with_verification(upload, new_artifact["ref"]), (True, ""))
            self.assertIn(replacement.context.extra["package"]["pdf_digest"], self.bridge.page_text())
            self.assertFalse(any(g.action == "submit_application" for g in approvals.active_grants(workflow.workflow_id)))

    def test_continue_advances_step(self) -> None:
        self._open("basic.html")
        before = self.bridge.page_state().fingerprint
        result = self.bridge.continue_()
        self.assertEqual(result["clicked"], "Next")
        self.assertTrue(result["changed"])
        self.assertNotEqual(result["fingerprint"], before)
        self.assertIn("Step 2", " ".join(self.bridge.page_state().headings))

    def test_dialog_detected_and_dismissed(self) -> None:
        self._open("basic.html")
        self.assertEqual(self.bridge.page_state().dialogs, [])
        self.bridge.click(label="Help")
        state = self.bridge.page_state()
        self.assertTrue(state.dialogs)
        self.bridge.click(label="Close")
        self.assertEqual(self.bridge.page_state().dialogs, [])

    def test_unknown_option_is_structured(self) -> None:
        self._open("basic.html")
        by_label = {f.label: f for f in self.bridge.list_fields()}
        with self.assertRaises(BrowserToolError) as ctx:
            self.bridge.answer_field(by_label["Preferred location"].field_id, "Mars")
        self.assertEqual(ctx.exception.code, "option_not_found")


class ConditionalTests(LiveBase):
    def test_conditional_field_appears_without_navigation(self) -> None:
        self._open("conditional.html")
        before = self.bridge.page_state()
        self.assertNotIn("What type of sponsorship will you require?", before.field_labels)
        fields = self.bridge.list_fields()
        radios = [f for f in fields if f.control == "radio"]
        self.assertTrue(radios)
        # The group question is captured from the fieldset legend.
        self.assertEqual(radios[0].group_label, "Do you require sponsorship?")
        yes = next(f for f in radios if f.label == "Yes")
        self.bridge.answer_field(yes.field_id, "Yes")
        changed = self.bridge.wait_for_change(before.fingerprint, timeout_ms=5000)
        self.assertTrue(changed["changed"])
        after = self.bridge.page_state()
        self.assertNotEqual(after.fingerprint, before.fingerprint)
        self.assertIn("What type of sponsorship will you require?", after.field_labels)
        fields = {f.label: f for f in self.bridge.list_fields()}
        self.bridge.answer_field(fields["What type of sponsorship will you require?"].field_id, "H-1B")


class WorkdayAdaptivePageTests(LiveBase):
    """Adaptive questionnaire seams in real Chromium (repo-owned fixture).

    Covers the conditional follow-up shape Phase 8B walks: answering the
    parent reveals the child without navigation, and both commit exact
    values with a verified read-back. Referenced by test_step8_phase8b.
    """

    def test_conditional_followup_reveals_and_commits(self) -> None:
        self._open("conditional.html")
        before = self.bridge.page_state()
        self.assertNotIn("What type of sponsorship will you require?", before.field_labels)
        radios = [f for f in self.bridge.list_fields() if f.control == "radio"]
        self.assertTrue(radios)
        yes = next(f for f in radios if f.label == "Yes")
        self.bridge.answer_field(yes.field_id, "Yes")
        changed = self.bridge.wait_for_change(before.fingerprint, timeout_ms=5000)
        self.assertTrue(changed["changed"])
        after = self.bridge.page_state()
        self.assertNotEqual(after.fingerprint, before.fingerprint)
        self.assertIn("What type of sponsorship will you require?", after.field_labels)
        fields = {f.label: f for f in self.bridge.list_fields()}
        result = self.bridge.answer_field(
            fields["What type of sponsorship will you require?"].field_id, "H-1B",
        )
        self.assertIn(str(result.get("value_set") or ""), {"H-1B", "h1b"})
        checked = [f for f in self.bridge.list_fields() if f.control == "radio" and f.checked]
        self.assertEqual(len(checked), 1)
        self.assertEqual(checked[0].label, "Yes")


class WorkdayDisclosureTests(LiveBase):
    """Disclosure/self-ID and Review-boundary seams in real Chromium.

    The repo-owned disclosure fixture proves conditional reveals, exact
    fills and read-back on a Voluntary Disclosures page; the trap/ready
    fixtures pin the continue gate (S8-C04): a sidebar \"Review\" label
    with a visible Submit is not final review, while the active Review
    title is â€” and neither path ever clicks Submit.
    """

    def test_disclosure_reveal_fills_and_reads_back(self) -> None:
        self._open("workday_disclosures.html")
        state = self.bridge.page_state()
        self.assertIn("Voluntary Disclosures", state.headings)
        # Sidebar step labels are not headings: the active title stands alone.
        self.assertNotIn("Review", state.headings)
        before = state
        self.assertNotIn("What accommodation do you require?", before.field_labels)
        race_yes = next(f for f in self.bridge.list_fields()
                        if f.control == "radio" and f.group_label == "What is your race/ethnicity?"
                        and f.label == "Asian")
        self.bridge.answer_field(race_yes.field_id, "Asian")
        gender = next(f for f in self.bridge.list_fields() if f.label == "What is your gender?")
        self.bridge.answer_field(gender.field_id, "Prefer not to answer")
        disability_yes = next(f for f in self.bridge.list_fields()
                              if f.control == "radio" and f.group_label == "Do you have a disability?"
                              and f.label == "Yes")
        self.bridge.answer_field(disability_yes.field_id, "Yes")
        changed = self.bridge.wait_for_change(before.fingerprint, timeout_ms=5000)
        self.assertTrue(changed["changed"])
        after = self.bridge.page_state()
        self.assertNotEqual(after.fingerprint, before.fingerprint)
        self.assertIn("What accommodation do you require?", after.field_labels)
        fields = {f.label: f for f in self.bridge.list_fields()}
        self.bridge.answer_field(fields["What accommodation do you require?"].field_id, "None")
        checked = [f for f in self.bridge.list_fields()
                   if f.control == "radio" and f.checked
                   and f.group_label == "What is your race/ethnicity?"]
        self.assertEqual(len(checked), 1)
        self.assertEqual(checked[0].label, "Asian")

    def test_parent_hide_recovers_without_failure(self) -> None:
        import tempfile
        from db.workflow_store import WorkflowStore
        from src.agents.answer_resolver import AnswerResolver
        from src.agents.application_browser import ApplicationBrowserAgent, ResolverAnswerProvider
        from src.workflow.application_preparation import _HumanAnswerProvider
        from src.workflow.application_questions import ApplicationQuestionService
        from src.workflow.domain import CandidateProfile

        tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmpdir.cleanup)
        store = WorkflowStore(Path(tmpdir.name) / "state.sqlite")
        service = ApplicationQuestionService(store)
        profile = CandidateProfile(
            profile_id="prof-f6", full_name="Alex Doe",
            approved_application_answers={
                "future_sponsorship": "No", "sponsorship_type": "H-1B",
            },
        )
        resolver = AnswerResolver(profile, store=store, country_code="US")
        base = ResolverAnswerProvider(
            resolver, question_service=service,
            workflow_id="wf-f6", plan_id="prep",
        )
        provider = _HumanAnswerProvider(base, store, "wf-f6")
        agent = ApplicationBrowserAgent(self.bridge, provider, include_disclosures=True)
        result = agent.prepare(self.base_url + "/workday_hide_child.html")
        self.assertNotEqual(result.status, "FAILED", result.reason)

    def test_sidebar_review_with_submit_is_not_final_review(self) -> None:
        self._open("workday_sidebar_review_trap.html")
        state = self.bridge.page_state()
        self.assertIn("Submit Application", state.submit_buttons)
        with self.assertRaises(BrowserToolError) as raised:
            self.bridge.continue_()
        self.assertEqual(raised.exception.code, "no_continue_control")

    def test_sidebar_review_without_required_is_still_not_final_review(self) -> None:
        # F3 (Phase 8C review): a sidebar Review step beside the active
        # Application Questions title proves nothing, however complete the
        # questionnaire is. The Node continue gate must agree with the
        # Python section classifier on this trap page.
        self._open("workday_sidebar_review_noreq.html")
        state = self.bridge.page_state()
        self.assertIn("Review", state.headings)
        self.assertIn("Application Questions", state.headings)
        self.assertIn("Submit Application", state.submit_buttons)
        with self.assertRaises(BrowserToolError) as raised:
            self.bridge.continue_()
        self.assertEqual(raised.exception.code, "no_continue_control")

    def test_signature_section_names_are_never_derived_from_the_profile(self) -> None:
        # F1 (Phase 8C review): a bare "First name" inside the Electronic
        # Signature section carries section meaning the field label omits.
        # The personal name fills from the profile; both signature names
        # stay honest needs and nothing is submitted.
        import tempfile
        from db.workflow_store import WorkflowStore
        from src.agents.answer_resolver import AnswerResolver
        from src.agents.application_browser import ApplicationBrowserAgent, ResolverAnswerProvider
        from src.workflow.application_preparation import _HumanAnswerProvider
        from src.workflow.application_questions import ApplicationQuestionService
        from src.workflow.domain import CandidateProfile

        tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmpdir.cleanup)
        store = WorkflowStore(Path(tmpdir.name) / "state.sqlite")
        service = ApplicationQuestionService(store)
        profile = CandidateProfile(
            profile_id="prof-sig", full_name="Alex Doe",
            approved_application_answers={"first_name": "Alex", "last_name": "Doe"},
        )
        resolver = AnswerResolver(profile, store=store, country_code="US")
        base = ResolverAnswerProvider(
            resolver, question_service=service,
            workflow_id="wf-sig", plan_id="prep",
        )
        provider = _HumanAnswerProvider(base, store, "wf-sig")
        agent = ApplicationBrowserAgent(self.bridge, provider, include_disclosures=True)
        result = agent.prepare(self.base_url + "/workday_signature_section.html")
        by_id = {f.field_id: f for f in result.filled}
        self.assertEqual(getattr(by_id.get("f1"), "value", None), "Alex")
        self.assertNotIn("f2", by_id)
        self.assertNotIn("f3", by_id)
        need_ids = {n.field_id for n in result.needs}
        self.assertIn("f2", need_ids)
        self.assertIn("f3", need_ids)
        self.assertFalse(result.review_verified)

    def test_active_review_reports_ready_without_submitting(self) -> None:
        self._open("workday_review_ready.html")
        result = self.bridge.continue_()
        self.assertTrue(result.get("ready_for_final_review"))
        # Still on the review page: readiness never actuates submission.
        self.assertIn("Review Your Application", self.bridge.page_state().headings)
        with self.assertRaises(BrowserToolError) as raised:
            self.bridge.click(label="Submit Application")
        self.assertEqual(raised.exception.code, "submit_not_allowed")


class WorkdayAuditTests(LiveBase):
    def test_chrome_full_phrase_review_and_disclosures_do_not_own_active_content(self):
        self._open('workday_audit_sidebar.html')
        from src.agents.application_browser import ApplicationBrowserAgent, FixtureAnswerProvider
        state = self.bridge.page_state()
        self.assertIn('Review and Submit', state.headings)
        self.assertEqual(state.active_headings, ['Application Questions'])
        agent = ApplicationBrowserAgent(self.bridge, FixtureAnswerProvider({}), include_disclosures=True)
        ok, reason, proven = agent._verify_final_review({})
        self.assertFalse(ok, reason)
        self.assertFalse(proven)
        with self.assertRaises(BrowserToolError):
            self.bridge.continue_()

    def _check_reset(self, button):
        from src.agents.application_browser import ApplicationBrowserAgent, FixtureAnswerProvider, FilledField
        self._open('workday_audit_choices.html')
        fields = self.bridge.list_fields()
        checkbox = next(f for f in fields if f.control == 'checkbox')
        yes = next(f for f in fields if f.control == 'radio' and f.label == 'Yes')
        self.bridge.answer_field(checkbox.field_id, 'Yes')
        self.bridge.answer_field(yes.field_id, 'Yes')
        filled = {f.field_id: FilledField(f.field_id, f.label, f.control, 'Yes') for f in (checkbox, yes)}
        agent = ApplicationBrowserAgent(self.bridge, FixtureAnswerProvider({}), include_disclosures=True)
        ok, reason, _ = agent._verify_final_review(filled)
        self.assertTrue(ok, reason)
        self.bridge.click(label=button, exact=True)
        ok, reason, proven = agent._verify_final_review(filled)
        self.assertFalse(ok, reason)
        self.assertFalse(proven)

    def test_current_checkbox_readback(self):
        self._check_reset('Reset permission')

    def test_current_native_radio_readback(self):
        self._check_reset('Reset choice')


class WorkdayStagedFormTests(LiveBase):
    def test_calendar_edit_changes_the_controlled_model_not_only_temporary_dom_value(self):
        self._open('workday_controlled_date.html')
        month=next(f for f in self.bridge.list_fields() if f.label=='Month')
        self.bridge.answer_field(month.field_id,'11')
        self.bridge.click(label='Save and Continue',exact=True)
        self.assertIn('11/01/2026',self.bridge.page_text())

    def test_calendar_metadata_and_readonly_review_value_are_observed(self):
        self._open('workday_controlled_date.html')
        month=next(f for f in self.bridge.list_fields() if f.label=='Month')
        self.assertEqual(month.date_component,'month')
        self.assertEqual(month.date_order,'MDY')
        self.bridge.click(label='Save and Continue',exact=True)
        snapshot=self.bridge.review_values([{'question_id':'date','question':'When is the earliest date you would be able to start with us?','section':'Application Questions'}])
        self.assertEqual(snapshot['values'][0]['value'],'01/01/2026')

    def test_clipped_radio_uses_its_visible_owned_label(self):
        self._open('workday_clipped_radio.html')
        target=next(f for f in self.bridge.list_fields() if f.control=='radio')
        self.bridge.answer_field(target.field_id,'No')
        selected=[f for f in self.bridge.list_fields() if f.control=='radio' and f.checked]
        self.assertEqual([f.label for f in selected],['No'])

    def test_active_auth_dialog_owns_duplicate_background_ids(self):
        self._open('workday_duplicate_auth_ids.html')
        target=next(f for f in self.bridge.list_fields() if f.active_dialog and f.control=='textbox' and f.input_type!='password')
        self.bridge.answer_field(target.field_id,'synthetic@example.com')
        fields=self.bridge.list_fields()
        self.assertEqual(next(f for f in fields if f.field_id==target.field_id).value,'synthetic@example.com')
        self.assertFalse(any(f.value for f in fields if not f.active_dialog and f.control=='textbox'))

    def test_split_calendar_component_survives_blur_and_neighbor_fill(self):
        self._open('workday_split_date_commit.html')
        fields=self.bridge.list_fields()
        month=next(f for f in fields if f.label=='Month')
        day=next(f for f in fields if f.label=='Day')
        self.bridge.answer_field(month.field_id,'11')
        self.bridge.answer_field(day.field_id,'01')
        current=next(f for f in self.bridge.list_fields() if f.label=='Month')
        self.assertEqual(int(current.value),11)

    def test_owned_upload_success_is_not_validation_but_real_errors_remain(self):
        for mode in ('success', 'error', 'mixed', 'unowned', 'unverified'):
            with self.subTest(mode=mode):
                self._open('workday_upload_validation.html?mode=' + mode)
                issues = self.bridge.validation_errors()
                messages = [issue.message for issue in issues]
                if mode == 'unverified':
                    self.assertIn('approved.pdf successfully uploaded', messages)
                    continue
                self.assertNotIn('approved.pdf successfully uploaded', messages)
                if mode == 'success':
                    self.assertEqual(issues, [])
                elif mode == 'error':
                    self.assertIn('A required employment date is missing', messages)
                    self.assertTrue(any(issue.field_id for issue in issues))
                elif mode == 'mixed':
                    self.assertTrue(any('Another attachment failed' in message for message in messages))
                else:
                    self.assertIn('Unowned successfully uploaded message', messages)

    def test_checkbox_actuation_never_clicks_a_submit_overlay(self):
        self._open('workday_covered_consent.html')
        checkbox = next(f for f in self.bridge.list_fields() if f.control == 'checkbox')
        try:
            self.bridge.answer_field(checkbox.field_id, 'Yes')
        except BrowserToolError:
            pass  # abstention under an obstruction is safe; submitting is not
        self.assertNotIn('Unexpected submission', self.bridge.page_text())

    def test_cookie_dismissal_never_accepts_an_application_legal_decision(self):
        self._open('workday_legal_and_cookie.html')
        result = self.bridge.dismiss_overlays()
        self.assertEqual(result['dismissed'], ['Accept All Cookies'])
        self.assertNotIn('Unapproved legal agreement', self.bridge.page_text())

    def test_option_probe_cannot_activate_a_native_submit_trigger(self):
        self._open('workday_submit_combo.html')
        country = next(f for f in self.bridge.list_fields() if f.name == 'country')
        with self.assertRaises(BrowserToolError) as raised:
            self.bridge.field_options_snapshot(country.field_id)
        self.assertEqual(raised.exception.code, 'submit_not_allowed')
        self.assertNotIn('Unexpected submission', self.bridge.page_text())

    def test_option_fill_cannot_activate_a_native_submit_trigger(self):
        self._open('workday_submit_combo.html')
        country = next(f for f in self.bridge.list_fields() if f.name == 'country')
        with self.assertRaises(BrowserToolError) as raised:
            self.bridge.answer_field(country.field_id, 'United States of America')
        self.assertEqual(raised.exception.code, 'submit_not_allowed')
        self.assertNotIn('Unexpected submission', self.bridge.page_text())

    def test_country_selection_never_commits_an_ambiguous_prefix_first(self):
        self._open('workday_country_commit.html')
        country = next(f for f in self.bridge.list_fields() if f.name == 'country')
        self.bridge.answer_field(country.field_id, 'United States of America')
        self.assertNotIn('Unintended Uruguay selection', self.bridge.page_text())
        current = next(f for f in self.bridge.list_fields() if f.name == 'country')
        self.assertEqual(current.value, 'United States of America')

    def test_no_does_not_select_notifications_in_a_workday_combobox(self):
        self._open('workday_country_commit.html?notifications=1')
        country = next(f for f in self.bridge.list_fields() if f.name == 'country')
        with self.assertRaises(BrowserToolError):
            self.bridge.answer_field(country.field_id, 'No')
        current = next(f for f in self.bridge.list_fields() if f.name == 'country')
        self.assertFalse(current.value)

    def test_continue_never_force_clicks_an_overlaid_option(self):
        self._open('workday_covered_continue.html')
        with self.assertRaises(BrowserToolError):
            self.bridge.continue_(timeout_ms=500)
        country = next(f for f in self.bridge.list_fields() if f.label == 'Country')
        self.assertEqual(country.value, 'United States of America')

    def test_read_only_probe_never_force_clicks_a_covered_owner(self):
        self._open('workday_popup_over_owner.html')
        country = next(f for f in self.bridge.list_fields() if f.name == 'country')
        snapshot = self.bridge.field_options_snapshot(country.field_id)
        current = next(f for f in self.bridge.list_fields() if f.name == 'country')
        self.assertEqual(current.value, 'United States of America', snapshot)
        self.assertFalse(snapshot['complete'], snapshot)

    def test_read_only_probe_reports_unexpected_selection_changes(self):
        self._open('workday_popup_over_owner.html?escape-select=1')
        country = next(f for f in self.bridge.list_fields() if f.name == 'country')
        with self.assertRaises(BrowserToolError) as raised:
            self.bridge.field_options_snapshot(country.field_id)
        self.assertEqual(raised.exception.code, 'observation_changed_value')

    def test_owned_popup_is_dismissed_before_observing_a_neighbor(self):
        self._open('workday_owned_popup_close.html')
        for name in ('authorization', 'relocation'):
            target = next(f for f in self.bridge.list_fields() if f.name == name)
            snapshot = self.bridge.field_options_snapshot(target.field_id)
            self.assertTrue(snapshot['complete'], (name, snapshot))
            self.assertEqual(snapshot['options'], ['Yes', 'No'])
            current = next(f for f in self.bridge.list_fields() if f.name == name)
            self.assertFalse(current.value)

    def test_placeholder_inventory_waits_for_owned_options_without_selecting(self):
        self._open('workday_staged_country.html')
        country = next(f for f in self.bridge.list_fields() if f.name == 'country')
        snapshot = self.bridge.field_options_snapshot(country.field_id)
        self.assertTrue(snapshot['complete'], snapshot)
        self.assertIn('United States of America', snapshot['options'])
        self.assertNotIn('Select One', snapshot['options'])
        current = next(f for f in self.bridge.list_fields() if f.name == 'country')
        self.assertEqual(current.value, 'United States of America')

    def test_never_loaded_placeholder_is_incomplete_not_a_real_choice(self):
        self._open('workday_staged_country.html?never=1')
        country = next(f for f in self.bridge.list_fields() if f.name == 'country')
        snapshot = self.bridge.field_options_snapshot(country.field_id)
        self.assertFalse(snapshot['complete'], snapshot)
        self.assertEqual(snapshot['options'], [])


class ComboboxTests(LiveBase):
    def test_custom_combobox_selection(self) -> None:
        self._open("combobox.html")
        fields = {f.label: f for f in self.bridge.list_fields()}
        self.assertIn("Department", fields)
        self.assertEqual(fields["Department"].control, "combobox")
        result = self.bridge.answer_field(fields["Department"].field_id, "Data Science")
        self.assertEqual(result["control"], "combobox")


class SelectOneTests(LiveBase):
    """GE questionnaire "Select One" controls: <button aria-haspopup="listbox">
    must collect as a combobox (never a plain button â€” button-collecting made
    them invisible to the fill loop), carry the question legend as group text
    and the '*'/'Required' required signal, and fill by option text."""

    def test_keyboard_commit_preserves_popup_focus(self) -> None:
        # Popup owns keyboard navigation after opening; focusing the trigger
        # for every key loses that navigation. Pointer commits are unavailable.
        self._open("select_one.html?keyboard=1")
        first, second = [f for f in self.bridge.list_fields() if f.control == "combobox"]
        self.bridge.answer_field(first.field_id, "Yes")
        self.bridge.answer_field(second.field_id, "No")
        after = {f.field_id: f for f in self.bridge.list_fields()}
        self.assertTrue(after[first.field_id].label.strip().lower().startswith("yes"))
        self.assertTrue(after[second.field_id].label.strip().lower().startswith("no"))

    def test_custom_workday_options_are_exposed_before_answering(self) -> None:
        self._open('select_one.html')
        first, second = [f for f in self.bridge.list_fields() if f.control == 'combobox']
        self.assertEqual(self.bridge.field_options(first.field_id), ['Yes', 'No'])
        self.assertEqual(self.bridge.field_options(second.field_id), ['Yes', 'No'])
        self.assertFalse([f for f in self.bridge.list_fields() if f.control == 'listbox'])
        self.assertEqual(self.bridge.answer_field(second.field_id, 'No')['value_set'], 'No')

    def test_option_probe_ignores_later_stale_listbox(self) -> None:
        self._open('select_one.html?stale=1')
        first = next(f for f in self.bridge.list_fields() if f.control == 'combobox')
        snapshot = self.bridge.field_options_snapshot(first.field_id)
        self.assertEqual(snapshot['options'], ['Yes', 'No'])
        self.assertTrue(snapshot['complete'])

    def test_option_probe_marks_virtualized_list_partial(self) -> None:
        self._open('select_one.html?partial=1')
        first = next(f for f in self.bridge.list_fields() if f.control == 'combobox')
        snapshot = self.bridge.field_options_snapshot(first.field_id)
        self.assertEqual(snapshot['options'], ['Yes', 'No'])
        self.assertFalse(snapshot['complete'])

    def test_option_probe_does_not_trust_virtualized_list_without_aria_size(self) -> None:
        self._open('select_one.html?virtual-no-aria=1')
        first = next(f for f in self.bridge.list_fields() if f.control == 'combobox')
        snapshot = self.bridge.field_options_snapshot(first.field_id)
        self.assertFalse(snapshot['complete'])

    def test_combobox_fill_ignores_a_stale_neighbour_popup(self) -> None:
        self._open('select_one.html?stale=1')
        first = next(f for f in self.bridge.list_fields() if f.control == 'combobox')
        self.assertEqual(self.bridge.answer_field(first.field_id, 'Yes')['value_set'], 'Yes')

    def test_workday_prefilled_button_choice_is_observed_as_value(self) -> None:
        self._open('select_one.html?prefilled=1')
        first = next(f for f in self.bridge.list_fields() if f.control == 'combobox')
        self.assertEqual(first.value, 'Yes')


    def test_field_reference_survives_conditional_insertion(self) -> None:
        self._open("select_one.html?dynamic=1")
        first, second = [f for f in self.bridge.list_fields() if f.control == "combobox"]
        self.bridge.answer_field(first.field_id, "Yes")
        # The first answer inserts an input before the second dropdown.
        # Its cached reference must not silently target that new input.
        result = self.bridge.answer_field(second.field_id, "No")
        self.assertEqual(result["control"], "combobox")
        after = {f.field_id: f for f in self.bridge.list_fields()}
        self.assertTrue(after[second.field_id].label.strip().lower().startswith("no"))
        extra = next(f for f in after.values() if f.label == "Conditional detail")
        self.assertFalse(extra.value)

    def test_haspopup_button_is_a_required_combobox_and_fills(self) -> None:
        self._open("select_one.html")
        combos = [f for f in self.bridge.list_fields() if f.control == "combobox"]
        self.assertEqual(len(combos), 2, [f.label for f in self.bridge.list_fields()])
        first, second = combos
        # Question text + required marker ride the legend, not the button label.
        self.assertIn("legally authorized to work", first.group_label or "")
        self.assertIn("future", second.group_label or "")
        self.assertTrue(first.required)
        self.assertTrue(second.required)
        # Filling opens the transient listbox and commits by option text.
        result = self.bridge.answer_field(first.field_id, "Yes")
        self.assertEqual(result["control"], "combobox")
        self.assertEqual(result["value_set"], "Yes")
        result2 = self.bridge.answer_field(second.field_id, "No")
        self.assertEqual(result2["value_set"], "No")
        # The trigger text reads back the selection; first choice untouched.
        after = {f.field_id: f for f in self.bridge.list_fields()}
        self.assertTrue((after[first.field_id].label or "").strip().lower().startswith("yes"))
        self.assertTrue((after[second.field_id].label or "").strip().lower().startswith("no"))


def _approved(**fields):
    """Record whose supplied fields are human-approved (never resume-extracted hints)."""
    return {**fields, 'provenance': {name: {'user_approved': True} for name in fields}}


class WorkdayExperienceTests(LiveBase):
    def _filler(self, employment=(), education=(), answers=None):
        from src.workflow.workday_history import WorkdayHistoryFiller
        filler = WorkdayHistoryFiller(self.bridge, answers=answers, employment=list(employment),
                                      education=list(education))
        return filler, filler.run()

    def test_required_location_without_approved_value_is_not_guessed(self) -> None:
        self._open('workday_experience.html?required-location')
        _, outcome = self._filler(employment=[_approved(record_id='job-1', title='Engineer',
                                                         employer='Example Co', start_date='01/2020',
                                                         end_date='02/2021')])
        self.assertEqual(outcome.status, 'needs_input')
        self.assertTrue(any('Location' in need.label for need in outcome.needs))
        self.assertNotIn('Arizona', repr(outcome))
        fields = self.bridge.list_fields()
        self.assertTrue(all(not f.value for f in fields if f.name == 'location'))

    def test_repeating_cards_fill_and_rerun_without_duplicates(self) -> None:
        self._open('workday_experience.html')
        entries = [
            _approved(record_id='job-1', title='AVP - Engineer', employer='Wells Fargo Bank', start_date='08/2025',
                      is_current=True, summary='â€¢ Built data pipelines.'),
            _approved(record_id='job-2', title='Software Engineer', employer='L&T Infotech', start_date='12/2019',
                      end_date='08/2021', summary='â€¢ Delivered automation.'),
        ]
        _, first = self._filler(employment=entries)
        self.assertEqual(first.status, 'complete', first.needs)
        _, second = self._filler(employment=entries)
        self.assertEqual(second.status, 'complete', second.needs)
        self.assertEqual(second.actions, 0)
        fields = self.bridge.list_fields()
        self.assertEqual(sum(f.name == 'jobTitle' for f in fields), 2)
        self.assertEqual(sum(f.checked for f in fields if f.control == 'checkbox'), 1)
        self.assertEqual([f.value for f in fields if f.name == 'location'], ['', ''])
        self.assertIn('Built data pipelines.', ' '.join(str(f.value) for f in fields))


class WorkdayHistoryCardsTests(LiveBase):
    """Phase 8A on workday_history_cards.html: section-owned cards, delayed Add, typeaheads, degree listbox."""

    def _run(self, employment=(), education=(), answers=None):
        from src.workflow.workday_history import WorkdayHistoryFiller
        filler = WorkdayHistoryFiller(self.bridge, answers=answers, employment=list(employment),
                                      education=list(education))
        return filler, filler.run()

    def _cards(self, kind):
        from src.workflow.workday_history import cards_from
        return cards_from(self.bridge.workday_history_snapshot()['sections'][kind])

    def test_duplicate_cleanup_removes_only_proved_owned_copies(self):
        from src.workflow.workday_history import WorkdayHistoryFiller

        self._open('workday_history_cards.html?seed=live-copy')
        approved = _approved(record_id='test-role', employer='Synthetic Company', title='Test Engineer',
                             start_date='01/2020', end_date='02/2021')
        filler = WorkdayHistoryFiller(self.bridge, employment=[approved], repair_saved_employment=True,
                                      retouch_saved_employment=True, sleep=lambda _: None)
        before = filler._cards('employment')
        self.assertEqual(len(before), 3)
        filler._section('employment')
        self.assertFalse(filler.needs, filler.needs)
        self.assertEqual([card.key for card in self._cards('employment')], ['workExperience-40'])
        self.assertEqual(filler.actions, 6)

    def test_duplicate_cleanup_refuses_neighboring_attachment_delete(self):
        from src.workflow.workday_history import WorkdayHistoryFiller

        self._open('workday_history_cards.html?seed=live-copy&unowned-delete')
        approved = _approved(record_id='test-role', employer='Synthetic Company', title='Test Engineer',
                             start_date='01/2020', end_date='02/2021')
        filler = WorkdayHistoryFiller(self.bridge, employment=[approved], repair_saved_employment=True,
                                      sleep=lambda _: None)
        with self.assertRaises(BrowserToolError) as raised:
            filler._remove_approved_duplicates(filler._cards('employment'))
        self.assertEqual(raised.exception.code, 'control_not_found')
        self.assertEqual(len(self._cards('employment')), 3)

    def test_crc_saved_review_verifies_only_the_retouched_roles(self):
        from src.workflow.workday_history import WorkdayHistoryFiller, saved_workday_employment_matches

        roles = [_approved(record_id=f'role-{i}', employer=f'Synthetic Company {i}', title=f'Test Engineer {i}',
                           summary=f'Synthetic description {i}', start_date='01/2020', end_date='02/2021')
                 for i in range(1, 7)]
        for incomplete in (False, True):
            with self.subTest(incomplete=incomplete):
                self._open('workday_history_cards.html?seed=live-repair' + ('&drop' if incomplete else ''))
                filler = WorkdayHistoryFiller(self.bridge, employment=roles, repair_saved_employment=True,
                                              retouch_saved_employment=True, sleep=lambda _: None)
                filler._section('employment')
                self.assertFalse(filler.needs, filler.needs)
                expected = filler._approved_readback()['employment']
                self.assertEqual(len(expected), 6)
                self.bridge.continue_()
                state = self.bridge.session_info()['storage_state']
                old_pid = self.bridge.transport._proc.pid
                self.bridge.close()
                self.bridge.transport.shutdown()
                self.bridge = self._bridge()
                self.bridge.open(self.base_url + '/workday_history_cards.html?seed=review-only', storage_state=state)
                self.assertNotEqual(self.bridge.transport._proc.pid, old_pid)
                saved = self.bridge.workday_review_employment()
                self.assertTrue(saved['complete'], saved)
                self.assertEqual(len(saved['roles']), 5 if incomplete else 6)
                self.assertEqual(saved_workday_employment_matches(expected, saved), not incomplete)

    def _work_pair(self):
        return [
            _approved(record_id='job-1', employer='Globex', title='Analyst', start_date='03/2015',
                      end_date='12/2018', location='Austin'),
            _approved(record_id='job-2', employer='Acme Corp', title='Engineer', start_date='06/2019',
                      is_current=True, summary='Built data pipelines.'),
        ]

    def _school(self):
        return _approved(record_id='edu-1', institution='Penn State University', degree='BS',
                         field='Mechanical Engineering', start_date='08/2014', end_date='05/2018',
                         gpa='3.6', gpa_scale='4.0')

    def test_empty_sections_add_scoped_cards_and_commit_each_value(self) -> None:
        self._open('workday_history_cards.html')
        _, outcome = self._run(self._work_pair(), [self._school()])
        self.assertEqual(outcome.status, 'complete', outcome.needs)
        employment = self._cards('employment')
        self.assertEqual(sorted(c.text('employer') for c in employment), ['Acme Corp', 'Globex'])
        acme = next(c for c in employment if c.text('employer') == 'Acme Corp')
        self.assertTrue(acme.current)
        self.assertEqual(acme.text('summary'), 'Built data pipelines.')
        school = self._cards('education')
        self.assertEqual(len(school), 1)
        self.assertEqual(school[0].text('institution'), 'Penn State University')
        self.assertEqual(school[0].text('degree'), 'Bachelor of Science')
        self.assertEqual(school[0].text('field'), 'Mechanical Engineering')
        self.assertEqual(school[0].text('gpa'), '3.6 / 4.0')
        self.assertEqual((school[0].values['start_month'], school[0].values['start_year']), ('8', '2014'))

    def test_rerun_on_the_same_page_adds_no_duplicates(self) -> None:
        self._open('workday_history_cards.html')
        self._run(self._work_pair(), [self._school()])
        before = (len(self._cards('employment')), len(self._cards('education')))
        _, again = self._run(self._work_pair(), [self._school()])
        self.assertEqual(again.status, 'complete', again.needs)
        self.assertEqual(again.actions, 0)
        self.assertEqual((len(self._cards('employment')), len(self._cards('education'))), before)

    def test_save_reopen_in_fresh_browser_tool_process_preserves_verified_cards(self):
        self._open('workday_history_cards.html?persist')
        _, outcome = self._run(self._work_pair(), [self._school()])
        self.assertEqual(outcome.status, 'complete', outcome.needs)
        before = self.bridge.workday_history_snapshot()['sections']
        result = self.bridge.continue_()
        self.assertTrue(result.get('changed'), result)
        state = self.bridge.session_info()['storage_state']
        old_pid = self.bridge.transport._proc.pid
        self.bridge.close()
        self.bridge.transport.shutdown()
        self.bridge = self._bridge()
        self.bridge.open(self.base_url + '/workday_history_cards.html?persist', storage_state=state)
        self.assertNotEqual(self.bridge.transport._proc.pid, old_pid)
        after = self.bridge.workday_history_snapshot()['sections']
        import copy
        def without_owners(sections):
            sections = copy.deepcopy(sections)
            owners = []
            for section in sections.values():
                for card in section.get('cards', []):
                    owners.append(card.pop('dom_owner'))
            return sections, owners
        before_values, before_owners = without_owners(before)
        after_values, after_owners = without_owners(after)
        self.assertEqual(after_values, before_values)
        self.assertTrue(all(before_owners) and all(after_owners))
        self.assertTrue(set(before_owners).isdisjoint(after_owners))
        filler, reopened = self._run(self._work_pair(), [self._school()])
        self.assertEqual(reopened.status, 'complete', reopened.needs)
        self.assertEqual(reopened.actions, 0)
        self.assertEqual(filler.adds, {'employment': 0, 'education': 0})

    def test_seeded_cards_match_by_identity_despite_non_sequential_ids(self) -> None:
        self._open('workday_history_cards.html?seed=matched')
        filler, outcome = self._run([
            _approved(record_id='job-1', employer='Globex', title='Analyst', start_date='03/2015', end_date='12/2018'),
            _approved(record_id='job-2', employer='Acme Corp', title='Engineer', start_date='01/2019',
                      end_date='06/2021', location='Remote'),
        ])
        # The page shows an Education section but no approved school exists: that is an honest
        # question, not a silent skip. Work matching itself must make no writes.
        self.assertEqual([n.question for n in outcome.needs],
                         ['Workday Education: School or University for the first education entry'])
        self.assertEqual(outcome.actions, 0)
        self.assertEqual(filler.assigned['employment'], {'job-1': 'workExperience-3', 'job-2': 'workExperience-12'})
        self.assertEqual(sorted(c.key for c in self._cards('employment')), ['workExperience-12', 'workExperience-3'])

    def test_duplicate_portal_cards_block_without_mutation(self) -> None:
        self._open('workday_history_cards.html?seed=duplicate')
        _, outcome = self._run([_approved(record_id='job-2', employer='Acme Corp', title='Engineer',
                                          start_date='01/2019')])
        self.assertEqual(outcome.status, 'needs_input')
        self.assertIn('matches 2', outcome.needs[0].reason)
        self.assertEqual(outcome.actions, 0)
        self.assertEqual(len(self._cards('employment')), 2)

    def test_conflicting_portal_location_is_asked_and_not_overwritten(self) -> None:
        self._open('workday_history_cards.html?seed=matched')
        _, outcome = self._run([
            _approved(record_id='job-2', employer='Acme Corp', title='Engineer', start_date='01/2019',
                      end_date='06/2021', location='Austin'),
        ])
        self.assertEqual(outcome.status, 'needs_input')
        acme = next(c for c in self._cards('employment') if c.text('employer') == 'Acme Corp')
        self.assertEqual(acme.text('location'), 'Remote')

    def test_unmatched_school_card_is_flagged_and_never_substituted(self) -> None:
        self._open('workday_history_cards.html?seed=unmatched-edu')
        _, outcome = self._run(education=[self._school()])
        self.assertEqual(outcome.status, 'needs_input')
        self.assertIn('does not match an approved record', outcome.needs[0].reason)
        schools = sorted(c.text('institution') for c in self._cards('education'))
        self.assertEqual(schools, ['Penn State University', 'Pennsylvania State University'])

    def test_degree_without_a_matching_option_is_asked_and_not_chosen(self) -> None:
        self._open('workday_history_cards.html')
        doctor = _approved(record_id='edu-2', institution='Penn State University',
                           degree='Doctor of Philosophy', start_date='08/2014')
        _, outcome = self._run(education=[doctor])
        self.assertEqual(outcome.status, 'needs_input')
        self.assertEqual(self._cards('education')[0].text('degree'), '')

    def test_year_only_school_start_is_asked_and_left_blank(self) -> None:
        self._open('workday_history_cards.html')
        school = _approved(record_id='edu-3', institution='Penn State University', degree='BS', start_date='2014')
        _, outcome = self._run(education=[school])
        self.assertEqual(outcome.status, 'needs_input')
        self.assertIn('month and year', outcome.needs[0].question)
        self.assertEqual(self._cards('education')[0].values['start_year'], '')

    def test_extracted_employment_is_never_entered_before_approval(self) -> None:
        self._open('workday_history_cards.html')
        extracted = {'record_id': 'job-1', 'employer': 'Globex', 'title': 'Analyst', 'start_date': '03/2015'}
        _, outcome = self._run(employment=[extracted])
        self.assertEqual(outcome.status, 'needs_input')
        self.assertIn('record to approve', outcome.needs[0].question)
        self.assertEqual(self._cards('employment'), [])


class WorkdayHistoryOwnershipTests(LiveBase):
    """Review repros: popup must be OWNED and selections freshly resolved."""

    def test_degree_choice_cannot_click_a_neighboring_listbox(self) -> None:
        self._open('degree_neighbor.html')
        result = self.bridge.workday_history_act({'op': 'choose', 'key': 'education-16', 'field': 'degree',
                                                  'value': 'Bachelor of Science'})
        self.assertTrue(result['committed'], result)
        self.assertNotIn('neighbor-changed', self.bridge.page_text())

    def test_late_search_text_never_commits_without_a_real_selection(self) -> None:
        self._open('late_typeahead.html')
        result = self.bridge.workday_history_act({'op': 'choose', 'key': 'education-16', 'field': 'field',
                                                  'value': 'Mechanical Engineering'})
        self.assertTrue(result['committed'], result)
        card = self.bridge.workday_history_snapshot()['sections']['education']['cards'][0]
        self.assertEqual(card['values']['field'], 'Mechanical Engineering', (result, card))

    def test_virtualized_degree_cannot_select_a_different_visible_index(self) -> None:
        self._open('virtual_degree.html')
        result = self.bridge.workday_history_act({'op': 'choose', 'key': 'education-16', 'field': 'degree',
                                                  'value': 'Bachelor of Science'})
        card = self.bridge.workday_history_snapshot()['sections']['education']['cards'][0]
        self.assertNotEqual(card['values']['degree'], 'Master of Science', (result, card))
        self.assertTrue(result['committed'], result)
        self.assertEqual(card['values']['degree'], 'Bachelor of Science')


class PopupChromeTests(LiveBase):
    def test_typeahead_popup_is_not_a_list_of_application_questions(self) -> None:
        self._open('workday_popup_chrome.html')
        fields = self.bridge.list_fields()
        self.assertTrue(any(f.label == 'Country Phone Code*' and f.required for f in fields))
        self.assertFalse([f for f in fields if f.control in {'listbox', 'radio'}], fields)


class SharedNamePhoneTests(LiveBase):
    def test_rerender_never_redirects_phone_number_into_extension(self) -> None:
        import time

        self._open('phone_same_name.html')
        before = self.bridge.list_fields()
        number = next(f for f in before if f.label == 'Phone Number*')
        time.sleep(1.5)  # SPA inserts another same-name input ahead of the target
        self.bridge.answer_field(number.field_id, '2025550147')
        after = self.bridge.list_fields()
        phone = next(f for f in after if f.label == 'Phone Number*')
        self.assertEqual(phone.value, '2025550147')
        self.assertFalse(any(f.value for f in after if f.label == 'Phone Extension'))


class TypeaheadTests(LiveBase):
    """GE-style typeaheads: typed text never commits; only an option click
    creates the chip. Fills must commit via option click, fuzzy-match option
    text, and never re-click an already-committed chip (that toggles it off)."""

    def _open_typed(self) -> dict:
        self._open("typeahead.html")
        return {f.label: f for f in self.bridge.list_fields()}

    def test_phone_code_answer_commits_option_chip(self) -> None:
        fields = self._open_typed()
        result = self.bridge.answer_field(fields["Country / Territory Phone Code*"].field_id, "1")
        # The bare answer "1" must commit the matching dropdown option.
        self.assertEqual(result["value_set"], "United States of America (+1)")
        self.bridge.continue_()
        issues = self.bridge.validation_errors()
        self.assertFalse(any("Country / Territory Phone Code" in i.message for i in issues), issues)

    def test_fuzzy_option_match_and_repeat_answer_is_safe(self) -> None:
        fields = self._open_typed()
        result = self.bridge.answer_field(
            fields["How Did You Hear About Us?*"].field_id, "GE Aerospace careers site"
        )
        # Operator answer differs from the real option text; token overlap must win.
        self.assertEqual(result["value_set"], "GE Aerospace Careers Website")
        # Answering again must NOT re-click the committed chip (toggle would erase it).
        repeat = self.bridge.answer_field(
            fields["How Did You Hear About Us?*"].field_id, "GE Aerospace careers site"
        )
        self.assertEqual(repeat["value_set"], "GE Aerospace Careers Website")
        self.bridge.continue_()
        issues = self.bridge.validation_errors()
        self.assertFalse(any("How Did You Hear" in i.message for i in issues), issues)

    def test_plain_textbox_still_fills_and_typeaheads_do_not_leak(self) -> None:
        fields = self._open_typed()
        self.bridge.answer_field(fields["Country / Territory Phone Code*"].field_id, "1")
        plain = self.bridge.answer_field(fields["Phone Number*"].field_id, "(202-555-0100")
        self.assertEqual(plain["value_set"], "(202-555-0100")
        self.bridge.continue_()
        issues = self.bridge.validation_errors()
        # The answered fields are clean; the unanswered how-heard field is the
        # only complaint (positive control that the fixture validates chips).
        self.assertFalse(
            any("Phone Number" in i.message or "Country / Territory" in i.message for i in issues),
            issues,
        )
        self.assertTrue(any("How Did You Hear" in i.message for i in issues), issues)


class WorkdayCountryScrollTests(LiveBase):
    def _country(self, query: str = ''):
        self._open('workday_country_scroll.html' + query)
        fields = self.bridge.list_fields()
        matches = [f for f in fields if f.control == 'combobox' and f.label == 'Country']
        self.assertEqual(len(matches), 1, [(f.label, f.control) for f in fields])
        return matches[0]

    def test_full_scrollable_list_requires_end_and_stable_reobservation(self) -> None:
        field = self._country()
        result = self.bridge.field_options_snapshot(field.field_id)
        self.assertEqual(len(result['options']), 250)
        self.assertTrue(result['complete'], result.get('diag'))
        self.assertTrue(result['diag']['overflow'])
        self.assertTrue(result['diag'].get('end_reached'))
        self.assertTrue(result['diag'].get('stable_after_scroll'))

    def test_virtualized_without_declared_size_stays_incomplete(self) -> None:
        field = self._country('?mode=virtual')
        result = self.bridge.field_options_snapshot(field.field_id)
        self.assertFalse(result['complete'])

    def test_lazy_append_stays_incomplete(self) -> None:
        field = self._country('?mode=lazy')
        result = self.bridge.field_options_snapshot(field.field_id)
        self.assertFalse(result['complete'])

    def test_same_count_recycled_rows_stay_incomplete(self) -> None:
        field = self._country('?mode=recycle')
        result = self.bridge.field_options_snapshot(field.field_id)
        self.assertEqual(len(result['options']), 250)
        self.assertFalse(result['complete'])

    def test_exact_country_is_committed_on_the_active_control(self) -> None:
        field = self._country()
        snapshot = self.bridge.field_options_snapshot(field.field_id)
        self.assertTrue(snapshot['complete'])
        self.assertIn('United States', snapshot['options'])
        self.bridge.answer_field(field.field_id, 'United States')
        current = next(f for f in self.bridge.list_fields() if f.field_id == field.field_id)
        self.assertEqual(current.value, 'United States')

    def test_rejected_country_choice_cannot_count_as_filled(self) -> None:
        field = self._country('?reject=1')
        snapshot = self.bridge.field_options_snapshot(field.field_id)
        self.assertTrue(snapshot['complete'])
        with self.assertRaises(BrowserToolError):
            self.bridge.answer_field(field.field_id, 'United States')
        current = next(f for f in self.bridge.list_fields() if f.field_id == field.field_id)
        self.assertNotEqual(current.value, 'United States')

    def test_containing_but_different_label_is_not_verified(self) -> None:
        field = self._country('?similar=1')
        self.assertTrue(self.bridge.field_options_snapshot(field.field_id)['complete'])
        with self.assertRaises(BrowserToolError):
            self.bridge.answer_field(field.field_id, 'United States')

    def test_stale_neighbour_with_same_label_is_not_chosen(self) -> None:
        field = self._country('?stale-target=1')
        snapshot = self.bridge.field_options_snapshot(field.field_id)
        self.assertTrue(snapshot['complete'])
        self.bridge.answer_field(field.field_id, 'United States')
        current = next(f for f in self.bridge.list_fields() if f.field_id == field.field_id)
        self.assertEqual(current.value, 'United States')


class WorkdaySelectOneTests(LiveBase):
    """Workday/Allstate live failure (2026-10-05, Astra-G2): a select-one
    popup offers the exact option but closes on typed input, and a neighbour
    popup left open shadowed the plain Phone Number textbox. Both fills died
    option_not_found on textboxes the user had already answered."""

    def test_select_one_offered_option_commits_without_typing(self) -> None:
        self._open("workday_select_one.html")
        fields = {f.label: f for f in self.bridge.list_fields()}
        result = self.bridge.answer_field(fields["How Did You Hear About Us?*"].field_id, "LinkedIn")
        self.assertEqual(result["value_set"], "LinkedIn")
        self.bridge.continue_()
        issues = self.bridge.validation_errors()
        self.assertFalse(any("How Did You Hear" in i.message for i in issues), issues)

    def test_leftover_neighbour_popup_never_blocks_plain_textbox(self) -> None:
        self._open("workday_select_one.html")
        fields = {f.label: f for f in self.bridge.list_fields()}
        result = self.bridge.answer_field(fields["Phone Number*"].field_id, "2025550147")
        self.assertEqual(result["value_set"], "2025550147")
        phone = next(f for f in self.bridge.list_fields() if f.label == "Phone Number*")
        self.assertEqual(phone.value, "2025550147")
        self.bridge.continue_()
        issues = self.bridge.validation_errors()
        self.assertFalse(any("Phone Number" in i.message for i in issues), issues)


class LabelContextTests(LiveBase):
    """Custom ATS questions (Ashby/Lever style) carry their text in a
    preceding heading instead of a <label> â€” the collector must surface it
    as the field label / group_label, else the engine sees an empty question."""

    def test_unlabeled_controls_get_question_context(self) -> None:
        self._open("typeahead.html")
        labels = [f.label for f in self.bridge.list_fields()]
        self.assertIn(
            "Are you located in Argentina, Colombia, or the Dominican Republic?",
            labels,
        )
        radios = [f for f in self.bridge.list_fields() if f.control == "radio"]
        eng = [f for f in radios if f.group_label == "Is your English level at least intermediate?"]
        self.assertEqual(len(eng), 2, [f.group_label for f in radios])

    def test_hidden_widget_checkbox_is_visible_contextual_and_fills(self) -> None:
        """Ashby custom checkbox: display:none native input + styled label.
        Must collect as visible with question context, and answering it must
        actuate the widget (else the engine never answers these questions)."""
        self._open("typeahead.html")
        cb = [
            f for f in self.bridge.list_fields()
            if f.control == "checkbox"
            and f.group_label == "Do you have previous experience within a Fintech environment?"
        ]
        self.assertEqual(len(cb), 1, [(f.label, f.group_label, f.visible) for f in self.bridge.list_fields() if f.control == "checkbox"])
        self.assertTrue(cb[0].visible)
        self.bridge.answer_field(cb[0].field_id, "yes")
        self.bridge.continue_()
        issues = self.bridge.validation_errors()
        self.assertFalse(any("Fintech" in i.message for i in issues), issues)


class OverlayDismissTests(LiveBase):
    """G4 session 3 (Palantir/Lever live, 2026-10-12): the overlay dismissal
    must never click a navigation LINK (the old anchor sweep force-clicked a
    cookies/about <a> and the session navigated away). Buttons only.
    """

    def test_dismiss_clicks_button_not_cookie_link(self) -> None:
        self._open("cookie_banner.html")
        result = self.bridge.dismiss_overlays()
        self.assertEqual(result["dismissed"], ["Accept all cookies"])
        # Still on the banner page â€” a link click would have navigated to
        # /cookies.html ("Everything about cookies").
        self.assertTrue(self.bridge.current_url().endswith("cookie_banner.html"))
        self.assertIn("Step 1", " ".join(self.bridge.page_state().headings))


class MultiStepTests(LiveBase):
    def test_reaches_review_and_stops_before_submit(self) -> None:
        self._open("multistep.html")
        by_label = {f.label: f for f in self.bridge.list_fields()}
        self.bridge.answer_field(by_label["First name"].field_id, "Alex")
        first = self.bridge.continue_()
        self.assertEqual(first["clicked"], "Next")
        by_label = {f.label: f for f in self.bridge.list_fields()}
        self.bridge.answer_field(by_label["Years of experience"].field_id, "5")
        second = self.bridge.continue_()
        self.assertEqual(second["clicked"], "Next")
        state = self.bridge.page_state()
        self.assertIn("Submit application", state.submit_buttons)
        final = self.bridge.continue_()
        self.assertTrue(final.get("ready_for_final_review"))
        # The review page is still showing: nothing was submitted.
        self.assertIn("Step 3", " ".join(self.bridge.page_state().headings))

    def test_click_refuses_submit_control(self) -> None:
        self._open("multistep.html")
        self.bridge.continue_()
        self.bridge.continue_()
        with self.assertRaises(BrowserToolError) as ctx:
            self.bridge.click(label="Submit application")
        self.assertEqual(ctx.exception.code, "submit_not_allowed")


class ValidationTests(LiveBase):
    def test_blank_required_reports_structured_errors(self) -> None:
        self._open("validation.html")
        self.bridge.continue_()
        issues = self.bridge.validation_errors()
        self.assertTrue(issues)
        self.assertTrue(any("Email is required" in i.message for i in issues))


class IframeTests(LiveBase):
    def test_iframe_field_discovered_with_frame_context(self) -> None:
        self._open("iframe.html")
        fields = self.bridge.list_fields()
        nick = [f for f in fields if f.label == "Preferred name"]
        self.assertEqual(len(nick), 1)
        self.assertNotEqual(nick[0].frame, "main")
        result = self.bridge.answer_field(nick[0].field_id, "Al")
        self.assertTrue(result["field_id"])


class BlockerTests(LiveBase):
    def test_captcha_detected(self) -> None:
        self._open("blocker_captcha.html")
        state = self.bridge.page_state()
        kinds = [b.kind for b in state.blockers]
        self.assertIn("CAPTCHA_REQUIRED", kinds)

    def test_login_detected(self) -> None:
        self._open("blocker_login.html")
        state = self.bridge.page_state()
        kinds = [b.kind for b in state.blockers]
        self.assertIn("LOGIN_REQUIRED", kinds)


class SessionTests(LiveBase):
    def test_session_info_and_screenshot(self) -> None:
        self._open("basic.html")
        info = self.bridge.session_info()
        self.assertTrue(info.get("session_id"))
        self.assertIsInstance(info.get("storage_state"), dict)
        shot = self.bridge.screenshot(str(Path(self._tmpdir.name) / "shot.png"))
        self.assertTrue(Path(shot["path"]).exists())


class AgentSmokeTests(LiveBase):
    def test_full_preparation_smoke_stops_before_submit(self) -> None:
        answers = {
            "First name": "Alex",
            "Years of experience": "5",
        }
        agent = ApplicationBrowserAgent(self.bridge, FixtureAnswerProvider(answers))
        result = agent.prepare(self.base_url + "/multistep.html")
        self.assertEqual(result.status, STATUS_READY)
        self.assertFalse(result.submitted)
        self.assertTrue(any(f.label == "First name" for f in result.filled))
        self.assertTrue(any(e["event"] == "ready_for_final_review" for e in result.events))

    def test_agent_surfaces_needs_input(self) -> None:
        agent = ApplicationBrowserAgent(self.bridge, FixtureAnswerProvider({}))
        result = agent.prepare(self.base_url + "/validation.html")
        self.assertEqual(result.status, STATUS_NEEDS_INPUT)


class WorkdayPromptOptionsTests(LiveBase):
    def test_keyboard_only_source_commits_when_unfiltered_categories_omit_linkedin(self) -> None:
        self._open('workday_prompt_options.html?mode=keyboard')
        field = next(f for f in self.bridge.list_fields() if 'hear' in f.label.lower())
        result = self.bridge.answer_field(field.field_id, 'LinkedIn')
        self.assertEqual(result['value_set'], 'LinkedIn')
        self.assertIn('LinkedIn', self.bridge.page_text())
        # A later run must preserve the committed pill, not toggle it off.
        self.assertEqual(self.bridge.answer_field(field.field_id, 'LinkedIn')['value_set'], 'LinkedIn')

    def test_keyboard_source_rejects_a_containing_but_different_committed_label(self) -> None:
        self._open('workday_prompt_options.html?mode=keyboard-rejected')
        field = next(f for f in self.bridge.list_fields() if 'hear' in f.label.lower())
        with self.assertRaises(BrowserToolError) as raised:
            self.bridge.answer_field(field.field_id, 'LinkedIn')
        self.assertIn(raised.exception.code, {'commit_failed', 'option_not_found'})

    """Pax8 live (2026-10-17, R-102283): How-Heard is a search typeahead â€”
    a plain input whose promptOption divs mount only for a typed query.
    The options tool must inventory them on explicit request (read-only:
    type query, read, clear, Escape) and refuse empty sets."""

    def _hear(self, query=''):
        self._open('workday_prompt_options.html' + query)
        fields = self.bridge.list_fields()
        found = [f for f in fields
                 if f.control == 'textbox' and 'hear' in (f.label or '').lower()]
        self.assertEqual(len(found), 1, [(f.label, f.control) for f in fields])
        return found[0]

    def test_typeahead_prompt_inventories_on_typed_query(self):
        field = self._hear()
        snap = self.bridge.field_options_snapshot(field.field_id, query='LinkedIn')
        self.assertIn('LinkedIn', snap['options'])
        self.assertTrue(snap['complete'], snap.get('diag'))
        self.assertTrue(snap['diag'].get('promptOptions'))

    def test_empty_prompt_set_stays_incomplete(self):
        field = self._hear('?mode=empty')
        snap = self.bridge.field_options_snapshot(field.field_id, query='LinkedIn')
        self.assertFalse(snap['complete'])
        self.assertEqual(snap['options'], [])

    def test_multi_hit_returns_full_inventory_for_matcher_abstain(self):
        field = self._hear('?mode=multi')
        snap = self.bridge.field_options_snapshot(field.field_id, query='LinkedIn')
        self.assertIn('LinkedIn', snap['options'])
        self.assertIn('LinkedIn Talent Solutions', snap['options'])
        self.assertTrue(snap['complete'])


if __name__ == "__main__":
    unittest.main()


class WorkdayHistoryObservationTests(LiveBase):
    """Step 8 defects 1-2 on real DOM: loading is observed, and a read-only Review is not editable history."""

    def test_visible_progressbar_marks_history_section_loading(self) -> None:
        self._open("workday_history_loading.html")
        section = self.bridge.workday_history_snapshot()["sections"]["employment"]
        self.assertTrue(section["loading"])
        self.assertEqual(section["cards"], [])

    def test_read_only_review_summary_is_classified_as_review(self) -> None:
        from src.agents.ats_flow import classify_application_section

        self._open("workday_review_summary.html")
        state = self.bridge.page_state()
        fields = self.bridge.list_fields()
        self.assertFalse(self.bridge.workday_history_snapshot()["sections"]["employment"]["loading"])
        self.assertEqual(
            classify_application_section(state.active_headings or [], buttons=state.buttons, fields=fields),
            "review",
        )
        result = self.bridge.continue_()
        self.assertTrue(result.get('ready_for_final_review'))
        self.assertIsNone(result.get('clicked'))
        self.assertIn('Submit Application', self.bridge.page_state().buttons)


class WorkdayCalendarReadbackTests(LiveBase):
    def test_calendar_is_owned_committed_by_keyboard_and_read_from_review(self):
        self._open('workday_calendar_review.html')
        question={'question_id':'start','question':'When is the earliest date you would be able to start with us?'}
        self.assertEqual(self.bridge.review_values([question])['values'][0]['value'],'01/01/2026')
        self.assertTrue(self.bridge.edit_review_question(question)['clicked'])
        fields=[f for f in self.bridge.list_fields() if f.date_component]
        self.assertEqual([f.date_component for f in fields],['month','day','year'])
        self.assertTrue(all(f.date_order=='MDY' and f.group_label==question['question'] for f in fields))
        for field in fields:
            self.bridge.answer_field(field.field_id,{'month':'11','day':'01','year':'2026'}[field.date_component])
        self.bridge.continue_()
        self.assertEqual(self.bridge.review_values([question])['values'][0]['value'],'11/01/2026')
        self.assertTrue(self.bridge.continue_()['ready_for_final_review'])
        self.assertNotIn('Application Questions',self.bridge.page_state().active_headings)

    def test_repeated_question_labels_are_not_owned_readback(self):
        self._open('workday_calendar_review.html')
        values=self.bridge.review_values([{'question_id':'wrong','question':'Another date'}])['values']
        self.assertFalse(values[0]['found'])


class WorkdayApplicationFilterWalkTests(LiveBase):
    def test_inactive_list_is_actually_read_before_absence_clearance(self):
        from src.workflow.workday_duplicate import assess_applications
        target='https://acme.wd5.myworkdayjobs.com/Careers/job/Remote/Role_JR9999'
        for suffix,action in [('', 'new_application'),('?mode=target','submitted')]:
            self._open('workday_application_tabs.html'+suffix)
            snapshot=self.bridge.workday_applications_snapshot(target,expected_email='operator@example.test')
            self.assertTrue(snapshot['complete'],snapshot)
            self.assertEqual(len(snapshot['rows']),2)
            self.assertEqual(assess_applications(target,snapshot).action,action)


class WorkdayWrappedAuthTests(LiveBase):
    def test_styled_auth_wrapper_is_owned_by_the_unique_native_submit(self):
        self._open('workday_auth_wrapped_submit.html')
        fields=self.bridge.list_fields()
        native=next(f for f in fields if f.input_type=='submit')
        self.assertTrue(native.active_dialog)
        self.assertEqual(native.label,'Sign In')
        self.bridge.click(field_id=native.field_id)
        self.assertIn('Authenticated fixture',self.bridge.page_text())


class WorkdaySiblingAuthActionTests(LiveBase):
    def test_visible_sibling_auth_action_is_selected_before_any_native_click(self):
        self._open('workday_auth_sibling_submit.html')
        native=next(f for f in self.bridge.list_fields() if f.input_type=='submit')
        self.bridge.click(field_id=native.field_id)
        self.assertIn('Authenticated fixture',self.bridge.page_text())

    def test_visible_auth_action_does_not_bypass_a_verification_challenge(self):
        self._open('workday_auth_sibling_submit.html?challenge')
        native=next(f for f in self.bridge.list_fields() if f.input_type=='submit')
        self.bridge.click(field_id=native.field_id)
        self.assertIn('Human verification required',self.bridge.page_text())
        self.assertNotIn('Candidate Home',self.bridge.page_text())


class WorkdayNeighborPopupTests(LiveBase):
    def test_state_probe_waits_for_its_own_catalog_instead_of_phone_codes(self):
        self._open('workday_popup_neighbor.html')
        field=next(f for f in self.bridge.list_fields() if f.control=='combobox')
        result=self.bridge.field_options_snapshot(field.field_id)
        self.assertEqual(result['options'],['Arizona'])
        self.assertTrue(result['complete'])

    def test_unrelated_existing_popup_cannot_prove_an_uncontrolled_catalog(self):
        self._open('workday_popup_neighbor.html?uncontrolled')
        field=next(f for f in self.bridge.list_fields() if f.control=='combobox')
        result=self.bridge.field_options_snapshot(field.field_id)
        self.assertEqual(result['options'],[])
        self.assertFalse(result['complete'])


class WorkdaySourceCatalogTests(LiveBase):
    def test_source_inventory_and_selection_walk_the_same_owned_virtual_catalog(self):
        self._open('workday_source_virtual.html')
        field=next(f for f in self.bridge.list_fields() if f.control=='textbox')
        catalog=self.bridge.field_options_snapshot(field.field_id,query='LinkedIn')
        self.assertTrue(catalog['complete'],catalog)
        self.assertEqual(len(catalog['options']),13)
        self.assertIn('LinkedIn',catalog['options'])
        self.bridge.answer_field(field.field_id,'LinkedIn')
        current=next(f for f in self.bridge.list_fields() if f.field_id==field.field_id)
        self.assertEqual(current.value,'LinkedIn')


class WorkdaySignupAuthActionTests(LiveBase):
    def test_signup_uses_the_same_owned_public_action_without_application_submit(self):
        self._open('workday_auth_sibling_submit.html?signup')
        native=next(f for f in self.bridge.list_fields() if f.input_type=='submit')
        self.assertEqual(native.label,'Create Account')
        self.bridge.click(field_id=native.field_id)
        self.assertIn('Authenticated fixture',self.bridge.page_text())


class WorkdayCommitBoundaryTests(LiveBase):
    def test_owned_source_catalog_does_not_require_popup_ids_or_aria_option_roles(self):
        self._open('workday_source_virtual.html?idless&norole')
        field=next(f for f in self.bridge.list_fields() if f.control=='textbox')
        self.bridge.answer_field(field.field_id,'LinkedIn')
        self.assertIn('LinkedIn',self.bridge.page_text())
        self.assertEqual(next(f for f in self.bridge.list_fields() if f.field_id==field.field_id).value,'LinkedIn')

    def test_calendar_group_blur_commits_before_save_reads_its_model(self):
        self._open('workday_calendar_group_commit.html')
        month=next(f for f in self.bridge.list_fields() if f.date_component=='month')
        self.bridge.answer_field(month.field_id,'11')
        self.bridge.continue_()
        question={'question_id':'start','question':'When is the earliest date you would be able to start with us?'}
        value=self.bridge.review_values([question])['values'][0]
        self.assertTrue(value['found'])
        self.assertEqual(value['value'],'11/01/2026')


class WorkdayPortalledSourceTests(LiveBase):
    def test_existing_named_portalled_source_menu_belongs_to_its_trigger(self):
        self._open('workday_source_virtual.html?idless&norole&portal')
        field=next(f for f in self.bridge.list_fields() if f.control=='textbox')
        self.bridge.answer_field(field.field_id,'LinkedIn')
        self.assertEqual(next(f for f in self.bridge.list_fields() if f.field_id==field.field_id).value,'LinkedIn')


class WorkdayStickySourceTests(LiveBase):
    def test_probe_ownership_survives_a_portalled_menu_that_stays_open(self):
        self._open('workday_source_virtual.html?idless&norole&portal&sticky&neighbor')
        field=next(f for f in self.bridge.list_fields() if f.control=='textbox')
        catalog=self.bridge.field_options_snapshot(field.field_id,query='LinkedIn')
        self.assertTrue(catalog['complete'],catalog)
        self.bridge.answer_field(field.field_id,'LinkedIn')
        self.assertEqual(next(f for f in self.bridge.list_fields() if f.field_id==field.field_id).value,'LinkedIn')


class WorkdayExpandedSourceTests(LiveBase):
    def test_focused_expanded_source_menu_is_not_confused_with_selected_phone_list(self):
        self._open('workday_source_virtual.html?idless&norole&portal&sticky&neighbor&querycloses')
        field=next(f for f in self.bridge.list_fields() if f.control=='textbox')
        self.bridge.field_options_snapshot(field.field_id)
        self.bridge.answer_field(field.field_id,'LinkedIn')
        self.assertEqual(next(f for f in self.bridge.list_fields() if f.field_id==field.field_id).value,'LinkedIn')


class WorkdayDraftEntryTests(LiveBase):
    def test_exact_owned_not_submitted_row_can_resolve_its_continue_route(self):
        self._open('workday_draft_entry.html')
        result=self.bridge.workday_draft_entry('https://acme.wd5.myworkdayjobs.com/Careers/job/Remote/Role_R-102283',expected_email='operator@example.test')
        self.assertTrue(result['entry_verified'],result)
        self.assertTrue(result['draft_entry_url'].endswith('/Role_R-102283/apply'))
        self.assertNotIn('DELETE TRAP',self.bridge.page_text())

    def test_submitted_or_wrong_owner_never_opens_the_row_action_menu(self):
        for mode in ['submitted','wrongowner']:
            self._open('workday_draft_entry.html?'+mode)
            result=self.bridge.workday_draft_entry('https://acme.wd5.myworkdayjobs.com/Careers/job/Remote/Role_R-102283',expected_email='operator@example.test')
            self.assertFalse(result.get('entry_verified'),result)
            self.assertNotIn('My Information',self.bridge.page_text())
            self.assertNotIn('Continue Application',self.bridge.page_text())


class WorkdayDraftViewEntryTests(LiveBase):
    def test_owned_draft_view_action_can_resolve_its_exact_route(self):
        self._open('workday_draft_entry.html?view')
        result=self.bridge.workday_draft_entry('https://acme.wd5.myworkdayjobs.com/Careers/job/Remote/Role_R-102283',expected_email='operator@example.test')
        self.assertTrue(result['entry_verified'],result)


class WorkdayDraftPopupEntryTests(LiveBase):
    def test_owned_draft_view_can_open_its_exact_route_in_a_new_tab(self):
        self._open('workday_draft_entry.html?view&popup')
        result=self.bridge.workday_draft_entry('https://acme.wd5.myworkdayjobs.com/Careers/job/Remote/Role_R-102283',expected_email='operator@example.test')
        self.assertTrue(result['entry_verified'],result)


class WorkdaySourceLabelTests(LiveBase):
    def test_public_option_label_can_differ_from_decorative_inner_text(self):
        self._open('workday_source_virtual.html?idless&norole&decorated')
        field=next(f for f in self.bridge.list_fields() if f.control=='textbox')
        self.bridge.answer_field(field.field_id,'LinkedIn')
        self.assertEqual(next(f for f in self.bridge.list_fields() if f.field_id==field.field_id).value,'LinkedIn')


class WorkdayDraftForeignActionTests(LiveBase):
    def test_an_existing_unrelated_continue_does_not_own_the_draft_menu(self):
        self._open('workday_draft_entry.html?foreign')
        result=self.bridge.workday_draft_entry('https://acme.wd5.myworkdayjobs.com/Careers/job/Remote/Role_R-102283',expected_email='operator@example.test')
        self.assertFalse(result['entry_verified'],result)
        self.assertNotIn('FOREIGN CLICK TRAP',self.bridge.page_text())


class WorkdayKeyboardSourceSearchTests(LiveBase):
    def test_source_query_uses_keyboard_events_to_observe_filtered_choices(self):
        self._open('workday_source_keyboard_search.html')
        field=next(f for f in self.bridge.list_fields() if f.control=='textbox')
        result=self.bridge.field_options_snapshot(field.field_id,query='link')
        self.assertEqual(result['options'],['LinkedIn'],result)
        self.assertTrue(result['complete'],result)


class WorkdayKeyboardSourceCommitTests(LiveBase):
    def test_source_commit_searches_for_the_exact_approved_leaf_with_keyboard_events(self):
        self._open('workday_source_keyboard_search.html')
        field=next(f for f in self.bridge.list_fields() if f.control=='textbox')
        self.bridge.answer_field(field.field_id,'LinkedIn')
        self.assertEqual(next(f for f in self.bridge.list_fields() if f.field_id==field.field_id).value,'LinkedIn')


class WorkdayDelayedSourceSearchTests(LiveBase):
    def test_filtered_source_response_settles_after_the_initial_stale_catalog(self):
        self._open('workday_source_keyboard_search.html?delay')
        field=next(f for f in self.bridge.list_fields() if f.control=='textbox')
        result=self.bridge.field_options_snapshot(field.field_id,query='link')
        self.assertEqual(result['options'],['LinkedIn'],result)
        self.assertTrue(result['complete'],result)


class WorkdaySourceLeafActionTests(LiveBase):
    def test_source_label_can_be_noninteractive_inside_its_public_leaf_action(self):
        self._open('workday_source_virtual.html?idless&norole&pointerleaf')
        field=next(f for f in self.bridge.list_fields() if f.control=='textbox')
        self.bridge.answer_field(field.field_id,'LinkedIn')
        self.assertEqual(next(f for f in self.bridge.list_fields() if f.field_id==field.field_id).value,'LinkedIn')


class WorkdaySourceHierarchyTests(LiveBase):
    def test_workday_owner_scope_refuses_browser_fill_on_foreign_page(self):
        self._open('basic.html')
        field = next(field for field in self.bridge.list_fields() if field.control == 'textbox')
        target = 'https://synthetic.wd1.myworkdayjobs.com/en-US/Test/job/Test_JR123/apply'
        with self.assertRaises(BrowserToolError) as raised:
            self.bridge.answer_field(field.field_id, 'Synthetic Value', workday_target_url=target)
        self.assertEqual(raised.exception.code, 'workday_owner_scope')
        current = next(current for current in self.bridge.list_fields() if current.field_id == field.field_id)
        self.assertEqual(current.value, field.value)

    def test_scoped_source_policy_uses_last_category_when_exact_option_is_absent(self):
        self._open('workday_source_hierarchy.html?fallback')
        field = next(field for field in self.bridge.list_fields() if field.control == 'textbox')
        selected = self.bridge.workday_source_select(field.field_id, 'LinkedIn')
        self.assertEqual(selected, {'value': 'Partner Portal', 'strategy': 'fallback'})
        fresh = next(current for current in self.bridge.list_fields() if current.field_id == field.field_id)
        self.assertTrue(fresh.prompt_committed)
        self.assertEqual(fresh.value, 'Partner Portal')
        self.assertEqual(self.bridge.workday_source_select(field.field_id, 'LinkedIn'),
                         {'value': 'Partner Portal', 'strategy': 'preserved'})

    def test_scoped_source_policy_prefers_the_exact_keyboard_search_option(self):
        self._open('workday_source_keyboard_search.html?query-only')
        field = next(field for field in self.bridge.list_fields() if field.control == 'textbox')
        self.assertEqual(self.bridge.workday_source_select(field.field_id, 'LinkedIn'),
                         {'value': 'LinkedIn', 'strategy': 'preferred'})

    def test_source_category_is_navigation_then_exact_leaf_commits(self):
        self._open('workday_source_hierarchy.html')
        field=next(f for f in self.bridge.list_fields() if f.control=='textbox')
        branch=self.bridge.answer_field(field.field_id,'Social')
        self.assertTrue(branch.get('source_navigation'),branch)
        self.assertTrue(branch.get('complete'),branch)
        self.assertIn('LinkedIn (External Share)',branch['options'])
        self.assertFalse(next(f for f in self.bridge.list_fields() if f.field_id==field.field_id).value)
        self.bridge.answer_field(field.field_id,'LinkedIn (External Share)')
        self.assertEqual(next(f for f in self.bridge.list_fields() if f.field_id==field.field_id).value,'LinkedIn (External Share)')


class WorkdaySourceBacktrackTests(LiveBase):
    def test_source_can_return_to_root_for_a_different_observed_category(self):
        self._open('workday_source_hierarchy.html?alternate')
        field=next(f for f in self.bridge.list_fields() if f.control=='textbox')
        first=self.bridge.answer_field(field.field_id,'Social')
        self.assertEqual(first['options'],['Facebook (Share)','Twitter'])
        second=self.bridge.answer_field(field.field_id,'Job Board',source_reset=True)
        self.assertIn('LinkedIn (External Share)',second['options'])
        self.bridge.answer_field(field.field_id,'LinkedIn (External Share)')
        self.assertEqual(next(f for f in self.bridge.list_fields() if f.field_id==field.field_id).value,'LinkedIn (External Share)')


class WorkdaySourceNavigationOwnershipTests(LiveBase):
    def test_an_unrelated_preexisting_list_cannot_become_a_source_submenu(self):
        self._open('workday_source_hierarchy.html?foreign')
        field=next(f for f in self.bridge.list_fields() if f.control=='textbox')
        with self.assertRaises(BrowserToolError) as raised:
            self.bridge.answer_field(field.field_id,'Social')
        self.assertEqual(raised.exception.code,'commit_failed')

    def test_source_reset_cannot_target_a_plain_identity_textbox(self):
        self._open('basic.html')
        field=next(f for f in self.bridge.list_fields() if f.control=='textbox')
        with self.assertRaises(BrowserToolError) as raised:
            self.bridge.answer_field(field.field_id,'anything',source_reset=True)
        self.assertEqual(raised.exception.code,'invalid_value')


class WorkdaySchoolAliasTests(LiveBase):
    def test_school_alias_is_owned_by_the_education_card(self):
        self._open('workday_school_alias.html')
        result=self.bridge.workday_history_snapshot()
        card=result['sections']['education']['cards'][0]
        self.assertTrue(card['has']['institution'])
        self.assertEqual(card['values']['institution'],'University of Connecticut')


class WorkdaySourceHydrationTests(LiveBase):
    def test_delayed_popup_still_returns_owned_submenu(self):
        self._open('workday_source_hierarchy.html?delayopen')
        field=next(f for f in self.bridge.list_fields() if f.control=='textbox')
        branch=self.bridge.answer_field(field.field_id,'Social')
        self.assertTrue(branch.get('source_navigation'),branch)
        self.assertEqual(branch['options'],['LinkedIn (External Share)','Indeed'])
    def test_delayed_branch_is_navigation_without_repeating_the_action(self):
        self._open('workday_source_hierarchy.html?delaybranch')
        field=next(f for f in self.bridge.list_fields() if f.control=='textbox')
        branch=self.bridge.answer_field(field.field_id,'Social')
        self.assertTrue(branch.get('source_navigation'),branch)
        self.assertEqual(branch['options'],['LinkedIn (External Share)','Indeed'])


class WorkdaySchoolPromptTests(LiveBase):
    def test_school_prompt_does_not_dispatch_through_an_unrelated_obstruction(self):
        self._open('workday_school_prompt.html?covered=1')
        with self.assertRaises(BrowserToolError) as raised:
            self.bridge.workday_history_act({'op':'choose','key':'education-6','field':'institution','value':'University of Connecticut'})
        self.assertEqual(raised.exception.code,'control_obscured')
        self.assertNotIn('School committed',self.bridge.page_text())

    def test_selected_subject_is_read_from_its_pill_not_an_empty_search_box(self):
        self._open('workday_school_field_prompt.html')
        card=self.bridge.workday_history_snapshot()['sections']['education']['cards'][0]
        self.assertEqual(card['values']['field'],'Business Data Analytics')
        self.assertTrue(card['committed']['institution'])
        self.assertTrue(card['committed']['field'])

    def test_uncommitted_school_hint_is_reconciled_on_the_same_card(self):
        from src.workflow.workday_history import WorkdayHistoryFiller
        from test_workday_history import approved
        self._open('workday_school_field_prompt.html?uncommitted=1')
        outcome=WorkdayHistoryFiller(self.bridge,education=[approved(record_id='school',institution='University of Connecticut',degree="Master's Degree",field='Business Data Analytics')]).run()
        self.assertEqual(outcome.status,'complete',outcome.needs)
        self.assertGreaterEqual(outcome.actions,1)
        cards=self.bridge.workday_history_snapshot()['sections']['education']['cards']
        self.assertEqual(len(cards),1)
        self.assertTrue(cards[0]['committed']['institution'])

    def test_school_search_commits_an_owned_pill_through_keyboard_prompt(self):
        self._open('workday_school_prompt.html')
        owned=[f for f in self.bridge.list_fields() if f.history_key=='education-6']
        self.assertTrue(any(f.history_field=='institution' for f in owned))
        result=self.bridge.workday_history_act({'op':'choose','key':'education-6','field':'institution','value':'University of Connecticut'})
        self.assertTrue(result['committed'],result)
        card=self.bridge.workday_history_snapshot()['sections']['education']['cards'][0]
        self.assertEqual(card['values']['institution'],'University of Connecticut')


class WorkdaySourceSubmenuInventoryTests(LiveBase):
    def test_category_submenu_requires_its_full_virtual_inventory(self):
        self._open('workday_source_hierarchy.html?virtualbranch')
        field=next(f for f in self.bridge.list_fields() if f.control=='textbox')
        branch=self.bridge.answer_field(field.field_id,'Social')
        self.assertTrue(branch.get('source_navigation'),branch)
        self.assertTrue(branch['complete'])
        self.assertEqual(len(branch['options']),15)
        self.assertIn('LinkedIn (External Share)',branch['options'])


class WorkdayNativeEnterPromptTests(LiveBase):
    def test_source_observation_distinguishes_search_hint_from_committed_pill(self):
        self._open('workday_enter_prompt.html?source')
        source=next(f for f in self.bridge.list_fields() if f.control=='textbox')
        self.assertFalse(source.prompt_committed)
        self.bridge.answer_field(source.field_id,'Linkedin Jobs')
        current=next(f for f in self.bridge.list_fields() if f.field_id==source.field_id)
        self.assertTrue(current.prompt_committed)
        self.assertEqual(current.value,'Linkedin Jobs')

    def test_result_list_keeps_keyboard_focus_for_the_selection_enter(self):
        self._open('workday_enter_prompt.html?listfocus')
        result=self.bridge.workday_history_act({'op':'choose','key':'education-6','field':'institution','value':'University of Connecticut'})
        self.assertTrue(result['committed'],result)
        self.assertTrue(self.bridge.workday_history_snapshot()['sections']['education']['cards'][0]['committed']['institution'])

    def test_school_search_and_commit_use_two_native_enters(self):
        self._open('workday_enter_prompt.html')
        result=self.bridge.workday_history_act({'op':'choose','key':'education-6','field':'institution','value':'University of Connecticut'})
        self.assertTrue(result['committed'],result)
        self.assertTrue(self.bridge.workday_history_snapshot()['sections']['education']['cards'][0]['committed']['institution'])
    def test_source_leaf_commits_through_native_search_enter(self):
        self._open('workday_enter_prompt.html?source')
        field=next(f for f in self.bridge.list_fields() if f.control=='textbox')
        self.bridge.answer_field(field.field_id,'Linkedin Jobs')
        self.assertEqual(next(f for f in self.bridge.list_fields() if f.field_id==field.field_id).value,'Linkedin Jobs')


class WorkdayEnterPortalOwnershipTests(LiveBase):
    def test_empty_school_prompt_owns_results_opened_by_first_enter(self):
        self._open('workday_enter_prompt.html?portal&empty')
        result=self.bridge.workday_history_act({'op':'choose','key':'education-6','field':'institution','value':'University of Connecticut'})
        self.assertTrue(result['committed'],result)


class WorkdayBranchKeyboardTests(LiveBase):
    def test_category_is_navigated_without_searching_its_name(self):
        self._open('workday_source_hierarchy.html?branchsearch')
        field=next(f for f in self.bridge.list_fields() if f.control=='textbox')
        result=self.bridge.answer_field(field.field_id,'Job Board')
        self.assertTrue(result.get('source_navigation'),result)
        self.assertIn('LinkedIn (External Share)',result['options'])


class WorkdayReplacedEnterPopupTests(LiveBase):
    def test_search_keeps_ownership_when_portal_replaces_results(self):
        self._open('workday_enter_prompt.html?portal&replace')
        result=self.bridge.workday_history_act({'op':'choose','key':'education-6','field':'institution','value':'University of Connecticut'})
        self.assertTrue(result['committed'],result)


class WorkdayVisibleMovingPromptTests(LiveBase):
    def test_visible_result_can_commit_without_a_scroll_stability_wait(self):
        self._open('workday_school_prompt.html?moving')
        result=self.bridge.workday_history_act({'op':'choose','key':'education-6','field':'institution','value':'University of Connecticut'})
        self.assertTrue(result['committed'],result)


class WorkdayVirtualSourceReadinessTests(LiveBase):
    def test_permanently_covered_virtual_result_is_never_clicked(self):
        self._open('workday_source_virtual.html?idless&norole&delayedhit&permanent')
        field=next(f for f in self.bridge.list_fields() if f.control=='textbox')
        with self.assertRaises(BrowserToolError) as raised:
            self.bridge.answer_field(field.field_id,'LinkedIn')
        self.assertEqual(raised.exception.code,'control_obscured')
        self.assertNotIn('COVERED CLICK TRAP',self.bridge.page_text())
        self.assertFalse(next(f for f in self.bridge.list_fields() if f.field_id==field.field_id).prompt_committed)

    def test_virtual_result_waits_for_its_hit_point_without_clicking_through_cover(self):
        self._open('workday_source_virtual.html?idless&norole&delayedhit')
        field=next(f for f in self.bridge.list_fields() if f.control=='textbox')
        self.bridge.answer_field(field.field_id,'LinkedIn')
        self.assertEqual(next(f for f in self.bridge.list_fields() if f.field_id==field.field_id).value,'LinkedIn')
        self.assertNotIn('COVERED CLICK TRAP',self.bridge.page_text())


class WorkdayRetainedDraftSessionTests(LiveBase):
    def test_exact_owned_draft_continue_keeps_the_destination_page_instead_of_reopening_its_url(self):
        self._open('workday_draft_entry.html?retained')
        result=self.bridge.workday_draft_entry('https://acme.wd5.myworkdayjobs.com/Careers/job/Remote/Role_R-102283/apply',
            expected_email='operator@example.test',activate=True)
        self.assertTrue(result['entry_verified'],result)
        self.assertTrue(result['active_draft_resumed'],result)
        self.assertIn('EXACT DRAFT SESSION RETAINED',self.bridge.page_text())
        self.assertTrue(self.bridge.page_state().url.endswith('/Role_R-102283/apply'))

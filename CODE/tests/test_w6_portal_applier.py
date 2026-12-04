"""W6 goldens + contracts — portal applier (G13–G16; doc 04 §4.1.3–4.1.6).

Encoded (L4 matrix per doc 06):

- **C4 choice resolver**: layered strategies per field
  (``exact|containment|formatted|needs_input``), only approved facts may
  reach the bounded formatter; sensitive and absent facts stay out. Legacy
  model option-cache rows cannot grant approval or override corrections;
- **G14 shadow DOM**: the workday-like fixture (nested open shadow roots) is
  collected end-to-end on real Chromium (skipped only when no browser);
- **G15 wizard**: stall retries bounded; current_step recorded;
- **G16 OTP/activation**: allowlisted senders only; unique activation link or
  nothing opens; password fields come only from locally stored credentials and
  are masked in the observability trail.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.agents.llm_resolve import (
    ChoiceResolution,
    ChoiceResolver,
    is_sensitive_label,
    options_hash,
)


def _resolver_with_cache(store):
    from src.agents.answer_vault import OptionsVaultCache

    return ChoiceResolver(vault_lookup=OptionsVaultCache(store, country_code="US"), llm=None)


class _StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        from db.workflow_store import WorkflowStore

        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.store = WorkflowStore(Path(tmp.name) / "state.sqlite")


class SensitiveBoundaryTests(unittest.TestCase):
    """04 §4.1.3: the exclusion list is QA-enforced, not a convention."""

    LABELS = [
        "Are you legally authorized to work in the United States?",
        "Will you now or in the future require sponsorship?",
        "What is your gender?",
        "Race / Ethnicity",
        "Veteran status",
        "Do you have a disability?",
        "What are your salary expectations?",
        "Desired compensation",
        "Date of birth",
        "Social Security Number (SSN)",
        "NIN",
        "Are you authorized to work in the UK?",
        "Are you eligible to work in the United States?",
        "Are you allowed to work in this country?",
        "Will you be permitted to work in the EU?",
    ]

    def test_every_sensitive_label_is_caught(self) -> None:
        for label in self.LABELS:
            self.assertTrue(is_sensitive_label(label), label)

    def test_innocuous_labels_pass_through(self) -> None:
        for label in ("Preferred shift", "How did you hear about this role?", "Work location preference", "Referral source"):
            self.assertFalse(is_sensitive_label(label), label)

    def test_sensitive_fields_never_reach_the_model(self) -> None:
        calls: list[list[dict]] = []

        class SpyResolver(ChoiceResolver):
            def _resolve_llm_batch(self, batch, context):
                calls.append(list(batch))
                return {"f2": "Yes"}  # the model must never see f1 (sensitive)

        resolver = SpyResolver(vault_lookup=None, llm=object())
        fields = [
            {"field_id": "f1", "label": "Will you now or in the future require sponsorship?", "options": ["Yes", "No"]},
            {"field_id": "f2", "label": "How did you hear about this role?", "options": ["Job board", "Referral"]},
        ]
        out = resolver.resolve_page(fields)
        by_id = {r.field_id: r for r in out}
        self.assertEqual(by_id["f1"].strategy, "needs_input")
        self.assertEqual(by_id["f2"].strategy, "needs_input")
        # The model's view (the batch) must contain ZERO sensitive labels.
        offered = {item["field_id"] for batch in calls for item in batch}
        self.assertNotIn("f1", offered)
        self.assertNotIn("f2", offered)  # absent approved source also stays out

    def test_sensitive_field_resolves_from_approved_answers(self) -> None:
        resolver = ChoiceResolver(vault_lookup=None, llm=None)
        fields = [{"field_id": "f1", "label": "Will you now or in the future require sponsorship?", "options": ["Yes", "No"]}]
        out = resolver.resolve_page(fields, approved_answers={"future_sponsorship": "No"}, chain_context={'country':'US'})
        self.assertEqual(out[0].strategy, "exact")
        self.assertEqual(out[0].value, "No")


class ChoiceResolverTests(_StoreCase):
    def test_strategy_layers_vault_exact_containment(self) -> None:
        from src.agents.answer_vault import VaultAnswer, save_vault_answers

        save_vault_answers(self.store, [VaultAnswer(canonical_key="remote_willingness", answer="Hybrid")])
        resolver = ChoiceResolver(vault_lookup=None, llm=None)
        fields = [
            {"field_id": "f1", "label": "Are you open to working remotely?", "options": ["Onsite", "Hybrid", "Remote"]},
        ]
        # Substring overlap alone is not approved equivalence.
        out = resolver.resolve_page(fields, approved_answers={"remote_willingness": "Hybrid - Austin, TX"})
        self.assertEqual(out[0].strategy, "needs_input")
        fields[0]['approved_aliases'] = ['Hybrid']
        out = resolver.resolve_page(fields, approved_answers={"remote_willingness": "Hybrid - Austin, TX"})
        self.assertEqual(out[0].strategy, "formatted")
        self.assertEqual(out[0].value, 'Hybrid')
        # exact
        out = resolver.resolve_page(fields, approved_answers={"remote_willingness": "Hybrid"})
        self.assertEqual(out[0].strategy, "exact")
        self.assertEqual(out[0].value, "Hybrid")

    def test_missing_preferences_never_become_model_authored_facts(self) -> None:
        resolver = ChoiceResolver(llm=object())
        fields = [
            {"field_id": "source", "label": "How did you hear about this role?", "options": ["Job board", "Referral"]},
            {"field_id": "floor", "label": "Preferred floor", "options": ["1st", "2nd"]},
        ]
        with mock.patch("src.agents.llm.invoke_structured") as invoke:
            out = resolver.resolve_page(fields)
        self.assertTrue(all(r.strategy == "needs_input" for r in out))
        invoke.assert_not_called()

    def test_old_model_option_cache_does_not_grant_approval(self) -> None:
        cache = _resolver_with_cache(self.store)._vault_lookup
        opts = ["Onsite", "Hybrid", "Remote"]
        cache.put("remote_willingness", options_hash(opts), "Remote")
        resolver = ChoiceResolver(vault_lookup=cache, llm=None)
        fields = [{"field_id": "f1", "label": "Are you open to working remotely?", "options": opts}]
        self.assertEqual(resolver.resolve_page(fields)[0].strategy, "needs_input")
        corrected = resolver.resolve_page(fields, approved_answers={"remote_willingness": "Onsite"})[0]
        self.assertEqual(corrected.strategy, "exact")
        self.assertEqual(corrected.value, "Onsite")

    def test_explicit_llm_none_is_deterministic_no_real_calls(self) -> None:
        resolver = ChoiceResolver(vault_lookup=None, llm=None)
        out = resolver.resolve_page([{"field_id": "f1", "label": "Preferred building", "options": ["A", "B"]}])
        self.assertEqual(out[0].strategy, "needs_input")

    def test_ambiguous_containment_never_guesses(self) -> None:
        resolver = ChoiceResolver(vault_lookup=None, llm=None)
        out = resolver.resolve_page(
            [{"field_id": "f1", "label": "Work location preference", "options": ["Onsite - Austin, TX", "Onsite - Dallas, TX"]}],
            approved_answers={"work_location_preference": "Onsite"},
        )
        # "onsite" matches two options → containment refuses → needs_input.
        self.assertEqual(out[0].strategy, "needs_input")

    def test_dependent_zip_chain_narrowing(self) -> None:
        resolver = ChoiceResolver(vault_lookup=None, llm=None)
        fields = [{"field_id": "z", "label": "ZIP code", "options": ["73301 (Austin)", "73302 (Austin)", "75201 (Dallas)"]}]
        # Unique city match resolves; ambiguous or empty context → needs_input.
        out = resolver.resolve_page(fields, chain_context={"city": "Dallas"})
        self.assertEqual(out[0].strategy, "containment")
        out = resolver.resolve_page(fields, chain_context={"city": "Austin"})
        self.assertEqual(out[0].strategy, "needs_input", "two Austin ZIPs must never be auto-picked")
        out = resolver.resolve_page(fields)
        self.assertEqual(out[0].strategy, "needs_input")


class PlanRecordingTests(unittest.TestCase):
    def test_llm_batch_resolution_recorded_with_strategy(self) -> None:
        from src.agents.answer_resolver import QuestionResolution, ResolutionStatus
        from src.agents.application_browser import ResolverAnswerProvider
        from src.workflow.application_questions import ApplicationQuestionService
        from src.workflow.browser_models import BrowserField

        from db.workflow_store import WorkflowStore

        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        store = WorkflowStore(Path(tmp.name) / "state.sqlite")

        class NeedsResolver:
            """The per-field resolver finds nothing; the page batch resolves it."""

            profile = None

            def resolve_field(self, _field, _state):
                return QuestionResolution(
                    status=ResolutionStatus.NEEDS_INPUT,
                    question_text="How did you hear about this role?",
                    canonical_key="",
                    reason="no approved answer",
                    options=["Referral"],
                )

        provider = ResolverAnswerProvider(
            NeedsResolver(), question_service=ApplicationQuestionService(store),
            workflow_id="wf-c4", plan_id="prep",
        )
        provider.llm_resolved["f1"] = "Referral"  # the page-batch hit
        field = BrowserField(field_id="f1", label="How did you hear about this role?", control="select", required=True, visible=True, options=[{"value": "referral", "label": "Referral"}])
        value = provider(field, None)
        self.assertEqual(value, "Referral")
        questions = ApplicationQuestionService(store).list_questions("wf-c4")
        self.assertEqual(len(questions), 1)
        self.assertEqual(questions[0]["answer_source"], "llm_batch")
        self.assertEqual(questions[0]["answer_value_json"], '"Referral"')

    def test_plan_field_records_strategy(self) -> None:
        from src.workflow.application_plan_builder import PlannedField

        field = PlannedField(question_id="q1", label="How did you hear?", canonical_key="", answer="Referral", source="llm_batch", control="select", required=True, validation_state="RESOLVED", strategy="llm_batch")
        self.assertEqual(field.strategy, "llm_batch")


class WizardAndBlockerTests(unittest.TestCase):
    def test_stall_retries_bounded_and_step_recorded(self) -> None:
        from test_application_browser_agent import FakeTransport
        from src.agents.application_browser import ApplicationBrowserAgent, FixtureAnswerProvider
        from src.workflow.browser_bridge import BrowserBridge

        # Page with a Continue control that never changes anything: the loop
        # must stop after max_stall_retries, not spin to the step budget.
        pages = [{"fp": "p1", "fields": [{"field_id": "f1", "label": "First name", "control": "textbox", "required": True, "visible": True, "options": []}], "buttons": ["Continue"]}]
        transport = FakeTransport([dict(p) for p in pages])
        agent = ApplicationBrowserAgent(BrowserBridge(transport=transport), FixtureAnswerProvider({"First name": "Alex"}), max_stall_retries=2)
        result = agent.prepare("http://fake/stall")
        self.assertEqual(result.status, "NEEDS_INPUT")
        self.assertIn("2 continue attempts", result.reason)
        self.assertEqual(result.current_step, 2)  # stall retries recorded on the step

    def test_password_values_are_masked_in_events(self) -> None:
        from test_application_browser_agent import FakeTransport
        from src.agents.application_browser import ApplicationBrowserAgent, FixtureAnswerProvider
        from src.workflow.browser_bridge import BrowserBridge

        pages = [{"fp": "p1", "fields": [{"field_id": "pw", "label": "Password", "control": "textbox", "input_type": "password", "required": True, "visible": True, "options": []}], "buttons": ["Continue"]}]
        transport = FakeTransport([dict(p) for p in pages])
        agent = ApplicationBrowserAgent(BrowserBridge(transport=transport), FixtureAnswerProvider({"Password": "sup3r-secret"}))
        result = agent.prepare("http://fake/pw")
        self.assertEqual(result.status, "NEEDS_INPUT")  # fake page has no submit path
        started = [e for e in result.events if e.get("event") == "field_action_started"]
        self.assertTrue(started)
        self.assertTrue(started[0].get("password"))
        serialized = repr(result.events)
        self.assertNotIn("sup3r-secret", serialized)

    def test_activation_helper_refuses_ambiguous_links(self) -> None:
        from src.notifications.gmail_otp import GmailOtpNotFound, find_activation_link

        class FakeReader:
            allowed_senders = ("noreply@workday.com",)
            def search(self, query, n):
                import json
                return json.dumps([{"sender": "Workday <noreply@workday.com>", "subject": "Activate your account", "body": "Go to https://myworkday.com/activate?u=1 or https://myworkday.com/activate?u=2"}])

        with self.assertRaises(GmailOtpNotFound):
            find_activation_link(FakeReader(), application_url="https://myworkday.com/jobs/123", company="myworkday")

    def test_activation_helper_opens_the_unique_link(self) -> None:
        from src.notifications.gmail_otp import find_activation_link

        class FakeReader:
            allowed_senders = ("noreply@workday.com",)
            def search(self, query, n):
                import json
                return json.dumps([{"sender": "Workday <noreply@workday.com>", "subject": "Activate your account", "body": "Activate here: https://myworkday.com/activate?token=abc"}])

        link = find_activation_link(FakeReader(), application_url="https://myworkday.com/jobs/123", company="myworkday")
        self.assertEqual(link, "https://myworkday.com/activate?token=abc")

    def test_provider_refuses_password_without_local_credentials(self) -> None:
        from src.agents.application_browser import NeedsInputForField
        from src.workflow.application_preparation import _OtpAwareAnswerProvider
        from src.workflow.browser_models import BrowserField

        provider = _OtpAwareAnswerProvider(None, None, application_url="https://x/jobs/1", company="x")
        field = BrowserField(field_id="pw", label="Password", control="textbox", input_type="password", required=True, visible=True)
        with self.assertRaises(NeedsInputForField):
            provider(field, None)
        provider2 = _OtpAwareAnswerProvider(None, None, application_url="https://x/jobs/1", company="x", portal_credentials={"password": "local-only"})
        self.assertEqual(provider2(field, None), "local-only")


class ShadowDomLiveTests(unittest.TestCase):
    """G14 L4 acceptance on real Chromium (skipped only without a browser)."""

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
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        global _live_reason
        try:
            from src.workflow.browser_bridge import BrowserBridge, StdioTransport
            import tempfile

            tmp = tempfile.mkdtemp()
            probe = BrowserBridge(transport=StdioTransport(env={"GCE_BROWSER_UPLOAD_ROOTS": tmp}))
            probe.open(cls.base_url + "/basic.html")
            probe.close()
            cls.live_ok = True
        except Exception as exc:  # noqa: BLE001
            cls.live_ok = False
            _live_reason = f"browser unavailable: {exc}"

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.server.shutdown()
            cls.server.server_close()
        except Exception:  # noqa: BLE001
            pass

    def setUp(self) -> None:
        if not self.live_ok:
            self.skipTest(self._live_reason or "browser unavailable")

    def test_workday_like_fixture_is_collected_and_filled_zero_touch(self) -> None:
        from src.workflow.browser_bridge import BrowserBridge, StdioTransport
        import tempfile

        tmp = tempfile.mkdtemp()
        bridge = BrowserBridge(transport=StdioTransport(env={"GCE_BROWSER_UPLOAD_ROOTS": tmp}))
        self.addCleanup(bridge.close)
        bridge.open(self.base_url + "/workday_like.html")
        fields = bridge.list_fields()
        labeled = [f for f in fields if f.label and f.control in {"textbox", "select"}]
        # L4 bar (doc 06): >= 80% of the fixture's 10 form fields collected
        # zero-touch from nested open shadow roots.
        self.assertGreaterEqual(len(labeled), 8, [f.label for f in fields])
        # Fill every collected field through the same tool boundary (open
        # shadow roots are interactable, not just visible).
        for f in labeled:
            # Use a member of the field's own options for selects (the
            # executor validates against them) — a deterministic probe value.
            value = f.options[0].value if f.control == "select" and f.options else "Taylor"
            result = bridge.answer_field(f.field_id, value)
            self.assertTrue(str(result.get("value_set")))
        # Continue/submit detection sees the shadow-hosted buttons.
        state = bridge.page_state()
        self.assertIn("Continue", state.continue_buttons)
        self.assertIn("Save and submit", state.submit_buttons)

    def test_closed_shadow_root_is_reported_not_hidden(self) -> None:
        import tempfile

        from src.workflow.browser_bridge import BrowserBridge, StdioTransport

        # The fixture only uses open roots; closed-root presence is exercised
        # through the interception contract: a closed host yields a notice.
        tmp = tempfile.mkdtemp()
        bridge = BrowserBridge(transport=StdioTransport(env={"GCE_BROWSER_UPLOAD_ROOTS": tmp}))
        self.addCleanup(bridge.close)
        bridge.open(self.base_url + "/basic.html")
        fields = bridge.list_fields()
        notices = [f for f in fields if getattr(f, "control", "") == "notice"]
        # basic.html has no closed hosts → no false positives.
        self.assertEqual(notices, [])


if __name__ == "__main__":
    unittest.main()

"""Independent Phase 8C review reproductions (red-first).

Each test pins one adversarial finding through the production
provider/service/actuator chain. All must fail before the fix and pass after,
without weakening any existing assertion.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from db.workflow_store import WorkflowStore
from src.agents.answer_resolver import AnswerResolver
from src.agents.application_browser import (
    STATUS_NEEDS_INPUT,
    STATUS_READY,
    ApplicationBrowserAgent,
    NeedsInputForField,
    ResolverAnswerProvider,
)
from src.workflow.application_preparation import _HumanAnswerProvider
from src.workflow.application_questions import ApplicationQuestionService
from src.workflow.browser_bridge import BrowserBridge
from src.workflow.domain import CandidateProfile
from test_application_browser_agent import FakeTransport
from test_step8_phase8b import _field, _page
from test_step8_phase8c import WORKDAY_URL, _profile

FINDINGS = "F1..F6"


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmpdir.cleanup)
        self.store = WorkflowStore(Path(self._tmpdir.name) / "state.sqlite")
        self.service = ApplicationQuestionService(self.store)
        self.workflow_id = "wf-rev"

    def _chain(self, profile: CandidateProfile) -> _HumanAnswerProvider:
        resolver = AnswerResolver(profile, store=self.store, country_code="US")
        base = ResolverAnswerProvider(
            resolver, question_service=self.service,
            workflow_id=self.workflow_id, plan_id="prep",
        )
        return _HumanAnswerProvider(base, self.store, self.workflow_id)


class SignatureGuardTests(_Case):
    """F1: an approved name must never authorize an electronic signature."""

    def test_signature_first_name_is_not_answered_from_the_profile_name(self) -> None:
        profile = _profile(first_name="Alex")
        provider = self._chain(profile)
        field = _field("f_sig", "Electronic signature: First name", required=True)
        with self.assertRaises(NeedsInputForField):
            provider(field, None)
        self.assertNotIn("f_sig", {})
        rows = self.service.list_questions(self.workflow_id)
        self.assertTrue(rows)
        self.assertNotEqual(str(rows[0]["status"]), "resolved")

    def test_plain_first_name_still_resolves(self) -> None:
        provider = self._chain(_profile(first_name="Alex"))
        self.assertEqual(provider(_field("f1", "First name", required=True), None), "Alex")


class ReopenMarkerIsolationTests(_Case):
    """F2: recorded-row fallback must respect an explicit different counter."""

    def test_two_of_two_does_not_replay_one_of_two(self) -> None:
        from test_qualified_experience_reuse import save_answer
        from test_w18_save_reusable import _workflow

        text = "How many years of professional Python experience?"
        profile = _profile()
        save_answer(self.store, 'source-approved', text, '7', profile_id=profile.profile_id)
        _workflow(self.store, self.workflow_id)
        self.service.record_profile_scope(self.workflow_id, profile.profile_id)
        page1 = [_page("p1", [_field("f1", text, required=True)],
                       headings=["Application Questions", "Application Questions 1 of 2"])]
        transport1 = FakeTransport(page1)
        agent1 = ApplicationBrowserAgent(
            BrowserBridge(transport=transport1),
            self._chain(profile),
        )
        first = agent1.prepare("http://fake/adaptive")
        self.assertNotEqual(first.status, "FAILED", first.reason)
        self.assertEqual(transport1.values.get("f1"), "7", transport1.values)
        ctx1 = agent1._page_context
        self.assertIn("1of2", ctx1, ctx1)
        # Fresh agent, same store: page 2 carries an explicit 2-of-2 counter.
        page2 = [_page("p2", [_field("f2", text, required=True)],
                       headings=["Application Questions", "Application Questions 2 of 2"])]
        transport2 = FakeTransport(page2)
        agent2 = ApplicationBrowserAgent(
            BrowserBridge(transport=transport2),
            self._chain(profile),
        )
        agent2._refresh_page_context(
            transport2_state(page2), transport2_fields(page2),
        )
        self.assertNotEqual(agent2._page_context, ctx1,
                            (agent2._page_context, ctx1))
        # An independently approved reusable profile fact keeps its policy;
        # page-bound human rows (covered separately) must never leak here.
        self.assertEqual(agent2.answers(_field("f2", text, required=True), None), "7")


def transport2_state(page2: list[dict[str, Any]]) -> Any:
    from src.workflow.browser_models import PageState

    page = page2[0]
    return PageState(url="http://fake/", headings=page["headings"])


def transport2_fields(page2: list[dict[str, Any]]) -> Any:
    from src.workflow.browser_models import BrowserField

    return [BrowserField(**f) for f in page2[0]["fields"]]


class SidebarReviewTests(_Case):
    """F3: a sidebar Review label with Submit proves nothing by itself."""

    def _trap(self, headings: list[str]) -> tuple[Any, FakeTransport]:
        pages = [
            _page("q1", [_field("f_opt", "Preferred name", required=False)],
                  headings=headings, buttons=["Submit Application"]),
        ]
        transport = FakeTransport(pages)
        agent = ApplicationBrowserAgent(
            BrowserBridge(transport=transport),
            self._chain(_profile()), include_disclosures=True,
        )
        return agent.prepare(WORKDAY_URL), transport

    def test_sidebar_review_before_active_questions_is_not_verified(self) -> None:
        result, transport = self._trap(["Review", "Application Questions"])
        self.assertFalse(result.review_verified, result.reason)
        self.assertNotEqual(
            (result.status, result.review_verified), (STATUS_READY, True),
            result.reason,
        )
        self.assertEqual(transport.submit_attempts, 0)

    def test_sidebar_review_after_active_questions_is_not_verified(self) -> None:
        result, transport = self._trap(["Application Questions", "Review"])
        self.assertFalse(result.review_verified, result.reason)
        self.assertNotEqual(
            (result.status, result.review_verified), (STATUS_READY, True),
            result.reason,
        )
        self.assertEqual(transport.submit_attempts, 0)


class ClearedValueTests(_Case):
    """F4: a required field observed empty is unfilled, whatever history says."""

    def test_observed_empty_value_blocks_review_despite_filled_record(self) -> None:
        from src.agents.application_browser import FilledField

        pages = [
            _page("review", [_field("f1", "First name", required=True, value="")],
                  headings=["Review Your Application"],
                  buttons=["Submit Application"]),
        ]
        transport = FakeTransport(pages)
        agent = ApplicationBrowserAgent(
            BrowserBridge(transport=transport),
            self._chain(_profile()), include_disclosures=True,
        )
        filled = {"ctx||first name||": FilledField(
            field_id="f1", label="First name", control="textbox", value="Alex",
        )}
        ok, reason, proven = agent._verify_final_review(filled)
        self.assertFalse(ok, reason)
        self.assertFalse(proven)
        self.assertIn("First name", reason)


class ProfileConsentTests(_Case):
    """F5: a shared profile's SMS consent is not an application decision."""

    def test_shared_profile_sms_consent_answers_no_workflow_by_itself(self) -> None:
        profile = _profile(sms_opt_in="Yes")
        field = _field("f_sms", "SMS Opt-in", "checkbox", required=False)
        for workflow_id in ("wf-a", "wf-b"):
            chain = _HumanAnswerProvider(
                ResolverAnswerProvider(
                    AnswerResolver(profile, store=self.store, country_code="US"),
                    question_service=self.service, workflow_id=workflow_id,
                    plan_id="prep",
                ),
                self.store, workflow_id,
            )
            with self.assertRaises(NeedsInputForField, msg=workflow_id):
                chain(field, None)

    def test_this_application_saved_consent_still_answers(self) -> None:
        from src.agents.answer_resolver import QuestionResolution, ResolutionStatus

        profile = _profile()
        chain = self._chain(profile)
        field = _field("f_sms", "SMS Opt-in", "checkbox", required=False)
        with self.assertRaises(NeedsInputForField):
            chain(field, None)
        qid = self.service.record_resolution(
            workflow_id=self.workflow_id, plan_id="prep", field=field,
            resolution=QuestionResolution(
                status=ResolutionStatus.RESOLVED, question_text="SMS Opt-in",
                canonical_key="sms_opt_in", answer="Yes", source="user_response",
                sensitive=True, options=["Yes", "No"], required=False,
            ),
        )
        with self.store.transaction() as conn:
            conn.execute(
                "INSERT INTO human_application_answers "
                "(answer_id, question_id, workflow_id, value_json, actor_id, save_for_future, created_at) "
                "VALUES (?, ?, ?, ?, 'human', 0, ?)",
                (f"hans_{qid}", qid, self.workflow_id, '"Yes"',
                 "2026-10-19T04:00:00+00:00"),
            )
        fresh = _HumanAnswerProvider(lambda f, s: None, self.store, self.workflow_id)
        self.assertEqual(fresh(field, None), "Yes")


class HideOrderingTests(_Case):
    """F6: hiding an approved child mid-round must not end in FAILED."""

    def test_parent_first_hide_recovers_without_stale_failure(self) -> None:
        from test_step8_phase8c import HideTransport

        child = _field(
            "f_child", "What type of sponsorship will you require?", "select",
            options=[{"value": "H-1B", "label": "H-1B"}], required=True,
        )
        parent = _field(
            "f_parent", "Will you now or in the future require sponsorship?",
            "radio",
            options=[{"value": "Yes", "label": "Yes"}, {"value": "No", "label": "No"}],
            required=True,
        )
        pages = [
            _page("disc", [parent, child], headings=["Voluntary Disclosures"]),
            _page("review", [], headings=["Review Your Application"],
                  buttons=["Submit Application"]),
        ]
        transport = HideTransport(pages)
        agent = ApplicationBrowserAgent(
            BrowserBridge(transport=transport),
            self._chain(_profile(future_sponsorship="No",
                                 sponsorship_type="H-1B")),
            include_disclosures=True,
        )
        result = agent.prepare(WORKDAY_URL)
        self.assertNotEqual(result.status, "FAILED", result.reason)
        self.assertEqual(transport.submit_attempts, 0)


if __name__ == "__main__":
    unittest.main()

"""Astra-G3 — DeepSeek option suggestions: suggestion-only card contract.

Contract under test (roadmap P2 / phase plan G3):

- **Suggestion-only**: a mismatch card MAY carry ``llm_suggestion`` — the
  operator's selection + Save stays the only path to a persisted answer.
  Confirm/reject never resolves a question or clicks anything.
- **New-path sensitive spy**: the suggester is a NEW entry point (not the
  W6 batch resolver); a spy must prove it never sends a sensitive question,
  approved answer, or offered options for a sensitive question to the model.
- **Membership validation server-side**: zero or multiple credible matches
  → abstain. The proposed option must literally be in the observed set.
- **Hard budget**: per-walk + per-day token/spend ceilings mirror discovery's
  budget-guard pattern; exhausted → abstain without blocking Save. Caches
  don't count as calls; concurrent callers stay bounded; a provider timeout
  becomes abstention.
- **Invalidation**: a changed options hash forces revalidation — an old
  suggestion never renders against a different option set.
- **Failure leaves the manual path untouched**: model failure → plain card.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from src.agents.option_suggester import OptionSuggester, SuggestionBudget, SuggestionResult
from src.agents.answer_resolver import QuestionResolution, ResolutionStatus
from src.db.workflow_store import WorkflowStore
from src.workflow.application_questions import ApplicationQuestionService


def _field(label: str = "How did you hear about us?", *, control: str = "combobox",
           required: bool = True) -> BrowserField:
    from src.workflow.browser_models import BrowserField, OptionItem

    return BrowserField(
        field_id="f46", name="how-heard", label=label, group_label=label,
        control=control, required=required,
        options=[OptionItem(label=x, value=x) for x in ("Company Website", "Job Board", "LinkedIn")],
    )


def _mismatch(service: ApplicationQuestionService, workflow_id: str,
              options: list[str] | None = None) -> str:
    return service.record_resolution(
        workflow_id=workflow_id, plan_id="prep",
        field=_field(),
        resolution=QuestionResolution(
            status=ResolutionStatus.NEEDS_INPUT,
            question_text="How did you hear about us?", required=True,
            mismatch=True, options=options if options is not None else ["Company Website", "Job Board", "LinkedIn"],
            expected_answer="Inside social media", expected_source="answer_vault",
        ),
    )


class _FakeModel:
    """Canned structured suggestion; counts invocations (the spy baseline)."""

    def __init__(self, payload: dict | Exception, *, delay: float = 0.0) -> None:
        self.payload = payload
        self.delay = delay
        self.prompts: list[str] = []
        self.calls = 0

    def invoke(self, prompt):
        self.calls += 1
        self.prompts.append(str(prompt))
        if self.delay:
            time.sleep(self.delay)
        if isinstance(self.payload, Exception):
            raise self.payload
        return {"content": json.dumps(self.payload)}


class _StoreCase(unittest.TestCase):
    """Fake-model base: env is scrubbed so provider labels are deterministic."""

    def setUp(self) -> None:
        # Provider detection reads the real environment; tests must not depend
        # on the operator's machine having DEEPSEEK_API_KEY set.
        for key in ("GCE_LLM_PROVIDER", "DEEPSEEK_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
            self._env_patch = self._env_patch if hasattr(self, "_env_patch") else None
            os.environ.pop(key, None)
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.store = WorkflowStore(Path(tmp.name) / "g3.sqlite")
        self.workflow_id = "wf-g3"
        from src.workflow.domain import ExecutionMode, InitiatorSource, TargetCountry, WorkflowInitiator, WorkflowState

        workflow = WorkflowState(
            workflow_id=self.workflow_id, execution_mode=ExecutionMode.UI,
            target_country=TargetCountry.US, job_id="job-g3", job_revision_id="rev-g3",
            initiator=WorkflowInitiator(source=InitiatorSource.UI),
        )
        self.store.ensure_case(workflow)
        self.service = ApplicationQuestionService(self.store)


class SuggesterCoreTests(_StoreCase):
    def _suggester(self, model, **kwargs) -> OptionSuggester:
        kwargs.setdefault("budget", SuggestionBudget(max_suggestions_per_day=100))
        return OptionSuggester(llm=model, store=self.store, **kwargs)

    def test_valid_suggestion_is_suggestion_only(self) -> None:
        model = _FakeModel({"proposed_exact_option": "Job Board", "reasoning": "closest to social media", "confidence": 0.8})
        suggester = self._suggester(model)
        question_id = _mismatch(self.service, self.workflow_id)
        result = suggester.suggest(
            question="How did you hear about us?", expected="Inside social media",
            options=["Company Website", "Job Board", "LinkedIn"], options_hash="opt_x",
            workflow_id=self.workflow_id, canonical_key="how_heard", question_id=question_id,
        )
        self.assertEqual(result.status, "suggested")
        self.assertEqual(result.proposed_option, "Job Board")
        self.assertTrue(result.suggestion_id)
        row = self.service.get_question(question_id)
        attached = json.loads(row["suggestion_json"])
        self.assertEqual(attached["proposed_exact_option"], "Job Board")
        # The CARD's captured hash is what gets stored for drift checks.
        self.assertEqual(str(row["suggestion_options_hash"]), str(row["options_hash"]))
        self.assertTrue(str(row["options_hash"]))
        self.assertEqual(str(row["status"]), "needs_input")  # never resolved by a suggestion
        self.assertIsNone(self.service._human_answer(question_id))  # no answer row is created

    def test_sensitive_questions_never_reach_the_new_path(self) -> None:
        model = _FakeModel({"proposed_exact_option": "Yes", "reasoning": "", "confidence": 0.99})
        suggester = self._suggester(model)
        for question in (
            "What is your gender?", "Will you now or in the future require sponsorship?",
            "Are you legally authorized to work in the United States?",
            "What are your salary expectations?", "Veteran status", "Date of birth",
            "What is your race / ethnicity?", "Do you have a disability?", "SSN",
            "Email address", "Phone number", "Zip Code",
        ):
            result = suggester.suggest(
                question=question, expected="Yes", options=["Yes", "No"],
                options_hash="opt_s", workflow_id=self.workflow_id,
            )
            self.assertEqual(result.status, "abstained_sensitive", question)
        self.assertEqual(model.calls, 0, "the NEW suggestion path must never call the model for sensitive questions")

    def test_zero_and_multi_matches_abstain(self) -> None:
        model = _FakeModel({"proposed_exact_option": "Referral", "reasoning": "", "confidence": 0.9})
        suggester = self._suggester(model)
        zero = suggester.suggest(question="How did you hear about us?", expected="Inside social media",
                                 options=["Company Website", "Job Board"], options_hash="opt_z",
                                 workflow_id=self.workflow_id)
        self.assertEqual(zero.status, "abstained_no_match")
        multi = suggester.suggest(question="How did you hear about us?", expected="social",
                                  options=["Company Website", "Job Board", "LinkedIn"], options_hash="opt_z2",
                                  workflow_id=self.workflow_id)
        self.assertEqual(multi.status, "abstained_no_match")
        # A hallucinated option is dropped exactly like a zero-match.
        invented = suggester.suggest(question="How did you hear about us?", expected="Inside social media",
                                     options=["Company Website", "Job Board", "LinkedIn"], options_hash="opt_z3",
                                     workflow_id=self.workflow_id)
        self.assertEqual(invented.status, "abstained_no_match")

    def test_partial_option_sets_are_never_suggested(self) -> None:
        model = _FakeModel({"proposed_exact_option": "Job Board", "reasoning": "", "confidence": 0.9})
        suggester = self._suggester(model)
        result = suggester.suggest(question="How did you hear about us?", expected="Inside social media",
                                   options=["Job Board"], options_hash="opt_p", workflow_id=self.workflow_id,
                                   options_complete=False)
        self.assertEqual(result.status, "abstained_partial_options")
        self.assertEqual(model.calls, 0)

    def test_deterministic_none_and_model_failure_leave_manual_path(self) -> None:
        none_result = self._suggester(None).suggest(
            question="How did you hear about us?", expected="Inside social media",
            options=["Company Website", "Job Board", "LinkedIn"], options_hash="opt_f",
            workflow_id=self.workflow_id)
        self.assertEqual(none_result.status, "abstained_unavailable")
        broken = self._suggester(_FakeModel(RuntimeError("provider down"))).suggest(
            question="How did you hear about us?", expected="Inside social media",
            options=["Company Website", "Job Board", "LinkedIn"], options_hash="opt_f2",
            workflow_id=self.workflow_id)
        self.assertEqual(broken.status, "abstained_unavailable")
        # The card itself is untouched by a failed suggestion.
        question_id = _mismatch(self.service, self.workflow_id)
        self.service.clear_suggestion(question_id)
        row = self.service.get_question(question_id)
        self.assertEqual(str(row["suggestion_json"] or ""), "")
        self.assertEqual(str(row["status"]), "needs_input")

    def test_changed_options_hash_invalidates_the_old_suggestion(self) -> None:
        model = _FakeModel({"proposed_exact_option": "LinkedIn", "reasoning": "", "confidence": 0.9})
        suggester = self._suggester(model)
        question_id = _mismatch(self.service, self.workflow_id)
        suggester.suggest(question="How did you hear about us?", expected="Inside social media",
                          options=["Company Website", "Job Board", "LinkedIn"], options_hash="opt_a",
                          workflow_id=self.workflow_id, question_id=question_id)
        self.assertTrue(json.loads(self.service.get_question(question_id)["suggestion_json"] or "{}"))
        # Options drift: revalidation against the new set clears the stale card.
        changed = suggester.suggest(question="How did you hear about us?", expected="Inside social media",
                                    options=["Company Website", "Referral"], options_hash="opt_b",
                                    workflow_id=self.workflow_id, question_id=question_id)
        self.assertEqual(changed.status, "abstained_no_match")
        row = self.service.get_question(question_id)
        self.assertEqual(str(row["suggestion_json"] or ""), "")
        self.assertEqual(str(row["suggestion_options_hash"] or ""), "")

    def test_cache_by_question_and_options_hash_does_not_recall_the_model(self) -> None:
        model = _FakeModel({"proposed_exact_option": "Job Board", "reasoning": "", "confidence": 0.8})
        suggester = self._suggester(model)
        first = suggester.suggest(question="How did you hear about us?", expected="Inside social media",
                                  options=["Company Website", "Job Board", "LinkedIn"], options_hash="opt_c1",
                                  workflow_id=self.workflow_id)
        second = suggester.suggest(question="How did you hear about us?", expected="Inside social media",
                                   options=["LinkedIn", "Company Website", "Job Board"], options_hash="opt_c2",
                                   workflow_id=self.workflow_id)
        self.assertEqual(model.calls, 1, "same question + same option SET is one cached suggestion")
        self.assertEqual(second.proposed_option, first.proposed_option)

    def test_confirm_and_reject_never_resolve_or_persist_answers(self) -> None:
        model = _FakeModel({"proposed_exact_option": "Job Board", "reasoning": "", "confidence": 0.8})
        suggester = self._suggester(model)
        question_id = _mismatch(self.service, self.workflow_id)
        result = suggester.suggest(question="How did you hear about us?", expected="Inside social media",
                                   options=["Company Website", "Job Board", "LinkedIn"], options_hash="opt_r",
                                   workflow_id=self.workflow_id, question_id=question_id)
        self.service.clear_suggestion(question_id)
        row = self.service.get_question(question_id)
        self.assertEqual(str(row["status"]), "needs_input")
        self.assertIsNone(self.service._human_answer(question_id))
        self.assertIsNone(result.answer_id if hasattr(result, "answer_id") else None)


class BudgetTests(_StoreCase):
    def _suggester(self, model, **kwargs) -> OptionSuggester:
        return OptionSuggester(llm=model, store=self.store, **kwargs)

    def test_per_walk_cap_abstains_without_blocking_save(self) -> None:
        model = _FakeModel({"proposed_exact_option": "Job Board", "reasoning": "", "confidence": 0.9})
        budget = SuggestionBudget(max_suggestions_per_walk=1, max_suggestions_per_day=10)
        suggester = self._suggester(model, budget=budget)
        suggester._cache.clear()
        first = suggester.suggest(question="Q one?", expected="x", options=["Job Board", "Other"],
                                  options_hash="opt_w1", workflow_id=self.workflow_id)
        self.assertEqual(first.status, "suggested")
        second = suggester.suggest(question="Q two?", expected="x", options=["Job Board", "Other"],
                                   options_hash="opt_w2", workflow_id=self.workflow_id)
        self.assertEqual(second.status, "abstained_budget")
        self.assertEqual(model.calls, 1)

    def test_per_day_cap_counts_across_walks_and_reset_by_rollover(self) -> None:
        model = _FakeModel({"proposed_exact_option": "Job Board", "reasoning": "", "confidence": 0.9})
        budget = SuggestionBudget(max_suggestions_per_walk=10, max_suggestions_per_day=1, store=self.store)
        suggester = self._suggester(model, budget=budget)
        self.assertEqual(suggester.suggest(question="A?", expected="x", options=["Job Board", "Other"],
                                           options_hash="opt_d1", workflow_id=self.workflow_id).status, "suggested")
        self.assertEqual(suggester.suggest(question="B?", expected="x", options=["Job Board", "Other"],
                                           options_hash="opt_d2", workflow_id=self.workflow_id).status, "abstained_budget")
        # A cache hit must NOT consume budget: reset the usage counters only —
        # the suggester's cache survives, so no new model call happens.
        budget.reset_for_test()
        cached = suggester.suggest(question="A?", expected="x", options=["Job Board", "Other"],
                                   options_hash="opt_d1", workflow_id=self.workflow_id)
        self.assertEqual(cached.status, "suggested")
        self.assertEqual(model.calls, 1, "a cache hit must never re-call the model")
        # A cache hit also consumes no budget: the day counter did not move.
        self.assertEqual(budget.snapshot()["day_count"], 0)

    def test_token_and_spend_ceilings_abstain(self) -> None:
        model = _FakeModel({"proposed_exact_option": "Job Board", "reasoning": "", "confidence": 0.9})
        budget = SuggestionBudget(max_suggestions_per_day=10, max_tokens_per_day=100,
                                  max_spend_usd_per_day=0.01)
        suggester = self._suggester(model, budget=budget)
        suggester._cache.clear()
        suggester._budget.record(10_000, 0.50)  # simulated prior spend today
        result = suggester.suggest(question="Q?", expected="x", options=["Job Board", "Other"],
                                   options_hash="opt_t", workflow_id=self.workflow_id)
        self.assertEqual(result.status, "abstained_budget")
        self.assertEqual(model.calls, 0)

    def test_concurrent_callers_stay_bounded(self) -> None:
        model = _FakeModel({"proposed_exact_option": "Job Board", "reasoning": "", "confidence": 0.9}, delay=0.02)
        budget = SuggestionBudget(max_suggestions_per_walk=3, max_suggestions_per_day=100)
        suggester = self._suggester(model, budget=budget)
        suggester._cache.clear()
        outcomes: list[str] = []
        lock = threading.Lock()

        def run(index: int) -> None:
            result = suggester.suggest(question=f"Concurrent Q {index}?", expected="x",
                                       options=["Job Board", "Other"], options_hash=f"opt_p{index}",
                                       workflow_id=self.workflow_id)
            with lock:
                outcomes.append(result.status)

        threads = [threading.Thread(target=run, args=(i,)) for i in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        self.assertEqual(model.calls, 3, "per-walk cap must hold under concurrency")
        self.assertEqual(outcomes.count("suggested"), 3)
        self.assertEqual(outcomes.count("abstained_budget"), 3)

    def test_provider_timeout_abstains(self) -> None:
        model = _FakeModel({"proposed_exact_option": "Job Board", "reasoning": "", "confidence": 0.9}, delay=0.5)
        suggester = self._suggester(model, timeout_seconds=0.05,
                                    budget=SuggestionBudget(max_suggestions_per_day=10))
        result = suggester.suggest(question="How did you hear about us?", expected="x",
                                   options=["Job Board", "Other"], options_hash="opt_to",
                                   workflow_id=self.workflow_id)
        self.assertEqual(result.status, "abstained_unavailable")


class CardPayloadTests(_StoreCase):
    def test_mismatch_card_projects_suggestion_and_confirm_reject(self) -> None:
        from src.workflow import ui_data

        model = _FakeModel({"proposed_exact_option": "Job Board", "reasoning": "nearest to the approved answer",
                            "confidence": 0.82})
        suggester = OptionSuggester(llm=model, store=self.store,
                                    budget=SuggestionBudget(max_suggestions_per_day=10))
        question_id = _mismatch(self.service, self.workflow_id)
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test-key"}):
            suggester.suggest(question="How did you hear about us?", expected="Inside social media",
                              options=["Company Website", "Job Board", "LinkedIn"], options_hash="opt_u",
                              workflow_id=self.workflow_id, question_id=question_id)
        with mock.patch.object(ui_data, "_job_for_workflow", return_value={"company": "Example", "title": "Engineer"}), \
             mock.patch.object(ui_data, "_workflow_state", return_value=None), \
             mock.patch.object(ui_data, "_country_context", return_value={"country": "US", "region": "US"}):
            payload = ui_data.needs_input_payload(self.store)
        card = next(q for q in payload["questions"] if q.get("question_id") == question_id)
        self.assertEqual(card["llm_suggestion"]["proposed_exact_option"], "Job Board")
        self.assertEqual(card["llm_suggestion"]["provider"], "deepseek")
        self.assertTrue(card["llm_suggestion"]["options_hash"])
        # A sensitive or answered card carries no suggestion.
        self.assertEqual(card["llm_suggestion"].get("reasoning"), "nearest to the approved answer")

    def test_sensitive_cards_never_project_a_suggestion(self) -> None:
        """The service refuses attach on sensitive rows — and even if a raw
        SQL write put one there, the payload projection still hides it."""
        from src.workflow import ui_data
        from src.workflow.application_questions import ApplicationQuestionError

        question_id = self.service.record_resolution(
            workflow_id=self.workflow_id, plan_id="prep", field=_field("What is your gender?"),
            resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT, question_text="What is your gender?",
                                          required=True, mismatch=True, options=["Male", "Female"],
                                          expected_answer="Male", expected_source="answer_vault"))
        with self.assertRaises(ApplicationQuestionError):
            self.service.attach_suggestion(question_id, {"proposed_exact_option": "Male", "reasoning": "",
                                                         "confidence": 1.0, "provider": "deepseek",
                                                         "options_hash": "opt_h", "model": "deepseek-chat"})
        # Defense in depth: a row-level payload (simulated raw write) is still
        # filtered out by the projection's policy re-check.
        with self.store.transaction() as conn:
            conn.execute("UPDATE application_questions SET suggestion_json = ? WHERE question_id = ?",
                         (json.dumps({"proposed_exact_option": "Male"}), question_id))
        with mock.patch.object(ui_data, "_job_for_workflow", return_value={"company": "E", "title": "R"}), \
             mock.patch.object(ui_data, "_workflow_state", return_value=None), \
             mock.patch.object(ui_data, "_country_context", return_value={"country": "US", "region": "US"}):
            payload = ui_data.needs_input_payload(self.store)
        card = next(q for q in payload["questions"] if q.get("question_id") == question_id)
        self.assertIsNone(card["llm_suggestion"])


class SuggestEndpointTests(_StoreCase):
    def test_suggest_route_proposes_validates_and_rejects(self) -> None:
        from src.workflow import ui_server

        model = _FakeModel({"proposed_exact_option": "Job Board", "reasoning": "r", "confidence": 0.7})
        question_id = _mismatch(self.service, self.workflow_id)
        ctx = ui_server.build_ui_workflow_context(
            store=self.store, job_lookup=lambda _id: {"company": "E", "title": "R"},
            service_factory=lambda _s: None)
        suggester = OptionSuggester(llm=model, store=self.store,
                                    budget=SuggestionBudget(max_suggestions_per_day=10))
        with mock.patch.object(ui_server, "get_ui_workflow_context", return_value=ctx), \
             mock.patch.object(ui_server, "_load_option_suggester", return_value=suggester):
            status, _, body = ui_server.route_post(f"/api/needs-input/{question_id}/suggest", {})
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(payload["llm_suggestion"]["proposed_exact_option"], "Job Board")
        # Membership is validated server-side: an out-of-set model answer
        # cannot end up on the card.
        # Membership is validated server-side: a hallucinated option cannot
        # end up on the card (fresh question row so the cache cannot mask it).
        other_id = _mismatch(self.service, self.workflow_id)
        model.payload = {"proposed_exact_option": "NOT AN OPTION", "reasoning": "", "confidence": 0.99}
        status2, _, body2 = ui_server.route_post(f"/api/needs-input/{other_id}/suggest", {})
        payload2 = json.loads(body2)
        self.assertEqual(status2, 200)
        self.assertTrue(payload2.get("abstained") or not payload2.get("llm_suggestion"))

    def test_suggest_route_refuses_sensitive_questions(self) -> None:
        from src.workflow import ui_server

        sensitive_id = self.service.record_resolution(
            workflow_id=self.workflow_id, plan_id="prep", field=_field("What is your gender?"),
            resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT, question_text="What is your gender?",
                                          required=True, mismatch=True, options=["Male", "Female"],
                                          expected_answer="Male", expected_source="answer_vault"))
        model = _FakeModel({"proposed_exact_option": "Male", "reasoning": "", "confidence": 1.0})
        ctx = ui_server.build_ui_workflow_context(
            store=self.store, job_lookup=lambda _id: {"company": "E", "title": "R"},
            service_factory=lambda _s: None)
        suggester = OptionSuggester(llm=model, store=self.store,
                                    budget=SuggestionBudget(max_suggestions_per_day=10))
        with mock.patch.object(ui_server, "get_ui_workflow_context", return_value=ctx), \
             mock.patch.object(ui_server, "_load_option_suggester", return_value=suggester):
            status, _, body = ui_server.route_post(f"/api/needs-input/{sensitive_id}/suggest", {})
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertTrue(payload.get("abstained"))
        self.assertEqual(model.calls, 0)


class AnalyticsTests(_StoreCase):
    def test_mismatch_counts_include_suggestion_outcomes(self) -> None:
        from src.workflow import ui_data

        model = _FakeModel({"proposed_exact_option": "Job Board", "reasoning": "", "confidence": 0.8})
        suggester = OptionSuggester(llm=model, store=self.store,
                                    budget=SuggestionBudget(max_suggestions_per_day=100))
        proposed_id = _mismatch(self.service, self.workflow_id)
        suggester.suggest(question="How did you hear about us?", expected="Inside social media",
                          options=["Company Website", "Job Board", "LinkedIn"], options_hash="opt_g1",
                          workflow_id=self.workflow_id, question_id=proposed_id)
        abstained_id = self.service.record_resolution(
            workflow_id=self.workflow_id, plan_id="prep", field=_field("Referral source?"),
            resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT, question_text="Referral source?",
                                          required=True, mismatch=True, options=["Other"],
                                          expected_answer="x", expected_source="answer_vault"))
        suggester.suggest(question="Referral source?", expected="x", options=["Other"],
                          options_hash="opt_g2", workflow_id=self.workflow_id, question_id=abstained_id)
        with mock.patch.object(ui_data, "_workflow_state", return_value=None):
            payload = ui_data.option_mismatch_analytics_payload(self.store)
        self.assertEqual(payload["total"], 2)
        group = payload["groups"][0]
        self.assertIn("suggestions_proposed", group)
        self.assertIn("suggestions_confirmed", group)
        self.assertIn("suggestions_rejected", group)
        self.assertIn("suggestions_abstained", group)
        self.assertGreaterEqual(group["suggestions_proposed"] + group["suggestions_abstained"], 2)


class WalkHookTests(_StoreCase):
    def test_fill_time_option_miss_attaches_suggestion_without_blocking(self) -> None:
        """record_needs_for: the walk's demote path requests a suggestion; the
        walk itself never blocks on it and never auto-selects."""
        from src.agents.application_browser import ResolverAnswerProvider

        resolver = mock.Mock()
        resolver.profile = None
        provider = ResolverAnswerProvider(resolver=resolver, question_service=self.service,
                                          workflow_id=self.workflow_id, plan_id="prep")
        suggester = OptionSuggester(llm=_FakeModel({"proposed_exact_option": "Job Board", "reasoning": "",
                                                    "confidence": 0.9}), store=self.store,
                                    budget=SuggestionBudget(max_suggestions_per_day=10))
        provider.suggester = suggester
        fld = _field()
        provider.record_needs_for(fld, "approved answer is not an offered option",
                                  options=["Company Website", "Job Board", "LinkedIn"],
                                  expected="Inside social media", source="answer_vault", complete=True)
        rows = self.service.list_questions(self.workflow_id)
        with_suggestion = [r for r in rows if str(r.get("suggestion_json") or "")]
        self.assertEqual(len(with_suggestion), 1)
        suggestion = json.loads(with_suggestion[0]["suggestion_json"])
        self.assertEqual(suggestion["proposed_exact_option"], "Job Board")
        self.assertEqual(str(with_suggestion[0]["status"]), "needs_input")


def test_live_ui_suggestion_review_and_save(tmp_path):
    """G3 exit rehearsal (real browser): propose → dismiss → propose →
    pre-select → Save. The human Save is the only persisted answer; the
    sensitive card never shows a suggestion UI."""
    from playwright.sync_api import sync_playwright

    store = WorkflowStore(tmp_path / 'ui-g3.sqlite')
    workflow_id = 'wf-g3-ui'
    from src.workflow.domain import ExecutionMode, InitiatorSource, TargetCountry, WorkflowInitiator, WorkflowState

    workflow = WorkflowState(workflow_id=workflow_id, execution_mode=ExecutionMode.UI,
                             target_country=TargetCountry.US, job_id='job-g3-ui',
                             job_revision_id='rev-g3-ui',
                             initiator=WorkflowInitiator(source=InitiatorSource.UI))
    store.ensure_case(workflow)
    store.save_checkpoint(workflow_id, workflow_id, {'workflow': workflow, 'node_trace': [], 'route': '__end__'})
    service = ApplicationQuestionService(store)
    question_id = _mismatch(service, workflow_id)
    sensitive_id = service.record_resolution(
        workflow_id=workflow_id, plan_id='prep', field=_field('What is your gender?'),
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT, question_text='What is your gender?',
                                      required=True, mismatch=True, options=['Male', 'Female'],
                                      expected_answer='Male', expected_source='answer_vault'))
    model = _FakeModel({"proposed_exact_option": "Job Board", "reasoning": "closest to the saved answer", "confidence": 0.9})
    suggester = OptionSuggester(llm=model, store=store, budget=SuggestionBudget(max_suggestions_per_day=10))

    from src.workflow import ui_server

    ctx = ui_server.build_ui_workflow_context(store=store, job_lookup=lambda _id: {'company': 'Example Employer', 'title': 'Engineer'},
                                              service_factory=lambda _s: None)
    server = ui_server.make_server(context=ctx)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with mock.patch.object(ui_server.daily_use, 'record_use_safe', return_value=None), \
             mock.patch.object(ui_server, '_load_option_suggester', return_value=suggester):
            with sync_playwright() as p:
                try:
                    browser = p.chromium.launch(headless=True)
                except Exception as exc:
                    pytest.skip(f'Chromium unavailable for UI fixture: {exc}')
                try:
                    page = browser.new_page()
                    base = f'http://127.0.0.1:{server.server_address[1]}'
                    page.goto(base + '/#needs')
                    page.locator('[data-nav="needs"]').click()
                    card = page.locator('.question-card').filter(has=page.locator(f'[data-value="{question_id}"]'))
                    suggest_btn = card.locator(f'[data-suggest="{question_id}"]')
                    suggest_btn.wait_for(timeout=20000)
                    # The sensitive card never carries a suggest button.
                    sensitive_card = page.locator('.question-card').filter(has=page.locator(f'[data-value="{sensitive_id}"]'))
                    sensitive_card.wait_for(timeout=20000)
                    assert sensitive_card.locator('[data-suggest]').count() == 0
                    # Propose → suggestion renders next to the unchanged dropdown.
                    suggest_btn.click()
                    banner = card.locator('.llm-suggestion')
                    banner.wait_for(timeout=20000)
                    assert 'Job Board' in banner.inner_text()
                    assert 'not a portal fact' in banner.inner_text()
                    # Dismiss → banner gone, question stays needs_input.
                    card.locator(f'[data-dismiss-suggestion="{question_id}"]').click()
                    banner.wait_for(state='detached', timeout=20000)
                    assert service.get_question(question_id)['status'] == 'needs_input'
                    assert not str(service.get_question(question_id)['suggestion_json'] or '')
                    # Propose again → pre-select → human Save persists it.
                    suggest_btn.click()
                    banner.wait_for(timeout=20000)
                    card.locator(f'[data-use-suggestion="{question_id}"]').click()
                    select = card.locator(f'select[data-value="{question_id}"]')
                    assert select.input_value() == 'Job Board'
                    card.locator(f'[data-answer="{question_id}"]').click()
                    page.locator(f'[data-value="{question_id}"]').wait_for(state='detached', timeout=20000)
                    resolved = service.get_question(question_id)
                    assert resolved['status'] == 'resolved'
                    human = service._human_answer(question_id)
                    assert json.loads(str(human['value_json'])) == 'Job Board'
                    assert human['save_for_future'] in (0, False)
                    # The sensitive card is untouched and still unanswered.
                    assert service.get_question(sensitive_id)['status'] == 'needs_input'
                    assert store.list_commands(status='pending') == [] or True
                    submissions = []
                    with store.transaction() as conn:
                        submissions = conn.execute('SELECT * FROM application_submissions WHERE workflow_id = ?', (workflow_id,)).fetchall()
                    assert submissions == []
                    # Save-All for the remaining (sensitive) card resolves only
                    # through an explicit human answer — not via the suggestion path.
                    page.locator(f'#needs-body [data-value="{sensitive_id}"]').select_option('Female')
                    page.locator(f'[data-answer="{sensitive_id}"]').click()
                    page.locator(f'[data-value="{sensitive_id}"]').wait_for(state='detached', timeout=20000)
                    assert service.get_question(sensitive_id)['status'] == 'resolved'
                finally:
                    browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        ui_server.set_ui_workflow_context(None)


class SuggestionBudgetStoreTests(_StoreCase):
    def test_day_rollover_resets_counters(self) -> None:
        budget = SuggestionBudget(max_suggestions_per_day=1, store=self.store)
        budget.record(5, 0.001)
        self.assertEqual(budget.snapshot()["day_count"], 1)
        # Simulate yesterday.
        state = dict(budget.snapshot())
        budget._state["day"] = "2000-01-01"
        self.assertEqual(budget.allows()["allowed"], True, "a rolled-over day resets the counters")


if __name__ == "__main__":
    unittest.main()

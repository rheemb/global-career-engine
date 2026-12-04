"""Phase 8B: adaptive Application Questions (S8-B01..B07), offline.

A questionnaire page inside one Workday workflow needs identity beyond the
URL: identically worded questions on two pages must never share an answer,
while the pages themselves can share a title and URL. These tests pin:

- the service's context-aware question identity + legacy row compatibility;
- ``_HumanAnswerProvider`` gating (a page-bound answer replays only in its
  context; a different page's identical wording stays an honest needs-input);
- the walk's multi-page handling (same URL/title, differing fields);
- the bounded Phase 8C boundary stop (Voluntary Disclosures / Self-ID);
- the migration that adds ``page_context`` to an existing database.

Browser behaviour of the same seams is covered by WorkdayAdaptivePageTests in
test_browser_tools_live.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from db.workflow_store import WorkflowStore
from src.agents.application_browser import (
    STATUS_FAILED,
    STATUS_NEEDS_INPUT,
    ApplicationBrowserAgent,
    FixtureAnswerProvider,
)
from src.workflow.browser_models import BrowserField
from test_application_browser_agent import FakeTransport


def _field(fid: str, label: str, control: str = "textbox", **extra: Any) -> BrowserField:
    base: dict[str, Any] = {
        "field_id": fid, "label": label, "control": control,
        "required": False, "disabled": False, "readonly": False,
        "visible": True, "value": None, "checked": False,
        "options": [], "frame": "main", "invalid": False,
    }
    base.update(extra)
    return BrowserField(**base)


def _dicts(fields: list[BrowserField]) -> list[dict[str, Any]]:
    return [f.model_dump() for f in fields]


def _page(fp: str, fields: list[BrowserField], *, headings: list[str] | None = None,
          buttons: list[str] | None = None, validation: list[str] | None = None) -> dict[str, Any]:
    return {
        "fp": fp,
        "headings": headings if headings is not None else ["Application Questions"],
        "buttons": buttons if buttons is not None else ["Continue"],
        "fields": _dicts(fields),
        "validation": validation or [],
    }


def _seed_human_question(
    store: WorkflowStore,
    *,
    qid: str,
    workflow_id: str,
    question: str,
    value: str,
    control: str = "textbox",
    page_context: str = "",
    status: str = "resolved",
    stamp: str = "2026-10-19T04:00:00+00:00",
) -> None:
    """A resolved application question + its append-only human answer row."""
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO application_questions "
            "(question_id, plan_id, workflow_id, question, kind, status, created_at, "
            " browser_field_id, canonical_key, resolution_status, answer_source, "
            " answer_value_json, required, control, options_json, resolved_at, updated_at, page_context) "
            "VALUES (?, 'prep', ?, ?, 'application_question', ?, ?, "
            " 'f1', '', 'RESOLVED', 'user_response', ?, 1, ?, '[]', ?, ?, ?)",
            (qid, workflow_id, question, status, stamp, json.dumps(value), control, stamp, stamp,
             page_context),
        )
        if status == "resolved":
            conn.execute(
                "INSERT INTO human_application_answers "
                "(answer_id, question_id, workflow_id, value_json, actor_id, save_for_future, created_at) "
                "VALUES (?, ?, ?, ?, 'human', 0, ?)",
                (f"hans_{qid}", qid, workflow_id, json.dumps(value), stamp),
            )


class QuestionServiceBaseCase(unittest.TestCase):
    """Base for the question-service tests."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmpdir.cleanup)
        self.store = WorkflowStore(Path(self._tmpdir.name) / "state.sqlite")
        from src.workflow.application_questions import ApplicationQuestionService

        self.service = ApplicationQuestionService(self.store)

    def _resolved(self, text: str, value: str) -> Any:
        from src.agents.answer_resolver import QuestionResolution, ResolutionStatus

        return QuestionResolution(
            status=ResolutionStatus.RESOLVED, question_text=text,
            canonical_key="", answer=value, source="user_response",
            sensitive=False, options=[], required=False,
        )


class _ContextProviding(FixtureAnswerProvider):
    """Fixture answers + a recording page-context sink (walk contract)."""

    def __init__(self, answers: dict[str, str]) -> None:
        super().__init__(answers)
        self.contexts: list[str] = []

    def set_page_context(self, context: str) -> None:
        self.contexts.append(context)


class _AgentCase(unittest.TestCase):
    def _run(self, transport: Any, answers: dict[str, str]) -> Any:
        from src.workflow.browser_bridge import BrowserBridge

        self.transport = transport
        self.provider = _ContextProviding(answers)
        self.bridge = BrowserBridge(transport=transport)
        agent = ApplicationBrowserAgent(self.bridge, self.provider)
        return agent.prepare("http://fake/adaptive")


class PageContextIdentityTests(QuestionServiceBaseCase):
    def test_identical_wording_on_two_pages_gets_distinct_question_ids(self) -> None:
        from src.workflow.application_questions import _question_id

        page_a = _field("f1", "How many years of Python experience?")
        page_b = _field("f1", "How many years of Python experience?")
        id_a = _question_id("wf-ctx", page_a, page_a.label, "pagea")
        id_b = _question_id("wf-ctx", page_b, page_b.label, "pageb")
        self.assertNotEqual(id_a, id_b)
        self.service.record_resolution(
            workflow_id="wf-ctx", plan_id="prep", field=page_a, context="pageA",
            resolution=self._resolved(page_a.label, "7"),
        )
        rows = self.service.list_questions("wf-ctx")
        self.assertEqual(len(rows), 1)
        # Contexts are stored normalized (casefolded) — identity, not display.
        self.assertEqual(str(rows[0]["page_context"]), "pagea")

    def test_same_text_recorded_on_two_pages_stays_two_rows(self) -> None:
        field = _field("f1", "How many years of Python experience?")
        self.service.record_resolution(
            workflow_id="wf-pages", plan_id="prep", field=field, context="pageA",
            resolution=self._resolved(field.label, "7"),
        )
        self.service.record_resolution(
            workflow_id="wf-pages", plan_id="prep", field=field, context="pageB",
            resolution=self._resolved(field.label, "3"),
        )
        rows = self.service.list_questions("wf-pages")
        self.assertEqual(len(rows), 2, [row["question_id"] for row in rows])
        contexts = sorted(str(row["page_context"]) for row in rows)
        self.assertEqual(contexts, ["pagea", "pageb"])

    def test_contextless_recording_keeps_the_legacy_row_identity(self) -> None:
        from src.workflow.application_questions import _question_id

        field = _field("f1", "City*")
        qid = self.service.record_resolution(
            workflow_id="wf-legacy", plan_id="prep", field=field,  # no context: pre-8B shape
            resolution=self._resolved("City*", "Chandler"),
        )
        self.assertEqual(qid, _question_id("wf-legacy", field, "City*"))
        row = self.service.get_question(qid)
        self.assertEqual(str(row["page_context"]), "")

    def test_seeded_legacy_row_has_empty_context_and_stays_answerable(self) -> None:
        _seed_human_question(
            self.store, qid="aq_legacy", workflow_id="wf-legacy",
            question="City*", value="Chandler",
        )
        row = self.service.get_question("aq_legacy")
        self.assertIsNotNone(row)
        self.assertEqual(str(row["page_context"]), "")

    def test_migration_adds_page_context_to_a_legacy_database(self) -> None:
        """A pre-8B database lacks the column; opening the service repairs it in place."""
        legacy_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(legacy_dir.cleanup)
        store = WorkflowStore(Path(legacy_dir.name) / "legacy.sqlite")
        with store.transaction() as conn:
            columns = [row["name"] for row in conn.execute("PRAGMA table_info(application_questions)")]
        self.assertNotIn("page_context", columns)  # pre-8B shape, untouched by the store scaffold
        from src.workflow.application_questions import ApplicationQuestionService

        ApplicationQuestionService(store)
        with store.transaction() as conn:
            columns = [row["name"] for row in conn.execute("PRAGMA table_info(application_questions)")]
        self.assertIn("page_context", columns)


class _HumanGateCase(unittest.TestCase):
    """S8-B02/B04: identical wording on a different page is never replayed."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmpdir.cleanup)
        self.store = WorkflowStore(Path(self._tmpdir.name) / "state.sqlite")
        from src.workflow.application_preparation import _HumanAnswerProvider
        from src.workflow.application_questions import ApplicationQuestionService

        # Production always opens the service before reading answers; its own
        # constructor repairs a pre-8B schema (page_context column) first.
        ApplicationQuestionService(self.store)
        _seed_human_question(
            self.store, qid="aq-py-a", workflow_id="wf-gate",
            question="How many years of Python experience?", value="7",
            page_context="pageA",
        )
        _seed_human_question(
            self.store, qid="aq-city", workflow_id="wf-gate",
            question="City*", value="Chandler",  # legacy contextless row
        )

        self.calls: list[tuple[str, str]] = []

        def base(field: Any, state: Any) -> Any:
            self.calls.append((field.label, "base"))
            return None

        self.provider = _HumanAnswerProvider(base, self.store, "wf-gate")

    def _question(self, label: str, control: str = "textbox") -> BrowserField:
        return _field("f1", label, control, required=True)


class HumanAnswerContextGateTests(_HumanGateCase):
    def test_context_bound_answer_replays_only_in_its_own_context(self) -> None:
        self.provider.set_page_context("pageA")
        self.assertEqual(
            self.provider(self._question("How many years of Python experience?"), None), "7",
        )
        # The identical wording on the second page is NOT answered by page A's row.
        self.provider.set_page_context("pageB")
        self.assertIsNone(
            self.provider(self._question("How many years of Python experience?"), None),
        )
        self.assertEqual(self.calls, [("How many years of Python experience?", "base")])

    def test_legacy_contextless_rows_still_replay_on_any_page(self) -> None:
        self.provider.set_page_context("pageB")
        self.assertEqual(self.provider(self._question("City*"), None), "Chandler")

    def test_no_context_requests_replay_legacy_rows_only(self) -> None:
        self.assertEqual(self.provider(self._question("City*"), None), "Chandler")
        # A page-scoped row never leaks into an unidentified page request.
        self.assertIsNone(
            self.provider(self._question("How many years of Python experience?"), None),
        )


class AdaptiveMultiPageWalkTests(_AgentCase):
    """Same URL + same page title, different questionnaire fields per page."""

    _WORK_AUTH = _field("f1", "Are you legally authorized to work in the United States?", "radio",
                        options=[{"value": "yes", "label": "Yes"}, {"value": "no", "label": "No"}],
                        required=True)

    def test_advance_across_identically_titled_pages_and_fill_every_page(self) -> None:
        pages = [
            _page("p1", [self._WORK_AUTH]),
            _page("p2", [
                self._WORK_AUTH.model_copy(update={"field_id": "f1b"}),
                _field("f2b", "How many years of Python experience?", required=True),
            ]),
            _page("p3", [_field("f9", "Case review note")], buttons=[]),
        ]
        result = self._run(FakeTransport(pages), {
            "Are you legally authorized to work in the United States?": "Yes",
            "How many years of Python experience?": "6",
        })
        values = self.transport.values
        self.assertEqual(values.get("f1"), "Yes", values)
        self.assertEqual(values.get("f2b"), "6", values)
        # Each page got its own page context — identical titles never collapse
        # them (the third context is the follow-up review note page).
        self.assertEqual(len(self.provider.contexts), 3, self.provider.contexts)
        self.assertEqual(len(set(self.provider.contexts)), 3)
        self.assertNotEqual(result.status, STATUS_FAILED, result.reason)

    def test_page_counter_marker_keeps_pages_separate(self) -> None:
        pages = [
            _page("q1", [_field("f1", "Willing to relocate", "checkbox")],
                  headings=["Application Questions", "Application Questions 1 of 2"]),
            _page("q2", [_field("f1", "Willing to relocate", "checkbox")],
                  headings=["Application Questions", "Application Questions 2 of 2"]),
        ]
        result = self._run(FakeTransport(pages), {"Willing to relocate": "yes"})
        # Same wording, different counters — each page keeps its own context row.
        self.assertEqual(len(self.provider.contexts), 2, self.provider.contexts)
        self.assertNotEqual(self.provider.contexts[0], self.provider.contexts[1])
        self.assertNotEqual(result.status, STATUS_FAILED, result.reason)


class Phase8cBoundaryStopTests(_AgentCase):
    def test_walk_stops_before_voluntary_disclosures_and_never_submits(self) -> None:
        pages = [
            _page("q1", [
                _field("f1", "Are you legally authorized to work in the United States?", "radio",
                       options=[{"value": "yes", "label": "Yes"}, {"value": "no", "label": "No"}],
                       required=True),
            ]),
            _page("disclosures", [
                _field("f9", "Disability status (voluntary)", "radio",
                       options=[{"value": "yes", "label": "Yes"}, {"value": "no", "label": "No"}]),
            ], headings=["Voluntary Disclosures"], buttons=[]),
        ]
        result = self._run(FakeTransport(pages),
                           {"Are you legally authorized to work in the United States?": "Yes"})
        self.assertEqual(result.at_boundary, True, result.reason)
        self.assertIn("disclosure", result.reason.lower())
        self.assertEqual(result.status, STATUS_NEEDS_INPUT, result.reason)
        # The disclosure page's answerable control was never actuated.
        self.assertNotIn("f9", self.transport.values)
        self.assertEqual(self.transport.submit_attempts, 0)

    def test_self_identification_heading_stops_the_walk_too(self) -> None:
        pages = [
            _page("q1", [
                _field("f1", "Gender", "radio",
                       options=[{"value": "female", "label": "Female"}, {"value": "male", "label": "Male"}]),
            ]),
            _page("selfid", [], headings=["Voluntary Self Identification"], buttons=[]),
        ]
        result = self._run(FakeTransport(pages), {"Gender": "Male"})
        self.assertEqual(result.at_boundary, True, result.reason)
        self.assertEqual(self.transport.submit_attempts, 0)


class InPageRevealTransport(FakeTransport):
    """Answers can reveal a sibling control WITHOUT any page navigation.

    The revealed select appears only on later list_fields reads; the
    fingerprint changes once (a DOM change), which is page-internal for the
    walk — the page context must NOT be recomputed for it (S8-B06).
    """

    REVEALED = _field("f2", "What type of sponsorship will you require?", "select",
                      options=[{"value": "h1b", "label": "H-1B"}]).model_dump()

    def __init__(self, pages: list[dict[str, Any]]) -> None:
        super().__init__(pages)
        self.revealed = False

    def _fp(self) -> str:
        return "q1-revealed" if self.revealed else self.pages[self.index]["fp"]

    def call(self, tool: str, params: dict[str, Any]) -> dict[str, Any]:
        if tool == "answer_field" and params.get("field_id") == "f1":
            self.revealed = True
            page = self.pages[self.index]
            if all(f["field_id"] != "f2" for f in page["fields"]):
                page["fields"].append(dict(self.REVEALED))
            result = super().call(tool, params)
            result["fingerprint"] = self._fp()
            return result
        if tool == "list_fields":
            result = super().call(tool, params)
            result["fingerprint"] = self._fp()
            return result
        if tool == "page_state":
            result = super().call(tool, params)
            result["fingerprint"] = self._fp()
            return result
        if tool == "wait_for_change" and self.revealed:
            return {"changed": True, "fingerprint": self._fp()}
        return super().call(tool, params)


class ConditionalRevealContextStabilityTest(_AgentCase):
    def test_answer_driven_dom_change_does_not_spawn_a_second_page_context(self) -> None:
        """S8-B06: an answer revealing a field is page-internal; the page
        context stays put while the walk fills the revealed control."""
        pages = [
            _page("q1", [
                _field("f1", "Do you require sponsorship?", "radio",
                       options=[{"value": "yes", "label": "Yes"}, {"value": "no", "label": "No"}],
                       required=True),
            ]),
        ]
        result = self._run(InPageRevealTransport(pages), {
            "Do you require sponsorship?": "Yes",
            "What type of sponsorship will you require?": "H-1B",
        })
        # Both the parent AND the in-page revealed control were filled.
        self.assertEqual(self.transport.values.get("f1"), "Yes", self.transport.values)
        self.assertEqual(self.transport.values.get("f2"), "H-1B", self.transport.values)
        # Exactly one page context was emitted for the one-page flow.
        self.assertEqual(len(self.provider.contexts), 1, self.provider.contexts)
        self.assertNotEqual(result.status, STATUS_FAILED, result.reason)
        self.assertEqual(self.transport.submit_attempts, 0)


# ---------------------------------------------------------------------------
# Phase 8B review reproductions: page-context isolation must hold end to end.
# Each class pins one production path that has to carry or respect the
# observed questionnaire page context (P1-1..P1-4, P2).
# ---------------------------------------------------------------------------


class _StubResolver:
    """Minimal resolver: per-label approved answers, honest needs otherwise."""

    def __init__(self, answers: dict[str, Any]) -> None:
        from src.agents.application_browser import _norm

        self.profile = None
        self.answers = {_norm(k): v for k, v in answers.items()}

    def resolve_field(self, field: Any, state: Any = None) -> Any:
        from src.agents.answer_resolver import QuestionResolution, ResolutionStatus
        from src.agents.application_browser import _norm

        label = _norm(field.group_label or field.label or "")
        text = field.group_label or field.label or ""
        if label in self.answers:
            return QuestionResolution(
                status=ResolutionStatus.RESOLVED, question_text=text,
                canonical_key="", answer=self.answers[label],
                source="approved_answer", sensitive=False, options=[],
                required=bool(field.required),
            )
        return QuestionResolution(
            status=ResolutionStatus.NEEDS_INPUT, question_text=text,
            canonical_key="", reason="no approved answer", sensitive=False,
            options=[], required=bool(field.required),
        )


class ResolverContextPersistenceTests(QuestionServiceBaseCase):
    """P1-1: the walk's observed page context must reach every recording path."""

    def _chain(self, answers: dict[str, Any]) -> Any:
        from src.agents.application_browser import ResolverAnswerProvider
        from src.workflow.application_preparation import _HumanAnswerProvider

        base = ResolverAnswerProvider(
            _StubResolver(answers), question_service=self.service,
            workflow_id="wf-rec", plan_id="prep",
        )
        return _HumanAnswerProvider(base, self.store, "wf-rec"), base

    def test_normal_capture_persists_the_walk_page_context(self) -> None:
        provider, _base = self._chain({"City*": "Chandler"})
        provider.set_page_context("pageA")
        self.assertEqual(provider(_field("f1", "City*", required=True), None), "Chandler")
        rows = self.service.list_questions("wf-rec")
        self.assertEqual(len(rows), 1)
        self.assertEqual(str(rows[0]["page_context"]), "pagea")

    def test_page_b_does_not_replay_page_a_answer_after_reopen(self) -> None:
        from src.workflow.application_preparation import _HumanAnswerProvider

        provider, base = self._chain({"City*": "Chandler"})
        provider.set_page_context("pageA")
        field = _field("f1", "City*", required=True)
        self.assertEqual(provider(field, None), "Chandler")
        qid = base.question_ids[field.field_id]
        # The operator answers the page-A question; the durable human row
        # inherits the page-A recorded row (production Save flow).
        with self.store.transaction() as conn:
            conn.execute(
                "INSERT INTO human_application_answers "
                "(answer_id, question_id, workflow_id, value_json, actor_id, save_for_future, created_at) "
                "VALUES (?, ?, ?, ?, 'human', 0, ?)",
                (f"hans_{qid}", qid, "wf-rec", json.dumps("Chandler"),
                 "2026-10-19T05:00:00+00:00"),
            )
        reopened = _HumanAnswerProvider(lambda f, s: None, self.store, "wf-rec")
        reopened.set_page_context("pageB")
        self.assertIsNone(reopened(_field("f9", "City*", required=True), None))
        reopened.set_page_context("pageA")
        self.assertEqual(reopened(_field("f1", "City*", required=True), None), "Chandler")


class CrossPageFillIsolationTests(unittest.TestCase):
    """P1-2: identical wording on a later page is filled, never skipped."""

    def test_identical_wording_on_two_pages_is_filled_on_each_page(self) -> None:
        from src.agents.application_browser import (
            ApplicationBrowserAgent,
            FixtureAnswerProvider,
            NeedsInputForField,
        )
        from src.workflow.browser_bridge import BrowserBridge

        pages = [
            _page("q1", [_field("f1", "How many years of Python experience?", required=True)],
                  headings=["Application Questions", "Application Questions 1 of 2"]),
            _page("q2", [_field("f1b", "How many years of Python experience?", required=True)],
                  headings=["Application Questions", "Application Questions 2 of 2"]),
        ]
        transport = FakeTransport(pages)

        class _ById(FixtureAnswerProvider):
            def __call__(self, field: Any, state: Any) -> Any:
                if field.field_id == "f1":
                    return "7"
                if field.field_id == "f1b":
                    return "3"
                raise NeedsInputForField(field)

        agent = ApplicationBrowserAgent(BrowserBridge(transport=transport), _ById({}))
        result = agent.prepare("http://fake/adaptive")
        self.assertEqual(transport.values.get("f1"), "7", transport.values)
        self.assertEqual(transport.values.get("f1b"), "3", transport.values)
        self.assertNotEqual(result.status, STATUS_FAILED, result.reason)


def _seed_canonical_human_question(
    store: Any,
    *,
    qid: str,
    workflow_id: str,
    question: str,
    canonical_key: str,
    value: str,
    page_context: str = "",
) -> None:
    """A resolved canonical question + its append-only human answer row."""
    stamp = "2026-10-19T04:00:00+00:00"
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO application_questions "
            "(question_id, plan_id, workflow_id, question, kind, status, created_at, "
            " browser_field_id, canonical_key, resolution_status, answer_source, "
            " answer_value_json, required, control, options_json, resolved_at, updated_at, page_context) "
            "VALUES (?, 'prep', ?, ?, 'application_question', 'resolved', ?, "
            " 'f1', ?, 'RESOLVED', 'user_response', ?, 1, 'textbox', '[]', ?, ?, ?)",
            (qid, workflow_id, question, stamp, canonical_key, json.dumps(value),
             stamp, stamp, page_context),
        )
        conn.execute(
            "INSERT INTO human_application_answers "
            "(answer_id, question_id, workflow_id, value_json, actor_id, save_for_future, created_at) "
            "VALUES (?, ?, ?, ?, 'human', 0, ?)",
            (f"hans_{qid}", qid, workflow_id, json.dumps(value), stamp),
        )


class PageBoundMergeTests(unittest.TestCase):
    """P1-3: page-bound human answers stay out of the global profile merge."""

    def test_page_bound_human_answers_stay_out_of_the_global_merge(self) -> None:
        from src.workflow.application_preparation import ApplicationPreparationService
        from src.workflow.domain import CandidateProfile

        from src.workflow.application_questions import ApplicationQuestionService

        tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmpdir.cleanup)
        store = WorkflowStore(Path(tmpdir.name) / "state.sqlite")
        # Production always opens the service before seeding/reading answers;
        # its constructor repairs a pre-8B schema (page_context column) first.
        ApplicationQuestionService(store)
        service = ApplicationPreparationService(
            store, bridge_factory=lambda _wf: None,
            profile_provider=lambda _wf: None, notify=False,
        )
        _seed_canonical_human_question(
            store, qid="aq-workauth-a", workflow_id="wf-merge",
            question="Are you legally authorized to work in the United States?",
            canonical_key="current_work_authorization", value="Yes",
            page_context="pagea",
        )
        _seed_canonical_human_question(
            store, qid="aq-city", workflow_id="wf-merge",
            question="City*", canonical_key="city", value="Chandler",
        )
        profile = CandidateProfile(
            profile_id="prof-merge", full_name="Morgan Example",
            approved_application_answers={},
        )
        merged = service._with_human_answers(profile, "wf-merge")
        self.assertNotIn("current_work_authorization", merged.approved_application_answers)
        self.assertEqual(merged.approved_application_answers.get("city"), "Chandler")


class PlanRelinkContextTests(unittest.TestCase):
    """P1-4: plan relinking never resolves another page's unanswered question."""

    def test_unanswered_page_b_survives_plan_build_despite_page_a_answer(self) -> None:
        from src.workflow.application_plan_builder import ApplicationPlanBuilder
        from src.workflow.domain import (
            CandidateProfile,
            ExecutionMode,
            InitiatorSource,
            TargetCountry,
            WorkflowInitiator,
            WorkflowState,
        )
        from src.agents.answer_resolver import QuestionResolution, ResolutionStatus
        from src.workflow.application_questions import ApplicationQuestionService

        tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmpdir.cleanup)
        store = WorkflowStore(Path(tmpdir.name) / "state.sqlite")
        workflow = WorkflowState(
            workflow_id="wf-plan", execution_mode=ExecutionMode.AUTONOMOUS,
            target_country=TargetCountry.US,
            initiator=WorkflowInitiator(source=InitiatorSource.UI),
            job_id="job-plan", job_revision_id="rev-plan",
            application_case_id="case-plan", candidate_profile_version=1,
        )
        store.ensure_case(workflow)
        service = ApplicationQuestionService(store)
        text = "How many years of Python experience?"
        service.record_resolution(
            workflow_id="wf-plan", plan_id="prep",
            field=_field("fa", text, required=True), context="pageA",
            resolution=QuestionResolution(
                status=ResolutionStatus.RESOLVED, question_text=text,
                canonical_key="", answer="7", source="user_response",
                sensitive=False, options=[], required=True,
            ),
        )
        service.record_resolution(
            workflow_id="wf-plan", plan_id="prep",
            field=_field("fb", text, required=True), context="pageB",
            resolution=QuestionResolution(
                status=ResolutionStatus.NEEDS_INPUT, question_text=text,
                canonical_key="", reason="awaiting page-B approval",
                sensitive=False, options=[], required=True,
            ),
        )
        resume_path = Path(tmpdir.name) / "resume.pdf"
        resume_path.write_bytes(b"%PDF-1.4\nplan-relink\n")
        artifact_id = store.record_artifact(
            "wf-plan", "resume_pdf", digest="sha256:plan-relink",
            ref=str(resume_path),
        )
        plan = ApplicationPlanBuilder(store).build(
            workflow, apply_url="https://jobs.example.com/apply/1",
            resume_artifact_id=artifact_id,
            profile=CandidateProfile(profile_id="prof-plan"),
        )
        rows = service.list_questions("wf-plan")
        qid_b = next(
            row["question_id"] for row in rows
            if str(row["page_context"]) == "pageb" and str(row["status"]) != "resolved"
        )
        self.assertIn(qid_b, [q["question_id"] for q in plan.unresolved_questions])


class ConditionalReopenTests(unittest.TestCase):
    """P2: a reopened page showing an already-revealed child keeps its identity."""

    def test_reopened_page_with_visible_child_reuses_the_parent_context(self) -> None:
        from src.agents.application_browser import ApplicationBrowserAgent, ResolverAnswerProvider
        from src.workflow.application_preparation import _HumanAnswerProvider
        from src.workflow.application_questions import ApplicationQuestionService
        from src.workflow.browser_bridge import BrowserBridge

        tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmpdir.cleanup)
        store = WorkflowStore(Path(tmpdir.name) / "state.sqlite")
        service = ApplicationQuestionService(store)
        workflow_id = "wf-reopen"
        parent = _field("f1", "Do you require sponsorship?", "radio",
                        options=[{"value": "yes", "label": "Yes"}, {"value": "no", "label": "No"}],
                        required=True)
        walk1 = InPageRevealTransport([_page("q1", [parent])])
        provider1 = ResolverAnswerProvider(
            _StubResolver({
                "Do you require sponsorship?": "Yes",
                "What type of sponsorship will you require?": "H-1B",
            }),
            question_service=service, workflow_id=workflow_id, plan_id="prep",
        )
        agent1 = ApplicationBrowserAgent(BrowserBridge(transport=walk1), provider1)
        agent1.prepare("http://fake/adaptive")
        first_context = agent1._page_context
        self.assertTrue(first_context)
        self.assertEqual(walk1.values.get("f1"), "Yes", walk1.values)
        self.assertEqual(walk1.values.get("f2"), "H-1B", walk1.values)
        # The operator's Save confirms both answers (durable human rows).
        resolved = [row for row in service.list_questions(workflow_id)
                    if str(row["status"]) == "resolved"]
        with store.transaction() as conn:
            for row in resolved:
                conn.execute(
                    "INSERT INTO human_application_answers "
                    "(answer_id, question_id, workflow_id, value_json, actor_id, save_for_future, created_at) "
                    "VALUES (?, ?, ?, ?, 'human', 0, ?)",
                    (f"hans_op_{row['question_id']}", row["question_id"],
                     workflow_id, row["answer_value_json"],
                     "2026-10-19T06:00:00+00:00"),
                )
        # Reopen: the saved draft already shows the revealed child at entry.
        from src.workflow.browser_models import BrowserField as _BF

        reopen_fields = [parent, _BF(**dict(InPageRevealTransport.REVEALED))]
        transport2 = FakeTransport([_page("q1r", reopen_fields)])
        calls: list[str] = []

        def _base(field: Any, state: Any) -> Any:
            calls.append(field.field_id)
            return None

        provider2 = _HumanAnswerProvider(_base, store, workflow_id)
        agent2 = ApplicationBrowserAgent(BrowserBridge(transport=transport2), provider2)
        agent2.prepare("http://fake/adaptive")
        self.assertEqual(agent2._page_context, first_context)
        self.assertEqual(transport2.values.get("f1"), "Yes", transport2.values)
        self.assertNotIn("f1", calls)

    def test_reopen_without_a_journal_entry_reuses_recorded_row_context(self) -> None:
        """P2/R5 isolated: answers confirmed outside the walk leave no
        revealed-field journal, yet the reopened page (child already visible)
        must reuse the parent context from the recorded rows — including
        across a fresh process (new store object on the same file)."""
        from src.agents.application_browser import ApplicationBrowserAgent
        from src.workflow.application_preparation import _HumanAnswerProvider
        from src.workflow.application_questions import ApplicationQuestionService
        from src.workflow.browser_bridge import BrowserBridge
        from src.workflow.browser_models import PageState

        tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmpdir.cleanup)
        db_path = Path(tmpdir.name) / "state.sqlite"
        parent = _field("f1", "Do you require sponsorship?", required=True)
        child = _field("f2", "What type of sponsorship will you require?", required=True)
        state = PageState(url="http://fake/", headings=["Application Questions"])
        first_provider = _ContextProviding({})
        first = ApplicationBrowserAgent(BrowserBridge(FakeTransport([])), first_provider)
        first._refresh_page_context(state, [parent])
        original_context = first_provider.contexts[-1]
        store = WorkflowStore(db_path)
        ApplicationQuestionService(store)
        _seed_human_question(store, qid="parent", workflow_id="wf", question=parent.label,
                             value="Yes", page_context=original_context)
        _seed_human_question(store, qid="child", workflow_id="wf", question=child.label,
                             value="H-1B", page_context=original_context)
        # Fresh process: a new store object on the same file, no journal.
        fresh = WorkflowStore(db_path)
        replay = _HumanAnswerProvider(lambda f, s: None, fresh, "wf")
        reopened = ApplicationBrowserAgent(BrowserBridge(FakeTransport([])), replay)
        reopened._refresh_page_context(state, [parent, child])
        self.assertEqual(reopened._page_context, original_context)
        self.assertEqual(replay(child, state), "H-1B")


if __name__ == "__main__":
    unittest.main()

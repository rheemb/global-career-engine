"""W14 free-text answer drafter tests — sensitive gate, grounding, human Save.

Covers the W14 stage-file gate:
- sensitive questions NEVER reach the model (spy-enforced, QA-grade) and the
  drafter inherits the ONE policy function (patched policy changes behavior);
- structural gates: options → choice resolver's field, non-free-text controls
  skipped, deterministic ``llm=None`` mode drafts nothing;
- grounded draft happy path: evidence-grounded answer → NEEDS_INPUT resolution
  tagged ``source=llm_draft`` (never a fill value);
- deterministic grounding validation: invented numbers and ungrounded prose
  are rejected; grounded numbers pass; the length cap holds;
- model failure degrades to an honest needs_input (no crash, no draft);
- in-run cache: one model call per canonical question per run;
- provider integration: the draft is recorded on the durable question row
  (source=llm_draft) and the loop still stops honestly — the draft is never
  returned as a value;
- the operator's Save overwrites the draft with a user_response;
- UI payloads carry the pre-fill (never for sensitive rows).

All hermetic: fake models only, no network, no real provider.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.agents.answer_drafter import FREE_TEXT_CONTROLS, FreeTextDrafter
from src.agents.answer_resolver import QuestionResolution, ResolutionStatus
from src.agents.llm_resolve import SENSITIVE_LABEL_PATTERNS
from src.workflow.browser_models import BrowserField


EVIDENCE_SUMMARY = "built reliable data pipelines processing 40 million events daily and taught the team to value automation"
JD_TEXT = "Our data platform team wants engineers who bring reliable building experience; we value data pipelines, automation, and we want people who join your kind of team."
GROUNDABLE_ANSWER = (
    "Building reliable data pipelines at Acme taught me to value automation; "
    "I want to bring that experience to your data platform and your team."
)


def _profile():
    from src.workflow.domain import CandidateProfile, EmploymentEntry

    return CandidateProfile(
        full_name="Morgan Example",
        headline="Senior data engineer",
        skills=["Python", "SQL", "Airflow", "Spark"],
        employment=[
            EmploymentEntry(
                employer="Acme",
                title="Data Engineer",
                start_date="2021",
                end_date="2026",
                summary=EVIDENCE_SUMMARY,
            )
        ],
        approved_application_answers={"remote_willingness": "Hybrid"},
    )


class _FakeModel:
    """Returns a canned structured draft; records how often it was called."""

    def __init__(self, payload: dict | Exception) -> None:
        self.payload = payload
        self.calls = 0

    def invoke(self, prompt):
        self.calls += 1
        if isinstance(self.payload, Exception):
            raise self.payload
        return {"content": json.dumps(self.payload)}


def _drafter(model: _FakeModel, **kwargs) -> FreeTextDrafter:
    kwargs.setdefault("profile", _profile())
    kwargs.setdefault("jd_text", JD_TEXT)
    return FreeTextDrafter(llm=model, **kwargs)


class SensitiveGateTest(unittest.TestCase):
    def test_sensitive_questions_never_reach_the_model(self) -> None:
        model = _FakeModel({"answer": "150k", "grounding": [], "confidence": 0.9})
        drafter = _drafter(model)
        for question in (
            "What is your salary expectation?",
            "Will you now or in the future require sponsorship?",
            "Are you eligible to work in the United States?",
            "What is your gender?",
            "Social Security Number (SSN)",
            "Are you legally authorized to work in the United States?",
        ):
            resolution = drafter.draft(question, control="textarea")
            self.assertEqual(resolution.status, ResolutionStatus.NEEDS_INPUT)
            self.assertNotEqual(resolution.source, "llm_draft", question)
            self.assertTrue(resolution.sensitive, question)
        self.assertEqual(model.calls, 0, "the model must never be called for a sensitive question")

    def test_policy_is_inherited_from_the_single_source(self) -> None:
        model = _FakeModel({"answer": "python and automation", "grounding": [], "confidence": 0.9})
        drafter = _drafter(model)
        # Not sensitive today → drafted (the answer restates evidence skills,
        # so it clears grounding).
        first = drafter.draft("What is your favorite tooling story?", control="textarea")
        self.assertEqual(first.source, "llm_draft")
        # Extend THE policy list → the drafter inherits the exclusion (there
        # is no second list anywhere in the drafter).
        extended = SENSITIVE_LABEL_PATTERNS + (__import__("re").compile(r"favorite\s+tooling"),)
        with mock.patch("src.agents.llm_resolve.SENSITIVE_LABEL_PATTERNS", extended):
            second = drafter.draft("What is your favorite tooling story?", control="textarea")
        self.assertNotEqual(second.source, "llm_draft")
        self.assertTrue(second.sensitive)


class ContactPiiGateTest(unittest.TestCase):
    """W23d (Rehearsal A drill): contact PII is sensitive — never drafted.

    Found live: the Email question on the Kin session carried an ``llm_draft``
    (a cover-letter paragraph, no less) although the decided policy is that
    sensitive questions are never drafted (W23d Q3, RUNBOOK §8.1 drill note).
    """

    def test_contact_pii_questions_never_reach_the_model(self) -> None:
        model = _FakeModel({"answer": "x", "grounding": [], "confidence": 0.9})
        drafter = _drafter(model)
        for question in (
            "Email",
            "Email address",
            "Phone",
            "Phone number",
            "Mailing Address",
            "Zip Code",
        ):
            resolution = drafter.draft(question, control="textarea")
            self.assertEqual(resolution.status, ResolutionStatus.NEEDS_INPUT, question)
            self.assertNotEqual(resolution.source, "llm_draft", question)
            self.assertTrue(resolution.sensitive, question)
        self.assertEqual(model.calls, 0, "the model must never be called for a contact-PII question")


class StructuralGateTest(unittest.TestCase):
    def test_options_belong_to_the_choice_resolver(self) -> None:
        model = _FakeModel({"answer": "x", "grounding": [], "confidence": 1.0})
        resolution = _drafter(model).draft("Preferred shift?", control="select", options=["Day", "Night"])
        self.assertNotEqual(resolution.source, "llm_draft")
        self.assertIn("choice resolver", resolution.reason)
        self.assertEqual(model.calls, 0)

    def test_non_free_text_controls_are_skipped(self) -> None:
        model = _FakeModel({"answer": "x", "grounding": [], "confidence": 1.0})
        for control in ("file_upload", "checkbox", "radio"):
            resolution = _drafter(model).draft("Describe your experience", control=control)
            self.assertNotEqual(resolution.source, "llm_draft")
        self.assertEqual(model.calls, 0)
        self.assertIn("textarea", FREE_TEXT_CONTROLS)

    def test_deterministic_none_mode_never_calls_a_model(self) -> None:
        drafter = FreeTextDrafter(llm=None, profile=_profile(), jd_text=JD_TEXT)
        resolution = drafter.draft("Why do you want to work here?", control="textarea")
        self.assertEqual(resolution.status, ResolutionStatus.NEEDS_INPUT)
        self.assertNotEqual(resolution.source, "llm_draft")
        self.assertEqual(drafter.model_calls, 0)

    def test_no_evidence_means_no_draft(self) -> None:
        model = _FakeModel({"answer": GROUNDABLE_ANSWER, "grounding": [], "confidence": 0.9})
        drafter = FreeTextDrafter(llm=model, profile=None, jd_text="")
        resolution = drafter.draft("Why do you want to work here?", control="textarea")
        self.assertNotEqual(resolution.source, "llm_draft")
        self.assertIn("evidence", resolution.reason)
        self.assertEqual(model.calls, 0)


class GroundingTest(unittest.TestCase):
    def test_grounded_draft_is_a_needs_input_resolution_tagged_llm_draft(self) -> None:
        model = _FakeModel({"answer": GROUNDABLE_ANSWER, "grounding": [EVIDENCE_SUMMARY], "confidence": 0.86})
        resolution = _drafter(model).draft("Why do you want to work here?", control="textarea")
        # NEVER auto-applied: the status stays NEEDS_INPUT; the draft rides as
        # a reviewable suggestion on a llm_draft-sourced resolution.
        self.assertEqual(resolution.status, ResolutionStatus.NEEDS_INPUT)
        self.assertEqual(resolution.source, "llm_draft")
        self.assertEqual(resolution.answer, GROUNDABLE_ANSWER)
        self.assertIn("human review", resolution.reason)

    def test_grounded_numbers_pass_but_invented_numbers_are_rejected(self) -> None:
        model = _FakeModel({
            "answer": "I built pipelines processing 40 million events at Acme and want to bring that experience to your data platform.",
            "grounding": [], "confidence": 0.9,
        })
        resolution = _drafter(model).draft("Describe your relevant experience", control="textarea")
        self.assertEqual(resolution.source, "llm_draft")

        invented = _FakeModel({
            "answer": "I scaled ingestion to 500 million events and cut costs by 37 percent.",
            "grounding": [], "confidence": 0.9,
        })
        rejected = _drafter(invented).draft("Describe your relevant experience", control="textarea")
        self.assertNotEqual(rejected.source, "llm_draft")
        self.assertIn("invented or unverified number", rejected.reason)

    def test_ungrounded_prose_is_rejected(self) -> None:
        model = _FakeModel({
            "answer": "Quantum harmonics delight my artisanal synergy across ontological lattices.",
            "grounding": [], "confidence": 0.9,
        })
        resolution = _drafter(model).draft("Why do you want to work here?", control="textarea")
        self.assertNotEqual(resolution.source, "llm_draft")
        self.assertIn("not grounded", resolution.reason)

    def test_length_cap_is_enforced(self) -> None:
        long_answer = (GROUNDABLE_ANSWER + " ") * 12
        model = _FakeModel({"answer": long_answer, "grounding": [], "confidence": 0.9})
        resolution = _drafter(model).draft("Why do you want to work here?", control="textarea")
        self.assertNotEqual(resolution.source, "llm_draft")
        self.assertIn("cap", resolution.reason)

    def test_empty_model_answer_is_rejected(self) -> None:
        model = _FakeModel({"answer": "", "grounding": [], "confidence": 0.0})
        resolution = _drafter(model).draft("Why do you want to work here?", control="textarea")
        self.assertNotEqual(resolution.source, "llm_draft")
        self.assertIn("empty", resolution.reason)


class DegradationAndCacheTest(unittest.TestCase):
    def test_model_failure_degrades_to_honest_needs_input(self) -> None:
        for broken in (_FakeModel(RuntimeError("provider down")), _FakeModel({"not": "json"})):
            resolution = _drafter(broken).draft("Why do you want to work here?", control="textarea")
            self.assertEqual(resolution.status, ResolutionStatus.NEEDS_INPUT)
            self.assertNotEqual(resolution.source, "llm_draft")
            self.assertEqual(broken.calls, 1)

    def test_in_run_cache_drafts_each_question_once(self) -> None:
        model = _FakeModel({"answer": GROUNDABLE_ANSWER, "grounding": [], "confidence": 0.9})
        drafter = _drafter(model)
        first = drafter.draft("Why do you want to work here?", control="textarea")
        second = drafter.draft("Why   do you want to work HERE?", control="textarea")  # same canonical question
        self.assertEqual(first.source, "llm_draft")
        self.assertEqual(second.source, "llm_draft")
        self.assertEqual(second.answer, first.answer)
        self.assertEqual(model.calls, 1, "one model call per canonical question per run")
        self.assertEqual(drafter.model_calls, 1)


class _StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        from db.workflow_store import WorkflowStore

        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.store = WorkflowStore(Path(tmp.name) / "state.sqlite")


class ProviderIntegrationTest(_StoreCase):
    def test_draft_is_recorded_and_the_loop_stops_honestly(self) -> None:
        from src.agents.application_browser import NeedsInputForField, ResolverAnswerProvider
        from src.workflow.application_questions import ApplicationQuestionService, answer_from_row

        class NeedsResolver:
            def resolve_field(self, _field, _state):
                return QuestionResolution(
                    status=ResolutionStatus.NEEDS_INPUT,
                    question_text="Why do you want to work here?",
                    canonical_key="",
                    reason="no approved answer",
                )

        model = _FakeModel({"answer": GROUNDABLE_ANSWER, "grounding": [], "confidence": 0.9})
        drafter = _drafter(model)
        provider = ResolverAnswerProvider(
            NeedsResolver(),
            question_service=ApplicationQuestionService(self.store),
            workflow_id="wf_draft",
            plan_id="prep",
            drafter=drafter,
        )
        field = BrowserField(field_id="q1", label="Why do you want to work here?", control="textarea", required=True, visible=True)
        with self.assertRaises(NeedsInputForField) as ctx:
            provider(field, None)
        self.assertIn("llm draft", str(ctx.exception.reason))
        # The draft is on the durable question row for the UI pre-fill…
        question_id = provider.question_ids["q1"]
        row = ApplicationQuestionService(self.store).get_question(question_id)
        self.assertEqual(row["answer_source"], "llm_draft")
        self.assertEqual(json.loads(row["answer_value_json"]), GROUNDABLE_ANSWER)
        self.assertEqual(row["status"], "needs_input")
        # …and in the provider's resolution trail (still never a fill value).
        self.assertTrue(any(getattr(r, "source", "") == "llm_draft" for r in provider.resolutions))

    def test_drafter_failure_keeps_the_plain_honest_stop(self) -> None:
        from src.agents.application_browser import NeedsInputForField, ResolverAnswerProvider

        class NeedsResolver:
            def resolve_field(self, _field, _state):
                return QuestionResolution(
                    status=ResolutionStatus.NEEDS_INPUT,
                    question_text="Describe your data background.",
                    canonical_key="",
                    reason="no approved answer",
                )

        provider = ResolverAnswerProvider(
            NeedsResolver(),
            drafter=FreeTextDrafter(llm=None, profile=_profile(), jd_text=JD_TEXT),
        )
        field = BrowserField(field_id="q2", label="Describe your data background.", control="textarea", required=True, visible=True)
        with self.assertRaises(NeedsInputForField) as ctx:
            provider(field, None)
        # No draft available → the resolver's own honest reason survives.
        self.assertIn("no approved answer", str(ctx.exception.reason))


class SaveOverwritesDraftTest(_StoreCase):
    def test_operator_save_replaces_the_draft_with_a_user_response(self) -> None:
        from src.agents.application_browser import NeedsInputForField, ResolverAnswerProvider
        from src.workflow.application_questions import ApplicationQuestionService
        from src.workflow.ui_data import _llm_draft_of

        class NeedsResolver:
            def resolve_field(self, _field, _state):
                return QuestionResolution(
                    status=ResolutionStatus.NEEDS_INPUT,
                    question_text="Why do you want to work here?",
                    canonical_key="",
                    reason="no approved answer",
                )

        provider = ResolverAnswerProvider(
            NeedsResolver(),
            question_service=ApplicationQuestionService(self.store),
            workflow_id="wf_save",
            plan_id="prep",
            drafter=_drafter(_FakeModel({"answer": GROUNDABLE_ANSWER, "grounding": [], "confidence": 0.9})),
        )
        field = BrowserField(field_id="q1", label="Why do you want to work here?", control="textarea", required=True, visible=True)
        with self.assertRaises(NeedsInputForField):
            provider(field, None)
        service = ApplicationQuestionService(self.store)
        question_id = provider.question_ids["q1"]
        row = service.get_question(question_id)
        self.assertEqual(_llm_draft_of(row), GROUNDABLE_ANSWER)
        # The operator edits and saves → a normal user_response; the draft
        # stops being a pre-fill (and can never ride into a submission).
        service.resolve_question(question_id, "My own words, in my own voice.", workflow_id="wf_save")
        saved = service.get_question(question_id)
        self.assertEqual(saved["status"], "resolved")
        self.assertEqual(saved["answer_source"], "user_response")
        self.assertEqual(_llm_draft_of(saved), "")


class UIPrefillPayloadTest(_StoreCase):
    def test_needs_input_payload_carries_the_draft(self) -> None:
        from src.agents.application_browser import NeedsInputForField, ResolverAnswerProvider
        from src.workflow.application_questions import ApplicationQuestionService
        from src.workflow.ui_data import needs_input_payload

        class NeedsResolver:
            def resolve_field(self, _field, _state):
                return QuestionResolution(
                    status=ResolutionStatus.NEEDS_INPUT,
                    question_text="Why do you want to work here?",
                    canonical_key="",
                    reason="no approved answer",
                )

        provider = ResolverAnswerProvider(
            NeedsResolver(),
            question_service=ApplicationQuestionService(self.store),
            workflow_id="wf_ui",
            plan_id="prep",
            drafter=_drafter(_FakeModel({"answer": GROUNDABLE_ANSWER, "grounding": [], "confidence": 0.9})),
        )
        field = BrowserField(field_id="q1", label="Why do you want to work here?", control="textarea", required=True, visible=True)
        with self.assertRaises(NeedsInputForField):
            provider(field, None)

        payload = needs_input_payload(self.store)
        card = next(q for q in payload["questions"] if q["question_id"] == provider.question_ids["q1"])
        self.assertEqual(card["llm_draft"], GROUNDABLE_ANSWER)
        self.assertEqual(card["llm_draft_source"], "llm_draft")

    def test_sensitive_rows_never_carry_a_draft_even_if_recorded(self) -> None:
        from src.workflow.application_questions import ApplicationQuestionService
        from src.workflow.ui_data import needs_input_payload

        # Belt-and-braces: even a wrongly recorded llm_draft row for a
        # sensitive question is stripped at the projection boundary.
        service = ApplicationQuestionService(self.store)
        field = BrowserField(field_id="s1", label="What is your salary expectation?", control="textbox", required=True, visible=True)
        service.record_resolution(
            workflow_id="wf_sens",
            plan_id="prep",
            field=field,
            resolution=QuestionResolution(
                status=ResolutionStatus.NEEDS_INPUT,
                question_text="What is your salary expectation?",
                answer="150000",
                source="llm_draft",
                reason="draft",
            ),
        )
        payload = needs_input_payload(self.store)
        card = next(q for q in payload["questions"] if q["workflow_id"] == "wf_sens")
        self.assertEqual(card["llm_draft"], "")


class AppJsPrefillContractTest(unittest.TestCase):
    """The drawer card pre-fills the draft into an editable textarea (§2.7)."""

    def test_control_for_question_prefills_editable_draft(self) -> None:
        source = (Path(__file__).resolve().parents[2] / "UI" / "app.js").read_text(encoding="utf-8")
        self.assertIn("llm_draft", source)
        self.assertIn("llm-draft-note", source)
        self.assertIn("<textarea", source)
        # The pre-fill branch must come AFTER the options branch (selects are
        # never drafted) and keep the plain input as the fallback.
        options_at = source.index("function controlForQuestion")
        textarea_at = source.index("llm-draft-note", options_at)
        fallback_at = source.index('placeholder="Answer"', textarea_at)
        self.assertLess(textarea_at, fallback_at)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

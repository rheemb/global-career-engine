"""W23g — durable human answers must survive the run that consumes them.

Live GE evidence (wf_bc542ca5..., Rehearsal B form-walk): after the operator
answered City / Postal Code, the SAME preparation run that *used* the answer
re-recorded the fill through ``record_resolution`` — whose
``QuestionResolution.source`` defaults to ``candidate_profile`` — relabeling
``answer_source`` away from ``user_response``. The next run's
``_with_human_answers`` then skipped the row (source filter), the resolver
re-raised the field, the reopen-guard no longer protected the row, and the
run stopped with ``unknown application questions require human input`` while
the needs panel showed ZERO open questions (04:18 deadlock).

Second half of the same defect: questions with NO canonical mapping
(address lines, middle name, how-did-you-hear) can never travel through the
canonical-keyed merge at all — their durable human answers must reach the
provider keyed by question text, or every run re-raises them forever.

Red-first contracts asserted here:
- a resolved question whose ``answer_source`` was relabelled
  (``candidate_profile``) still merges into the profile when a durable
  ``human_application_answers`` row exists (the table is append-only truth);
- a human-answered question with empty canonical reaches the provider chain
  *before* the resolver can raise (new ``_HumanAnswerProvider`` seam);
- the seam delegates unanswered fields to the base provider untouched
  (honest needs stay the floor — G16 password path unaffected).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from db.workflow_store import WorkflowStore
from src.agents.application_browser import NeedsInputForField
from src.workflow.application_preparation import ApplicationPreparationService
from src.workflow.browser_models import BrowserField, PageState
from src.workflow.domain import (
    ExecutionMode,
    InitiatorSource,
    TargetCountry,
    WorkflowInitiator,
    WorkflowState,
)


def _store() -> WorkflowStore:
    tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    store = WorkflowStore(Path(tmp.name) / "state.sqlite")
    store._tmp = tmp  # keep alive for the test lifetime
    return store


def _workflow(workflow_id: str, store: WorkflowStore) -> None:
    from src.workflow.domain import (
        JDExtractionContent,
        JDExtractionMethod,
        JDExtractionResult,
        JDExtractionSource,
        JDExtractionStatus,
        WorkflowStatus,
    )

    workflow = WorkflowState(
        workflow_id=workflow_id,
        thread_id=workflow_id,
        execution_mode=ExecutionMode.AUTONOMOUS,
        target_country=TargetCountry.US,
        destination_country_code="US",
        initiator=WorkflowInitiator(source=InitiatorSource.TELEGRAM_URL),
        job_id=f"job-{workflow_id}",
        job_revision_id=f"job-{workflow_id}:1",
        application_case_id=f"case-{workflow_id}",
    )
    workflow.jd = JDExtractionResult(
        status=JDExtractionStatus.SUCCESS,
        source=JDExtractionSource(original_url="https://jobs.example.com/apply"),
        content=JDExtractionContent(title="Data Engineer", company="Acme", plain_text="Python, SQL"),
        method=JDExtractionMethod.JSON_LD,
    )
    workflow.status = WorkflowStatus.RUNNING
    store.ensure_case(workflow)
    store.save_checkpoint(workflow_id, workflow_id, {"workflow": workflow, "node_trace": [], "route": "__end__"}, command_id="w23g-test")


def _seed_question(store, *, qid, workflow_id, question, canonical, answer_source, status="resolved", answer_value=None) -> None:
    now = "2026-10-03T04:00:00+00:00"
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO application_questions "
            "(question_id, plan_id, workflow_id, question, kind, status, created_at, "
            " browser_field_id, canonical_key, resolution_status, answer_source, "
            " answer_value_json, required, control, options_json, resolved_at, updated_at) "
            "VALUES (?, 'prep', ?, ?, 'application_question', ?, ?, "
            " 'f1', ?, 'RESOLVED', ?, ?, 1, 'textbox', '[]', ?, ?)",
            (qid, workflow_id, question, status, now, canonical, answer_source,
             json.dumps(answer_value) if answer_value is not None else '""', now, now),
        )
        if status == "resolved":
            conn.execute(
                "INSERT INTO human_application_answers "
                "(answer_id, question_id, workflow_id, value_json, actor_id, save_for_future, created_at) "
                "VALUES (?, ?, ?, ?, 'human', 0, ?)",
                (f"hans_{qid}", qid, workflow_id, json.dumps(answer_value if answer_value is not None else ""), now),
            )


def _field(label: str) -> BrowserField:
    return BrowserField(
        field_id="f1", label=label, control="textbox", required=True,
        disabled=False, readonly=False, visible=True, value=None,
        checked=False, options=[], frame="main", invalid=False,
    )


def _state() -> PageState:
    return PageState(url="https://acme.wd5.myworkdayjobs.com/x", headings=[],
                     buttons=[], submit_buttons=[], blockers=[], fingerprint="fp1")


class RelabelledHumanAnswerMergeTest(unittest.TestCase):
    def test_relabelled_answer_still_merges_from_durable_row(self) -> None:
        store = _store()
        _workflow("wf-h1", store)
        _seed_question(
            store, qid="aq_city", workflow_id="wf-h1", question="City*",
            canonical="city", answer_source="candidate_profile",  # the relabel
            answer_value="Chandler",
        )
        service = ApplicationPreparationService(
            store, bridge_factory=lambda _wf: None, profile_provider=lambda _wf: None, notify=False,
        )
        from src.workflow.domain import CandidateProfile

        profile = CandidateProfile(full_name="Morgan Example", profile_id="prof-h1")
        merged = service._with_human_answers(
            profile, "wf-h1", workflow_hint=type("W", (), {"destination_country_code": "US"})(),
        )
        # RED pre-fix: the answer_source == 'user_response' filter drops the
        # relabelled row -> city missing -> resolver re-raises next run.
        self.assertEqual(merged.approved_application_answers.get("city"), "Chandler")


class HumanAnswerForUnmappableQuestionTest(unittest.TestCase):
    def test_uploads_never_inherit_a_text_answer_even_with_a_bad_or_empty_label(self) -> None:
        # Job Board is deliberately the OLD wrong workflow answer from the
        # live failure, not the current approved recruiting source (LinkedIn).
        from src.workflow.application_preparation import _HumanAnswerProvider
        store = _store()
        _workflow('wf-upload', store)
        _seed_question(store, qid='aq-source', workflow_id='wf-upload',
                       question='How Did You Hear About Us?*', canonical='how_heard',
                       answer_source='user_response', answer_value='Job Board')
        provider = _HumanAnswerProvider(lambda field, state: 'approved-resume.pdf', store, 'wf-upload')
        for label in ('', 'How Did You Hear About Us?*'):
            with self.subTest(label=label):
                field = _field(label).model_copy(update={'control': 'file_upload'})
                self.assertEqual(provider(field, _state()), 'approved-resume.pdf')

    def test_latest_human_correction_wins_over_an_older_resolved_source_card(self) -> None:
        from src.workflow.application_preparation import _HumanAnswerProvider
        store = _store()
        _workflow('wf-source-corrected', store)
        for qid, value, stamp in (
            ('aq-a-old', 'Job Board', '2026-10-17T04:00:00+00:00'),
            ('aq-z-new', 'LinkedIn', '2026-10-18T04:00:00+00:00'),
        ):
            _seed_question(store, qid=qid, workflow_id='wf-source-corrected',
                           question='How Did You Hear About Us?*', canonical='how_heard',
                           answer_source='user_response', answer_value=value)
            with store.transaction() as conn:
                conn.execute('UPDATE human_application_answers SET created_at=? WHERE question_id=?', (stamp, qid))
        provider = _HumanAnswerProvider(lambda field, state: 'fallback', store, 'wf-source-corrected')
        self.assertEqual(provider(_field('How Did You Hear About Us?*'), _state()), 'LinkedIn')
        from src.workflow.domain import CandidateProfile
        service = ApplicationPreparationService(store, bridge_factory=lambda _: None, notify=False)
        merged = service._with_human_answers(CandidateProfile(profile_id='candidate'), 'wf-source-corrected')
        self.assertEqual(merged.approved_application_answers['how_heard'], 'LinkedIn')
        with store.transaction() as conn:
            conn.execute('UPDATE application_questions SET created_at=? WHERE question_id=?',
                         ('2026-10-19T04:00:00+00:00', 'aq-a-old'))
        provider = _HumanAnswerProvider(lambda field, state: 'fallback', store, 'wf-source-corrected')
        self.assertEqual(provider(_field('How Did You Hear About Us?*'), _state()), 'LinkedIn')
        with store.transaction() as conn:
            history = conn.execute('SELECT value_json FROM human_application_answers WHERE workflow_id=?',
                                   ('wf-source-corrected',)).fetchall()
        self.assertCountEqual([json.loads(row['value_json']) for row in history], ['Job Board', 'LinkedIn'])
        merged = service._with_human_answers(CandidateProfile(profile_id='candidate'), 'wf-source-corrected')
        self.assertEqual(merged.approved_application_answers['how_heard'], 'LinkedIn')

    def test_answer_service_correction_supersedes_only_same_field_and_keeps_history(self) -> None:
        from src.workflow.application_questions import ApplicationQuestionService
        from src.agents.answer_resolver import QuestionResolution, ResolutionStatus
        store = _store()
        _workflow('wf-correct-source', store)
        service = ApplicationQuestionService(store)
        field = _field('How Did You Hear About Us?*')
        def mismatch(value):
            return QuestionResolution(status=ResolutionStatus.NEEDS_INPUT, question_text=field.label,
                                      canonical_key='how_heard', mismatch=True, options_complete=False,
                                      expected_answer=value)
        old = service.record_resolution(workflow_id='wf-correct-source', plan_id='prep', field=field,
                                        resolution=mismatch('LinkedIn'))
        service.resolve_question(old, 'Job Board')  # historical mistaken mapping
        new = service.record_resolution(workflow_id='wf-correct-source', plan_id='prep', field=field,
                                        resolution=mismatch('Job Board'))
        other = service.record_resolution(workflow_id='wf-correct-source', plan_id='prep',
            field=field.model_copy(update={'name': 'another-source'}), resolution=mismatch('LinkedIn'))
        service.resolve_question(new, 'LinkedIn', expected_options_hash=service.get_question(new)['options_hash'])
        self.assertNotEqual(old, new)
        self.assertEqual(service.get_question(old)['status'], 'superseded')
        self.assertEqual(service.get_question(new)['status'], 'resolved')
        self.assertEqual(service.get_question(other)['status'], 'needs_input')
        self.assertEqual(json.loads(service._human_answer(old)['value_json']), 'Job Board')
        self.assertEqual(json.loads(service._human_answer(new)['value_json']), 'LinkedIn')

    def test_empty_question_does_not_prefix_match_every_saved_answer(self) -> None:
        from src.workflow.application_preparation import _HumanAnswerProvider
        store = _store()
        _workflow('wf-empty', store)
        _seed_question(store, qid='aq-source', workflow_id='wf-empty',
                       question='How Did You Hear About Us?*', canonical='how_heard',
                       answer_source='user_response', answer_value='Job Board')
        provider = _HumanAnswerProvider(lambda field, state: 'fallback', store, 'wf-empty')
        self.assertEqual(provider(_field(''), _state()), 'fallback')

    def test_matching_half_a_question_is_not_same_question_memory(self) -> None:
        from src.workflow.application_preparation import _HumanAnswerProvider
        store = _store()
        _workflow('wf-prefix', store)
        _seed_question(store, qid='aq-source', workflow_id='wf-prefix',
                       question='How did you hear about us?', canonical='how_heard',
                       answer_source='user_response', answer_value='Job Board')
        provider = _HumanAnswerProvider(lambda field, state: 'fallback', store, 'wf-prefix')
        self.assertEqual(provider(_field('How did you hear about our accessibility policy?'), _state()), 'fallback')

    def test_complete_first_sentence_can_match_its_extended_question(self) -> None:
        from src.workflow.application_preparation import _HumanAnswerProvider
        from src.workflow.browser_models import OptionItem
        store = _store()
        _workflow('wf-prefix-ok', store)
        question = 'Do you confirm you meet the stated export requirements?'
        _seed_question(store, qid='aq-export', workflow_id='wf-prefix-ok', question=question,
                       canonical='', answer_source='user_response', answer_value='Yes')
        provider = _HumanAnswerProvider(lambda field, state: 'fallback', store, 'wf-prefix-ok')
        field = _field(question + ' Please review the following definitions.').model_copy(update={
            'control': 'radio', 'options': [OptionItem(label=x, value=x) for x in ('Yes', 'No')],
        })
        self.assertEqual(provider(field, _state()), 'Yes')

    def test_explicit_exact_question_memory_crosses_workflows_but_not_consent(self) -> None:
        store = _store()
        _workflow('wf-original', store)
        _workflow('wf-new', store)
        _seed_question(store, qid='aq_hear', workflow_id='wf-original', question='How did you hear about us?',
                       canonical='', answer_source='user_response', answer_value='Company careers website')
        _seed_question(store, qid='aq_consent', workflow_id='wf-original', question='I agree to the terms and conditions',
                       canonical='', answer_source='user_response', answer_value='Yes')
        with store.transaction() as conn:
            conn.execute("UPDATE human_application_answers SET save_for_future = 1 WHERE workflow_id = 'wf-original'")
        from src.workflow.application_preparation import _HumanAnswerProvider

        provider = _HumanAnswerProvider(lambda f, s: 'fallback', store, 'wf-new')
        self.assertEqual(provider(_field('How did you hear about us?'), _state()), 'Company careers website')
        self.assertEqual(provider(_field('What brought you here?'), _state()), 'fallback')
        self.assertEqual(provider(_field('I agree to the terms and conditions'), _state()), 'fallback')

    def test_seam_answers_by_question_text_before_resolver_raises(self) -> None:
        store = _store()
        _workflow("wf-h2", store)
        _seed_question(
            store, qid="aq_hear", workflow_id="wf-h2",
            question="How Did You Hear About Us?*", canonical="",
            answer_source="user_response", answer_value="GE Aerospace careers site",
        )
        from src.workflow.application_preparation import _HumanAnswerProvider

        def _base(field, state):
            raise NeedsInputForField(field, "no approved answer for field: " + field.label)

        provider = _HumanAnswerProvider(_base, store, "wf-h2")
        # RED pre-fix: ImportError (seam does not exist) or the base raises.
        answer = provider(_field("How Did You Hear About Us?*"), _state())
        self.assertEqual(answer, "GE Aerospace careers site")

    def test_unanswered_fields_still_delegate_to_the_base_provider(self) -> None:
        store = _store()
        _workflow("wf-h3", store)
        from src.workflow.application_preparation import _HumanAnswerProvider

        seen = {}

        def _base(field, state):
            seen["called"] = True
            raise NeedsInputForField(field, "no approved answer for field: " + field.label)

        provider = _HumanAnswerProvider(_base, store, "wf-h3")
        with self.assertRaises(NeedsInputForField):
            provider(_field("Favorite IDE?"), _state())
        self.assertTrue(seen.get("called"), "base provider must stay the floor")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

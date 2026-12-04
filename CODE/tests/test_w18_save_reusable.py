"""W18 "answered once, forever" tests — default-safe reusable answers.

Covers the W18 stage file (plan 11 §1.4 v0.5 rung 2):

- ``reusable_answer_policy``: the single reuse policy — demographic keys are
  explicit, unchecked opt-in; other sensitive keys are also opt-in
  only; mapped non-sensitive keys default to remembering; unmapped questions
  no default.
- ``resolve_question``: the default-checked save lands a durable
  ``user_response`` vault row (W5/G11 path, now actually exercised); a
  demographic save intent is honored only for a human response and never
  default-checked or seeded.
- ``mark_saved_for_future``: the explicit Telegram "Save for future" action
  now writes the SAME durable vault row the web UI's resolve-time save writes
  (control-plane parity), including an explicitly saved demographic choice.
- UI payloads: ``needs_input_payload`` and ``application_payload`` project
  ``save_policy`` so the UI never guesses which keys are sensitive.

All hermetic: temp stores, real ApplicationQuestionService rows, no browser,
no network. Answer values are never echoed by ``mark_saved_for_future``.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.agents.answer_resolver import (
    AnswerResolver,
    QuestionResolution,
    ResolutionStatus,
    reusable_answer_policy,
)
from src.agents.answer_vault import VaultAnswer, VaultError, list_vault_rows, save_vault_answers
from src.workflow.application_questions import (
    ApplicationQuestionError,
    ApplicationQuestionService,
)
from src.workflow.approval_service import ApprovalService
from src.workflow.browser_models import BrowserField, OptionItem
from src.db.workflow_store import WorkflowStore
from src.workflow.domain import CandidateProfile, WorkflowStatus
from src.workflow import ui_data


def _workflow(store: WorkflowStore, workflow_id: str, *, status: WorkflowStatus = WorkflowStatus.PDF_GENERATED) -> None:
    from src.workflow.domain import (
        ExecutionMode,
        InitiatorSource,
        JDExtractionContent,
        JDExtractionMethod,
        JDExtractionResult,
        JDExtractionSource,
        JDExtractionStatus,
        TargetCountry,
        WorkflowInitiator,
        WorkflowState,
    )

    workflow = WorkflowState(
        workflow_id=workflow_id,
        execution_mode=ExecutionMode.UI,
        target_country=TargetCountry.US,
        destination_country_code="US",
        initiator=WorkflowInitiator(source=InitiatorSource.UI, actor_id="test"),
        job_id="job-1",
        job_revision_id="job-1-1",
        status=status,
        jd=JDExtractionResult(
            status=JDExtractionStatus.SUCCESS,
            method=JDExtractionMethod.MANUAL,
            source=JDExtractionSource(original_url="https://jobs.ashbyhq.com/acme/123", ats="ashby"),
            content=JDExtractionContent(title="Data Engineer", company="Acme", plain_text="Build pipelines."),
        ),
    )
    store.ensure_case(workflow)


def _browser_field(fid: str, label: str, control: str = "textbox", *, options: tuple[str, ...] = ()) -> BrowserField:
    return BrowserField(
        field_id=fid,
        label=label,
        control=control,
        required=True,
        options=[OptionItem(label=o, value=o) for o in options],
    )


def _seed_needs_input(
    store: WorkflowStore,
    workflow_id: str,
    fid: str,
    label: str,
    *,
    canonical_key: str,
    control: str = "textbox",
    options: tuple[str, ...] = (),
) -> str:
    return ApplicationQuestionService(store).record_resolution(
        workflow_id=workflow_id,
        plan_id="prep",
        field=_browser_field(fid, label, control, options=options),
        resolution=QuestionResolution(
            status=ResolutionStatus.NEEDS_INPUT,
            question_text=label,
            canonical_key=canonical_key,
            source="resolver",
            reason="no approved reusable answer exists",
            options=list(options),
        ),
    )


class _StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "s.sqlite")
        self.service = ApplicationQuestionService(self.store)
        self.approvals = ApprovalService(self.store)

    def _vault_keys(self) -> set[str]:
        return {str(row.get("canonical_key") or "") for row in list_vault_rows(self.store)}

    def _human_flag(self, question_id: str) -> int:
        with self.store.transaction() as conn:
            row = conn.execute(
                "SELECT save_for_future FROM human_application_answers WHERE question_id = ?",
                (question_id,),
            ).fetchone()
        return int(row["save_for_future"]) if row else 0


class ReusableAnswerPolicyTests(unittest.TestCase):
    def test_policy_matrix(self) -> None:
        demographic = reusable_answer_policy("gender")
        self.assertEqual(
            (demographic["allow_save"], demographic["default_save"], demographic["sensitive"]),
            (True, False, True),
        )
        self.assertTrue(demographic["note"])

        sensitive = reusable_answer_policy("future_sponsorship")
        self.assertEqual(
            (sensitive["allow_save"], sensitive["default_save"], sensitive["sensitive"]),
            (True, False, True),
        )
        self.assertTrue(sensitive["note"])

        mapped = reusable_answer_policy("email")
        self.assertEqual(
            (mapped["allow_save"], mapped["default_save"], mapped["sensitive"]),
            (True, True, False),
        )
        self.assertEqual(mapped["note"], "")

        unmapped = reusable_answer_policy("")
        self.assertEqual(
            (unmapped["allow_save"], unmapped["default_save"], unmapped["sensitive"]),
            (True, False, False),
        )
        self.assertTrue(unmapped["note"])


class ResolveQuestionSaveTests(_StoreCase):
    def test_demographic_vault_reused_only_on_exact_available_option(self) -> None:
        save_vault_answers(self.store, [VaultAnswer(canonical_key='race_ethnicity', answer='Asian (United States of America)', source='user_response')])
        resolver = AnswerResolver(CandidateProfile(full_name='Example Applicant'), store=self.store)

        def field(options):
            return BrowserField(field_id='race', label='Race / Ethnicity', control='combobox',
                                required=True, visible=True, options=[OptionItem(value=x, label=x) for x in options])

        matching = resolver.resolve_field(field(['Asian (United States of America)', 'Wish not to disclose']))
        self.assertEqual(matching.status, ResolutionStatus.RESOLVED)
        self.assertEqual(matching.source, 'vault')
        self.assertEqual(resolver.resolve_field(field(['Asian (Not Hispanic or Latino)', 'Other'])).status, ResolutionStatus.NEEDS_INPUT)
        self.assertEqual(resolver.resolve_field(field([])).status, ResolutionStatus.NEEDS_INPUT)

    def test_demographic_cannot_be_seeded_without_human_response(self) -> None:
        with self.assertRaises(VaultError):
            save_vault_answers(self.store, [VaultAnswer(canonical_key='gender', answer='Male', source='profile_seed')])

    def test_ui_confirmed_mapping_promotes_unmapped_choice_for_future_jobs(self) -> None:
        _workflow(self.store, 'wf_w18_confirm')
        qid = _seed_needs_input(self.store, 'wf_w18_confirm', 'f_veteran', 'Military status?', canonical_key='',
                                control='combobox', options=('I AM NOT A VETERAN', 'Wish not to disclose'))
        card = next(q for q in ui_data.needs_input_payload(self.store)['questions'] if q.get('question_id') == qid)
        self.assertIn('veteran_status', [choice['key'] for choice in card['mapping_choices']])
        self.service.resolve_question(qid, 'I AM NOT A VETERAN', workflow_id='wf_w18_confirm',
                                      canonical_key='veteran_status', save_for_future_use=True)
        self.assertEqual(self.service.get_question(qid)['canonical_key'], 'veteran_status')
        self.assertEqual(self._vault_keys() & {'veteran_status'}, {'veteran_status'})

    def test_default_save_lands_durable_vault_row(self) -> None:
        _workflow(self.store, "wf_w18_1")
        qid = _seed_needs_input(self.store, "wf_w18_1", "f_email", "What is your email?", canonical_key="email")
        # Default-checked UI: save_for_future_use arrives True with the answer.
        result = self.service.resolve_question(
            qid, "me@example.com", workflow_id="wf_w18_1", save_for_future_use=True
        )
        self.assertEqual(result["status"], "resolved")
        rows = [row for row in list_vault_rows(self.store) if row.get("canonical_key") == "email"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["answer"], "me@example.com")
        self.assertEqual(rows[0]["source"], "user_response")
        self.assertEqual(self._human_flag(qid), 1)

    def test_demographic_requires_explicit_save_intent(self) -> None:
        _workflow(self.store, "wf_w18_2")
        qid = _seed_needs_input(self.store, "wf_w18_2", "f_gender", "What is your gender?", canonical_key="gender")
        # Explicit owner answer + unchecked-by-default reuse control.
        result = self.service.resolve_question(
            qid, "Female", workflow_id="wf_w18_2", save_for_future_use=True
        )
        self.assertEqual(result["status"], "resolved")
        self.assertEqual(self._human_flag(qid), 1)
        self.assertEqual(self._vault_keys() & {"gender"}, {"gender"})

    def test_sensitive_opt_in_still_saves(self) -> None:
        _workflow(self.store, "wf_w18_3")
        qid = _seed_needs_input(
            self.store, "wf_w18_3", "f_sp", "Will you now or in the future require sponsorship?",
            canonical_key="future_sponsorship", control="select", options=("Yes", "No"),
        )
        result = self.service.resolve_question(
            qid, "No", workflow_id="wf_w18_3", save_for_future_use=True
        )
        self.assertEqual(result["status"], "resolved")
        self.assertEqual(self._vault_keys() & {"future_sponsorship"}, {"future_sponsorship"})

    def test_no_save_flag_writes_no_vault_row(self) -> None:
        _workflow(self.store, "wf_w18_4")
        qid = _seed_needs_input(self.store, "wf_w18_4", "f_email2", "What is your email?", canonical_key="email")
        self.service.resolve_question(qid, "me@example.com", workflow_id="wf_w18_4", save_for_future_use=False)
        self.assertEqual(self._vault_keys() & {"email"}, set())
        self.assertEqual(self._human_flag(qid), 0)


class MarkSavedForFutureTests(_StoreCase):
    def test_explicit_save_writes_vault_row(self) -> None:
        _workflow(self.store, "wf_w18_5")
        qid = _seed_needs_input(self.store, "wf_w18_5", "f_city", "Which city are you based in?", canonical_key="city")
        self.service.resolve_question(qid, "Austin", workflow_id="wf_w18_5", save_for_future_use=False)
        self.assertEqual(self._vault_keys() & {"city"}, set())
        result = self.service.mark_saved_for_future(qid, actor_id="t")
        self.assertEqual(result["status"], "saved_for_future")
        self.assertNotIn("value", result)  # the answer value is never echoed
        rows = [row for row in list_vault_rows(self.store) if row.get("canonical_key") == "city"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["answer"], "Austin")
        self.assertEqual(rows[0]["source"], "user_response")

    def test_explicit_save_on_sensitive_key_keeps_parity(self) -> None:
        _workflow(self.store, "wf_w18_6")
        qid = _seed_needs_input(
            self.store, "wf_w18_6", "f_sp2", "What type of sponsorship will you require?",
            canonical_key="sponsorship_type", control="select", options=("H-1B", "Other"),
        )
        self.service.resolve_question(qid, "H-1B", workflow_id="wf_w18_6", save_for_future_use=False)
        result = self.service.mark_saved_for_future(qid, actor_id="t")
        self.assertEqual(result["status"], "saved_for_future")
        self.assertNotIn("value", result)
        self.assertEqual(self._vault_keys() & {"sponsorship_type"}, {"sponsorship_type"})

    def test_explicit_save_allows_human_demographic_choice(self) -> None:
        _workflow(self.store, "wf_w18_7")
        qid = _seed_needs_input(self.store, "wf_w18_7", "f_vet", "Are you a protected veteran?", canonical_key="veteran_status")
        self.service.resolve_question(qid, "No", workflow_id="wf_w18_7", save_for_future_use=False)
        result = self.service.mark_saved_for_future(qid, actor_id="t")
        self.assertEqual(result["status"], "saved_for_future")
        self.assertEqual(self._vault_keys() & {"veteran_status"}, {"veteran_status"})


class SavePolicyProjectionTests(_StoreCase):
    def test_ui_payloads_carry_save_policy(self) -> None:
        _workflow(self.store, "wf_w18_8")
        _seed_needs_input(self.store, "wf_w18_8", "f_email3", "What is your email?", canonical_key="email")
        _seed_needs_input(self.store, "wf_w18_8", "f_gender2", "What is your gender?", canonical_key="gender")

        needs = ui_data.needs_input_payload(self.store)
        by_key = {q["canonical_key"]: q for q in needs["questions"] if q["kind"] == "application_question"}
        self.assertEqual(by_key["email"]["save_policy"]["default_save"], True)
        self.assertEqual(by_key["gender"]["save_policy"]["allow_save"], True)
        self.assertTrue(by_key["gender"]["save_policy"]["note"])
        self.assertEqual(by_key['gender']['save_policy']['default_save'], False)

        app = ui_data.application_payload(self.store, self.approvals, "wf_w18_8")
        pending = {q["canonical_key"]: q for q in app["pending_questions"]}
        self.assertEqual(pending["email"]["save_policy"]["default_save"], True)
        self.assertEqual(pending["gender"]["save_policy"]["default_save"], False)

    def test_save_policy_projection_survives_resolver_import_failure(self) -> None:
        row = {"canonical_key": "email"}
        with mock.patch.dict("sys.modules", {"src.agents.answer_resolver": None}):
            policy = ui_data._save_policy_of(row)
        self.assertEqual(policy["allow_save"], True)
        self.assertEqual(policy["default_save"], False)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

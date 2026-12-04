"""Phase 8C: disclosures, self-identification and the Review boundary.

Offline coverage for S8-C01..C05 over the production provider/service chain
(isolated DBs, synthetic facts, loopback FakeTransport — no live portals):

- active-section classification (reordered/absent/split sections, sidebar
  mentions that must not misclassify the active page);
- explicit-answer policy for demographic/consent/certification questions
  (approved exact choices fill; missing/incompatible decisions stay
  actionable; decline literals work only when offered; signatures never
  derive from a name; SMS consent never crosses applications);
- the authorized 8C walk through disclosures to independently verified
  Review (8B-only default still stops at the boundary);
- conditional reveal/hide, changed options, rejected fills, validation and
  bounded no-progress recovery, zero final-submission clicks.

Browser behaviour of the same seams is covered by WorkdayDisclosureTests in
test_browser_tools_live.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from db.workflow_store import WorkflowStore
from src.agents.answer_resolver import AnswerResolver
from src.agents.application_browser import (
    STATUS_FAILED,
    STATUS_NEEDS_INPUT,
    STATUS_READY,
    ApplicationBrowserAgent,
    NeedsInputForField,
    ResolverAnswerProvider,
)
from src.workflow.application_preparation import _HumanAnswerProvider
from src.workflow.application_questions import ApplicationQuestionService
from src.workflow.browser_bridge import BrowserBridge
from src.workflow.browser_models import BrowserField
from src.workflow.domain import CandidateProfile
from test_application_browser_agent import FakeTransport
from test_step8_phase8b import _dicts, _field, _page

WORKDAY_URL = "https://acme.myworkdayjobs.com/en-US/acme/job/123"


def test_explicit_checkbox_group_answer_projects_only_selected_choices(tmp_path):
    import pytest
    from test_step8_phase8b import _seed_human_question
    store = WorkflowStore(tmp_path / 'choices.sqlite')
    ApplicationQuestionService(store)
    question = 'How should we send updates? (select all that apply)*'
    _seed_human_question(store, qid='contact', workflow_id='wf', question=question,
                         value='Email', control='checkbox', page_context='questions')
    provider = _HumanAnswerProvider(ResolverAnswerProvider(AnswerResolver(_profile(), store=store),
        question_service=ApplicationQuestionService(store), workflow_id='wf', plan_id='prep'), store, 'wf')
    provider.set_page_context('questions')
    choices = [_field(label.lower(), label, 'checkbox', group_label=question, multiple=True,
                     options=[{'label': x, 'value': x} for x in ['Email', 'Phone', 'SMS']])
               for label in ['Email', 'Phone', 'SMS']]
    assert [provider(f, None) for f in choices] == [True, False, False]
    with pytest.raises(NeedsInputForField):
        provider(choices[0].model_copy(update={'options_complete': False}), None)
    with pytest.raises(NeedsInputForField):
        provider(choices[0].model_copy(update={'options': []}), None)
    with pytest.raises(NeedsInputForField):
        provider(choices[0].model_copy(update={'label': 'Different choice'}), None)
    with pytest.raises(NeedsInputForField):
        provider(choices[0].model_copy(update={'options': [choices[0].options[0].model_copy(update={'disabled': True})]}), None)


def test_explicit_standing_receipt_acknowledgment_reuses_across_tenants(tmp_path):
    from src.agents.answer_vault import VaultAnswer, save_vault_answers
    store = WorkflowStore(tmp_path / 'receipt.sqlite')
    save_vault_answers(store, [VaultAnswer(canonical_key='terms_receipt_acknowledgment',
        answer='Yes', source='user_response', source_note='Explicit standing instruction')])
    for workflow_id, country in [('tenant-a', 'US'), ('tenant-b', 'GB')]:
        service = ApplicationQuestionService(store)
        provider = _HumanAnswerProvider(ResolverAnswerProvider(
            AnswerResolver(_profile(), store=store, country_code=country),
            question_service=service, workflow_id=workflow_id, plan_id='prep'), store, workflow_id)
        provider.set_page_context(workflow_id + '-disclosures')
        field = _field('receipt', 'I acknowledge receipt of the terms and conditions.*',
                       'checkbox', required=True, name='acceptTermsAndAgreements')
        assert provider(field, None) == 'Yes'


def test_standing_receipt_does_not_authorize_other_acts_or_signature_sections(tmp_path):
    from src.agents.answer_vault import VaultAnswer, save_vault_answers
    from src.agents.answer_resolver import ResolutionStatus, save_question_mapping
    store = WorkflowStore(tmp_path / 'receipt.sqlite')
    save_vault_answers(store, [VaultAnswer(canonical_key='terms_receipt_acknowledgment', answer='Yes', source='user_response')])
    resolver = AnswerResolver(_profile(), store=store)
    for text in ['I acknowledge and agree to the terms and conditions.',
                 'I acknowledge that all information is accurate.',
                 'I do not acknowledge receipt of the terms and conditions.',
                 'I acknowledge receipt of the terms and conditions and consent to a background check.',
                 'I agree to the terms and conditions.']:
        save_question_mapping(store, text, 'terms_receipt_acknowledgment', user_confirmed=True)
        assert resolver.resolve_field(_field('other', text, 'checkbox')).status is not ResolutionStatus.RESOLVED
    signing = _field('sign', 'I acknowledge receipt of the terms and conditions.', 'checkbox', section='Electronic Signature')
    assert resolver.resolve_field(signing).status is not ResolutionStatus.RESOLVED
    mixed = _field('mixed', 'I agree to the terms and conditions.', 'checkbox',
                   group_label='I acknowledge receipt of the terms and conditions.')
    assert resolver.resolve_field(mixed).status is not ResolutionStatus.RESOLVED


def test_receipt_standing_answer_requires_explicit_human_vault_source(tmp_path):
    import pytest
    from src.agents.answer_vault import VaultAnswer, VaultError, save_vault_answers, vault_seed_rows
    from src.agents.answer_resolver import ResolutionStatus, reusable_answer_policy
    store = WorkflowStore(tmp_path / 'receipt.sqlite')
    field = _field('receipt', 'I acknowledge receipt of the terms and conditions.', 'checkbox')
    assert AnswerResolver(_profile(terms_receipt_acknowledgment='Yes'), store=store).resolve_field(field).status is not ResolutionStatus.RESOLVED
    with pytest.raises(VaultError):
        save_vault_answers(store, [VaultAnswer(canonical_key='terms_receipt_acknowledgment', answer='Yes', source='country_seed')])
    assert not [r for r in vault_seed_rows(country_answers={'terms_receipt_acknowledgment': 'Yes'})
                if r.canonical_key == 'terms_receipt_acknowledgment']
    assert reusable_answer_policy('terms_receipt_acknowledgment')['default_save'] is False


def test_saved_receipt_answer_cannot_prefix_replay_into_an_additional_act(tmp_path):
    import pytest
    from test_step8_phase8b import _seed_human_question
    store = WorkflowStore(tmp_path / 'receipt.sqlite')
    service = ApplicationQuestionService(store)
    text = 'I acknowledge receipt of the terms and conditions.'
    _seed_human_question(store, qid='receipt', workflow_id='wf', question=text,
                         control='checkbox', value='Yes', page_context='disclosures')
    provider = _HumanAnswerProvider(ResolverAnswerProvider(AnswerResolver(_profile(), store=store),
        question_service=service, workflow_id='wf', plan_id='prep'), store, 'wf')
    provider.set_page_context('disclosures')
    assert provider(_field('receipt', text, 'checkbox'), None) == 'Yes'
    for field in [_field('mixed', 'I agree to the terms and conditions.', 'checkbox', group_label=text),
                  _field('sign', text, 'checkbox', section='Electronic Signature')]:
        with pytest.raises(NeedsInputForField):
            provider(field, None)

RACE_OPTIONS = ["Asian", "Black or African American", "White"]
GENDER_OPTIONS = ["Male", "Female", "Prefer not to answer"]
VETERAN_OPTIONS = ["Yes", "No", "Prefer not to answer"]
DISABILITY_OPTIONS = ["Yes", "No", "Prefer not to answer"]


def _radio(fid: str, label: str, options: list[str], **extra: Any) -> BrowserField:
    extra.setdefault("required", True)
    return _field(
        fid, label, "radio",
        options=[{"value": o, "label": o} for o in options],
        **extra,
    )


def _profile(**answers: Any) -> CandidateProfile:
    return CandidateProfile(
        profile_id="prof-8c",
        full_name="Alex Doe",
        approved_application_answers=dict(answers),
    )


def _vault(store: Any, key: str, answer: str, *, profile_id: str = "prof-8c") -> None:
    from src.agents.answer_vault import VaultAnswer, save_vault_answers

    save_vault_answers(store, [VaultAnswer(
        canonical_key=key, answer=answer, profile_id=profile_id,
        country_code="US", source="user_response",
        user_approved=True, safe_for_auto_use=True,
    )])


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmpdir.cleanup)
        self.store = WorkflowStore(Path(self._tmpdir.name) / "state.sqlite")
        self.service = ApplicationQuestionService(self.store)
        self.workflow_id = "wf-8c"

    def _chain(self, profile: CandidateProfile) -> _HumanAnswerProvider:
        resolver = AnswerResolver(profile, store=self.store, country_code="US")
        base = ResolverAnswerProvider(
            resolver, question_service=self.service,
            workflow_id=self.workflow_id, plan_id="prep",
        )
        return _HumanAnswerProvider(base, self.store, self.workflow_id)

    def _walk(self, pages: list[dict[str, Any]], provider: Any,
              *, disclosures: bool = True, url: str = WORKDAY_URL) -> Any:
        transport = FakeTransport(pages)
        agent = ApplicationBrowserAgent(
            BrowserBridge(transport=transport), provider,
            include_disclosures=disclosures,
        )
        result = agent.prepare(url)
        return result, transport, agent


class SectionClassificationTests(unittest.TestCase):
    """S8-C01/C04: the ACTIVE page decides, never a sidebar mention."""

    def _section(self, headings: list[str], **kwargs: Any) -> str:
        from src.agents.ats_flow import classify_application_section

        return classify_application_section(headings, **kwargs)

    def test_disclosure_titles(self) -> None:
        self.assertEqual(self._section(["Voluntary Disclosures"]), "disclosures")
        self.assertEqual(
            self._section(["Voluntary Self-Identification Questionnaire"]),
            "self_identification",
        )
        self.assertEqual(self._section(["Equal Opportunity"]), "self_identification")

    def test_review_full_phrase(self) -> None:
        self.assertEqual(self._section(["Review Your Application"]), "review")
        self.assertEqual(self._section(["Review and Submit"]), "review")

    def test_sidebar_mentions_do_not_override_the_active_section(self) -> None:
        self.assertEqual(
            self._section(["Application Questions", "Voluntary Disclosures", "Review"]),
            "application_questions",
        )
        self.assertEqual(
            self._section(["Voluntary Disclosures", "Application Questions", "Review"]),
            "disclosures",
        )

    def test_bare_review_needs_a_submit_control_and_nothing_required(self) -> None:
        self.assertEqual(
            self._section(["Application Questions", "Review"], buttons=["Submit Application"],
                          fields=[_field("f1", "Q?", required=True)]),
            "application_questions",
        )
        self.assertEqual(
            self._section(["Review"], buttons=["Submit Application"], fields=[]),
            "review",
        )

    def test_bare_review_beside_a_titled_section_is_never_review(self) -> None:
        # F3 (Phase 8C review): a sidebar Review step beside an active
        # section title is a nav label in either DOM order, however
        # complete the questionnaire is.
        optional = [_field("f1", "Preferred name", required=False)]
        for headings in (["Review", "Application Questions"],
                         ["Application Questions", "Review"]):
            self.assertEqual(
                self._section(headings, buttons=["Submit Application"], fields=optional),
                "application_questions", headings,
            )

    def test_unknown_pages_stay_unknown(self) -> None:
        self.assertEqual(self._section([]), "unknown")
        self.assertEqual(self._section(["My Experience"]), "unknown")

    def test_boundary_follows_the_active_section(self) -> None:
        from src.agents.ats_flow import phase_8c_boundary

        self.assertTrue(phase_8c_boundary(["Voluntary Disclosures"]))
        self.assertFalse(phase_8c_boundary(["Application Questions", "Voluntary Disclosures"]))


class SensitivePolicyTests(_Case):
    """S8-C02/C03: explicit compatible answers only; never invented."""

    def test_approved_demographic_answer_with_exact_choice_resolves(self) -> None:
        _vault(self.store, "race_ethnicity", "Asian")
        provider = self._chain(_profile())
        field = _radio("f1", "What is your race/ethnicity?", RACE_OPTIONS)
        self.assertEqual(provider(field, None), "Asian")

    def test_missing_demographic_answer_stays_actionable(self) -> None:
        provider = self._chain(_profile())
        field = _radio("f1", "Are you a protected veteran?", VETERAN_OPTIONS)
        with self.assertRaises(NeedsInputForField):
            provider(field, None)
        rows = self.service.list_questions(self.workflow_id)
        self.assertEqual(len(rows), 1)
        self.assertIn("veteran", str(rows[0]["question"]).lower())

    def test_approved_decline_works_only_when_offered(self) -> None:
        provider = self._chain(_profile(gender="Prefer not to answer"))
        offered = _radio("f1", "What is your gender?", GENDER_OPTIONS)
        self.assertEqual(provider(offered, None), "Prefer not to answer")
        # A tenant that offers no decline choice cannot receive one.
        narrow = _radio("f2", "What is your gender?", ["Male", "Female"])
        with self.assertRaises(NeedsInputForField):
            provider(narrow, None)

    def test_incompatible_approved_choice_is_never_forced(self) -> None:
        _vault(self.store, "disability_status", "Yes")
        provider = self._chain(_profile())
        field = _radio("f1", "Do you have a disability?", ["No", "Prefer not to answer"])
        with self.assertRaises(NeedsInputForField):
            provider(field, None)

    def test_signature_is_never_derived_from_the_approved_name(self) -> None:
        provider = self._chain(_profile())
        field = _field("f1", "Sign and certify that this application is true and complete", required=True)
        with self.assertRaises(NeedsInputForField):
            provider(field, None)

    def test_sensitive_policy_follows_the_question_onto_application_questions(self) -> None:
        _vault(self.store, "disability_status", "No")
        provider = self._chain(_profile())
        field = _radio("f1", "Do you have a disability?", DISABILITY_OPTIONS)
        # Headings play no role in the answer policy: the question's meaning does.
        self.assertEqual(provider(field, None), "No")

    def test_sms_consent_from_the_vault_never_crosses_applications(self) -> None:
        _vault(self.store, "sms_opt_in", "Yes")
        provider = self._chain(_profile())
        field = _radio("f1", "SMS Opt-in", ["Yes", "No"], required=False)
        with self.assertRaises(NeedsInputForField):
            provider(field, None)

    def test_shared_profile_sms_consent_is_not_an_application_decision(self) -> None:
        # F5 (Phase 8C review): the shared profile value has no application
        # binding, so it answers no workflow by itself — each application
        # needs its own explicit consent decision (human rows for that
        # workflow, which answer through the human provider below).
        provider = self._chain(_profile(sms_opt_in="Yes"))
        field = _radio("f1", "SMS Opt-in", ["Yes", "No"], required=False)
        with self.assertRaises(NeedsInputForField):
            provider(field, None)

    def test_this_workflow_saved_consent_still_answers(self) -> None:
        from src.agents.answer_resolver import QuestionResolution, ResolutionStatus

        provider = self._chain(_profile())
        field = _radio("f1", "SMS Opt-in", ["Yes", "No"], required=False)
        with self.assertRaises(NeedsInputForField):
            provider(field, None)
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
        from src.workflow.application_preparation import _HumanAnswerProvider as _HAP

        fresh = _HAP(lambda f, s: None, self.store, self.workflow_id)
        self.assertEqual(fresh(field, None), "Yes")

    def test_certification_answer_never_crosses_workflows(self) -> None:
        other = WorkflowStore(Path(self._tmpdir.name) / "other.sqlite")
        ApplicationQuestionService(other)
        with other.transaction() as conn:
            conn.execute(
                "INSERT INTO application_questions "
                "(question_id, plan_id, workflow_id, question, kind, status, created_at, "
                " browser_field_id, canonical_key, resolution_status, answer_source, "
                " answer_value_json, required, control, options_json, resolved_at, updated_at, page_context) "
                "VALUES ('aq_cert', 'prep', 'wf-other', 'I certify this application is true', "
                " 'application_question', 'resolved', '2026-10-19T04:00:00+00:00', "
                " 'f1', '', 'RESOLVED', 'user_response', '\"Yes\"', "
                " 1, 'radio', '[]', '2026-10-19T04:00:00+00:00', '2026-10-19T04:00:00+00:00', '')",
            )
            conn.execute(
                "INSERT INTO human_application_answers "
                "(answer_id, question_id, workflow_id, value_json, actor_id, save_for_future, created_at) "
                "VALUES ('hans_cert', 'aq_cert', 'wf-other', '\"Yes\"', 'human', 1, "
                " '2026-10-19T04:00:00+00:00')",
            )
        provider = self._chain(_profile())
        # Same store family, other workflow: swap the provider onto it.
        from src.workflow.application_preparation import _HumanAnswerProvider as _HAP

        foreign = _HAP(lambda f, s: (_ for _ in ()).throw(NeedsInputForField(f)), other, "wf-new")
        field = _radio("f1", "I certify this application is true", ["Yes", "No"])
        with self.assertRaises(NeedsInputForField):
            foreign(field, None)
        _ = provider


class SectionMeaningGuardTests(_Case):
    """F1: section-carried signing meaning blocks before name resolution."""

    def _resolve(self, label: str, *, section: str | None = None,
                 group_label: str | None = None) -> str:
        from src.workflow.browser_models import BrowserField

        provider = self._chain(_profile(first_name="Alex"))
        field = BrowserField(
            field_id="f1", label=label, control="textbox", required=True,
            group_label=group_label, section=section,
        )
        return provider(field, None)

    def test_section_carried_signature_blocks_the_profile_name(self) -> None:
        with self.assertRaises(NeedsInputForField):
            self._resolve("First name", section="Electronic Signature")

    def test_legend_carried_signature_blocks_the_profile_name(self) -> None:
        with self.assertRaises(NeedsInputForField):
            self._resolve("First name", group_label="Electronic Signature")

    def test_personal_section_name_still_resolves(self) -> None:
        self.assertEqual(
            self._resolve("First name", section="Personal Information"), "Alex",
        )

    def test_sign_in_section_does_not_trip_the_signature_guard(self) -> None:
        from src.agents.answer_resolver import _is_signature_text, normalize_question

        self.assertFalse(_is_signature_text(normalize_question("Sign In")))
        provider = self._chain(_profile())
        field = _field("f1", "Email address", required=True)
        object.__setattr__(field, "section", "Sign In")
        with self.assertRaises(NeedsInputForField):
            # No approved email: the need is the missing answer, not a
            # signature block.
            provider(field, None)
        rows = self.service.list_questions(self.workflow_id)
        self.assertTrue(rows)
        self.assertNotIn("signature", str(rows[0].get("reason") or "").lower())


class ReviewValueVerificationTests(_Case):
    """F4: current committed values decide, never filled IDs alone."""

    def _verify(self, current: Any, recorded: str = "Alex") -> tuple[bool, str, bool]:
        from src.agents.application_browser import FilledField

        pages = [
            _page("review", [_field("f1", "First name", required=True, value=current)],
                  headings=["Review Your Application"],
                  buttons=["Submit Application"]),
        ]
        transport = FakeTransport(pages)
        agent = ApplicationBrowserAgent(
            BrowserBridge(transport=transport),
            self._chain(_profile()), include_disclosures=True,
        )
        filled = {"ctx||first name||": FilledField(
            field_id="f1", label="First name", control="textbox", value=recorded,
        )}
        return agent._verify_final_review(filled)

    def test_matching_current_value_verifies(self) -> None:
        ok, _reason, proven = self._verify("Alex")
        self.assertTrue(ok)
        self.assertTrue(proven)

    def test_different_current_value_blocks_review(self) -> None:
        ok, reason, proven = self._verify("Bob")
        self.assertFalse(ok, reason)
        self.assertFalse(proven)
        self.assertIn("First name", reason)


class WorkerScopeWiringTests(_Case):
    """The normal worker stays 8B-only without explicit 8C authorization."""

    def _service(self, **env: str) -> Any:
        import os
        from unittest import mock

        from src.workflow.worker import _application_preparation_from_env

        overlay = {"GCE_ENABLE_APPLICATION_PREP": "1"}
        overlay.update(env)
        with mock.patch.dict(os.environ, overlay, clear=False):
            os.environ.pop("GCE_INCLUDE_DISCLOSURES", None)
            overlay2 = dict(env)
            for key, value in overlay2.items():
                os.environ[key] = value
            with mock.patch(
                "src.workflow.application_preparation.ApplicationPreparationService"
            ) as svc, mock.patch(
                "src.workflow.approval_service.ApprovalService",
            ):
                return svc, _application_preparation_from_env(self.store)

    def test_worker_defaults_to_8b_only(self) -> None:
        svc, _ = self._service()
        _, kwargs = svc.call_args
        self.assertFalse(kwargs.get("include_disclosures"))

    def test_worker_enables_8c_only_through_explicit_env(self) -> None:
        svc, _ = self._service(GCE_INCLUDE_DISCLOSURES="1")
        _, kwargs = svc.call_args
        self.assertTrue(kwargs.get("include_disclosures"))


class DisclosureWalkTests(_Case):
    """S8-C/D: the authorized 8C walk fills disclosures to verified Review."""

    def _disclosure_pages(self, **overrides: Any) -> list[dict[str, Any]]:
        race = _radio("f_race", "What is your race/ethnicity?", RACE_OPTIONS)
        gender = _field(
            "f_gender", "What is your gender?", "select",
            options=[{"value": o, "label": o} for o in GENDER_OPTIONS],
            required=True,
        )
        veteran = _radio("f_vet", "Are you a protected veteran?", VETERAN_OPTIONS)
        disability = _radio("f_dis", "Do you have a disability?", DISABILITY_OPTIONS)
        return [
            _page("q1", [_radio(
                "f_auth", "Are you legally authorized to work in the United States?",
                ["Yes", "No"],
            )]),
            _page("disc", [race, gender, veteran, disability],
                  headings=["Voluntary Disclosures"]),
            _page("review", [], headings=["Review Your Application"],
                  buttons=["Submit Application"]),
        ]

    def _approved_profile(self) -> CandidateProfile:
        return _profile(
            current_work_authorization="Yes",
            gender="Prefer not to answer",
            sms_opt_in="Yes",
        )

    def _seed_vault(self) -> None:
        _vault(self.store, "race_ethnicity", "Asian")
        _vault(self.store, "veteran_status", "No")
        _vault(self.store, "disability_status", "No")

    def test_authorized_walk_fills_disclosures_and_verifies_review(self) -> None:
        self._seed_vault()
        result, transport, agent = self._walk(
            self._disclosure_pages(), self._chain(self._approved_profile()),
        )
        self.assertEqual(result.status, STATUS_READY, result.reason)
        self.assertTrue(result.review_verified, result.reason)
        self.assertIn("review", result.reason.lower())
        self.assertEqual(transport.values.get("f_race"), "Asian", transport.values)
        self.assertEqual(transport.values.get("f_vet"), "No", transport.values)
        self.assertEqual(transport.values.get("f_dis"), "No", transport.values)
        self.assertEqual(transport.values.get("f_gender"), "Prefer not to answer", transport.values)
        self.assertEqual(transport.submit_attempts, 0)
        self.assertFalse(result.submitted)
        self.assertIn("disclosures", agent._sections_seen)
        self.assertIn("review", agent._sections_seen)

    def test_8b_only_walk_still_stops_at_the_boundary(self) -> None:
        self._seed_vault()
        result, transport, _agent = self._walk(
            self._disclosure_pages(), self._chain(self._approved_profile()),
            disclosures=False,
        )
        self.assertEqual(result.status, STATUS_NEEDS_INPUT, result.reason)
        self.assertTrue(result.at_boundary, result.reason)
        self.assertNotIn("f_race", transport.values)
        self.assertEqual(transport.submit_attempts, 0)

    def test_missing_required_decision_blocks_with_actionable_needs(self) -> None:
        _vault(self.store, "race_ethnicity", "Asian")
        result, transport, _agent = self._walk(
            self._disclosure_pages(), self._chain(self._approved_profile()),
        )
        self.assertEqual(result.status, STATUS_NEEDS_INPUT, result.reason)
        self.assertFalse(result.review_verified)
        self.assertEqual(transport.values.get("f_race"), "Asian", transport.values)
        self.assertNotIn("f_vet", transport.values)
        labels = " ".join(n.label for n in result.needs)
        self.assertIn("veteran", labels.lower(), labels)
        self.assertEqual(transport.submit_attempts, 0)

    def test_repeated_yes_no_choices_stay_independent(self) -> None:
        self._seed_vault()
        veteran = _radio("f_vet", "Are you a protected veteran?", ["Yes", "No"])
        disability = _radio("f_dis", "Do you have a disability?", ["Yes", "No"])
        pages = [
            _page("disc", [veteran, disability], headings=["Voluntary Disclosures"]),
            _page("review", [], headings=["Review Your Application"],
                  buttons=["Submit Application"]),
        ]
        result, transport, _agent = self._walk(pages, self._chain(self._approved_profile()))
        self.assertEqual(result.status, STATUS_READY, result.reason)
        # Vault: veteran No, disability No — each question got its own answer.
        self.assertEqual(transport.values.get("f_vet"), "No", transport.values)
        self.assertEqual(transport.values.get("f_dis"), "No", transport.values)
        self.assertEqual(transport.submit_attempts, 0)

    def test_disclosures_absent_walks_questions_to_review(self) -> None:
        pages = [
            _page("q1", [_radio(
                "f_auth", "Are you legally authorized to work in the United States?",
                ["Yes", "No"],
            )]),
            _page("review", [], headings=["Review Your Application"],
                  buttons=["Submit Application"]),
        ]
        result, transport, agent = self._walk(
            pages, self._chain(_profile(current_work_authorization="Yes")),
        )
        self.assertEqual(result.status, STATUS_READY, result.reason)
        self.assertTrue(result.review_verified, result.reason)
        self.assertNotIn("disclosures", agent._sections_seen)
        self.assertEqual(transport.submit_attempts, 0)

    def test_split_disclosure_pages_stay_separate_but_all_fill(self) -> None:
        pages = [
            _page("d1", [_radio("f_race", "What is your race/ethnicity?", RACE_OPTIONS)],
                  headings=["Voluntary Disclosures", "Disclosures 1 of 2"]),
            _page("d2", [_radio("f_vet", "Are you a protected veteran?", VETERAN_OPTIONS)],
                  headings=["Voluntary Disclosures", "Disclosures 2 of 2"]),
            _page("review", [], headings=["Review Your Application"],
                  buttons=["Submit Application"]),
        ]
        _vault(self.store, "race_ethnicity", "Asian")
        _vault(self.store, "veteran_status", "No")
        result, transport, _agent = self._walk(pages, self._chain(_profile()))
        self.assertEqual(result.status, STATUS_READY, result.reason)
        self.assertEqual(transport.values.get("f_race"), "Asian", transport.values)
        self.assertEqual(transport.values.get("f_vet"), "No", transport.values)
        rows = [r for r in self.service.list_questions(self.workflow_id)
                if str(r["status"]) == "resolved"]
        contexts = {str(r["page_context"]) for r in rows}
        self.assertGreaterEqual(len(contexts), 2, contexts)
        self.assertEqual(transport.submit_attempts, 0)

    def test_sidebar_review_with_unfinished_questions_is_not_ready(self) -> None:
        pages = [
            _page("q1", [_radio("f_vet", "Are you a protected veteran?", VETERAN_OPTIONS)],
                  headings=["Application Questions", "Voluntary Disclosures", "Review"],
                  buttons=["Submit Application"]),
        ]
        result, transport, _agent = self._walk(
            pages, self._chain(_profile()), disclosures=True,
        )
        self.assertNotEqual(result.status, STATUS_READY, result.reason)
        self.assertFalse(result.review_verified)
        self.assertEqual(transport.submit_attempts, 0)

    def test_validation_at_review_blocks_readiness(self) -> None:
        pages = [
            _page("review", [], headings=["Review Your Application"],
                  buttons=["Submit Application"],
                  validation=["Disability status is required"]),
        ]
        result, transport, _agent = self._walk(pages, self._chain(_profile()))
        self.assertEqual(result.status, STATUS_NEEDS_INPUT, result.reason)
        self.assertIn("validation", result.reason.lower(), result.reason)
        self.assertFalse(result.review_verified)
        self.assertEqual(transport.submit_attempts, 0)

    def test_changed_options_leave_the_decision_unresolved(self) -> None:
        _vault(self.store, "race_ethnicity", "Asian")
        pages = [
            _page("disc", [_radio("f_race", "What is your race/ethnicity?",
                                  ["White", "Black or African American"])],
                  headings=["Voluntary Disclosures"]),
            _page("review", [], headings=["Review Your Application"],
                  buttons=["Submit Application"]),
        ]
        result, transport, _agent = self._walk(pages, self._chain(_profile()))
        self.assertEqual(result.status, STATUS_NEEDS_INPUT, result.reason)
        self.assertNotIn("f_race", transport.values)
        self.assertEqual(transport.submit_attempts, 0)

    def test_rejected_fill_remains_unresolved(self) -> None:
        _vault(self.store, "race_ethnicity", "Asian")
        pages = [
            _page("disc", [_radio("f_race", "What is your race/ethnicity?", RACE_OPTIONS)],
                  headings=["Voluntary Disclosures"]),
            _page("review", [], headings=["Review Your Application"],
                  buttons=["Submit Application"]),
        ]
        transport = FakeTransport(pages)
        transport.pages[0]["missing_option_for"] = "f_race"
        agent = ApplicationBrowserAgent(
            BrowserBridge(transport=transport),
            self._chain(_profile()), include_disclosures=True,
        )
        result = agent.prepare(WORKDAY_URL)
        self.assertEqual(result.status, STATUS_NEEDS_INPUT, result.reason)
        self.assertNotIn("f_race", transport.values)
        self.assertFalse(result.review_verified)
        self.assertEqual(transport.submit_attempts, 0)


class HideTransport(FakeTransport):
    """Answering the parent hides its entry-visible required child (same page)."""

    def call(self, tool: str, params: dict[str, Any]) -> dict[str, Any]:
        if tool == "answer_field" and params.get("field_id") == "f_parent":
            page = self.pages[self.index]
            page["fields"] = [f for f in page["fields"] if f["field_id"] != "f_child"]
        return super().call(tool, params)


class ConditionalHideTests(_Case):
    """S8-C05: a hidden requirement stops blocking; its history is kept."""

    def test_hidden_conditional_requirement_ceases_blocking(self) -> None:
        child = _field(
            "f_child", "What type of sponsorship will you require?", "select",
            options=[{"value": "H-1B", "label": "H-1B"}], required=True,
        )
        parent = _radio("f_parent", "Will you now or in the future require sponsorship?",
                        ["Yes", "No"])
        pages = [
            _page("disc", [child, parent], headings=["Voluntary Disclosures"]),
            _page("review", [], headings=["Review Your Application"],
                  buttons=["Submit Application"]),
        ]
        transport = HideTransport(pages)
        agent = ApplicationBrowserAgent(
            BrowserBridge(transport=transport),
            self._chain(_profile(future_sponsorship="No")),
            include_disclosures=True,
        )
        result = agent.prepare(WORKDAY_URL)
        self.assertEqual(result.status, STATUS_READY, result.reason)
        self.assertNotIn("f_child", transport.values)
        self.assertEqual(transport.values.get("f_parent"), "No", transport.values)
        # The child's card was retired from the actionable set, but its row
        # stays in history (superseded, never deleted).
        rows = self.service.list_questions(self.workflow_id)
        child_rows = [r for r in rows if "type of sponsorship" in str(r["question"]).lower()]
        self.assertTrue(child_rows, [str(r["question"]) for r in rows])
        self.assertTrue(
            all(str(r["status"]) == "superseded" for r in child_rows),
            [(str(r["question"]), str(r["status"])) for r in child_rows],
        )
        self.assertFalse(
            [n for n in result.needs if "sponsorship will you require" in (n.label or "").lower()],
        )
        self.assertEqual(transport.submit_attempts, 0)


class ReviewPlanTests(_Case):
    """S8-C05: unresolved disclosure requirements block the review plan."""

    def test_required_disclosure_need_blocks_plan_readiness(self) -> None:
        from src.workflow.application_plan_builder import ApplicationPlanBuilder
        from src.workflow.domain import (
            ExecutionMode, InitiatorSource, TargetCountry, WorkflowInitiator, WorkflowState,
        )
        from src.agents.answer_resolver import QuestionResolution, ResolutionStatus

        workflow = WorkflowState(
            workflow_id=self.workflow_id, execution_mode=ExecutionMode.AUTONOMOUS,
            target_country=TargetCountry.US,
            initiator=WorkflowInitiator(source=InitiatorSource.UI),
            job_id="job-8c", job_revision_id="rev-8c",
            application_case_id="case-8c", candidate_profile_version=1,
        )
        self.store.ensure_case(workflow)
        self.service.record_resolution(
            workflow_id=self.workflow_id, plan_id="prep",
            field=_radio("f_vet", "Are you a protected veteran?", VETERAN_OPTIONS),
            context="disclosurectx",
            resolution=QuestionResolution(
                status=ResolutionStatus.NEEDS_INPUT,
                question_text="Are you a protected veteran?",
                canonical_key="veteran_status", reason="no approved decision",
                sensitive=True, options=list(VETERAN_OPTIONS), required=True,
            ),
        )
        resume_path = Path(self._tmpdir.name) / "resume.pdf"
        resume_path.write_bytes(b"%PDF-1.4\n8c\n")
        artifact_id = self.store.record_artifact(
            self.workflow_id, "resume_pdf", digest="sha256:8c", ref=str(resume_path),
        )
        plan = ApplicationPlanBuilder(self.store).build(
            workflow, apply_url="https://jobs.example.com/apply/8c",
            resume_artifact_id=artifact_id, profile=_profile(),
        )
        self.assertTrue(plan.unresolved_questions)
        self.assertIn("veteran", str(plan.unresolved_questions[0]["question"]).lower())


class ServiceScopeTests(_Case):
    """S8-C/D: the preparation service carries the authorized phase scope."""

    def test_phase_scope_defaults_to_8b_only(self) -> None:
        from src.workflow.application_preparation import ApplicationPreparationService

        service = ApplicationPreparationService(
            self.store, bridge_factory=lambda _wf: None, notify=False,
        )
        self.assertFalse(service.include_disclosures)

    def test_authorized_scope_is_explicit(self) -> None:
        from src.workflow.application_preparation import ApplicationPreparationService

        service = ApplicationPreparationService(
            self.store, bridge_factory=lambda _wf: None, notify=False,
            include_disclosures=True,
        )
        self.assertTrue(service.include_disclosures)


if __name__ == "__main__":
    unittest.main()

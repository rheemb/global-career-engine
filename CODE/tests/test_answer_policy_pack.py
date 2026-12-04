"""Phase 1 answer-policy wiring: question-family meaning, country scope, precedence.

Offline only. Classification rules and runtime metadata loading are exercised
with synthetic catalogs. Private fact snapshots never supply applicant answers;
clean checkouts retain their deterministic behavior without a private catalog.
"""

import tempfile
from pathlib import Path

import pytest

from src.agents.answer_resolver import AnswerResolver, ResolutionStatus, canonical_key_for_question
from src.agents.answer_vault import VaultAnswer, save_vault_answers
from src.db.workflow_store import WorkflowStore
from src.workflow.browser_models import BrowserField, OptionItem
from src.workflow.domain import CandidateProfile


def _store() -> WorkflowStore:
    tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    store = WorkflowStore(Path(tmp.name) / "state.sqlite")
    store._tmp = tmp  # keep the directory alive for the test lifetime
    return store


def _radio(question: str, options=("Yes", "No")) -> BrowserField:
    return BrowserField(
        field_id="q", control="radio", label=question, group_label=question,
        options=[OptionItem(label=o, value=o) for o in options],
    )


# --- 1. Equivalent wording maps to the same family -----------------------

@pytest.mark.parametrize("question, key", [
    ("Are you legally authorized to work in the United States?", "current_work_authorization"),
    ("Do you currently have the legal right to work in the location for this role?", "current_work_authorization"),
    ("Do you currently require visa sponsorship?", "current_sponsorship"),
    ("Do you now require sponsorship for employment visa status?", "current_sponsorship"),
    ("Will you require sponsorship in the future?", "future_sponsorship"),
    ("Will you now or in the future require employment visa sponsorship?", "future_sponsorship"),
    ("Are you currently a government official?", "government_connections"),
])
def test_equivalent_question_meanings_map_to_their_family(question, key):
    assert canonical_key_for_question(question)[0] == key


# Families the catalog keeps unapproved (facts_to_collect / workflow_scoped): no canonical key.
@pytest.mark.parametrize("question", [
    "What is your current immigration status?",
    "What type of work authorization do you hold?",
    "Do you currently hold an active security clearance?",
    "Do you consent to AI-assisted role matching?",
    "Do you consent to a background check as part of this process?",
])
def test_unapproved_families_are_never_mapped_to_a_fact(question):
    key, _, source = canonical_key_for_question(question)
    assert key == ""
    assert source in {"sensitive_scope", "purpose_consent"}


# --- 2. Negation, time scope, relationship scope and purpose stay separate ---

@pytest.mark.parametrize("question", [
    "Do you not currently have the legal right to work in the location for this role?",
    "Are you willing to obtain a security clearance?",
    "Have you ever worked for a government agency?",
    "Do your relatives work for a government agency?",
    "Will you in the future have the legal right to work here?",
])
def test_negated_past_relative_or_future_wording_is_not_a_current_fact(question):
    key, _, source = canonical_key_for_question(question)
    assert key not in {"current_work_authorization", "government_connections", "security_clearance"}, (key, source)


def test_future_sponsorship_wording_is_not_current_sponsorship():
    assert canonical_key_for_question("Will you require sponsorship in the future?")[0] == "future_sponsorship"


def test_type_of_sponsorship_stays_on_its_own_family():
    assert canonical_key_for_question("What type of visa sponsorship will you need?")[0] == "sponsorship_type"


def test_immigration_status_is_not_work_authorization():
    assert canonical_key_for_question("What is your current immigration status?")[0] == ""


def test_immediate_family_government_wording_is_not_self_connection():
    key, _, source = canonical_key_for_question("Are you or your immediate family members government officials?")
    assert key == "government_connections"
    assert source == "deterministic"
    key, _, source = canonical_key_for_question("Are you or your family members government officials?")
    assert key == ""
    assert source == "sensitive_scope"


# --- 3. Resolution: vault authority, country scope and consent -----------

def test_profile_wide_immigration_fact_does_not_answer_a_foreign_application():
    store = _store()
    save_vault_answers(store, [VaultAnswer(canonical_key="current_work_authorization", answer="Yes", profile_id="")])
    field = _radio("Are you legally authorized to work in the United States?")
    foreign = AnswerResolver(CandidateProfile(profile_id="candidate"), store=store, country_code="DE").resolve_field(field)
    assert foreign.status is not ResolutionStatus.RESOLVED
    assert foreign.answer in (None, "")


def test_profile_wide_fact_still_answers_the_reviewed_us_application():
    store = _store()
    save_vault_answers(store, [VaultAnswer(canonical_key="current_work_authorization", answer="Yes", profile_id="")])
    field = _radio("Are you legally authorized to work in the United States?")
    result = AnswerResolver(CandidateProfile(profile_id="candidate"), store=store, country_code="US").resolve_field(field)
    assert result.status is ResolutionStatus.RESOLVED
    assert result.answer == "Yes"


def test_country_row_answers_only_its_own_market():
    store = _store()
    save_vault_answers(store, [
        VaultAnswer(canonical_key="current_work_authorization", answer="No", country_code="DE"),
        VaultAnswer(canonical_key="current_work_authorization", answer="Yes", country_code="US"),
    ])
    field = _radio("Are you legally authorized to work in Germany?")
    de = AnswerResolver(CandidateProfile(profile_id="candidate"), store=store, country_code="DE").resolve_field(field)
    gb = AnswerResolver(CandidateProfile(profile_id="candidate"), store=store, country_code="GB").resolve_field(field)
    assert de.answer == "No"
    assert gb.status is not ResolutionStatus.RESOLVED


def test_scoped_vault_row_outranks_approved_profile_fact():
    store = _store()
    save_vault_answers(store, [VaultAnswer(canonical_key="current_sponsorship", answer="No", country_code="US")])
    profile = CandidateProfile(profile_id="candidate", approved_application_answers={"current_sponsorship": "Yes"})
    field = _radio("Do you currently require visa sponsorship?")
    result = AnswerResolver(profile, store=store, country_code="US").resolve_field(field)
    assert result.answer == "No"
    assert result.source == "vault"


def test_purpose_consent_is_never_answered_from_a_standing_fact():
    store = _store()
    save_vault_answers(store, [VaultAnswer(canonical_key="sms_opt_in", answer="Yes", profile_id="")])
    profile = CandidateProfile(profile_id="candidate", approved_application_answers={"sms_opt_in": "Yes"})
    field = _radio("Do you consent to AI-assisted role matching?")
    result = AnswerResolver(profile, store=store, country_code="US").resolve_field(field)
    assert result.status is not ResolutionStatus.RESOLVED


def test_purpose_consent_is_collected_as_needs_input_not_ambiguous():
    field = _radio("This role requires a background check. Do you consent?")
    result = AnswerResolver(CandidateProfile(profile_id="candidate"), country_code="US").resolve_field(field)
    assert result.status is ResolutionStatus.NEEDS_INPUT


def test_missing_fact_is_not_guessed():
    # Family-bound facts stay unresolved (AMBIGUOUS from the sensitive_scope branch) rather than guessed.
    field = _radio("Do you currently hold an active security clearance?")
    result = AnswerResolver(CandidateProfile(profile_id="candidate"), country_code="US").resolve_field(field)
    assert result.status is not ResolutionStatus.RESOLVED
    assert result.answer in (None, "")


def test_country_catalog_activates_metadata_but_cannot_supply_or_override_facts(tmp_path,monkeypatch):
    from src.agents.answer_policy_pack import load_runtime_policy,choice_resolver_enabled
    catalog=tmp_path/'policy.yaml'
    catalog.write_text('version: 1\ncountry_code: US\ncatalog_may_override_live_sources: false\n'
        'approved_facts: {how_heard: {approved_literal: Invented Board}}\n'
        'runtime_policy:\n  formatter_enabled: true\n  question_aliases:\n'
        '    how_heard: ["Which vacancy discovery channel applies?"]\n',encoding='utf8')
    monkeypatch.setenv('GCE_ANSWER_POLICY_CATALOG',str(catalog))
    monkeypatch.delenv('GCE_CHOICE_RESOLVER',raising=False)
    assert load_runtime_policy('US').configured
    assert choice_resolver_enabled('US')
    assert not choice_resolver_enabled('DE')
    field=_radio('Which vacancy discovery channel applies?',options=('Approved Board','Invented Board'))
    profile=CandidateProfile(profile_id='candidate',approved_application_answers={'how_heard':'Approved Board'})
    result=AnswerResolver(profile,country_code='US').resolve_field(field)
    assert result.answer=='Approved Board'
    assert AnswerResolver(CandidateProfile(profile_id='candidate'),country_code='US').resolve_field(field).answer is None
    monkeypatch.setenv('GCE_CHOICE_RESOLVER','0')
    assert not choice_resolver_enabled('US')


@pytest.mark.parametrize('runtime', ['formatter_enabled: "yes"','question_aliases: {gender: ["Choose an identity"]}',
    'question_aliases: {how_heard: ["Do you consent to data use?"]}'])
def test_invalid_or_sensitive_catalog_metadata_is_an_observable_configuration_error(tmp_path,monkeypatch,runtime):
    from src.agents.answer_policy_pack import load_runtime_policy
    catalog=tmp_path/'policy.yaml'
    catalog.write_text('version: 1\ncountry_code: US\ncatalog_may_override_live_sources: false\nruntime_policy:\n  '+runtime+'\n',encoding='utf8')
    monkeypatch.setenv('GCE_ANSWER_POLICY_CATALOG',str(catalog))
    with pytest.raises(ValueError): load_runtime_policy('US')

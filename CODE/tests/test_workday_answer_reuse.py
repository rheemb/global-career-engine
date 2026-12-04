"""Cross-tenant question meaning and country-scoped approved answer reuse."""
from types import SimpleNamespace

import pytest

from src.agents.answer_resolver import AnswerResolver, ResolutionStatus, canonical_key_for_question
from src.agents.answer_vault import VaultAnswer, save_vault_answers
from src.db.workflow_store import WorkflowStore
from src.workflow.application_preparation import ApplicationPreparationService
from src.workflow.approval_service import ApprovalService
from src.workflow.browser_models import BrowserField, OptionItem
from src.workflow.domain import CandidateProfile, TargetCountry, application_country_code


EMPLOYER_QUESTIONS = [
    "Have you ever been employed by or performed services for Pfizer, a subsidiary of Pfizer, or an affiliate?",
    "Have you ever worked with Pax8 Inc. or any of its affiliates? If so, please provide your last manager and work email.*",
    "Have you previously been employed by Contoso?",
    "Are you a current or former employee of Example?",
    "Have you worked at Fabrikam before?",
    "Have you ever provided services to Northwind or its subsidiaries?",
    "Were you previously an employee or contractor of Tailspin?",
]


@pytest.mark.parametrize('country,expected', [('US', ResolutionStatus.RESOLVED), ('NL', ResolutionStatus.NEEDS_INPUT)])
def test_employer_support_to_obtain_work_authorization_is_sponsorship_not_address(country, expected):
    question='Will you require employer support to obtain or maintain authorization to work in that country? e.g. (work permit)*'
    assert canonical_key_for_question(question)[0]=='future_sponsorship'
    profile=CandidateProfile(profile_id='candidate',approved_application_answers={
        'country':'United States of America','future_sponsorship':'Yes'})
    field=BrowserField(field_id='support',control='combobox',label='Select One Required',group_label=question,
                       options=[OptionItem(label=x,value=x) for x in ('Yes','No')])
    result=AnswerResolver(profile,country_code=country).resolve_field(field)
    assert result.status is expected
    if expected is ResolutionStatus.RESOLVED:
        assert result.answer=='Yes'


def test_legal_employment_eligibility_is_not_an_address_or_general_education_fact():
    question='Are you legally eligible for employment in the United States? (Proof of identity and employment eligibility will be required within 3 days of hire).*'
    assert canonical_key_for_question(question)[0]=='current_work_authorization'


def test_negated_employer_support_does_not_reuse_positive_sponsorship():
    question='Will you not require employer support to obtain or maintain authorization to work in that country?'
    assert canonical_key_for_question(question)[0] not in {'future_sponsorship','country'}


def test_precise_sponsorship_meaning_cannot_inherit_an_old_address_mapping(tmp_path):
    from src.agents.answer_resolver import save_question_mapping
    store=WorkflowStore(tmp_path/'state.sqlite')
    question='Will you require employer support to obtain or maintain authorization to work in that country? e.g. (work permit)*'
    save_question_mapping(store,question,'country',confidence=0.9,user_confirmed=False,source='legacy')
    profile=CandidateProfile(profile_id='candidate',approved_application_answers={
        'country':'United States of America','future_sponsorship':'Yes'})
    field=BrowserField(field_id='support',control='combobox',label=question,
                       options=[OptionItem(label=x,value=x) for x in ('Yes','No')])
    result=AnswerResolver(profile,store=store,country_code='US').resolve_field(field)
    assert result.canonical_key=='future_sponsorship'
    assert result.answer=='Yes'


def test_phone_extension_cannot_inherit_a_legacy_phone_number_mapping(tmp_path):
    from src.agents.answer_resolver import save_question_mapping
    store=WorkflowStore(tmp_path/'state.sqlite')
    save_question_mapping(store,'Phone Extension','phone',confidence=1,user_confirmed=True,source='legacy')
    profile=CandidateProfile(profile_id='candidate',approved_application_answers={'phone':'5551234567'})
    result=AnswerResolver(profile,store=store,country_code='US').resolve_field(
        BrowserField(field_id='extension',label='Phone Extension',control='textbox',required=False))
    assert result.canonical_key=='phone_extension'
    assert result.answer is None


def test_numbered_employer_question_cannot_inherit_an_old_email_mapping(tmp_path):
    from src.agents.answer_resolver import save_question_mapping
    store=WorkflowStore(tmp_path/'state.sqlite')
    question='1. Have you previously worked for Example as an employee or contractor?'
    save_question_mapping(store,question,'email',confidence=1,user_confirmed=True,source='legacy')
    field=BrowserField(field_id='employment',label=question,control='radio',
                       options=[OptionItem(label=x,value=x) for x in ['Yes','No']])
    result=AnswerResolver(CandidateProfile(profile_id='candidate'),store=store,country_code='US').resolve_field(field)
    assert result.canonical_key=='prior_employment' and result.answer=='No'


@pytest.mark.parametrize("question", EMPLOYER_QUESTIONS)
def test_employer_variants_use_the_operator_no_rule(question):
    assert canonical_key_for_question(question)[0] == "prior_employment"
    field = BrowserField(field_id="employment", control="radio", label="Yes", group_label=question,
                         options=[OptionItem(label=x, value=x) for x in ("Yes", "No")])
    result = AnswerResolver(CandidateProfile(profile_id="candidate")).resolve_field(field)
    assert result.status is ResolutionStatus.RESOLVED
    assert result.answer == "No"
    assert result.source == "operator_rule"


@pytest.mark.parametrize("question", [
    "How many years have you ever worked with Python?",
    "Have you ever worked with incorporated data in Python?",
    "Has a family member ever worked for this company?",
    "Have you previously worked with SQL?",
    "Please provide the email of your previous employer",
    "Please provide your prior employment dates",
])
def test_employer_rule_does_not_answer_other_questions(question):
    result = AnswerResolver(CandidateProfile(profile_id="candidate")).resolve(question)
    assert result.canonical_key != "prior_employment"


@pytest.mark.parametrize('question', [
    'Are you currently employed by another company?',
    'Have you worked for more than five years as a data engineer?',
    'Have you never been employed by Example?',
    'Has a family member ever worked for this company?',
    'Have you previously worked with SQL?',
    'Please provide your prior employment dates',
])
def test_standing_no_rule_is_not_extended_to_other_employment_meanings_by_a_model(question):
    class OverconfidentClassifier:
        def classify(self, question_text, *, allowed_keys):
            return 'prior_employment', 1.0
    result = AnswerResolver(CandidateProfile(profile_id='candidate'), classifier=OverconfidentClassifier()).resolve(question)
    assert result.status is not ResolutionStatus.RESOLVED
    assert result.answer is None


def test_employer_rule_abstains_when_no_is_not_an_option():
    field = BrowserField(field_id="employment", control="select", label=EMPLOYER_QUESTIONS[0],
                         options=[OptionItem(label="Current employee", value="current"),
                                  OptionItem(label="Former employee", value="former")])
    result = AnswerResolver(CandidateProfile(profile_id="candidate")).resolve_field(field)
    assert result.status is ResolutionStatus.NEEDS_INPUT
    assert result.canonical_key == "prior_employment"


@pytest.mark.parametrize("region,destination,expected", [
    (TargetCountry.US, "", "US"), (TargetCountry.EU, "", ""),
    (TargetCountry.EU, "NL", "NL"), (TargetCountry.EU, "UK", "GB"),
    (TargetCountry.US, "CA", "CA"),
])
def test_answer_country_never_borrows_the_eu_resume_default(region, destination, expected):
    assert application_country_code(SimpleNamespace(target_country=region, destination_country_code=destination)) == expected


def test_legacy_us_prepare_reuses_names_phone_code_and_demographics_without_reseeding(tmp_path):
    store = WorkflowStore(tmp_path / "reuse.sqlite")
    values = {"first_name": "Alex", "last_name": "Example", "country_phone_code": "+1", "gender": "Decline"}
    save_vault_answers(store, [VaultAnswer(canonical_key=k, answer=v, country_code="US", source="user_response")
                              for k, v in values.items()])
    workflow = SimpleNamespace(target_country=TargetCountry.US, destination_country_code="")
    service = ApplicationPreparationService(store, ApprovalService(store), bridge_factory=lambda _: None)
    profile = service._with_human_answers(CandidateProfile(profile_id="candidate"), "wf", workflow_hint=workflow)
    assert profile.approved_application_answers.get("first_name") == "Alex"
    assert profile.approved_application_answers.get("country_phone_code") == "+1"
    assert "gender" not in profile.approved_application_answers  # still exact-option-only vault path
    resolver = AnswerResolver(profile, store=store, country_code=application_country_code(workflow))
    result = resolver.resolve_field(BrowserField(field_id="gender", label="Gender", control="select",
                                                options=[OptionItem(label="Decline", value="decline")]))
    assert result.answer == "Decline"


def test_vault_value_beats_unstructured_resume_location_and_phone(tmp_path):
    store = WorkflowStore(tmp_path / "reuse.sqlite")
    save_vault_answers(store, [VaultAnswer(canonical_key="postal_code", answer="12345", source="user_response"),
                              VaultAnswer(canonical_key="phone", answer="5550100", source="user_response")])
    resolver = AnswerResolver(CandidateProfile(profile_id="candidate", locations=["Some City, US"], phones=["old"]), store=store)
    assert resolver.resolve("Postal Code").answer == "12345"
    assert resolver.resolve("Phone Number").answer == "5550100"


def test_explicit_workflow_answer_keeps_priority_over_vault(tmp_path):
    from src.agents.application_browser import ResolverAnswerProvider
    from src.workflow.application_preparation import _HumanAnswerProvider
    from src.workflow.application_questions import ApplicationQuestionService
    store = WorkflowStore(tmp_path / "reuse.sqlite")
    save_vault_answers(store, [VaultAnswer(canonical_key="phone", answer="vault", source="user_response")])
    field = BrowserField(field_id='phone', label='Phone Number', control='textbox')
    resolver = AnswerResolver(CandidateProfile(profile_id="candidate"), store=store)
    service = ApplicationQuestionService(store)
    unresolved = AnswerResolver(CandidateProfile(profile_id='candidate')).resolve_field(field)
    qid = service.record_resolution(workflow_id='wf', plan_id='prep', field=field, resolution=unresolved)
    service.resolve_question(qid, 'workflow', workflow_id='wf')
    provider = _HumanAnswerProvider(ResolverAnswerProvider(resolver), store, 'wf')
    assert provider(field, None) == 'workflow'
    assert resolver.resolve('Phone Number').answer == 'vault'


def test_semantic_question_meaning_uses_approved_rule_and_caches_without_values(monkeypatch):
    from src.agents import llm
    from src.agents.llm_resolve import LLMQuestionClassifier

    prompts = []
    def classify(model, prompt, schema, **kwargs):
        prompts.append(prompt)
        return schema(canonical_key="prior_employment", confidence=0.96)
    monkeypatch.setattr(llm, "invoke_structured", classify)
    classifier = LLMQuestionClassifier(model=object())
    resolver = AnswerResolver(CandidateProfile(profile_id="candidate", full_name="PRIVATE IDENTITY"), classifier=classifier)
    for _ in range(2):
        result = resolver.resolve("Any past engagement with our organization?")
        assert result.answer == "No"
        assert result.source == "operator_rule"
    assert len(prompts) == 1
    assert "PRIVATE IDENTITY" not in prompts[0]


def test_semantic_classifier_never_creates_a_missing_answer(monkeypatch):
    from src.agents import llm
    from src.agents.llm_resolve import LLMQuestionClassifier

    monkeypatch.setattr(llm, "invoke_structured", lambda m, p, schema, **kw: schema(canonical_key="city", confidence=0.96))
    resolver = AnswerResolver(CandidateProfile(profile_id="candidate"), classifier=LLMQuestionClassifier(model=object()))
    result = resolver.resolve("In which municipality do you reside?")
    assert result.status is ResolutionStatus.NEEDS_INPUT
    assert result.answer is None


def test_semantic_classifier_is_bounded_and_abstains_on_failure_and_sensitive_labels(monkeypatch):
    from src.agents import llm
    from src.agents.llm_resolve import LLMQuestionClassifier

    calls = []
    def fail(*args, **kwargs):
        calls.append(1)
        raise RuntimeError("provider failed")
    monkeypatch.setattr(llm, "invoke_structured", fail)
    classifier = LLMQuestionClassifier(model=object(), max_calls=1)
    for label in ["Gender identity", "Your salary expectations", "Unusual question", "Unusual question", "Another unusual question"]:
        assert classifier.classify(label, allowed_keys=["city", "gender"]) == ("", 0.0)
    assert len(calls) == 1


def test_semantic_classifier_rejects_keys_outside_the_allowed_set(monkeypatch):
    from src.agents import llm
    from src.agents.llm_resolve import LLMQuestionClassifier

    monkeypatch.setattr(llm, "invoke_structured", lambda m, p, schema, **kw: schema(canonical_key="gender", confidence=1))
    classifier = LLMQuestionClassifier(model=object())
    assert classifier.classify("Unusual question", allowed_keys=["city", "gender"]) == ("", 0.0)


@pytest.mark.parametrize("verified", [True, False])
@pytest.mark.parametrize("frame_changed", [True, False])
def test_verified_plain_value_reconciles_only_its_stale_card(tmp_path, verified, frame_changed):
    from src.agents.answer_resolver import QuestionResolution
    from src.agents.application_browser import ApplicationBrowserAgent, BrowserPreparation, ResolverAnswerProvider
    from src.workflow.application_questions import ApplicationQuestionService
    from src.workflow.browser_bridge import BrowserBridge
    from src.workflow.browser_models import PageState
    from test_astra_g2 import _store

    store, workflow = _store(tmp_path)
    service = ApplicationQuestionService(store)
    field = BrowserField(field_id='postal', control='textbox', label='Postal Code', name='postal')
    old = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep', field=field,
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT, question_text=field.label,
            canonical_key='postal_code', mismatch=True, expected_answer='12345', options_complete=False))
    other_field = field.model_copy(update={'name': 'other'})
    other = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep', field=other_field,
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT, question_text=field.label,
            canonical_key='postal_code', mismatch=True, expected_answer='12345', options_complete=False))
    class Transport:
        def call(self, tool, params):
            if tool == 'answer_field':
                return {'value_set': '12345'}  # actuation response alone is not proof
            if tool == 'list_fields':
                return {'fields': [field.model_copy(update={'value': '12345' if verified else '',
                    'frame': 'different-frame' if frame_changed else field.frame}).model_dump()]}
            raise AssertionError(tool)
    provider = ResolverAnswerProvider(AnswerResolver(CandidateProfile(profile_id='candidate',
        approved_application_answers={'postal_code': '12345'})), question_service=service,
        workflow_id=workflow.workflow_id, plan_id='prep')
    agent = ApplicationBrowserAgent(BrowserBridge(Transport()), provider,
        current_url='https://example.wd1.myworkdayjobs.com/en-US/Careers/job/Role_1')
    agent._fill_round([field], PageState(url=agent.current_url), {}, {}, BrowserPreparation(status='FAILED'))
    assert service.get_question(old)['status'] == ('resolved' if verified and not frame_changed else 'needs_input')
    assert service.get_question(other)['status'] == 'needs_input'


def test_radio_readback_repairs_old_email_misclassification_only_when_checked(tmp_path):
    from src.agents.answer_resolver import QuestionResolution
    from src.workflow.application_questions import ApplicationQuestionService
    from test_astra_g2 import _store

    store, workflow = _store(tmp_path)
    service = ApplicationQuestionService(store)
    field = BrowserField(field_id='prior', label='No', group_label=EMPLOYER_QUESTIONS[1], control='radio', checked=False,
                         options=[OptionItem(label=x, value=x) for x in ['Yes', 'No']])
    old = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep', field=field,
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT, question_text=field.group_label,
            canonical_key='email', mismatch=True, options_complete=False))
    approved = AnswerResolver(CandidateProfile(profile_id='candidate')).resolve_field(field)
    assert not service.reconcile_verified_value(workflow.workflow_id, field, approved)
    assert service.reconcile_verified_value(workflow.workflow_id, field.model_copy(update={'checked': True}), approved)
    assert service.get_question(old)['status'] == 'resolved'
    assert service.get_question(old)['canonical_key'] == 'prior_employment'


def test_legacy_us_plan_keeps_explicit_exact_demographic_vault_answer(tmp_path):
    from src.workflow.application_plan_builder import ApplicationPlanBuilder
    from src.workflow.application_questions import ApplicationQuestionService
    from test_astra_g2 import _store

    store, workflow = _store(tmp_path)  # US region, empty destination (the live regression)
    save_vault_answers(store, [VaultAnswer(canonical_key='gender', answer='Decline', country_code='US', source='user_response')])
    profile = CandidateProfile(profile_id='candidate')
    field = BrowserField(field_id='gender', label='Gender', control='select', required=True,
                         options=[OptionItem(label='Decline', value='decline')])
    resolution = AnswerResolver(profile, store=store, country_code=application_country_code(workflow)).resolve_field(field)
    ApplicationQuestionService(store).record_resolution(workflow_id=workflow.workflow_id, plan_id='prep', field=field, resolution=resolution)
    artifact = store.record_artifact(workflow.workflow_id, 'resume_pdf', digest='sha256:fixture', ref=str(tmp_path / 'fixture.pdf'))
    plan = ApplicationPlanBuilder(store).build(workflow,
        apply_url='https://example.wd1.myworkdayjobs.com/en-US/Careers/job/Role_1',
        resume_artifact_id=artifact, profile=profile)
    assert not plan.unresolved_questions
    assert any(f.canonical_key == 'gender' and f.answer == 'Decline' for f in plan.prepared_fields)


def test_uncommitted_typeahead_becomes_an_actionable_card_instead_of_crashing():
    from src.agents.application_browser import ApplicationBrowserAgent, FixtureAnswerProvider
    from src.workflow.browser_bridge import BrowserBridge, BrowserToolError
    from test_application_browser_agent import FakeTransport, _field

    class Transport(FakeTransport):
        def call(self, tool, params):
            if tool == 'answer_field':
                raise BrowserToolError('commit_failed', 'no committed chip')
            return super().call(tool, params)
    class Provider(FixtureAnswerProvider):
        recorded = []
        def record_needs_for(self, field, reason, **kwargs):
            self.recorded.append(reason)
            return True
    provider = Provider({'How did you hear about us?': 'LinkedIn'})
    transport = Transport([{'fp': 'p1', 'buttons': ['Submit application'],
                           'fields': [_field('heard', 'How did you hear about us?', 'textbox', required=True)]}])
    result = ApplicationBrowserAgent(BrowserBridge(transport), provider).prepare('http://fake/typeahead')
    assert result.status == 'NEEDS_INPUT'
    assert provider.recorded and 'could not be committed' in provider.recorded[0]
    assert not result.submitted


def test_production_prepare_can_classify_meaning_without_enabling_model_choice(tmp_path, monkeypatch):
    from src.agents import llm_resolve
    from src.workflow.browser_bridge import BrowserBridge
    from test_application_browser_agent import FakeTransport, _field
    from test_astra_g2 import _store

    store, workflow = _store(tmp_path)
    store.record_artifact(workflow.workflow_id, 'resume_pdf', digest='sha256:fixture', ref=str(tmp_path / 'fixture.pdf'))
    monkeypatch.setenv('GCE_QUESTION_CLASSIFIER', '1')
    monkeypatch.setenv('GCE_CHOICE_RESOLVER', '0')
    monkeypatch.setenv('GCE_APPLY_DRAFTER', '0')
    monkeypatch.setenv('GCE_APPLY_SUGGESTER', '0')
    monkeypatch.setenv('GCE_APPLY_PERSIST_SESSIONS', '0')
    calls = []
    classifier_contexts = []
    class Classifier:
        def __init__(self, *, store, country_code):
            classifier_contexts.append((store, country_code))

        def classify(self, question_text, *, allowed_keys):
            calls.append(question_text)
            return 'prior_employment', 0.96
    monkeypatch.setattr(llm_resolve, 'LLMQuestionClassifier', Classifier)
    def forbidden_choice(**kwargs):
        raise AssertionError('meaning classification must not enable model option selection')
    monkeypatch.setattr(llm_resolve, 'ChoiceResolver', forbidden_choice)
    question = 'Any past engagement with our organization?'
    transport = FakeTransport([{'fp': 'p1', 'buttons': ['Submit application'],
                                'fields': [_field('prior', question, 'textbox', required=True)]}])
    service = ApplicationPreparationService(store, ApprovalService(store),
        bridge_factory=lambda _: BrowserBridge(transport),
        profile_provider=lambda _: CandidateProfile(profile_id='candidate'), notify=False)
    # Meaning classification uses a single-label fake URL, not destination evidence.
    monkeypatch.setattr(service, '_resolve_destination', lambda wf, override='': override)
    result = service.prepare(workflow.workflow_id, apply_url='http://fake/meaning')
    assert classifier_contexts == [(store, application_country_code(workflow))]
    assert calls and all(label == question for label in calls)
    assert result.status == 'READY_FOR_FINAL_REVIEW'
    assert not result.submitted

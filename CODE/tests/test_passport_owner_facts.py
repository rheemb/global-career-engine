"""Owner-sourced facts into Passport: provenance, principal binding, no approval."""
import pytest

from src.db.workflow_store import WorkflowStore
from src.workflow import passport_owner_facts as owner_facts
from src.workflow import passport_sections as sections
from src.workflow.domain import CandidateProfile

PRINCIPAL = 'sso:owner'
SOURCE_LABEL = 'owner-sourced evidence'

FACTS = {
    'identity': {
        'full_name': 'Synthetic Owner', 'headline': 'Engineer',
        'emails': ['synthetic@example.invalid'], 'phones': ['+10000000000'],
        'locations': ['Synthetic City, US'],
    },
    'employment': {
        'employment': [
            {'employer': 'Synthetic Employer', 'title': 'Engineer',
             'start_date': '2020', 'end_date': '2024', 'location': 'US',
             'summary': 'Synthetic role description', 'is_current': None},
        ],
    },
    'education': {
        'education': [
            {'institution': 'Synthetic University', 'degree': 'MSc',
             'field': 'Computing', 'start_date': '', 'end_date': '',
             'gpa': '', 'gpa_scale': ''},
        ],
    },
    'skills_projects_metrics': {
        'skills': ['Python'], 'certifications': [],
        'projects': [{'name': 'Synthetic Project', 'summary': 'Synthetic work', 'url': ''}],
        'metrics': [{'description': 'Latency', 'value': '20', 'unit': 'percent', 'baseline': ''}],
    },
    'preferences': {
        'preferences': {'countries': ['US'], 'work_modes': ['remote'], 'job_types': [],
                        'salary_min': 100000, 'salary_currency': 'USD', 'relocation': True},
    },
    'stories': {
        'stories': [{'title': 'Synthetic story', 'situation': 'Legacy system',
                     'task': 'Migrate', 'action': 'Tested', 'result': 'Documented'}],
    },
    'eligibility': {
        'answers': [
            {'canonical_key': 'current_work_authorization', 'country_code': 'US', 'answer': 'Yes'},
            {'canonical_key': 'future_sponsorship', 'country_code': 'US', 'answer': 'Yes'},
        ],
    },
    'reusable_answers': {
        'answers': [
            {'canonical_key': 'how_heard', 'country_code': 'US', 'answer': 'LinkedIn'},
            {'canonical_key': 'prior_employment', 'country_code': 'US', 'answer': 'No'},
            {'canonical_key': 'restrictive_agreements', 'country_code': 'US', 'answer': 'No'},
            {'canonical_key': 'government_connections', 'country_code': 'US', 'answer': 'No'},
            {'canonical_key': 'relocation', 'country_code': 'US', 'answer': 'Yes'},
            {'canonical_key': 'salary_expectation', 'country_code': 'US', 'answer': '110000'},
        ],
    },
}


@pytest.fixture
def facts():
    import copy
    return copy.deepcopy(FACTS)


@pytest.fixture
def owned(tmp_path, facts):
    store = WorkflowStore(tmp_path / 'state.sqlite')
    profile = owner_facts.create_owner_profile(
        store, principal=PRINCIPAL, operation_key='wire-owner')
    return store, profile, facts


def confirm_all(store, profile_id, facts, *, reuse=True):
    for section in owner_facts.owner_sections(facts):
        version = sections.browse(store, principal=PRINCIPAL, profile_id=profile_id)['version']
        decision = owner_facts.propose_owner_section(
            store, principal=PRINCIPAL, profile_id=profile_id, section=section,
            facts=facts, expected_version=version, source_label=SOURCE_LABEL,
            future_reuse_approved=reuse)
        result = owner_facts.confirm_owner_section(
            store, principal=PRINCIPAL, decision_id=decision['decision_id'],
            decision_hash=decision['decision_hash'], typed_token=decision['typed_token'],
            facts=facts)
        assert result['status'] == 'confirmed'
        assert result['portal_verified'] is False
        assert result['automatic_answer_reuse_enabled'] is False


def test_owner_sections_are_stable_and_answer_boundaries_are_strict(facts):
    assert owner_facts.owner_sections(facts) == [
        'identity', 'employment', 'education', 'skills_projects_metrics',
        'preferences', 'stories', 'eligibility', 'reusable_answers']
    with pytest.raises(ValueError, match='demographic'):
        owner_facts.check_owner_answers({'answers': [
            {'canonical_key': 'gender', 'country_code': 'US', 'answer': 'Male'}]})
    with pytest.raises(ValueError, match='not an owner-sourced reusable fact'):
        owner_facts.check_owner_answers({'answers': [
            {'canonical_key': 'linkedin_url', 'country_code': 'US', 'answer': 'https://example.invalid'}]})
    with pytest.raises(ValueError, match='unknown canonical answer key'):
        owner_facts.check_owner_answers({'answers': [
            {'canonical_key': 'unsourced_inference', 'country_code': 'US', 'answer': 'No'}]})
    with pytest.raises(ValueError, match='application decision surface'):
        owner_facts.check_owner_answers({'answers': [
            {'canonical_key': 'sms_opt_in', 'country_code': 'US', 'answer': 'Yes'}]})
    bad = dict(facts)
    bad['reusable_answers'] = {'answers': [
        {'canonical_key': 'gender', 'country_code': 'US', 'answer': 'Male'}]}
    with pytest.raises(ValueError, match='demographic'):
        owner_facts.propose_owner_section(
            None, principal=PRINCIPAL, profile_id='irrelevant', section='reusable_answers',
            facts=bad, expected_version=1, source_label=SOURCE_LABEL)


def test_profile_is_principal_bound_and_proposal_carries_source_hash(owned, facts):
    store, profile, facts = owned
    again = owner_facts.create_owner_profile(
        store, principal=PRINCIPAL, operation_key='wire-owner')
    assert again.profile_id == profile.profile_id and again.profile_version == 1
    assert sections.browse(store, principal='sso:other')['profiles'] == []
    decision = owner_facts.propose_owner_section(
        store, principal=PRINCIPAL, profile_id=profile.profile_id, section='identity',
        facts=facts, expected_version=1, source_label=SOURCE_LABEL)
    scope = decision['proposal']['scope']
    assert scope['owner_facts'] is True
    assert scope['source_label'] == SOURCE_LABEL
    assert scope['source_hash'] == owner_facts.facts_digest(facts)
    assert scope['country'] == 'US' and scope['purpose'] == 'application'
    assert decision['proposal']['allowed_uses'] == ['application']
    assert decision['typed_token'] == 'CONFIRM 1'
    with store._read() as conn:
        assert conn.execute('SELECT COUNT(*) FROM candidate_profiles').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM passport_section_decisions WHERE status=?', ('pending',)).fetchone()[0] == 1


def test_all_sections_confirm_with_exact_provenance_and_no_reuse(owned, facts):
    store, profile, facts = owned
    confirm_all(store, profile.profile_id, facts)
    view = sections.browse(store, principal=PRINCIPAL, profile_id=profile.profile_id)
    assert view['version'] == 1 + len(owner_facts.owner_sections(facts))
    for section in view['sections']:
        assert section['status'] == 'confirmed'
        assert section['scope']['owner_facts'] is True
        assert section['scope']['source_hash'] == owner_facts.facts_digest(facts)
        assert section['future_reuse_approved'] is True
        assert section['history'][0]['source'].startswith('passport-section-evidence-')
    with store._read() as conn:
        assert conn.execute('SELECT COUNT(*) FROM application_submissions').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM approvals').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM answer_vault WHERE safe_for_auto_use=1').fetchone()[0] == 0
        statuses = {(row[0], row[1]) for row in conn.execute(
            'SELECT verification_status,approved_by FROM candidate_evidence')}
        assert ('VERIFIED', PRINCIPAL) in statuses
        assert ('UNVERIFIED', '') in statuses
    with store._read() as conn:
        current = CandidateProfile.model_validate_json(conn.execute(
            'SELECT payload_json FROM candidate_profiles ORDER BY profile_version DESC LIMIT 1').fetchone()[0])
    assert current.full_name == 'Synthetic Owner'
    assert current.employment[0].title == 'Engineer'
    provenance = current.employment[0].provenance['title']
    assert provenance.source_ref.startswith('passport-section-evidence-')
    employment_view = next(item for item in view['sections'] if item['section'] == 'employment')
    assert provenance.source_digest == owner_facts.digest(employment_view['edit_values'])


def test_changed_facts_wrong_principal_and_wrong_token_are_refused(owned, facts):
    store, profile, facts = owned
    decision = owner_facts.propose_owner_section(
        store, principal=PRINCIPAL, profile_id=profile.profile_id, section='identity',
        facts=facts, expected_version=1, source_label=SOURCE_LABEL)
    changed = dict(facts)
    changed['identity'] = dict(facts['identity'], full_name='Changed Owner')
    with pytest.raises(ValueError, match='owner facts changed'):
        owner_facts.confirm_owner_section(
            store, principal=PRINCIPAL, decision_id=decision['decision_id'],
            decision_hash=decision['decision_hash'], typed_token=decision['typed_token'],
            facts=changed)
    with pytest.raises(ValueError, match='owner decision not found'):
        owner_facts.confirm_owner_section(
            store, principal='sso:other', decision_id=decision['decision_id'],
            decision_hash=decision['decision_hash'], typed_token=decision['typed_token'], facts=facts)
    with pytest.raises(ValueError, match='type the exact confirmation token'):
        owner_facts.confirm_owner_section(
            store, principal=PRINCIPAL, decision_id=decision['decision_id'],
            decision_hash=decision['decision_hash'], typed_token='CONFIRM 99', facts=facts)
    owner_facts.confirm_owner_section(
        store, principal=PRINCIPAL, decision_id=decision['decision_id'],
        decision_hash=decision['decision_hash'], typed_token=decision['typed_token'], facts=facts)


def test_projection_requires_current_pinned_version_and_matching_country(owned, facts):
    from types import SimpleNamespace
    store, profile, facts = owned
    confirm_all(store, profile.profile_id, facts)
    current_version = sections.browse(store, principal=PRINCIPAL, profile_id=profile.profile_id)['version']
    workflow = SimpleNamespace(selected_profile_id=profile.profile_id,
                               candidate_profile_version=current_version,
                               destination_country_code='US', workflow_id='')
    assert sections.profile_for_workflow(store, workflow).full_name == 'Synthetic Owner'
    workflow.candidate_profile_version = current_version - 1
    assert sections.profile_for_workflow(store, workflow).full_name == ''
    workflow.candidate_profile_version = current_version
    workflow.destination_country_code = 'DE'
    assert sections.profile_for_workflow(store, workflow).full_name == ''


def test_multi_entry_provenance_does_not_nest_or_explode(tmp_path, facts):
    """Provenance snapshots describe values; they must not mutate those values."""
    facts['employment'] = {'employment': [
        dict(facts['employment']['employment'][0], employer=f'Synthetic Employer {index}')
        for index in range(6)
    ]}
    store = WorkflowStore(tmp_path / 'multi.sqlite')
    profile = owner_facts.create_owner_profile(
        store, principal=PRINCIPAL, operation_key='multi-owner')
    confirm_all(store, profile.profile_id, facts)
    with store._read() as conn:
        payloads = [row[0] for row in conn.execute(
            'SELECT payload_json FROM candidate_profiles ORDER BY profile_version')]
    assert all(len(payload) < 100_000 for payload in payloads)
    current = CandidateProfile.model_validate_json(payloads[-1])
    assert len(current.employment) == 6
    view = sections.browse(store, principal=PRINCIPAL, profile_id=profile.profile_id)
    edit_values = next(item['edit_values'] for item in view['sections'] if item['section'] == 'employment')
    for entry in current.employment:
        for field in ('title', 'summary'):
            provenance = entry.provenance[field]
            assert provenance.source_quote.count('provenance') == 0
            assert provenance.source_digest == owner_facts.digest(edit_values)


def test_projection_blocked_without_future_reuse_or_workflow_pin(tmp_path, facts):
    from types import SimpleNamespace
    store = WorkflowStore(tmp_path / 'unpinned.sqlite')
    profile = owner_facts.create_owner_profile(
        store, principal=PRINCIPAL, operation_key='unpinned-owner')
    confirm_all(store, profile.profile_id, facts, reuse=False)
    version = sections.browse(store, principal=PRINCIPAL, profile_id=profile.profile_id)['version']
    workflow = SimpleNamespace(selected_profile_id=profile.profile_id,
                               candidate_profile_version=version,
                               destination_country_code='US', workflow_id='')
    assert sections.profile_for_workflow(store, workflow).full_name == ''
    assert sections.profile_blockers(store, workflow) == []

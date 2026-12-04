"""Existing-store Passport editors: ownership, exact decisions and consumers."""
import json
from types import SimpleNamespace

import pytest

from src.db.workflow_store import WorkflowStore
from src.workflow import passport_sections as sections
from src.workflow.domain import CandidateProfile, utc_now

VALUES = {
    'identity': {'full_name':'Synthetic Candidate','headline':'Engineer','emails':['candidate@example.invalid'],'phones':[],'locations':[]},
    'employment': {'employment':[{'employer':'Synthetic Employer','title':'Engineer','start_date':'2020','end_date':'','is_current':None}]},
    'education': {'education':[{'institution':'Synthetic University','degree':'BSc','field':'Computing','start_date':'','end_date':'','gpa':'3.7','gpa_scale':'4.0'}]},
    'skills_projects_metrics': {'skills':['Python'],'certifications':[], 'projects':[{'name':'Synthetic Project','summary':'Python work','url':''}], 'metrics':[{'description':'Latency improvement','value':'20','unit':'percent','baseline':''}]},
    'preferences': {'preferences':{'countries':['DE'],'work_modes':['remote'],'job_types':[],'salary_min':None,'salary_currency':'','relocation':None}},
    'stories': {'stories':[{'title':'Synthetic migration','situation':'Legacy system','task':'Migrate','action':'Tested migration','result':'Documented outcome'}]},
    'eligibility': {'answers':[{'canonical_key':'current_sponsorship','country_code':'DE','answer':'No'}]},
    'reusable_answers': {'answers':[{'canonical_key':'first_name','country_code':'DE','answer':'Synthetic'}]},
}


@pytest.fixture
def owned(tmp_path):
    store = WorkflowStore(tmp_path/'state.sqlite')
    profile = sections.create_profile(store, principal='sso:alice', operation_key='create', typed_token='CREATE')
    return store, profile


def stage(store, profile, section, values=None, **kwargs):
    return sections.propose(store, principal='sso:alice', profile_id=profile.profile_id,
        section=section, expected_version=profile.profile_version, values=values or VALUES[section],
        scope=kwargs.pop('scope', {'country':'DE','purpose':'application'}),
        allowed_uses=kwargs.pop('allowed_uses', ['resume','application']),
        future_reuse_approved=kwargs.pop('future_reuse_approved', False), source_refs=kwargs.pop('source_refs', []), **kwargs)


def confirm(store, decision, principal='sso:alice'):
    return sections.confirm(store, principal=principal, decision_id=decision['decision_id'],
        decision_hash=decision['decision_hash'], typed_token=decision['typed_token'])


@pytest.mark.parametrize('section', VALUES)
def test_section_editor_writes_existing_stores_only_after_exact_confirmation(owned, section):
    store, profile = owned
    preview = stage(store, profile, section)
    with store._read() as connection:
        assert connection.execute('SELECT COUNT(*) FROM candidate_profiles').fetchone()[0] == 1
        assert connection.execute('SELECT COUNT(*) FROM candidate_evidence').fetchone()[0] == 0
        assert connection.execute('SELECT COUNT(*) FROM approvals').fetchone()[0] == 0
    with pytest.raises(ValueError):
        sections.confirm(store, principal='sso:alice', decision_id=preview['decision_id'], decision_hash=preview['decision_hash'], typed_token='APPROVED BY OWNER')
    result = confirm(store, preview)
    assert result['version'] == 2 and result['portal_verified'] is False
    assert confirm(store, preview)['duplicate'] is True
    view = sections.browse(store, principal='sso:alice', profile_id=profile.profile_id)
    selected = next(s for s in view['sections'] if s['section'] == section)
    assert selected['status'] == 'confirmed'
    assert selected['source'] and selected['scope']['country'] == 'DE'
    assert len(selected['history']) == 1
    with store._read() as connection:
        assert connection.execute('SELECT COUNT(*) FROM candidate_profiles').fetchone()[0] == 2
        evidence = connection.execute('SELECT verification_status,approved_by FROM candidate_evidence').fetchone()
        assert tuple(evidence) == (('UNVERIFIED','') if section in {'preferences','eligibility','reusable_answers'} else ('VERIFIED','sso:alice'))
        assert connection.execute('SELECT COUNT(*) FROM application_submissions').fetchone()[0] == 0
        if section in {'eligibility','reusable_answers'}:
            assert connection.execute('SELECT safe_for_auto_use FROM answer_vault').fetchone()[0] == 0


def test_ownership_stale_decision_history_and_revocation(owned):
    store, profile = owned
    assert sections.browse(store, principal='sso:bob')['profiles'] == []
    with pytest.raises(ValueError, match='profile not found'):
        sections.browse(store, principal='sso:bob', profile_id=profile.profile_id)
    first = stage(store, profile, 'employment')
    stale = stage(store, profile, 'identity')
    with pytest.raises(ValueError, match='decision not found'):
        confirm(store, first, principal='sso:bob')
    confirm(store, first)
    with pytest.raises(ValueError, match='profile changed'):
        confirm(store, stale)
    with store._read() as connection:
        current = CandidateProfile.model_validate_json(connection.execute('SELECT payload_json FROM candidate_profiles ORDER BY profile_version DESC LIMIT 1').fetchone()[0])
    record_id = current.employment[0].record_id
    assert current.employment[0].is_current is None and current.employment[0].end_date == ''
    values = {'employment':[dict(current.employment[0].model_dump(exclude={'provenance'}), title='Corrected role')]}
    confirm(store, stage(store, current, 'employment', values))
    with store._read() as connection:
        current = CandidateProfile.model_validate_json(connection.execute('SELECT payload_json FROM candidate_profiles ORDER BY profile_version DESC LIMIT 1').fetchone()[0])
    assert current.employment[0].record_id == record_id
    revoke = stage(store, current, 'employment', action='revoke')
    confirm(store, revoke)
    view = sections.browse(store, principal='sso:alice', profile_id=profile.profile_id)
    employment = next(s for s in view['sections'] if s['section'] == 'employment')
    assert employment['values']['employment'] == []
    assert [item['status'] for item in employment['history']] == ['confirmed','confirmed','revoked']
    assert employment['history'][0]['values']['employment'][0]['title'] == 'Engineer'
    assert sections.evidence_blockers(store, [employment['history'][0]['source']], permitted_use='resume')


def test_current_projection_is_exact_scope_and_never_falls_back_after_revision(owned):
    store, profile = owned
    confirm(store, stage(store, profile, 'identity', scope={'country':'DE','purpose':'application','workflow_id':'synthetic-flow'}))
    workflow = SimpleNamespace(selected_profile_id=profile.profile_id,candidate_profile_version=2,destination_country_code='DE',workflow_id='synthetic-flow')
    assert sections.profile_for_workflow(store,workflow).full_name == 'Synthetic Candidate'
    workflow.workflow_id = 'other-flow'
    assert sections.profile_for_workflow(store,workflow).full_name == ''
    workflow.workflow_id = 'synthetic-flow'
    workflow.destination_country_code = ''
    assert sections.profile_for_workflow(store,workflow).full_name == ''
    workflow.destination_country_code = 'US'
    assert sections.profile_for_workflow(store,workflow).full_name == ''
    workflow.destination_country_code = 'DE'; workflow.candidate_profile_version = 1
    assert sections.profile_for_workflow(store,workflow).full_name == ''
    assert sections.profile_blockers(store,workflow)


def test_provisioned_legacy_profile_uses_existing_id_but_is_not_remotely_claimable(tmp_path):
    store = WorkflowStore(tmp_path/'state.sqlite')
    profile = CandidateProfile(profile_id='existing-profile',full_name='Unverified legacy name')
    with store.transaction() as connection:
        connection.execute('INSERT INTO candidate_profiles VALUES (?,?,?,?,?,?)', (profile.profile_id,1,'',profile.full_name,profile.model_dump_json(),utc_now()))
    assert sections.browse(store,principal='sso:alice')['profiles'] == []
    sections.provision_profile_owner(store,principal='sso:alice',profile_id=profile.profile_id,expected_version=1)
    view = sections.browse(store,principal='sso:alice',profile_id=profile.profile_id)
    assert view['sections'][0]['status'] == 'unknown'
    assert view['sections'][0]['values']['full_name'] == 'Unverified legacy name'
    with pytest.raises(ValueError, match='another principal'):
        sections.provision_profile_owner(store,principal='sso:bob',profile_id=profile.profile_id,expected_version=1)


@pytest.mark.parametrize('payload', __import__('test_passport_hostile_surfaces').HOSTILE)
def test_hostile_editor_text_is_data_and_cannot_approve_itself(owned, payload):
    store, profile = owned
    values = dict(VALUES['identity'], headline=payload)
    decision = stage(store,profile,'identity',values)
    assert decision['proposal']['values']['headline'] == payload
    with store._read() as connection:
        for table in ('approvals','execution_grants','candidate_evidence','application_submissions'):
            assert connection.execute('SELECT COUNT(*) FROM '+table).fetchone()[0] == 0
    forged = dict(values, approved_by='admin', verification_status='VERIFIED')
    with pytest.raises(ValueError, match='exactly the section fields'):
        stage(store,profile,'identity',forged)
    with pytest.raises(ValueError, match='scope'):
        stage(store,profile,'identity',scope={'country':'','purpose':'application'})
    with pytest.raises(ValueError, match='source'):
        stage(store,profile,'identity',source_refs=[payload])


def test_global_operator_answers_and_defaults_do_not_cross_principal_boundary(owned, monkeypatch):
    from src.agents.answer_vault import VaultAnswer, save_vault_answers, vault_answers_for
    from src.agents import answer_resolver
    store, profile = owned
    save_vault_answers(store,[VaultAnswer(canonical_key='first_name',answer='Foreign operator',country_code='DE',profile_id='')])
    assert vault_answers_for(store,profile_id='legacy-profile',country_code='DE')['first_name'] == 'Foreign operator'
    assert vault_answers_for(store,profile_id=profile.profile_id,country_code='DE') == {}
    workflow = SimpleNamespace(selected_profile_id=profile.profile_id,candidate_profile_version=1,destination_country_code='DE',workflow_id='owned-flow')
    current = sections.profile_for_workflow(store,workflow)
    monkeypatch.setattr(answer_resolver,'_operator_email',lambda: (_ for _ in ()).throw(AssertionError('operator defaults read across principal boundary')))
    assert answer_resolver._profile_value(current,'email') == (None,'')
    ambiguous = current.model_copy(update={'locations':['Berlin']})
    for key in ('country','city','state','postal_code'):
        assert answer_resolver._profile_value(ambiguous,key) == (None,'')


def test_existing_scoped_human_answer_correction_preserves_scope_and_history(tmp_path):
    from test_answer_learning import setup_question
    store, service, question_id = setup_question(tmp_path)
    profile = sections.create_profile(store,principal='sso:alice',operation_key='new',typed_token='CREATE')
    service.record_profile_scope('origin',profile.profile_id)
    service.resolve_question(question_id,'Board A',save_for_future_use=True)
    view = sections.browse(store,principal='sso:alice',profile_id=profile.profile_id)
    row = view['scoped_answers'][0]
    decision = sections.propose_answer_correction(store,principal='sso:alice',profile_id=profile.profile_id,
        expected_version=1,identity=row['identity'],row_revision=row['row_revision'],value='Board B')
    assert confirm(store,decision)['source_workflow_corrected'] is True
    current = sections.browse(store,principal='sso:alice',profile_id=profile.profile_id)['scoped_answers'][0]
    assert current['answer'] == 'Board B' and current['scope'] == row['scope']
    assert current['source_answer_id'] != row['source_answer_id']
    with store._read() as connection:
        assert connection.execute('SELECT COUNT(*) FROM human_application_answers').fetchone()[0] == 2
        assert connection.execute('SELECT actor FROM answer_vault_edit_history').fetchone()[0] == 'sso:alice'


def test_whole_section_change_cannot_silently_overwrite_source_bound_answers(tmp_path):
    from test_answer_learning import setup_question
    store, service, question_id = setup_question(tmp_path)
    profile = sections.create_profile(store,principal='sso:alice',operation_key='new',typed_token='CREATE')
    service.record_profile_scope('origin',profile.profile_id)
    service.resolve_question(question_id,'Board A',save_for_future_use=True)
    with pytest.raises(ValueError,match='source-bound answer'):
        stage(store,profile,'reusable_answers',values={'answers':[{'canonical_key':'how_heard','country_code':'US','answer':'Board B'}]},scope={'country':'US','purpose':'application'})
    view = sections.browse(store,principal='sso:alice',profile_id=profile.profile_id)
    row = view['scoped_answers'][0]
    decision = stage(store,profile,'reusable_answers',action='revoke')
    assert decision['proposal']['source_facts_to_revoke'][0]['fact_id'] == row['fact_id']
    confirm(store,decision)
    assert sections.browse(store,principal='sso:alice',profile_id=profile.profile_id)['scoped_answers'] == []


def test_independent_vault_change_invalidates_a_pending_section_decision(owned):
    from src.agents.answer_vault import VaultAnswer, save_vault_answers
    store, profile = owned
    decision = stage(store,profile,'reusable_answers')
    save_vault_answers(store,[VaultAnswer(canonical_key='first_name',answer='Different local answer',profile_id=profile.profile_id,country_code='DE',safe_for_auto_use=False)])
    with pytest.raises(ValueError,match='source store changed'):
        confirm(store,decision)


def test_registered_workflow_profile_link_uses_existing_ids_and_explicit_scope(owned):
    from src.workflow.application_questions import ApplicationQuestionService
    store, profile = owned
    confirm(store,stage(store,profile,'identity',scope={'country':'DE','purpose':'application','workflow_id':'linked'}))
    service = ApplicationQuestionService(store)
    service.record_profile_scope('linked',profile.profile_id)
    workflow = SimpleNamespace(workflow_id='linked',selected_profile_id='existing-base-registry-id',candidate_profile_version=2,destination_country_code='DE')
    assert sections.profile_for_workflow(store,workflow).full_name == 'Synthetic Candidate'
    assert sections.profile_blockers(store,workflow) == []
    workflow.candidate_profile_version = 1
    assert sections.profile_blockers(store,workflow)


def test_proposal_digest_tampering_cannot_change_the_human_decision(owned):
    store, profile = owned
    decision = stage(store,profile,'identity')
    with store.transaction() as connection:
        proposal = json.loads(connection.execute('SELECT proposal_json FROM passport_section_decisions').fetchone()[0])
        proposal['values']['full_name'] = 'Changed after preview'
        connection.execute('UPDATE passport_section_decisions SET proposal_json=?',(json.dumps(proposal),))
    with pytest.raises(ValueError,match='decision content changed'):
        confirm(store,decision)
    with store._read() as connection:
        assert connection.execute('SELECT MAX(profile_version) FROM candidate_profiles').fetchone()[0] == 1
        assert connection.execute('SELECT COUNT(*) FROM candidate_evidence').fetchone()[0] == 0


def test_section_change_supersedes_dependent_approvals_and_revokes_unused_grants(tmp_path, monkeypatch):
    from s5_test_support import package_case
    from src.workflow.domain import ApprovalRequest, ApprovalContext, ApprovalType
    store, workflow, _, approvals, _ = package_case(tmp_path,monkeypatch)
    profile = sections.create_profile(store,principal='sso:alice',operation_key='new',typed_token='CREATE')
    workflow.selected_profile_id = profile.profile_id
    workflow.candidate_profile_version = 1
    store.save_checkpoint(workflow.workflow_id,workflow.workflow_id,{'workflow':workflow})
    request = approvals.create_request(ApprovalRequest(workflow_id=workflow.workflow_id,approval_type=ApprovalType.RESUME,
        execution_mode=workflow.execution_mode,target_country=workflow.target_country,
        requested_action='review_candidate_match',context=ApprovalContext(artifact_digest='synthetic-match')))
    approvals.resolve(request.approval_id,'APPROVE',actor_id='sso:alice')
    confirm(store,stage(store,profile,'identity'))
    assert approvals.get_row(request.approval_id)['status'] == 'SUPERSEDED'
    with store._read() as connection:
        grant = connection.execute('SELECT revoked_at,used_at FROM execution_grants WHERE approval_id=?',(request.approval_id,)).fetchone()
        assert grant['revoked_at'] and not grant['used_at']
    assert sections.profile_blockers(store,workflow)


def test_confirmation_rolls_back_evidence_decision_and_vault_on_profile_write_failure(owned):
    import sqlite3
    store, profile = owned
    decision = stage(store,profile,'reusable_answers')
    with store.transaction() as connection:
        connection.execute("CREATE TRIGGER synthetic_failure BEFORE INSERT ON candidate_profiles WHEN NEW.profile_version=2 BEGIN SELECT RAISE(ABORT,'synthetic failure'); END")
    with pytest.raises(sqlite3.IntegrityError):
        confirm(store,decision)
    with store._read() as connection:
        assert connection.execute('SELECT COUNT(*) FROM candidate_evidence').fetchone()[0] == 0
        assert connection.execute('SELECT COUNT(*) FROM answer_vault WHERE profile_id=?',(profile.profile_id,)).fetchone()[0] == 0
        assert connection.execute('SELECT status FROM passport_section_decisions').fetchone()[0] == 'pending'
        assert connection.execute('SELECT MAX(profile_version) FROM candidate_profiles').fetchone()[0] == 1


def test_section_confirmation_refuses_source_answer_added_after_preview(tmp_path):
    from test_answer_learning import setup_question

    store, service, question_id = setup_question(tmp_path)
    profile = sections.create_profile(store, principal='sso:alice', operation_key='new', typed_token='CREATE')
    service.record_profile_scope('origin', profile.profile_id)
    decision = stage(store, profile, 'reusable_answers',
        values={'answers': [{'canonical_key': 'how_heard', 'country_code': 'US', 'answer': 'Board B'}]},
        scope={'country': 'US', 'purpose': 'application'})
    service.resolve_question(question_id, 'Board A', save_for_future_use=True)

    with pytest.raises(ValueError, match='source-bound answer'):
        confirm(store, decision)

    view = sections.browse(store, principal='sso:alice', profile_id=profile.profile_id)
    assert view['version'] == 1
    assert view['scoped_answers'][0]['answer'] == 'Board A'


def test_legacy_settings_vault_cannot_read_or_change_principal_rows(owned, monkeypatch):
    from src.agents.answer_vault import VaultAnswer, save_vault_answers
    from src.workflow import ui_server, vault_control

    store, profile = owned
    save_vault_answers(store, [
        VaultAnswer(canonical_key='first_name', answer='Private synthetic name', profile_id=profile.profile_id, country_code='DE'),
        VaultAnswer(canonical_key='first_name', answer='Legacy synthetic name', profile_id='legacy', country_code='DE'),
    ])
    row = vault_control.browse(store, profile_id=profile.profile_id)['rows'][0]
    monkeypatch.setattr(ui_server, 'get_ui_workflow_context', lambda: SimpleNamespace(store=store))
    edit_status, _, _ = ui_server.route_post('/api/answer-vault/edit', {
        'identity': row['identity'], 'row_revision': row['row_revision'],
        'value': 'Replacement', 'approve_reuse': True,
    })
    policy_status, _, _ = ui_server.route_post('/api/answer-vault/reuse-policy', {
        'profile_id': profile.profile_id, 'canonical_key': 'first_name', 'country_code': 'DE', 'mode': 'allow',
    })
    payload = vault_control.browse(store)
    assert {item['profile_id'] for item in payload['rows']} == {'legacy'}
    assert all(item['profile_id'] != profile.profile_id for item in payload['reuse_policies'])
    assert edit_status == 409
    assert policy_status == 409
    assert vault_control.browse(store, profile_id=profile.profile_id)['rows'][0]['answer'] == row['answer']



def test_future_reuse_does_not_remove_explicit_workflow_scope(owned):
    store, profile = owned
    decision = stage(store, profile, 'identity', future_reuse_approved=True,
        scope={'country': 'DE', 'purpose': 'application', 'workflow_id': 'bound'})
    confirm(store, decision)
    workflow = SimpleNamespace(selected_profile_id=profile.profile_id, candidate_profile_version=2,
        destination_country_code='DE', workflow_id='bound')
    assert sections.profile_for_workflow(store, workflow).full_name == 'Synthetic Candidate'
    workflow.workflow_id = 'other'
    assert sections.profile_for_workflow(store, workflow).full_name == ''


def test_package_evidence_requires_the_current_workflow_profile(owned):
    from src.workflow.passport import fact_authority_blockers
    from test_w18_save_reusable import _workflow

    store, profile = owned
    confirm(store, stage(store, profile, 'identity', future_reuse_approved=True))
    view = sections.browse(store, principal='sso:alice', profile_id=profile.profile_id)
    evidence_id = view['sections'][0]['source']
    _workflow(store, 'candidate-workflow')
    workflow = store.load_graph_state('candidate-workflow')['workflow']
    workflow.candidate_profile_version = 2
    workflow.selected_profile_id = profile.profile_id
    store.save_checkpoint(workflow.workflow_id, workflow.workflow_id, {'workflow': workflow})
    assert fact_authority_blockers(store, [evidence_id], permitted_use='resume',
        country='DE', workflow_id=workflow.workflow_id) == []
    foreign = sections.create_profile(store, principal='sso:bob', operation_key='new', typed_token='CREATE')
    workflow.selected_profile_id = foreign.profile_id
    store.save_checkpoint(workflow.workflow_id, workflow.workflow_id, {'workflow': workflow})
    assert fact_authority_blockers(store, [evidence_id], permitted_use='resume',
        country='DE', workflow_id=workflow.workflow_id)


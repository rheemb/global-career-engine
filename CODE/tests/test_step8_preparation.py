"""Phase 1 foundations only; no repeated-record browser filling."""
from __future__ import annotations

from src.workflow.domain import EmploymentEntry, EducationEntry


def test_legacy_history_roundtrip_has_stable_ids_without_inventing_current_status_or_gpa():
    job = EmploymentEntry(employer='Example', title='Engineer', start_date='2020', end_date='')
    school = EducationEntry(institution='Example University', degree='BSc')
    assert job.record_id
    assert job.is_current is None
    assert school.record_id
    assert school.gpa == '' and school.gpa_scale == ''
    assert EmploymentEntry.model_validate(job.model_dump()).record_id == job.record_id
    assert EducationEntry.model_validate(school.model_dump()).record_id == school.record_id
    assert job.start_date == '2020'  # no fabricated January/month


def test_record_ids_are_deterministic_and_distinguish_roles_at_the_same_employer():
    first = EmploymentEntry(employer='Example', title='Engineer', start_date='01/2020')
    same = EmploymentEntry(employer='Example', title='Engineer', start_date='01/2020')
    promoted = EmploymentEntry(employer='Example', title='Senior Engineer', start_date='01/2022')
    assert first.record_id == same.record_id
    assert first.record_id != promoted.record_id
    assert EmploymentEntry.model_validate({**first.model_dump(), 'title': 'Corrected title'}).record_id == first.record_id


def test_explicit_education_grade_preserves_its_scale_without_conversion():
    school = EducationEntry(institution='Example University', gpa='8.4', gpa_scale='10')
    assert school.gpa == '8.4' and school.gpa_scale == '10'


def test_source_metadata_does_not_imply_human_approval():
    job = EmploymentEntry(employer='Example', provenance={'employer': {
        'source_ref': 'registered-base.docx', 'source_digest': 'sha256:example', 'source_quote': 'Example',
    }})
    assert job.provenance['employer'].user_approved is False
    assert job.provenance['employer'].source_quote == 'Example'


def test_date_precision_and_readiness_never_invent_missing_facts_or_expose_values():
    from src.ingestion.history_readiness import date_precision, history_readiness
    from src.workflow.domain import CandidateProfile
    assert date_precision('1995') == 'year'
    assert date_precision('01/1995') == 'month'
    assert date_precision('1995-01-02') == 'day'
    assert date_precision('Present') == 'unknown'
    profile = CandidateProfile(employment=[EmploymentEntry(employer='PRIVATE EMPLOYER', title='PRIVATE TITLE', start_date='1995')])
    report = history_readiness(profile)
    assert report['education'] == {'count': 0, 'available': False, 'records': []}
    assert report['employment']['records'][0]['current_status_known'] is False
    assert 'PRIVATE' not in repr(report)
    assert report['employment']['records'][0]['unapproved_fields'] == ['employer', 'title', 'start_date']


def test_phone_device_type_cannot_inherit_phone_number_or_a_stale_phone_mapping(tmp_path):
    from src.agents.answer_resolver import AnswerResolver, canonical_key_for_question, save_question_mapping
    from src.workflow.domain import CandidateProfile
    from src.workflow.browser_models import BrowserField, OptionItem
    from src.db.workflow_store import WorkflowStore
    store = WorkflowStore(tmp_path / 'phase1.sqlite')
    label = 'Phone Device Type Select One Required'
    save_question_mapping(store, label, 'phone')
    resolver = AnswerResolver(CandidateProfile(approved_application_answers={'phone': '5550100'}), store=store)
    field = BrowserField(field_id='type', label=label, control='combobox', required=True,
                         options=[OptionItem(label=x, value=x) for x in ('Mobile', 'Home', 'Work')])
    result = resolver.resolve_field(field)
    assert canonical_key_for_question(label)[0] == 'phone_device_type'
    assert result.canonical_key == 'phone_device_type' and result.answer is None
    approved = AnswerResolver(CandidateProfile(approved_application_answers={'phone_device_type': 'Mobile'}))
    assert approved.resolve_field(field).answer == 'Mobile'


def test_sms_consent_is_optional_input_not_inferred_or_model_resolved():
    from src.agents.answer_resolver import AnswerResolver
    from src.agents.llm_resolve import is_sensitive_label
    from src.workflow.domain import CandidateProfile
    from src.workflow.browser_models import BrowserField
    result = AnswerResolver(CandidateProfile()).resolve_field(BrowserField(
        field_id='sms', label='SMS Opt-in', control='checkbox', required=False))
    assert result.canonical_key == 'sms_opt_in' and result.answer is None
    assert result.sensitive and not result.required
    assert is_sensitive_label('SMS Opt-in')


def test_pending_category_repair_clears_wrong_phone_expectation_without_answering(tmp_path):
    from test_astra_g2 import _store
    from src.agents.answer_resolver import QuestionResolution, ResolutionStatus
    from src.workflow.application_questions import ApplicationQuestionService
    from src.workflow.browser_models import BrowserField
    store, workflow = _store(tmp_path)
    service = ApplicationQuestionService(store)
    field = BrowserField(field_id='type', label='Phone Device Type Select One Required', control='combobox')
    qid = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep', field=field,
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT, question_text=field.label,
            canonical_key='phone', mismatch=True, expected_answer='5550100', expected_source='answer_vault'))
    assert service.refresh_pending_categories(workflow.workflow_id) == 1
    row = service.get_question(qid)
    assert row['canonical_key'] == 'phone_device_type' and row['status'] == 'needs_input'
    assert row['expected_answer_json'] == ''
    assert service._human_answer(qid) is None


def _approved_resume_case(tmp_path):
    import json
    from src.db.workflow_store import WorkflowStore
    from src.agents.resume_tailoring import ResumeDraft, DraftSection, DraftBullet, draft_digest
    from src.workflow.domain import WorkflowState, WorkflowInitiator, InitiatorSource, ExecutionMode, TargetCountry, ResumeVersion, ResumeKind, utc_now
    store = WorkflowStore(tmp_path / 'binding.sqlite')
    draft = ResumeDraft(draft_id='draft-phase1', workflow_id='wf-phase1', job_revision_id='rev-phase1',
                        sections=[DraftSection(name='Experience', bullets=[DraftBullet(text='Built a verified pipeline')])])
    draft = draft.model_copy(update={'digest': draft_digest(draft.sections, draft.claims, country=draft.country, template_version=draft.template_version)})
    version = ResumeVersion(version_id='version-phase1', workflow_id='wf-phase1', job_revision_id='rev-phase1',
                            kind=ResumeKind.TAILORED, digest=draft.digest)
    workflow = WorkflowState(workflow_id='wf-phase1', job_id='job-phase1', job_revision_id='rev-phase1',
        selected_profile_id='profile-phase1', target_country=TargetCountry.US, execution_mode=ExecutionMode.UI,
        initiator=WorkflowInitiator(source=InitiatorSource.UI), resume_versions=[version])
    store.ensure_case(workflow)
    store.save_checkpoint(workflow.workflow_id, workflow.workflow_id, {'workflow': workflow})
    with store.transaction() as conn:
        conn.execute('INSERT INTO resume_drafts (draft_id,workflow_id,job_revision_id,digest,payload_json,created_at) VALUES (?,?,?,?,?,?)',
                     (draft.draft_id, workflow.workflow_id, workflow.job_revision_id, draft.digest, draft.model_dump_json(), utc_now()))
        conn.execute("INSERT INTO approvals (approval_id,workflow_id,approval_type,status,requested_action,artifact_digest,created_at,updated_at,resolved_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     ('approval-phase1', workflow.workflow_id, 'RESUME', 'APPROVED', 'approve_tailored_resume', draft.digest, utc_now(), utc_now(), utc_now()))
    return store, workflow, draft


def test_rendered_pdf_pins_the_approved_version_and_does_not_overwrite_prior_bytes(tmp_path, monkeypatch):
    import json
    from src.workflow import artifacts
    from src.workflow.resume_provenance import verify_resume_binding
    from src.workflow.approval_readiness import request_material_review
    from s5_test_support import package_case, render_fixture
    store, workflow, draft, approvals, request = package_case(tmp_path, monkeypatch)
    assert approvals.resolve(request.approval_id, "APPROVE").status == "resolved"
    first = artifacts.generate_resume_pdf(store, workflow.workflow_id)
    first_artifact = store.list_artifacts(workflow.workflow_id)[-1]
    binding = json.loads(first_artifact['metadata_json'])['resume_binding']
    assert binding['resume_version_id'] == 'version-phase1'
    assert binding['tailored_digest'] == draft.digest and binding['approval_id'] == request.approval_id
    assert verify_resume_binding(store, workflow, first_artifact) == (True, '')
    from src.workflow.application_plan_builder import ApplicationPlanBuilder
    plan = ApplicationPlanBuilder(store).build(workflow,
        apply_url='https://example.wd1.myworkdayjobs.com/en-US/Careers/job/Role_R-123',
        resume_artifact_id=first_artifact['artifact_id'], require_resume_binding=True)
    assert plan.uploaded_documents[0].resume_version_id == 'version-phase1'
    assert plan.uploaded_documents[0].approval_id == request.approval_id
    assert plan.uploaded_documents[0].tailored_digest == draft.digest
    from pathlib import Path
    original = Path(first['pdf_path']).read_bytes()
    monkeypatch.setattr(artifacts, 'render_pdf', lambda html, path: render_fixture(html, path, b'%PDF-1.4 reviewed revision'))
    second_request = request_material_review(store, approvals, workflow.workflow_id)
    assert approvals.resolve(second_request.approval_id, "APPROVE").status == "resolved"
    second = artifacts.generate_resume_pdf(store, workflow.workflow_id)
    assert first['pdf_path'] != second['pdf_path']
    assert Path(first['pdf_path']).read_bytes() == original
    # Identical PDF bytes with a new approval binding need a distinct immutable
    # manifest reference; otherwise INSERT OR IGNORE retains stale metadata.
    second_bytes = Path(second['pdf_path']).read_bytes()
    monkeypatch.setattr(artifacts, 'render_pdf', lambda html, path: render_fixture(html, path, second_bytes))
    third_request = request_material_review(store, approvals, workflow.workflow_id)
    assert approvals.resolve(third_request.approval_id, "APPROVE").status == "resolved"
    third = artifacts.generate_resume_pdf(store, workflow.workflow_id)
    assert third['pdf_path'] != second['pdf_path']
    assert Path(second['pdf_path']).read_bytes() == second_bytes
    latest = store.list_artifacts(workflow.workflow_id)[-1]
    assert json.loads(latest['metadata_json'])['resume_binding']['approval_id'] == third_request.approval_id
    assert verify_resume_binding(store, workflow, latest)[0]


def test_binding_refuses_legacy_unbound_artifacts_and_tampered_bytes(tmp_path, monkeypatch):
    import json
    import hashlib
    from pathlib import Path
    from src.workflow.resume_provenance import resume_binding, verify_resume_binding
    from src.workflow import artifacts
    from s5_test_support import package_case
    store, workflow, draft, approvals, request = package_case(tmp_path, monkeypatch)
    pdf = tmp_path / 'resume.pdf'
    pdf.write_bytes(b'%PDF synthetic')
    artifact = {'workflow_id': workflow.workflow_id, 'kind': 'resume_pdf', 'ref': str(pdf),
                'digest': 'sha256:' + hashlib.sha256(pdf.read_bytes()).hexdigest(), 'metadata_json': '{}'}
    assert verify_resume_binding(store, workflow, artifact)[0] is False
    artifact['metadata_json'] = json.dumps({'resume_binding': resume_binding(store, workflow, draft.model_dump())})
    assert verify_resume_binding(store, workflow, artifact)[0] is False
    assert approvals.resolve(request.approval_id, "APPROVE").status == "resolved"
    assert artifacts.generate_resume_pdf(store, workflow.workflow_id)['ok']
    approved = next(a for a in store.list_artifacts(workflow.workflow_id) if a['kind'] == 'resume_pdf')
    assert verify_resume_binding(store, workflow, approved)[0] is True
    Path(approved['ref']).write_bytes(b'%PDF changed')
    assert verify_resume_binding(store, workflow, approved)[0] is False


def test_production_style_preparation_refuses_unbound_pdf_before_browser_creation(tmp_path):
    from src.workflow.application_preparation import ApplicationPreparationService
    store, workflow, draft = _approved_resume_case(tmp_path)
    store.record_artifact(workflow.workflow_id, 'resume_pdf', digest='sha256:legacy', ref=str(tmp_path / 'legacy.pdf'))
    def forbidden(_):
        raise AssertionError('unbound PDF cannot be uploaded by production preparation')
    service = ApplicationPreparationService(store, bridge_factory=forbidden, require_resume_binding=True)
    from destination_test_support import bind_destination
    bind_destination(store, workflow, 'https://example.wd1.myworkdayjobs.com/en-US/Careers/job/Role_R-123')
    result = service.prepare(workflow.workflow_id,
        apply_url='https://example.wd1.myworkdayjobs.com/en-US/Careers/job/Role_R-123')
    assert result.status == 'BLOCKED'
    assert 'fresh material review' in result.reason


def test_binding_rejects_revoked_approval_and_another_workflow(tmp_path):
    import json, hashlib
    from src.workflow.resume_provenance import resume_binding, verify_resume_binding
    store, workflow, draft = _approved_resume_case(tmp_path)
    pdf = tmp_path / 'resume.pdf'
    pdf.write_bytes(b'%PDF synthetic')
    artifact = {'workflow_id': workflow.workflow_id, 'kind': 'resume_pdf', 'ref': str(pdf),
        'digest': 'sha256:' + hashlib.sha256(pdf.read_bytes()).hexdigest(),
        'metadata_json': json.dumps({'resume_binding': resume_binding(store, workflow, draft.model_dump())})}
    assert not verify_resume_binding(store, workflow, {**artifact, 'workflow_id': 'different-workflow'})[0]
    assert resume_binding(store, workflow.model_copy(update={'selected_profile_id': ''}), draft.model_dump())['status'] == 'unbound'
    with store.transaction() as conn:
        conn.execute("UPDATE approvals SET status='REJECTED' WHERE approval_id='approval-phase1'")
    assert not verify_resume_binding(store, workflow, artifact)[0]


def test_draft_decision_is_row_scoped_and_in_progress_is_not_assumed_unsubmitted():
    from src.workflow.workday_duplicate import assess_applications
    url = 'https://example.wd1.myworkdayjobs.com/en-US/Careers/job/Role_R-123'
    snapshot = {'authenticated': True, 'complete': False, 'rows': [
        {'requisition_id': 'R-999', 'status': 'Submitted'}, {'requisition_id': 'R-00123', 'status': 'Not Submitted'}]}
    assert assess_applications(url, snapshot).action == 'resume_draft'
    snapshot['rows'][1]['status'] = 'Application Received'
    assert assess_applications(url, snapshot).action == 'submitted'
    snapshot['rows'][1]['status'] = 'In Progress'
    assert assess_applications(url, snapshot).action == 'unknown'
    snapshot['rows'] = snapshot['rows'][:1]
    assert assess_applications(url, snapshot).action == 'unknown'
    snapshot['complete'] = True
    assert assess_applications(url, snapshot).action == 'new_application'
    snapshot['authenticated'] = False
    assert assess_applications(url, snapshot).action == 'auth_required'


def test_verified_apply_routes_keep_the_same_requisition_for_draft_resumption():
    from src.workflow.workday_duplicate import assess_applications, requisition_id
    base = 'https://example.wd1.myworkdayjobs.com/en-US/Careers/job/Apply-Engineer_R-123'
    snapshot = {'authenticated': True, 'complete': False,
                'rows': [{'requisition_id': 'R-123', 'status': 'Not Submitted'}]}
    for suffix in ('', '/apply', '/apply/applyManually/'):
        assert requisition_id(base + suffix) == 'R-123'
        assert assess_applications(base + suffix, snapshot).action == 'resume_draft'


def test_application_guard_checks_exact_job_and_caches_only_verified_draft(tmp_path):
    from src.workflow.application_preparation import ApplicationPreparationService
    from src.workflow.browser_models import PageState
    from src.db.workflow_store import WorkflowStore
    service = ApplicationPreparationService(WorkflowStore(tmp_path / 'guard.sqlite'), bridge_factory=lambda _: None)
    target = 'https://example.wd1.myworkdayjobs.com/en-US/Careers/job/Apply-Engineer_R-123'
    class Bridge:
        calls = 0
        def workday_applications_snapshot(self, url, **kwargs):
            self.calls += 1
            return {'authenticated': True, 'complete': False, 'rows': [{'requisition_id': 'R-123', 'status': 'Not Submitted'}]}
    bridge = Bridge()
    guard = service._application_guard('wf', target)
    assert guard(bridge, PageState(url=target + '/apply')) == ''
    assert guard(bridge, PageState(url=target + '/apply/applicationQuestions')) == ''
    assert bridge.calls == 1
    assert guard(bridge, PageState(url=target.replace('R-123', 'R-124') + '/apply'))


def test_application_guard_accepts_locationless_same_posting_only(tmp_path):
    from src.workflow.application_preparation import ApplicationPreparationService
    from src.workflow.browser_models import PageState
    from src.db.workflow_store import WorkflowStore
    service = ApplicationPreparationService(WorkflowStore(tmp_path / 'alias.sqlite'), bridge_factory=lambda _: None)
    root = 'https://example.wd1.myworkdayjobs.com/en-US/Careers/job/'
    target = root + 'United-States---New-York/Engineer_4965638-1/'
    class Bridge:
        calls = 0
        def workday_applications_snapshot(self, url, **kwargs):
            self.calls += 1
            return {'authenticated': True, 'complete': False,
                    'rows': [{'requisition_id': '4965638', 'status': 'Not Submitted'}]}
    bridge = Bridge()
    guard = service._application_guard('wf', target)
    for url in (root + 'Engineer_4965638-1/apply', root + 'Engineer_4965638-1/apply/applicationQuestions'):
        assert guard(bridge, PageState(url=url)) == ''
    assert bridge.calls == 1
    for url in (root + 'Other_4965638-1/apply', root + 'Engineer_4965639-1/apply',
                root + 'Other-Location/Engineer_4965638-1/apply',
                root.replace('/Careers/', '/OtherCareers/') + 'Engineer_4965638-1/apply',
                root.replace('example.wd1', 'other.wd1') + 'Engineer_4965638-1/apply',
                root + 'Engineer_4965638-1/login', root + 'Engineer_4965638-1/applyEvil',
                root.replace('https:', 'http:') + 'Engineer_4965638-1/apply'):
        assert guard(bridge, PageState(url=url))


def test_signup_wall_routes_to_visible_signin_for_approved_existing_credentials_without_registering(tmp_path):
    from test_workday_flow import _JourneyTransport, _JourneyProvider, _agent, _page, _fields
    from src.agents.application_browser import BrowserPreparation
    from src.workflow.account_attempts import AttemptLog
    class Transport(_JourneyTransport):
        def call(self, tool, params):
            if tool == 'click' and str(params.get('label','')).casefold() == 'sign in':
                self.calls.append((tool, dict(params)))
                self.state = 'signin'
                return {'clicked':'Sign In', 'fingerprint':'signin'}
            return super().call(tool, params)
    provider = _JourneyProvider()
    provider.portal_credentials = {'email':'operator@example.test', 'password':'synthetic'}
    transport = Transport()
    agent = _agent(transport, provider, attempt_log=AttemptLog(tmp_path / 'attempts.jsonl'), attempt_tenant='example')
    state = _page('create').model_copy(update={'buttons':['Create Account','Sign In']})
    agent.current_url = state.url
    assert agent._workday_route(state, _fields('create'), BrowserPreparation(status='FAILED')) is True
    assert transport.state == 'signin' and transport.values == {}
    assert not transport.account_created


def test_uncertain_creation_cannot_switch_to_signin_from_signup_wall(tmp_path):
    from test_workday_flow import _JourneyTransport, _JourneyProvider, _agent, _page, _fields
    from src.agents.application_browser import BrowserPreparation
    from src.workflow.account_attempts import AttemptLog
    log = AttemptLog(tmp_path / 'attempts.jsonl')
    log.record('example', 'create_submitted')
    provider = _JourneyProvider()
    provider.portal_credentials = {'email':'operator@example.test', 'password':'synthetic'}
    transport = _JourneyTransport()
    agent = _agent(transport, provider, attempt_log=log, attempt_tenant='example')
    state = _page('create').model_copy(update={'buttons':['Create Account','Sign In']})
    agent.current_url = state.url
    prep = BrowserPreparation(status='FAILED')
    assert agent._workday_route(state, _fields('create'), prep) is False
    assert not any(tool == 'click' for tool, params in transport.calls)

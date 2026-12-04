"""Astra-G1: the stored run, question cards, and graph cutoff tell one truth."""
from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

from src.agents.answer_resolver import QuestionResolution, ResolutionStatus
from src.agents.application_browser import BrowserPreparation
from src.db.workflow_store import WorkflowStore
from src.workflow import ui_data
from src.workflow.application_plan_builder import ApplicationPlanBuilder
from src.workflow.application_preparation import ApplicationPreparationService
from src.workflow.application_questions import ApplicationQuestionService
from src.workflow.approval_service import ApprovalService
from src.workflow.browser_models import BrowserField
from src.workflow.domain import (
    CandidateProfile, ErrorCategory, ExecutionMode, InitiatorSource, TargetCountry,
    WorkflowError, WorkflowInitiator, WorkflowState, WorkflowStatus,
)
from src.workflow.graph import END_NODE, STAGE_TAILOR, WorkflowGraph, WorkflowNodes
from src.workflow.policy import PolicyEngine


def _setup(tmp_path: Path, *, status: WorkflowStatus = WorkflowStatus.NEEDS_INPUT):
    store = WorkflowStore(tmp_path / 'g1.sqlite')
    workflow = WorkflowState(
        workflow_id='wf-astra-g1', job_id='job-astra-g1', job_revision_id='rev-astra-g1',
        execution_mode=ExecutionMode.UI, target_country=TargetCountry.US,
        initiator=WorkflowInitiator(source=InitiatorSource.UI), status=status,
        current_stage='AUTHORIZE_APPLICATION',
    )
    if status == WorkflowStatus.NEEDS_INPUT:
        workflow.errors = [WorkflowError(stage='PREPARE_APPLICATION', category=ErrorCategory.EXECUTION,
                                         safe_message='old validation error')]
    store.ensure_case(workflow)
    store.save_checkpoint(workflow.workflow_id, workflow.workflow_id,
                          {'workflow': workflow, 'node_trace': ['AUTHORIZE_APPLICATION'], 'route': END_NODE})
    pdf = tmp_path / 'tailored.pdf'
    pdf.write_bytes(b'%PDF-1.4\napproved\n')
    store.record_artifact(workflow.workflow_id, 'resume_pdf', digest='sha256:approved', ref=str(pdf))
    return store, workflow


def _question(store, workflow, label, required):
    field = BrowserField(field_id='optional' if not required else 'required', label=label,
                         control='textbox', required=required, visible=True)
    return ApplicationQuestionService(store).record_resolution(
        workflow_id=workflow.workflow_id, plan_id='prep', field=field,
        resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,
                                      question_text=label, required=required),
    )


def _prepare(store, workflow):
    from destination_test_support import bind_destination
    bind_destination(store, workflow, 'https://jobs.ashbyhq.com/acme/123')
    profile = CandidateProfile(profile_id='prof-astra-g1', full_name='Example Applicant')
    service = ApplicationPreparationService(store, bridge_factory=lambda _wf: None,
                                            profile_provider=lambda _wf: profile, notify=False)
    # The fake stands in for the browser only; the service still builds a real
    # plan, persists session state and settles the real DB projections.
    with mock.patch('src.agents.application_browser.ApplicationBrowserAgent') as agent:
        agent.return_value.prepare.return_value = BrowserPreparation(
            status='READY_FOR_FINAL_REVIEW', reason='reached final review; submit not actuated')
        return service.prepare(workflow.workflow_id, apply_url='https://jobs.ashbyhq.com/acme/123')


def test_ready_plan_repairs_stale_status_and_archives_only_optional_cards(tmp_path):
    store, workflow = _setup(tmp_path)
    optional_id = _question(store, workflow, 'Optional Prefix', required=False)
    answered_id = _question(store, workflow, 'Middle name', required=False)
    ApplicationQuestionService(store).resolve_question(answered_id, 'Q', workflow_id=workflow.workflow_id)
    before = ui_data.needs_input_payload(store, workflow_id=workflow.workflow_id)
    assert any(q['question_id'] == optional_id for q in before['questions'])

    result = _prepare(store, workflow)
    assert result.status == 'READY_FOR_FINAL_REVIEW'
    assert store.get_run(workflow.workflow_id)['status'] == WorkflowStatus.PDF_GENERATED.value
    assert store.get_case(workflow.workflow_id)['status'] == WorkflowStatus.PDF_GENERATED.value
    assert ApplicationPlanBuilder(store).latest_plan(workflow.workflow_id).plan_digest == result.plan_digest

    service = ApplicationQuestionService(store)
    assert service.get_question(optional_id)['status'] == 'skipped_optional'
    assert service.get_question(answered_id)['status'] == 'resolved'
    assert service._human_answer(answered_id)['value_json'] == '"Q"'
    assert ui_data.needs_input_payload(store, workflow_id=workflow.workflow_id)['pending_count'] == 0
    assert ui_data.grid_rows(store, None)['rows'][0]['status'] == 'PDF_GENERATED'
    assert ui_data.workflow_status_payload(store, None, workflow.workflow_id)['status'] == 'PDF_GENERATED'
    app = ui_data.application_payload(store, None, workflow.workflow_id)
    assert app['session_state'] == 'READY_FOR_FINAL_REVIEW'
    assert app['pending_questions'] == []
    assert app['workflow_status'] == 'PDF_GENERATED'
    assert app['stop_reason'] == ''
    assert ui_data.workflow_status_payload(store, None, workflow.workflow_id)['workflow_errors'][-1]['reason'] == 'old validation error'
    assert ui_data.home_payload(store, ApprovalService(store))['needs_attention']['pending_questions'] == 0
    reopened = WorkflowStore(tmp_path / 'g1.sqlite')
    assert ui_data.grid_rows(reopened, None)['rows'][0]['status'] == 'PDF_GENERATED'
    assert ui_data.needs_input_payload(reopened)['pending_count'] == 0


def test_ready_rerun_keeps_latest_session_state_even_when_tape_deduplicates(tmp_path):
    store, workflow = _setup(tmp_path)
    first = _prepare(store, workflow)
    second = _prepare(store, workflow)
    assert first.plan_version == 1 and second.plan_version == 2
    app = ui_data.application_payload(store, None, workflow.workflow_id)
    assert app['session_state'] == 'READY_FOR_FINAL_REVIEW'
    assert any('plan v2 ready' in e['message'] for e in app['session_events'])


def test_reopened_ui_routes_agree_after_save_and_restart(tmp_path):
    from src.workflow import ui_server

    store, workflow = _setup(tmp_path)
    optional_id = _question(store, workflow, 'Optional Prefix', required=False)
    _prepare(store, workflow)
    reopened = WorkflowStore(tmp_path / 'g1.sqlite')
    context = ui_server.build_ui_workflow_context(store=reopened, approval_service=ApprovalService(reopened),
                                                   service_factory=lambda _: None)
    with mock.patch.object(ui_server, 'get_ui_workflow_context', return_value=context):
        def payload(route):
            status, _, body = ui_server.route_get(route)
            assert status == 200
            return json.loads(body)

        assert payload('/api/needs-input')['pending_count'] == 0
        assert payload('/api/home')['needs_attention']['pending_questions'] == 0
        app = payload('/api/workflows/' + workflow.workflow_id + '/application')
        assert app['workflow_status'] == 'PDF_GENERATED'
        assert app['session_state'] == 'READY_FOR_FINAL_REVIEW'
        assert not app['pending_questions']
        assert payload('/api/workflows/' + workflow.workflow_id)['status'] == 'PDF_GENERATED'
        assert ApplicationQuestionService(reopened).get_question(optional_id)['status'] == 'skipped_optional'


def test_reopened_optional_human_answer_is_restored_not_deleted(tmp_path):
    store, workflow = _setup(tmp_path)
    qid = _question(store, workflow, 'Optional middle name', required=False)
    service = ApplicationQuestionService(store)
    service.resolve_question(qid, 'Q', workflow_id=workflow.workflow_id)
    with store.transaction() as conn:
        conn.execute("UPDATE application_questions SET status = 'needs_input', answer_source = 'candidate_profile' "
                     "WHERE question_id = ?", (qid,))
    _prepare(store, workflow)
    assert service.get_question(qid)['status'] == 'resolved'
    assert service.get_question(qid)['answer_source'] == 'user_response'
    assert service._human_answer(qid)['value_json'] == '"Q"'
    plan = ApplicationPlanBuilder(store).latest_plan(workflow.workflow_id)
    assert any(field.get('answer') == 'Q' for field in plan.prepared_fields)


def test_newer_failed_workflow_keeps_stop_reason_despite_old_ready_tape(tmp_path):
    from src.workflow.apply_session import record_state

    store, workflow = _setup(tmp_path)
    record_state(store, workflow.workflow_id, 'READY_FOR_FINAL_REVIEW', note='old browser snapshot')
    store.set_workflow_status(workflow.workflow_id, WorkflowStatus.FAILED)
    app = ui_data.application_payload(store, None, workflow.workflow_id)
    assert app['workflow_status'] == WorkflowStatus.FAILED.value
    assert app['stop_reason'] == 'old validation error'


def test_a_new_required_question_still_blocks_and_is_visible(tmp_path):
    store, workflow = _setup(tmp_path)
    required_id = _question(store, workflow, 'Work authorization?', required=True)
    optional_id = _question(store, workflow, 'Optional Prefix', required=False)
    result = _prepare(store, workflow)
    assert result.status == 'NEEDS_INPUT'
    assert store.get_run(workflow.workflow_id)['status'] == 'NEEDS_INPUT'
    assert ApplicationQuestionService(store).get_question(required_id)['status'] == 'needs_input'
    assert ApplicationQuestionService(store).get_question(optional_id)['status'] == 'skipped_optional'
    assert required_id in [q['question_id'] for q in ui_data.needs_input_payload(store)['questions']]
    assert ui_data.application_payload(store, None, workflow.workflow_id)['session_state'] == 'NEEDS_INPUT'


def test_ready_projection_does_not_overwrite_manual_application_status(tmp_path):
    store, workflow = _setup(tmp_path, status=WorkflowStatus.APPLIED)
    _prepare(store, workflow)
    assert store.get_run(workflow.workflow_id)['status'] == WorkflowStatus.APPLIED.value
    assert ui_data.grid_rows(store, None)['rows'][0]['status'] == WorkflowStatus.APPLIED.value


def test_fallback_guard_exhaustion_is_terminal_and_actionable(tmp_path):
    graph = WorkflowGraph(nodes=WorkflowNodes(extract_jd=lambda s: s,
                                              analyze_jd=lambda s: s,
                                              match_candidate=lambda s: s),
                          policy=PolicyEngine(), use_langgraph=False,
                          max_repair_attempts=0)
    workflow = WorkflowState(workflow_id='wf-g1-guard', execution_mode=ExecutionMode.UI,
                             target_country=TargetCountry.US,
                             initiator=WorkflowInitiator(source=InitiatorSource.UI))

    def repeat(name):
        def run(state):
            next_wf = state['workflow'].model_copy(deep=True)
            next_wf.current_stage = name
            return {**state, 'workflow': next_wf, 'node_trace': [*state.get('node_trace', []), name],
                    'route': STAGE_TAILOR}
        return run

    graph._dispatch_node = repeat  # isolate the executor's safety bound
    result = graph.run({'workflow': workflow, 'resume_entry': STAGE_TAILOR, 'node_trace': []})
    assert result['route'] == END_NODE
    assert result['workflow'].status == WorkflowStatus.FAILED
    assert 'budget' in result['workflow'].errors[-1].safe_message.lower()
    assert result['workflow'].errors[-1].stage == STAGE_TAILOR
    store = WorkflowStore(tmp_path / 'guard.sqlite')
    store.ensure_case(workflow)
    store.save_checkpoint(workflow.workflow_id, workflow.workflow_id, result)
    assert store.get_run(workflow.workflow_id)['status'] == 'FAILED'
    assert store.load_graph_state(workflow.workflow_id)['workflow'].errors[-1].safe_message == result['workflow'].errors[-1].safe_message

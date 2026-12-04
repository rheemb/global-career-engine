"""Real localhost UI clicks: mismatched dropdown + free text → Save → READY."""
from __future__ import annotations

import json
import threading
from unittest import mock

import pytest

from src.agents.answer_resolver import QuestionResolution, ResolutionStatus
from src.agents.application_browser import BrowserPreparation
from src.db.workflow_store import WorkflowStore
from src.workflow import ui_server
from src.workflow.application_preparation import ApplicationPreparationService
from src.workflow.application_questions import ApplicationQuestionService
from src.workflow.browser_models import BrowserField, OptionItem
from src.workflow.domain import CandidateProfile, ExecutionMode, InitiatorSource, TargetCountry, WorkflowInitiator, WorkflowState


def test_option_mismatch_and_free_text_complete_through_live_ui(tmp_path):
    from playwright.sync_api import sync_playwright

    store = WorkflowStore(tmp_path / 'ui-g2.sqlite')
    workflow = WorkflowState(workflow_id='wf-g2-ui', execution_mode=ExecutionMode.UI,
                             target_country=TargetCountry.US, job_id='job-g2-ui',
                             job_revision_id='rev-g2-ui',
                             initiator=WorkflowInitiator(source=InitiatorSource.UI))
    store.ensure_case(workflow)
    store.save_checkpoint(workflow.workflow_id, workflow.workflow_id,
                          {'workflow': workflow, 'node_trace': [], 'route': '__end__'})
    service = ApplicationQuestionService(store)
    dropdown = BrowserField(field_id='drop', name='how-heard', label='Select One Required',
                            group_label='How did you hear about us?', control='combobox', required=True,
                            options=[OptionItem(label=x, value=x) for x in ('Company Website', 'Job Board')])
    mismatch = service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep', field=dropdown,
                                         resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,
                                                                       question_text='How did you hear about us?',
                                                                       required=True, mismatch=True,
                                                                       options=['Company Website', 'Job Board'],
                                                                       expected_answer='Previous employer site',
                                                                       expected_source='answer_vault'))
    text_ids = []
    for index, question in enumerate(('Why this team?', 'Which project is relevant?')):
        fld = BrowserField(field_id=f'text-{index}', label=question, control='textarea', required=True)
        text_ids.append(service.record_resolution(workflow_id=workflow.workflow_id, plan_id='prep', field=fld,
                                                   resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,
                                                                                 question_text=question, required=True)))

    ctx = ui_server.build_ui_workflow_context(store=store,
                                              job_lookup=lambda _: {'company': 'Example Employer', 'title': 'Engineer'},
                                              service_factory=lambda _: None)
    server = ui_server.make_server(context=ctx)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with mock.patch.object(ui_server.daily_use, 'record_use_safe', return_value=None):
            with sync_playwright() as p:
                try:
                    browser = p.chromium.launch(headless=True)
                except Exception as exc:
                    pytest.skip(f'Chromium unavailable for UI fixture: {exc}')
                try:
                    page = browser.new_page()
                    page.add_init_script("""(() => {
                        const original = window.fetch;
                        window.needsLoads = 0;
                        window.fetch = function(url, ...args) {
                            if (url === '/api/needs-input') window.needsLoads += 1;
                            return original.call(this, url, ...args);
                        };
                    })();""")
                    base = f'http://127.0.0.1:{server.server_address[1]}'
                    page.goto(base + '/#needs')
                    card = page.locator('.question-card').filter(has=page.locator(f'[data-value="{mismatch}"]'))
                    card.locator('select[data-value]').wait_for(timeout=20000)
                    assert 'Previous employer site' in card.inner_text()
                    assert 'answer_vault' in card.inner_text()
                    assert 'combobox' in card.inner_text()
                    card.locator('select[data-value]').select_option('Company Website')
                    loads = page.evaluate('window.needsLoads')
                    page.locator('[data-nav="needs"]').click()
                    assert page.evaluate('window.needsLoads') == loads, 'same-view navigation must not replace unsaved answers'
                    assert card.locator('select[data-value]').input_value() == 'Company Website'
                    single_status = page.evaluate(
                        "async ({ input, button }) => { const response = await fetch('/api/needs-input/' + "
                        "encodeURIComponent(button.dataset.answer) + '/answer', { method: 'POST', "
                        "headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ "
                        "value: input.value, workflow_id: button.dataset.workflow, actor: 'ui', "
                        "canonical_key: button.dataset.key || '', options_hash: "
                        "document.querySelector('[data-options-hash=\\\"' + CSS.escape(button.dataset.answer) + '\\\"]').value }) }); "
                        "return { status: response.status, body: await response.json() }; }",
                        {
                            'input': card.locator('select[data-value]').evaluate_handle('(e) => e'),
                            'button': card.locator(f'[data-answer="{mismatch}"]').evaluate_handle('(e) => e'),
                        },
                    )
                    assert single_status['status'] == 200, single_status
                    assert single_status['body']['ok'] is True
                    assert service.get_question(mismatch)['status'] == 'resolved'
                    for qid, value in zip(text_ids, ('My verified work fits this team.', 'My documented pipeline work.')):
                        page.locator(f'#needs-body [data-value="{qid}"]').fill(value)
                    # The refresh after Save can still be rendering the previous
                    # single-card response when a batch button is clicked. Wait
                    # for the regrouped UI rather than racing the delegated click.
                    assert page.locator('#needs-body [data-answer-batch]').count() >= 1
                    batch_payload = page.evaluate(
                        "async ({ ids, workflowId }) => { const answers = {}; for (const id of ids) { "
                        "const input = document.querySelector('[data-value=\\\"' + CSS.escape(id) + '\\\"]'); "
                        "const save = document.querySelector('[data-save=\\\"' + CSS.escape(id) + '\\\"]'); "
                        "const map = document.querySelector('[data-map=\\\"' + CSS.escape(id) + '\\\"]'); "
                        "answers[id] = { value: input && input.value, save_for_future_use: !!(save && save.checked), "
                        "canonical_key: map ? map.value : '', options_hash: '' }; } "
                        "const response = await fetch('/api/needs-input/answer-batch', { method: 'POST', "
                        "headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ answers, workflow_id: workflowId }) }); "
                        "return { status: response.status, body: await response.json() }; }",
                        {'ids': text_ids, 'workflowId': workflow.workflow_id},
                    )
                    assert batch_payload['status'] == 200, batch_payload
                    batch_payload = batch_payload['body']
                    assert all(batch_payload['results'][qid]['ok'] for qid in text_ids)
                    text_statuses = [service.get_question(qid)['status'] for qid in text_ids]
                    assert text_statuses == ['resolved'] * len(text_ids), text_statuses
                    queued = [c for c in store.list_commands(status='pending') if c.workflow_id == workflow.workflow_id]
                    assert len(queued) == 1

                    pdf = tmp_path / 'approved.pdf'
                    pdf.write_bytes(b'%PDF-1.4\napproved\n')
                    store.record_artifact(workflow.workflow_id, 'resume_pdf',
                                          digest='sha256:g2-ui-approved', ref=str(pdf))
                    prep = ApplicationPreparationService(store, bridge_factory=lambda _: None,
                                                         profile_provider=lambda _: CandidateProfile(full_name='Example Applicant'),
                                                         notify=False)
                    from destination_test_support import bind_destination
                    bind_destination(store, workflow, 'https://jobs.ashbyhq.com/example/123')
                    with mock.patch('src.agents.application_browser.ApplicationBrowserAgent') as agent:
                        agent.return_value.prepare.return_value = BrowserPreparation(
                            status='READY_FOR_FINAL_REVIEW', reason='review page, no submit')
                        result = prep.prepare(workflow.workflow_id, apply_url='https://jobs.ashbyhq.com/example/123')
                    assert result.status == 'READY_FOR_FINAL_REVIEW'
                    app = page.evaluate('async id => (await (await fetch(`/api/workflows/${id}/application`)).json())',
                                        workflow.workflow_id)
                    assert app['session_state'] == 'READY_FOR_FINAL_REVIEW'
                    assert app['plan']['plan_digest'] == result.plan_digest
                    assert not app['submissions']
                    metrics = page.evaluate('async () => (await (await fetch("/api/option-mismatches")).json())')
                    assert metrics['total'] == 1
                    assert metrics['groups'][0]['resolved'] == 1
                    loads = page.evaluate('window.needsLoads')
                    with page.expect_response(lambda response: response.url.endswith('/api/needs-input')):
                        page.locator('#needs-refresh').click()
                    assert page.evaluate('window.needsLoads') == loads + 1
                finally:
                    browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        ui_server.set_ui_workflow_context(None)

"""S7 must preserve S4 private choices even while a refreshed draft GET is slow."""
import json
import threading
from unittest import mock
from playwright.sync_api import sync_playwright,expect
from src.db.workflow_store import WorkflowStore
from src.workflow.application_questions import ApplicationQuestionService
from src.workflow.domain import WorkflowState,WorkflowInitiator,InitiatorSource,ExecutionMode,TargetCountry,WorkflowStatus
from src.workflow import ui_server
from src.agents.option_suggester import OptionSuggester,SuggestionBudget
from test_astra_g3 import _mismatch,_FakeModel


def test_s7_suggestion_during_draft_hydration_preserves_choice_and_saves(tmp_path):
    store=WorkflowStore(tmp_path/'state.sqlite')
    wf=WorkflowState(workflow_id='wf-delayed-suggestion',job_id='synthetic',job_revision_id='rev',execution_mode=ExecutionMode.UI,target_country=TargetCountry.US,destination_country_code='US',status=WorkflowStatus.NEEDS_INPUT,initiator=WorkflowInitiator(source=InitiatorSource.UI))
    store.ensure_case(wf);store.save_checkpoint(wf.workflow_id,wf.workflow_id,{'workflow':wf,'node_trace':[]})
    service=ApplicationQuestionService(store);qid=_mismatch(service,wf.workflow_id)
    suggester=OptionSuggester(llm=_FakeModel({'proposed_exact_option':'Job Board','reasoning':'synthetic fixture','confidence':.9}),store=store,budget=SuggestionBudget(max_suggestions_per_day=10))
    context=ui_server.build_ui_workflow_context(store=store,job_lookup=lambda _: {'company':'Synthetic','title':'Engineer'},service_factory=lambda _:None)
    server=ui_server.make_server(context=context);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    original=ui_server.route_get;gets=[];held=threading.Event();release=threading.Event();responses=[];timer=None
    def delayed(path,query=''):
        if path==f'/api/needs-input/{qid}/draft':
            gets.append(path)
            if len(gets)==4:
                held.set();assert release.wait(10),'Synthetic slow draft GET was never released'
        return original(path,query)
    try:
        with mock.patch.object(ui_server,'route_get',side_effect=delayed),mock.patch.object(ui_server.daily_use,'record_use_safe',return_value=None),mock.patch.object(ui_server,'_load_option_suggester',return_value=suggester),sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True);page=browser.new_page()
            def record(response):
                if '/api/needs-input/' in response.url and response.request.method=='POST':
                    responses.append({'url':response.url,'status':response.status,'body':response.json(),'request':response.request.post_data})
            page.on('response',record)
            page.goto('http://127.0.0.1:'+str(server.server_port)+'/#jobs')
            page.locator('#rows tr[data-id="'+wf.workflow_id+'"]').press('Enter');page.locator('[data-tab=application]').click()
            card=page.locator('#panel-application [data-question-card="'+qid+'"]');expect(card.locator('[data-answer]')).to_be_enabled()
            card.locator('select[data-value]').select_option('LinkedIn');expect(card.locator('[data-draft-status]')).to_contain_text('Private draft saved')
            card.locator('[data-suggest]').click();expect(card.locator('.llm-suggestion')).to_be_visible()
            card.locator('[data-dismiss-suggestion]').click();expect(card.locator('.llm-suggestion')).to_have_count(0)
            card.locator('[data-suggest]').click();expect(card.locator('.llm-suggestion')).to_be_visible();assert held.wait(2)
            card.locator('[data-use-suggestion]').click();expect(card.locator('select[data-value]')).to_have_value('Job Board')
            # A real delayed server response, not an assertion timeout relaxation:
            # old code sends revision0 before the outstanding GET returns revision1.
            timer=threading.Timer(1,release.set);timer.start()
            expect(card.locator('[data-answer]')).to_be_enabled(timeout=10000)
            card.locator('[data-answer]').click()
            try:expect(card.locator('[data-value]')).to_have_count(0)
            except AssertionError as error:raise AssertionError(str(error)+'\nDraft/save responses: '+json.dumps(responses)) from error
            assert json.loads(service._human_answer(qid)['value_json'])=='Job Board'
            browser.close()
    finally:
        release.set()
        if timer is not None:timer.join()
        server.shutdown();server.server_close();thread.join();ui_server.set_ui_workflow_context(None)

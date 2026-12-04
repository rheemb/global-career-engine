import threading,json
from unittest import mock
from playwright.sync_api import sync_playwright,expect
from src.db.workflow_store import WorkflowStore
from src.workflow.application_questions import ApplicationQuestionService
from src.workflow.domain import WorkflowState,WorkflowInitiator,InitiatorSource,ExecutionMode,TargetCountry,WorkflowStatus
from src.workflow import ui_server
from src.agents.option_suggester import OptionSuggester,SuggestionBudget
from test_astra_g3 import _mismatch,_FakeModel

def test_drawer_suggestion_preserves_private_choice(tmp_path):
 store=WorkflowStore(tmp_path/'state.sqlite');wf=WorkflowState(workflow_id='wf-drawer-suggestion',job_id='synthetic',job_revision_id='rev',execution_mode=ExecutionMode.UI,target_country=TargetCountry.US,destination_country_code='US',status=WorkflowStatus.NEEDS_INPUT,initiator=WorkflowInitiator(source=InitiatorSource.UI))
 store.ensure_case(wf);store.save_checkpoint(wf.workflow_id,wf.workflow_id,{'workflow':wf,'node_trace':[]})
 service=ApplicationQuestionService(store);qid=_mismatch(service,wf.workflow_id)
 suggester=OptionSuggester(llm=_FakeModel({'proposed_exact_option':'Job Board','reasoning':'synthetic fixture','confidence':.9}),store=store,budget=SuggestionBudget(max_suggestions_per_day=10))
 ctx=ui_server.build_ui_workflow_context(store=store,job_lookup=lambda _: {'company':'Synthetic','title':'Engineer'},service_factory=lambda _:None)
 server=ui_server.make_server(context=ctx);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
 try:
  with mock.patch.object(ui_server.daily_use,'record_use_safe',return_value=None),mock.patch.object(ui_server,'_load_option_suggester',return_value=suggester),sync_playwright() as p:
   browser=p.chromium.launch(headless=True);page=browser.new_page();base='http://127.0.0.1:'+str(server.server_address[1]);page.goto(base+'/#jobs')
   page.locator('#rows tr[data-id="'+wf.workflow_id+'"]').press('Enter');page.locator('[data-tab="application"]').click()
   card=page.locator('#panel-application [data-question-card="'+qid+'"]');expect(card.locator('[data-answer]')).to_be_enabled()
   card.locator('select[data-value]').select_option('LinkedIn');expect(card.locator('[data-draft-status]')).to_contain_text('Private draft saved')
   card.locator('[data-suggest]').click();expect(card.locator('.llm-suggestion')).to_be_visible(timeout=10000)
   expect(card.locator('select[data-value]')).to_have_value('LinkedIn')
   card.locator('[data-dismiss-suggestion]').click();expect(card.locator('.llm-suggestion')).to_have_count(0)
   expect(card.locator('select[data-value]')).to_have_value('LinkedIn')
   card.locator('[data-suggest]').click();expect(card.locator('.llm-suggestion')).to_be_visible()
   card.locator('[data-use-suggestion]').click();expect(card.locator('select[data-value]')).to_have_value('Job Board')
   card.locator('[data-answer]').click();expect(card.locator('[data-value]')).to_have_count(0)
   assert json.loads(service._human_answer(qid)['value_json'])=='Job Board';browser.close()
 finally:server.shutdown();server.server_close();thread.join();ui_server.set_ui_workflow_context(None)


def test_suggestion_metadata_does_not_stale_a_private_choice(tmp_path):
 from src.workflow import application_drafts as drafts
 store=WorkflowStore(tmp_path/'metadata.sqlite');service=ApplicationQuestionService(store)
 qid=_mismatch(service,'wf-meta');q=service.get_question(qid)
 drafts.save_draft(store,q,'LinkedIn',options_hash=q['options_hash'],expected_revision=0)
 service.clear_suggestion(qid)
 assert drafts.load_draft(store,service.get_question(qid))['stale'] is False


def test_draft_transport_failure_is_honest_and_retryable(tmp_path):
 from test_ui_question_drafts import _question
 store=WorkflowStore(tmp_path/'draft-network.sqlite');wf=WorkflowState(workflow_id='wf-draft-network',job_id='synthetic',job_revision_id='rev',execution_mode=ExecutionMode.UI,target_country=TargetCountry.US,destination_country_code='US',status=WorkflowStatus.NEEDS_INPUT,initiator=WorkflowInitiator(source=InitiatorSource.UI))
 store.ensure_case(wf);store.save_checkpoint(wf.workflow_id,wf.workflow_id,{'workflow':wf,'node_trace':[]});_question(store,'network-draft',wf=wf.workflow_id,control='textbox',options=[])
 ctx=ui_server.build_ui_workflow_context(store=store,job_lookup=lambda _: {'company':'Synthetic','title':'Engineer'},service_factory=lambda _:None)
 server=ui_server.make_server(context=ctx);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
 try:
  with sync_playwright() as pw:
   browser=pw.chromium.launch(headless=True);page=browser.new_page();page.goto('http://127.0.0.1:'+str(server.server_address[1])+'/#needs')
   card=page.locator('[data-question-card="network-draft"]');expect(card.locator('[data-answer]')).to_be_enabled()
   failed=[]
   def outage(route):
    if route.request.method=='POST' and not failed:failed.append(True);route.fulfill(status=503,content_type='application/json',body='{"error":"synthetic draft outage"}')
    else:route.continue_()
   page.route('**/api/needs-input/network-draft/draft',outage)
   card.locator('textarea').fill('retained through outage')
   status=card.locator('[data-draft-status]');expect(status).to_contain_text('synthetic draft outage')
   assert 'conflict copy' not in status.inner_text()
   with store._read() as c:assert c.execute('SELECT COUNT(*) FROM application_question_drafts').fetchone()[0]==0
   expect(card.locator('textarea')).to_have_value('retained through outage')
   card.locator('[data-draft-retry]').click();expect(status).to_contain_text('Private draft saved')
   card.locator('[data-answer]').click();expect(card.locator('[data-value]')).to_have_count(0)
   with store._read() as c:assert c.execute('SELECT COUNT(*) FROM human_application_answers').fetchone()[0]==1
   browser.close()
 finally:server.shutdown();server.server_close();thread.join();ui_server.set_ui_workflow_context(None)

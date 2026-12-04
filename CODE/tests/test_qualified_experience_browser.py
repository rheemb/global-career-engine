"""Actual local Node/Chromium fill and read-back; no employer/IdP/provider."""
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import threading

import pytest

from src.agents.answer_resolver import AnswerResolver
from src.agents.application_browser import ApplicationBrowserAgent,ResolverAnswerProvider
from src.workflow.browser_bridge import BrowserBridge,StdioTransport
from src.workflow.domain import CandidateProfile
from src.workflow.application_questions import ApplicationQuestionService
from test_qualified_experience_reuse import save_professional,save_answer
from test_w18_save_reusable import _workflow


@pytest.mark.parametrize('mode',['eligible','revoked','changed-constraints','dated-decimal','numeric-range','ambiguous-range',
                               'threshold-yes','negated-threshold','threshold-missing-no','completed-years','floor-exact-integer','floor-changed-min'])
def test_local_chromium_uses_qualified_facts_and_verifies_actual_value(tmp_path,mode):
    if mode in {'dated-decimal','numeric-range','ambiguous-range','threshold-yes','negated-threshold','threshold-missing-no','completed-years','floor-exact-integer','floor-changed-min'}:
        from src.db.workflow_store import WorkflowStore
        store=WorkflowStore(tmp_path/'dated.sqlite')
        save_answer(store,'application-a','Enter total months of professional Python experience as of 2025-03-31.','45')
    else:
        store,_,_,_=save_professional(tmp_path)
    _workflow(store,'application-b')
    service=ApplicationQuestionService(store)
    service.record_profile_scope('application-b','synthetic')
    if mode=='revoked':
        with store.transaction() as connection:connection.execute('UPDATE answer_vault_scoped SET active=0')
    posts=[]
    class Page(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_GET(self):
            minimum='4' if mode=='changed-constraints' else '0'
            if mode=='dated-decimal':
                control=('<label for="experience">What was your total professional Python experience in years on March 31, 2025? Decimals are accepted.</label>'
                         '<input id="experience" name="experience" type="number" step="any" required>')
            elif mode in {'numeric-range','ambiguous-range'}:
                choices=('<option value="low">Less than 2 years</option><option value="mid">At least 2 but less than 4 years</option><option value="high">4 years or more</option>'
                         if mode=='numeric-range' else '<option value="low">0 to 4 years inclusive</option><option value="mid">3 to 5 years inclusive</option>')
                control=('<label for="experience">Select your total professional Python experience as of 31 March 2025.</label>'
                         '<select id="experience" name="experience" required><option value="">Choose</option>'+choices+'</select>')
            elif mode in {'threshold-yes','negated-threshold','threshold-missing-no'}:
                negative='NOT ' if mode=='negated-threshold' else ''
                amount='3' if mode=='threshold-yes' else '4'
                other=('<option value="x">Notifications</option>' if mode=='threshold-missing-no' else '<option value="n">No</option>')
                control=('<label for="experience">Do you '+negative+'have at least '+amount+' years of professional Python experience as of 2025-03-31?</label>'
                         '<select id="experience" name="experience" required><option value="">Choose</option><option value="y">Yes</option>'+other+'</select>')
            elif mode in {'completed-years','floor-exact-integer','floor-changed-min'}:
                label=('Enter exact total years of professional Python experience as of 2025-03-31.' if mode=='floor-exact-integer' else
                       'Enter completed whole years of professional Python experience as of 2025-03-31; discard any partial year.')
                control=('<label for="experience">'+label+'</label><input id="experience" name="experience" type="number" step="1" min="'+('4' if mode=='floor-changed-min' else '0')+'" required>')
            else:
                control=('<label for="experience">What is your total professional experience with Python?</label>'
                         '<input id="experience" name="experience" placeholder="Years" type="number" min="'+minimum+'" step="1" required>')
            body=('<!doctype html><title>Application Questions</title><h1>Application Questions</h1>'
                  '<form method="post">'+control+
                  '<button type="submit">Submit Application</button></form>').encode()
            self.send_response(200);self.send_header('Content-Type','text/html; charset=utf-8');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
        def do_POST(self):
            posts.append(self.path);self.send_response(403);self.end_headers()
    server=ThreadingHTTPServer(('127.0.0.1',0),Page)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    actions=[];readbacks=[];observed=[]
    class Transport:
        def __init__(self):self.delegate=StdioTransport(env={'GCE_BROWSER_UPLOAD_ROOTS':str(tmp_path)})
        def call(self,tool,params):
            result=self.delegate.call(tool,params)
            if tool=='list_fields':observed.extend(result.get('fields',[]))
            if tool=='answer_field':
                actions.append(params)
                readbacks.extend(self.delegate.call('list_fields',{}).get('fields',[]))
            return result
        def shutdown(self):self.delegate.shutdown()
    bridge=BrowserBridge(transport=Transport())
    profile=CandidateProfile(profile_id='synthetic',approved_application_answers={'years_python':'99'})
    provider=ResolverAnswerProvider(AnswerResolver(profile,store=store,country_code='US',workflow_id='application-b'),question_service=service,workflow_id='application-b',plan_id='local')
    try:
        outcome=ApplicationBrowserAgent(bridge,provider).prepare(f'http://127.0.0.1:{server.server_address[1]}/application')
        if mode in {'eligible','revoked','changed-constraints'}:
            assert any(field.get('placeholder')=='Years' and field.get('step')=='1' for field in observed)
        elif mode=='dated-decimal':
            assert any(field.get('name')=='experience' and field.get('step')=='any' for field in observed)
        if mode=='eligible':
            assert [action['value'] for action in actions]==['3']
            assert any(field.get('name')=='experience' and field.get('value')=='3' for field in readbacks)
            assert any(resolution.fact_references for resolution in provider.resolutions)
        elif mode in {'dated-decimal','numeric-range'}:
            value='3.75' if mode=='dated-decimal' else 'At least 2 but less than 4 years'
            committed='3.75' if mode=='dated-decimal' else 'mid'
            assert [action['value'] for action in actions]==[value]
            assert any(field.get('name')=='experience' and field.get('value')==committed for field in readbacks)
            assert any(resolution.fact_references for resolution in provider.resolutions)
        elif mode in {'threshold-yes','negated-threshold'}:
            assert [action['value'] for action in actions]==['Yes']
            assert any(field.get('name')=='experience' and field.get('value')=='y' for field in readbacks)
            assert any(resolution.fact_references and resolution.experience_meaning.get('predicate') for resolution in provider.resolutions)
        elif mode=='completed-years':
            assert [action['value'] for action in actions]==['3']
            assert any(field.get('name')=='experience' and field.get('value')=='3' for field in readbacks)
            assert any(resolution.fact_references and resolution.experience_meaning.get('display')=='completed_years' for resolution in provider.resolutions)
        else:
            assert actions==[]
            assert outcome.needs
        assert not posts
    finally:
        bridge.close();server.shutdown();server.server_close();thread.join(5)
    with store._read() as connection:
        assert connection.execute('SELECT COUNT(*) FROM application_submissions').fetchone()[0]==0
        assert connection.execute('SELECT COUNT(*) FROM approvals').fetchone()[0]==0

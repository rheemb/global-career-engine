"""Owned local Chromium witnesses for independent-final-03 integration rows."""
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading

import pytest

from src.agents.answer_resolver import AnswerResolver
from src.agents.application_browser import ApplicationBrowserAgent,ResolverAnswerProvider
from src.db.workflow_store import WorkflowStore
from src.workflow.application_questions import ApplicationQuestionService
from src.workflow.browser_bridge import BrowserBridge,StdioTransport
from src.workflow.domain import CandidateProfile
from test_qualified_experience_reuse import save_answer,_workflow


@pytest.mark.parametrize('case',['Q056','Q057','Q089','Q098'])
def test_independent_review_owned_readback_and_conditional_observations(tmp_path,case):
    store=WorkflowStore(tmp_path/'owned.sqlite')
    _,_,source=save_answer(store,'a','Enter total months of professional Python experience.','42',scope={'employer':'Acme'})
    _workflow(store,'b')
    service=ApplicationQuestionService(store);service.record_profile_scope('b','synthetic')
    posts=[]
    class Page(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_GET(self):
            if case in {'Q056','Q089'}:
                handler=' oninput="this.value=35"' if case=='Q089' else ''
                controls=('<label for="experience">How many years of professional Python experience do you have?</label>'
                          '<input id="experience" name="experience" type="number" step="any" required'+handler+'>')
            elif case=='Q057':
                controls=('<fieldset><legend>Do you have at least 3 years of professional Python experience?</legend>'
                          '<label><input type="radio" name="experience" value="y" required>Yes</label>'
                          '<label><input type="radio" name="experience" value="n">No</label></fieldset>'
                          '<fieldset><legend>Separate neighboring question</legend>'
                          '<label><input type="radio" name="neighbor" value="y">Yes</label>'
                          '<label><input type="radio" name="neighbor" value="n" checked>No</label></fieldset>')
            else:
                controls=('<fieldset><legend>Have you ever worked for Pfizer?</legend>'
                          '<label><input type="radio" name="parent" value="y">Yes</label>'
                          '<label><input type="radio" name="parent" value="n" onchange="document.getElementById(\'child\').hidden=true">No</label></fieldset>'
                          '<div id="child"><label for="manager">If you answered Yes to previous Pfizer employment, enter your manager\'s email.</label>'
                          '<input id="manager" name="manager" type="email"></div>')
            body=('<!doctype html><title>Application Questions</title><h1>Application Questions</h1><form method="post">'+controls+
                  '<button type="submit">Submit Application</button></form>').encode()
            self.send_response(200);self.send_header('Content-Type','text/html');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
        def do_POST(self):posts.append(self.path);self.send_response(403);self.end_headers()
    server=ThreadingHTTPServer(('127.0.0.1',0),Page)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    attempts=[];readbacks=[];snapshots=[]
    class Transport:
        def __init__(self):self.delegate=StdioTransport(env={'GCE_BROWSER_UPLOAD_ROOTS':str(tmp_path)})
        def call(self,tool,params):
            if tool!='answer_field':
                result=self.delegate.call(tool,params)
                if tool=='list_fields':snapshots.append(result.get('fields',[]))
                return result
            attempts.append(params)
            try:return self.delegate.call(tool,params)
            finally:
                fresh=self.delegate.call('list_fields',{}).get('fields',[])
                readbacks.extend(fresh);snapshots.append(fresh)
        def shutdown(self):self.delegate.shutdown()
    bridge=BrowserBridge(transport=Transport())
    provider=ResolverAnswerProvider(AnswerResolver(CandidateProfile(profile_id='synthetic'),store=store,country_code='US',
        workflow_id='b',employer_scope='Acme'),question_service=service,workflow_id='b',plan_id='owned-review')
    try:
        outcome=ApplicationBrowserAgent(bridge,provider).prepare(f'http://127.0.0.1:{server.server_address[1]}/apply')
        # prepare owns normal browser closure; retain the real in-session
        # observations rather than opening a second session after it returns.
        current=snapshots[-1]
        report=os.environ.get('GCE_NEXT_GATE_REPORT_DIR')
        if report:
            with (Path(report)/'review-browser-witnesses.jsonl').open('a',encoding='utf8') as out:
                out.write(json.dumps({'case':case,'evidence':'actual local Node/Chromium, isolated synthetic application',
                    'source_question':'Enter total months of professional Python experience.','source_value':'42','source_unit':'months',
                    'source_scope':{'country':'US','employer':'Acme'},'source_receipt':source,
                    'attempts':attempts,'fresh_readbacks':readbacks,'final_observation':current,
                    'resolutions':[r.model_dump(mode='json') for r in provider.resolutions],
                    'preparation_status':outcome.status,'needs':outcome.needs,'posts':posts},default=str)+'\n')
        if case=='Q056':
            assert [a['value'] for a in attempts]==['3.5']
            assert any(f.get('name')=='experience' and f.get('value')=='3.5' for f in readbacks)
            assert any(r.fact_references for r in provider.resolutions)
        elif case=='Q057':
            assert [a['value'] for a in attempts]==['Yes']
            assert any(f.get('name')=='experience' and f.get('label')=='Yes' and f.get('checked') for f in current)
            assert any(f.get('name')=='neighbor' and f.get('label')=='No' and f.get('checked') for f in current)
        elif case=='Q089':
            assert attempts and all(a['value']=='3.5' for a in attempts)
            assert any(f.get('name')=='experience' and f.get('value')=='35' for f in readbacks)
            assert outcome.needs
        else:
            assert [a['value'] for a in attempts]==['No']
            assert any(f.get('name')=='parent' and f.get('label')=='No' and f.get('checked') for f in current)
            assert not any(f.get('name')=='manager' and f.get('visible') for f in current)
        assert not posts
    finally:
        bridge.close();server.shutdown();server.server_close();thread.join(5)
    with store._read() as conn:
        assert conn.execute('SELECT COUNT(*) FROM application_submissions').fetchone()[0]==0

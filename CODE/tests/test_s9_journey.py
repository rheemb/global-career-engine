"""S9 connected journey: real UI, durable services and an isolated worker."""
import json, sqlite3, time
from docx import Document
from playwright.sync_api import sync_playwright, expect
import os,re,shutil,subprocess,sys,pytest
from pathlib import Path
from s2_browser_support import public_project,environment

@pytest.fixture
def discovery_server(tmp_path,request):
    source=Path(__file__).resolve().parents[1]
    project=public_project(source,tmp_path/'project')
    if (source/'sitecustomize.py').exists():shutil.copy2(source/'sitecustomize.py',project/'sitecustomize.py')
    shutil.copytree(source/'browser/node_modules',project/'CODE/browser/node_modules')
    runtime=tmp_path/'runtime';env=environment(project,runtime,'reviewed');logpath=runtime/'fixture-server.log'
    env['S9_POLL_DIAG']='1'
    env['S9_REQUIRE_MATCH']='1' if getattr(request,'param',False) else '0'
    with logpath.open('w',encoding='utf8') as log:
        process=subprocess.Popen([sys.executable,str(source/'tests/s9_fixture_server.py'),'0','--worker'],cwd=project,env=env,stdout=log,stderr=subprocess.STDOUT)
        try:
            url=None;deadline=time.monotonic()+40
            while time.monotonic()<deadline:
                match=re.search(r'UI running at http://localhost:(\d+)',logpath.read_text(encoding='utf8',errors='replace'))
                if match:url='http://127.0.0.1:'+match[1];break
                if process.poll() is not None:break
                time.sleep(.2)
            assert url,logpath.read_text(encoding='utf8',errors='replace')
            yield url,runtime
        finally:
            # Ask the actual owner to close any synthetic retained tab first.
            if url:
                import urllib.request
                def post(path,payload):
                    request=urllib.request.Request(url+path,data=json.dumps(payload).encode(),headers={'Content-Type':'application/json'},method='POST')
                    with urllib.request.urlopen(request,timeout=5) as response:return response.read()
                try:
                    # A corrected answer can queue preparation immediately before
                    # cleanup. A single pre-drain Stop can close the old tab while
                    # that command legitimately reopens it. Drain owned commands
                    # and acknowledge Stop for every observed generation before
                    # asking the owner to exit; never kill a live capability.
                    deadline=time.monotonic()+40
                    while time.monotonic()<deadline:
                        with sqlite3.connect(runtime/'state.sqlite') as c:
                            active=c.execute('SELECT workflow_id,generation FROM apply_sessions WHERE slot=1').fetchall()
                            pending=c.execute("SELECT COUNT(*) FROM workflow_commands WHERE status IN ('pending','leased')").fetchone()[0]
                        for workflow_id,generation in active:
                            post('/api/workflows/'+workflow_id+'/apply-control',{'action':'stop','generation':generation,
                                 'operation_key':'s9-fixture-cleanup:'+str(generation)})
                        if not active and not pending:break
                        time.sleep(.2)
                    else:raise AssertionError('Fixture work did not drain through acknowledged Stop')
                    # Stop waits for leased work to settle. A 409 is an honest
                    # busy response, not permission to kill a retained tab.
                    import urllib.error
                    deadline=time.monotonic()+20
                    while True:
                        try:
                            post('/__fixture/stop-worker',{});break
                        except urllib.error.HTTPError as error:
                            if error.code!=409 or time.monotonic()>=deadline:raise
                            time.sleep(.2)
                except Exception as exc:
                    print('FIXTURE CLEANUP NEEDS REVIEW',type(exc).__name__,str(exc))
            from s9_fixture_ownership import close_idle_workers
            try:
                close_idle_workers(runtime,project)
            finally:
                process.terminate()
                try:process.wait(timeout=10)
                except subprocess.TimeoutExpired:process.kill();process.wait()



def _connected_journey(discovery_server,tmp_path,required_match=False,negative=None):
    url,runtime=discovery_server
    base=tmp_path/'synthetic.docx';doc=Document();doc.add_heading('Synthetic Candidate');doc.add_paragraph('Data Engineer');doc.add_heading('Experience');doc.add_paragraph('Built Python and SQL data pipelines.');doc.save(base)
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True);context=browser.new_context(viewport={'width':1280,'height':900})
        context.route('**/*',lambda r:r.continue_() if r.request.url.startswith(url+'/') else r.abort())
        page=context.new_page();page.goto(url+'/#resumes');page.locator('#upload-resume').click();expect(page.locator('#resume-upload-inline')).to_be_visible();expect(page.locator('#resume-modal')).to_have_count(0);page.locator('#resume-country').select_option('GB');page.locator('#resume-file').set_input_files(str(base));page.locator('#resume-form button[type=submit]').click();expect(page.locator('#resume-file')).to_have_value('',timeout=30000)
        page.goto(url+'/#discovery');expect(page.locator('#s7-search-select')).to_have_value('gb')
        # Discovery is an explicitly synchronous provider request, not a five-
        # second rendering promise. Wait for its real response, then retain the
        # ordinary row-render assertion (including its existing timeout).
        with page.expect_response(lambda response:'/api/discovery/run' in response.url and response.request.method=='POST',timeout=45000) as completed:
            page.locator('#disc-search-now').click()
        assert completed.value.status==200,completed.value.text()
        assert completed.value.json()['run']['status']=='completed'
        expect(page.locator('.disc-import')).to_have_count(2)
        page.locator('.disc-import').first.click();expect(page.locator('#job-profile option')).to_have_count(2);profile=page.locator('#job-profile option').nth(1).get_attribute('value');page.locator('#job-profile').select_option(profile);page.locator('#job-form button[type=submit]').click();expect(page.locator('#job-modal')).not_to_be_visible(timeout=30000);expect(page.locator('#drawer-id')).to_contain_text('wf_');workflow=page.locator('#drawer-id').text_content().replace('/','').strip()
        deadline=time.monotonic()+40
        while time.monotonic()<deadline:
            with sqlite3.connect(runtime/'state.sqlite') as c:
                row=c.execute('SELECT status,command_type FROM workflow_commands WHERE workflow_id=? ORDER BY created_at',(workflow,)).fetchall()
            if row and row[0][0] in ('done','failed'):break
            time.sleep(.2)
        print('WORKFLOW',workflow,'COMMANDS',row)
        with sqlite3.connect(runtime/'state.sqlite') as c:
            case=c.execute('SELECT * FROM application_cases WHERE workflow_id=?',(workflow,)).fetchone();assert case
            state=json.loads(c.execute('SELECT state_json FROM workflow_runs WHERE workflow_id=?',(workflow,)).fetchone()[0])['workflow']
            assert state['destination_country_code']=='GB' and state['target_country']=='EU'
            assert state['intake_profile_binding']['profile_id']==profile
            assert c.execute('SELECT COUNT(*) FROM application_cases WHERE workflow_id=?',(workflow,)).fetchone()[0]==1
            assert c.execute('SELECT COUNT(*) FROM workflow_commands WHERE workflow_id=? AND command_type=?',(workflow,'START_WORKFLOW')).fetchone()[0]==1
        assert row and row[0][0]=='done',row
        page.locator('#close-drawer').click();page.goto(url+'/#discovery');page.locator('[data-disc-view=imported]').click();expect(page.locator('#s7-import-count')).to_have_text('1',timeout=30000)
        page.locator('[data-s7-reuse]').click();expect(page.locator('#s7-import-count')).to_have_text('1');page.reload();expect(page.locator('#s7-import-count')).to_have_text('1')
        page.goto(url+'/#approvals')
        with sqlite3.connect(runtime/'state.sqlite') as c:
            match=c.execute("SELECT approval_id,status FROM approvals WHERE workflow_id=? AND requested_action='review_candidate_match' ORDER BY created_at DESC",(workflow,)).fetchall()
        assert bool(match)==required_match,match
        if match:
            assert len(match)==1 and match[0][1]=='PENDING',match
            assert page.locator('.approval-card').filter(has_text='Resume Package').count()==0
            match_card=page.locator('.approval-card').filter(has=page.locator('[data-approval="'+match[0][0]+'"]'))
            expect(match_card).to_have_count(1,timeout=30000)
            with page.expect_response(lambda response:('/api/approvals/'+match[0][0]+'/resolve') in response.url and response.request.method=='POST') as resolved:
                match_card.locator('[data-action="APPROVE"]').click()
            assert resolved.value.status==200,resolved.value.text()
            with sqlite3.connect(runtime/'state.sqlite') as c:
                assert c.execute('SELECT status FROM approvals WHERE approval_id=?',(match[0][0],)).fetchone()[0]=='APPROVED'
            deadline=time.monotonic()+45
            while time.monotonic()<deadline:
                with sqlite3.connect(runtime/'state.sqlite') as c:
                    pending=c.execute("SELECT approval_id FROM approvals WHERE workflow_id=? AND requested_action='approve_tailored_resume' AND status='PENDING'",(workflow,)).fetchone()
                if pending:break
                time.sleep(.2)
            assert pending,'MATCH approval must advance through the actual worker to a distinct package gate'
            # Explicitly refresh authority after the real worker's MATCH resume.
            page.locator('#approvals-refresh').click()
        card=page.locator('.approval-card').filter(has_text='Resume Package')
        expect(card).to_have_count(1,timeout=30000)
        card.get_by_role('button',name='Approve',exact=True).click()
        deadline=time.monotonic()+90
        while time.monotonic()<deadline:
            with sqlite3.connect(runtime/'state.sqlite') as c:
                approvals=c.execute('SELECT status,requested_action FROM approvals WHERE workflow_id=?',(workflow,)).fetchall()
                artifacts=c.execute("SELECT kind,ref,digest FROM artifact_manifest WHERE workflow_id=?",(workflow,)).fetchall()
                commands=c.execute('SELECT command_type,status,error FROM workflow_commands WHERE workflow_id=?',(workflow,)).fetchall()
            
            with sqlite3.connect(runtime/'state.sqlite') as c:
                status=c.execute('SELECT status FROM workflow_runs WHERE workflow_id=?',(workflow,)).fetchone()[0]
            if any(a[0]=='resume_pdf' for a in artifacts) and status=='PDF_GENERATED' and any(x[0]=='RESUME_WORKFLOW' and x[1]=='done' for x in commands):break
            time.sleep(.3)
        print('APPROVALS',approvals,'ARTIFACTS',artifacts,'COMMANDS',commands)
        assert any(x[0]=='APPROVED' and x[1]=='approve_tailored_resume' for x in approvals)
        assert any(x[0]=='resume_pdf' for x in artifacts),commands
        import hashlib
        pdf=next(x for x in artifacts if x[0]=='resume_pdf')
        assert Path(pdf[1]).read_bytes().startswith(b'%PDF-')
        assert pdf[2]=='sha256:'+hashlib.sha256(Path(pdf[1]).read_bytes()).hexdigest()
        with sqlite3.connect(runtime/'state.sqlite') as c:
            assert c.execute('SELECT COUNT(*) FROM application_submissions').fetchone()[0]==0
        # Restart only the fixture-owned worker while no browser or command is active.
        restarted=page.request.post(url+'/__fixture/restart-worker',data={})
        assert restarted.ok, restarted.text()
        pids=restarted.json()
        assert pids['old_pid'] and pids['new_pid'] and pids['old_pid']!=pids['new_pid']
        page.goto(url+'/#jobs')
        go=page.locator('[data-go-apply="'+workflow+'"]')
        expect(go).to_be_visible(timeout=30000)
        go.click()
        expect(page.locator('#toast')).to_contain_text('Go Apply queued',timeout=30000)
        deadline=time.monotonic()+90
        while time.monotonic()<deadline:
            with sqlite3.connect(runtime/'state.sqlite') as c:
                sessions=c.execute('SELECT state,owner,slot,handle_live FROM apply_sessions WHERE workflow_id=?',(workflow,)).fetchall()
                questions=c.execute('SELECT question_id,question,status FROM application_questions WHERE workflow_id=?',(workflow,)).fetchall()
                commands=c.execute('SELECT command_type,status,error FROM workflow_commands WHERE workflow_id=?',(workflow,)).fetchall()
            if questions:break
            time.sleep(.3)
        print('SESSIONS',sessions,'QUESTIONS',questions,'COMMANDS',commands)
        assert questions,'Actual worker must observe a required local ATS question'
        question_id=questions[0][0]
        page.goto(url+'/#needs')
        group=page.locator('[data-question-group="'+workflow+'"]')
        question=group.locator('[data-question-card="'+question_id+'"]')
        expect(question.locator('select[data-value]')).to_be_visible(timeout=30000)
        question.locator('select[data-value]').select_option(label='Board B')
        expect(question.locator('[data-draft-status]')).to_contain_text('Private draft saved')
        page.reload();expect(question.locator('select[data-value]')).to_have_value('Board B')
        expect(group.locator('[data-answer-batch]')).to_be_enabled(timeout=30000)
        group.locator('[data-answer-batch]').click()
        expect(group.locator('[data-group-status]')).to_contain_text('1 answer(s) saved',timeout=30000)
        with sqlite3.connect(runtime/'state.sqlite') as c:
            saved=c.execute('SELECT value_json FROM human_application_answers WHERE workflow_id=?',(workflow,)).fetchall()
        print('SAVED',saved)
        assert any(json.loads(row[0])=='Board B' for row in saved)
        deadline=time.monotonic()+45
        while time.monotonic()<deadline:
            with sqlite3.connect(runtime/'state.sqlite') as c:
                session=c.execute('SELECT state,owner FROM apply_sessions WHERE workflow_id=?',(workflow,)).fetchone()
                plans=c.execute('SELECT plan_id FROM application_plans WHERE workflow_id=?',(workflow,)).fetchall()
            if session and session[0]=='READY_FOR_FINAL_REVIEW':break
            time.sleep(.3)
        print('AFTER SAVE SESSION',session,'PLANS',plans)
        assert session and session[0]=='READY_FOR_FINAL_REVIEW'
        with sqlite3.connect(runtime/'state.sqlite') as c:
            plan_id, payload = c.execute('SELECT plan_id,payload_json FROM application_plans WHERE workflow_id=? ORDER BY created_at DESC LIMIT 1',(workflow,)).fetchone()
            plan=json.loads(payload)
        assert plan['browser_context']['final_observation']['review_verified'] is True
        assert plan['workflow_id']==workflow and plan['application_case_id']==state['application_case_id']
        assert plan['resume_digest']==pdf[2] and plan['answer_revision']>0
        assert any(answer['answer']=='Board B' for answer in plan['answers'])
        if negative in {'late_question','stale_options','changed_pdf'}:
            injected=page.request.post(url+'/__fixture/negative',data={'workflow_id':workflow,'kind':negative,'question_id':question_id})
            assert injected.ok,injected.text()
            denied=page.request.post(url+'/api/application-plans/'+plan_id+'/submit-approval',data={})
            assert denied.status==409,denied.text()
            with sqlite3.connect(runtime/'state.sqlite') as c:
                assert c.execute('SELECT COUNT(*) FROM application_submissions').fetchone()[0]==0
                assert c.execute('SELECT COUNT(*) FROM application_attempts').fetchone()[0]==0
                # A detected byte change retires the exact material approval
                # (its original decision is preserved); a rejected submit that
                # never touched the bytes leaves the approval in force.
                material=c.execute("SELECT status FROM approvals WHERE workflow_id=? AND requested_action='approve_tailored_resume'",(workflow,)).fetchone()[0]
                assert material==('SUPERSEDED' if negative=='changed_pdf' else 'APPROVED')
            assert not (runtime/'submit-sentinel').exists()
            browser.close();return
        page.goto(url+'/#jobs');page.locator('#rows tr[data-id="'+workflow+'"]').press('Enter')
        expect(page.locator('#drawer')).to_have_attribute('aria-busy','false')
        page.locator('[data-tab="application"]').click()
        page.get_by_role('button',name='Request APPLICATION_SUBMIT approval').click()
        expect(page.locator('#toast')).to_contain_text('Submit approval requested')
        page.locator('#close-drawer').click();page.goto(url+'/#approvals')
        with sqlite3.connect(runtime/'state.sqlite') as c:
            final_id=c.execute("SELECT approval_id FROM approvals WHERE workflow_id=? AND approval_type='APPLICATION_SUBMIT' AND status='PENDING'",(workflow,)).fetchone()[0]
        final=page.locator('.approval-card').filter(has=page.locator('[data-approval="'+final_id+'"]'))
        expect(final).to_have_count(1,timeout=30000)
        if negative=='stale_final_approval':
            with sqlite3.connect(runtime/'state.sqlite') as c:
                options=c.execute('SELECT options_hash FROM application_questions WHERE question_id=?',(question_id,)).fetchone()[0]
            corrected=page.request.post(url+'/api/needs-input/'+question_id+'/answer',data={'workflow_id':workflow,'value':'Board A','correct_existing':True,'options_hash':options})
            assert corrected.ok,corrected.text()
            denied=page.request.post(url+'/api/approvals/'+final_id+'/resolve',data={'action':'APPROVE','request_revision':plan['plan_version']})
            assert denied.status==409,denied.text()
            with sqlite3.connect(runtime/'state.sqlite') as c:
                assert c.execute('SELECT COUNT(*) FROM application_submissions').fetchone()[0]==0
                assert c.execute('SELECT COUNT(*) FROM application_attempts').fetchone()[0]==0
                assert c.execute("SELECT status FROM approvals WHERE workflow_id=? AND requested_action='approve_tailored_resume'",(workflow,)).fetchone()[0]=='APPROVED'
            assert not (runtime/'submit-sentinel').exists()
            # The corrected answer reopens the prepared session, so a generation
            # read once can go stale while that work re-queues the tab. Ask the
            # owning worker to close every observable generation and stay until
            # the fixture has no live capability left to clean up.
            settle=time.monotonic()+90
            while True:
                with sqlite3.connect(runtime/'state.sqlite') as c:
                    held=c.execute('SELECT workflow_id,generation FROM apply_sessions WHERE slot=1').fetchall()
                    pending=c.execute("SELECT COUNT(*) FROM workflow_commands WHERE status IN ('pending','leased')").fetchone()[0]
                for workflow_id,generation in held:
                    page.request.post(url+'/api/workflows/'+workflow_id+'/apply-control',data={'action':'stop','generation':generation,'operation_key':'s9-stale-final-stop:'+str(generation)})
                if not held and not pending:break
                if time.monotonic()>=settle:
                    with sqlite3.connect(runtime/'state.sqlite') as c:
                        detail=c.execute('SELECT session_id,state,owner,slot,requested_action,handle_live,generation,heartbeat,lease_until FROM apply_sessions').fetchall()
                        controls=c.execute('SELECT action,status,result,generation FROM browser_session_controls ORDER BY created_at').fetchall()
                        commands=c.execute("SELECT command_type,status FROM workflow_commands WHERE status IN ('pending','leased')").fetchall()
                    diagnostic=runtime/'s9-poll-diagnostics.jsonl'
                    tail=diagnostic.read_text(encoding='utf8',errors='replace').splitlines()[-12:] if diagnostic.exists() else []
                    raise AssertionError('corrected answer work did not settle before cleanup; sessions=%r controls=%r commands=%r diagnostics=%r'%(detail,controls,commands,tail))
                time.sleep(.5)
            browser.close();return
        with page.expect_response(lambda response:'/resolve' in response.url and response.request.method=='POST',timeout=45000) as result:
            final.locator('[data-action="APPROVE"]').click()
        print('FINAL APPROVAL RESPONSE',result.value.status,result.value.text())
        execution=result.value.json().get('application_execution',{})
        assert execution.get('status')=='DRY_RUN',execution
        with sqlite3.connect(runtime/'state.sqlite') as c:
            assert c.execute('SELECT COUNT(*) FROM application_submissions').fetchone()[0]==0
            assert c.execute("SELECT COUNT(*) FROM application_receipts WHERE status='submitted'").fetchone()[0]==0
        assert not (runtime/'submit-sentinel').exists()
        browser.close()


@pytest.mark.parametrize('discovery_server',[False,True],indirect=True,ids=['policy-pass','required-match'])
def test_connected_intake_discovery_reuse_reaches_real_worker_checkpoint(discovery_server,tmp_path,request):
    _connected_journey(discovery_server,tmp_path,required_match=bool(request.node.callspec.params['discovery_server']))


@pytest.mark.parametrize('negative',['late_question','stale_options','changed_pdf','stale_final_approval'])
def test_connected_final_gate_rejects_changed_authority(discovery_server,tmp_path,negative):
    _connected_journey(discovery_server,tmp_path,negative=negative)



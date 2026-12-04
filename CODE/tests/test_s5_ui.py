"""Normal local Chromium interactions with real generated package PDF bytes."""
from pathlib import Path
import os,json,threading,time,sys,traceback
from contextlib import contextmanager
import pytest
from playwright.sync_api import sync_playwright,expect
from s5_test_support import package_case,observed_plan
from src.workflow import ui_server as ui,artifacts
from src.workflow.approval_service import ApprovalService
from src.workflow.domain import ApprovalRequest,ApprovalContext,ApprovalType
from src.workflow.application_plan_builder import ApplicationPlanBuilder
from src.workflow.application_executor import ApplicationExecutor


def test_blocked_resume_drawer_shows_reason_and_refreshes_package_revision(tmp_path, monkeypatch):
    store, workflow, _, service, old = package_case(tmp_path, monkeypatch, real_pdf=True)
    match = service.create_request(ApprovalRequest(
        workflow_id=workflow.workflow_id, job_id=workflow.job_id, approval_type=ApprovalType.RESUME,
        execution_mode=workflow.execution_mode, target_country=workflow.target_country,
        requested_action='review_candidate_match', context=ApprovalContext(artifact_digest='sha256:match'),
    ))
    version = workflow.resume_versions[-1]
    workflow.resume_versions += [version.model_copy(update={"created_at": "2026-01-02T03:04:05+00:00"})]
    state = store.load_graph_state(workflow.workflow_id)
    store.save_checkpoint(workflow.workflow_id, workflow.workflow_id, {**state, "workflow": workflow})
    draft = store.latest_resume_draft(workflow.workflow_id)
    draft["fonts"] = {"family": "Times New Roman"}
    store.save_resume_draft(workflow.workflow_id, draft)
    ctx = ui.build_ui_workflow_context(store=store, approval_service=service,
                                       job_lookup=lambda _: {"company": "Synthetic S5 Company", "title": "Python engineer"})
    server = ui.make_server(context=ctx)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context()
            context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(url + '/') else route.abort())
            page = context.new_page()
            page.goto(url + '/#approvals')
            card = page.locator('.approval-card').filter(has=page.locator(f'[data-approval="{old.approval_id}"]'))
            card.get_by_role('button', name='Open workflow').click()
            picker = page.get_by_role('combobox', name='Approval gate')
            picker.select_option(old.approval_id)
            expect(page.locator('#drawer-message')).to_contain_text('Résumé approval blocked')
            expect(page.locator('#approve')).to_be_disabled()
            expect(page.locator('#approve')).to_have_attribute('title', "Blocked: Font changed. Click 'Request fresh material review' to generate a new package.")
            page.get_by_role('button', name='Go to résumé review').click()
            panel = page.locator('#panel-resume')
            expect(panel).to_contain_text('font or template revision changed')
            expect(panel.get_by_role('link', name='Review exact package PDF · revision 1')).to_be_visible()
            refresh = panel.get_by_role('button', name='Request fresh material review')
            expect(refresh).to_have_class('primary')
            refresh.click()
            expect(panel.get_by_role('link', name='Review exact package PDF · revision 2')).to_be_visible()
            expect(page.locator('#approve')).to_be_enabled()
            expect(page.locator('#drawer-message')).not_to_contain_text('Résumé approval blocked')
            expect(page.locator('#approve')).to_have_attribute('title', '')
            revision2 = picker.input_value()
            assert revision2 not in {old.approval_id, match.approval_id, ''}
            assert service.get(revision2).request_revision == 2
            assert service.get(old.approval_id).status.value == 'SUPERSEDED'

            page.locator('#font-family').select_option('Georgia')
            panel.get_by_role('button', name='Save font & regenerate preview').click()
            expect(panel.get_by_role('link', name='Review exact package PDF · revision 3')).to_be_visible()
            expect(page.locator('#approve')).to_be_enabled()
            revision3 = service.get(picker.input_value())
            assert revision3.request_revision == 3
            assert revision3.context.extra['package']['identity']['render_spec']['fonts']['family'] == 'Georgia'
            assert service.get(revision2).status.value == 'SUPERSEDED'
            assert service.get(match.approval_id).status.value == 'PENDING'
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize('variant',['current','reviewed'])
def test_s5_normal_approval_pdf_proof_pipeline_and_dry_run(tmp_path,monkeypatch,variant):
    store,wf,draft,service,req=package_case(tmp_path,monkeypatch,real_pdf=True)
    monkeypatch.setenv('GCE_UI_VARIANT',variant)
    match=service.create_request(ApprovalRequest(workflow_id=wf.workflow_id,job_id=wf.job_id,approval_type=ApprovalType.RESUME,execution_mode=wf.execution_mode,target_country=wf.target_country,requested_action='review_candidate_match',context=ApprovalContext(artifact_digest='sha256:match')))
    class Browser:
        calls=0
        def run(self,plan,submit=False):self.calls+=1;assert not submit;return {'status':'dry_run','effects':['read']}
    fake=Browser();executor=ApplicationExecutor(store=store,approval_service=service,browser=fake,dry_run=True,live_enabled=False)
    timing=[];timing_lock=threading.Lock()
    def trace_call(label, original):
        def traced(*args, **kwargs):
            start=time.monotonic()
            with timing_lock:timing.append((label,'start',round(start,3)))
            try:return original(*args,**kwargs)
            finally:
                with timing_lock:timing.append((label,'end',round(time.monotonic(),3)))
        return traced
    original_transaction=store.transaction
    @contextmanager
    def traced_transaction():
        start=time.monotonic();acquired=None
        try:
            with original_transaction() as conn:
                acquired=time.monotonic()
                yield conn
        finally:
            end=time.monotonic()
            if end-start>=0.05:
                with timing_lock:timing.append(('transaction',threading.current_thread().name,round(start,3),round(acquired,3) if acquired is not None else None,round(end,3)))
    monkeypatch.setattr(store,'transaction',traced_transaction)
    handler=ui.make_handler()
    monkeypatch.setattr(handler,'_send',trace_call('http._send',handler._send))
    monkeypatch.setattr(ui,'make_handler',lambda:handler)
    monkeypatch.setattr(service,'resolve',trace_call('approval.resolve',service.resolve))
    monkeypatch.setattr(ui.ui_data,'workflow_status_payload',trace_call('workflow_status_payload',ui.ui_data.workflow_status_payload))
    monkeypatch.setattr(ui,'_execute_approved_application',trace_call('execute_approved_application',ui._execute_approved_application))
    monkeypatch.setattr(executor,'execute',trace_call('executor.execute',executor.execute))
    monkeypatch.setattr(ui,'route_post',trace_call('route_post',ui.route_post))
    ctx=ui.build_ui_workflow_context(store=store,approval_service=service,job_lookup=lambda jid:{'company':'Synthetic S5 Company','title':'Python engineer'},application_executor=executor)
    server=ui.make_server(context=ctx);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    url='http://127.0.0.1:'+str(server.server_address[1]);evidence=Path(os.environ.get('S2_EVIDENCE_DIR',tmp_path));evidence.mkdir(parents=True,exist_ok=True)
    try:
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True);context=browser.new_context(viewport={'width':1280,'height':900})
            context.route('**/*',lambda r:r.continue_() if r.request.url.startswith(url+'/') else r.abort())
            page=context.new_page();errors=[];page.on('pageerror',lambda e:errors.append(str(e)));page.goto(url+'/#approvals')
            card=page.locator('.approval-card').filter(has=page.locator('[data-approval="'+req.approval_id+'"]'))
            expect(card).to_contain_text('Resume Package')
            expect(page.locator('[data-approval="'+match.approval_id+'"]')).to_have_count(3)
            link=card.get_by_role('link',name='Review exact package PDF');pdf_url=url+link.get_attribute('href')
            with page.expect_popup() as popup, context.expect_event('response',predicate=lambda r:r.url==pdf_url) as fetched:link.click()
            assert fetched.value.status==200
            response=context.request.get(pdf_url);pdf=response.body();assert pdf.startswith(b'%PDF-') and pdf==Path(req.context.extra['package']['ref']).read_bytes();popup.value.close()
            card.locator('[data-action="APPROVE"]').click()
            expect(page.locator('[data-approval="'+req.approval_id+'"]')).to_have_count(0)
            assert service.get(req.approval_id).status.value=='APPROVED' and service.get(match.approval_id).status.value=='PENDING'
            # Deterministic worker-finalization seam promotes the approved bytes without rendering.
            promoted=artifacts.generate_resume_pdf(store,wf.workflow_id);assert promoted['reused_approved_bytes'] and Path(promoted['pdf_path']).read_bytes()==pdf
            page.locator('.approval-card').filter(has=page.locator('[data-approval="'+match.approval_id+'"]')).get_by_role('button',name='Open workflow').click()
            expect(page.locator('#drawer')).to_have_attribute('aria-busy','false')
            page.locator('[data-tab="resume"]').click();expect(page.locator('#panel-resume')).to_contain_text('Download exact approved package PDF')
            page.screenshot(path=str(evidence/('s5-package-'+variant+'.png')),full_page=True)
            page.locator('[data-tab="evidence"]').click();page.locator('[data-proof-link="s5-career-evidence"]').click()
            expect(page.locator('#panel-proof [data-evidence-id="s5-career-evidence"]')).to_contain_text('Built synthetic Python services')
            expect(page.locator('#panel-proof')).not_to_contain_text('Unrelated workflow fact')
            assert '#proof:'+wf.workflow_id+'/s5-career-evidence' in page.url
            page.reload();expect(page.locator('#panel-proof [data-evidence-id="s5-career-evidence"]')).to_contain_text('Built synthetic Python services')
            page.locator('[data-tab="pipeline"]').click();expect(page.locator('#panel-pipeline a')).to_have_attribute('href','#pipeline:'+wf.workflow_id)
            page.screenshot(path=str(evidence/('s5-pipeline-'+variant+'.png')),full_page=True)
            page.keyboard.press('Escape')
            artifact=next(a for a in store.list_artifacts(wf.workflow_id) if a['kind']=='resume_pdf')
            plan=ApplicationPlanBuilder(store).build(wf,apply_url='https://example.invalid/apply',resume_artifact_id=artifact['artifact_id'],require_resume_binding=True);plan=observed_plan(store,plan)
            page.goto(url+'/#approvals');page.locator('.approval-card').filter(has=page.locator('[data-approval="'+match.approval_id+'"]')).get_by_role('button',name='Open workflow').click();expect(page.locator('#drawer')).to_have_attribute('aria-busy','false');page.locator('[data-tab="application"]').click()
            page.get_by_role('button',name='Request APPLICATION_SUBMIT approval').click();expect(page.locator('#toast')).to_contain_text('Submit approval requested')
            expect(page.locator('#drawer')).to_have_attribute('aria-busy','false');page.keyboard.press('Escape');page.locator('#approvals-refresh').click()
            final=next(a for a in service.list_approvals(workflow_id=wf.workflow_id) if a['approval_type']=='APPLICATION_SUBMIT')
            finalcard=page.locator('.approval-card').filter(has=page.locator('[data-approval="'+final['approval_id']+'"]'))
            resolve_events=[];page.on('request',lambda q:resolve_events.append(('request',q.method,q.url[len(url):],round(time.monotonic(),3))) if '/resolve' in q.url else None);page.on('response',lambda s:resolve_events.append(('response',s.request.method,s.status,s.url[len(url):],round(time.monotonic(),3))) if '/resolve' in s.url else None)
            page.on('requestfailed',lambda q:resolve_events.append(('failed',q.failure,round(time.monotonic(),3))) if '/resolve' in q.url else None)
            page.on('requestfinished',lambda q:resolve_events.append(('finished',round(time.monotonic(),3))) if '/resolve' in q.url else None)
            finalcard.locator('[data-action="APPROVE"]').click()
            try:expect(page.locator('[data-approval="'+final['approval_id']+'"]')).to_have_count(0)
            except AssertionError as exc:
                frames=sys._current_frames();stacks={t.name:[(Path(f.filename).name,f.lineno,f.name) for f in traceback.extract_stack(frames[t.ident])[-20:]] for t in threading.enumerate() if t.ident in frames}
                with timing_lock:timing_snapshot=timing[-80:]
                # Persist before teardown: an interrupted gate may never emit
                # pytest's end-of-run failure summary or final XML receipt.
                import psutil
                diagnostic={'variant':variant,'pid':os.getpid(),'created':psutil.Process().create_time(),'observed_monotonic':time.monotonic(),'resolve_events':list(resolve_events),'timing':timing_snapshot,'thread_stacks':stacks,'host_cpu_times':psutil.cpu_times()._asdict(),'available_memory':psutil.virtual_memory().available,'threads':psutil.Process().num_threads(),'page_errors':errors}
                if os.environ.get('GCE_GATE_REPORT_DIR'):
                    directory=Path(os.environ['GCE_GATE_REPORT_DIR']);directory.mkdir(parents=True,exist_ok=True)
                    with (directory/('s5-failure-'+variant+'.json')).open('x',encoding='utf8') as output:json.dump(diagnostic,output,indent=2)
                raise AssertionError('final approve diagnostic: resolve_events='+repr(resolve_events)+' timing='+repr(timing_snapshot)+' thread_stacks='+repr(stacks)+' server_status='+service.get(final['approval_id']).status.value+' toast='+repr(page.locator('#toast').text_content())+' buttons='+str(page.locator('[data-approval="'+final['approval_id']+'"]').count())) from exc
            assert fake.calls==1
            if page.locator('#drawer').is_visible():page.locator('#close-drawer').click()
            page.locator('.approval-card').filter(has=page.locator('[data-approval="'+match.approval_id+'"]')).get_by_role('button',name='Open workflow').click();expect(page.locator('#drawer')).to_have_attribute('aria-busy','false');page.locator('[data-tab="application"]').click()
            expect(page.locator('#panel-application')).to_contain_text('Internal dry run — not submitted')
            page.screenshot(path=str(evidence/('s5-outcome-'+variant+'.png')),full_page=True)
            page.set_viewport_size({'width':390,'height':900});page.screenshot(path=str(evidence/('s5-narrow-diagnostic-'+variant+'.png')),full_page=True)
            assert page.evaluate('document.documentElement.scrollWidth')<=391,page.evaluate("[...document.querySelectorAll('body *')].filter(e=>e.getBoundingClientRect().right>391&&!e.closest('[hidden]')).map(e=>({tag:e.tagName,id:e.id,cls:e.className,right:e.getBoundingClientRect().right,width:e.getBoundingClientRect().width})).slice(0,30)")
            page.screenshot(path=str(evidence/('s5-narrow-'+variant+'.png')),full_page=True)
            assert not errors,errors
            with store.transaction() as conn:assert conn.execute('SELECT COUNT(*) FROM application_submissions').fetchone()[0]==0
            browser.close()
    finally:
        server.shutdown();server.server_close();thread.join(timeout=5);ui.set_ui_workflow_context(None)


def test_source_job_cannot_retain_another_workflows_gate_or_pipeline(tmp_path,monkeypatch):
    from src.etl.intake import ingest_jobs_durable
    store,wf,draft,service,req=package_case(tmp_path,monkeypatch)
    ingest_jobs_durable([{'company':'Unstarted synthetic source','title':'Source only','url':'https://example.invalid/unstarted-s5','country':'US','job_description':'Synthetic source only'}],store=store,source='s5-test')
    job=store.list_jobs()[0];before=len(store.list_cases())
    from s4_browser_support import add_question
    qid=add_question(store,wf.workflow_id,'private-gate-draft','textbox',[])
    service.create_request(ApprovalRequest(workflow_id=wf.workflow_id,job_id=wf.job_id,approval_type=ApprovalType.RESUME,execution_mode=wf.execution_mode,target_country=wf.target_country,requested_action='review_candidate_match',context=ApprovalContext(artifact_digest='synthetic-match')))
    server=ui.make_server(context=ui.build_ui_workflow_context(store=store,approval_service=service));thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start();url='http://127.0.0.1:'+str(server.server_address[1])
    try:
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True);page=browser.new_page();page.route('**/*',lambda r:r.continue_() if r.request.url.startswith(url+'/') else r.abort());page.goto(url+'/#approvals')
            page.locator('.approval-card').filter(has=page.locator('[data-approval="'+req.approval_id+'"]')).get_by_role('button',name='Open workflow').click();expect(page.locator('#drawer')).to_have_attribute('aria-busy','false');expect(page.locator('#s5-gate-picker')).to_be_visible()
            page.locator('[data-tab="application"]').click();card=page.locator('[data-question-card="'+qid+'"]');control=card.locator('[data-value]');control.fill('PRIVATE_S5_GATE_CANARY');expect(card.locator('[data-draft-status]')).to_contain_text('Private draft saved')
            picker=page.locator('#s5-gate-picker select');picker.focus();picker.select_option(req.approval_id);expect(control).to_have_value('PRIVATE_S5_GATE_CANARY');expect(page.locator('#s5-gate-picker select')).to_be_focused();page.keyboard.press('Escape')
            page.goto(url+'/#jobs');page.locator('#rows tr[data-id="'+job['job_id']+'"]').press('Enter');expect(page.locator('#drawer')).to_have_attribute('aria-busy','false')
            expect(page.locator('#s5-gate-picker')).to_have_count(0)
            page.locator('[data-tab="pipeline"]').click();expect(page.locator('#panel-pipeline')).to_contain_text('no workflow')
            assert len(store.list_cases())==before and not store.list_commands()
            browser.close()
    finally:server.shutdown();server.server_close();thread.join(timeout=5);ui.set_ui_workflow_context(None)

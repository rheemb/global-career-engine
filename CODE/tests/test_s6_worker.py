import time
import pytest
from src.db.workflow_store import WorkflowStore
from src.workflow.application_preparation import ApplicationPreparationService
from src.workflow.browser_bridge import BrowserBridge
from s5_test_support import package_case
from test_s6_handle import LocalTransport


@pytest.fixture(autouse=True)
def _isolate_destination_boundary_for_session_ownership(monkeypatch):
    # These scheduling/retained-local-tab fixtures deliberately use .invalid
    # and loopback targets. Destination trust has its own fail-closed matrix;
    # never add an exception to the production validator for these test URLs.
    monkeypatch.setattr(ApplicationPreparationService, '_resolve_destination',
        lambda self, workflow, override='': self._apply_url(workflow, override))


def wait_for(predicate,timeout=8):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        value=predicate()
        if value:return value
        time.sleep(.02)
    raise AssertionError('expected owned worker transition did not occur')


def test_manager_uses_normal_preparation_and_retains_its_waiting_tab(tmp_path,monkeypatch):
    from src.workflow.session_runtime import WorkerSessionManager
    store,wf,draft,approval,request=package_case(tmp_path,monkeypatch)
    transport=LocalTransport();transport.release.set()
    service=ApplicationPreparationService(store,approval,bridge_factory=lambda workflow:BrowserBridge(transport),notify=False)
    monkeypatch.setattr(service,'_apply_url',lambda workflow,override='':'https://one.invalid/apply')
    # This test isolates scheduling and actual normal service invocation, not portal readiness.
    calls=[]
    original=ApplicationPreparationService.prepare
    def invoked(self,workflow_id,**kwargs):calls.append(workflow_id);return original(self,workflow_id,**kwargs)
    monkeypatch.setattr(ApplicationPreparationService,'prepare',invoked)
    manager=WorkerSessionManager(service,poll_seconds=.02)
    try:
        row=manager.enqueue(wf.workflow_id)
        wait_for(lambda:manager.authority.projection()['sessions'][0]['state'] in {'NEEDS_INPUT','READY_FOR_FINAL_REVIEW','TAKEOVER'})
        assert calls==[wf.workflow_id]
        projected=manager.authority.projection()['sessions'][0]
        assert projected['live'] and projected['slot']==1 and 'close' not in transport.calls
        assert manager.enqueue(wf.workflow_id)['session_id']==row['session_id']
        assert calls==[wf.workflow_id]
    finally:manager.close_test_fixture()


@pytest.mark.parametrize('real_browser',[False,True])
def test_normal_ui_requests_and_waits_for_takeover_resume_stop_and_guarded_reopen(tmp_path,monkeypatch,real_browser):
    import threading,os
    from pathlib import Path
    from playwright.sync_api import sync_playwright,expect
    from src.workflow.session_runtime import WorkerSessionManager
    from src.workflow import ui_server as ui
    monkeypatch.setenv('GCE_UI_VARIANT','reviewed')
    monkeypatch.setenv('GCE_APPLY_SESSION_DIR',str(tmp_path/'saved'))
    store,wf,draft,approval,request=package_case(tmp_path,monkeypatch)
    transport=LocalTransport();transport.release.set()
    service=ApplicationPreparationService(store,approval,bridge_factory=lambda workflow:BrowserBridge(transport),notify=False)
    monkeypatch.setattr(service,'_apply_url',lambda workflow,override='':'https://one.invalid/apply')
    ats_server=None;ats_thread=None
    if real_browser:
        import http.server,functools
        from src.workflow.browser_bridge import StdioTransport
        site=tmp_path/'local-ats';site.mkdir();(site/'index.html').write_text('<!doctype html><title>S6 local ATS</title><h1>Application</h1><label>Synthetic unknown required question<input name="unknown" required></label>',encoding='utf8')
        ats_server=http.server.ThreadingHTTPServer(('127.0.0.1',0),functools.partial(http.server.SimpleHTTPRequestHandler,directory=str(site)))
        ats_thread=threading.Thread(target=ats_server.serve_forever,daemon=True);ats_thread.start()
        target='http://127.0.0.1:'+str(ats_server.server_address[1])+'/index.html'
        class RecordingTransport:
            def __init__(self):self.delegate=StdioTransport();self.calls=[];self.process_ids=[]
            @property
            def _proc(self):return self.delegate._proc
            def call(self,tool,params):
                self.calls.append(tool);result=self.delegate.call(tool,params)
                if tool=='open':self.process_ids.append(self.delegate._proc.pid)
                return result
            def shutdown(self):self.delegate.shutdown()
        transport=RecordingTransport();service.bridge_factory=lambda workflow:BrowserBridge(transport)
        monkeypatch.setattr(service,'_apply_url',lambda workflow,override='':target)
    manager=WorkerSessionManager(service,poll_seconds=.02)
    manager.enqueue(wf.workflow_id)
    wait_for(lambda:manager.authority.projection()['sessions'][0]['owner']=='paused')
    ctx=ui.build_ui_workflow_context(store=store,approval_service=approval)
    server=ui.make_server(context=ctx);server_thread=threading.Thread(target=server.serve_forever,daemon=True);server_thread.start()
    url='http://127.0.0.1:'+str(server.server_address[1]);evidence=Path(os.environ.get('S2_EVIDENCE_DIR',tmp_path));evidence.mkdir(parents=True,exist_ok=True)
    try:
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True);context=browser.new_context(viewport={'width':1280,'height':900})
            context.route('**/*',lambda r:r.continue_() if r.request.url.startswith(url+'/') else r.abort())
            page=context.new_page();errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
            control_responses=[]
            page.on('response',lambda response: control_responses.append((response.status,response.text())) if response.request.method=='POST' and '/apply-control' in response.url else None)
            page.goto(url+'/#jobs');page.locator('#rows tr[data-id="'+wf.workflow_id+'"]').press('Enter')
            expect(page.locator('#drawer')).to_have_attribute('aria-busy','false');page.locator('[data-tab="application"]').click()
            panel=page.locator('#panel-application')
            panel.locator('[data-session-action="takeover"]').click()
            try:expect(panel.locator('[data-session-label]')).to_contain_text('TAKEOVER',timeout=10000)
            except AssertionError as exc:raise AssertionError(f'responses={control_responses!r}; state={manager.authority.projection()!r}') from exc
            assert manager.authority.projection()['sessions'][0]['owner']=='human'
            assert 'close' not in transport.calls
            page.screenshot(path=str(evidence/('s6-takeover-ack-'+str(real_browser)+'.png')),full_page=True)
            if real_browser:
                owned=next(iter(manager.handles.values()));actual_id=owned.raw.session_info()['session_id']
                field=owned.raw.list_fields()[0];owned.raw.answer_field(field.field_id,'Synthetic human edit')
                owned.raw.screenshot(str(evidence/'s6-retained-ats.png'))
            panel.locator('[data-session-action="resume"]').click()
            expect(panel.locator('[data-session-action="stop"]')).to_be_enabled(timeout=10000)
            if real_browser:
                assert owned.raw.session_info()['session_id']==actual_id
                assert 'Synthetic human edit' in str(owned.raw._call('list_fields',{}))
            panel.locator('[data-session-action="stop"]').click()
            try:expect(panel.locator('[data-session-label]')).to_contain_text('STOPPED',timeout=10000)
            except AssertionError as exc:raise AssertionError(f'responses={control_responses!r}; state={manager.authority.projection()!r}') from exc
            stopped=manager.authority.projection()['sessions'][0]
            assert not stopped['live'] and stopped['slot']==0 and 'close' in transport.calls
            expect(panel.locator('[data-session-action="resume"]')).to_have_text('Reopen saved application')
            page.screenshot(path=str(evidence/('s6-stop-ack-'+str(real_browser)+'.png')),full_page=True)
            panel.locator('[data-session-action="resume"]').click()
            wait_for(lambda:manager.authority.projection()['sessions'][0]['live'])
            reopened=manager.authority.projection()['sessions'][0]
            assert reopened['generation']>stopped['generation'] and transport.calls.count('open')==2
            if real_browser:assert len(set(transport.process_ids))==2
            assert not errors,errors
            browser.close()
    finally:
        manager.close_test_fixture();server.shutdown();server.server_close();server_thread.join(5)
        if ats_server:ats_server.shutdown();ats_server.server_close();ats_thread.join(5)


def test_manager_drains_eligible_queue_after_acknowledged_stop(tmp_path,monkeypatch):
    from src.workflow.session_runtime import WorkerSessionManager
    store,wf,draft,approval,request=package_case(tmp_path,monkeypatch)
    transports={}
    for i in range(5):
        clone=wf.model_copy(deep=True,update={'workflow_id':'capacity-'+str(i),'thread_id':'capacity-'+str(i),'application_case_id':'capacity-case-'+str(i)})
        store.ensure_case(clone);store.save_checkpoint(clone.workflow_id,clone.workflow_id,{'workflow':clone,'node_trace':[]})
        class HostBoundTransport(LocalTransport):
            def __init__(self,host):super().__init__();self.host=host
            def call(self,tool,params):
                result=super().call(tool,params)
                if tool in {'open','page_state','session_info'}:
                    result['url']='https://'+self.host+'.invalid/apply'
                return result
        transport=HostBoundTransport(clone.workflow_id);transport.release.set();transports[clone.workflow_id]=transport
    service=ApplicationPreparationService(store,approval,bridge_factory=lambda workflow:BrowserBridge(transports[workflow.workflow_id]),notify=False)
    monkeypatch.setattr(service,'_apply_url',lambda workflow,override='':'https://'+workflow.workflow_id+'.invalid/apply')
    manager=WorkerSessionManager(service,poll_seconds=.02)
    try:
        for i in range(5):manager.enqueue('capacity-'+str(i))
        wait_for(lambda:manager.authority.projection()['live']==3)
        view=manager.authority.projection();assert view['queued']==2 and view['reserved']==3
        first=next(r for r in view['sessions'] if r['workflow_id']=='capacity-0')
        command=manager.authority.request_control('capacity-0','stop',generation=first['generation'],operation_key='stop')
        wait_for(lambda:next(r for r in manager.authority.projection()['sessions'] if r['workflow_id']=='capacity-0')['state']=='STOPPED')
        wait_for(lambda:next(r for r in manager.authority.projection()['sessions'] if r['workflow_id']=='capacity-3')['live'])
        view=manager.authority.projection();assert view['live']==3 and view['queued']==1 and view['reserved']==3
        assert 'close' in transports['capacity-0'].calls
        assert all('close' not in transports['capacity-'+str(i)].calls for i in [1,2,3])
    finally:manager.close_test_fixture()


def test_answer_prepare_intent_arriving_during_walk_is_not_lost(tmp_path,monkeypatch):
    import threading
    from src.workflow.session_runtime import WorkerSessionManager
    from src.workflow.worker import WorkflowWorker
    store,wf,draft,approval,request=package_case(tmp_path,monkeypatch)
    wf=wf.model_copy(deep=True);wf.jd.source.original_url='https://one.invalid/apply'
    store.save_checkpoint(wf.workflow_id,wf.workflow_id,{'workflow':wf,'node_trace':[]})
    class BlockedObservation(LocalTransport):
        def __init__(self):super().__init__();self.observing=threading.Event();self.continue_observing=threading.Event()
        def call(self,tool,params):
            if tool=='page_state' and not self.observing.is_set():
                self.observing.set();assert self.continue_observing.wait(5)
            return super().call(tool,params)
    transport=BlockedObservation();transport.release.set()
    service=ApplicationPreparationService(store,approval,bridge_factory=lambda workflow:BrowserBridge(transport),notify=False)
    calls=[];original=ApplicationPreparationService.prepare
    def counted(self,workflow_id,**kwargs):calls.append(workflow_id);return original(self,workflow_id,**kwargs)
    monkeypatch.setattr(ApplicationPreparationService,'prepare',counted)
    manager=WorkerSessionManager(service,poll_seconds=.02);service.session_manager=manager
    try:
        manager.enqueue(wf.workflow_id);assert transport.observing.wait(3)
        worker=WorkflowWorker(store,object(),application_preparation=service)
        worker.enqueue_prepare_application(wf.workflow_id,dedupe_key='synthetic-answer-save')
        worker.process_one()
        transport.continue_observing.set()
        wait_for(lambda:len(calls)==2)
        assert calls==[wf.workflow_id,wf.workflow_id]
        assert transport.calls.count('open')==1 and 'close' not in transport.calls
    finally:transport.continue_observing.set();manager.close_test_fixture()


def test_long_recovery_does_not_expire_owned_session(tmp_path):
    import threading
    from types import SimpleNamespace
    from src.workflow.session_manager import SessionAuthority
    from src.workflow.session_runtime import OwnedBrowser, WorkerSessionManager

    store=WorkflowStore(tmp_path/'state.sqlite');a=SessionAuthority(store,lease_seconds=1)
    a.worker_heartbeat('worker');a.request_start('wf',case_id='case',url='https://one.invalid/apply')
    row=a.claim_next('worker');raw=LocalTransport();raw.release.set()
    handle=OwnedBrowser(a,row,'worker',BrowserBridge(raw));handle.bridge.open('https://one.invalid/apply')
    a.set_wait(row['session_id'],row['generation'],'worker','NEEDS_INPUT')
    a.request_start('sibling',case_id='sibling-case',url='https://two.invalid/apply')
    sibling=a.claim_next('worker');sibling_raw=LocalTransport();sibling_raw.release.set()
    sibling_handle=OwnedBrowser(a,sibling,'worker',BrowserBridge(sibling_raw));sibling_handle.bridge.open('https://two.invalid/apply')
    a.set_wait(sibling['session_id'],sibling['generation'],'worker','NEEDS_INPUT')
    entered=threading.Event();release=threading.Event()
    def observe():
        entered.set();assert release.wait(4);return {'synthetic':'observed'}
    handle.observe_recovery_attachment=observe
    command=a.request_recovery('wf','observe_attachment',generation=row['generation'],operation_key='slow')
    manager=object.__new__(WorkerSessionManager);manager.authority=a;manager.worker_id='worker'
    manager._control_threads={}
    manager.handles={row['session_id']:handle,sibling['session_id']:sibling_handle};manager.running=set();manager._guard=threading.RLock();manager._stop=threading.Event()
    loop=threading.Thread(target=lambda: [manager.tick() for _ in iter(lambda: manager._stop.wait(.05),True)],daemon=True)
    loop.start();assert entered.wait(2)
    try:
        time.sleep(1.4)
        view={item['workflow_id']:item for item in a.projection()['sessions']}
        assert view['wf']['live'] and view['wf']['generation']==row['generation']
        assert view['sibling']['live'] and view['sibling']['generation']==sibling['generation']
    finally:
        release.set()
        wait_for(lambda: a.recovery_status('wf',command['command_id'])['status']=='succeeded')
        manager._stop.set();loop.join(5)
    assert a.recovery_status('wf',command['command_id'])['status']=='succeeded'


def test_fresh_worker_and_chromium_loss_requires_guarded_reopen(tmp_path):
    """A dead isolated worker and its browser must not look like a retained tab."""
    import functools, http.server, json, os, subprocess, sys, threading
    import psutil
    from src.workflow.session_manager import SessionAuthority

    site = tmp_path / 'ats'
    site.mkdir()
    (site / 'index.html').write_text('<!doctype html><title>Restart fixture</title><label>Name<input name="name"></label>', encoding='utf8')
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(site)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = 'http://127.0.0.1:' + str(server.server_address[1]) + '/index.html'
    store = WorkflowStore(tmp_path / 'restart.sqlite')
    authority = SessionAuthority(store, lease_seconds=1)
    authority.request_start('synthetic-restart', case_id='restart-case', url=url)
    child = r'''
import json, sys, time
from pathlib import Path
from types import SimpleNamespace
from src.db.workflow_store import WorkflowStore
from src.workflow.browser_bridge import BrowserBridge, StdioTransport
from src.workflow.session_runtime import WorkerSessionManager
class Service:
 def __init__(self, store, url): self.store=store; self.url=url
 def _apply_url(self, workflow): return self.url
 def bridge_factory(self, workflow): return BrowserBridge(StdioTransport())
 def prepare(self, workflow_id):
  self.session_handle.bridge.open(self.url)
  return SimpleNamespace(status='NEEDS_INPUT')
store=WorkflowStore(sys.argv[1], auto_initialize=False)
store.load_graph_state=lambda workflow_id: {'workflow': object()}
manager=WorkerSessionManager(Service(store,sys.argv[2]),poll_seconds=.02)
manager.authority.lease_seconds=1
deadline=time.monotonic()+30
while time.monotonic()<deadline:
 rows=manager.authority.projection()['sessions']
 if rows and rows[0]['state']=='NEEDS_INPUT':
  row=rows[0]; handle=manager.handles[row['session_id']]
  marker=Path(sys.argv[3])
  pending=marker.with_suffix('.pending')
  pending.write_text(json.dumps({'generation':row['generation'],'session_id':row['session_id'],'worker_id':manager.worker_id,'bridge_pid':handle.raw.transport._proc.pid}),encoding='utf8')
  pending.replace(marker)
  break
 time.sleep(.03)
else: raise RuntimeError('worker did not reach retained wait')
sys.stdin.readline()
manager.close_test_fixture()
'''
    workers = []
    def launch(index):
        marker = tmp_path / ('worker-' + str(index) + '.json')
        kwargs = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt' else {'start_new_session': True}
        proc = subprocess.Popen([sys.executable, '-c', child, str(store.db_path), url, str(marker)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, **kwargs)
        workers.append(proc)
        wait_for(lambda: marker.exists() or proc.poll() is not None, timeout=35)
        assert marker.exists(), proc.stderr.read() if proc.poll() is not None else 'worker marker missing'
        return proc, json.loads(marker.read_text(encoding='utf8'))
    def identified_tree(proc, expected_bridge=None):
        # Enumerate only descendants of the Popen object owned by this fixture.
        owner = psutil.Process(proc.pid)
        descendants = owner.children(recursive=True)
        if expected_bridge is not None:
            bridge = next((p for p in descendants if p.pid == expected_bridge), None)
            assert bridge is not None
            if bridge.ppid()!=proc.pid:
                # Windows venv launcher -> actual Python -> Node. Verify the
                # interpreter's exact arguments and cwd, not merely ancestry.
                interpreter=bridge.parent()
                assert os.name=='nt' and interpreter.ppid()==proc.pid
                assert interpreter.name().lower()=='python.exe'
                assert interpreter.cmdline()[1:]==owner.cmdline()[1:]
                assert interpreter.cwd()==owner.cwd()
            assert any('browser-tools.mjs' in arg for arg in bridge.cmdline())
            browsers = [p for p in bridge.children(recursive=True)
                        if p.name().lower() in {'chrome.exe', 'chrome-headless-shell.exe', 'chromium.exe', 'msedge.exe', 'chrome', 'chrome-headless-shell', 'chromium'}]
            assert browsers, 'the owned capability process must have an actual Chromium descendant'
            return descendants, {(p.pid, p.create_time()) for p in browsers}
        return descendants, set()

    def kill_owned(proc, descendants):
        # Capture creation times before killing the owner; never target a reused PID.
        identified = [(p, p.create_time()) for p in descendants]
        proc.kill()
        proc.wait(timeout=10)
        for process, created in reversed(identified):
            try:
                if process.is_running() and process.create_time() == created:
                    process.kill()
            except psutil.NoSuchProcess:
                pass
        _, alive = psutil.wait_procs([p for p, _ in identified], timeout=10)
        assert not alive, 'owned fixture descendants must terminate'

    try:
        first, before = launch(1)
        assert authority.projection()['live'] == 1
        descendants, first_browsers = identified_tree(first, before['bridge_pid'])
        kill_owned(first, descendants)
        lost = wait_for(lambda: (r if (r := authority.projection()['sessions'][0])['state'] == 'LOST' else None), timeout=5)
        # The first expiry pass only fences the row (generation bump, slot held);
        # owner-proof closure is confirmed on a following pass once the killed
        # bridge and Chromium processes are fully reaped. Resume requires that
        # reconciliation, so wait for it instead of racing the first pass.
        lost = wait_for(lambda: (r if (r := authority.projection()['sessions'][0])['closure_confirmed'] else None), timeout=5)
        assert not lost['live'] and lost['resume_mode'] == 'guarded_reopen'
        assert lost['generation'] > before['generation']
        resume = authority.request_control('synthetic-restart', 'resume', generation=lost['generation'], operation_key='restart-resume')
        assert resume['result'] == 'guarded_reopen_queued'
        second, after = launch(2)
        assert after['generation'] > before['generation'] and after['bridge_pid'] != before['bridge_pid']
        _, second_browsers = identified_tree(second, after['bridge_pid'])
        assert first_browsers.isdisjoint(second_browsers)
        assert after['session_id'] == before['session_id']
        row = authority.projection()['sessions'][0]
        assert row['live'] and row['state'] == 'NEEDS_INPUT'
        with pytest.raises(ValueError, match='stale'):
            authority.assert_owner(before['session_id'], before['generation'], before['worker_id'])
        second.stdin.write('close\n'); second.stdin.flush()
        assert second.wait(timeout=15) == 0, second.stderr.read()
        final = authority.projection()['sessions'][0]
        assert final['state'] == 'STOPPED' and not final['live']
    finally:
        for proc in workers:
            if proc.poll() is None:
                descendants, _ = identified_tree(proc)
                kill_owned(proc, descendants)
            if proc.stdin: proc.stdin.close()
            if proc.stderr: proc.stderr.close()
        server.shutdown(); server.server_close(); thread.join(5)

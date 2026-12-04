import threading,time
import pytest
from src.db.workflow_store import WorkflowStore
from src.workflow.session_manager import SessionAuthority

class LocalTransport:
    def __init__(self):self.calls=[];self.entered=threading.Event();self.release=threading.Event();self.value='initial';self.opened=False
    def call(self,tool,params):
        self.calls.append(tool)
        if tool=='open':self.opened=True;return {'session_id':'actual-tab-1','url':'https://one.invalid/apply'}
        if tool=='answer_field':self.entered.set();assert self.release.wait(5);self.value='agent';return {}
        if tool=='page_state':return {'url':'https://one.invalid/apply','fingerprint':self.value,'fields':[]}
        if tool=='session_info':return {'session_id':'actual-tab-1','url':'https://one.invalid/apply','storage_state':{'cookies':[]}}
        if tool=='close':self.opened=False;return {'closed':True}
        return {}

def test_takeover_waits_for_inflight_action_and_same_tab_resume_reobserves(tmp_path):
    from src.workflow.session_runtime import OwnedBrowser,SessionHalted
    from src.workflow.browser_bridge import BrowserBridge
    a=SessionAuthority(WorkflowStore(tmp_path/'state.sqlite'));a.worker_heartbeat('worker')
    row=a.request_start('wf',case_id='case',url='https://one.invalid/apply');row=a.claim_next('worker')
    raw=LocalTransport();handle=OwnedBrowser(a,row,'worker',BrowserBridge(raw))
    handle.bridge.open('https://one.invalid/apply')
    errors=[]
    def fill():
        try:handle.call('answer_field',{})
        except BaseException as e:errors.append(e)
    fill_thread=threading.Thread(target=fill);fill_thread.start();assert raw.entered.wait(2)
    cmd=a.request_control('wf','takeover',generation=row['generation'],operation_key='takeover')
    assert handle.poll() is False
    assert a.projection()['sessions'][0]['owner']=='agent'
    raw.release.set();fill_thread.join(5);assert not errors
    assert handle.poll() is True
    assert a.projection()['sessions'][0]['owner']=='human'
    count=len(raw.calls)
    with pytest.raises(SessionHalted):handle.bridge.page_state()
    assert len(raw.calls)==count and raw.opened
    # A deterministic human actor edits this same retained transport/tab.
    raw.value='human-edited'
    assert handle.bridge.close()['retained'] and raw.opened
    a.request_control('wf','resume',generation=row['generation'],operation_key='resume')
    assert handle.poll() is True
    opened=handle.bridge.open('https://one.invalid/apply')
    assert opened['fingerprint']=='human-edited'
    assert raw.calls.count('open')==1 and 'close' not in raw.calls
    assert a.projection()['sessions'][0]['owner']=='agent'


def test_real_chromium_retains_exact_tab_and_human_edit_without_reopen(tmp_path,monkeypatch):
    import http.server,functools
    from src.workflow.session_runtime import OwnedBrowser,SessionHalted
    from src.workflow.browser_bridge import BrowserBridge,StdioTransport
    monkeypatch.setenv('GCE_APPLY_SESSION_DIR',str(tmp_path/'saved-sessions'))
    site=tmp_path/'site';site.mkdir();(site/'index.html').write_text('<!doctype html><title>Local S6 ATS fixture</title><h1>Application</h1><label>Name<input name="name" required></label>',encoding='utf8')
    server=http.server.ThreadingHTTPServer(('127.0.0.1',0),functools.partial(http.server.SimpleHTTPRequestHandler,directory=str(site)))
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start();url='http://127.0.0.1:'+str(server.server_address[1])+'/index.html'
    a=SessionAuthority(WorkflowStore(tmp_path/'state.sqlite'));a.worker_heartbeat('worker')
    a.request_start('wf',case_id='case',url=url);row=a.claim_next('worker')
    transport=StdioTransport();raw=BrowserBridge(transport);handle=OwnedBrowser(a,row,'worker',raw)
    try:
        handle.bridge.open(url);original=raw.session_info();original_proc=transport._proc.pid
        field=handle.bridge.list_fields()[0]
        handle.bridge.answer_field(field.field_id,'Agent value')
        a.request_control('wf','takeover',generation=row['generation'],operation_key='takeover')
        assert handle.poll()
        assert a.projection()['sessions'][0]['owner']=='human'
        with pytest.raises(SessionHalted):handle.bridge.answer_field(field.field_id,'Must not happen')
        assert handle.bridge.close()['retained']
        # Deterministic human actor uses the SAME original bounded capability server.
        # This is component retention evidence, not yet normal-UI/worker acceptance.
        raw.answer_field(field.field_id,'Human changed value')
        time.sleep(.2)
        assert transport._proc.pid==original_proc and transport._proc.poll() is None
        assert raw.session_info()['session_id']==original['session_id']
        a.request_control('wf','resume',generation=row['generation'],operation_key='resume')
        assert handle.poll()
        reopened=handle.bridge.open(url)
        assert reopened['retained'] and transport._proc.pid==original_proc
        text=raw._call('list_fields',{})
        assert 'Human changed value' in str(text)
        assert raw.session_info()['session_id']==original['session_id']
    finally:
        raw.close();server.shutdown();server.server_close();thread.join(5)


def test_real_preflight_and_walk_share_context_without_losing_retained_tab(tmp_path,monkeypatch):
    import http.server,functools
    from src.workflow.session_runtime import OwnedBrowser
    from src.workflow.browser_bridge import BrowserBridge,StdioTransport
    site=tmp_path/'site';site.mkdir()
    for name in ['preflight','application']:(site/(name+'.html')).write_text('<!doctype html><title>'+name+'</title><h1>'+name+'</h1><label>Name<input name="name"></label>',encoding='utf8')
    server=http.server.ThreadingHTTPServer(('127.0.0.1',0),functools.partial(http.server.SimpleHTTPRequestHandler,directory=str(site)))
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start();base='http://127.0.0.1:'+str(server.server_address[1])
    a=SessionAuthority(WorkflowStore(tmp_path/'state.sqlite'));a.worker_heartbeat('worker');a.request_start('wf',case_id='case',url=base+'/application.html');row=a.claim_next('worker')
    transport=StdioTransport();raw=BrowserBridge(transport);handle=OwnedBrowser(a,row,'worker',raw)
    try:
        preflight=handle.preflight_bridge();preflight.open(base+'/preflight.html');sid=raw.session_info()['session_id'];pid=transport._proc.pid
        preflight.close();assert transport._proc.poll() is None
        handle.bridge.open(base+'/application.html')
        assert raw.current_url()==base+'/application.html' and raw.session_info()['session_id']==sid and transport._proc.pid==pid
        field=raw.list_fields()[0];raw.answer_field(field.field_id,'Retained human edit')
        a.request_control('wf','takeover',generation=row['generation'],operation_key='takeover');assert handle.poll()
        a.request_control('wf','resume',generation=row['generation'],operation_key='resume');assert handle.poll()
        # A restarted service may re-run its preflight; this must not navigate away.
        preflight.open(base+'/preflight.html');preflight.close();handle.bridge.open(base+'/application.html')
        assert raw.current_url()==base+'/application.html' and 'Retained human edit' in str(raw._call('list_fields',{}))
        assert raw.session_info()['session_id']==sid and transport._proc.pid==pid
    finally:raw.close();server.shutdown();server.server_close();thread.join(5)


def test_acknowledged_stop_unwinds_old_walk_without_failed_workflow_or_new_tool(tmp_path):
    from src.workflow.session_runtime import OwnedBrowser,SessionHalted
    from src.workflow.browser_bridge import BrowserBridge
    a=SessionAuthority(WorkflowStore(tmp_path/'state.sqlite'));a.worker_heartbeat('worker')
    a.request_start('wf',case_id='case',url='https://one.invalid/apply');row=a.claim_next('worker')
    raw=LocalTransport();handle=OwnedBrowser(a,row,'worker',BrowserBridge(raw));handle.bridge.open('https://one.invalid/apply')
    command=a.request_control('wf','stop',generation=row['generation'],operation_key='stop')
    assert handle.poll()
    count=len(raw.calls)
    with pytest.raises(SessionHalted):handle.bridge.page_state()
    assert len(raw.calls)==count
    assert a.acknowledge_control(command['command_id'],row['generation'],'worker')['status']=='acknowledged'

import os,threading
from pathlib import Path
import pytest
from playwright.sync_api import sync_playwright,expect
from s5_test_support import package_case
from src.workflow import ui_server as ui
from src.workflow.session_manager import SessionAuthority

@pytest.mark.parametrize('width',[390,1280])
def test_one_canonical_view_meter_jobs_drawer_sessions_reload(tmp_path,monkeypatch,width):
    monkeypatch.setenv("GCE_UI_VARIANT","reviewed")
    store,wf,draft,service,req=package_case(tmp_path,monkeypatch)
    authority=SessionAuthority(store)
    authority.request_start(wf.workflow_id,case_id='case-real',url='https://one.invalid/apply')
    for i in range(24):authority.request_start('fixture-'+str(i),case_id='case-'+str(i),url='https://host'+str(i)+'.invalid/apply')
    ctx=ui.build_ui_workflow_context(store=store,approval_service=service)
    server=ui.make_server(context=ctx);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    url='http://127.0.0.1:'+str(server.server_address[1]);evidence=Path(os.environ.get('S2_EVIDENCE_DIR',tmp_path));evidence.mkdir(parents=True,exist_ok=True)
    try:
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True);context=browser.new_context(viewport={'width':width,'height':900})
            context.route('**/*',lambda r:r.continue_() if r.request.url.startswith(url+'/') else r.abort())
            page=context.new_page();errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
            page.goto(url+'/#sessions')
            expect(page.locator('#session-meter')).to_contain_text('Tabs 0/3 · queued 25')
            expect(page.locator('#sessions-body article')).to_have_count(25)
            expect(page.locator('#sessions-body')).to_contain_text('worker_offline')
            page.reload();expect(page.locator('#sessions-body article')).to_have_count(25)
            page.locator('[data-nav="jobs"]').click()
            row=page.locator('#rows tr[data-id="'+wf.workflow_id+'"]')
            expect(row.locator('[data-s6-row-session]')).to_contain_text('QUEUED')
            row.press('Enter');expect(page.locator('#drawer')).to_have_attribute('aria-busy','false')
            page.locator('[data-tab="application"]').click()
            expect(page.locator('#panel-application [data-session-label]')).to_contain_text('QUEUED')
            expect(page.locator('#panel-application')).not_to_contain_text('you have the wheel')
            page.keyboard.press('Escape');expect(row).to_be_focused()
            assert page.evaluate('document.documentElement.scrollWidth')<=width+1
            page.screenshot(path=str(evidence/('s6-c1-'+str(width)+'.png')),full_page=True)
            assert not errors,errors
            browser.close()
    finally:server.shutdown();server.server_close();thread.join(timeout=5)


def test_pending_ack_disables_sibling_session_controls(tmp_path, monkeypatch):
    import json
    monkeypatch.setenv('GCE_UI_VARIANT', 'reviewed')
    store, wf, draft, approval, request = package_case(tmp_path, monkeypatch)
    authority = SessionAuthority(store)
    authority.worker_heartbeat('worker')
    authority.request_start(wf.workflow_id, case_id='case-real', url='https://one.invalid/apply')
    row = authority.claim_next('worker')
    authority.acknowledge_open(row['session_id'], row['generation'], 'worker')
    authority.set_wait(row['session_id'], row['generation'], 'worker', 'TAKEOVER')
    server = ui.make_server(context=ui.build_ui_workflow_context(store=store, approval_service=approval))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = 'http://127.0.0.1:' + str(server.server_address[1])
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(url + '/#jobs')
            page.locator('#rows tr[data-id="' + wf.workflow_id + '"]').press('Enter')
            expect(page.locator('#drawer')).to_have_attribute('aria-busy', 'false')
            page.locator('[data-tab="application"]').click()
            panel = page.locator('#panel-application')
            panel.locator('[data-session-action="resume"]').click()
            expect(panel.locator('[data-session-action="stop"]')).to_be_disabled()
            expect(panel.locator('[data-session-action="later"]')).to_be_disabled()
            assert authority.projection()['sessions'][0]['owner'] == 'human'
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_controls_are_disabled_before_pending_request_returns(tmp_path, monkeypatch):
    monkeypatch.setenv('GCE_UI_VARIANT', 'reviewed')
    store, wf, draft, approval, request = package_case(tmp_path, monkeypatch)
    authority = SessionAuthority(store)
    authority.worker_heartbeat('worker')
    authority.request_start(wf.workflow_id, case_id='case-real', url='https://one.invalid/apply')
    row = authority.claim_next('worker')
    authority.acknowledge_open(row['session_id'], row['generation'], 'worker')
    authority.set_wait(row['session_id'], row['generation'], 'worker', 'TAKEOVER')
    server = ui.make_server(context=ui.build_ui_workflow_context(store=store, approval_service=approval))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = 'http://127.0.0.1:' + str(server.server_address[1])
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(url + '/#jobs')
            page.locator('#rows tr[data-id="' + wf.workflow_id + '"]').press('Enter')
            expect(page.locator('#drawer')).to_have_attribute('aria-busy', 'false')
            page.locator('[data-tab="application"]').click()
            page.evaluate('''() => { const original = window.fetch; window.fetch = (...args) => {
                if (String(args[0]).endsWith('/apply-control')) return new Promise(resolve => { window.releaseControl = () => resolve(new Response(JSON.stringify({ok:true,control:{status:'requested'}}), {status:200,headers:{'Content-Type':'application/json'}})); });
                return original(...args); }; }''')
            panel = page.locator('#panel-application')
            panel.locator('[data-session-action="resume"]').click()
            expect(panel.locator('[data-session-action="stop"]')).to_be_disabled(timeout=2000)
            expect(panel.locator('[data-session-action="later"]')).to_be_disabled(timeout=2000)
            page.evaluate('window.releaseControl()')
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_session_refresh_rejects_out_of_order_projection(tmp_path, monkeypatch):
    import json
    monkeypatch.setenv('GCE_UI_VARIANT', 'reviewed')
    store, wf, draft, approval, request = package_case(tmp_path, monkeypatch)
    authority = SessionAuthority(store)
    authority.worker_heartbeat('worker')
    authority.request_start(wf.workflow_id, case_id='case-real', url='https://one.invalid/apply')
    row = authority.claim_next('worker')
    authority.acknowledge_open(row['session_id'], row['generation'], 'worker')
    authority.set_wait(row['session_id'], row['generation'], 'worker', 'TAKEOVER')
    old = authority.projection()
    server = ui.make_server(context=ui.build_ui_workflow_context(store=store, approval_service=approval))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = 'http://127.0.0.1:' + str(server.server_address[1])
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(url + '/#sessions')
            expect(page.locator('#sessions-body')).to_contain_text('TAKEOVER')
            page.evaluate('''old => { const original = window.fetch; let captured = false;
              window.fetch = (...args) => {
                if (!captured && String(args[0]) === '/api/apply-sessions') {
                  captured = true;
                  return new Promise(resolve => { window.releaseOldProjection = () => resolve(new Response(JSON.stringify(old), {status:200,headers:{'Content-Type':'application/json'}})); });
                }
                return original(...args);
              };
            }''', old)
            page.evaluate('window.oldProjectionPromise = s6RefreshSessions(); true')
            command = authority.request_control(wf.workflow_id, 'stop', generation=row['generation'], operation_key='stop')
            authority.acknowledge_control(command['command_id'], row['generation'], 'worker', closed=True)
            page.evaluate('s6RefreshSessions()')
            expect(page.locator('#sessions-body')).to_contain_text('STOPPED')
            page.evaluate('window.releaseOldProjection(); window.oldProjectionPromise')
            expect(page.locator('#sessions-body')).to_contain_text('STOPPED')
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_drawer_uses_newer_canonical_session_when_application_response_is_delayed(tmp_path, monkeypatch):
    monkeypatch.setenv('GCE_UI_VARIANT', 'reviewed')
    store, wf, draft, approval, request = package_case(tmp_path, monkeypatch)
    authority = SessionAuthority(store)
    authority.worker_heartbeat('worker')
    authority.request_start(wf.workflow_id, case_id='case-real', url='https://one.invalid/apply')
    row = authority.claim_next('worker')
    authority.acknowledge_open(row['session_id'], row['generation'], 'worker')
    authority.set_wait(row['session_id'], row['generation'], 'worker', 'NEEDS_INPUT')
    server = ui.make_server(context=ui.build_ui_workflow_context(store=store, approval_service=approval))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = 'http://127.0.0.1:' + str(server.server_address[1])
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(url + '/#jobs')
            page.evaluate('''() => { const original = window.fetch; window.fetch = async (...args) => {
              const response = await original(...args);
              if (String(args[0]).endsWith('/application')) {
                window.applicationResponseWaiting = true;
                await new Promise(resolve => { window.releaseApplicationResponse = resolve; });
              }
              return response;
            }; }''')
            page.locator('#rows tr[data-id="' + wf.workflow_id + '"]').press('Enter')
            page.wait_for_function('window.applicationResponseWaiting === true')
            cmd = authority.request_control(wf.workflow_id, 'takeover', generation=row['generation'], operation_key='takeover')
            authority.acknowledge_control(cmd['command_id'], row['generation'], 'worker')
            page.evaluate('s6RefreshSessions()')
            page.evaluate('window.releaseApplicationResponse()')
            expect(page.locator('#drawer')).to_have_attribute('aria-busy', 'false')
            page.locator('[data-tab="application"]').click()
            expect(page.locator('#panel-application [data-session-label]')).to_contain_text('TAKEOVER', timeout=500)
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)

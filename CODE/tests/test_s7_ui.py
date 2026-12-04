from pathlib import Path
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
import pytest
from playwright.sync_api import sync_playwright,expect
from s2_browser_support import public_project,environment


@pytest.fixture
def discovery_server(tmp_path):
    source=Path(__file__).resolve().parents[1]
    project=public_project(source,tmp_path/'project')
    if (source/'sitecustomize.py').exists():shutil.copy2(source/'sitecustomize.py',project/'sitecustomize.py')
    shutil.copytree(source/'browser/node_modules',project/'CODE/browser/node_modules')
    runtime=tmp_path/'runtime';env=environment(project,runtime,'reviewed')
    logpath=runtime/'fixture-server.log'
    with logpath.open('w',encoding='utf8') as log:
        process=subprocess.Popen([sys.executable,str(source/'tests/s7_fixture_server.py'),'0','--worker'],cwd=project,env=env,stdout=log,stderr=subprocess.STDOUT)
        try:
            url=None;deadline=time.monotonic()+40
            while time.monotonic()<deadline:
                text=logpath.read_text(encoding='utf8',errors='replace');match=re.search(r'UI running at http://localhost:(\d+)',text)
                if match:url='http://127.0.0.1:'+match[1];break
                if process.poll() is not None:break
                time.sleep(.2)
            assert url,logpath.read_text(encoding='utf8',errors='replace')
            yield url,runtime
        finally:
            process.terminate()
            try:process.wait(timeout=10)
            except subprocess.TimeoutExpired:process.kill();process.wait()


def test_s7_saved_search_precision_scoped_counts_preferences_and_reload(discovery_server,tmp_path):
    url,runtime=discovery_server;errors=[]
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True);context=browser.new_context(permissions=['clipboard-read','clipboard-write'],viewport={'width':1280,'height':900})
        context.route('**/*',lambda r:r.continue_() if r.request.url.startswith(url+'/') else r.abort())
        page=context.new_page();page.on('pageerror',lambda e:errors.append(str(e)))
        page.goto(url+'/#discovery');expect(page.locator('#s7-search-select')).to_have_value('gb')
        expect(page.locator('#disc-posted')).to_have_value('8');expect(page.locator('#s7-google-link')).to_have_attribute('href',re.compile('qdr%3Ah8'))
        page.locator('#s7-copy-url').click();assert 'qdr%3Ah8' in page.evaluate('navigator.clipboard.readText()')
        with page.expect_response(lambda response:
                response.request.method == 'POST' and response.url.endswith('/api/discovery/run')) as search:
            page.locator('#disc-search-now').click()
        assert search.value.status == 200, search.value.text()
        assert search.value.json()['run']['status'] == 'completed'
        try:expect(page.locator('#discovery-feed .disc-job')).to_have_count(2)
        except AssertionError as error:raise AssertionError(str(error)+'\nUI status: '+page.locator('#s7-status').inner_text()+'\nFeed: '+page.locator('#discovery-feed').inner_text()+'\nAPI: '+str(page.request.get(url+'/api/discovery/jobs?profile_id=gb&tab=all').json())+'\nErrors: '+str(errors)) from error
        expect(page.locator('#discovery-summary')).to_contain_text('1')
        expect(page.locator('#disc-dupe-note')).to_contain_text('1 merged listings · 1 age-verified · 1 unverified')
        page.locator('details.disc-advanced summary').click()
        page.locator('#disc-title-alternatives').fill('Analytics Engineer')
        page.locator('#disc-skills').fill('Python, SQL')
        page.locator('#disc-work-mode').select_option('hybrid')
        page.locator('#disc-save-profile').click()
        expect(page.locator('#s7-status')).to_contain_text('Saved search loaded')
        profiles=page.request.get(url+'/api/discovery/profiles').json()['profiles']
        gb=next(profile for profile in profiles if profile['profile_id']=='gb')
        assert gb['title_alternatives']==['Analytics Engineer']
        assert gb['skills']==['Python','SQL'] and gb['mode']=='hybrid'
        expect(page.locator('#disc-xray-q')).to_contain_text('"Analytics Engineer"')
        page.locator('#s7-search-select').select_option('de');expect(page.locator('#disc-posted')).to_have_value('12')
        expect(page.locator('#discovery-feed .disc-job')).to_have_count(0)
        page.locator('#disc-location').fill('München & remote');expect(page.locator('#s7-status')).to_contain_text('Staged')
        page.locator('#disc-search-now').click();expect(page.locator('#s7-status')).to_contain_text('Save or reconcile')
        page.locator('#disc-save-profile').click();expect(page.locator('#s7-status')).to_contain_text('Saved search loaded')
        page.reload();expect(page.locator('#s7-search-select')).to_have_value('de');expect(page.locator('#disc-location')).to_have_value('München & remote')
        page.locator('#s7-search-select').select_option('gb');expect(page.locator('#disc-posted')).to_have_value('8');expect(page.locator('#discovery-feed .disc-job')).to_have_count(2)
        page.locator('#disc-sources-panel [data-mode=paid]').click();expect(page.locator('#disc-usage')).to_contain_text('none (run will be blocked)')
        page.locator('#disc-search-now').click();expect(page.locator('#s7-status')).to_contain_text('Request blocked')
        expect(page.locator('#discovery-feed .disc-job')).to_have_count(2)
        page.locator('#disc-sources-panel [data-mode=free]').click();expect(page.locator('#dv-prov-jobspy')).to_be_checked()
        page.locator('.disc-skip').first.click();expect(page.locator('#discovery-feed .disc-job')).to_have_count(1)
        page.locator('[data-disc-view=skipped]').click();expect(page.locator('#discovery-feed .disc-job')).to_have_count(1)
        page.locator('#s7-search-select').select_option('de')
        with page.expect_response(lambda response:
                response.request.method == 'POST' and response.url.endswith('/api/discovery/run')) as search:
            page.locator('#disc-search-now').click()
        assert search.value.status == 200, search.value.text()
        assert search.value.json()['run']['status'] == 'completed'
        expect(page.locator('#discovery-feed .disc-job')).to_have_count(2)
        page.locator('[data-nav=settings]').click();expect(page.locator('#disc-threshold')).to_have_value('0')
        page.locator('#disc-mode').select_option('hybrid');expect(page.locator('#s7-settings-status')).to_contain_text('Preference saved')
        page.locator('#disc-save').click();expect(page.locator('#s7-settings-status')).to_contain_text('configuration saved')
        page.locator('[data-nav=discovery]').click();expect(page.locator('#disc-sources-panel [data-mode=hybrid]')).to_have_class(re.compile('on'))
        for width in [390,800,1280]:
            page.set_viewport_size({'width':width,'height':900});assert page.evaluate('document.documentElement.scrollWidth')<=width+1
        assert not errors,errors
        browser.close()


def test_unspecified_work_mode_clears_remote_clause_and_saved_flags(discovery_server):
    url, _ = discovery_server
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context()
        context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(url + '/') else route.abort())
        page = context.new_page()
        page.goto(url + '/#discovery')
        expect(page.locator('#s7-search-select')).to_have_value('gb')
        page.locator('details.disc-advanced summary').click()
        mode = page.locator('#disc-work-mode')
        query = page.locator('#disc-xray-q')
        mode.select_option('remote')
        page.locator('#disc-mode-hard-filter').check()
        expect(query).to_contain_text('"work from home"')
        mode.select_option('')
        expect(page.locator('#disc-remote-only')).not_to_be_checked()
        expect(page.locator('#disc-mode-hard-filter')).not_to_be_checked()
        expect(query).not_to_contain_text('"work from home"')
        page.locator('#disc-save-profile').click()
        expect(page.locator('#s7-status')).to_contain_text('Saved search loaded')
        profile = next(item for item in page.request.get(url + '/api/discovery/profiles').json()['profiles']
                       if item['profile_id'] == 'gb')
        assert profile['mode'] == '' and not profile['remote_only'] and not profile['mode_hard_filter']
        page.reload()
        expect(mode).to_have_value('')
        expect(query).to_contain_text(profile['role_query'])
        expect(query).not_to_contain_text('"work from home"')
        browser.close()


def test_settings_navigation_does_not_replace_saved_preference(discovery_server):
    url,_=discovery_server
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        context=browser.new_context(viewport={'width':1280,'height':900})
        context.route('**/*',lambda r:r.continue_() if r.request.url.startswith(url+'/') else r.abort())
        page=context.new_page();page.goto(url+'/#discovery')
        expect(page.locator('#s7-search-select')).to_have_value('gb')
        held=[];health=[]
        def hold_second_health(route):
            health.append(route.request.url)
            if len(health)==2:held.append((route,route.fetch()))
            else:route.continue_()
        page.route('**/api/health',hold_second_health)
        page.evaluate("() => { window.settingsHashChanged = new Promise(resolve => window.addEventListener('hashchange', resolve, {once:true})); }")
        page.locator('[data-nav=settings]').click()
        page.evaluate('window.settingsHashChanged')
        expect(page.locator('#disc-threshold')).to_have_value('0')
        page.locator('#disc-mode').select_option('hybrid')
        expect(page.locator('#s7-settings-status')).to_contain_text('Preference saved')
        if held:
            page.evaluate("""() => { window.settingsPanelReplaced = new Promise(resolve => {
              const old = document.querySelector('#discovery-config-panel');
              new MutationObserver((_,observer) => {
                const current = document.querySelector('#discovery-config-panel');
                if (current && current !== old) { observer.disconnect(); resolve(); }
              }).observe(document.querySelector('#settings-body'), {childList:true});
            }); }""")
            held[0][0].fulfill(response=held[0][1])
            page.evaluate('window.settingsPanelReplaced')
            expect(page.locator('#disc-threshold')).to_have_value('0')
        expect(page.locator('#disc-mode')).to_have_value('hybrid')
        expect(page.locator('#s7-settings-status')).to_contain_text('Preference saved')
        # Explicit refresh must remain a new read even when duplicate navigation is suppressed.
        before=len(health)
        page.locator('#settings-refresh').click()
        expect(page.locator('#disc-mode')).to_have_value('hybrid')
        assert len(health)>before
        context.close();browser.close()


def test_s7_real_intake_import_pending_completion_reuse_and_workflow_link(discovery_server,tmp_path):
    from docx import Document
    url,runtime=discovery_server
    document=Document();document.add_heading('Synthetic Applicant');document.add_paragraph('Data Engineer');document.add_heading('Experience');document.add_paragraph('Built Python and SQL pipelines.');base=tmp_path/'synthetic.docx';document.save(base)
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True);page=browser.new_page(viewport={'width':1280,'height':900})
        page.route('**/*',lambda r:r.continue_() if r.request.url.startswith(url+'/') else r.abort())
        page.goto(url+'/#resumes');page.locator('#upload-resume').click();expect(page.locator('#resume-upload-inline')).to_be_visible();expect(page.locator('#resume-modal')).to_have_count(0);page.locator('#resume-country').select_option('GB');page.locator('#resume-file').set_input_files(str(base));page.locator('#resume-form button[type=submit]').click();expect(page.locator('#resume-file')).to_have_value('',timeout=30000)
        page.locator('[data-nav=discovery]').click()
        expect(page.locator('#s7-search-select')).to_have_value('gb')
        # Search is synchronous on the server. Check its result before the
        # unchanged render deadline starts for the returned import controls.
        with page.expect_response(lambda response:
                response.request.method == 'POST' and response.url.endswith('/api/discovery/run')) as search:
            page.locator('#disc-search-now').click()
        assert search.value.status == 200, search.value.text()
        assert search.value.json()['run']['status'] == 'completed'
        expect(page.locator('.disc-import')).to_have_count(2)
        page.locator('.disc-import').first.click();expect(page.locator('#job-profile option')).to_have_count(2);page.locator('#job-profile').select_option(page.locator('#job-profile option').nth(1).get_attribute('value'))
        page.locator('#job-form button[type=submit]').click();expect(page.locator('#job-modal')).not_to_be_visible(timeout=30000);expect(page.locator('#drawer')).to_be_visible()
        expect(page.locator('#drawer-id')).to_contain_text('wf_')
        workflow=page.locator('#drawer-id').text_content().replace('/','').strip();assert workflow
        page.locator('#close-drawer').click();page.locator('#disc-refresh').click()
        expect(page.locator('#s7-import-count')).to_have_text('1',timeout=30000)
        page.locator('[data-disc-view=imported]').click();expect(page.locator('#discovery-feed .disc-job')).to_have_count(1)
        link=page.locator('#discovery-feed a[href^="#workflow:"]');assert workflow in link.get_attribute('href')
        link.click();expect(page.locator('#drawer')).to_be_visible();expect(page.locator('#drawer-id')).to_contain_text(workflow)
        page.locator('#close-drawer').click();page.locator('[data-nav=discovery]').click();page.locator('[data-disc-view=imported]').click()
        page.locator('[data-s7-reuse]').click();expect(page.locator('#s7-import-count')).to_have_text('1')
        page.locator('#s7-view-attempts').click()
        try:expect(page.locator('#s7-attempts')).to_contain_text('reused')
        except AssertionError as error:raise AssertionError(str(error)+'\nStatus: '+page.locator('#s7-status').inner_text()+'\nSummary: '+str(page.request.get(url+'/api/discovery/summary?profile_id=gb').json())) from error
        page.reload();page.locator('#s7-view-attempts').click();expect(page.locator('#s7-attempts')).to_contain_text(workflow)
        browser.close()


def test_s7_staged_boards_survive_reload_and_stale_xray_cannot_replace_new_preview(discovery_server):
    url,runtime=discovery_server
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True);page=browser.new_page(viewport={'width':1280,'height':900})
        page.route('**/*',lambda r:r.continue_() if r.request.url.startswith(url+'/') else r.abort())
        page.goto(url+'/#discovery');expect(page.locator('#s7-search-select')).to_have_value('gb')
        page.locator('#disc-prov-rows details summary').click();page.locator('#s7-sites input[value=indeed]').check()
        expect(page.locator('#s7-status')).to_contain_text('Staged');page.locator('#disc-refresh').click()
        expect(page.locator('#s7-status')).to_contain_text('Restored staged')
        saved=page.request.get(url+'/api/discovery/profiles').json();assert next(p for p in saved['profiles'] if p['profile_id']=='gb')['sites']==['linkedin']
        page.reload();expect(page.locator('#s7-status')).to_contain_text('Restored staged')
        held=[]
        def delay_old(route):
            if 'Stale+Role' in route.request.url:held.append(route)
            else:route.continue_()
        page.route('**/api/discovery/xray/preview?**',delay_old)
        page.locator('#disc-role').fill('Stale Role')
        # Wait for the actual intercepted request, not an arbitrary browser sleep.
        with page.expect_request(lambda request:'Stale+Role' in request.url):page.locator('#disc-xray-role').dispatch_event('input')
        page.locator('#disc-role').fill('Fresh Role');expect(page.locator('#disc-xray-q')).to_contain_text('Fresh Role')
        assert held;held[0].fulfill(status=200,content_type='application/json',body=json.dumps({'query':'STALE SENTINEL','google_url':'https://www.google.com/search?q=stale','posted_within_hours':8,'precision_note':'old fixture'}))
        expect(page.locator('#disc-xray-q')).to_contain_text('Fresh Role')
        page.locator('#s7-search-name').fill('Third saved search');page.locator('#s7-new-search').click()
        expect(page.locator('#s7-search-select')).to_have_value(re.compile('search-'))
        new_id=page.locator('#s7-search-select').input_value();page.reload();expect(page.locator('#s7-search-select')).to_have_value(new_id)
        expect(page.locator('#s7-search-name')).to_have_value('Third saved search')
        profiles=page.request.get(url+'/api/discovery/profiles').json()['profiles']
        assert next(p for p in profiles if p['profile_id']=='gb')['role_query']=='Data Engineer'
        browser.close()

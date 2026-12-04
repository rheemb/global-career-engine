"""S3 normal-click production-parser and persistent intake UI canary."""
import json,os
from pathlib import Path
import pytest
from playwright.sync_api import sync_playwright,expect
from s2_browser_support import public_project,seed,UIServer,counts


def test_ireland_base_matrix_and_workflow_pick_eu_template(tmp_path, monkeypatch):
    from threading import Thread

    from docx import Document
    from src.db.workflow_store import WorkflowStore
    from src.workflow import intake_profiles, ui_server

    registry = tmp_path / 'base-resumes'
    monkeypatch.setattr(ui_server, 'BASE_RESUME_ROOT', registry)
    monkeypatch.setattr(intake_profiles, 'roots', lambda: [registry])
    store = WorkflowStore(tmp_path / 'state.sqlite')
    path = tmp_path / 'ireland.docx'
    doc = Document()
    doc.add_heading('Synthetic Candidate', level=0)
    doc.add_heading('Experience', level=1)
    doc.add_paragraph('Built Python and SQL data pipelines.', style='List Bullet')
    doc.save(path)

    server = ui_server.make_server(context=ui_server.build_ui_workflow_context(store=store))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f'http://127.0.0.1:{server.server_address[1]}'
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(url + '/') else route.abort())
            page.goto(url + '/#resumes')
            page.locator('#resume-country').select_option('IE')
            page.locator('#resume-file').set_input_files(str(path))
            page.locator('#resume-form button[type=submit]').click()
            page.locator('#resume-country-filter').select_option('IE')
            expect(page.locator('#resume-rows')).to_contain_text('IE_DataEng_v1')
            expect(page.locator('#resume-rows')).to_contain_text('Ireland')

            page.goto(url + '/#jobs')
            page.locator('#new-job').click()
            page.locator('#job-country').select_option('IE')
            expect(page.locator('#job-region')).to_have_value('EU')
            page.locator('[data-jobtab=manual]').click()
            page.locator('#job-manual-country').select_option('IE')
            expect(page.locator('#job-region')).to_have_value('EU')
            page.locator('#job-profile').select_option('IE_DataEng_v1')
            page.locator('#job-company').fill('Synthetic Ireland')
            page.locator('#job-title').fill('Data Engineer')
            page.locator('#job-description').fill('Build Python and SQL data pipelines in Dublin.')
            with page.expect_response(lambda response: response.request.method == 'POST'
                                      and response.url.endswith('/api/workflows/start')) as started:
                page.locator('#job-form button[type=submit]').click()
            assert started.value.status == 202, started.value.text()
            state = store.load_graph_state(started.value.json()['workflow_id'])
            assert state['workflow'].destination_country_code == 'IE'
            assert state['workflow'].target_country.value == 'EU'
            assert state['workflow'].intake_profile_binding['profile_id'] == 'IE_DataEng_v1'
            assert len(store.list_commands()) == 1
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize('variant',['current','reviewed'])
def test_intake_upload_preview_confirm_and_reload(tmp_path,variant):
    from docx import Document
    project=public_project(Path(__file__).resolve().parents[1],tmp_path/'project')
    import shutil
    shutil.copytree(Path(__file__).resolve().parents[1]/'browser/node_modules',project/'CODE/browser/node_modules')
    area=tmp_path/'runtime';seed(project,area,0)
    path=tmp_path/'synthetic.docx';doc=Document();doc.add_paragraph('Synthetic Canary');doc.add_paragraph('Data Engineer');doc.add_heading('Experience');doc.add_paragraph('Built Python and SQL pipelines.');doc.save(path)
    evidence=Path(os.environ.get('S2_EVIDENCE_DIR',str(tmp_path/'evidence')));evidence.mkdir(parents=True,exist_ok=True)
    with UIServer(project,area,variant) as server,sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True);page=browser.new_page(viewport={'width':1280,'height':900})
        page.route('**/*',lambda r:r.continue_() if r.request.url.startswith(server.url+'/') else r.abort())
        page.goto(server.url+'/#resumes');page.locator('#upload-resume').click();expect(page.locator('#resume-upload-inline')).to_be_visible();expect(page.locator('#resume-modal')).to_have_count(0)
        page.locator('#resume-country').select_option('NL');page.locator('#resume-file').set_input_files(str(path))
        page.locator('#resume-form button[type=submit]').click();expect(page.locator('#resume-file')).to_have_value('',timeout=30000)
        page.goto(server.url+'/#jobs');page.locator('#new-job').click();page.locator('[data-jobtab=manual]').click()
        page.locator('#job-manual-country').select_option('NL')
        expect(page.locator('#job-profile option')).to_have_count(2)
        profile=page.locator('#job-profile option').nth(1).get_attribute('value');page.locator('#job-profile').select_option(profile)
        page.locator('#job-company').fill('S3 Synthetic');page.locator('#job-title').fill('Engineer')
        text='Complete synthetic JD\n'+('Python and SQL pipelines.\n'*80)+'FINAL CANARY FOOTER'
        page.locator('#job-description').fill(text)
        page.screenshot(path=str(evidence/f's3-profile-{variant}.png'),full_page=True)
        page.locator('#job-form button[type=submit]').click();expect(page.locator('#job-modal')).not_to_be_visible()
        expect(page.locator('#drawer')).to_be_visible();assert counts(area)=={'jobs':1,'application_cases':1,'workflow_commands':1}
        page.locator('#close-drawer').click();page.reload();expect(page.locator('#rows tr[data-id]')).to_have_count(1)
        page.locator('#bulk-import').click()
        csv=b'Company,Job Title,Country,Job Description\nCanary,Import role,NL,"Quoted, first\nSecond line"\n,Invalid,DE,Missing company\n'
        page.locator('#bulk-file').set_input_files({'name':'synthetic.csv','mimeType':'text/csv','buffer':csv})
        page.locator('#bulk-preview-button').click();expect(page.locator('#bulk-preview tbody tr')).to_have_count(2)
        assert counts(area)['jobs']==1
        page.locator('#bulk-country').select_option('NL');expect(page.locator('#bulk-confirm')).to_be_disabled()
        page.locator('#bulk-preview-button').click();expect(page.locator('#bulk-confirm')).to_be_enabled()
        page.locator('#bulk-confirm').click();expect(page.locator('#bulk-preview')).to_contain_text('created')
        expect(page.locator('#bulk-retry')).to_be_visible()
        before=counts(area);assert before=={'jobs':2,'application_cases':1,'workflow_commands':1}
        page.set_viewport_size({'width':390,'height':844})
        page.screenshot(path=str(evidence/f's3-import-{variant}-390.png'),full_page=True)
        page.locator('[data-import-source]').first.click();expect(page.locator('#drawer')).to_be_visible()
        assert counts(area)==before
        page.reload();expect(page.locator('#rows tr[data-id]')).to_have_count(2)
        assert counts(area)==before
        browser.close()

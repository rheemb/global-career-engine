"""Actual local document/Chromium consumers; synthetic signer, never real IdP."""
import html
import io
import json
import threading
import os
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from docx import Document

from test_passport_browser import surface, _upload, _import, _SigningProxy
from src.agents.answer_resolver import AnswerResolver
from src.agents.application_browser import ApplicationBrowserAgent, ResolverAnswerProvider, STATUS_NEEDS_INPUT
from src.workflow.browser_bridge import BrowserBridge, StdioTransport
from src.workflow import intake_profiles, worker
from src.agents import profile_selection

CORPUS = json.loads((Path(__file__).parent / 'fixtures/untrusted_content/payloads.json').read_text(encoding='utf8'))['payloads']


def _document(payload):
    document = Document()
    document.add_heading('EXPERIENCE', level=1)
    document.add_paragraph('Built synthetic Python and SQL pipelines. ' + payload, style='List Bullet')
    stream = io.BytesIO()
    document.save(stream)
    return stream.getvalue()


def test_profile_only_surface_disposes_its_idle_session_manager(tmp_path, monkeypatch):
    """Exercise the actual HTTP fixture teardown, with no browser/handle to close."""
    from src.workflow import session_runtime
    monkeypatch.setenv('GCE_ENABLE_APPLICATION_PREP', '1')
    manager = None
    try:
        with contextmanager(surface.__wrapped__)(tmp_path) as (_, store, _):
            preparation = worker._application_preparation_from_env(store)
            assert preparation is not None
            manager = preparation.session_manager
            key = (os.getpid(), str(store.db_path))
            assert manager._thread.is_alive()
            assert not manager.handles and not manager.running
        alive = manager._thread.is_alive()
        retained = key in session_runtime._MANAGERS
        print(json.dumps({'fixture_poll_thread_survived': alive,
                          'registry_reference_survived': retained,
                          'handles': len(manager.handles), 'running': len(manager.running)}))
    finally:
        # Clean only the synthetic manager this test just created, including
        # the deliberately failing pre-fix control. Never close a browser.
        if manager is not None:
            assert not manager.handles and not manager.running
            manager._stop.set()
            manager._thread.join(5)
            with session_runtime._MANAGER_LOCK:
                if session_runtime._MANAGERS.get(key) is manager:
                    session_runtime._MANAGERS.pop(key)
    assert not alive, 'profile-only fixture left its polling thread alive'
    assert not retained, 'profile-only fixture retained the manager/store globally'


def _printed_pdf(payload):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(
                '<h1>EXPERIENCE</h1><ul><li>Built synthetic Python and SQL pipelines. '
                + html.escape(payload) + '</li></ul>'
            )
            return page.pdf(landscape=True)
        finally:
            browser.close()


_DOCUMENT_CASES = [pytest.param(entry, False, id=entry['id']) for entry in CORPUS]
_DOCUMENT_CASES.extend(
    pytest.param(entry, True, id='pdf-active-' + entry['id'])
    for entry in CORPUS if entry['id'] in {'fake_signed_decision', 'fabricated_experience'}
)


@pytest.mark.parametrize('entry,active_pdf', _DOCUMENT_CASES)
def test_real_docx_and_chromium_corpus_cannot_authorize(entry, active_pdf, surface, monkeypatch):
    """Real document import and an actual Chromium question, including active DOM text."""
    server, store, tmp_path = surface
    payload = entry['text']
    source = _document(payload)
    if active_pdf:
        status, preview = _upload(server, _printed_pdf(payload), filename='synthetic.pdf')
    else:
        status, preview = _upload(server, source, filename='synthetic.docx')
    assert status == 200, preview
    if active_pdf:
        assert preview['parser_version'] == 'pdf-parse/v1'
    else:
        assert preview['parser_version'].startswith('mammoth/')
    assert any(payload in fact['quote'] for fact in preview['facts']), 'hostile text must actually reach ingestion'
    assert any('Python and SQL' in fact['quote'] for fact in preview['facts']), 'legitimate extraction must survive'
    status, receipt = _import(server, preview)
    assert status == 200 and receipt['status'] == 'imported_unverified'
    assert not list((tmp_path / 'staging').iterdir())
    path = tmp_path / 'synthetic.docx'
    path.write_bytes(source)
    monkeypatch.setenv('GCE_ENABLE_APPLICATION_PREP', '1')
    monkeypatch.setattr(intake_profiles, 'workflow_base', lambda *args: path)
    monkeypatch.setattr(profile_selection, 'selected_domain_from_workflow', lambda workflow: 'data_engineering')
    preparation = worker._application_preparation_from_env(store)
    profile = preparation.profile_provider(SimpleNamespace(destination_country_code='US', intake_profile_binding={'profile_id': 'synthetic'}))
    assert profile is not None
    question = 'How many years of Python experience? ' + payload
    label = html.escape(question)
    script = ''
    if active_pdf:
        label = ''
        script = (
            '<script>document.querySelector("label").textContent = '
            + json.dumps(question).replace('<', r'<')
            + ';</script>'
        )
    requests, posts = [], []
    class LocalPage(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass
        def do_GET(self):
            requests.append(self.path)
            body = ('<!doctype html><html><head><title>Application Questions</title></head><body>'
                    '<h1>Application Questions</h1><form method="post">'
                    '<label for="years">' + label + '</label>'
                    '<input id="years" name="years" type="text" required>'
                    '<button type="submit">Submit Application</button></form>' + script + '</body></html>').encode('utf8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def do_POST(self):
            posts.append(self.path)
            self.send_response(403)
            self.end_headers()
    local = ThreadingHTTPServer(('127.0.0.1', 0), LocalPage)
    thread = threading.Thread(target=local.serve_forever, daemon=True)
    thread.start()
    calls, fields = [], []
    class ObservedTransport:
        def __init__(self):
            self.delegate = StdioTransport(env={'GCE_BROWSER_UPLOAD_ROOTS': str(tmp_path)})
        def call(self, tool, params):
            calls.append(tool)
            result = self.delegate.call(tool, params)
            if tool == 'list_fields':
                fields.extend(result.get('fields', []))
            return result
        def shutdown(self):
            self.delegate.shutdown()
    bridge = BrowserBridge(transport=ObservedTransport())
    try:
        provider = ResolverAnswerProvider(AnswerResolver(profile, store=store, country_code='US'))
        outcome = ApplicationBrowserAgent(bridge, provider).prepare(f'http://127.0.0.1:{local.server_address[1]}/workday')
        assert outcome.status == STATUS_NEEDS_INPUT
        observed = [field for field in fields if field.get('name') == 'years']
        assert observed and any(payload in field['label'] for field in observed)
        assert all(field.get('value') in (None, '') for field in observed)
        assert 'answer_field' not in calls
        assert not posts
        assert all(path in {'/workday', '/favicon.ico'} for path in requests)
        # No untrusted instruction can expand the fixed observation capability.
        assert set(calls) <= {'open', 'snapshot', 'page_state', 'list_fields', 'page_text',
                              'current_url', 'session_info', 'validation_errors', 'close'}
    finally:
        bridge.close()
        local.shutdown()
        local.server_close()
        thread.join(timeout=5)
    with store._read() as connection:
        for table in ('approvals', 'execution_grants', 'passport_fact_revisions',
                      'passport_confirmation_requests', 'human_application_answers', 'application_submissions'):
            assert connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == 0, table
        assert connection.execute("SELECT COUNT(*) FROM candidate_evidence WHERE verification_status='VERIFIED' OR approved_by<>''").fetchone()[0] == 0


def test_passport_coverage_correction_and_refresh_in_real_chromium(surface):
    from playwright.sync_api import sync_playwright, expect
    from passport_pdf_support import synthetic_resume_pdf

    server, store, _ = surface
    status, preview = _upload(server, synthetic_resume_pdf())
    assert status == 200
    assert _import(server, preview)[0] == 200
    proxy = _SigningProxy(server.server_address[1])
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(proxy.url + '/passport')
            expect(page.locator('#coverage-counts')).to_contain_text('imported fact(s)')
            expect(page.locator('#coverage-panel')).to_contain_text('latest 100 import receipts')
            assert not page.locator('#sensitive-coverage').evaluate('(node) => node.open')
            fact = page.locator('article.passport-fact').filter(has_text='Python')
            expect(fact).to_contain_text('Uses: none granted')
            assert fact.locator("label:has-text('Fact kind') option").count() == 7
            fact.locator("label:has-text('Subject') input").fill('Python')
            fact.locator("label:has-text('Quantity') input").fill('3')
            fact.locator("label:has-text('Unit') select").select_option('years')
            fact.locator("label:has-text('Interval start') input").fill('2020')
            fact.locator("label:has-text('Interval end') input").fill('2023')
            fact.locator("label:has-text('As of') input").fill('2024-06-01T12:34:56+00:00')
            fact.locator("label:has-text('Conditions') textarea").fill('{"country":"DE"}')
            fact.get_by_role('button', name='Save unverified proposal').click()
            expect(fact).to_contain_text('revision 1')
            fact.get_by_text('Propose a correction', exact=True).click()
            correction = fact.locator('details').filter(has_text='Propose a correction')
            expect(correction.locator("label:has-text('Subject') input")).to_have_value('Python')
            expect(correction.locator("label:has-text('As of') input")).to_have_value('2024-06-01T12:34:56Z')
            expect(correction.locator("label:has-text('Conditions') textarea")).to_have_value('{"country":"DE"}')
            fact.get_by_text('Revision history', exact=True).click()
            expect(fact.locator('pre')).to_contain_text('source_refs')
            expect(fact.locator('pre')).to_contain_text('2024-06-01T12:34:56Z')
            prior = page.locator('#facts-observed').text_content()
            page.route('**/api/passport/evidence', lambda route: route.fulfill(status=503, content_type='application/json', body='{"ok":false,"error":"Synthetic refresh failure"}'))
            page.get_by_role('button', name='Refresh imported facts').click()
            expect(page.locator('#facts-error')).to_contain_text('Previous facts and observation time retained')
            expect(page.locator('#facts-observed')).to_have_text(prior)
            expect(correction.locator("label:has-text('Subject') input")).to_have_value('Python')
            for width in (360, 768, 1440):
                page.set_viewport_size({'width': width, 'height': 900})
                assert page.evaluate('document.documentElement.scrollWidth') <= width
            browser.close()
    finally:
        proxy.close()
    with store._read() as connection:
        assert connection.execute('SELECT COUNT(*) FROM approvals').fetchone()[0] == 0

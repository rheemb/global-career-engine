"""Force the delayed close-event ordering observed as a possible S2 failure path."""
import json
import os
import time
from pathlib import Path

from playwright.sync_api import expect
from test_s2_ui_browser import project, browser, page_for, seed, UIServer, ready


def test_late_close_event_cannot_invalidate_a_new_open_record(project, browser, tmp_path):
    runtime = tmp_path / 'runtime'
    seed(project, runtime, 50)
    trace = []
    label = os.environ.get('GCE014_S2_TRACE_LABEL', '')
    output = Path(__file__).resolve().parents[2] / 'docs/evidence/gce-014/diagnostics' / (label + '.json') if label else None

    def record(event, **fields):
        trace.append({'t_ns': time.time_ns(), 'event': event, **fields})

    with UIServer(project, runtime, 'reviewed') as server:
        context, page = page_for(browser, server.url)
        page.on('pageerror', lambda error: record('pageerror', text=str(error)))
        page.on('console', lambda message: record('console', type=message.type, text=message.text) if message.type == 'error' else None)
        page.on('request', lambda request: record('request', url=request.url) if '/api/' in request.url else None)
        page.on('response', lambda response: record('response', url=response.url, status=response.status) if '/api/' in response.url else None)
        page.on('requestfinished', lambda request: record('requestfinished', url=request.url) if '/api/' in request.url else None)
        page.on('requestfailed', lambda request: record('requestfailed', url=request.url, failure=request.failure) if '/api/' in request.url else None)
        page.goto(server.url + '/#jobs')
        ready(page, 50)
        first = page.locator('#rows tr[data-job="1"]').first
        identity = first.get_attribute('data-id')
        page.evaluate("""() => {
          window.gce014Trace = [];
          const snap = (event) => window.gce014Trace.push({t: performance.now(), event,
            focus: document.activeElement?.closest('tr')?.dataset.id || document.activeElement?.tagName,
            id: drawerRecordIdentity?.id || '', seq: drawerReadSequence,
            grid: gridReadSequence, open: document.querySelector('#drawer').open,
            busy: document.querySelector('#drawer').getAttribute('aria-busy'),
            retry: !!document.querySelector('#drawer-retry')});
          document.addEventListener('keydown', e => {if (e.key === 'Escape' || e.key === 'Enter') snap('keydown:'+e.key)}, true);
          document.addEventListener('focusin', () => snap('focusin'), true);
          document.querySelector('#drawer').addEventListener('close', () => snap('close'), true);
          window.gce014Snap = snap;
        }""")
        held = []
        def fail_source(route):
            record('route-hit', url=route.request.url)
            held.append(route)
        page.route('**/api/source-jobs/*', fail_source)
        try:
            first.press('Enter')
            expect(page.locator('#drawer')).to_have_attribute('aria-busy', 'true')
            assert held and held[0].request.url.endswith('/' + identity)
            record('target', id=identity, url=held[0].request.url)
            page.evaluate("window.gce014Snap('before-old-close-event'); document.querySelector('#drawer').dispatchEvent(new Event('close')); window.gce014Snap('after-old-close-event')")
            held[0].fulfill(status=503, json={'error': 'Synthetic drawer read failure'})
            record('route-fulfilled', status=503)
            expect(page.locator('#drawer-retry')).to_be_visible()
            expect(page.locator('#drawer')).to_have_attribute('aria-busy', 'false')
            assert page.locator('#drawer').evaluate('(d) => d.open')
        finally:
            trace.append({'event': 'browser-timeline', 'events': page.evaluate('window.gce014Trace || []')})
            trace.append({'event': 'final-dom', 'state': page.evaluate("({id:drawerRecordIdentity?.id||'',seq:drawerReadSequence,open:document.querySelector('#drawer').open,busy:document.querySelector('#drawer').getAttribute('aria-busy'),retry:!!document.querySelector('#drawer-retry'),overview:document.querySelector('#panel-overview').textContent})")})
            trace.append({'event': 'asset', 'source_sha256': __import__('hashlib').sha256((Path(__file__).resolve().parents[2] / 'UI/app-s8.js').read_bytes()).hexdigest(),
                          'served_sha256': __import__('hashlib').sha256((project / 'UI/app-s8.js').read_bytes()).hexdigest()})
            if output:
                with output.open('x', encoding='utf-8') as evidence:
                    json.dump(trace, evidence, indent=2)
            context.close()

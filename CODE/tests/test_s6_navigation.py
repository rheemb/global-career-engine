"""S6 presentations keep all rail destinations and legacy shell assets."""
import threading
from html.parser import HTMLParser
import pytest
from playwright.sync_api import sync_playwright,expect
from src.db.workflow_store import WorkflowStore
from src.workflow.approval_service import ApprovalService
from src.workflow import ui_server as ui


class RailLinks(HTMLParser):
    def __init__(self):super().__init__();self.in_rail=False;self.links=[]
    def handle_starttag(self,tag,attrs):
        attrs=dict(attrs)
        if tag=='nav' and attrs.get('id')=='rail':self.in_rail=True
        if self.in_rail and tag=='a' and 'data-nav' in attrs:self.links.append((attrs['data-nav'],attrs.get('aria-label'),attrs.get('href')))
    def handle_endtag(self,tag):
        if tag=='nav':self.in_rail=False


@pytest.mark.parametrize('variant',['current','reviewed'])
def test_s6_presentation_navigation_and_legacy_shell(variant,tmp_path,monkeypatch):
    monkeypatch.setenv('GCE_UI_VARIANT',variant)
    store=WorkflowStore(tmp_path/'state.sqlite');context=ui.build_ui_workflow_context(store=store,approval_service=ApprovalService(store))
    server=ui.make_server(context=context);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    url='http://127.0.0.1:'+str(server.server_address[1])
    expected=['home','discovery','jobs','applications','approvals','needs','resumes','vault','settings','sessions']
    names=['Home','Discovery','Jobs','Applications','Approvals','Needs input','Resumes','Answer Vault','Settings','Sessions']
    legacy=['home','discovery','jobs','applications','approvals','needs','resumes','settings']
    legacy_names=['Home','Discovery','Jobs','Applications','Approvals','Needs input','Resumes','Settings']
    try:
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True);page=browser.new_page(viewport={'width':1280,'height':900})
            page.route('**/*',lambda r:r.continue_() if r.request.url.startswith(url+'/') else r.abort())
            page.goto(url+'/#jobs');links=page.locator('#rail a[data-nav]')
            assert links.evaluate_all('els=>els.map(e=>e.dataset.nav)')==expected
            assert links.evaluate_all("els=>els.map(e=>e.getAttribute('aria-label'))")==names
            assert links.evaluate_all("els=>els.map(e=>e.getAttribute('href'))")==['#'+x for x in expected]
            assert page.locator('#rail a[data-nav] svg').count()==10
            links.first.press('End');expect(links.last).to_be_focused()
            page.keyboard.press('ArrowLeft');expect(page.locator('[data-nav=settings]')).to_be_focused()
            page.keyboard.press('ArrowRight');links.last.press('Enter')
            expect(page.locator('#view-sessions')).to_be_visible();expect(links.last).to_have_class('active')
            page.keyboard.press('Home');expect(links.first).to_be_focused()
            old=page.request.get(url+'/static/shell-s5.html');assert old.ok
            parser=RailLinks();parser.feed(old.text())
            assert [r[0] for r in parser.links]==legacy
            assert [r[1] for r in parser.links]==legacy_names
            assert [r[2] for r in parser.links]==['#'+x for x in legacy]
            browser.close()
    finally:server.shutdown();server.server_close();thread.join(5)

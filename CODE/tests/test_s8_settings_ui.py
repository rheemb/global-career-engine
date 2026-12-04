from playwright.sync_api import sync_playwright, expect
from test_s7_ui import discovery_server


def test_settings_conflicts_retain_unsaved_values_across_tabs(discovery_server):
    url, _ = discovery_server
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(viewport={'width': 1280, 'height': 900})
        first = context.new_page(); second = context.new_page()
        first.goto(url + '/#settings'); second.goto(url + '/#settings')
        expect(first.locator('#disc-threshold')).to_be_visible()
        expect(second.locator('#disc-threshold')).to_be_visible()
        first.locator('#disc-threshold').fill('41')
        second.locator('#disc-threshold').fill('42')
        second.locator('#disc-save').click()
        expect(second.locator('#s7-settings-status')).to_contain_text('configuration saved')
        first.locator('#disc-save').click()
        expect(first.locator('#s7-settings-status')).to_contain_text('changed')
        expect(first.locator('#disc-threshold')).to_have_value('41')
        assert first.request.get(url + '/api/discovery/settings').json()['discovery']['score_threshold'] == 42
        # Discovery and autopilot share the settings-file revision. Begin the
        # separate autopilot conflict scenario from a fresh common revision;
        # otherwise both submissions are already stale after discovery's save.
        first.reload(); second.reload()
        expect(first.locator('#autopilot-config-panel')).to_contain_text('Runs may be blocked or fail')
        expect(first.locator('#autopilot-config-panel')).not_to_contain_text('every run lands')
        expect(first.locator('#ap-max')).to_be_visible();expect(second.locator('#ap-max')).to_be_visible()
        first.locator('#ap-max').fill('6');second.locator('#ap-max').fill('7')
        with second.expect_response(lambda response: '/api/autopilot/settings' in response.url and response.request.method == 'POST') as saved:
            second.locator('#ap-save').click()
        assert saved.value.status == 200, saved.value.text()
        expect(second.locator('#ap-max')).to_have_value('7')
        first.locator('#ap-save').click()
        expect(first.locator('#ap-max')).to_have_value('6')
        expect(first.locator('body')).to_contain_text('settings changed')
        assert first.request.get(url + '/api/autopilot/settings').json()['autopilot']['max_nightly'] == 7
        browser.close()


def test_settings_diagnostics_are_read_only_and_reachable(discovery_server):
    url, _ = discovery_server
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(viewport={'width': 800, 'height': 900})
        methods = []
        page.on('request', lambda request: methods.append((request.method, request.url)))
        page.goto(url + '/#settings')
        expect(page.locator('#s8-diagnostics')).to_contain_text('Read-only diagnostics')
        expect(page.locator('#s8-diagnostics')).to_contain_text('Lease expiry does not prove')
        assert not any(method == 'POST' and '/recovery' in path for method, path in methods)
        page.locator('#s8-diagnostics-refresh').click()
        expect(page.locator('#s8-diagnostics')).to_contain_text('Queued commands')
        assert not any(method == 'POST' and '/recovery' in path for method, path in methods)
        for width in (390, 800, 1280):
            page.set_viewport_size({'width':width,'height':900})
            assert page.evaluate('document.documentElement.scrollWidth') <= width + 1
            refresh=page.locator('#s8-diagnostics-refresh')
            refresh.focus();expect(refresh).to_be_focused();page.keyboard.press('Enter')
            expect(page.locator('#s8-diagnostics')).to_contain_text('Queued commands')
        browser.close()

"""S2 real Chromium: isolated supported launcher, read-only interactions and evidence."""
import json,os,math
from pathlib import Path
import pytest
from playwright.sync_api import sync_playwright,expect
from s2_browser_support import public_project,seed,UIServer,counts,path_record

@pytest.fixture(scope='module')
def project(tmp_path_factory):
    return public_project(Path(__file__).resolve().parents[1],tmp_path_factory.mktemp('s2-project')/'project')

@pytest.fixture(scope='module')
def browser():
    with sync_playwright() as p:
        browser=p.chromium.launch(headless=True)
        yield browser
        browser.close()

@pytest.fixture
def evidence(tmp_path):
    directory=Path(os.environ.get('S2_EVIDENCE_DIR',str(tmp_path/'evidence')))
    directory.mkdir(parents=True,exist_ok=True)
    return directory

def page_for(browser,url,width=1280):
    context=browser.new_context(viewport={'width':width,'height':900},reduced_motion='reduce')
    def local_only(route):
        if route.request.url.startswith(url+'/'):route.continue_()
        else:route.abort()
    context.route('**/*',local_only)
    page=context.new_page()
    return context,page

def ready(page,n):
    expect(page.locator('#workflow-result-count')).to_contain_text(f'of {n} jobs',timeout=25000)
    expect(page.locator('#rows')).to_have_attribute('aria-busy','false')

def metrics(page):
    return page.evaluate('''() => ({viewport:innerWidth,document:document.documentElement.scrollWidth,railClient:document.querySelector('#rail')?.clientWidth,railScroll:document.querySelector('#rail')?.scrollWidth,bodyBackground:getComputedStyle(document.body).backgroundColor,primary:getComputedStyle(document.documentElement).getPropertyValue('--primary').trim()})''')

@pytest.mark.parametrize('variant',['current','reviewed'])
@pytest.mark.parametrize('n',[0,50,500])
def test_independent_datasets_and_source_inspection(project,browser,tmp_path,evidence,n,variant):
    area=tmp_path/'runtime';seed(project,area,n)
    with UIServer(project,area,variant) as server:
        context,page=page_for(browser,server.url)
        requests=[];page.on('request',lambda r:requests.append({'method':r.method,'url':r.url}))
        page.goto(server.url+'/#jobs');ready(page,n)
        assert page.locator('#rows tr[data-id]').count()==min(n,25)
        initial=counts(area);assert initial=={'jobs':n,'application_cases':0,'workflow_commands':0}
        if n:
            page.locator('[data-sort=role]').click();ready(page,n)
            page.locator('#global-search').fill(f'Engineer {n-1:04d}')
            expect(page.locator('#rows tr[data-id]')).to_have_count(1)
            page.locator('#global-search').fill('');ready(page,n)
            for i in range(math.ceil(n/25)-1):
                page.locator('#next').click()
                expect(page.locator('#workflow-page-label')).to_have_text(f'Page {i+2}')
            expect(page.locator('#rows')).to_contain_text(f'Engineer {n-1:04d}')
            page.screenshot(path=str(evidence/f'dataset-{n}-{variant}-last-page.png'),full_page=True)
            button=page.locator('#rows [data-inspect-row]').first
            job_id=button.get_attribute('data-inspect-row')
            button.click();expect(page.locator('#drawer')).to_be_visible()
            expect(page.locator('#panel-overview')).to_contain_text('No workflow has been created')
            detail=page.request.get(server.url+'/api/source-jobs/'+job_id).json()
            assert detail['workflow_id'] is None and detail['record_type']=='source_job'
            page.keyboard.press('Escape');expect(page.locator('#drawer')).not_to_be_visible()
            assert counts(area)==initial
        else:
            expect(page.locator('#rows')).to_contain_text('No jobs yet')
            page.screenshot(path=str(evidence/f'dataset-0-{variant}.png'),full_page=True)
        assert not [r for r in requests if r['method']!='GET']
        (evidence/f'dataset-{n}-{variant}.json').write_text(json.dumps({'rows':n,'variant':variant,'counts':counts(area),'requests':requests,'isolation':path_record(project,area)},indent=2))
        context.close()

def test_550_rows_are_reachable_beyond_first_200(project,browser,tmp_path,evidence):
    area=tmp_path/'runtime';seed(project,area,550)
    with UIServer(project,area,'reviewed') as server:
        context,page=page_for(browser,server.url)
        page.goto(server.url+'/#jobs');ready(page,550)
        api=[page.request.get(server.url+f'/api/workflows?page={p}&page_size=200&sort=role&dir=asc').json() for p in [1,2,3]]
        assert [len(p['rows']) for p in api]==[200,200,150]
        assert len({r['id'] for p in api for r in p['rows']})==550
        page.locator('[data-sort=role]').click();ready(page,550)
        page.locator('#global-search').fill('Engineer 0549')
        expect(page.locator('#rows tr[data-id]')).to_have_count(1)
        found=page.locator('#rows tr[data-id]').get_attribute('data-id')
        assert found not in {r['id'] for r in api[0]['rows']} and found in {r['id'] for r in api[2]['rows']}
        page.locator('#global-search').fill('');ready(page,550)
        for i in range(21):page.locator('#next').click()
        expect(page.locator('#workflow-result-count')).to_have_text('526-550 of 550 jobs')
        expect(page.locator('#rows')).to_contain_text('Engineer 0549')
        page.screenshot(path=str(evidence/'pagination-550-page22.png'),full_page=True)
        (evidence/'pagination-550.json').write_text(json.dumps({'total':550,'api_page_lengths':[len(p['rows']) for p in api],'ui_page':22,'found_beyond_200':found,'counts':counts(area)},indent=2))
        context.close()

@pytest.mark.parametrize('variant',['current','reviewed'])
@pytest.mark.parametrize('width',[390,800,1280])
def test_comparable_read_views_and_workflow_drawer(project,browser,tmp_path,evidence,width,variant):
    area=tmp_path/'runtime';seed(project,area,50,reference=True)
    with UIServer(project,area,variant) as server:
        context,page=page_for(browser,server.url,width)
        page.goto(server.url+'/#jobs');ready(page,50)
        records={}
        for view in ['jobs','home','applications','needs','resumes','settings']:
            if view!='jobs':page.goto(server.url+'/#'+view)
            expect(page.locator('#view-'+view)).to_be_visible()
            expect(page.locator('#view-'+view)).to_have_attribute('aria-busy','false',timeout=25000)
            records[view]=metrics(page)
            if variant=='reviewed':assert records[view]['document']<=width+1,records[view]
            page.screenshot(path=str(evidence/f'{variant}-{view}-{width}.png'),full_page=True)
        page.goto(server.url+'/#jobs');ready(page,50)
        row=page.locator('#rows tr[data-id="wf-s2-reference"]')
        expect(row).to_be_visible();row.press('Enter')
        expect(page.locator('#drawer')).to_have_attribute('aria-busy','false')
        expect(page.locator('#drawer-id')).to_contain_text('wf-s2-reference')
        page.screenshot(path=str(evidence/f'{variant}-drawer-{width}.png'),full_page=True)
        records['drawer']=metrics(page)
        if variant=='reviewed':assert records['drawer']['document']<=width+1
        (evidence/f'{variant}-views-{width}.json').write_text(json.dumps(records,indent=2))
        context.close()

def test_empty_error_loading_and_refresh_recovery(project,browser,tmp_path,evidence):
    area=tmp_path/'runtime';seed(project,area,50)
    with UIServer(project,area,'reviewed') as server:
        context,page=page_for(browser,server.url)
        loading=[]
        def unavailable(route):
            loading.append(page.locator('#jobs-read-state').inner_text())
            route.fulfill(status=503,content_type='application/json',body=json.dumps({'error':'Synthetic read failure'}))
        page.route('**/api/workflows?*',unavailable)
        page.goto(server.url+'/#jobs')
        expect(page.locator('#jobs-retry')).to_be_visible()
        assert any('Loading' in text for text in loading)
        page.screenshot(path=str(evidence/'reviewed-jobs-error.png'),full_page=True)
        page.unroute('**/api/workflows?*',unavailable)
        page.locator('#jobs-retry').click();ready(page,50)
        page.locator('#global-search').fill('No such synthetic job')
        expect(page.locator('#rows')).to_contain_text('No jobs match')
        page.screenshot(path=str(evidence/'reviewed-empty-filter.png'),full_page=True)
        page.locator('#empty-reset').click();ready(page,50)
        page.route('**/api/workflows?*',unavailable)
        page.locator('#refresh').click()
        expect(page.locator('#jobs-read-state')).to_contain_text('stale')
        expect(page.locator('#rows tr[data-id]')).to_have_count(25)
        page.unroute('**/api/workflows?*',unavailable)
        page.locator('#jobs-retry').click();ready(page,50)
        def home_failure(route):route.fulfill(status=503,content_type='application/json',body='{"error":"Synthetic home failure"}')
        page.route('**/api/home',home_failure)
        page.locator('#rail [data-nav=home]').click()
        expect(page.locator('[data-read-state=home] [data-read-retry]')).to_be_visible()
        page.unroute('**/api/home',home_failure)
        page.locator('[data-read-state=home] [data-read-retry]').click()
        expect(page.locator('[data-read-state=home]')).to_be_hidden()
        (evidence/'read-recovery.json').write_text(json.dumps({'loading_observed':loading,'initial_failure_recovered':True,'empty_filter_recovered':True,'stale_failure_recovered':True,'home_failure_recovered':True,'counts':counts(area)},indent=2))
        context.close()

def test_keyboard_tabs_wrap_escape_and_focus_after_refresh(project,browser,tmp_path,evidence):
    area=tmp_path/'runtime';seed(project,area,50)
    with UIServer(project,area,'reviewed') as server:
        context,page=page_for(browser,server.url,390)
        page.goto(server.url+'/#jobs');ready(page,50)
        home=page.locator('#rail [data-nav=home]');home.press('End')
        sessions=page.locator('#rail [data-nav=sessions]')
        expect(sessions).to_be_focused()
        page.keyboard.press('ArrowLeft');expect(page.locator('#rail [data-nav=settings]')).to_be_focused()
        page.keyboard.press('ArrowRight');expect(sessions).to_be_focused()
        sessions.press('Enter');expect(page.locator('#view-sessions')).to_be_visible()
        expect(sessions).to_have_class('active')
        page.keyboard.press('Home');expect(home).to_be_focused()
        home.press('ArrowRight');expect(page.locator('#rail [data-nav=discovery]')).to_be_focused()
        page.locator('#rail [data-nav=jobs]').press('Enter');ready(page,50)
        row=page.locator('#rows tr[data-id]').first;identity=row.get_attribute('data-id');original=row.element_handle()
        row.press('Enter');expect(page.locator('#drawer')).to_have_attribute('aria-busy','false')
        expect(page.locator('#close-drawer')).to_be_focused()
        page.keyboard.press('Shift+Tab');expect(page.locator('#source-start')).to_be_focused()
        page.keyboard.press('Tab');expect(page.locator('#close-drawer')).to_be_focused()
        page.locator('#tab-overview').press('ArrowRight');expect(page.locator('#tab-requirements')).to_have_attribute('aria-selected','true')
        page.locator('#tab-requirements').press('End');expect(page.locator('#tab-activity')).to_be_focused()
        page.keyboard.press('Home');expect(page.locator('#tab-overview')).to_be_focused()
        for _ in range(16):
            page.keyboard.press('Tab')
            assert page.evaluate("document.querySelector('#drawer').contains(document.activeElement)")
        page.locator('#drawer-refresh').click();expect(page.locator('#drawer')).to_have_attribute('aria-busy','false')
        assert not original.evaluate('(element)=>element.isConnected')
        page.keyboard.press('Escape');expect(page.locator(f'#rows tr[data-id="{identity}"]')).to_be_focused()
        # A concurrent read result can remove the original row. The fallback remains reachable.
        page.locator(f'#rows tr[data-id="{identity}"]').press('Enter');expect(page.locator('#drawer')).to_have_attribute('aria-busy','false')
        def without_original(route):
            data=route.fetch().json();data['rows']=[r for r in data['rows'] if r['id']!=identity];data['workflows']=data['rows'];data['total']-=1
            route.fulfill(json=data)
        page.route('**/api/workflows?*',without_original)
        page.locator('#drawer-refresh').click()
        expect(page.locator('#rows tr[data-id="'+identity+'"]')).to_have_count(0)
        expect(page.locator('#drawer')).to_have_attribute('aria-busy','false')
        page.keyboard.press('Escape');expect(page.locator('#refresh')).to_be_focused()
        page.unroute('**/api/workflows?*',without_original)
        assert counts(area)['application_cases']==0 and counts(area)['workflow_commands']==0
        (evidence/'keyboard.json').write_text(json.dumps({'rail_arrows_home_end':True,'tab_arrows':True,'tab_wrap':True,'escape':True,'stable_identity_focus_return':True,'missing_record_focus_fallback':True,'counts':counts(area)},indent=2))
        context.close()

def test_tooltip_pointer_keyboard_and_resize(project,browser,tmp_path,evidence):
    area=tmp_path/'runtime';seed(project,area,0)
    with UIServer(project,area,'reviewed') as server:
        context,page=page_for(browser,server.url,1280)
        page.goto(server.url+'/#jobs');ready(page,0)
        settings=page.locator('#rail [data-nav=settings]');settings.hover()
        pointer=page.evaluate("getComputedStyle(document.querySelector('#rail [data-nav=settings]'),'::after').content")
        assert 'Settings' in pointer and metrics(page)['document']<=1281
        settings.press('End');expect(page.locator('#rail [data-nav=sessions]')).to_be_focused()
        page.keyboard.press('ArrowLeft');expect(settings).to_be_focused();page.mouse.move(0,0)
        keyboard=page.evaluate("getComputedStyle(document.querySelector('#rail [data-nav=settings]'),'::after').content")
        assert 'Settings' in keyboard
        page.screenshot(path=str(evidence/'reviewed-tooltip-desktop.png'),full_page=True)
        page.set_viewport_size({'width':390,'height':900});settings.press('End')
        expect(page.locator('#rail [data-nav=sessions]')).to_be_focused()
        narrow=metrics(page)
        assert narrow['document']<=391 and narrow['railScroll']>narrow['railClient']
        assert page.evaluate("getComputedStyle(document.querySelector('#rail [data-nav=settings]'),'::after').content")=='none'
        page.screenshot(path=str(evidence/'reviewed-tooltip-resize-390.png'),full_page=True)
        per_label={}
        for width in [1280,800,390]:
            page.set_viewport_size({'width':width,'height':900})
            links=page.locator('#rail a')
            links.first.press('Home')
            checks=[]
            for i in range(links.count()):
                link=links.nth(i);label=link.get_attribute('data-tip')
                if i:page.keyboard.press('ArrowRight')
                expect(link).to_be_focused();link.hover()
                content=link.evaluate("e=>getComputedStyle(e,'::after').content")
                assert (label in content) if width>700 else content=='none'
                assert metrics(page)['document']<=width+1
                checks.append({'label':label,'focused':True,'tooltip':content})
            per_label[str(width)]=checks
        (evidence/'tooltip.json').write_text(json.dumps({'pointer':pointer,'keyboard':keyboard,'after_resize':narrow,'navigation_scroll_is_local':True,'every_label_at_each_width':per_label},indent=2))
        context.close()


def test_late_grid_and_proof_responses_keep_current_identity(project,browser,tmp_path,evidence):
    area=tmp_path/'runtime';seed(project,area,50,reference=True)
    with UIServer(project,area,'reviewed') as server:
        context,page=page_for(browser,server.url)
        old_grid=[]
        def hold_old_grid(route):
            if 'sort=updated_at' in route.request.url and not old_grid:old_grid.append(route)
            else:route.continue_()
        page.route('**/api/workflows?*',hold_old_grid)
        page.goto(server.url+'/#jobs')
        page.locator('#view-jobs [data-sort=role]').click();ready(page,50)
        assert len(old_grid)==1
        with page.expect_request_finished(lambda request:request.url==old_grid[0].request.url):
            old_grid[0].fulfill(json={'ok':True,'rows':[],'workflows':[],'total':0,'page':1,'page_size':200})
        expect(page.locator('#workflow-result-count')).to_contain_text('of 50 jobs')
        page.unroute('**/api/workflows?*',hold_old_grid)
        old_proof=[]
        page.route('**/api/workflows/wf-s2-reference/proof',lambda route:old_proof.append(route))
        page.locator('#rows tr[data-id="wf-s2-reference"] [data-proof]').first.click()
        expect(page.locator('#tab-proof')).to_have_attribute('aria-selected','true')
        expect(page.locator('#drawer')).to_have_attribute('aria-busy','false')
        expect(page.locator('#panel-proof')).to_contain_text('Loading proof')
        assert len(old_proof)==1
        page.keyboard.press('Escape')
        source=page.locator('#rows tr[data-job="1"]').first;identity=source.get_attribute('data-id')
        source.locator('[data-inspect-row]').click();expect(page.locator('#drawer')).to_have_attribute('aria-busy','false')
        page.locator('#tab-proof').click();expect(page.locator('#panel-proof')).to_contain_text(identity)
        with page.expect_request_finished(lambda request:request.url.endswith('/wf-s2-reference/proof')):
            old_proof[0].fulfill(json={'ok':True,'source':{'text':'S2_OLD_WORKFLOW_PROOF_CANARY'},'base_resume':None,'extracted':None,'alignment':None})
        expect(page.locator('#panel-proof')).to_contain_text(identity)
        expect(page.locator('#panel-proof')).not_to_contain_text('S2_OLD_WORKFLOW_PROOF_CANARY')
        assert counts(area)=={'jobs':50,'application_cases':1,'workflow_commands':0}
        (evidence/'reversed-read-responses.json').write_text(json.dumps({'late_grid_ignored':True,'late_proof_ignored':True,'source_identity_preserved':True,'counts':counts(area)},indent=2))
        context.close()


def test_pending_drawer_refresh_cannot_reopen_or_replace_later_record(project,browser,tmp_path,evidence):
    area=tmp_path/'runtime';seed(project,area,50)
    with UIServer(project,area,'reviewed') as server:
        context,page=page_for(browser,server.url)
        page.goto(server.url+'/#jobs');ready(page,50);page.wait_for_load_state('networkidle')
        row=page.locator('#rows tr[data-job="1"]').first;first=row.get_attribute('data-id');row.press('Enter')
        expect(page.locator('#drawer')).to_have_attribute('aria-busy','false')
        for open_later in [False,True]:
            held=[]
            def hold(route):held.append(route)
            page.route('**/api/workflows?*',hold)
            page.locator('#drawer-refresh').click();expect(page.locator('#jobs-read-state')).to_contain_text('Loading')
            assert len(held)==1
            page.keyboard.press('Escape');expect(page.locator('#drawer')).not_to_be_visible()
            later=None
            if open_later:
                other=page.locator('#rows tr[data-job="1"]').nth(1);later=other.get_attribute('data-id');other.press('Enter');expect(page.locator('#drawer')).to_have_attribute('aria-busy','false')
            response=held[0].fetch();held[0].fulfill(response=response);page.unroute('**/api/workflows?*',hold);expect(page.locator('#rows')).to_have_attribute('aria-busy','false');page.wait_for_load_state('networkidle')
            if open_later:expect(page.locator('#drawer-id')).to_contain_text(later)
            else:
                expect(page.locator('#drawer')).not_to_be_visible()
                expect(page.locator('#rows tr[data-id="'+first+'"]')).to_be_focused()
                page.locator('#rows tr[data-id="'+first+'"]').press('Enter');expect(page.locator('#drawer')).to_have_attribute('aria-busy','false')
        page.keyboard.press('Escape')
        def fail_source(route):route.fulfill(status=503,json={'error':'Synthetic drawer read failure'})
        page.route('**/api/source-jobs/*',fail_source)
        page.locator('#rows tr[data-id="'+first+'"]').press('Enter')
        expect(page.locator('#drawer-retry')).to_be_visible()
        page.unroute('**/api/source-jobs/*',fail_source)
        page.locator('#drawer-refresh').click();expect(page.locator('#drawer-message')).to_contain_text('Source job only')
        page.keyboard.press('Escape')
        page.locator('#rail [data-nav=home]').click();expect(page.locator('#view-home')).to_be_visible()
        page.locator('#rail [data-nav=jobs]').click();ready(page,50)
        page.locator('#rows tr[data-id="'+first+'"]').press('Enter');expect(page.locator('#drawer')).to_have_attribute('aria-busy','false')
        page.go_back();expect(page.locator('#view-home')).to_be_visible()
        page.keyboard.press('Escape');expect(page.locator('#view-home')).to_have_attribute('aria-busy','false')
        expect(page.locator('#home-body [data-open="'+first+'"]')).to_be_focused()
        page.keyboard.press('Enter');expect(page.locator('#drawer-message')).to_contain_text('Source job only')
        page.keyboard.press('Escape')
        assert counts(area)=={'jobs':50,'application_cases':0,'workflow_commands':0}
        (evidence/'drawer-refresh-cancellation.json').write_text(json.dumps({'escape_does_not_reopen':True,'later_record_not_replaced':True,'header_refresh_recovers_failed_detail':True,'focus_survives_late_list_replacement':True,'back_navigation_stable_record_focus':True,'home_source_card_opens_source_inspector':True,'counts':counts(area)},indent=2))
        context.close()


def test_workflow_proof_summary_is_last_tabbable_control(project,browser,tmp_path,evidence):
    area=tmp_path/'runtime';seed(project,area,50,reference=True)
    with UIServer(project,area,'reviewed') as server:
        context,page=page_for(browser,server.url,390)
        page.goto(server.url+'/#jobs');ready(page,50)
        page.locator('#rows tr[data-id="wf-s2-reference"] [data-proof]').first.click()
        expect(page.locator('#panel-proof .proof summary')).to_be_visible()
        page.locator('#close-drawer').press('Shift+Tab');expect(page.locator('#panel-proof .proof summary')).to_be_focused()
        page.keyboard.press('Tab');expect(page.locator('#close-drawer')).to_be_focused()
        page.keyboard.press('Escape');expect(page.locator('#drawer')).not_to_be_visible()
        (evidence/'workflow-proof-focus.json').write_text(json.dumps({'disabled_footer_excluded':True,'inactive_tabs_excluded':True,'native_summary_included':True,'bidirectional_wrap':True},indent=2))
        context.close()


def test_loading_tabs_and_secondary_application_error_recovery(project,browser,tmp_path,evidence):
    area=tmp_path/'runtime';seed(project,area,50,reference=True)
    with UIServer(project,area,'reviewed') as server:
        context,page=page_for(browser,server.url)
        held=[]
        page.route('**/api/workflows/wf-s2-reference',lambda route:held.append(route))
        def fail_application(route):route.fulfill(status=503,json={'error':'Synthetic application read failure'})
        page.route('**/api/workflows/wf-s2-reference/application',fail_application)
        page.goto(server.url+'/#jobs');ready(page,50)
        page.locator('#rows tr[data-id="wf-s2-reference"]').press('Enter')
        expect(page.locator('#drawer')).to_have_attribute('aria-busy','true')
        page.locator('#tab-resume').click();expect(page.locator('#tab-resume')).to_have_attribute('aria-selected','true')
        expect(page.locator('#panel-resume')).to_contain_text('Loading record')
        assert len(held)==1
        response=held[0].fetch();held[0].fulfill(response=response)
        expect(page.locator('#drawer')).to_have_attribute('aria-busy','false')
        expect(page.locator('#panel-resume')).to_contain_text('Diff / changes')
        expect(page.locator('#panel-resume')).to_contain_text('Alignment')
        page.locator('#tab-application').click();expect(page.locator('#panel-application')).to_contain_text('Application details unavailable')
        page.unroute('**/api/workflows/wf-s2-reference',handler=None)
        page.unroute('**/api/workflows/wf-s2-reference/application',fail_application)
        page.locator('#drawer-application-retry').click();expect(page.locator('#drawer')).to_have_attribute('aria-busy','false')
        expect(page.locator('#drawer-id')).to_contain_text('wf-s2-reference')
        expect(page.locator('#panel-application .read-state.error')).to_have_count(0)
        assert counts(area)=={'jobs':50,'application_cases':1,'workflow_commands':0}
        (evidence/'drawer-loading-secondary-recovery.json').write_text(json.dumps({'loading_explicit':True,'tabs_interactive_while_loading':True,'real_content_after_busy_false':True,'secondary_failure_not_mislabelled_not_started':True,'retry_recovers_same_record':True,'counts':counts(area)},indent=2))
        context.close()

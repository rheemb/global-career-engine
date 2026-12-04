"""Normal S4 clicks/typing/reload/restart; no live services."""
import json,os,subprocess,sys,sqlite3
from pathlib import Path
import pytest
from playwright.sync_api import sync_playwright,expect
from s2_browser_support import public_project,environment,UIServer,path_record

@pytest.mark.parametrize('variant',['current','reviewed'])
def test_drafts_groups_snapshots_drawer_and_vault(tmp_path,variant):
 project=public_project(Path(__file__).resolve().parents[1],tmp_path/'project')
 area=tmp_path/'runtime';env=environment(project,area,variant)
 script=Path(__file__).with_name('s4_browser_support.py')
 def run(mode):
  p=subprocess.run([sys.executable,str(script),mode],cwd=project,env=env,capture_output=True,text=True)
  assert p.returncode==0,p.stdout+p.stderr
  return p.stdout.strip()
 ids=json.loads(run('seed'));evidence=Path(os.environ.get('S2_EVIDENCE_DIR',str(tmp_path/'evidence')));evidence.mkdir(parents=True,exist_ok=True)
 with UIServer(project,area,variant) as server,sync_playwright() as pw:
  browser=pw.chromium.launch(headless=True);ctx=browser.new_context(viewport={'width':1280,'height':900})
  ctx.route('**/*',lambda r:r.continue_() if r.request.url.startswith(server.url+'/') else r.abort())
  page=ctx.new_page();errors=[];requests=[];page.on('pageerror',lambda e:errors.append(str(e)));page.on('request',lambda r:requests.append(r.method+' '+r.url.split(server.url)[-1]))
  page.goto(server.url+'/#needs')
  group=page.locator('[data-question-group="wf-s4-A"]');expect(group.locator('[data-answer-batch]')).to_be_enabled(timeout=20000)
  expect(page.locator('.company-question-group')).to_have_count(1)
  expect(page.locator('[data-question-group]')).to_have_count(2)
  text=group.locator('[data-question-card="'+ids['A-text']+'"] textarea');text.fill('PRIVATE_BROWSER_CANARY')
  radio=group.locator('[data-question-card="'+ids['A-radio']+'"]');radio.get_by_label('Remote',exact=True).check()
  group.locator('[data-question-card="'+ids['A-select']+'"] select[data-value]').select_option('NL')
  group.locator('[data-question-card="'+ids['A-multi']+'"] input[value="Python"]').check()
  group.locator('[data-question-card="'+ids['A-multi']+'"] input[value="SQL"]').check()
  group.locator('[data-question-card="'+ids['A-check']+'"] input[data-boolean]').check()
  expect(group.locator('[data-question-card="'+ids['A-text']+'"] [data-draft-status]')).to_contain_text('Private draft saved')
  page.locator('#rail a[data-nav="jobs"]').click();page.locator('#rail a[data-nav="needs"]').click()
  expect(text).to_have_value('PRIVATE_BROWSER_CANARY')
  page.reload();expect(text).to_have_value('PRIVATE_BROWSER_CANARY')
  expect(radio.get_by_label('Remote',exact=True)).to_be_checked()
  expect(group.locator('[data-boolean]')).to_be_checked()
  page.set_viewport_size({'width':390,'height':900});assert page.evaluate('document.documentElement.scrollWidth')<=391
  page.screenshot(path=str(evidence/('s4-drafts-narrow-'+variant+'.png')),full_page=True);page.set_viewport_size({'width':1280,'height':900})
  assert page.evaluate('localStorage.length')>=0
  assert 'PRIVATE_BROWSER_CANARY' not in page.evaluate('JSON.stringify(localStorage)')
  other=ctx.new_page();other.goto(server.url+'/#needs')
  othertext=other.locator('[data-question-card="'+ids['A-text']+'"] textarea');expect(othertext).to_have_value('PRIVATE_BROWSER_CANARY')
  text.fill('first-tab edit');expect(text.locator('..').locator('..').locator('[data-draft-status]')).to_contain_text('Private draft saved')
  othertext.fill('retained second-tab edit');expect(other.locator('[data-question-card="'+ids['A-text']+'"] [data-draft-status]')).to_contain_text('conflict copy')
  other.reload();expect(othertext).to_have_value('first-tab edit');expect(other.locator('[data-question-card="'+ids['A-text']+'"] [data-draft-recovery]')).to_contain_text('concurrent draft edit')
  other.close()
  late=run('late');group.locator('[data-answer-batch]').click()
  try:expect(group.locator('[data-group-status]')).to_contain_text('1 required question(s) remain')
  except AssertionError as exc:raise AssertionError('Save diagnostic: '+page.locator('#toast').inner_text()+'; '+str(errors)+'; '+str(page.evaluate('({pending:s4Pending.size,snapshots:[...document.querySelectorAll("[data-question-group]")].map(g=>!!s4Groups.get(g))})'))+'; '+str(requests[-12:])) from exc
  expect(page.locator('[data-question-group="wf-s4-B"] textarea')).to_have_value('')
  page.screenshot(path=str(evidence/('s4-group-save-'+variant+'.png')),full_page=True)
  page.goto(server.url+'/#jobs');page.locator('#rows tr[data-id="wf-s4-B"]').press('Enter')
  expect(page.locator('#drawer')).to_have_attribute('aria-busy','false');page.locator('[data-tab="application"]').click()
  drawer=page.locator('#panel-application [data-question-group="wf-s4-B"]')
  expect(drawer.locator('[data-answer-batch]')).to_be_enabled()
  drawer.locator('textarea[data-value]').fill('Drawer answer');drawer.locator('[data-answer-batch]').click()
  expect(drawer.locator('[data-group-status]')).to_contain_text('1 answer(s) saved')
  page.screenshot(path=str(evidence/('s4-drawer-save-'+variant+'.png')),full_page=True)
  page.keyboard.press('Escape');page.goto(server.url+'/#vault')
  vault=page.locator('[data-vault-row]').filter(has=page.locator('strong',has_text='how_heard'))
  expect(vault).to_be_visible();vault.locator('[data-vault-value]').fill('Board B');vault.locator('[data-vault-approve]').check();vault.locator('[data-vault-save]').click()
  expect(vault.locator('[data-vault-status]')).to_contain_text('Saved.')
  page.reload();expect(vault.locator('[data-vault-value]')).to_have_value('Board B')
  page.screenshot(path=str(evidence/('s4-vault-'+variant+'.png')),full_page=True)
  assert not errors,errors
  with sqlite3.connect(area/'state.sqlite') as c:
   assert c.execute('SELECT COUNT(*) FROM human_application_answers').fetchone()[0]==6
   assert c.execute('SELECT status FROM application_questions WHERE question_id=?',(late,)).fetchone()[0]=='needs_input'
   assert c.execute('SELECT COUNT(*) FROM workflow_commands').fetchone()[0]==1
  browser.close()
 # A fresh server process must see retained drafts/answers and the Vault edit.
 with UIServer(project,area,variant) as server,sync_playwright() as pw:
  browser=pw.chromium.launch(headless=True);page=browser.new_page()
  page.goto(server.url+'/#needs');expect(page.locator('[data-question-group="wf-s4-A"] .saved-answers')).to_contain_text('first-tab edit')
  page.goto(server.url+'/#vault');expect(page.locator('[data-vault-value]')).to_have_value('Board B');browser.close()
 (evidence/('s4-paths-'+variant+'.json')).write_text(json.dumps(path_record(project,area),indent=2))


def test_partial_save_and_lost_response_retry(tmp_path):
 project=public_project(Path(__file__).resolve().parents[1],tmp_path/'project');area=tmp_path/'runtime'
 result=subprocess.run([sys.executable,str(Path(__file__).with_name('s4_browser_support.py')),'seed'],cwd=project,env=environment(project,area,'reviewed'),capture_output=True,text=True)
 assert result.returncode==0,result.stderr
 ids=json.loads(result.stdout)
 with UIServer(project,area,'reviewed') as server,sync_playwright() as pw:
  browser=pw.chromium.launch(headless=True);page=browser.new_page();page.goto(server.url+'/#needs')
  group=page.locator('[data-question-group="wf-s4-A"]');expect(group.locator('[data-answer-batch]')).to_be_enabled()
  text=group.locator('[data-question-card="'+ids['A-text']+'"] textarea');text.fill('   ')
  group.get_by_label('Remote',exact=True).check();group.locator('select[data-value]').select_option('NL');group.get_by_label('Python',exact=True).check();group.locator('[data-boolean]').check()
  group.locator('[data-answer-batch]').click();expect(group.locator('[data-group-status]')).to_contain_text('4 answer(s) saved; 1 required')
  expect(text).to_have_value('   ');expect(group.locator('[data-question-card="'+ids['A-text']+'"] [data-draft-status]')).to_contain_text('Not saved')
  text.fill('fixed after partial failure')
  intercepted=[]
  def lose_response(route):
   intercepted.append(route.request.post_data);response=route.fetch();assert response.status==200;route.abort();page.unroute('**/api/needs-input/answer-batch',lose_response)
  page.route('**/api/needs-input/answer-batch',lose_response)
  group.locator('[data-answer-batch]').click();expect(page.locator('#toast')).to_contain_text('Save needs review')
  expect(text).to_have_value('fixed after partial failure')
  group.locator('[data-answer-batch]').click();expect(group.locator('[data-group-status]')).to_contain_text('1 answer(s) saved; 0 required')
  assert len(intercepted)==1
  with sqlite3.connect(area/'state.sqlite') as c:
   assert c.execute('SELECT COUNT(*) FROM human_application_answers').fetchone()[0]==5
   assert c.execute('SELECT COUNT(*) FROM workflow_commands').fetchone()[0]==1
  for path in area.glob('*.log'):assert 'fixed after partial failure' not in path.read_text(encoding='utf8')
  browser.close()

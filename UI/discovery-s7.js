/* S7 authoritative Discovery extension. S6 application/drawer assets stay intact. */
'use strict';
let s7Sequence=0,s7FeedSequence=0,s7XraySequence=0,s7Profiles=[],s7Saved=null,s7DraftRevision='',s7Dirty=false,s7DraftError='',s7DraftPending=Promise.resolve(),s7DraftTimer=null,s7Summary=null,s7AttemptPage=1,s7ImportScope=null,s7RequestId='',s7Loading=false;
const s7BaseProfileForm=renderDiscoveryProfileForm,s7BaseApi=api,s7BaseSetView=setView;
api=async function(path,options){
  if(path==='/api/discovery/jobs/import' && options?.body && s7ImportScope){
    const body=JSON.parse(options.body);
    options={...options,body:JSON.stringify({...body,...s7ImportScope,import_request_id:body.operation_key||body.import_request_id||crypto.randomUUID()})};
  }
  try{return await s7BaseApi(path,options);}
  catch(error){if(path==='/api/discovery/jobs/import'&&s7Saved)await loadDiscoveryImports().catch(()=>{});throw error;}
};
setView=function(name){
  if(String(name).startsWith('workflow:')){
    const [id,tab]=String(name).slice(9).split('/').map(decodeURIComponent);
    s7BaseSetView('jobs');openDrawer(id,['overview','resume','application','proof','pipeline'].includes(tab)?tab:'overview').catch(e=>toast(e.message));return;
  }
  return s7BaseSetView(name);
};
function s7Scope(){return new URLSearchParams({scope:'profile',profile_id:s7Saved?.profile_id||''});}
function s7Status(message,state='ready'){
  const el=$('#s7-status');if(el){el.textContent=message;el.dataset.state=state;}
}
function s7Criteria(){return {name:$('#s7-search-name')?.value.trim()||s7Saved?.name||'',role_query:$('#disc-role').value.trim(),country_code:$('#disc-country').value,location_text:$('#disc-location').value.trim(),posted_within_hours:Number($('#disc-posted').value),sites:[...discSites],xray_sites:[...discXsites]};}
function s7Same(a,b){return JSON.stringify(a)===JSON.stringify(b);}
function s7SavedCriteria(){const p=s7Saved||{};return {name:p.name||'',role_query:p.role_query||'',country_code:p.country_code||'',location_text:p.location_text||'',posted_within_hours:Number(p.posted_within_hours||24),sites:[...(p.sites||[])],xray_sites:[...(p.xray_sites||[])]};}
function s7StageDraft(){
  if(!s7Saved)return;
  s7Dirty=!s7Same(s7Criteria(),s7SavedCriteria());s7RequestId='';
  s7Status(s7Dirty?'Staged criteria/boards — Save search before running.':'Saved criteria. Provider preferences save immediately.',s7Dirty?'staged':'ready');
  clearTimeout(s7DraftTimer);s7DraftTimer=setTimeout(()=>s7FlushDraft().catch(()=>{}),250);
  scheduleDiscoveryXrayPreview();
}
async function s7FlushDraft(){
  clearTimeout(s7DraftTimer);if(!s7Saved)return;
  const id=s7Saved.profile_id,content=s7Dirty?s7Criteria():{};
  s7DraftPending=s7DraftPending.catch(()=>{}).then(async()=>{
    try{const result=await api('/api/discovery/draft',{method:'POST',body:JSON.stringify({profile_id:id,content,revision:s7DraftRevision})});if(s7Saved?.profile_id===id){s7DraftRevision=result.revision;s7DraftError='';}}
    catch(error){if(s7Saved?.profile_id===id){s7DraftError=error.message;s7Status('Draft save failed: '+error.message+' — local edits remain here. Copy them before Refresh loads the server draft.','failed');}throw error;}
  });
  return s7DraftPending;
}
function s7Mount(){
  const country = $('#disc-country');
  if (!country.options.length) country.innerHTML = discoveryCountryOptions('US');
  if($('#s7-searches'))return;
  $('#view-discovery .disc-cols').insertAdjacentHTML('beforebegin','<div id="s7-searches" class="s7-searches"><label>Saved search<select id="s7-search-select"></select></label><label>Search name<input id="s7-search-name" maxlength="120"></label><button id="s7-new-search">Save as new search</button></div><p id="s7-status" class="s7-status" role="status"></p>');
  $('#disc-search-now').onclick=()=>runDiscoveryNow();$('#disc-save-profile').onclick=()=>saveDiscoveryProfile();
  $('#disc-refresh').onclick=async()=>{try{if(!s7DraftError)await s7FlushDraft();await loadDiscovery();}catch(error){s7Status(error.message,'failed');}};
  $('#disc-dupe-note').insertAdjacentHTML('beforebegin','<button class="view" data-disc-view="imported" aria-pressed="false">Imported (<span id="disc-count-imported">0</span>)</button>');
  for(const button of $$('[data-disc-view]'))button.onclick=()=>{discTab=button.dataset.discView;discPage=1;for(const other of $$('[data-disc-view]')){other.classList.toggle('active',other===button);other.setAttribute('aria-pressed',String(other===button));}loadDiscoveryFeed();};
  $('#discovery-feed').insertAdjacentHTML('afterend','<div class="s7-pager"><button id="s7-prev">Previous</button><span id="s7-range"></span><button id="s7-next">Next</button></div><section id="s7-attempts" class="panel" hidden></section>');
  $('#disc-imports-panel h2').innerHTML='Discovery imports (<span id="s7-import-count">0</span>)';
  $('#disc-imports').insertAdjacentHTML('afterend','<button id="s7-view-attempts">View all import attempts</button>');
  $('#disc-xray-panel').insertAdjacentHTML('beforeend','<p id="s7-xray-hours" class="muted small"></p><a id="s7-google-link" target="_blank" rel="noopener noreferrer">Open Google search ↗</a><div class="s7-pager"><button id="s7-copy-query">Copy query</button><button id="s7-copy-url">Copy URL</button></div>');
  $('#s7-search-select').onchange=async e=>{s7Loading=true;$('#disc-search-now').disabled=true;try{await s7FlushDraft();await s7Select(e.target.value);}catch(error){s7Loading=false;$('#disc-search-now').disabled=false;toast(error.message);}};
  $('#s7-new-search').onclick=async()=>{try{await s7FlushDraft();const body={...s7Criteria(),profile_id:'search-'+crypto.randomUUID(),enabled:true};if(!body.name)throw Error('Enter a search name.');const result=await api('/api/discovery/profiles',{method:'POST',body:JSON.stringify(body)});await s7Select(result.profile.profile_id);}catch(error){s7Status(error.message,'failed');}};
  $('#s7-prev').onclick=()=>{discPage=Math.max(1,discPage-1);loadDiscoveryFeed();};$('#s7-next').onclick=()=>{discPage++;loadDiscoveryFeed();};
  $('#s7-view-attempts').onclick=()=>{const el=$('#s7-attempts');el.hidden=!el.hidden;s7AttemptPage=1;s7RenderAttempts();};
  for(const [id,key] of [['s7-copy-query','query'],['s7-copy-url','url']])$('#'+id).onclick=async()=>{try{await navigator.clipboard.writeText($('#s7-google-link').dataset[key]||'');toast('Copied '+key);}catch(error){toast('Clipboard unavailable; select the preview text or link.');}};
  $('#view-discovery').addEventListener('input',e=>{if(e.target.matches('#disc-role,#disc-location,#disc-posted,#disc-country,#s7-search-name'))s7StageDraft();});
  $('#view-discovery').addEventListener('change',e=>{if(e.target.matches('.dv-site,#disc-country,#disc-posted'))queueMicrotask(s7StageDraft);});
  document.addEventListener('click',e=>{if(e.target.closest('[data-xray-remove]'))queueMicrotask(s7StageDraft);});
  $('#disc-xray-site').addEventListener('keydown',e=>{if(e.key==='Enter')queueMicrotask(s7StageDraft);});
}
async function s7Select(id){
  await api('/api/discovery/draft',{method:'POST',body:JSON.stringify({profile_id:'__selection__',content:{selected_profile_id:id}})});
  s7Sequence++;s7FeedSequence++;discPage=1;discTab='new';s7RequestId='';await loadDiscovery();
}
loadDiscovery=async function(){
  s7Mount();const sequence=++s7Sequence;
  s7Loading=true;$('#disc-search-now').disabled=true;
  s7Status('Loading saved search…','loading');
  try{
    const [profiles,cfg]=await Promise.all([api('/api/discovery/profiles'),api('/api/discovery/settings')]);
    if(sequence!==s7Sequence)return;
    s7Profiles=profiles.profiles||[];discBoards=profiles.boards||[];discCfg=cfg;
    const selected=s7Profiles.find(p=>p.profile_id===profiles.selected_profile_id)||s7Profiles.find(p=>p.enabled)||s7Profiles[0];
    if(!selected){s7Status('No saved search. Create a search using the API or existing controls.','blocked');return;}
    s7Saved=selected;discActiveProfile=selected;
    const draft=await api('/api/discovery/draft?profile_id='+encodeURIComponent(selected.profile_id));if(sequence!==s7Sequence)return;
    s7DraftRevision=draft.revision;s7DraftError='';
    s7BaseProfileForm({...profiles,profiles:[{...selected,enabled:true}]},cfg);discActiveProfile=selected;
    $('#s7-search-select').innerHTML=s7Profiles.map(p=>`<option value="${esc(p.profile_id)}" ${p.profile_id===selected.profile_id?'selected':''}>${esc(p.name)} · ${esc(p.country_code)} · ${esc(p.posted_within_hours)}h</option>`).join('');
    $('#s7-search-name').value=selected.name;
    if(Object.keys(draft.content||{}).length){
      const p={...selected,...draft.content};s7BaseProfileForm({profiles:[{...p,enabled:true}],boards:discBoards},cfg);discActiveProfile=selected;$('#s7-search-name').value=p.name;
    }
    s7Dirty=!s7Same(s7Criteria(),s7SavedCriteria());
    $('#disc-sub').textContent=`Saved ${selected.profile_id} · ${selected.country_code} · ${selected.posted_within_hours}h · independent schedule ${cfg.discovery?.schedule||'—'}`;
    renderDiscoverySources(profiles,cfg);renderDiscoveryXrayChips();scheduleDiscoveryXrayPreview();
    s7Status(s7Dirty?'Restored staged criteria/boards — Save search before running.':'Saved search loaded. Unknown posting ages remain unverified.',s7Dirty?'staged':'ready');
    await Promise.all([loadDiscoveryFeed(),loadDiscoveryImports()]);
  }catch(error){if(sequence===s7Sequence)s7Status('Discovery unavailable: '+error.message+' — Refresh to retry.','failed');}
  finally{if(sequence===s7Sequence){s7Loading=false;$('#disc-search-now').disabled=discRunning;}}
};
renderDiscoveryCounts=function(counts){const c=counts||{};for(const key of ['new','all','skipped','imported']){const el=$('#disc-count-'+key);if(el)el.textContent=c[key]||0;}setNavCount('#nav-discovery',c.new||0);$('#disc-dupe-note').textContent=`${c.merged||0} merged listings · ${c.age_verified||0} age-verified · ${c.age_unverified||0} unverified`;};
renderDiscoverySummary=function(data){
  const c=data.scoped_counts||{};renderDiscoveryCounts(c);const request=data.last_request;
  const latestScan=data.last_scan,coverage=Object.entries(latestScan?.per_provider||{}).filter(([,entry])=>entry?.coverage).map(([name,entry])=>{const v=entry.coverage;return `<li>${esc(name)}: ${v.complete?'complete':'partial'} · ${Number(v.pages||0)} pages · ${Number(v.items||0)} feed items${entry.partial_error?' · '+esc(entry.partial_error):''}</li>`;}).join('');
  $('#discovery-summary').innerHTML=`<h2>Current saved search</h2><p>${esc(data.scope?.profile_id||'workspace')}</p><div class="disc-stat-rows">${[['New','new'],['All active','all'],['Skipped','skipped'],['Merged listings','merged'],['Unique imported workflows','imported'],['Newly created workflows','created'],['Reuse attempts','reuse_attempts'],['Pending imports','pending_attempts'],['Failed attempts','failed_attempts']].map(([name,key])=>`<div class="sr"><span>${name}</span><b>${c[key]||0}</b></div>`).join('')}</div><p class="muted small">Last request: ${esc(request?.status||'none')}${request?.criteria_stale?' · criteria changed since request':''}</p>${coverage?`<h3>Official feed coverage</h3><ul>${coverage}</ul>`:''}`;
  $('#disc-runlog').textContent=request?`${request.run_id} · ${request.status} · ${request.as_of}${request.criteria_stale?' · older saved criteria':''}`:'No request for this saved search.';
  const scan=data.last_scan,criteria=scan?.requests?.find(p=>p.profile_id===data.scope?.profile_id);
  $('#discovery-summary').insertAdjacentHTML('beforeend',`<p class="muted small">Last successful scan: ${scan?`${esc(scan.as_of)} · ${esc(criteria?.posted_within_hours||'')}h${scan.criteria_stale?' · older criteria':''}`:'none for this saved search'}</p>`);
};
renderDiscoverySources=function(profiles,cfg){
  const locked=new Set(cfg.env_overrides||[]);for(const b of $$('#disc-sources-panel .dv-mode')){b.classList.toggle('on',b.dataset.mode===cfg.discovery?.mode);b.disabled=locked.has('mode');b.onclick=()=>setDiscoveryMode(b.dataset.mode);}
  $('#disc-prov-rows').innerHTML=(cfg.provider_states||[]).map(p=>`<div class="s7-provider"><label><input type="checkbox" id="dv-prov-${esc(p.name)}" ${p.enabled?'checked':''} ${p.environment_locked?'disabled':''}> ${esc(p.name)}</label><span>${esc(p.reason)}</span><small>${p.limit==null?'Unmetered scraper':`${p.used}/${p.limit} configured usage; ${p.reserved_or_uncertain} reserved/uncertain`} · reachability ${p.reachable==null?'unverified':esc(p.reachable)}${cfg.last_provider_outcomes?.[p.name]?.error?' · last request failed':''}</small></div>`).join('')+`<details><summary>JobSpy boards — staged ${discSites.length}/${discBoards.length}</summary><div id="s7-sites">${discBoards.map(b=>`<label><input type="checkbox" class="dv-site" value="${esc(b)}" ${discSites.includes(b)?'checked':''}> ${esc(boardLabel(b))}</label>`).join('')}</div><p class="muted small">Boards require Save search; toggles and mode save immediately.</p></details>`;
  renderEmployerWatchlistsS7(cfg.discovery||{});
  for(const p of cfg.provider_states||[]){const box=$('#dv-prov-'+p.name);box.onchange=async()=>{const focus=box.id;box.disabled=true;try{discCfg=await api('/api/discovery/settings',{method:'POST',body:JSON.stringify({providers:{[p.name]:box.checked}})});renderDiscoverySources(profiles,discCfg);$('#'+focus)?.focus();}catch(error){box.checked=!box.checked;s7Status(error.message,'failed');}finally{if(box.isConnected)box.disabled=false;}};}
  for(const box of $$('#s7-sites .dv-site'))box.onchange=()=>{discSites=$$('#s7-sites .dv-site').filter(x=>x.checked).map(x=>x.value);s7StageDraft();};
  $('#disc-usage').textContent=`Effective order: ${(cfg.effective_provider_order||[]).join(' → ')||'none (run will be blocked)'}. Hybrid SerpApi is delta-only. ${cfg.usage_line||''}. Configured accounting is not verified billing.`;
};
function renderEmployerWatchlistsS7(discovery){
  const panel=$('#disc-sources-panel');if(!panel)return;
  if(!$('#s7-employer-watchlists'))panel.insertAdjacentHTML('beforeend','<section id="s7-employer-watchlists" class="panel"><h3>Employer board watchlists</h3><p class="muted small">Public read-only feeds. Requests occur only when both the provider and board are enabled.</p><div id="s7-watchlist-rows"></div><div class="inline-form"><label>Provider<select id="s7-watch-provider"><option value="greenhouse">Greenhouse</option><option value="lever">Lever</option><option value="ashby">Ashby</option></select></label><label>Board ID<input id="s7-watch-board" maxlength="80" autocomplete="off"></label><label>Employer<input id="s7-watch-employer" maxlength="120"></label><button id="s7-watch-add" type="button">Add board</button></div><p id="s7-watch-status" role="status"></p></section>');
  const rows=Array.isArray(discovery.employer_watchlists)?discovery.employer_watchlists:[];
  $('#s7-watchlist-rows').innerHTML=rows.length?rows.map((row,index)=>`<div class="disc-prov-row"><span>${esc(row.employer)} · ${esc(row.provider)} · ${esc(row.board_id)}</span><label><input type="checkbox" data-watch-enabled="${index}"${row.enabled?' checked':''}> Enabled</label><button type="button" data-watch-remove="${index}">Remove</button></div>`).join(''):'<p class="muted small">No employer boards saved.</p>';
  const save=async next=>{try{discCfg=await api('/api/discovery/settings',{method:'POST',body:JSON.stringify({employer_watchlists:next,revision:discCfg?.revision})});renderDiscoverySources({boards:discBoards},discCfg);$('#s7-watch-status').textContent='Watchlists saved. No provider request was made.';}catch(error){$('#s7-watch-status').textContent='Save failed: '+error.message;}};
  $('#s7-watch-add').onclick=()=>{const board=$('#s7-watch-board').value.trim(),employer=$('#s7-watch-employer').value.trim();if(!board||!employer){$('#s7-watch-status').textContent='Enter both board ID and employer.';return;}save([...rows,{provider:$('#s7-watch-provider').value,board_id:board,employer,enabled:true}]);};
  $('#s7-watchlist-rows').querySelectorAll('[data-watch-enabled]').forEach(box=>box.onchange=()=>save(rows.map((row,i)=>i===Number(box.dataset.watchEnabled)?{...row,enabled:box.checked}:row)));
  $('#s7-watchlist-rows').querySelectorAll('[data-watch-remove]').forEach(button=>button.onclick=()=>save(rows.filter((_,i)=>i!==Number(button.dataset.watchRemove))));
}
setDiscoveryMode=async function(mode){try{discCfg=await api('/api/discovery/settings',{method:'POST',body:JSON.stringify({mode})});renderDiscoverySources({boards:discBoards},discCfg);$(`#disc-sources-panel [data-mode="${mode}"]`)?.focus();}catch(error){s7Status(error.message,'failed');}};
refreshDiscoveryXrayPreview=async function(){
  if(!s7Saved)return;const sequence=++s7XraySequence,profile=s7Saved.profile_id;
  $('#disc-xray-role').value=$('#disc-role').value;$('#disc-xray-loc').value=$('#disc-location').value;$('#disc-xray-role').readOnly=true;$('#disc-xray-loc').readOnly=true;
  const params=new URLSearchParams({sites:discXsites.join(','),role:$('#disc-role').value,location:$('#disc-location').value,posted_within_hours:$('#disc-posted').value,profile_id:profile});
  try{const result=await api('/api/discovery/xray/preview?'+params);if(sequence!==s7XraySequence||profile!==s7Saved?.profile_id)return;
    $('#disc-xray-q').textContent=result.query;$('#s7-xray-hours').textContent=`Inherited ${result.posted_within_hours} hours · ${result.precision_note}`;
    const link=$('#s7-google-link');link.href=result.google_url;link.dataset.query=result.query;link.dataset.url=result.google_url;
  }catch(error){if(sequence===s7XraySequence)$('#disc-xray-q').textContent='Preview unavailable: '+error.message;}
};
loadDiscoveryFeed=async function(){
  if(!s7Saved)return;const sequence=++s7FeedSequence,profile=s7Saved.profile_id;const params=s7Scope();params.set('tab',discTab);params.set('page',discPage);params.set('page_size','50');params.set('q',$('#global-search').value.trim());
  const el=$('#discovery-feed');el.setAttribute('aria-busy','true');
  try{const data=await api('/api/discovery/jobs?'+params);if(sequence!==s7FeedSequence||profile!==s7Saved?.profile_id)return;
    renderDiscoveryCounts(data.scoped_counts);el.innerHTML=data.rows.length?data.rows.map(discoveryRowHtml).join(''):'<p class="empty-note">No results in this scoped view. A blocked request is not a successful empty scan.</p>';
    $('#s7-range').textContent=`${data.visible_range.from}–${data.visible_range.to} of ${data.total} listings · ${profile}`;$('#s7-prev').disabled=discPage<=1;$('#s7-next').disabled=discPage*data.page_size>=data.total;
  }catch(error){if(sequence===s7FeedSequence)el.innerHTML=`<p role="alert">Results unavailable: ${esc(error.message)}. Refresh to retry.</p>`;}finally{if(sequence===s7FeedSequence)el.setAttribute('aria-busy','false');}
};
function s7WorkflowLink(destination,label=''){return destination?.workflow_id?`<a href="${esc(destination.href)}">${esc(label||destination.next_action||'Open workflow')}</a>`:'';}
discoveryRowHtml=function(r){const url=safeSourceURL(r.listing_urls?.[0] || r.canonical_apply_url),d=r.workflow_destination,e=r.meta?.recency||{};
  const review = (r.identity_review || []).map(item => `<details class="identity-review">
    <summary>Review opportunity identity</summary>
    <p>${esc(item.reason)} · ${esc(item.opportunity_id)} / ${esc(item.related_id)}</p>
    <form data-opportunity-review data-first="${esc(item.opportunity_id)}" data-second="${esc(item.related_id)}">
      <label>Decision <select name="kind"><option value="distinct">Keep separate</option><option value="merge">Same opportunity</option><option value="repost">First is a repost of second</option></select></label>
      <label>Reason <input name="reason" required></label>
      <label>Evidence reference <input name="evidence" required></label>
      <button type="submit">Record decision</button>
    </form></details>`).join('');
  return `<article class="disc-job" data-url="${esc(r.canonical_apply_url)}"><div class="logo">${esc(discoveryInitials(r.company))}</div><div><div class="t">${esc(r.title||'Untitled role')}</div><div class="meta">${esc(r.company||'Unknown company')} · ${esc(r.location||'')} · ${r.age_verified?'Age verified within request':'Posting age unverified'}${r.criteria_stale?' · older criteria':''}<br>${(r.sources||[]).map(s=>`<span class="chip src">${esc(s)}</span>`).join(' ')} ${esc(e.age_reason||'No reliable posting timestamp')} ${review}</div></div><div class="rowbtns disc-rowbtns">${d?s7WorkflowLink(d)+`<button data-s7-reuse="${esc(r.canonical_apply_url)}">Import again / reuse</button>`:r.verdict==='skipped'?'<span class="chip warn">Skipped</span>':`<button class="primary disc-import" data-url="${esc(r.canonical_apply_url)}">Import → workflow</button><button class="disc-skip" data-url="${esc(r.canonical_apply_url)}">Skip</button>`}${url?`<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">Open source ↗</a>`:''}</div></article>`;
};
loadDiscoveryImports=async function(){if(!s7Saved)return;const profile=s7Saved.profile_id,sequence=s7Sequence;
  const data=await api('/api/discovery/summary?'+s7Scope());if(profile!==s7Saved?.profile_id||sequence!==s7Sequence)return;s7Summary=data;renderDiscoverySummary(data);
  $('#s7-import-count').textContent=data.scoped_counts.imported;
  $('#disc-imports').innerHTML=data.imports.length?data.imports.map(a=>`<div class="imp-row"><b>${esc(a.title||'Imported role')}</b><p>${esc(a.company||'')} · ${esc(a.workflow_destination?.workflow_id||a.workflow_id)}</p><small>${esc(a.status)} · ${esc(a.profile_id)} · ${esc(a.workflow_destination?.destination_country_code||'')} · ${esc(a.workflow_destination?.base_profile_id||'profile unavailable')} · ${esc(a.workflow_destination?.stage||'unavailable')} · ${esc(a.created_at)}</small>${s7WorkflowLink(a.workflow_destination)}</div>`).join(''):'<p class="empty-note">No successful imported workflows in this scope.</p>';
  if(!$('#s7-attempts').hidden)s7RenderAttempts();
};
function s7RenderAttempts(){const rows=s7Summary?.import_attempts||[],start=(s7AttemptPage-1)*50,el=$('#s7-attempts');
  el.innerHTML=`<h2>All import attempts (${rows.length})</h2>${rows.slice(start,start+50).map(a=>`<article class="imp-row"><b>${esc(a.status)}</b> · ${esc(a.created_at)}<p>${esc(a.canonical_apply_url)}</p><p class="mono">${esc(a.workflow_id||'No successful workflow yet')}</p><p>${esc(a.error||'')}${s7WorkflowLink(a.workflow_destination)}</p></article>`).join('')||'<p>No attempts.</p>'}<div class="s7-pager"><button id="s7-attempt-prev" ${s7AttemptPage<=1?'disabled':''}>Previous attempts</button><span>${rows.length?start+1:0}–${Math.min(start+50,rows.length)} of ${rows.length}</span><button id="s7-attempt-next" ${start+50>=rows.length?'disabled':''}>Next attempts</button></div>`;
  $('#s7-attempt-prev').onclick=()=>{s7AttemptPage--;s7RenderAttempts();};$('#s7-attempt-next').onclick=()=>{s7AttemptPage++;s7RenderAttempts();};
}
saveDiscoveryProfile=async function(){if(!s7Saved)return;try{await s7FlushDraft();const result=await api('/api/discovery/profiles',{method:'POST',body:JSON.stringify({...s7Criteria(),profile_id:s7Saved.profile_id,expected_criteria_revision:s7Saved.criteria_revision})});await api('/api/discovery/draft',{method:'POST',body:JSON.stringify({profile_id:s7Saved.profile_id,content:{},revision:s7DraftRevision})});s7Dirty=false;await loadDiscovery();toast('Saved search criteria. Schedule unchanged.');}catch(error){s7Status('Save failed: '+error.message,'failed');}};
runDiscoveryNow=async function(){if(discRunning||s7Loading||!s7Saved)return;if(s7Dirty||s7DraftError){s7Status('Save or reconcile staged criteria before running.','blocked');return;}
  discRunning=true;const profile=s7Saved.profile_id,button=$('#disc-search-now');button.disabled=true;button.textContent='Searching…';s7RequestId=s7RequestId||crypto.randomUUID();s7Status('Request running on saved criteria…','running');
  try{const result=await api('/api/discovery/run',{method:'POST',body:JSON.stringify({profile_id:profile,request_id:s7RequestId})});if(profile===s7Saved?.profile_id){s7Status(`Request ${result.run.status}: ${result.run.found||0} provider sightings.`,result.run.status);await Promise.all([loadDiscoveryFeed(),loadDiscoveryImports()]);}if(result.run.status!=='running')s7RequestId='';}
  catch(error){if(profile===s7Saved?.profile_id)s7Status('Request failed: '+error.message+' — retry reuses the same request identity.','failed');}
  finally{discRunning=false;button.disabled=false;button.textContent='⟳ Search now';}
};
discoveryImportRow=async function(button){s7ImportScope={discovery_profile_id:s7Saved.profile_id};showIntake({discovery:button.dataset.url,url:button.dataset.url,country:s7Saved.country_code});};
discoverySkipRow=async function(button){await api('/api/discovery/jobs/skip',{method:'POST',body:JSON.stringify({canonical_apply_url:button.dataset.url,profile_id:s7Saved.profile_id})});await Promise.all([loadDiscoveryFeed(),loadDiscoveryImports()]);};
setDiscoveryPolling=function(on){if(discPollTimer)clearInterval(discPollTimer);discPollTimer=on?setInterval(()=>{if(activeView==='discovery')loadDiscoveryImports().catch(error=>s7Status('Summary unavailable: '+error.message,'failed'));},15000):null;};
loadDiscoveryConfig=async function(){
  const panel=$('#discovery-config-panel'),cfg=await api('/api/discovery/settings'),d=cfg.discovery||{},locks=new Set(cfg.env_overrides||[]);
  if(!panel)return;
  panel.innerHTML=`<h2>Discovery configuration</h2><p class="muted small">Mode/provider preferences save immediately. Budgets, schedule and thresholds use Save. Discovery search criteria and boards are saved separately.</p><div class="disc-cfg-grid"><label>Mode<select id="disc-mode" ${locks.has('mode')?'disabled':''}>${['free','hybrid','paid'].map(m=>`<option value="${m}" ${m===d.mode?'selected':''}>${m}</option>`).join('')}</select></label><label>Daily scan<input id="disc-schedule" value="${esc(d.schedule||'')}"></label><label>Brave monthly budget<input id="disc-brave-budget" type="number" min="0" max="5000" value="${d.budgets?.brave_monthly??900}"></label><label>SerpApi monthly budget<input id="disc-serpapi-budget" type="number" min="0" max="5000" value="${d.budgets?.serpapi_monthly??200}"></label><label>Batch import cap<input id="disc-import-cap" type="number" min="1" max="100" value="${d.batch_import_cap??10}"></label><label>Match threshold<input id="disc-threshold" type="number" min="0" max="100" value="${d.score_threshold??50}"></label></div>${(cfg.provider_states||[]).map(p=>`<label class="switch-row"><input id="disc-prov-${esc(p.name)}" type="checkbox" ${p.enabled?'checked':''} ${p.environment_locked?'disabled':''}> ${esc(p.name)} — ${esc(p.reason)}; reachability unverified${p.limit==null?'':`; ${p.used}/${p.limit} used, ${p.reserved_or_uncertain} reserved/uncertain`}</label>`).join('')}<p class="disc-note">${esc(cfg.usage_line||'')} · configured accounting, not verified billing. ${locks.size?'Environment locks: '+esc([...locks].join(', ')):''}</p><p id="s7-settings-status" role="status"></p><button id="disc-save" class="primary">Save discovery configuration</button>`;
  async function preference(body,control){control.disabled=true;try{await api('/api/discovery/settings',{method:'POST',body:JSON.stringify(body)});$('#s7-settings-status').textContent='Preference saved; no search executed.';}catch(error){$('#s7-settings-status').textContent=error.message;}finally{control.disabled=false;}}
  $('#disc-mode').onchange=e=>preference({mode:e.target.value},e.target);
  for(const p of cfg.provider_states||[])$('#disc-prov-'+p.name).onchange=e=>preference({providers:{[p.name]:e.target.checked}},e.target);
  $('#disc-save').onclick=async()=>{const button=$('#disc-save');button.disabled=true;try{await api('/api/discovery/settings',{method:'POST',body:JSON.stringify({budgets:{brave_monthly:Number($('#disc-brave-budget').value),serpapi_monthly:Number($('#disc-serpapi-budget').value)},schedule:$('#disc-schedule').value.trim(),batch_import_cap:Number($('#disc-import-cap').value),score_threshold:Number($('#disc-threshold').value)})});$('#s7-settings-status').textContent='Discovery configuration saved; search recency unchanged.';}catch(error){$('#s7-settings-status').textContent=error.message;}finally{button.disabled=false;}};
};
document.addEventListener('click',async e=>{const reuse=e.target.closest('[data-s7-reuse]');if(!reuse)return;e.preventDefault();reuse.disabled=true;try{s7ImportScope={discovery_profile_id:s7Saved.profile_id};await api('/api/discovery/jobs/import',{method:'POST',body:JSON.stringify({canonical_apply_url:reuse.dataset.s7Reuse,import_request_id:crypto.randomUUID()})});await Promise.all([loadDiscoveryFeed(),loadDiscoveryImports()]);}catch(error){s7Status(error.message,'failed');}finally{if(reuse.isConnected)reuse.disabled=false;}});
// The inherited initial S6 view may already be loading. Supersede it with scoped
// reads, and handle direct workflow bookmarks on a fresh browser load.
s7Mount();setView((location.hash||'#home').slice(1));

document.addEventListener('submit', async event => {
  const form = event.target.closest('[data-opportunity-review]');
  if (!form) return;
  event.preventDefault();
  const data = new FormData(form);
  const button = form.querySelector('button[type="submit"]');
  button.disabled = true;
  try {
    await api('/api/discovery/opportunity/decision', {method: 'POST', body: JSON.stringify({
      kind: data.get('kind'), opportunity_id: form.dataset.first, related_id: form.dataset.second,
      reason: data.get('reason'), evidence: [data.get('evidence')]
    })});
    await loadDiscoveryFeed();
  } catch (error) {
    s7Status(error.message, 'failed');
  } finally {
    if (button.isConnected) button.disabled = false;
  }
});

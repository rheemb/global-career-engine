'use strict';
let s6SessionView = null;
let s6SessionReadSequence = 0;
const s6RecoveryViews = new Map();
const s6RecoveryInFlight = new Set();
const $ = (s) => document.querySelector(s);
const $$ = (s) => [...document.querySelectorAll(s)];
const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
let workflows = [], resumes = [], page = 1, pageSize = 25, current = null, activeView = 'home', currentApplication = null;
const selectedIds = new Set();
let s5EvidenceTarget='';
const STATUS_LABELS = { READY: 'Queued', RUNNING: 'Running', WAITING_APPROVAL: 'Waiting Approval', PDF_GENERATED: 'PDF Generated', NEEDS_INPUT: 'Needs Input', COMPLETED: 'Completed', FAILED: 'Failed', APPLIED: 'Applied (manual tracking)', INTERVIEW: 'Interview', OFFER: 'Offer', REJECTED: 'Rejected', REJECTED_BY_EMPLOYER: 'Rejected by Employer', SAVED: 'Archived (come back later)', IGNORED: 'Archived', CANCELLED: 'Withdrawn' };
const MANUAL_STATUS_ORDER = ['APPLIED', 'INTERVIEW', 'OFFER', 'REJECTED', 'REJECTED_BY_EMPLOYER', 'SAVED', 'IGNORED', 'CANCELLED'];
// W7 (G18): client-side view presets over the server-filtered grid; the server
// remains the single sort/filter authority (aria-sort mirrors server params).
const OPEN_TASK_STATUSES = ['WAITING_APPROVAL', 'NEEDS_INPUT', 'RUNNING', 'READY', 'PDF_GENERATED', 'HELD', 'RECONCILING', 'FAILED'];
const APPLIED_STATUSES = ['APPLIED', 'INTERVIEW', 'OFFER'];
const ARCHIVED_STATUSES = ['REJECTED', 'REJECTED_BY_EMPLOYER', 'COMPLETED', 'CANCELLED', 'IGNORED', 'SAVED'];
const VIEW_LABELS = { all: 'All jobs', 'open-tasks': 'Open tasks', applied: 'Applied', archived: 'Archived' };
let sortKey = 'updated_at', sortDir = 'desc', activeTab = 'all';
const COLUMN_NAMES = { source: 'Source', domain: 'Domain/Profile', session: 'Session', approvals: 'Approvals', updated: 'Updated' };
const columns = { source: true, domain: true, session: true, approvals: true, updated: false, alignment: true };
try { const saved = JSON.parse(localStorage.getItem('gce-columns') || 'null'); if (saved && typeof saved === 'object') Object.keys(columns).forEach((k) => { if (k in saved) columns[k] = !!saved[k]; }); } catch (_) {}
let drawerReturnFocus = null, drawerReturnIdentity = null, rejectTimer = null;
let gridReadSequence = 0, drawerReadSequence = 0, gridLoaded = false, drawerRecordIdentity = null;
// Typography edits are local until Save succeeds; closing must not discard them silently.
let typographyDirty = false;

async function api(url, options) {
  const opts = options || {};
  // The click handler submits the question control's value; preserve *all*
  // selected options for multi-select questions before serializing the request.
  if (url.startsWith('/api/needs-input/') && url.endsWith('/answer') && typeof opts.body === 'string') {
    const questionId = decodeURIComponent(url.split('/')[3] || '');
    const control = document.querySelector(`[data-value="${CSS.escape(questionId)}"]`);
    if (control && control.multiple) {
      const body = JSON.parse(opts.body);
      body.value = [...control.selectedOptions].map((option) => option.value);
      opts.body = JSON.stringify(body);
    }
  }
  if (opts.body && !(opts.body instanceof FormData)) opts.headers = Object.assign({ 'Content-Type': 'application/json' }, opts.headers || {});
  const res = await fetch(url, opts); const text = await res.text(); const ct = res.headers.get('content-type') || '';
  let data = {}; try { if (text && ct.includes('application/json')) data = JSON.parse(text); else if (text && !res.ok) data = { error: `HTTP ${res.status}` }; } catch (_) { data = { error: `HTTP ${res.status} (invalid JSON)` }; }
  if (!res.ok) throw new Error(data.error || data.message || `HTTP ${res.status}`); return data;
}
function classifyDecisionError(err) { const msg = String((err && err.message) || err); const lowered = msg.toLowerCase(); if (lowered.includes('409') || lowered.includes('plan changed')) return { kind: 'plan_changed', toast: 'Plan changed; review the latest plan before submitting.' }; if (lowered.includes('404') || lowered.includes('not found')) return { kind: 'not_found', toast: 'Approval not found; refresh and try again.' }; if (lowered.includes('conflict')) return { kind: 'conflict', toast: 'Conflict: the approval was already resolved.' }; return { kind: 'error', toast: 'Decision failed: ' + msg }; }
function toast(text) { const el = $('#toast'); el.textContent = text; el.hidden = false; clearTimeout(toast.t); toast.t = setTimeout(() => { el.hidden = true; }, 3600); }
function statusOptionsHtml(selected, placeholder) { const head = placeholder ? `<option value="">${esc(placeholder)}</option>` : ''; return head + MANUAL_STATUS_ORDER.map((v) => `<option value="${v}"${v === selected ? ' selected' : ''}>${esc(STATUS_LABELS[v])}</option>`).join(''); }
function statusLabel(v) { return STATUS_LABELS[String(v || '').toUpperCase()] || String(v || '').replace(/_/g, ' '); }
function countryLabel(c) { return ({GB: 'UK', IE: 'Ireland'})[c] || (c || ''); }
function domainLabel(d) { return String(d || '').replace(/_/g, ' ').replace(/\b\w/g, (m) => m.toUpperCase()); }
function domainKey(d) { const v = String(d || '').toLowerCase().replace(/[ _-]/g, ''); return ['dataengineer', 'dataengineering', 'data'].includes(v) ? 'dataengineering' : ['dataanalyst', 'analytics', 'analyst'].includes(v) ? 'analytics' : v; }
function alignmentMini(score) { if (score == null || score === '') return '<span class="muted">-</span>'; const pct = Math.max(0, Math.min(100, Math.round(Number(score)))); return `<div class="align-mini"><span class="align-mini-value">${pct}%</span><span class="align-mini-bar"><span class="align-mini-fill" style="width:${pct}%"></span></span></div>`; }
// Flags for the canonical markets plus a letter-tile fallback for any other
// code (region codes like EU get a star tile) — never an empty cell.
function flagSvg(c) {
  const flags = {
    DE: '<svg class="flag" viewBox="0 0 24 16" aria-hidden="true"><path fill="#222" d="M0 0h24v6H0z"></path><path fill="#b54242" d="M0 5.3h24v5.4H0z"></path><path fill="#e6ba54" d="M0 10.7h24V16H0z"></path></svg>',
    US: '<svg class="flag" viewBox="0 0 24 16" aria-hidden="true"><path fill="#fff" d="M0 0h24v16H0z"></path><path stroke="#b54242" stroke-width="2" d="M0 1h24M0 5h24M0 9h24M0 13h24"></path><path fill="#3b5279" d="M0 0h11v9H0z"></path></svg>',
    GB: '<svg class="flag" viewBox="0 0 24 16" aria-hidden="true"><path fill="#3b5279" d="M0 0h24v16H0z"></path><path stroke="#fff" stroke-width="4" d="m0 0 24 16M24 0 0 16"></path><path stroke="#b54242" stroke-width="1.5" d="m0 0 24 16M24 0 0 16"></path><path stroke="#fff" stroke-width="6" d="M12 0v16M0 8h24"></path><path stroke="#b54242" stroke-width="3" d="M12 0v16M0 8h24"></path></svg>',
    NL: '<svg class="flag" viewBox="0 0 24 16" aria-hidden="true"><path fill="#ae1c28" d="M0 0h24v5.4H0z"></path><path fill="#fff" d="M0 5.3h24v5.4H0z"></path><path fill="#21468b" d="M0 10.7h24V16H0z"></path></svg>',
    EU: '<svg class="flag" viewBox="0 0 24 16" aria-hidden="true"><rect fill="#003399" width="24" height="16" rx="1"></rect><g fill="#ffcc00"><circle cx="12" cy="3.4" r=".9"></circle><circle cx="12" cy="12.6" r=".9"></circle><circle cx="7.4" cy="5" r=".9"></circle><circle cx="16.6" cy="11" r=".9"></circle><circle cx="7.4" cy="11" r=".9"></circle><circle cx="16.6" cy="5" r=".9"></circle><circle cx="5.7" cy="8" r=".9"></circle><circle cx="18.3" cy="8" r=".9"></circle><circle cx="8.2" cy="3.6" r=".9"></circle><circle cx="15.8" cy="12.4" r=".9"></circle><circle cx="8.2" cy="12.4" r=".9"></circle><circle cx="15.8" cy="3.6" r=".9"></circle></g></svg>',
  };
  const code = String(c || '').toUpperCase();
  if (flags[code]) return flags[code];
  if (!code || code.length > 3) return '';
  return `<svg class="flag flag-letter" viewBox="0 0 24 16" aria-hidden="true"><rect width="24" height="16" rx="1" fill="#eef1ee"></rect><text x="12" y="12" text-anchor="middle" font-size="10" font-family="var(--mono)" fill="#263c34">${esc(code.slice(0, 2))}</text></svg>`;
}

async function readView(name, loader) {
  const panel = $('#view-' + name);
  if (!panel) return loader();
  let status = panel.querySelector(':scope > [data-read-state]');
  if (!status) { status = document.createElement('div'); status.dataset.readState = name; status.className = 'unavailable read-state'; status.setAttribute('aria-live', 'polite'); const heading = panel.querySelector('.heading'); if (heading) heading.after(status); else panel.prepend(status); }
  status.hidden = false; status.setAttribute('role', 'status'); status.textContent = 'Loading ' + name + '…'; panel.setAttribute('aria-busy', 'true');
  try { await loader(); status.hidden = true; panel.dataset.readLoaded = '1'; }
  catch (err) { status.setAttribute('role', 'alert'); status.className = 'unavailable read-state error'; status.innerHTML = `<strong>${esc(name)} unavailable.</strong> ${panel.dataset.readLoaded ? 'Last-known content may be stale. ' : ''}${esc(err.message)} <button data-read-retry>Retry / Refresh</button>`; status.querySelector('button').onclick = () => readView(name, loader); }
  finally { panel.setAttribute('aria-busy', 'false'); }
}
function setView(name) {
  if(String(name).startsWith('proof:')){const [wf,ev]=String(name).slice(6).split('/').map(decodeURIComponent);s5EvidenceTarget=ev||'';setView('jobs');openDrawer(wf,'proof').catch(e=>toast(e.message));return;}
  // Repeated routing must not replace unsaved answers or a settings save result.
  // Explicit Refresh actions still call their loaders directly.
  if ((name === 'needs' || name === 'settings') && activeView === name) return;
  if (String(name).startsWith('pipeline:')) { activeView = 'pipeline'; setDiscoveryPolling(false); ['home','jobs','applications','approvals','needs','resumes','settings','vault','pipeline','sessions'].forEach((v) => { const el = $('#view-' + v); if (el) el.hidden = v !== 'pipeline'; }); $$('[data-nav]').forEach((a) => a.classList.remove('active')); readView('pipeline', () => loadPipeline(String(name).slice(9))); return; }
  activeView = name;
  ['home','jobs','discovery','applications','approvals','needs','resumes','settings','vault','pipeline','sessions'].forEach((v) => { const el = $('#view-' + v); if (el) el.hidden = v !== name; });
  setDiscoveryPolling(name === 'discovery');
  $$('[data-nav]').forEach((a) => a.classList.toggle('active', a.dataset.nav === name));
  $('#global-search').placeholder = name === 'resumes' ? 'Search base profiles...' : 'Search current view...';
  readView(name, { home: loadHome, discovery: loadDiscovery, jobs: loadWorkflows, applications: loadApplications, approvals: loadApprovals, needs: loadNeeds, resumes: loadResumes, settings: loadSettings, vault: loadVaultView, sessions: loadSessions }[name] || loadHome);
}
async function loadVaultView() { await loadVault(); await loadMismatchAnalytics(); }
function setNavCount(sel, n) { const el = $(sel); if (!el) return; const text = n ? String(n) : ''; el.textContent = text; el.hidden = !text; }
async function refreshCounts() { try { const home = await api('/api/home'); setNavCount('#nav-approvals', home.counts.approvals); setNavCount('#nav-needs', home.counts.needs_input); } catch (_) {} }
async function loadCapabilities() { const caps = await api('/api/capabilities'); const llm = caps.llm || {}; const mode = caps.llm_mode || (llm.enabled ? 'model' : 'deterministic'); const el = $('#llm-status'); if (el) el.innerHTML = llm.enabled ? `<span class="mode-badge mode-model">MODE: MODEL</span> <strong>LLM tailoring enabled:</strong> ${esc(llm.provider || '')}` : `<span class="mode-badge mode-deterministic">MODE: DETERMINISTIC</span> <strong>LLM tailoring not configured.</strong> ${esc(llm.reason || '')}`; }

async function loadHome() { const data = await api('/api/home'); renderRecordCards('#home-body', `<section class="panel"><h2>Active work</h2>${cards(data.active_work, 'No active workflows.')}</section><section class="panel"><h2>Needs attention</h2><div class="attention"><span>Pending approvals <strong>${data.needs_attention.pending_approvals}</strong></span><span>Needs input <strong>${data.needs_attention.pending_questions}</strong></span><span>Failed/reconciling <strong>${data.needs_attention.failed_or_reconciling}</strong></span></div></section><section class="panel"><h2>Recently processed</h2>${cards(data.recent, 'No recent workflows.')}</section>`); await refreshCounts(); }
function cards(rows, empty) { return (rows || []).length ? `<div class="compact-list">${rows.map((r) => `<button class="compact-row" data-open="${esc(r.id || r.workflow_id || '')}" data-record-type="${r.is_job ? 'source_job' : 'workflow'}"><span><strong>${esc(r.role || 'Untitled role')}</strong><small>${esc(r.company || 'Unknown company')}</small></span><em>${esc(r.status_detail || r.status || '')}</em></button>`).join('')}</div>` : `<p class="empty-note">${empty}</p>`; }

async function loadWorkflows() {
  const sequence = ++gridReadSequence;
  const notice = $('#jobs-read-state');
  notice.hidden = false; notice.setAttribute('role', 'status'); notice.className = 'read-state loading'; notice.textContent = 'Loading complete job list…';
  $('#rows').setAttribute('aria-busy', 'true');
  if (!gridLoaded) $('#rows').innerHTML = '<tr><td colspan="11" class="empty">Loading jobs…</td></tr>';
  try {
    const collected = []; let remotePage = 1, total = 0, counts = null;
    do {
      const response = await api('/api/workflows?sort=' + encodeURIComponent(sortKey || 'updated_at') + '&dir=' + (sortDir === 'asc' ? 'asc' : 'desc') + '&page=' + remotePage + '&page_size=200&collection=complete');
      if (sequence !== gridReadSequence) return;
      const rows = Array.isArray(response) ? response : (response.workflows || response.rows || []);
      total = Array.isArray(response) ? rows.length : Number(response.total == null ? rows.length : response.total);
      counts = response.counts || counts;
      collected.push(...rows);
      if (!rows.length && collected.length < total) throw new Error('Incomplete job list; Refresh to retry.');
      if (collected.length >= total) break;
      if (!response.page) throw new Error('Server pagination unavailable; complete job list could not be loaded.');
      remotePage += 1;
    } while (true);
    if (new Set(collected.map((row) => row.id || row.workflow_id)).size !== total) throw new Error('Job list changed while loading; Refresh to retry.');
    workflows = collected; gridLoaded = true; renderWorkflows(); notice.hidden = true;
    if (counts) { setNavCount('#nav-approvals', counts.approvals); setNavCount('#nav-needs', counts.needs_input); }
    else await refreshCounts(); // Compatibility with older bounded-page servers.
    return true;
  } catch (err) {
    if (sequence !== gridReadSequence) return;
    notice.className = 'read-state error'; notice.setAttribute('role', 'alert');
    notice.innerHTML = `<strong>Jobs unavailable.</strong> ${gridLoaded ? 'Showing the last complete list (stale). ' : ''}${esc(err.message)} <button id="jobs-retry">Retry / Refresh</button>`;
    $('#jobs-retry').onclick = () => loadWorkflows();
    if (!gridLoaded) { $('#rows').innerHTML = '<tr><td colspan="11" class="empty">The job list could not be loaded. Use Retry / Refresh.</td></tr>'; $('#workflow-result-count').textContent = 'Unavailable'; $('#prev').disabled = true; $('#next').disabled = true; }
    return false;
  } finally {
    if (sequence === gridReadSequence) $('#rows').setAttribute('aria-busy', 'false');
  }
}

function tabMatch(r) { if (activeTab === 'all') return true; if (r.is_job) return activeTab === 'open-tasks'; const st = String(r.status || '').toUpperCase(); if (activeTab === 'open-tasks') return OPEN_TASK_STATUSES.includes(st); if (activeTab === 'applied') return APPLIED_STATUSES.includes(st); if (activeTab === 'archived') return ARCHIVED_STATUSES.includes(st); return true; }
function filteredWorkflows() { const q = $('#global-search').value.trim().toLowerCase(), country = $('#country-filter').value, status = $('#status-filter').value; return workflows.filter((r) => (!country || [r.country, r.region, r.target_country, r.destination_country_code].includes(country)) && (!status || r.status === status) && tabMatch(r) && (!q || [r.id, r.workflow_id, r.company, r.role, r.status, r.country, r.source_url].join(' ').toLowerCase().includes(q))); }
function colAttr(key) { return columns[key] ? '' : ' hidden'; }
function updateViewTabs() { const counts = { all: workflows.length, 'open-tasks': 0, applied: 0, archived: 0 }; workflows.forEach((r) => { if (r.is_job) return; const st = String(r.status || '').toUpperCase(); if (OPEN_TASK_STATUSES.includes(st)) counts['open-tasks'] += 1; if (APPLIED_STATUSES.includes(st)) counts.applied += 1; if (ARCHIVED_STATUSES.includes(st)) counts.archived += 1; }); $$('[data-view]').forEach((b) => { const key = b.dataset.view; b.innerHTML = `${esc(VIEW_LABELS[key] || key)} <span class="count">${counts[key] || 0}</span>`; b.classList.toggle('active', key === activeTab); b.setAttribute('aria-pressed', String(key === activeTab)); }); }
function updateAriaSort() { $$('#view-jobs .sort[data-sort]').forEach((b) => { const th = b.closest('th'); if (!th) return; if (b.dataset.sort === sortKey) th.setAttribute('aria-sort', sortDir === 'asc' ? 'ascending' : 'descending'); else th.removeAttribute('aria-sort'); }); }
function applyColumns() { Object.entries(columns).forEach(([key, on]) => { $$(`#view-jobs [data-col="${key}"]`).forEach((el) => { el.hidden = !on; }); }); }
function renderWorkflows() {
  const focusedId = !$('#drawer').open && document.activeElement?.closest('#rows tr[data-id]')?.dataset.id;
  const list = filteredWorkflows();
  page = Math.max(1, Math.min(page, Math.ceil(list.length / pageSize) || 1));
  const visible = list.slice((page - 1) * pageSize, page * pageSize);
  const colspan = 11 + (columns.updated ? 1 : 0);
  $('#rows').innerHTML = visible.length ? visible.map((r) => rowHtml(r)).join('') : `<tr><td colspan="${colspan}" class="empty">${workflows.length ? 'No jobs match these filters or search. <button class="clear" id="empty-reset">Reset filters</button>' : 'No jobs yet. Use + New Job to start one.'}</td></tr>`;
  const resetBtn = $('#empty-reset'); if (resetBtn) resetBtn.onclick = () => { $('#global-search').value = ''; $('#country-filter').value = ''; $('#status-filter').value = ''; activeTab = 'all'; page = 1; renderWorkflows(); };
  const start = list.length ? (page - 1) * pageSize + 1 : 0, end = Math.min(page * pageSize, list.length);
  $('#workflow-result-count').textContent = `${start}-${end} of ${list.length} jobs`;
  $('#workflow-page-label').textContent = `Page ${page}`;
  $('#prev').disabled = page <= 1; $('#next').disabled = end >= list.length;
  updateViewTabs(); updateAriaSort(); applyColumns(); updateBulkBar();
  if (focusedId) (visibleFocusTarget(document.querySelector(`#rows tr[data-id="${CSS.escape(focusedId)}"]`)) || visibleFocusTarget($('#refresh')))?.focus();
}
function countryCell(r) { const c = r.country || r.destination_country_code || r.target_country || ''; const region = r.region || r.target_country || ''; const sub = region && region !== c ? `<br><span class="muted">${esc(countryLabel(region))}</span>` : ''; return `<td class="mono small">${c ? flagSvg(c) + esc(countryLabel(c)) + sub : '<span class="muted">-</span>'}</td>`; }
// A.1.6: the alignment cell is a button that opens the Proof panel — for every
// workflow (source/extracted proof exists before a score does); "-" until scored.
const SESSION_LABELS = { QUEUED: 'Queued', APPLY_QUEUED: 'Queued', APPLY_RUNNING: 'Running', WAITING_OTP: 'Waiting for code', TAKEOVER: 'Takeover', NEEDS_INPUT: 'Needs input', READY_FOR_FINAL_REVIEW: 'Ready for review', BLOCKED: 'Blocked', FAILED: 'Failed', LOST: 'Lost', UNAVAILABLE: 'Unavailable' };
function sessionChipHtml(state) { if (!state) return '<span class="muted">-</span>'; const key = String(state).toUpperCase(); return `<span class="badge session-${esc(key.toLowerCase())}" title="Browser session state">${esc(SESSION_LABELS[key] || key.replace(/_/g, ' ').toLowerCase())}</span>`; }
function alignmentProofCell(r) { if (r.is_job) return '<span class="muted">-</span>'; const score = r.alignment != null ? r.alignment : r.alignment_score; const id = esc(r.id || r.workflow_id); if (score == null || score === '') return `<button class="source" data-proof="${id}" aria-label="Inspect alignment evidence"><span class="align-mini"><span class="align-mini-value muted">-</span></span></button>`; const pct = Math.max(0, Math.min(100, Math.round(Number(score)))); return `<button class="source" data-proof="${id}" aria-label="Inspect alignment evidence"><span class="align-mini"><span class="align-mini-value">${pct}%</span><span class="align-mini-bar"><span class="align-mini-fill" style="width:${pct}%"></span></span></span></button>`; }
function rowHtml(r) {
  const id = r.id || r.workflow_id;
  const checked = selectedIds.has(id) ? ' checked' : '';
  const selectCell = r.is_job ? '<td class="select-col"><input type="checkbox" disabled></td>' : `<td class="select-col"><input type="checkbox" class="row-select" data-id="${esc(id)}"${checked}></td>`;
  const st = String(r.status || '').toLowerCase();
  const statusCell = r.is_job ? '<span class="badge imported">IMPORTED</span>' : `<span class="badge ${esc(st)}">${esc(r.status_detail || statusLabel(r.status) || '')}</span>`;
  const goApplyBtn = !r.is_job && r.go_apply_available ? ` <button class="go-apply" data-go-apply="${esc(id)}" title="Start the application session (headed browser)">▶ Go Apply</button>` : '';
  const sessionCell = `<td${colAttr('session')}>${sessionChipHtml(r.session_state)}</td>`;
  const jsonBtn = r.is_job ? '' : ` <button class="source" data-proof="${esc(id)}" aria-label="Inspect extracted JSON">{ }</button>`;
  const discBadge = r.source === 'discovery' ? '<span class="badge disc" title="Imported from the Discovery view">DISCOVERY</span> ' : '';
  const sourceURL = safeSourceURL(r.source_url);
  const sourceCell = discBadge + (sourceURL ? `<a class="reference" href="${esc(sourceURL)}" target="_blank" rel="noopener noreferrer">JD ↗</a>${jsonBtn}` : '<span class="muted">-</span>');
  const baseCell = r.is_job || !r.base_resume ? '<span class="muted">-</span>' : `<button class="source" data-proof="${esc(id)}" aria-label="Inspect base resume used for ${esc(r.company || r.role || 'this application')}">${esc(r.base_resume)} ↗</button>`;
  const updatedCell = columns.updated ? `<td class="mono small">${esc(String(r.updated_at || '').replace('T', ' ').slice(0, 16))}</td>` : '';
  return `<tr tabindex="0" data-id="${esc(id)}" data-job="${r.is_job ? '1' : '0'}" class="row${selectedIds.has(id) ? ' selected' : ''}">${selectCell}<td class="primary-col"><div class="job-heading"><span class="company">${esc(r.role || 'Untitled role')}</span><span class="role">${esc(r.company || 'Unknown company')}</span></div></td><td class="row-actions"><button data-inspect-row="${esc(id)}" data-kind="${r.is_job ? 'source_job' : 'workflow'}" aria-label="Inspect ${esc(r.company || r.role || id)}">Open</button>${goApplyBtn}</td>${countryCell(r)}<td${colAttr('source')}>${sourceCell}</td><td${colAttr('domain')} class="small">${esc(r.domain || r.selected_profile_domain || '')}<br><span class="mono muted">${esc(r.base_resume || '')}</span></td><td class="mono small">${baseCell}</td><td>${statusCell}${(r.application_blockers || []).map(reason => `<div class="small">${esc(reason)}</div>`).join("")}</td>${sessionCell}<td${colAttr('alignment')}>${alignmentProofCell(r)}</td><td${colAttr('approvals')} class="mono small">${r.pending_approval_count ? r.pending_approval_count + ' pending' : '-'}</td>${updatedCell}</tr>`;
}

function updateBulkBar() { const bar = $('#bulk-bar'); if (!bar) return; const count = selectedIds.size; bar.hidden = count === 0; $('#bulk-count').textContent = `${count} selected`; const boxes = $$('#rows .row-select:not(:disabled)'); const allChecked = boxes.length > 0 && boxes.every((c) => c.checked); const sa = $('#select-all'); if (sa) { sa.checked = allChecked; sa.indeterminate = count > 0 && !allChecked; } }
async function applyBulkStatus() { const status = $('#bulk-status').value; if (!status) return toast('Select a status first'); const res = await api('/api/workflows/bulk-status', { method: 'PATCH', body: JSON.stringify({ workflow_ids: [...selectedIds], status }) }); toast(`${res.updated_count} workflows updated`); selectedIds.clear(); await loadWorkflows(); }
function clearSelection() { selectedIds.clear(); $$('#rows .row-select').forEach((c) => { c.checked = false; const tr = c.closest('tr'); if (tr) tr.classList.remove('selected'); }); updateBulkBar(); }

function renderRecordCards(selector, html) {
  const container = $(selector), focused = document.activeElement;
  const id = !$('#drawer').open && container.contains(focused) && focused.closest('[data-open]')?.dataset.open;
  container.innerHTML = html;
  if (id) (visibleFocusTarget(container.querySelector(`[data-open="${CSS.escape(id)}"]`)) || visibleFocusTarget(document.querySelector('.rail a.active')) || visibleFocusTarget($('#rail-toggle')))?.focus();
}
function visibleFocusTarget(el) { return el && el.isConnected && el.getClientRects().length && !el.disabled ? el : null; }
function rememberDrawerLauncher(id, type) {
  if (!$('#drawer').open) {
    drawerReturnFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    drawerReturnIdentity = { id, type };
  }
}
function restoreDrawerFocus() {
  let target = visibleFocusTarget(drawerReturnFocus);
  if (!target && drawerReturnIdentity) {
    const id = CSS.escape(drawerReturnIdentity.id);
    target = visibleFocusTarget(document.querySelector(`#rows tr[data-id="${id}"]`)) || [...document.querySelectorAll(`[data-open="${id}"]`)].map(visibleFocusTarget).find(Boolean);
  }
  target = target || visibleFocusTarget(activeView === 'jobs' ? $('#refresh') : document.querySelector('.rail a.active')) || visibleFocusTarget($('#rail-toggle')) || visibleFocusTarget($('#global-search'));
  if (target) target.focus();
  drawerReturnFocus = null; drawerReturnIdentity = null;
}
function safeSourceURL(value) { try { const url = new URL(value); return ['http:', 'https:'].includes(url.protocol) ? url.href : ''; } catch (_) { return ''; } }
async function inspectRecord(id, tab, sourceJob) {
  $('#s5-gate-picker')?.remove();
  rememberDrawerLauncher(id, sourceJob ? 'source_job' : 'workflow');
  const sequence = ++drawerReadSequence;
  drawerRecordIdentity = { id, sourceJob };
  typographyDirty = false;
  $('#drawer-company').textContent = 'Loading record…'; $('#drawer-role').textContent = '';
  current = null; currentApplication = null;
  for (const id of ['approve','reject','regenerate','show-pipeline','show-proof','drawer-refresh']) $('#' + id).disabled = true;
  $('#source-start').hidden = true; $('#drawer-source').hidden = true; $('#drawer-id').textContent = ''; $('#drawer-country').textContent = ''; $('#drawer-status').textContent = 'Loading'; $('#drawer-message').textContent = 'Loading record…';
  for (const panel of $$('#drawer [role=tabpanel]')) panel.innerHTML = '<p class="read-state loading">Loading record…</p>';
  setTab(tab || 'overview'); $('#drawer').setAttribute('aria-busy', 'true');
  if (!$('#drawer').open) $('#drawer').showModal();
  try {
    const detail = await api((sourceJob ? '/api/source-jobs/' : '/api/workflows/') + encodeURIComponent(id));
    let applicationError = null;
    const application = sourceJob ? null : await api('/api/workflows/' + encodeURIComponent(id) + '/application').catch((err) => { applicationError = err; return null; });
    if (sequence !== drawerReadSequence || !$('#drawer').open) return;
    current = detail; currentApplication = application;
    renderDrawerHeader(detail); $('#show-proof').disabled = false;
    $('#source-start').hidden = !sourceJob; $('#show-pipeline').disabled = sourceJob;
    if (sourceJob) {
      const unavailable = '<div class="unavailable">Unavailable: this source job has no workflow. Inspection does not start one.</div>';
      for (const name of ['requirements','evidence','resume','application','pipeline','activity']) $('#panel-' + name).innerHTML = unavailable;
      $('#panel-overview').innerHTML = `<p class="state-note">Source-job record <code>${esc(detail.job_id)}</code>. No workflow has been created.</p><h3>Original job description</h3><pre class="source-jd">${esc(detail.source.text || 'No description retained.')}</pre>`;
      $('#panel-proof').innerHTML = `<h3>Read-only source record</h3><pre>${esc(JSON.stringify(detail, null, 2))}</pre>`;
      for (const name of ['approve','reject','regenerate']) $('#' + name).disabled = true;
      $('#drawer-message').textContent = 'Source job only — viewing is read-only. Start is a separate explicit action.';
    } else {
      renderDrawerPanels(detail, application);
      await s4Hydrate($('#panel-application'));
      if (applicationError) {
        $('#panel-application').innerHTML = `<div class="read-state error" role="alert">Application details unavailable. ${esc(applicationError.message)} <button id="drawer-application-retry">Retry / Refresh</button></div>`;
        $('#drawer-application-retry').onclick = () => inspectRecord(id, 'application', false);
      }
    }
    setTab($('.tabs [aria-selected="true"]').dataset.tab); $('.drawer-content').scrollTop = 0;
  } catch (err) {
    if (sequence !== drawerReadSequence || !$('#drawer').open) return;
    $('#drawer-company').textContent = 'Record unavailable'; $('#drawer-status').textContent = 'Unavailable'; $('#drawer-message').textContent = 'Could not load this record. Use Retry / Refresh.'; setTab('overview');
    $('#panel-overview').innerHTML = `<div class="read-state error" role="alert">${esc(err.message)} <button id="drawer-retry">Retry / Refresh</button></div>`;
    $('#drawer-retry').onclick = () => inspectRecord(id, tab, sourceJob);
  } finally { if (sequence === drawerReadSequence) { $('#drawer').setAttribute('aria-busy', 'false'); $('#drawer-refresh').disabled = false; } }
}
async function openDrawer(id, tab) { return inspectRecord(id, tab, false); }
async function openSourceJob(id) { return inspectRecord(id, 'overview', true); }

window.openDrawer = openDrawer;
function baseResumeStatusText(d) { const s = d.base_resume_status; if (d.base_resume_used || d.base_resume_profile_id) return d.base_resume_used || d.base_resume_profile_id; if (s && s.state === 'missing') return `No matching base resume (${s.country || '?'} / ${s.domain || '?'})`; if (s && s.state === 'pending') return 'Not generated yet'; return 'Not selected'; }
function renderDrawerHeader(d) { $('#drawer-id').textContent = ' / ' + (d.workflow_id || d.job_id || ''); $('#drawer-company').textContent = (d.job && d.job.company) || 'Unknown company'; $('#drawer-role').textContent = (d.job && d.job.title) || d.job_id || ''; $('#drawer-country').textContent = countryLabel(d.country || d.destination_country_code || d.target_country || ''); $('#drawer-status').className = 'badge ' + String(d.status || '').toLowerCase(); $('#drawer-status').textContent = d.status_detail || d.status || ''; const source = safeSourceURL((d.source && d.source.url) || (d.job && d.job.url) || ''); $('#drawer-source').hidden = !source; if (source) $('#drawer-source').href = source; const originBadge = $('#drawer-origin'); if (originBadge) originBadge.hidden = d.workflow_source !== 'discovery'; }
function resetRejectButton() { $('#reject').classList.remove('confirm-reject'); $('#reject').textContent = 'Reject'; clearTimeout(rejectTimer); }
async function requestFreshMaterialReview(detail, renderSpecDigest) {
  const id = detail.workflow_id;
  const body = renderSpecDigest ? { render_spec_digest: renderSpecDigest } : {};
  const { approval } = await api('/api/workflows/' + encodeURIComponent(id) + '/material-review', {
    method: 'POST', body: JSON.stringify(body),
  });
  if ($('#drawer').open && current?.workflow_id === id) {
    selectedGateId = approval.approval_id;
    await openDrawer(id, 'resume');
  }
  await refreshCounts();
  if (!approval.ready) {
    toast((approval.blockers || []).join(' ') || 'The package could not be reviewed.');
  } else {
    toast(`Review revision ${approval.request_revision} is ready. Review the PDF before approving.`);
  }
}
function renderDrawerPanels(detail, app) {
  const arch = `<p class="architecture">${esc(detail.workflow_id || '')} · ${esc(String(detail.execution_mode || 'UI').toLowerCase())} mode · pinned base · ${esc(detail.current_stage || '')}</p>`;
  $('#panel-overview').innerHTML = arch + renderOverview(detail, app);
  $('#panel-requirements').innerHTML = renderRequirements(detail);
  $('#panel-evidence').innerHTML = renderEvidence(detail);
  $('#panel-resume').innerHTML = renderResume(detail);
  bindResumeTypography(detail);
  const typographyBlocked = (detail.approvals || []).some(a => a.render_spec_changed && ['PENDING', 'HELD'].includes(a.status));
  if (detail.resume_preview_url && (!detail.pdf_url || detail.pdf_review_only || typographyBlocked)) {
    const button = document.createElement('button');
    button.id = 'request-fresh-material-review';
    button.textContent = 'Request fresh material review';
    button.classList.toggle('primary', typographyBlocked);
    button.onclick = async () => {
      button.disabled = true;
      try {
        await requestFreshMaterialReview(detail);
      } catch (error) {
        toast(error.message);
      } finally {
        button.disabled = false;
      }
    };
    $('#panel-resume').prepend(button);
  }
  $('#panel-application').innerHTML = renderApplication(app);
  $('#panel-activity').innerHTML = `<ol class="timeline" id="audit-body">${renderAudit(detail)}</ol>`;
  renderApprovalFooter(detail,app);
}
function renderApprovalFooter(detail,app) {
  const approval = pendingApproval();
  const approve = $('#approve');
  const fontBlocked = approval?.render_spec_changed && approval.ready === false;
  const applicationApproval = approval && approval.approval_type === 'APPLICATION_SUBMIT';
  approve.textContent = applicationApproval ? 'Approve & Submit' : 'Approve';
  $('#regenerate').textContent = 'Hold';
  ['#approve', '#reject', '#regenerate'].forEach((id) => { const el = $(id); el.disabled = !approval; });
  resetRejectButton();
  approve.disabled = !approval || approval.ready === false;
  approve.title = fontBlocked ? "Blocked: Font changed. Click 'Request fresh material review' to generate a new package." : '';
  if (fontBlocked) approve.setAttribute('aria-describedby', 'drawer-message');
  else approve.removeAttribute('aria-describedby');
  $('#fresh-review-shortcut')?.remove();
  if (fontBlocked && $('#request-fresh-material-review')) {
    const shortcut = document.createElement('button');
    shortcut.id = 'fresh-review-shortcut';
    shortcut.className = 'primary';
    shortcut.textContent = 'Go to résumé review';
    shortcut.onclick = () => { setTab('resume'); $('#request-fresh-material-review')?.focus(); };
    approve.before(shortcut);
  }
  const choices=(detail.approvals||[]).filter(a=>['PENDING','HELD'].includes(a.status));
  const old=$('#s5-gate-picker');if(old)old.remove();
  if(choices.length){const label=document.createElement('label');label.id='s5-gate-picker';label.textContent='Approval gate ';const picker=document.createElement('select');picker.setAttribute('aria-label','Approval gate');picker.innerHTML='<option value="">Select exact approval</option>'+choices.map(a=>`<option value="${esc(a.approval_id)}" ${approval?.approval_id===a.approval_id?'selected':''}>${esc(a.type_label||a.gate_kind)} · ${esc(a.approval_id)} · revision ${a.request_revision}</option>`).join('');picker.onchange=()=>{selectedGateId=picker.value;renderApprovalFooter(detail,app);$('#s5-gate-picker select')?.focus();};label.append(picker);$('#drawer-message').before(label);}
  const label = approval?.gate_kind === 'RESUME_PACKAGE' && approval.ready === false
    ? 'Résumé approval blocked' : approval ? `${approval.type_label || approval.approval_type} approval` : '';
  $('#drawer-message').textContent = approval ? `${label} · ${approval.approval_id} / revision ${approval.request_revision}${approval.blockers?.length ? ' — ' + approval.blockers.join(' ') : ''}` : 'No pending approval for this workflow.';
}
function renderOverview(d, app) { const country = d.country || d.destination_country_code || d.target_country || ''; const region = d.region || d.target_country || ''; const profile = d.selected_profile_domain || ''; return `<div class="overview-grid"><div><span class="label">Workflow</span><strong>${esc(d.status || '')}</strong></div><div><span class="label">Next action</span><strong>${esc(nextAction(d, app))}</strong></div><div><span class="label">Country / Region</span><strong>${esc(country ? countryLabel(country) + (region && region !== country ? ` / ${countryLabel(region)}` : '') : 'Not set')}</strong></div><div><span class="label">Selected profile</span><strong>${esc(profile || 'Not selected')}</strong></div><div><span class="label">Base resume</span><strong>${esc(baseResumeStatusText(d))}</strong></div><div><span class="label">Alignment</span><strong>${d.alignment ? esc(d.alignment.aggregate_score || '') : 'Not available'}</strong></div></div>`; }
function nextAction(d, app) { if (d.view_models && d.view_models.next_action) return d.view_models.next_action; return serverNextActionFallback(d, app); }
// Display-only fallback for payloads produced before W9; the shared rule now
// lives server-side (presentation.next_action) and rides in view_models.
function serverNextActionFallback(d, app) { if (app && app.pending_questions && app.pending_questions.length) return 'Answer application question'; if (['NEEDS_INPUT','FAILED'].includes(d.status) && (d.workflow_errors || []).length) { const error = d.workflow_errors[d.workflow_errors.length - 1]; return `Review ${error.stage}: ${error.reason}`; } if (app && app.final_review && app.final_review.submission_ready) return 'Review final application plan'; if ((d.approvals || []).some((a) => ['PENDING','HELD'].includes(a.status))) return 'Resolve approval'; return d.status_detail || d.status || 'Monitor'; }
function renderRequirements(d) { const reqs = (((d || {}).jd_snapshot || {}).requirements) || (((d || {}).jd_snapshot || {}).required_skills) || []; if (!reqs.length) return '<p class="empty-note">No requirement breakdown available yet.</p>'; return `<p class="muted small">Strong: candidate evidence covers the requirement. Partial: some terms match, review the evidence. Missing: available evidence has no match. Unknown: evidence was not supplied or the requirement cannot be evaluated.</p><div class="req-list">${reqs.map((r) => `<div class="req-row"><strong>${esc(typeof r === 'string' ? r : r.text || r)}</strong><span>${esc((r.status || r.kind || 'UNKNOWN').toString())}</span></div>`).join('')}</div>`; }
function claimIssuesHtml(issues) { return (issues || []).length ? `<div class="compact-list">${issues.map((i) => `<div class="compact-row static"><span><strong>${esc(i.status)} · ${esc(i.section || 'Resume')}</strong><small>${esc((i.unsupported_spans || []).join(', ') || 'Claim needs evidence or revision')}</small></span></div>`).join('')}</div>` : ''; }
function coverageLine(matches) {
  if (!matches || !matches.length) return '';
  const weight = { STRONG: 1, PARTIAL: 0.5, ADJACENT: 0.5 };
  const total = matches.length;
  const strong = matches.filter((m) => m.status === 'STRONG').length;
  const partial = matches.filter((m) => weight[m.status] === 0.5).length;
  const pct = Math.round(((strong + 0.5 * partial) / total) * 100);
  return `<p class="muted small">Coverage: <strong>${pct}%</strong> · ${strong}/${total} requirements strongly evidenced${partial ? `, ${partial} partial` : ''}.</p>`;
}
function renderEvidence(d) {
  const issues = (d.claim_issues || []).length ? `<h3>Claims requiring review</h3>${claimIssuesHtml(d.claim_issues)}` : '';
  const matches = d.candidate_matches || [];
  const matchRows = matches.length ? `<h3>Requirement evidence</h3>${coverageLine(matches)}<div class="compact-list">${matches.map((m) => {
    const terms = (m.matched_terms || []);
    const adjacency = m.adjacency_used || '';
    // Requirement text + named terms + rationale carry the meaning; the raw
    // evidence ids stay in the durable store and appear only as short [EV-n]
    // links (full id in the tooltip) that open the Proof panel.
    const chips = terms.length ? `<span class="match-chips">${terms.map((t) => `<code class="match-term">${esc(t)}</code>`).join(' ')}</span>` : '';
    const adjChip = adjacency ? `<span class="adj-chip" title="Matched via adjacent industry (never upgraded to STRONG)">via ${esc(adjacency)}</span>` : '';
    const ids = m.evidence_ids || [];
    const evLinks = ids.length ? `<span class="ev-links">${ids.slice(0, 4).map((id, i) => `<button class="reference ev-link" data-proof-link="${esc(id)}" title="${esc(id)}" data-workflow="${esc(d.workflow_id)}">[EV-${i + 1}] ↗</button>`).join('')}${ids.length > 4 ? `<span class="muted small">+${ids.length - 4} more</span>` : ''}</span>` : '';
    const status = String(m.status || 'NOT_EVALUATED');
    return `<div class="compact-row static"><span><span class="req-status req-${esc(status.toLowerCase())}">${esc(status)}</span> <strong>${esc(m.text || '')}</strong> ${adjChip}<small>${chips}${m.rationale ? `${chips ? '<br>' : ''}${esc(m.rationale)}` : ''}</small></span><em>${evLinks || '<span class="muted small">No evidence linked</span>'}</em></div>`;
  }).join('')}</div>` : '';
  const events = d.audit_log || [];
  const audit = events.length ? `<h3>Agent activity</h3><div class="compact-list">${events.map((e) => `<div class="compact-row static"><span><strong>${esc(e.actor || 'AGENT')}</strong><small>${esc(e.message || '')}</small></span><em>${esc(e.occurred_at || '')}</em></div>`).join('')}</div>` : '';
  return issues || matchRows || audit ? issues + matchRows + audit : '<p class="empty-note">Evidence details appear after matching/tailoring.</p>';
}
function fontSelectorHtml(fonts = {}) {
  const family = fonts.family || 'Calibri';
  const bodyPt = fonts.body_pt || 9.5;
  const sectionPt = fonts.section_pt || 11;
  const namePt = fonts.name_pt || 15;
  return `
    <fieldset class="font-selector" style="border:1px solid #ccc;padding:8px;margin:8px 0;border-radius:4px;">
      <legend>Resume typography</legend>
      <div class="font-row" style="display:flex;gap:12px;align-items:center;flex-wrap:wrap;">
        <label style="font-size:8.5pt;font-weight:bold;">Font family:</label>
        <select id="font-family" style="width:160px;margin-left:4px;">
          <option value="Calibri"${family === 'Calibri' ? ' selected' : ''}>Calibri</option>
          <option value="Arial"${family === 'Arial' ? ' selected' : ''}>Arial</option>
          <option value="Times New Roman"${family === 'Times New Roman' ? ' selected' : ''}>Times New Roman</option>
          <option value="Georgia"${family === 'Georgia' ? ' selected' : ''}>Georgia</option>
          <option value="Verdana"${family === 'Verdana' ? ' selected' : ''}>Verdana</option>
          <option value="Helvetica"${family === 'Helvetica' ? ' selected' : ''}>Helvetica</option>
        </select>
        <label style="font-size:8.5pt;font-weight:bold;margin-left:12px;">Body:</label>
        <select id="font-body-pt" style="width:70px;margin-left:4px;">
          <option value="8"${bodyPt === 8 ? ' selected' : ''}>8 pt</option>
          <option value="8.5"${bodyPt === 8.5 ? ' selected' : ''}>8.5 pt</option>
          <option value="9"${bodyPt === 9 ? ' selected' : ''}>9 pt</option>
          <option value="9.5"${bodyPt === 9.5 ? ' selected' : ''}>9.5 pt</option>
          <option value="10"${bodyPt === 10 ? ' selected' : ''}>10 pt</option>
          <option value="10.5"${bodyPt === 10.5 ? ' selected' : ''}>10.5 pt</option>
          <option value="11"${bodyPt === 11 ? ' selected' : ''}>11 pt</option>
          <option value="12"${bodyPt === 12 ? ' selected' : ''}>12 pt</option>
        </select>
        <label style="font-size:8.5pt;font-weight:bold;margin-left:12px;">Section:</label>
        <select id="font-section-pt" style="width:70px;margin-left:4px;">
          <option value="8"${sectionPt === 8 ? ' selected' : ''}>8 pt</option>
          <option value="8.5"${sectionPt === 8.5 ? ' selected' : ''}>8.5 pt</option>
          <option value="9"${sectionPt === 9 ? ' selected' : ''}>9 pt</option>
          <option value="9.5"${sectionPt === 9.5 ? ' selected' : ''}>9.5 pt</option>
          <option value="10"${sectionPt === 10 ? ' selected' : ''}>10 pt</option>
          <option value="10.5"${sectionPt === 10.5 ? ' selected' : ''}>10.5 pt</option>
          <option value="11"${sectionPt === 11 ? ' selected' : ''}>11 pt</option>
          <option value="12"${sectionPt === 12 ? ' selected' : ''}>12 pt</option>
        </select>
        <label style="font-size:8.5pt;font-weight:bold;margin-left:12px;">Name:</label>
        <select id="font-name-pt" style="width:70px;margin-left:4px;">
          <option value="12"${namePt === 12 ? ' selected' : ''}>12 pt</option>
          <option value="13"${namePt === 13 ? ' selected' : ''}>13 pt</option>
          <option value="14"${namePt === 14 ? ' selected' : ''}>14 pt</option>
          <option value="15"${namePt === 15 ? ' selected' : ''}>15 pt</option>
          <option value="16"${namePt === 16 ? ' selected' : ''}>16 pt</option>
          <option value="18"${namePt === 18 ? ' selected' : ''}>18 pt</option>
          <option value="20"${namePt === 20 ? ' selected' : ''}>20 pt</option>
          <option value="22"${namePt === 22 ? ' selected' : ''}>22 pt</option>
          <option value="24"${namePt === 24 ? ' selected' : ''}>24 pt</option>
        </select>
      </div>
      <p class="muted small" style="margin-top:6px;">Font choices are saved with this draft and become part of the approved revision. Changing fonts creates a new review PDF.</p>
    </fieldset>
  `;
}


function bindResumeTypography(detail) {
  const button = $('#save-font-and-preview');
  if (!button) return;
  ['#font-family','#font-body-pt','#font-section-pt','#font-name-pt'].forEach((selector) => {
    const control = $(selector);
    if (control) control.addEventListener('change', () => { typographyDirty = true; });
  });
  button.onclick = async () => {
    const fonts = {
      ...(detail.fonts?.entry_pt != null ? { entry_pt: detail.fonts.entry_pt } : {}),
      family: $('#font-family').value,
      body_pt: Number($('#font-body-pt').value),
      section_pt: Number($('#font-section-pt').value),
      name_pt: Number($('#font-name-pt').value),
    };
    const id = detail.workflow_id;
    button.disabled = true;
    button.textContent = 'Saving typography…';
    let saved = false;
    try {
      const result = await api('/api/workflows/' + encodeURIComponent(id) + '/font', {
        method: 'POST', body: JSON.stringify({ fonts }),
      });
      saved = true;
      typographyDirty = false;
      button.textContent = 'Preparing review package…';
      await requestFreshMaterialReview(detail, result.render_spec_digest);
    } catch (error) {
      if (saved && button.isConnected && $('#drawer').open) {
        await openDrawer(id, 'resume').catch(() => {});
      }
      toast((saved ? 'Typography saved. Fresh review unavailable: ' : 'Font save failed: ') + error.message);
    } finally {
      button.disabled = false;
      button.textContent = 'Save font & regenerate preview';
    }
  };
}

function closeDrawerForced() { typographyDirty = false; $('#drawer').close(); }
function requestDrawerClose() {
  const drawer = $('#drawer');
  if (!drawer.open || !typographyDirty) { closeDrawerForced(); return; }
  let prompt = document.getElementById('typography-discard-prompt');
  if (!prompt) {
    prompt = document.createElement('dialog');
    prompt.id = 'typography-discard-prompt';
    prompt.className = 'modal confirm-dialog';
    prompt.innerHTML = '<form method="dialog"><h3>Unsaved font changes</h3><p>You have unsaved font changes. Discard?</p><div class="confirm-actions"><button type="button" id="typography-discard">Discard</button><button type="button" id="typography-keep" class="primary">Cancel</button></div></form>';
    document.body.append(prompt);
    prompt.querySelector('#typography-discard').onclick = () => { prompt.close(); closeDrawerForced(); };
    prompt.querySelector('#typography-keep').onclick = () => prompt.close();
  }
  if (!prompt.open) prompt.showModal();
}

function savedDraftLabel(observation) {
  const origin = { model: 'Model rewrite', deterministic: 'Deterministic draft', deterministic_fallback: 'Deterministic fallback' }[observation.draft_origin];
  return origin ? `<p class="muted small">Saved draft · ${esc(origin)}${observation.fallback_reason ? '. ' + esc(observation.fallback_reason) : ''}</p>` : '';
}
function renderResume(d) {
  const obs = d.tailoring_observability || {};
  const review = (d.approvals || []).find(a => a.gate_kind === 'RESUME_PACKAGE' && ['PENDING','HELD'].includes(a.status));
  const packageUrl = review?.context?.extra?.package?.preview_url;
  const packageLink = packageUrl ? `<p><a class="button" href="${esc(packageUrl)}" target="_blank">Review exact package PDF · revision ${esc(review.request_revision)}</a> <span class="muted small">${esc(review.approval_id)}</span></p>` : '';
  const blocked = review?.ready === false ? `<p class="empty-note"><strong>Résumé approval blocked.</strong> ${esc((review.blockers || []).join(' '))}</p>` : '';
  const preview = d.resume_preview_url ? `<p><a class="button" href="${esc(d.resume_preview_url)}" target="_blank">Review preview PDF (current draft, unbound)</a></p>` : '';
  const revision = d.pdf_review_revision ? ` · revision ${d.pdf_review_revision}` : ' · unbound preview';
  const pdfLabel = (d.pdf_review_only ? 'Download review preview — not approved for upload' : 'Download exact approved package PDF') + revision;
  const pdf = d.pdf_url ? `<p><a class="button primary" href="${esc(d.pdf_url)}" target="_blank">${esc(pdfLabel)}</a></p>` : '';
  const stats = Number.isFinite(Number(obs.bullets_considered)) ? `<p class="muted small">${esc(obs.bullets_changed || 0)} bullets rewritten · ${esc(obs.meaningful_jd_aligned_changes || 0)} meaningful JD-aligned rewrites.</p>` : '';
  const fonts = d.fonts || {};
  const fontHtml = d.resume_preview_url ? fontSelectorHtml(fonts) : '';
  const saveBtn = d.resume_preview_url ? `<button type="button" class="primary" id="save-font-and-preview" style="margin-top:8px;">Save font & regenerate preview</button>` : '';
  const region = String(d.region || d.target_country || 'US').toUpperCase();
  const sample = d.workflow_id ? `<p><button class="small" id="template-sample" data-region="${esc(region)}" data-workflow="${esc(d.workflow_id)}">Preview this ${esc(region)} résumé (actual draft)</button> <span class="muted small">Template region is independent of the destination country.</span></p>` : '';
  const experience = (d.resume_diff || []).find(section => section.canonical_kind === 'experience');
  const slots = experience?.entities.flatMap(entity => entity.bullets);
  const edited = slots?.filter(slot => slot.original !== slot.tailored).length;
  const slotStats = slots?.length ? `<p class="muted small">${edited} bullets rewritten · ${slots.length - edited} of ${slots.length} experience bullets kept from your base résumé.</p>` : stats;
  return `${blocked}${packageLink}${fontHtml}${sample}${saveBtn}${preview}${pdf}${slotStats}${savedDraftLabel(obs)}${d.pdf_digest?`<p class="mono small">PDF ${esc(d.pdf_digest)}</p>`:''}${d.pdf_blocker?`<p class="empty-note">${esc(d.pdf_blocker)}</p>`:''}<h3>Diff / changes</h3>${renderResumeDiff(d)}<h3>Alignment</h3>${renderAlignment(d)}`;
}
// W7 (A.2.1): client-side token diff — changed spans in the TAILORED text get
// <mark> (zero backend). Greedy common-prefix/suffix with a word-boundary snap.
function diffHtml(original, tailored) {
  const o = String(original || ''), t = String(tailored || '');
  if (!t.trim()) return '<span class="muted">Removed</span>';
  if (!o.trim()) return '<mark>' + esc(t) + '</mark>';
  if (o === t) return esc(o);
  const oT = o.trim(), tT = t.trim();
  const oi = oT.toLowerCase(), ti = tT.toLowerCase();
  const minLen = Math.min(oi.length, ti.length);
  let start = 0;
  while (start < minLen && oi[start] === ti[start]) start += 1;
  if (start < minLen && start > 0 && /\w/.test(oi[start]) && /\w/.test(oi[start - 1])) {
    while (start > 0 && /\w/.test(oi[start - 1]) && /\w/.test(ti[start - 1])) start -= 1;
  }
  let endO = oi.length, endT = ti.length;
  while (endO > start && endT > start && oi[endO - 1] === ti[endT - 1]) { endO -= 1; endT -= 1; }
  const middleT = tT.slice(start, endT);
  if (!middleT.trim()) return '<mark>' + esc(tT) + '</mark>';
  return esc(tT.slice(0, start)) + '<mark>' + esc(middleT) + '</mark>' + esc(tT.slice(endT));
}
// Operator-corrected nested layout: Level 1 = one box per base-resume section,
// Level 2 = one box per company/role inside experience-like sections,
// Level 3 = Original | Tailored rows. <mark> still highlights changed spans.
function pairRowHtml(row, i) {
  const origHtml = row.original ? esc(row.original) : '<span class="muted">-</span>';
  const tailHtml = row.tailored == null ? '<span class="muted">Not changed</span>' : diffHtml(row.original || '', row.tailored);
  return `<div class="diff-pair"><div class="diff-cell"><span class="cell-label">Original · bullet ${i + 1}</span><span class="cell-text">${origHtml}</span></div><div class="diff-cell"><span class="cell-label">Tailored · bullet ${i + 1}</span><span class="cell-text">${tailHtml}</span></div></div>`;
}
function sectionHeadHtml(name) { return `<button class="diff-section-head" type="button" data-collapse><span class="chev">▾</span><span class="diff-section-title">${esc(name || 'Section')}</span></button>`; }
function termRowsHtml(section) {
  const original = section.original || [], tailored = section.tailored || [];
  const added = tailored.filter((t) => !original.some((o) => String(o).toLowerCase() === String(t).toLowerCase()));
  return `<div class="diff-terms"><p class="muted small">Original terms: ${original.length ? original.map((t) => esc(t)).join(' · ') : '—'}</p>${added.length ? `<p class="small">Added for this role: ${added.map((t) => '<mark>' + esc(t) + '</mark>').join(' ')}</p>` : '<p class="muted small">No term changes.</p>'}</div>`;
}
function renderResumeDiff(d) {
  const sections = Array.isArray(d.resume_diff) ? d.resume_diff : [];
  if (sections.length) {
    return `<div class="resume-diff">${sections.map((s) => {
      const body = Array.isArray(s.entities)
        ? s.entities.map((e) => `<div class="diff-entity"><button class="diff-entity-head" type="button" data-collapse><span class="chev">▾</span><span class="diff-entity-name">${esc(e.entity_name || '')}</span>${e.entity_title ? `<span class="diff-entity-meta">${esc(e.entity_title)}</span>` : ''}${e.entity_dates ? `<span class="diff-entity-meta">${esc(e.entity_dates)}</span>` : ''}</button><div class="diff-entity-body">${(e.bullets || []).map((row, i) => pairRowHtml(row, i)).join('') || '<p class="empty-note">No bullets.</p>'}</div></div>`).join('')
        : Array.isArray(s.original)
          ? termRowsHtml(s)
          : (s.bullets ? s.bullets.map((row, i) => pairRowHtml(row, i)).join('') : `<div class="diff-pair"><div class="diff-cell"><span class="cell-label">Original</span><span class="cell-text">${esc(s.original || '')}</span></div><div class="diff-cell"><span class="cell-label">Tailored</span><span class="cell-text">${s.tailored ? diffHtml(s.original || '', s.tailored) : '<span class="muted">Not changed</span>'}</span></div></div>`);
      return `<section class="diff-section">${sectionHeadHtml(s.section_name)}<div class="diff-section-body">${body || '<p class="empty-note">Nothing in this section.</p>'}</div></section>`;
    }).join('')}</div>`;
  }
  // Fallback: flat bullet lists (payloads without the nested projection).
  const original = d.original_bullets || [], tailored = d.tailored_bullets || [];
  if (!original.length && !tailored.length) return '<p class="empty-note">No tailored resume diff is available yet.</p>';
  let html = '<div class="resume-diff">';
  for (let i = 0; i < Math.max(original.length, tailored.length); i += 1) html += pairRowHtml({ original: original[i] || '', tailored: tailored[i] == null ? '' : tailored[i] }, i);
  return html + '</div>';
}
function renderAlignment(d) { const b = d.alignment_breakdown; if (!b) return '<p class="empty-note">Alignment report is not available yet.</p>'; return `<div class="align-grid"><div class="align-item"><span class="align-item-label">Overall</span><strong class="align-item-value">${esc(b.overall_score == null ? 'N/A' : b.overall_score + '%')}</strong></div><div class="align-item"><span class="align-item-label">Required</span><strong class="align-item-value">${esc(b.required_skills_matched || 'N/A')}</strong></div><div class="align-item"><span class="align-item-label">Preferred</span><strong class="align-item-value">${esc(b.preferred_skills_matched || 'N/A')}</strong></div><div class="align-item"><span class="align-item-label">Responsibilities</span><strong class="align-item-value">${esc(b.responsibility_match || 'N/A')}</strong></div></div>`; }
// W8 (G19): Pipeline view — the agent system made visible. Everything is read
// from GET /api/workflows/:id/pipeline (server-side payload; no client inference).
async function loadPipeline(id) {
  const body = $('#pipeline-body');
  if (!body) return;
  body.innerHTML = '<p class="empty-note">Loading pipeline...</p>';
  const raw = $('#pipeline-raw');
  if (raw) raw.hidden = true;
  try {
    const p = await api('/api/workflows/' + encodeURIComponent(id) + '/pipeline');
    body.innerHTML = renderPipeline(p);
    if (raw && p.ok) { $('#pipeline-raw-json').textContent = JSON.stringify(p, null, 2); raw.hidden = false; }
  } catch (err) { body.innerHTML = `<p class="empty-note">Pipeline unavailable: ${esc(String((err && err.message) || err))}</p>`; }
}
window.loadPipeline = loadPipeline;
function stageChip(s) {
  const glyph = s.gate ? (s.state === 'awaiting you' ? '⏸' : 'Gate') : s.runs > 1 ? `⟳${s.runs}` : s.runs === 1 ? '✓' : '·';
  const cls = s.gate && s.state === 'awaiting you' ? 'awaiting' : s.runs ? 'done' : s.current ? 'current' : '';
  const title = s.gate ? `${s.id} · ${s.state}` : s.runs ? `${s.id} · ${s.state}` : `${s.id} · not reached yet`;
  return `<span class="stage ${cls}" title="${esc(title)}">${s.index + 1} ${esc(s.id)} <b>${glyph}</b></span>`;
}
function invocationRow(v) {
  const mark = v.parsed_ok === false ? 'parse=FAILED' : 'parse=ok';
  const model = v.mode === 'model' ? `${v.provider || ''}${v.model ? '/' + v.model : ''}`.trim() : 'deterministic fallback';
  return `<div class="inv-row"><time>${esc(String(v.occurred_at || '').replace('T', ' ').slice(11, 19))}</time><span class="mono">${esc(v.agent || v.stage || '')}</span><span>${esc(model)}</span><span>${esc(mark)}</span><span class="mono">${v.duration_ms || 0}ms</span><span>${esc(v.error || '')}</span></div>`;
}
function renderPipeline(p) {
  if (!p || !p.ok) return '<p class="empty-note">No pipeline available for this workflow.</p>';
  const stepper = `<div class="stepper" role="list" aria-label="Stage stepper">${(p.stages || []).map(stageChip).join('')}</div>`;
  const gauge = p.alignment && p.alignment.score != null
    ? `<div class="align-gauge"><span class="mono">${Math.round(p.alignment.score)}%</span><span class="align-score-bar"><span class="align-score-fill" style="width:${Math.max(0, Math.min(100, p.alignment.score))}%"></span></span><span class="muted small">floor ${Math.round(p.alignment.floor || 0)}%${p.alignment.below_floor ? ` · <b class="flag-bad">${esc(p.loop_counter.below_floor_badge || 'Below alignment floor — proceed with flags')}</b>` : ''}</span></div>`
    : '<p class="muted small">No alignment score yet.</p>';
  const loops = p.loop_counter || {};
  const inv = p.invocation_summary || {};
  const trace = (p.invocations || []).length
    ? `<h3>Agent trace (this run)</h3><div class="inv-list">${p.invocations.map(invocationRow).join('')}</div>`
    : '<h3>Agent trace (this run)</h3><p class="muted small">No model invocations recorded for this workflow (deterministic paths record a fallback entry when they run).</p>';
  const flags = (p.flags || []).length
    ? `<h3>Claim flags (${p.flags.length})</h3><div class="compact-list">${p.flags.map((f) => `<div class="compact-row static"><span><strong>${esc(f.reason || '')} · ${esc(f.section || '')}</strong><small>${esc(f.span || '')}</small></span></div>`).join('')}</div>`
    : '<h3>Claim flags</h3><p class="muted small">No unsupported-claim flags.</p>';
  const policy = p.policy || {};
  const verdict = p.tailoring || {};
  return `
  <div class="pipeline-head"><h2>${esc(p.company || 'Unknown company')} — ${esc(p.role || '')}</h2><span class="mode-badge mode-${esc(p.mode || 'deterministic')}">MODE: ${esc(String(p.mode || 'deterministic').toUpperCase())}</span>${p.approval_state === 'awaiting' ? '<span class="badge waiting_approval">⏸ awaiting you</span>' : ''}</div>
  ${stepper}
  <div class="pipeline-grid">
    <section class="panel"><h3>Alignment</h3>${gauge}<p class="muted small">ALIGN→TAILOR loop: ${loops.alignment_evaluations || 0} of max ${loops.max_alignment_loops || 2}</p></section>
    <section class="panel"><h3>Tailoring verdict</h3><p>${esc(verdict.verdict || 'Tailoring has not run yet.')}</p>${savedDraftLabel(verdict)}${(verdict.enhanced_keywords || []).length ? `<p class="muted small">ATS-enhanced terms: ${verdict.enhanced_keywords.map((t) => esc(t)).join(', ')}</p>` : ''}</section>
    <section class="panel"><h3>Policy & gates</h3><p class="small">Policy: <strong>${esc(policy.verdict || 'n/a')}</strong></p>${(policy.reasons || []).length ? `<p class="muted small">${policy.reasons.map((r) => esc(r)).join(' · ')}</p>` : ''}<p class="small">JEV: <strong>${esc(policy.jev_decision || 'n/a')}</strong></p><p class="muted small">Invocations: ${inv.total || 0} total · ${inv.model || 0} model · ${inv.deterministic || 0} fallback · ${inv.failed || 0} failed</p></section>
  </div>
  ${trace}
  ${flags}`;
}

// W7 (A.2.3): Proof panel — read-only structured JSON from /api/workflows/:id/proof.
async function loadProofPanel(id) {
  const el = $('#panel-proof'); const sequence = drawerReadSequence;
  const ownsPanel = () => sequence === drawerReadSequence && current && current.workflow_id === id && $('#drawer').open;
  if (!el || !ownsPanel()) return;
  el.innerHTML = '<p class="empty-note">Loading proof...</p>';
  try {
    const proof = await api('/api/workflows/' + encodeURIComponent(id) + '/proof');
    if (ownsPanel()) {el.innerHTML = renderProof(proof)+s5ExactEvidence(proof);if(s5EvidenceTarget){const target=el.querySelector('[data-evidence-id="'+CSS.escape(s5EvidenceTarget)+'"]');if(target){target.tabIndex=-1;target.focus();target.scrollIntoView({block:'nearest'});}else el.insertAdjacentHTML('afterbegin','<p class="empty-note">Exact evidence is unavailable for this workflow.</p>');}}
  } catch (err) { if (ownsPanel()) el.innerHTML = `<p class="empty-note">Proof unavailable: ${esc(String((err && err.message) || err))}</p>`; }
}
function renderProof(proof) {
  if (!proof || !proof.ok) return '<p class="empty-note">No proof available for this workflow.</p>';
  // Same presentation rule as the Evidence tab: the named requirement data is
  // the proof; durable opaque ids are collapsed to a count.
  const structured = { source: proof.source, base_resume: proof.base_resume, extracted: proof.extracted, alignment: proof.alignment };
  const extracted = structured.extracted;
  if (extracted && Array.isArray(extracted.requirements)) extracted.requirements = extracted.requirements.map((r) => ({ requirement: r.text, kind: r.kind, status: r.status, matched_terms: r.matched_terms, matched_via_adjacency: r.adjacency_used || undefined, supporting_evidence_count: (r.evidence_ids || []).length }));
  return `<p class="note">Read-only projection of the durable workflow state. Nothing is fabricated; missing sections stay empty.</p><details class="proof" open><summary>↳ Extracted JSON · source, base version &amp; evidence</summary><pre>${esc(JSON.stringify(structured, null, 2))}</pre></details>${proof.artifact_preview && Array.isArray(proof.artifact_preview.notes) ? `<p class="provenance">↳ ${esc(proof.artifact_preview.notes.join(' '))}</p>` : '<p class="provenance">↳ Pinned base version → CandidateEvidence → claim validation → immutable resume.</p>'}`;
}
function reviewAnswer(value) { if (value && typeof value === 'object') { if (Array.isArray(value)) return value.join(', '); if (value.display != null) return String(value.display); const answer = value.value || value.label || value.answer || value.text || value.name; return typeof answer === 'string' ? answer : 'Needs confirmation'; } return value == null ? '' : String(value); }
function renderDestinationVerification(app) {
  const inspection = app.destination_inspection || {};
  const blockers = app.application_blockers || [];
  const latest = (app.session_events || []).at(-1)?.message || '';
  const pastBlock = !blockers.length && latest.startsWith('BLOCKED — Application blocked:')
    ? `<p class="small">${esc(latest.slice('BLOCKED — '.length))}</p>` : '';
  const html = blockers.length
    ? `<ul class="small" aria-label="Application blockers">` + blockers.map(reason => `<li>${esc(reason)}</li>`).join('') + '</ul>'
    : '';
  const button = app.destination_verification_available
    ? `<button type="button" class="small" data-verify-destination="${esc(app.workflow_id)}">${inspection.url ? 'Verify application destination again' : 'Verify application destination'}</button><p class="small" data-verification-result role="status"></p>`
    : '';
  const questions = inspection.questions || [];
  const fields = questions.length ? `<h4>Form questions observed (read-only)</h4><ul>${questions.map(field => `<li>${esc(field.label)}${field.required ? ' (required)' : ''}</li>`).join('')}</ul>` : '';
  return `<section class="panel"><h3>Application destination</h3>${inspection.url ? '<p>Destination verified</p>' : ''}${html}${pastBlock}${button}${fields}</section>`;
}
async function verifyDestination(button) {
  button.disabled = true;
  const workflowId = button.dataset.verifyDestination;
  const status = button.parentElement.querySelector('[data-verification-result]');
  status.textContent = 'Checking the saved posting and its public form…';
  try {
    await api('/api/workflows/' + encodeURIComponent(workflowId) + '/verify-application-destination', {
      method: 'POST', body: '{}'
    });
    await openDrawer(workflowId, 'application');
    await loadWorkflows();
  } catch (err) {
    status.textContent = 'Destination verification failed. ' + err.message;
  } finally {
    button.disabled = false;
  }
}
function s4LegacyApplication(app) { if (!app || !app.ok) return '<p class="empty-note">Application preparation has not started.</p>'; const review = app.final_review; const needs = app.pending_questions || []; let html = s5Outcome(app) + renderDestinationVerification(app) + renderSessionPanel(app); if (needs.length) { html += `<h3>Answer to continue</h3><p class="muted small">The session pauses here until these are answered — right here, or from Needs Input / Telegram. Saving auto-resumes the session.</p>${needs.map(renderInlineQuestion).join('')}`; } if (review) { const confirmed = (review.questions || []).every((q) => !q.required || (reviewAnswer(q.value) && reviewAnswer(q.value) !== 'Needs confirmation')); html += `<h3>Final application review</h3>${(app.final_readiness||[]).map(b=>`<p class="empty-note">${esc(b)}</p>`).join('')}<div class="plan-card"><strong>Plan v${esc(review.plan_version)}</strong><span class="mono">${esc(shortDigest(review.plan_digest))}</span><p>${esc(review.application_url || '')}</p>${review.country ? `<p class="muted small">Country: ${esc(countryLabel(review.country))}</p>` : ''}<div>${(review.questions || []).map((q) => `<div class="answer-row"><span>${esc(q.label)}</span><strong>${esc(reviewAnswer(q.value))}</strong><em>${esc(q.source || '')}</em></div>`).join('')}</div><button class="primary" data-submit-plan="${esc(review.plan_id)}" ${review.submission_ready && confirmed && !(app.final_readiness||[]).length ? '' : 'disabled'}>Request APPLICATION_SUBMIT approval</button></div>`; } else if (!needs.length && app.stop_reason && !app.session_events) { const reason = app.stop_reason || ''; const stage = app.current_stage || ''; html += `<p class="empty-note">No application plan yet. A plan is created after browser preparation reaches final review.${app.workflow_status ? ` Current status: ${esc(app.workflow_status)}${stage ? ` at ${esc(stage)}` : ''}.` : ''}${reason ? ` Stop reason: ${esc(reason)}` : ''}</p>`; } return html; }
// W11: the durable session tape + takeover banner (plan 10 §2.3/§2.4).
function s6LegacySessionTape(app) { const events = app.session_events || []; if (!events.length && !app.go_apply_available) return ''; const state = app.session_state || ''; const badges = { APPLY_QUEUED: 'running', APPLY_RUNNING: 'running', WAITING_OTP: 'waiting', TAKEOVER: 'waiting', NEEDS_INPUT: 'waiting', READY_FOR_FINAL_REVIEW: 'ready', BLOCKED: 'blocked', FAILED: 'blocked' }; let html = `<h3>Live session ${state ? `<span class="badge ${esc(badges[state] || 'info')}" style="margin-left:6px">${esc(state)}</span>` : ''}</h3>`; if (events.length) { html += `<div class="session-tape">${events.map((e) => `<div class="tape-line"><time>${esc(String(e.occurred_at || '').replace('T', ' ').slice(11, 19))}</time><span class="tape-${esc(e.badge || 'info')}">${esc(e.message)}</span></div>`).join('')}</div>`; } else if (app.go_apply_available) { html += '<p class="muted small">No session yet — Go Apply starts a headed browser that fills known answers from your vault and stops honestly where it needs you.</p>'; } if (app.go_apply_available && state !== 'APPLY_QUEUED' && state !== 'APPLY_RUNNING') { html += `<p style="margin-top:8px"><button class="primary" data-go-apply="${esc(app.workflow_id)}">▶ Go Apply</button></p>`; } if (app.takeover_available) { html += `<div class="takeover-banner"><strong>⏸ Takeover ${state === 'TAKEOVER' ? '— you have the wheel' : '— verification step'}</strong><p>${state === 'TAKEOVER' ? 'The agent is fully stopped — no clicks, no timers — until you click Resume. Finish the step in the opened browser window; Resume re-observes the page and continues from wherever you left it.' : 'The site is waiting for a verification code — the Gmail OTP lookup handles it when enabled; otherwise finish it in the browser window and Resume.'}</p><div class="manual-actions"><button class="primary small" data-go-apply-resume="${esc(app.workflow_id)}">Resume agent</button><button class="small" data-manual="${esc(app.workflow_id)}" data-action="APPLIED">I'll apply on my own</button><button class="small" data-manual="${esc(app.workflow_id)}" data-action="SAVED">Come back later</button><button class="small danger" data-manual="${esc(app.workflow_id)}" data-action="IGNORED">Archive</button></div></div>`; } return html; }
// W11 (T8): the same durable question, answered inline under the tape.
function renderInlineQuestion(q) { return `<div class="question-card"><header><strong>${esc(q.question || 'Question')}</strong><span>${esc(q.control || '')}</span></header>${controlForQuestion(q)}${saveFutureControl(q)}<button class="primary" data-answer="${esc(q.question_id)}" data-workflow="${esc(q.workflow_id || app_workflow_id())}" data-key="${esc(q.canonical_key || '')}">Save answer</button></div>`; }
// W18 ('answered once, forever'): one policy-aware save control, shared by the
// drawer inline card and the Needs Input card. The server projects save_policy
// with every question (answer_resolver.reusable_answer_policy) — the UI never
// guesses which keys are sensitive: default-checked where safe, unchecked +
// note for sensitive keys; demographics are explicit, unchecked opt-in.
function mappingControl(q) { const choices = q.mapping_choices || []; if (!choices.length) return ''; return `<label class="save-future">Question type (optional; confirm for future matching)<select data-map="${esc(q.question_id)}"><option value="">Application-only / unclassified</option>${choices.map(c => `<option value="${esc(c.key)}">${esc(c.label)}</option>`).join('')}</select></label>`; }
// G3 (Astra): the advisory DeepSeek suggestion on a mismatch card — a
// suggestion ONLY. "Select this option" pre-fills the card's own dropdown for
// review; nothing is saved or applied until the human presses Save answer.
function suggestionControl(q) {
  if (q.reason !== 'option_mismatch') return '';
  const s = q.llm_suggestion;
  if (s && s.proposed_exact_option) {
    return `<div class="batch-bar llm-suggestion"><strong>Suggested (model — not a portal fact): ${esc(s.proposed_exact_option)}</strong><span class="muted small">${esc(String(s.provider || 'llm'))}${s.model ? ' · ' + esc(s.model) : ''}${s.reasoning ? ' — ' + esc(s.reasoning) : ''}</span><p class="muted small">A model suggestion to review: it never saves, never applies, and is never reusable on its own. Select it below and press Save answer to commit your own choice.</p><div class="manual-actions"><button type="button" class="small primary" data-use-suggestion="${esc(q.question_id)}" data-option="${esc(s.proposed_exact_option)}">Select this option</button><button type="button" class="small" data-dismiss-suggestion="${esc(q.question_id)}">Not right</button></div></div>`;
  }
  if (!q.suggestion_available) return '';
  return `<div class="batch-bar llm-suggest-row"><button type="button" class="small" data-suggest="${esc(q.question_id)}">Suggest an option (DeepSeek)</button><span class="muted small">Asks the configured model for the closest displayed option — review and Save yourself; nothing is applied on its own.</span></div>`;
}
function mismatchControl(q) {
  if (!['option_mismatch', 'validation_error'].includes(q.reason)) return '';
  const expected = q.expected_answer == null ? 'No approved value recorded' : String(q.expected_answer);
  return suggestionControl(q) + `<div class="batch-bar"><strong>${q.reason === 'option_mismatch' ? 'Approved answer did not match' : 'The page rejected'} this ${esc(q.control || 'field')}</strong><span class="muted small">${esc(q.company || q.ats || 'This employer')} · previous value: ${esc(expected)} (${esc(q.expected_source || 'approved answer')})</span>${q.validation_message ? `<p class="muted small">On-page validation: ${esc(q.validation_message)}</p>` : ''}<p class="muted small">${q.reason === 'option_mismatch' ? 'Choose an exact option shown by this form. ' : 'Correct the answer using the page error above. '}${q.options_complete === false ? 'The observed list may be incomplete; use the headed browser and Resume application to refresh it.' : 'The options below were observed on the page.'}</p>${q.options_complete === false ? `<button type="button" class="small" data-go-apply-resume="${esc(q.workflow_id || app_workflow_id())}">Refresh options / Resume application</button>` : ''}</div><input type="hidden" data-options-hash="${esc(q.question_id)}" value="${esc(q.options_hash || '')}">`;
}
function saveFutureControl(q) {
  const p = q.save_policy || { allow_save: true, default_save: false, sensitive: false, note: '' };
  if (!p.allow_save) return mismatchControl(q) + mappingControl(q) + `<p class="muted small save-future">${esc(p.note || 'This answer is never saved for reuse.')}</p>`;
  return mismatchControl(q) + mappingControl(q) + `<label class="save-future"><input type="checkbox" data-save="${esc(q.question_id)}"${p.default_save ? ' checked' : ''}> Save as reusable answer</label>${p.note ? `<p class="muted small save-future-note">${esc(p.note)}</p>` : ''}`;
}
function app_workflow_id() { return (currentApplication && currentApplication.workflow_id) || (current && current.workflow_id) || ''; }
function shortDigest(d) { return d ? d.slice(0, 12) + '...' + d.slice(-6) : ''; }
function renderAudit(d) { const log = d.audit_log || []; if (log.length) return log.map((e) => `<li><time>${esc(e.occurred_at || '')}</time><div><strong>${esc(e.actor || 'AGENT')}</strong><p>${esc(e.message || '')}</p></div></li>`).join(''); const trail = d.audit_trail || []; return trail.length ? trail.map((line) => `<li><div class="mono small">${esc(line)}</div></li>`).join('') : '<li><div class="muted">No activity recorded yet.</div></li>'; }
let selectedGateId='';
function pendingApproval() { const rows=((current && current.approvals)||[]).filter(a=>['PENDING','HELD'].includes(a.status)); return rows.find(a=>a.approval_id===selectedGateId) || (rows.length===1?rows[0]:null); }
// W7 (A.2.6): proper tablist semantics — role=tab wiring lives in index.html;
// roving tabindex + arrow/Home/End keyboard support per doc 05 §5.3.
function setTab(name) { $$('[data-tab]').forEach((b) => { const active = b.dataset.tab === name; b.setAttribute('aria-selected', String(active)); b.tabIndex = active ? 0 : -1; const panel = $('#panel-' + b.dataset.tab); if (panel) panel.hidden = !active; }); if (name === 'proof' && current && current.workflow_id) loadProofPanel(current.workflow_id); if(name==='pipeline'&&current?.workflow_id)loadDrawerPipeline(current.workflow_id); }
function tabKeydown(e) {
  const tabs = $$('[data-tab]'); const i = tabs.indexOf(document.activeElement);
  if (i < 0) return;
  let next;
  if (e.key === 'ArrowRight') next = (i + 1) % tabs.length;
  else if (e.key === 'ArrowLeft') next = (i + tabs.length - 1) % tabs.length;
  else if (e.key === 'Home') next = 0;
  else if (e.key === 'End') next = tabs.length - 1;
  if (next === undefined) return;
  e.preventDefault(); setTab(tabs[next].dataset.tab); tabs[next].focus();
}
let deciding = false;
async function decide(action) { if (deciding) return; const approval = pendingApproval(); if (!approval) return; deciding = true; ['#approve', '#reject', '#regenerate'].forEach((id) => { const el = $(id); if (el) el.disabled = true; }); try { const result = await api('/api/approvals/' + encodeURIComponent(approval.approval_id) + '/resolve', { method: 'POST', body: JSON.stringify({ action, request_revision: approval.request_revision }) }); const exec = result.application_execution; if (exec && exec.stale) toast(exec.reason || 'Plan changed; review the latest plan.'); else if (exec) toast(exec.status === 'DRY_RUN' ? 'Dry run completed - application was not externally submitted.' : (exec.status || exec.reason || 'Submitted')); else toast(((result.resolution && result.resolution.status) || 'Decision recorded')); const wfId = result.workflow_id || approval.workflow_id || current.workflow_id; await openDrawer(wfId); await loadWorkflows(); } catch (err) { toast(classifyDecisionError(err).toast); if (current) renderDrawerPanels(current, currentApplication); } finally { deciding = false; } }

async function loadApplications() {
  const hadRows = workflows.some((w) => !w.is_job);
  let ok = true;
  try { ok = (await loadWorkflows()) !== false; }
  catch (err) { ok = false; } // loadWorkflows normally reports its own read error.
  const rows = workflows.filter((w) => !w.is_job);
  const stale = !ok && hadRows && rows.length > 0;
  const panel = $('#view-applications');
  let warning = panel ? panel.querySelector('#applications-read-error') : null;
  if (!ok) {
    if (!warning) {
      warning = document.createElement('div');
      warning.id = 'applications-read-error';
      warning.className = 'read-state error';
      warning.setAttribute('role', 'alert');
      const heading = panel.querySelector('.heading');
      if (heading) heading.after(warning); else panel.prepend(warning);
    }
    warning.hidden = false;
    warning.innerHTML = stale
      ? '<strong>Failed to load applications. Showing cached data.</strong> These rows may be outdated. <button type="button" id="applications-retry">Retry</button>'
      : '<strong>Failed to load applications.</strong> No cached rows are available. <button type="button" id="applications-retry">Retry</button>';
    warning.querySelector('#applications-retry').onclick = () => loadApplications();
  } else if (warning) { warning.hidden = true; warning.innerHTML = ''; }
  const manualLabel = (v) => v ? statusLabel(v) : 'Not tracked';
  const outcomeCell = (r) => r.verified_external ? '<span class="badge verified" title="Confirmed by an independent receipt">Verified external submission</span>' : '<span class="muted">No verified submission</span>';
  const statusCellHtml = (r) => `${stale ? '<span class="badge stale" title="Cached during a failed refresh">Stale</span> ' : ''}<span class="badge ${esc(String(r.status || '').toLowerCase())}">${esc(r.status_detail || statusLabel(r.status) || '')}</span>`;
  $('#applications-body').innerHTML = rows.length ? `<div class="table-wrap${stale ? ' is-stale' : ''}"><table><thead><tr><th>Role</th><th>Company</th><th>Workflow</th><th>Manual tracking</th><th>Session</th><th>Outcome / proof</th><th>Actions</th></tr></thead><tbody>${rows.map((r) => { const id = esc(r.id || r.workflow_id); return `<tr><td>${esc(r.role)}</td><td>${esc(r.company)}</td><td>${statusCellHtml(r)}</td><td class="small">${esc(manualLabel(r.manual_tracking))}</td><td>${sessionChipHtml(r.session_state)}</td><td>${outcomeCell(r)}</td><td class="row-actions"><button data-open="${id}" aria-label="Open application ${esc(r.company || r.role || id)}">Open</button>${r.pdf_url ? ` <a href="${esc(r.pdf_url)}" target="_blank" rel="noopener" aria-label="${r.pdf_review_only ? 'Review PDF, not approved for upload' : 'Download approved PDF'} for ${esc(r.company || r.role || id)}">${r.pdf_review_only ? 'Review PDF' : 'PDF'}</a>` : ''}</td></tr>`; }).join('')}</tbody></table></div>` : (ok ? '<p class="empty-note">No applications yet.</p>' : '<p class="read-state error" role="alert">Applications could not be loaded. Use Retry above.</p>');
}
async function loadApprovals() { const data = await api('/api/approvals'); const rows = data.approvals || []; const pending = rows.filter((a) => ['PENDING','HELD'].includes(a.status)); const history = rows.filter((a) => !['PENDING','HELD'].includes(a.status)); const approvalContext = (a) => { const bits = []; if (a.country) bits.push(countryLabel(a.country)); if (a.selected_profile_domain) bits.push(a.selected_profile_domain); return bits.length ? `<p class="muted small">${esc(bits.join(' / '))}</p>` : ''; };
const card = (a) => `<article class="approval-card"><header><strong>${esc(a.type_label)}</strong><span class="badge ${esc(String(a.status || '').toLowerCase())}">${esc(a.status)}</span></header><p>${esc(a.company || 'Unknown company')} - ${esc(a.role || '')}</p><button data-open="${esc(a.workflow_id)}">Open workflow</button>${approvalContext(a)}<p class="mono small">${esc(a.approval_id)} · revision ${a.request_revision}<br>${esc(a.requested_action)}<br>${esc(shortDigest(a.artifact_digest))}</p>${(a.blockers||[]).map(b=>`<p class="empty-note">${esc(b)}</p>`).join('')}${a.context?.extra?.package?.preview_url?`<a class="button" href="${esc(a.context.extra.package.preview_url)}" target="_blank">Review exact package PDF</a><p class="mono small">PDF ${esc(a.context.extra.package.pdf_digest)}</p>`:''}${['PENDING','HELD'].includes(a.status) ? `<button data-approval="${esc(a.approval_id)}" data-action="APPROVE" data-rev="${a.request_revision}" class="primary" ${a.ready===false?'disabled':''}>${a.approval_type === 'APPLICATION_SUBMIT' ? 'Approve & Submit' : 'Approve'}</button><button data-approval="${esc(a.approval_id)}" data-action="HOLD" data-rev="${a.request_revision}">Hold</button><button data-approval="${esc(a.approval_id)}" data-action="REJECT" data-rev="${a.request_revision}" class="danger">Reject</button>` : ''}</article>`; $('#approvals-body').innerHTML = `<section class="panel"><h2>Pending</h2>${pending.length ? pending.map(card).join('') : '<p class="empty-note">No pending approvals.</p>'}</section><section class="panel secondary"><h2>History</h2>${history.length ? history.map(card).join('') : '<p class="empty-note">No resolved approvals yet.</p>'}</section>`; await refreshCounts(); }
function renderNeedsQuestion(q) { const header = `<header><strong>${esc(q.company || 'Unknown company')} - ${esc(q.role || '')}</strong><span>${esc(q.status)}</span></header>`; const country = q.country ? `<p class="muted small">${esc(countryLabel(q.country))}${q.region && q.region !== q.country ? ' / ' + esc(countryLabel(q.region)) : ''}</p>` : ''; if (q.kind === 'workflow_attention') { const manual = !!q.stop_kind; const actions = manual ? `<div class="manual-actions"><span class="muted small">Handle it manually:</span><button data-manual="${esc(q.workflow_id)}" data-action="APPLIED" class="small primary">I'll apply on my own</button><button data-manual="${esc(q.workflow_id)}" data-action="SAVED" class="small">Come back later</button><button data-manual="${esc(q.workflow_id)}" data-action="IGNORED" class="small danger">Archive</button></div><p class="muted small">Applying on my own moves the row to Applied on the grid · Come back later pauses it (Needs Input clears, return anytime) · Archive parks it under Archived on the grid. Every action is written to the audit trail as a user decision.</p>` : `<p class="muted small">This stop needs a code-level review before the workflow can continue — no manual shortcut is offered.</p>`; return `<article class="question-card">${header}${country}<p><b>${esc(q.question)}</b></p><p class="muted">${esc(q.reason || 'Review this workflow.')}</p>${claimIssuesHtml(q.claim_issues)}<div class="attention-actions"><button data-open="${esc(q.workflow_id)}">Open workflow</button>${actions}</div></article>`; } const grouped = (q.batch_count || 0) > 1; const batchBar = grouped ? `<div class="batch-bar"><span class="muted">${esc(q.batch_count)} questions in one session for this application</span><button class="primary" data-answer-batch="1" data-workflow="${esc(q.workflow_id)}">Save All</button></div>` : ''; return `<article class="question-card">${header}${country}${batchBar}<p><b>Question:</b> ${esc(q.question)}</p><p class="muted">Reason: ${esc(q.reason || 'No approved reusable answer exists.')}</p>${controlForQuestion(q)}${saveFutureControl(q)}<button class="primary" data-answer="${esc(q.question_id)}" data-workflow="${esc(q.workflow_id)}" data-key="${esc(q.canonical_key)}" data-options-hash="${esc(q.options_hash || '')}">Save answer</button></article>`; }
// W7 follow-up: "Handle manually" on a stopped workflow — a durable user
// decision (status + audit event), not a fake fix. APPLIED = applied on my own,
// SAVED = come back later, IGNORED = archive. The card leaves Needs Input
// because the workflow status no longer matches.
async function handleManually(workflowId, action) {
  const res = await api('/api/workflows/' + encodeURIComponent(workflowId) + '/status', { method: 'PATCH', body: JSON.stringify({ status: action, actor: 'ui', note: 'handled manually from Needs Input' }) });
  if (res && res.success) {
    const messages = { APPLIED: 'Marked as Applied — you are applying on your own.', SAVED: 'Paused: the record stays on the grid; return to it anytime.', IGNORED: 'Archived: parked under Archived on the grid.', CANCELLED: 'Withdrawn.' };
    toast(messages[action] || 'Status updated');
    await loadNeeds();
  } else {
    toast('Could not update status: ' + ((res && res.error) || 'unknown error'));
  }
}
async function loadNeeds() { const data = await api('/api/needs-input'); $('#needs-body').innerHTML = data.questions.length ? data.questions.map(renderNeedsQuestion).join('') : '<p class="empty-note">No input required.</p>'; await restoreQuestionDrafts(data.questions.filter(q => q.kind === 'application_question')); await refreshCounts(); }
// S4.2: the questions an operator is looking at for this application, read from
// the cards rendered on screen. Each entry is {question_id, options_hash} as
// captured at render time; no click-time refetch can add a later question.
function snapshotBatchFor(btn) {
  const wf = btn.dataset.workflow;
  const cards = Array.from(document.querySelectorAll('#needs-body .question-card'));
  const batch = [];
  for (const card of cards) {
    const el = card.querySelector('[data-answer]');
    if (!el || el.dataset.workflow !== wf) continue;
    batch.push({ question_id: el.dataset.answer, workflow_id: wf, options_hash: el.dataset.optionsHash || '', canonical_key: el.dataset.key || '' });
  }
  return batch;
}
async function answerBatch(batch) {
  const answers = {};
  const questions = {};
  for (const q of batch) {
    const card = Array.from($$('#needs-body .question-card')).find(c => c.querySelector(`[data-value="${CSS.escape(q.question_id)}"]`));
    const save = card && card.querySelector(`[data-save="${CSS.escape(q.question_id)}"]`);
    const mapping = card && card.querySelector(`[data-map="${CSS.escape(q.question_id)}"]`);
    answers[q.question_id] = {
      value: readTypedValue(q.question_id),
      save_for_future_use: !!(save && save.checked), canonical_key: mapping ? mapping.value : (q.canonical_key || ''),
      options_hash: q.options_hash || '',
    };
    questions[q.question_id] = q.options_hash || '';
  }
  // S4.2: submit the snapshot captured at render time; never a click-time refetch.
  const workflowId = batch[0].workflow_id;
  const snapshot = { questions };
  const result = await api('/api/needs-input/answer-batch', { method: 'POST', body: JSON.stringify({ answers, workflow_id: workflowId, snapshot }) });
  const failures = Object.values(result.results || {}).filter(r => r.status !== 200 || !r.ok);
  if (failures.length) toast(`${failures.length} answer(s) need review: ${failures[0].error || 'available options changed'}`);
  else if (result.pending_questions) toast(`Saved. ${result.pending_questions} question(s) still pending.`);
  else if (result.preparation_queued) toast('Saved. Preparing your application...'); else toast('Saved.');
  await loadNeeds(); return result;
}
function controlForQuestion(q) {
  const opts = (q.options || []).map(o => typeof o === 'object' && o !== null ? (o.label || o.value || '') : o).filter(Boolean);
  if (q.control === 'checkbox' && !opts.length) opts.push('Yes', 'No');
  const qid = esc(q.question_id);
  if (opts.length && ['radio', 'checkbox', 'multiselect', 'listbox'].includes(q.control)) {
    const multi = q.control === 'multiselect' || q.control === 'listbox' || (q.control === 'checkbox' && opts.length > 1);
    const type = multi ? 'checkbox' : 'radio';
    const name = `q-${qid}`;
    return `<fieldset class="typed-choice" data-typed="${qid}" data-multi="${multi ? '1' : '0'}"><legend class="muted small">${multi ? 'Select all that apply' : 'Choose one'}</legend>${opts.map((o, i) => `<label class="typed-option"><input type="${type}" name="${name}" value="${esc(o)}" data-value="${qid}" data-typed-option="${i}"> ${esc(o)}</label>`).join('')}</fieldset>`;
  }
  if (opts.length) {
    return `<select data-value="${qid}" required><option value="">Choose an answer</option>${opts.map(o => `<option value="${esc(o)}">${esc(o)}</option>`).join('')}</select>`;
  }
  if (['option_mismatch', 'validation_error'].includes(q.reason) && ['combobox', 'select', 'listbox', 'radio', 'multiselect'].includes(q.control)) {
    return `<p class="muted small">No complete choice was captured; refresh options or take over the headed browser.</p>`;
  }
  if (q.reason === 'validation_error' && q.expected_answer != null && ['textbox', 'textarea'].includes(q.control)) {
    return `<textarea data-value="${qid}" rows="4" required>${esc(String(q.expected_answer))}</textarea><p class="muted small">Previous answer — edit to address the page validation error.</p>`;
  }
  const draft = String(q.llm_draft || '').trim();
  if (draft) return `<textarea data-value="${qid}" rows="4" required>${esc(draft)}</textarea><p class="muted small llm-draft-note">Drafted for you from your own evidence (llm_draft) — edit before saving; nothing is sent until you do.</p>`;
  if (q.control === 'textarea') return `<textarea data-value="${qid}" rows="4" required placeholder="Answer"></textarea>`;
  return `<input data-value="${qid}" type="text" placeholder="Answer" required>`;
}
// S4.1: read the typed value from the control, never the first [data-value] match.
function readTypedValue(qid) {
  const choices = Array.from(document.querySelectorAll(`[data-typed="${CSS.escape(qid)}"] input[data-value="${CSS.escape(qid)}"]`));
  if (choices.length) {
    const checked = choices.filter(c => c.checked).map(c => c.value);
    const multi = (document.querySelector(`[data-typed="${CSS.escape(qid)}"]`) || {}).dataset?.multi === '1';
    return multi ? checked : (checked[0] ?? '');
  }
  const el = document.querySelector(`[data-value="${CSS.escape(qid)}"]`);
  if (!el) return '';
  if (el.tagName === 'SELECT' && el.multiple) return Array.from(el.selectedOptions).map(o => o.value);
  return el.value;
}
async function saveQuestionDraft(qid) {
  const card = document.querySelector(`[data-answer="${CSS.escape(qid)}"]`);
  const workflowId = card ? card.dataset.workflow : '';
  if (!workflowId) return;
  const value = readTypedValue(qid);
  if (value === '' || (Array.isArray(value) && !value.length)) return;
  const res = await api('/api/needs-input/' + encodeURIComponent(qid) + '/draft', { method: 'POST', body: JSON.stringify({ value, workflow_id: workflowId }) });
  if (res && res.ok === false) toast('Draft not saved: ' + (res.error || 'check the value'));
}
async function restoreQuestionDrafts(questions) {
  for (const q of questions) {
    let res;
    try { res = await api('/api/needs-input/' + encodeURIComponent(q.question_id) + '/draft?workflow_id=' + encodeURIComponent(q.workflow_id)); } catch (_) { continue; }
    const draft = res && res.draft;
    if (!draft) continue;
    const card = document.querySelector(`[data-answer="${CSS.escape(q.question_id)}"]`)?.closest('.question-card');
    if (!card) continue;
    if (draft.stale) { const note = document.createElement('p'); note.className = 'muted small'; note.textContent = 'Options changed since your draft; choose again.'; card.appendChild(note); continue; }
    const v = draft.value;
    const choices = card.querySelectorAll(`[data-typed="${CSS.escape(q.question_id)}"] input[data-value="${CSS.escape(q.question_id)}"]`);
    if (choices.length) { const set = new Set(Array.isArray(v) ? v : [v]); choices.forEach(c => { c.checked = set.has(c.value); }); continue; }
    const el = card.querySelector(`[data-value="${CSS.escape(q.question_id)}"]`);
    if (!el) continue;
    if (el.tagName === 'SELECT' && el.multiple) Array.from(el.options).forEach(o => { o.selected = (Array.isArray(v) ? v : []).includes(o.value); });
    else if (typeof v === 'string') el.value = v;
  }
}
let healthRequest;
function refreshHealth() {
  if (!healthRequest) {
    healthRequest = api('/api/health').then(health => {
      $('#health-dot').textContent = health.ok ? 'healthy' : 'check';
      return health;
    }).catch(error => {
      $('#health-dot').textContent = 'unavailable';
      throw error;
    }).finally(() => { healthRequest = null; });
  }
  return healthRequest;
}

async function loadSettings() {
  const h = await refreshHealth(); const caps = await api('/api/capabilities');
  let du = null; try { du = await api('/api/daily-use'); } catch (err) { /* strip degrades to "unavailable" */ }
  const llm = caps.llm || {}; const llmEnabled = !!(llm.enabled);
  // W7 (G23 / audit A.4): the toggle is disabled-with-reason when the LLM is
  // unavailable — UE-1 requires the state + the reason to be visible.
  const toggleReason = llmEnabled
    ? '<p class="muted">ON changes bullets to better match the JD when facts remain supported. Unsupported facts still block.</p>'
    : `<p class="muted">Unavailable: ATS keyword boost only applies in model mode. ${esc(String(llm.reason || 'LLM tailoring is not configured (deterministic fallback).'))}</p>`;
  const rt = caps.agent_runtime || {};
  const runtimeHtml = `<article class="panel"><h2>Agent runtime</h2><div class="runtime-grid">
  <div><span class="label">Provider / model</span><strong>${esc(rt.provider || '—')}${rt.model ? ' / ' + esc(rt.model) : ''}</strong></div>
  <div><span class="label">Mode</span><strong>${esc(rt.mode || 'deterministic')}</strong></div>
  <div><span class="label">Min JD alignment (floor)</span><strong class="mono">${rt.min_jd_alignment != null ? Math.round(Number(rt.min_jd_alignment) * 100) + '%' : '—'}</strong></div>
  <div><span class="label">Max ALIGN→TAILOR loops</span><strong class="mono">${rt.max_alignment_loops != null ? esc(rt.max_alignment_loops) : '—'}</strong></div>
  <div><span class="label">Choice resolver (GCE_CHOICE_RESOLVER)</span><strong>${rt.choice_resolver ? 'ON' : 'OFF'}</strong></div>
  <div><span class="label">Native gate interrupts (GCE_INTERRUPTS)</span><strong>${rt.interrupts ? 'ON' : 'OFF'}</strong></div>
  <div><span class="label">Prompt logging (${esc((rt.prompt_logging || {}).env || '')})</span><strong>${esc((rt.prompt_logging || {}).level || 'unavailable')}</strong></div>
  </div><p class="muted small">Runtime values are read from the environment and durable settings; the UI never edits .env. Configured invocation log: ${esc((rt.prompt_logging || {}).file || 'unavailable')}. Workflow Pipeline may also show recorded invocation details.</p></article>`;
  const dailyUseHtml = du ? `<article class="panel"><h2>Daily-use gate <span class="muted small" style="margin-left:auto;font-weight:400">v0.7 entry · plan 11 §5</span></h2><div class="dailyuse-strip"><span class="tag${du.gate_met ? ' ok' : ''}">${esc(du.gate_met ? 'GATE MET' : du.days_used + ' / ' + du.target_days + ' days')}</span><span class="empty-note">${esc(du.gate_met ? '28 distinct days recorded — plan 13 §6.1 criterion 1 satisfied' : du.days_needed + ' more day(s) needed · first ' + (du.first || '—') + ' · streak ' + du.current_streak + ' (longest ' + du.longest_streak + ')' + (du.earliest_met_if_daily ? ' · earliest if used daily from first: ' + du.earliest_met_if_daily : ''))}</span></div><p class="muted small">A day counts when you open this UI or send an authorized Telegram command — worker and scheduler activity never counts. Attest days from before the tracker with <code>python -m src.workflow.daily_use --mark YYYY-MM-DD</code>.</p></article>` : '<article class="panel"><h2>Daily-use gate</h2><p class="empty-note">Daily-use status unavailable.</p></article>';
  const templatePanel = $('#gce-template-admin');
  $('#settings-body').innerHTML = `${runtimeHtml}${dailyUseHtml}<article class="panel"><h2>ATS keyword boost</h2><label class="switch-row"><input id="ats-toggle" type="checkbox" ${caps.ats_mode ? 'checked' : ''}${llmEnabled ? '' : ' disabled aria-disabled="true"'}> ATS keyword boost: ${caps.ats_mode ? 'ON' : 'OFF'}</label>${toggleReason}</article><article class="panel" id="discovery-config-panel"><h2>Discovery configuration <span class="muted small" style="margin-left:auto;font-weight:400">live in <code>data/settings.json</code> · edits write straight to the file</span></h2><p class="empty-note">Loading discovery configuration...</p></article><article class="panel" id="autopilot-config-panel"><h2>Pipeline autopilot</h2><p class="empty-note">Loading autopilot configuration...</p></article><article class="panel"><h2>Health</h2><pre class="health-json">${esc(JSON.stringify(h, null, 2))}</pre></article>`;
  if (templatePanel) $('#settings-body').append(templatePanel);
  const atsToggle = $('#ats-toggle');
  atsToggle.onchange = async (e) => { if (atsToggle.disabled) return; const r = await api('/api/settings/ats-mode', { method: 'POST', body: JSON.stringify({ enabled: e.target.checked }) }); toast('ATS keyword boost: ' + (r.ats_mode ? 'ON' : 'OFF')); loadSettings(); };
  loadDiscoveryConfig().catch((err) => { const el = $('#discovery-config-panel'); if (el) el.innerHTML = el.innerHTML.replace('Loading discovery configuration...', 'Discovery config unavailable: ' + esc(String(err.message || err))); });
  loadAutopilotConfig().catch((err) => { const el = $('#autopilot-config-panel'); if (el) el.innerHTML = '<h2>Pipeline autopilot</h2><p class="muted">Autopilot config unavailable: ' + esc(String(err.message || err)) + '</p>'; });
  await s8LoadDiagnostics();
  if (!$('#gce-template-admin')) loadTemplateAdmin().catch(() => {});
}
async function openTemplatePreview(loadSample) {
  // In-app dialog instead of a pop-up: the QA and desktop browsers block
  // window.open, and an iframe keeps the preview in the same workspace tab.
  let modal = document.getElementById('template-preview-modal');
  if (!modal) {
    modal = document.createElement('dialog');
    modal.id = 'template-preview-modal';
    modal.className = 'modal template-preview-modal';
    modal.innerHTML = '<header><div><strong>Résumé template preview</strong><div id="template-preview-source" class="muted small" hidden></div></div><button type="button" id="template-preview-close">Close</button></header><iframe title="Résumé template preview"></iframe>';
    document.body.append(modal);
    modal.querySelector('#template-preview-close').onclick = () => modal.close();
  }
  const frame = modal.querySelector('iframe');
  const source = modal.querySelector('#template-preview-source');
  source.hidden = true;
  frame.srcdoc = '<!doctype html><body><p>Loading résumé template preview…</p></body>';
  if (!modal.open) modal.showModal();
  try {
    const sample = await loadSample();
    if (typeof sample.html !== 'string' || !sample.html.trim()) {
      throw new Error('The server returned an empty template preview.');
    }
    const doc = new DOMParser().parseFromString(sample.html, 'text/html');
    if (!doc.querySelector('.resume') || !doc.head.querySelector('style')) {
      throw new Error('The server returned an incomplete template preview.');
    }
    doc.title = (sample.region ? sample.region + ' ' : '') + (sample.actual ? 'Résumé' : 'Template sample');
    const policy = doc.createElement('meta');
    policy.httpEquiv = 'Content-Security-Policy';
    policy.content = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'";
    doc.head.prepend(policy);
    frame.srcdoc = doc.documentElement.outerHTML;
    if (sample.actual && sample.base_filename) {
      source.textContent = 'Base résumé · ' + [sample.base_profile_id, sample.base_filename].filter(Boolean).join(' · ');
      source.hidden = false;
    }
    return Boolean(sample.actual);
  } catch (error) {
    frame.srcdoc = '<!doctype html><body><p role="alert">Preview unavailable: ' + String(error.message || error).replace(/[<&]/g, '') + '</p></body>';
    throw error;
  }
}

let templateCatalogSequence = 0;
async function loadTemplateAdmin(key = sessionStorage.getItem('gce-template-admin-key') || '') {
  const body = $('#settings-body'); if (!body) return;
  let panel = $('#gce-template-admin');
  if (!panel) { panel = document.createElement('article'); panel.id = 'gce-template-admin'; panel.className = 'panel'; body.append(panel); }
  const sequence = ++templateCatalogSequence;
  const latest = () => sequence === templateCatalogSequence && panel.isConnected;
  const headers = key ? { 'X-GCE-Template-Admin-Key': key } : {};
  let catalog;
  try { catalog = await api('/api/admin/templates', { headers }); }
  catch (err) {
    if (!latest()) return;
    panel.innerHTML = '<h2>Résumé templates</h2><form id="tpl-unlock"><label>Admin key <input name="key" type="password" autocomplete="off" required></label> <button>Unlock template editor</button><p role="status"></p></form>';
    const unlock = panel.querySelector('#tpl-unlock');
    if (key) unlock.querySelector('[role="status"]').textContent = err.message;
    unlock.onsubmit = async (event) => {
      event.preventDefault();
      unlock.querySelector('button').disabled = true;
      await loadTemplateAdmin(new FormData(unlock).get('key').trim());
    };
    return;
  }
  if (!latest()) return;
  if (!catalog.ok) { panel.innerHTML = '<h2>Résumé templates</h2><p class="empty-note">Template administration requires a configured admin key.</p>'; return; }
  sessionStorage.setItem('gce-template-admin-key', key);
  const rows = (catalog.templates || []).map((t) => `<li><span class="mono">${esc(t.region)}</span> · ${esc(t.template_version)} · revision ${esc(t.template_revision || 'baseline')} · ${esc(t.page_size)} · <code>${esc(t.template_ref)}</code></li>`).join('');
  panel.innerHTML = `<h2>Résumé templates <span class="muted small" style="margin-left:auto;font-weight:400">server-owned · immutable revisions</span></h2>
    <ul>${rows}</ul>
    <div class="stack" style="margin-top:8px;">
      <label>Region <select id="tpl-region">${(catalog.templates || []).map((t) => `<option value="${esc(t.region)}">${esc(t.region)}</option>`).join('')}</select></label>
      <label>Admin key <input id="tpl-key" type="password" autocomplete="off" placeholder="configured locally" value="${esc(key)}"></label>
      <textarea id="tpl-html" rows="12" style="width:100%;font-family:var(--mono);font-size:11px;"></textarea>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <button id="tpl-load">Load source</button><button id="tpl-preview">Preview with sample data</button><button id="tpl-publish" class="primary">Publish new revision</button>
      </div>
      <div id="tpl-output" class="muted small"></div>
    </div>`;
  const out = $('#tpl-output');
  const adminHeaders = () => {
    const value = ($('#tpl-key').value || '').trim();
    if (value) sessionStorage.setItem('gce-template-admin-key', value);
    return value ? { 'X-GCE-Template-Admin-Key': value } : {};
  };
  $('#tpl-load').onclick = async () => {
    try { const r = await api('/api/admin/templates/' + encodeURIComponent($('#tpl-region').value), { headers: adminHeaders() }); $('#tpl-html').value = r.html || ''; out.textContent = 'Loaded published source for ' + r.region + '.'; }
    catch (err) { out.textContent = 'Load failed: ' + err.message; }
  };
  $('#tpl-preview').onclick = async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    try {
      const opened = await openTemplatePreview(() => api('/api/admin/templates/preview', {
        method: 'POST', headers: adminHeaders(),
        body: JSON.stringify({ region: $('#tpl-region').value, html: $('#tpl-html').value }),
      }));
      out.textContent = opened ? 'Sample preview opened.' : 'Sample preview closed.';
    } catch (err) { out.textContent = 'Preview failed: ' + err.message; }
    finally { button.disabled = false; }
  };
  $('#tpl-publish').onclick = async () => {
    try { const r = await api('/api/admin/templates/publish', { method: 'POST', headers: adminHeaders(), body: JSON.stringify({ region: $('#tpl-region').value, html: $('#tpl-html').value }) });
      out.textContent = 'Published revision ' + r.template_revision + ' at ' + r.template_ref + '.';
      loadTemplateAdmin().catch(() => {});
    } catch (err) { out.textContent = 'Publish failed: ' + err.message; }
  };
  $('#tpl-load').click();
}
async function s8LoadDiagnostics() {
 const body=$('#settings-body');if(!body)return;
 let panel=$('#s8-diagnostics');
 if(!panel){panel=document.createElement('article');panel.id='s8-diagnostics';panel.className='panel';body.append(panel);}
 panel.innerHTML='<h2>Read-only diagnostics</h2><p role="status">Loading…</p>';
 try {
  const [recovery,sessions]=await Promise.all([api('/api/recovery'),api('/api/apply-sessions')]);
  if(!recovery.ok || !Array.isArray(sessions.sessions))throw new Error('Diagnostic data unavailable');
  const c=recovery.counts||{};const value=x=>x==null?'unavailable':esc(String(x));
  panel.innerHTML=`<h2>Read-only diagnostics</h2><p>Worker ${sessions.worker_online?'online':'offline or unverified'} · ${value(sessions.live)} live tabs · ${value(sessions.queued)} queued sessions. <a href="#sessions">View sessions</a></p><p>Queued commands ${value(c.queued_commands)} · leased ${value(c.leased_commands)} · expired leases ${value(c.expired_leases)} · failed ${value(c.failed_commands)} · outcomes needing reconciliation ${value(c.reconciliation_items)}.</p><p>Lease expiry does not prove an external action stopped. Inspect ownership and evidence before any recovery. Unknown outcomes are not automatically retried.</p><p>Existing operator tools: <code>python -m src.db backup</code> backs up SQLite databases only; see RUNBOOK for doctor, recovery and backup limitations. Vault and mismatch analytics remain below.</p><button id="s8-diagnostics-refresh">Refresh diagnostics</button>`;
  panel.querySelector('#s8-diagnostics-refresh').onclick=()=>s8LoadDiagnostics();
 }catch(error){panel.innerHTML=`<h2>Read-only diagnostics</h2><p role="alert">Diagnostics unavailable: ${esc(error.message)}</p><button id="s8-diagnostics-refresh">Retry diagnostics</button>`;panel.querySelector('#s8-diagnostics-refresh').onclick=()=>s8LoadDiagnostics();}
}
async function loadMismatchAnalytics() {
  const body = $('#vault-body'); if (!body) return;
  try {
    const data = await api('/api/option-mismatches');
    const groups = (data.groups || []).slice(0, 10);
    body.insertAdjacentHTML('beforeend', `<section class="vault-hitrate" aria-label="Option mismatch counts"><strong>Option mismatches</strong><p class="muted small">${esc(data.total || 0)} recorded field/option sets · counts only, no answers.</p>${groups.length ? groups.map(g => `<div class="vault-row"><span>${esc(g.ats)} / ${esc(g.company)} / ${esc(g.canonical_key)}</span><span>${esc(g.asked)} asked · ${esc(g.resolved)} answered · ${esc(g.outstanding)} open · ${esc(g.options_changed)} options changed</span></div>`).join('') : '<p class="muted small">None recorded yet.</p>'}</section>`);
  } catch (err) { body.insertAdjacentHTML('beforeend', '<p class="muted small">Option mismatch counts unavailable.</p>'); }
}
function discProvRow(key, label, tag, tagClass, why, on, locked, lockReason, idPrefix = 'disc-prov-') {
  return `<div class="disc-prov-row"><span class="name">${esc(label)} <span class="tag ${tagClass}">${esc(tag)}</span></span><span class="why">${esc(why)}${lockReason ? ' ' + esc(lockReason) : ''}</span><span class="disc-switch"><input type="checkbox" id="${idPrefix}${esc(key)}" ${on ? 'checked' : ''}${locked ? ' disabled aria-disabled="true"' : ''}><label for="${idPrefix}${esc(key)}" aria-label="Toggle ${esc(label)}"></label></span></div>`;
}
async function loadDiscoveryConfig() {
  const panel = $('#discovery-config-panel');
  const cfg = await api('/api/discovery/settings');
  const d = cfg.discovery || {};
  const providers = d.providers || {};
  const envLocked = new Set(cfg.env_overrides || []);
  const mode = String(d.mode || 'free');
  const provRows = discProvRow('jobspy', 'JobSpy', 'FREE', 'free', 'Vendored board scraper — LinkedIn, Indeed, Glassdoor, ZipRecruiter +4. $0.', providers.jobspy !== false, envLocked.has('providers'), envLocked.has('providers') ? '(locked by GCE_DISCOVERY_PROVIDERS)' : '')
    + discProvRow('brave', 'Brave Search API', 'FREE ≈1K q/mo', 'free', 'Boolean site: X-ray. Guard stops it before the ~1,000/month free credits run out.', providers.brave !== false, envLocked.has('providers'), '')
    + discProvRow('serpapi', 'SerpApi', 'PAID', 'paid', 'Google Jobs + web X-ray. 250 searches/mo free tier, then $25/1,000.', providers.serpapi === true, envLocked.has('providers') || !cfg.serpapi_key_set, envLocked.has('providers') ? '(locked by GCE_DISCOVERY_PROVIDERS)' : (!cfg.serpapi_key_set ? '(set GCE_SERPAPI_KEY in .env to enable)' : ''));
  panel.innerHTML = `<h2>Discovery configuration <span class="muted small" style="margin-left:auto;font-weight:400">live in <code>${esc(cfg.settings_file || 'data/settings.json')}</code> · edits write straight to the file${envLocked.length ? ' · mode/providers locked by env' : ''}</span></h2>
  <div class="disc-cfg-grid">
    <div><span class="label">Mode</span><select id="disc-mode">
      ${['free', 'hybrid', 'paid'].map((m) => `<option value="${m}"${m === mode ? ' selected' : ''}>${m === 'hybrid' ? 'Hybrid (recommended)' : m[0].toUpperCase() + m.slice(1)}</option>`).join('')}
    </select></div>
    <div><span class="label">Daily scan</span><input type="text" id="disc-schedule" value="${esc(d.schedule || '')}"></div>
    <div><span class="label">Brave budget (queries/mo)</span><input type="number" id="disc-brave-budget" min="0" max="5000" value="${esc((d.budgets || {}).brave_monthly ?? 900)}"></div>
    <div><span class="label">SerpApi budget (searches/mo)</span><input type="number" id="disc-serpapi-budget" min="0" max="5000" value="${esc((d.budgets || {}).serpapi_monthly ?? 200)}"></div>
    <div><span class="label">Batch import cap</span><input type="number" id="disc-import-cap" min="1" max="100" value="${esc(d.batch_import_cap ?? 10)}"></div>
    <div><span class="label">Match threshold (0–100)</span><input type="number" id="disc-threshold" min="0" max="100" value="${esc(d.score_threshold ?? 60)}"></div>
  </div>
  <div style="margin-top:10px">${provRows}</div>
  <p class="disc-note">Usage: ${esc(cfg.usage_line || 'n/a')} · API keys are read from the environment only (SerpApi key ${cfg.serpapi_key_set ? 'set' : 'not set'}, Brave key ${cfg.brave_key_set ? 'set' : 'not set'}) · the file on disk is the source of truth: <code>${esc(cfg.settings_file || 'data/settings.json')}</code> under "discovery" — hand-edits are picked up on the next run.</p>
  <div style="margin-top:10px"><button id="disc-save" class="primary">Save discovery configuration</button></div>`;
  $('#disc-save').onclick = async () => {
    const btn = $('#disc-save');
    const body = {
      revision: cfg.revision,
      mode: $('#disc-mode').value,
      providers: { jobspy: $('#disc-prov-jobspy').checked, brave: $('#disc-prov-brave').checked, serpapi: $('#disc-prov-serpapi').checked },
      budgets: { brave_monthly: Number($('#disc-brave-budget').value || 0), serpapi_monthly: Number($('#disc-serpapi-budget').value || 0) },
      schedule: $('#disc-schedule').value.trim(),
      batch_import_cap: Number($('#disc-import-cap').value || 10),
      score_threshold: Number($('#disc-threshold').value || 60),
    };
    btn.disabled = true;
    try {
      const r = await api('/api/discovery/settings', { method: 'POST', body: JSON.stringify(body) });
      toast('Discovery configuration saved to ' + (r.settings_file || 'data/settings.json'));
      await loadDiscoveryConfig();
    } catch (err) { toast('Save failed: ' + String((err && err.message) || err)); } finally { btn.disabled = false; }
  };
}
// ---- Pipeline autopilot (plan doc 12 §4 rung 1; W20) -----------------------
// Engine + settings + read-only preview. The card can only ever prepare:
// successful preparation may reach READY_FOR_FINAL_REVIEW — nothing is submitted without
// approval. Execution (the nightly scheduler) is W21.
async function loadAutopilotConfig() {
  const panel = $('#autopilot-config-panel');
  const cfg = await api('/api/autopilot/settings');
  const a = cfg.autopilot || {};
  const last = cfg.last_run || {};
  const lastResults = (Array.isArray(cfg.history) && cfg.history[0] && cfg.history[0].results) || null;
  const nr = cfg.next_run || {};
  const pauseRec = cfg.pause || {};
  const pauseBanner = pauseRec.ts
    ? `<p class="ap-pause">${a.enabled ? '⏸ Autopilot was paused after a failing night' : '⏸ <b>Autopilot is paused after a failing night</b>'} — ${esc(String(pauseRec.failed ?? '?'))} of ${esc(String(pauseRec.picked ?? '?'))} picks failed (${esc(String(pauseRec.ts))}). ${a.enabled ? 'Re-enabled — watch the next run.' : 'Investigate, then tick Enabled above.'}</p>`
    : '';
  const histLines = (Array.isArray(cfg.history) ? cfg.history : []).map((h) => {
    const r = (h && h.results) || {};
    return `<li><span class="mono">${esc(String((h && h.ts) || ''))}</span> ${esc(String((h && h.mode) || ''))} · picked ${esc(String((h && h.count) || 0))} · imported ${esc(String(r.imported || 0))} · prepared ${esc(String(r.prepared || 0))}${(r.failed ? ' · <b>failed ' + esc(String(r.failed)) + '</b>' : '')}</li>`;
  }).join('');
  const gate = cfg.master_switch
    ? ''
    : '<p class="muted small">Master switch <code>GCE_AUTOPILOT_ENABLED</code> is off in .env — the nightly scheduler (W21) cannot run even if enabled here (two-key gate, same as discovery).</p>';
  panel.innerHTML = `<h2>Pipeline autopilot <span class="muted small" style="margin-left:auto;font-weight:400">live in <code>${esc(cfg.settings_file || 'data/settings.json')}</code> under "autopilot" · plan 12 rung 1</span></h2>
  ${gate}
  ${pauseBanner}
  <div class="disc-cfg-grid">
    <div><span class="label">Enabled</span><label class="switch-row"><input type="checkbox" id="ap-enabled" ${a.enabled ? 'checked' : ''}> ${a.enabled ? 'ON' : 'OFF (opt-in)'}</label></div>
    <div><span class="label">Dry run</span><label class="switch-row"><input type="checkbox" id="ap-dry" ${a.dry_run !== false ? 'checked' : ''}> report only — nothing imports</label></div>
    <div><span class="label">Max jobs / night (1–25)</span><input type="number" id="ap-max" min="1" max="25" value="${esc(a.max_nightly ?? 5)}"></div>
    <div><span class="label">Min score (blank = inherit discovery)</span><input type="number" id="ap-min" min="0" max="100" value="${a.min_score == null ? '' : esc(a.min_score)}"></div>
    <div><span class="label">Nightly run (HH:MM Area/City)</span><input type="text" id="ap-schedule" value="${esc(a.schedule || '02:00 America/New_York')}"></div>
    <div><span class="label">Telegram digest</span><label class="switch-row"><input type="checkbox" id="ap-digest" ${a.digest === false ? '' : 'checked'}> morning summary</label></div>
  </div>
  <p class="disc-note">Prepares only. Runs may be blocked or fail. Eligible applications can reach <b>READY_FOR_FINAL_REVIEW</b>; submission requires separate approval. Effective floor: <span class="mono">${esc(String(cfg.effective_min_score ?? '—'))}</span> (${esc(String(cfg.min_score_source || ''))}). Last run: ${last.ts ? esc(last.ts + ' · ' + last.count + ' picks · ' + last.mode) : 'never'}${lastResults ? esc(' · batch: imported ' + (lastResults.imported || 0) + ', reused ' + (lastResults.reused || 0) + ', prepared ' + (lastResults.prepared || 0) + ((lastResults.failed || 0) ? ', FAILED ' + lastResults.failed : '')) : ''}${nr.schedule_label ? esc(' · next run ' + nr.schedule_label + (nr.is_due ? ' (due now)' : nr.backfill_due ? ' (backfill due)' : '')) : ''}.</p>
  <div class="ap-actions" style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap">
    <button id="ap-save" class="primary">Save autopilot configuration</button>
    <button id="ap-preview">Preview tonight's batch</button>
  </div>
  <div id="ap-preview-out" class="stack" style="margin-top:10px"></div>
  ${histLines ? `<div class="ap-history"><span class="label">Nightly history</span><ul class="ap-picks">${histLines}</ul></div>` : ''}`;
  $('#ap-save').onclick = async () => {
    const btn = $('#ap-save');
    const minRaw = String(($('#ap-min').value || '')).trim();
    const body = {
      revision: cfg.revision,
      enabled: $('#ap-enabled').checked,
      dry_run: $('#ap-dry').checked,
      max_nightly: Number($('#ap-max').value || 5),
      min_score: minRaw === '' ? null : Number(minRaw),
      schedule: $('#ap-schedule').value.trim(),
      digest: $('#ap-digest').checked,
    };
    btn.disabled = true;
    try {
      await api('/api/autopilot/settings', { method: 'POST', body: JSON.stringify(body) });
      toast('Autopilot configuration saved');
      await loadAutopilotConfig();
    } catch (err) { toast('Save failed: ' + String((err && err.message) || err)); } finally { btn.disabled = false; }
  };
  $('#ap-preview').onclick = async () => {
    const btn = $('#ap-preview');
    const out = $('#ap-preview-out');
    btn.disabled = true;
    try {
      const r = await api('/api/autopilot/preview', { method: 'POST', body: '{}' });
      const rows = (r.picked || []).map((p) => `<li><span class="mono">${esc(String(p.score ?? ''))}</span> ${esc(p.title)} — ${esc(p.company)} <span class="mono muted">${esc(p.canonical_apply_url)}</span></li>`).join('');
      out.innerHTML = `<article class="panel"><h3>Tonight's would-run batch${r.dry_run ? '' : ' (dry_run OFF)'}</h3>${rows ? `<ul class="ap-picks">${rows}</ul>` : '<p class="empty-note">No picks tonight.</p>'}<p class="muted small">considered ${esc(String(r.considered))} · below threshold ${esc(String(r.below_threshold))} · missing score ${esc(String(r.missing_score))} · excluded (recent) ${esc(String(r.excluded_recent))} · enabled ${r.enabled ? 'yes' : 'no'}${r.master_switch ? '' : ' · master switch OFF'}</p></article>`;
    } catch (err) { toast('Preview failed: ' + String((err && err.message) || err)); } finally { btn.disabled = false; }
  };
}
// ---- Discovery view (stage 4; mockup rev 2) ----------------------------------
// JobSpy markets as [code, display] pairs — sourced ONCE from the vendored
// enum (src/etl/vendor/jobspy/model.py Country via jobspy_countries() in
// src/etl/discovery/catalogs.py); regenerate with that function if the vendor
// snapshot changes. Display text mirrors the catalog verbatim (the vendor
// TURKEY alias is double-encoded upstream — see OPEN-QUESTIONS Q4.7).
const DISCOVERY_COUNTRIES = [['WW', 'Worldwide'], ['AR', 'Argentina'], ['AU', 'Australia'], ['AT', 'Austria'], ['BH', 'Bahrain'], ['BD', 'Bangladesh'], ['BE', 'Belgium'], ['BR', 'Brazil'], ['BG', 'Bulgaria'], ['CA', 'Canada'], ['CL', 'Chile'], ['CN', 'China'], ['CO', 'Colombia'], ['CR', 'Costa Rica'], ['HR', 'Croatia'], ['CY', 'Cyprus'], ['CZ', 'Czech Republic'], ['DK', 'Denmark'], ['EC', 'Ecuador'], ['EG', 'Egypt'], ['EE', 'Estonia'], ['FI', 'Finland'], ['FR', 'France'], ['DE', 'Germany'], ['GR', 'Greece'], ['HK', 'Hong Kong'], ['HU', 'Hungary'], ['IN', 'India'], ['ID', 'Indonesia'], ['IE', 'Ireland'], ['IL', 'Israel'], ['IT', 'Italy'], ['JP', 'Japan'], ['KW', 'Kuwait'], ['LV', 'Latvia'], ['LT', 'Lithuania'], ['LU', 'Luxembourg'], ['MY', 'Malaysia'], ['MT', 'Malta'], ['MX', 'Mexico'], ['MA', 'Morocco'], ['NL', 'Netherlands'], ['NZ', 'New Zealand'], ['NG', 'Nigeria'], ['NO', 'Norway'], ['OM', 'Oman'], ['PK', 'Pakistan'], ['PA', 'Panama'], ['PE', 'Peru'], ['PH', 'Philippines'], ['PL', 'Poland'], ['PT', 'Portugal'], ['QA', 'Qatar'], ['RO', 'Romania'], ['SA', 'Saudi Arabia'], ['SG', 'Singapore'], ['SK', 'Slovakia'], ['SL', 'Slovenia'], ['ZA', 'South Africa'], ['KR', 'South Korea'], ['ES', 'Spain'], ['SE', 'Sweden'], ['CH', 'Switzerland'], ['TW', 'Taiwan'], ['TH', 'Thailand'], ['TR', 'Tã¼Rkiye'], ['UA', 'Ukraine'], ['AE', 'United Arab Emirates'], ['GB', 'United Kingdom'], ['US', 'United States'], ['UY', 'Uruguay'], ['VE', 'Venezuela'], ['VN', 'Vietnam']];
let discTab = 'new', discPage = 1, discPollTimer = null, discXrayTimer = null;
let discActiveProfile = null, discSites = [], discXsites = [], discBoards = [], discCfg = null, discRunning = false;

function setDiscoveryPolling(on) {
  if (discPollTimer) { clearInterval(discPollTimer); discPollTimer = null; }
  if (!on) return;
  // Q4.2: counts (nav badge + summary) refresh every 30s, only while the
  // Discovery view is visible — the idle UI never polls.
  discPollTimer = setInterval(() => {
    api('/api/discovery/summary').then(renderDiscoverySummary).catch(() => {});
  }, 30000);
}

function discoveryCountryOptions(code) {
  const wanted = String(code || '').toUpperCase();
  return DISCOVERY_COUNTRIES.map(([c, d]) => `<option value="${esc(c)}"${c === wanted ? ' selected' : ''}>${esc(d)}</option>`).join('');
}
function countryDisplay(code) { const hit = DISCOVERY_COUNTRIES.find(([c]) => c === String(code || '').toUpperCase()); return hit ? hit[1] : String(code || ''); }
function discoveryInitials(company) { const words = String(company || '').trim().split(/\s+/).filter(Boolean); return words.length ? words.slice(0, 2).map((w) => w[0]).join('').toUpperCase() : '?'; }
function boardLabel(board) { const b = String(board || ''); return b ? b[0].toUpperCase() + b.slice(1) : ''; }

// Mockup → API field map (stage-4 §2.3): builder strip role →
// profile.role_query · country → profile.country_code · posted →
// profile.posted_within_hours · row → ledger row (title, company, location,
// sources, posted_age_hours, verdict) · "N boards → 1 apply page" chip →
// sources.length > 1 · right column ring → summary.counts.new vs
// summary.counts.all.
async function loadDiscovery() {
  const [summary, profilesData, cfg] = await Promise.all([
    api('/api/discovery/summary'),
    api('/api/discovery/profiles'),
    api('/api/discovery/settings'),
  ]);
  discCfg = cfg;
  renderDiscoverySummary(summary);
  renderDiscoveryProfileForm(profilesData, cfg);
  renderDiscoverySources(profilesData, cfg);
  renderDiscoveryXrayChips();
  scheduleDiscoveryXrayPreview();
  await loadDiscoveryFeed();
  await loadDiscoveryImports();
}

function renderDiscoveryCounts(counts) {
  const c = counts || {};
  setNavCount('#nav-discovery', c.new || 0);
  ['new', 'all', 'skipped'].forEach((key) => { const el = $('#disc-count-' + key); if (el) el.textContent = String(c[key] || 0); });
  const dupe = $('#disc-dupe-note');
  if (dupe) dupe.innerHTML = c.merged ? `⟐ <b>${c.merged}</b> cross-board duplicates merged — keyed by canonical apply URL` : '';
}

function renderDiscoverySummary(s) {
  renderDiscoveryCounts(s.counts);
  const run = s.last_run;
  const perProvider = (run && run.per_provider) || {};
  const providerLines = Object.entries(perProvider).map(([name, entry]) => {
    const e = entry || {};
    return `${name}: ${e.found || 0} found · ${e.new || 0} new · ${e.error ? 'ERROR ' + esc(e.error) : `ok ${e.elapsed_s || 0}s`}`;
  }).join('<br>');
  const boards = (s.boards || []).map((b) => `<span class="disc-board" title="${esc(b)}">${esc(String(b).slice(0, 3))}</span>`).join('');
  const summaryEl = $('#discovery-summary');
  if (summaryEl) {
    summaryEl.innerHTML = `<div class="disc-stats">
      <div class="disc-ring"><b>${(s.counts || {}).new || 0}</b><span>new</span></div>
      <div class="disc-stat-rows">
        <div class="sr"><span>all matches</span><b>${(s.counts || {}).all || 0}</b></div>
        <div class="sr"><span>skipped</span><b>${(s.counts || {}).skipped || 0}</b></div>
        <div class="sr"><span>merged (dedupe)</span><b class="warn">${(s.counts || {}).merged || 0}</b></div>
        <div class="sr"><span>last scan</span><b>${run ? `${esc(String(run.started_at || '').replace('T', ' ').slice(0, 16))} · ${esc(run.trigger || '')} · ${esc(run.mode || '')}` : 'never'}</b></div>
      </div>
    </div>${boards ? `<div class="disc-boards" title="Boards reached by the enabled profiles">${boards}</div>` : ''}`;
  }
  const runlog = $('#disc-runlog');
  if (runlog) {
    runlog.innerHTML = run
      ? `<b>${esc(run.run_id || '')}</b> (${esc(run.trigger || '')} · ${esc(run.mode || '')})<br>${providerLines || 'no provider detail'}<br>dedupe: ${run.merged_duplicates || 0} merged (canonical apply URL) · ${run.skipped || 0} below threshold · cost $${Number(run.cost_est || 0).toFixed(2)}${run.error ? `<br><b>error:</b> ${esc(run.error)}` : ''}`
      : 'no runs yet — “Search now” records the first one.';
  }
  // stage-6: per-provider last-state chips (error / skip marker / ok) from
  // the last run's per_provider_json — the Sources & mode card at a glance.
  const chipsEl = $('#disc-prov-chips');
  if (chipsEl) {
    chipsEl.innerHTML = Object.entries(perProvider).map(([name, entry]) => {
      const e = entry || {};
      const skip = (typeof e.skipped === 'string' && e.skipped) ? e.skipped : '';
      const cls = e.error ? 'err' : (skip ? 'warn' : 'ok');
      const label = e.error ? 'error' : (skip || 'ok');
      const title = String(e.error || skip || `${e.found || 0} found · ${e.new || 0} new`);
      return `<span class="disc-chip ${cls}" title="${esc(title)}"><b>${esc(name)}</b> ${esc(label)}</span>`;
    }).join('');
  }
}

function renderDiscoveryProfileForm(profilesData, cfg) {
  const rows = profilesData.profiles || [];
  discActiveProfile = rows.find((p) => p.enabled) || rows[0] || null;
  discBoards = profilesData.boards || [];
  const p = discActiveProfile;
  const settings = (cfg && cfg.discovery) || {};
  const heading = $('#disc-role-h'), sub = $('#disc-sub'), meta = $('#disc-builder-meta');
  if (!p) {
    if (heading) heading.textContent = 'no saved search';
    if (sub) sub.textContent = 'No discovery profile yet — the default is seeded on first save.';
    if (meta) meta.textContent = '';
    const sel = $('#disc-country'); if (sel) sel.innerHTML = discoveryCountryOptions('US');
    return;
  }
  discSites = Array.isArray(p.sites) ? [...p.sites] : [];
  discXsites = Array.isArray(p.xray_sites) ? [...p.xray_sites] : [];
  if (heading) heading.textContent = p.role_query || p.name || p.profile_id;
  if (sub) sub.innerHTML = `Saved profile <b>${esc(p.profile_id)}</b> · posted within ${esc(p.posted_within_hours)}h · <b>${esc(countryDisplay(p.country_code))}</b>${p.location_text ? ` · ${esc(p.location_text)}` : ''} · runs daily ${esc(String(settings.schedule || '—'))}`;
  const role = $('#disc-role'); if (role) role.value = p.role_query || '';
  const loc = $('#disc-location'); if (loc) loc.value = p.location_text || '';
  const country = $('#disc-country'); if (country) country.innerHTML = discoveryCountryOptions(p.country_code);
  const posted = $('#disc-posted');
  if (posted) {
    const hours = String(p.posted_within_hours || 24);
    if (![...posted.options].some((o) => o.value === hours)) posted.insertAdjacentHTML('beforeend', `<option value="${esc(hours)}">${esc(hours)} hours</option>`);
    posted.value = hours;
  }
  if (meta) meta.textContent = `${p.profile_id} · ${rows.length} profile${rows.length === 1 ? '' : 's'} · staged sites: ${discSites.join(', ') || 'none'}`;
}

function renderDiscoverySources(profilesData, cfg) {
  const d = (cfg && cfg.discovery) || {};
  const providers = d.providers || {};
  const envLocked = new Set(cfg.env_overrides || []);
  const modeLocked = envLocked.has('mode');
  $$('#disc-sources-panel .dv-mode').forEach((b) => {
    b.classList.toggle('on', b.dataset.mode === String(d.mode || 'free'));
    b.disabled = modeLocked;
    b.title = modeLocked ? 'Locked by GCE_DISCOVERY_MODE' : '';
    b.onclick = () => setDiscoveryMode(b.dataset.mode);
  });
  const boards = profilesData.boards || [];
  const pop = `<span class="spy-wrap"><button id="dv-sites-btn" aria-expanded="false" aria-controls="dv-sites-pop">Sites ▾ <b id="dv-sites-count">${discSites.length}</b>/${boards.length}</button><div class="popover" id="dv-sites-pop" hidden><div class="pt">Search these boards <button id="dv-sites-close" aria-label="Close">×</button></div><div class="pop-grid">${boards.map((b) => `<label><input type="checkbox" class="dv-site" value="${esc(b)}"${discSites.includes(b) ? ' checked' : ''}> ${esc(boardLabel(b))}</label>`).join('')}</div><div class="pop-note">site list → JobBoardSearchRequest.sites · saved with “Save search”</div></div></span>`;
  const jobspyRow = `<div class="disc-prov-row dv-prov-row"><span class="name">JobSpy <span class="tag free">FREE</span> ${pop}</span><span class="why"><span id="dv-sites-desc">${esc(discSites.map(boardLabel).join(' · ') || 'no boards selected')}</span> — vendored scraper, $0.</span><span class="disc-switch"><input type="checkbox" id="dv-prov-jobspy" ${providers.jobspy !== false ? 'checked' : ''}${envLocked.has('providers') ? ' disabled aria-disabled="true"' : ''}><label for="dv-prov-jobspy" aria-label="Toggle JobSpy"></label></span></div>`;
  const rowsEl = $('#disc-prov-rows');
  if (rowsEl) {
    rowsEl.innerHTML = jobspyRow
      + discProvRow('brave', 'Brave Search API', 'FREE ≈1K q/mo', 'free', 'Boolean site: X-ray. Guard stops it before the ~1,000/month free credits run out.', providers.brave !== false, envLocked.has('providers'), envLocked.has('providers') ? '(locked by GCE_DISCOVERY_PROVIDERS)' : '', 'dv-prov-')
      + discProvRow('serpapi', 'SerpApi', 'PAID', 'paid', 'Google Jobs + web X-ray. 250 searches/mo free tier, then $25/1,000.', providers.serpapi === true, envLocked.has('providers') || !cfg.serpapi_key_set, envLocked.has('providers') ? '(locked by GCE_DISCOVERY_PROVIDERS)' : (!cfg.serpapi_key_set ? '(set GCE_SERPAPI_KEY in .env to enable)' : ''), 'dv-prov-');
  }
  const usage = $('#disc-usage');
  if (usage) usage.textContent = `Usage: ${cfg.usage_line || 'n/a'} · SerpApi key ${cfg.serpapi_key_set ? 'set' : 'not set'} · Brave key ${cfg.brave_key_set ? 'set' : 'not set'} · source of truth: ${cfg.settings_file || 'data/settings.json'}`;
  ['jobspy', 'brave', 'serpapi'].forEach((key) => {
    const box = $('#dv-prov-' + key);
    if (box) box.onchange = async () => {
      box.disabled = true;
      try {
        const saved = await api('/api/discovery/settings', { method: 'POST', body: JSON.stringify({ providers: { jobspy: $('#dv-prov-jobspy').checked, brave: $('#dv-prov-brave').checked, serpapi: $('#dv-prov-serpapi').checked } }) });
        discCfg = saved;
        toast('Discovery providers saved');
        renderDiscoverySources({ boards: discBoards }, saved);
      } catch (err) { box.checked = !box.checked; toast('Provider save failed: ' + String((err && err.message) || err)); } finally { box.disabled = false; }
    };
  });
  bindDiscoverySitesPopover();
}

async function setDiscoveryMode(mode) {
  if (!mode) return;
  try {
    const cfg = await api('/api/discovery/settings', { method: 'POST', body: JSON.stringify({ mode }) });
    discCfg = cfg;
    toast('Discovery mode: ' + String(((cfg.discovery || {}).mode) || mode));
    renderDiscoverySources({ boards: discBoards }, cfg);
  } catch (err) { toast('Mode change failed: ' + String((err && err.message) || err)); }
}

function bindDiscoverySitesPopover() {
  const btn = $('#dv-sites-btn'), pop = $('#dv-sites-pop');
  if (!btn || !pop) return;
  btn.onclick = (e) => { e.stopPropagation(); pop.hidden = !pop.hidden; btn.setAttribute('aria-expanded', String(!pop.hidden)); };
  const close = $('#dv-sites-close');
  if (close) close.onclick = (e) => { e.stopPropagation(); pop.hidden = true; btn.setAttribute('aria-expanded', 'false'); };
  pop.addEventListener('click', (e) => e.stopPropagation());
  $$('#dv-sites-pop .dv-site').forEach((box) => {
    box.onchange = () => {
      discSites = $$('#dv-sites-pop .dv-site').filter((c) => c.checked).map((c) => c.value);
      const count = $('#dv-sites-count'); if (count) count.textContent = String(discSites.length);
      const desc = $('#dv-sites-desc'); if (desc) desc.textContent = discSites.map(boardLabel).join(' · ') || 'no boards selected';
      const meta = $('#disc-builder-meta'); if (meta && discActiveProfile) meta.textContent = `${discActiveProfile.profile_id} · staged sites: ${discSites.join(', ') || 'none'} — Save search to persist`;
    };
  });
}

function renderDiscoveryXrayChips() {
  const el = $('#disc-xchips');
  if (el) {
    el.innerHTML = discXsites.length
      ? discXsites.map((s, i) => `<span class="xchip">${esc(s)}<button data-xray-remove="${i}" aria-label="Remove ${esc(s)}">×</button></span>`).join('')
      : '<span class="muted small">no sites yet — add a domain below</span>';
  }
  const role = $('#disc-xray-role');
  if (role && !role.value && discActiveProfile) role.value = discActiveProfile.role_query || '';
}

function scheduleDiscoveryXrayPreview() {
  clearTimeout(discXrayTimer);
  discXrayTimer = setTimeout(refreshDiscoveryXrayPreview, 300);
}

async function refreshDiscoveryXrayPreview() {
  const el = $('#disc-xray-q');
  if (!el) return;
  try {
    const params = new URLSearchParams();
    if (discXsites.length) params.set('sites', discXsites.join(','));
    const role = $('#disc-xray-role'), loc = $('#disc-xray-loc');
    if (role && role.value.trim()) params.set('role', role.value.trim());
    if (loc && loc.value.trim()) params.set('location', loc.value.trim());
    const r = await api('/api/discovery/xray/preview?' + params.toString());
    el.innerHTML = r.query
      ? `<b>${esc(r.query)}</b> <span class="muted">— preview only, nothing is sent until Search now</span>`
      : '<span class="muted">empty query — add sites, a role, or a location</span>';
  } catch (err) { el.textContent = 'preview unavailable: ' + String((err && err.message) || err); }
}

async function loadDiscoveryFeed() {
  const el = $('#discovery-feed');
  if (!el) return;
  const q = ($('#global-search') && $('#global-search').value.trim()) || '';
  const params = new URLSearchParams({ tab: discTab, page: String(discPage), page_size: '50' });
  if (q) params.set('q', q);
  try {
    const data = await api('/api/discovery/jobs?' + params.toString());
    renderDiscoveryCounts(data.counts || {});
    const rows = data.rows || [];
    if (rows.length) {
      el.innerHTML = rows.map(discoveryRowHtml).join('');
    } else if (q) {
      el.innerHTML = '<p class="empty-note">No discovery jobs match this search.</p>';
    } else if (discTab === 'new') {
      el.innerHTML = '<p class="empty-note">No new jobs yet — <button type="button" class="disc-empty-run" data-discovery-run>Search now</button> to fill the ledger.</p>';
    } else if (discTab === 'skipped') {
      el.innerHTML = '<p class="empty-note">Nothing skipped yet.</p>';
    } else {
      el.innerHTML = '<p class="empty-note">No matches yet — <button type="button" class="disc-empty-run" data-discovery-run>Search now</button>.</p>';
    }
  } catch (err) { el.innerHTML = `<p class="empty-note">Feed unavailable: ${esc(String((err && err.message) || err))}</p>`; }
}

function discoveryRowHtml(r) {
  const url = String(r.canonical_apply_url || '');
  const sources = Array.isArray(r.sources) ? r.sources : [];
  const chips = sources.map((s) => `<span class="chip src">${esc(s)}</span>`).join(' ');
  const merged = sources.length > 1 ? `<span class="chip merged" title="Listings on ${sources.length} boards resolve to one apply target — counted once, imported once.">⟐ ${sources.length} boards → 1 apply page</span>` : '';
  const posted = r.posted_age_hours != null && r.posted_age_hours !== '' ? `${esc(r.posted_age_hours)}h ago` : '';
  const imported = String(r.imported_workflow_id || '');
  let buttons;
  if (imported) {
    buttons = `<span class="disc-imported">Imported ✓</span><button data-open="${esc(imported)}">Open workflow</button>`;
  } else if (r.verdict === 'skipped') {
    buttons = `<span class="chip warn" title="${esc(r.skip_reason || 'Skipped — below the match threshold or skipped by the operator')}">Skipped</span>`;
  } else {
    buttons = `<button class="primary disc-import" data-url="${esc(url)}">Import → workflow</button><button class="disc-skip" data-url="${esc(url)}">Skip</button><a class="disc-open" href="${esc(url)}" target="_blank" rel="noopener noreferrer">Open ↗</a>`;
  }
  return `<article class="disc-job" data-url="${esc(url)}">
    <div class="logo">${esc(discoveryInitials(r.company))}</div>
    <div><div class="t"><a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(r.title || 'Untitled role')}</a></div>
    <div class="meta">${esc(r.company || 'Unknown company')}${r.location ? ' · ' + esc(r.location) : ''}${posted ? ' · ' + posted : ''} ${chips} ${merged}</div></div>
    <div class="rowbtns disc-rowbtns">${buttons}</div>
  </article>`;
}

async function loadDiscoveryImports() {
  const el = $('#disc-imports');
  if (!el) return;
  try {
    const data = await api('/api/discovery/jobs?tab=all&imported=1&page_size=5');
    const rows = data.rows || [];
    el.innerHTML = rows.length
      ? rows.map((r) => `<div class="imp-row"><div class="what"><b>${esc(r.title || 'Untitled role')}</b><small>${esc(r.company || 'Unknown company')} · joins pipeline at NEW — next: resume approval</small></div><span class="badge new">New</span><span class="badge disc">source: discovery</span></div>`).join('')
      : '<p class="empty-note">Nothing imported yet.</p>';
  } catch (err) { el.innerHTML = `<p class="empty-note">Imports unavailable: ${esc(String((err && err.message) || err))}</p>`; }
}

async function saveDiscoveryProfile() {
  if (!discActiveProfile) return toast('No discovery profile to save yet');
  const btn = $('#disc-save-profile');
  if (btn) btn.disabled = true;
  try {
    const body = {
      profile_id: discActiveProfile.profile_id,
      role_query: $('#disc-role').value.trim(),
      country_code: $('#disc-country').value,
      location_text: $('#disc-location').value.trim(),
      posted_within_hours: Number($('#disc-posted').value || 24),
      sites: discSites,
      xray_sites: discXsites,
    };
    const r = await api('/api/discovery/profiles', { method: 'POST', body: JSON.stringify(body) });
    discActiveProfile = r.profile;
    toast('Search saved: ' + (r.profile.role_query || r.profile.profile_id));
    await loadDiscovery();
  } catch (err) { toast('Save failed: ' + String((err && err.message) || err)); }
  finally { if (btn) btn.disabled = false; }
}

async function runDiscoveryNow() {
  if (discRunning) return;
  const btn = $('#disc-search-now');
  discRunning = true;
  if (btn) { btn.disabled = true; btn.textContent = '⟳ Searching…'; }
  try {
    const body = { profile_id: discActiveProfile ? discActiveProfile.profile_id : '' };
    if (discActiveProfile) body.expected_criteria_revision = discActiveProfile.criteria_revision;
    const r = await api('/api/discovery/run', { method: 'POST', body: JSON.stringify(body) });
    const run = r.run || {};
    toast(`Search done: ${run.found || 0} found · ${run.new || 0} new · ${run.skipped || 0} skipped · ${run.merged_duplicates || 0} merged`);
    await loadDiscovery();
  } catch (err) { toast('Search failed: ' + String((err && err.message) || err)); }
  finally {
    discRunning = false;
    if (btn) { btn.disabled = false; btn.textContent = '⟳ Search now'; }
  }
}

async function discoveryImportRow(btn) {
  if (!btn.dataset.url) return;
  showIntake({discovery:btn.dataset.url,url:btn.dataset.url,country:discActiveProfile?.country_code||''});
}

async function discoverySkipRow(btn) {
  const url = btn.dataset.url;
  const row = btn.closest('.disc-job');
  if (!url || !row) return;
  row.classList.add('dimmed');
  try {
    await api('/api/discovery/jobs/skip', { method: 'POST', body: JSON.stringify({ canonical_apply_url: url }) });
    toast('Skipped — the row stays under the Skipped tab.');
    await loadDiscoveryFeed();
  } catch (err) {
    row.classList.remove('dimmed');
    toast('Skip failed: ' + String((err && err.message) || err));
  }
}

async function loadVault() { let vault; try { vault = await api('/api/answer-vault'); } catch (err) { $('#vault-body').innerHTML = '<p class="empty-note">Vault unavailable.</p>'; return; } const rows = vault.rows || []; const hr = vault.hit_rate || {}; const sum = hr.summary || {}; const suggestions = (hr.keys || []).filter((k) => !k.seeded && k.outstanding > 0).slice(0, 3).map((k) => `<span class="empty-note">consider seeding <span class="mono">${esc(k.canonical_key)}</span> (${k.outstanding} asked)</span>`).join(''); const strip = sum.asked ? `<div class="vault-hitrate"><span class="tag">${Math.round((sum.auto_filled / sum.asked) * 100)}% auto-filled</span><span class="empty-note">${sum.auto_filled} of ${sum.asked} recorded answers came from your vault/profile; ${sum.outstanding} awaiting you.</span>${suggestions}</div>` : ''; $('#vault-body').innerHTML = strip + (rows.length ? rows.map(r => `<div class="vault-row"><span class="mono">${esc(r.canonical_key)}${r.country_code ? ' @ ' + esc(r.country_code) : ''}</span><input type="text" data-vault-key="${esc(r.canonical_key)}" data-vault-country="${esc(r.country_code || '')}" value="${esc(r.answer)}"></div>`).join('') : `<p class="empty-note">${vault.seed_preview && vault.seed_preview.count ? 'No vault rows yet — seed ' + vault.seed_preview.count + ' answer(s) from your profile.' : 'No vault rows yet. Add answers via “Save as reusable answer”, or seed from your profile file.'}</p>`); const seedBtn = document.getElementById('vault-seed'); if (seedBtn) seedBtn.onclick = async () => { seedBtn.disabled = true; try { const r = await api('/api/answer-vault/seed', { method: 'POST', body: '{}' }); toast('Seeded ' + r.seeded + ' answer(s).'); loadVault(); } catch (err) { toast('Seed failed: ' + String((err && err.message) || err)); } finally { seedBtn.disabled = false; } }; }

async function loadResumes() { const rows = await api('/api/resumes'); resumes = Array.isArray(rows) ? rows : (rows.resumes || []); renderResumes(); }
function filteredResumes() { const q = $('#global-search').value.trim().toLowerCase(), country = $('#resume-country-filter').value, domain = $('#resume-domain-filter').value; return resumes.filter((r) => (!country || r.country === country) && (!domain || domainKey(r.domain) === domainKey(domain)) && (!q || [r.profile_id, r.country, r.domain, r.filename].join(' ').toLowerCase().includes(q))); }
function renderResumes() { const list = filteredResumes(); $('#resume-rows').innerHTML = list.length ? list.map((r) => `<tr><td><span class="profile-id">${esc(r.profile_id)}</span><span class="file-label">${esc(r.filename || '')}</span></td><td>${flagSvg(r.country)}${esc(countryLabel(r.country))}</td><td>${esc(domainLabel(r.domain))}</td><td><span class="tag">v${esc(r.version)}</span></td><td>${esc(r.parser_version || '')}</td><td>${esc(r.created_at || '')}</td></tr>`).join('') : '<tr><td colspan="6" class="empty">No base resumes registered.</td></tr>'; $('#profile-count').textContent = resumes.length; $('#market-count').textContent = new Set(resumes.map((r) => r.country)).size; $('#resume-result-count').textContent = `${list.length} of ${resumes.length} base profiles`; }

let jobTab = 'url'; function setJobTab(name) { jobTab = name; $$('[data-jobtab]').forEach((b) => b.classList.toggle('active', b.dataset.jobtab === name)); $$('[data-jobpanel]').forEach((p) => { p.hidden = p.dataset.jobpanel !== name; }); }
let intakeSourceJob = '', intakeDiscovery = '', startOperation = '', profileRequest = 0;
let bulkPreview = null, bulkGeneration = 0, bulkOperation = '', bulkReceipt = null;
function chosenCountry() { return $(jobTab === 'manual' ? '#job-manual-country' : '#job-country').value; }
async function loadIntakeProfiles() {
  const sequence = ++profileRequest, country = chosenCountry();
  $('#job-profile').innerHTML = '<option value="">Loading profiles…</option>'; $('#job-profile-status').textContent = '';
  const templateRegion = $('#job-region');
  templateRegion.replaceChildren(new Option('Choose a résumé template', ''), new Option('US · Letter', 'US'), new Option('EU · A4', 'EU'));
  templateRegion.required = true;
  templateRegion.value = ({US: 'US', DE: 'EU', NL: 'EU', GB: 'EU', IE: 'EU'})[country] || '';
  try {
    const data = await api('/api/intake/profiles?destination_country_code=' + encodeURIComponent(country));
    if (sequence !== profileRequest) return;
    $('#job-profile').innerHTML = '<option value="">Select registered base</option>' + data.profiles.map(p => `<option value="${esc(p.profile_id)}">${esc(p.domain)} · v${esc(p.version)} · ${esc(p.country_code)}</option>`).join('');
    $('#job-profile-status').textContent = data.profiles.length ? 'The selected version is pinned to a new workflow.' : 'No compatible base registered. Upload a PDF or DOCX in Resumes, then reopen this form.';
  } catch (err) { if (sequence === profileRequest) $('#job-profile-status').textContent = err.message; }
}
function showIntake({jobId='', discovery='', country='', url=''} = {}) {
  intakeSourceJob = jobId; intakeDiscovery = discovery; startOperation = crypto.randomUUID();
  setJobTab('url'); $('#job-url').value = url; $('#job-url').required = false; $('#job-url').disabled = !!jobId;
  if (country) $('#job-country').value = country;
  $('#job-error').textContent = ''; $('#job-modal').showModal(); loadIntakeProfiles();
}
async function startJob(e) {
  e.preventDefault(); const button = $('#job-form button[type=submit]'); let body;
  if (intakeSourceJob) body = {job_id:intakeSourceJob};
  else if (jobTab === 'manual') {
    const description = $('#job-description').value;
    if (!description.trim()) throw new Error('Paste a complete job description first.');
    body = {job_description:description, company:$('#job-company').value.trim(),title:$('#job-title').value.trim()};
  } else { const url = $('#job-url').value.trim(); if (!url) throw new Error('Enter a job URL.'); body={job_url:url}; }
  Object.assign(body,{destination_country_code:chosenCountry(),template_region:$('#job-region').value,base_profile_id:$('#job-profile').value,intake_contract:'s3',start_mode:'queued',operation_key:startOperation});
  if (!body.base_profile_id) throw new Error('Select a compatible registered base profile.');
  button.disabled = true; $('#job-error').textContent = '';
  try {
    const result = await api(intakeDiscovery ? '/api/discovery/jobs/import' : '/api/workflows/start',{method:'POST',body:JSON.stringify(intakeDiscovery ? {...body,canonical_apply_url:intakeDiscovery} : body)});
    $('#job-modal').close(); $('#job-form').reset(); $('#job-url').disabled=false; setJobTab('url');
    toast(result.reused ? 'Opened existing workflow; original destination/profile preserved.' : 'Preparation queued. Approval and submission remain separate.');
    await loadWorkflows(); if (intakeDiscovery) await Promise.all([loadDiscoveryFeed(),loadDiscoveryImports()]);
    if ($('#drawer').open) $('#drawer').close(); await openDrawer(result.workflow_id);
  } catch (err) { $('#job-error').textContent=err.message; throw err; } finally { button.disabled=false; }
}
function bulkOptions() { const result={}; if ($('#bulk-country').value) result.default_country=$('#bulk-country').value; if ($('#bulk-profile').value) result.base_profile_id=$('#bulk-profile').value; return result; }
function invalidateBulk() { bulkGeneration++; bulkPreview=null; bulkReceipt=null; bulkOperation=crypto.randomUUID(); $('#bulk-confirm').disabled=true; $('#bulk-retry').hidden=true; $('#bulk-preview').textContent='File/defaults changed. Preview again before importing.'; $('#bulk-error').textContent=''; }
async function bulkProfiles() {
  const seq=bulkGeneration, country=$('#bulk-country').value; $('#bulk-profile').innerHTML='<option value="">No profile default</option>';
  if (!country) return;
  try { const data=await api('/api/intake/profiles?destination_country_code='+encodeURIComponent(country)); if (seq!==bulkGeneration) return; $('#bulk-profile').innerHTML += data.profiles.map(p=>`<option value="${esc(p.profile_id)}">${esc(p.domain)} · v${esc(p.version)}</option>`).join(''); } catch(err) { $('#bulk-error').textContent=err.message; }
}
function renderImportRows(rows, receipt=false) {
  $('#bulk-preview').innerHTML='<table class="compact"><thead><tr><th>Row</th><th>Company / role</th><th>Country / profile</th><th>Outcome</th></tr></thead><tbody>'+rows.map(r=>{const j=r.job||r.normalized||{},p=r.profile_binding||j.profile_binding||{};return `<tr><td>${r.row_number}</td><td>${esc(j.company||r.raw?.Company||'')}<br>${esc(j.title||'')}</td><td>${esc(j.destination_country_code||j.country||r.raw?.Country||r.raw?.country||'Unknown')}<br>${esc(p.profile_id||'No profile selected')}</td><td>${esc(r.status)}${r.duplicate_in_file?' (duplicate in file)':''}<br>${esc(r.message||'')}${receipt&&r.job_id?`<button type="button" data-import-source="${esc(r.job_id)}">Inspect source</button>`:''}</td></tr>`;}).join('')+'</tbody></table>';
  $$('#bulk-preview [data-import-source]').forEach(b=>b.onclick=()=>{$('#bulk-modal').close();openSourceJob(b.dataset.importSource).catch(err=>toast(err.message));});
}
async function bulkImport(e) {
  e.preventDefault(); const file=$('#bulk-file').files[0]; if (!file) return; const sequence=bulkGeneration, form=new FormData(); form.append('file',file);Object.entries(bulkOptions()).forEach(([k,v])=>form.append(k,v));
  $('#bulk-preview-button').disabled=true;$('#bulk-error').textContent='';
  try {
    const result = await api('/api/jobs/import-preview', {method:'POST', body:form});
    if (sequence !== bulkGeneration) return;
    bulkPreview = result.valid ? result : null;
    bulkReceipt = null;
    bulkOperation = crypto.randomUUID();
    $('#bulk-confirm').disabled = !result.valid;
    $('#bulk-retry').hidden = true;
    if (result.rows.length) {
      renderImportRows(result.rows);
      if (!result.valid) $('#bulk-error').textContent = 'No importable rows. Check the issues below and preview the corrected file.';
    } else {
      $('#bulk-preview').textContent = '';
      $('#bulk-error').textContent = 'No job rows found. Use the CSV or Excel import template and include at least one job.';
    }
  } catch (error) {
    if (sequence === bulkGeneration) $('#bulk-error').textContent = error.message;
    throw error;
  } finally {
    $('#bulk-preview-button').disabled = false;
  }
}
async function confirmBulk(retry=false) {
  if (!bulkPreview) return; const file=$('#bulk-file').files[0]; if(!file) return; const sequence=bulkGeneration;
  const hash=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',await file.arrayBuffer()))).map(b=>b.toString(16).padStart(2,'0')).join('');
  if(sequence!==bulkGeneration) return;
  $('#bulk-confirm').disabled=true;$('#bulk-retry').disabled=true;$('#bulk-error').textContent='';
  ['bulk-file','bulk-country','bulk-profile','bulk-preview-button'].forEach(id=>$('#'+id).disabled=true);
  try { const result=await api('/api/jobs/import-confirm',{method:'POST',body:JSON.stringify({preview_token:bulkPreview.preview_token,file_hash:hash,...bulkOptions(),operation_key:bulkOperation,retry_failed:retry})}); if(sequence!==bulkGeneration) return; bulkReceipt=result;renderImportRows(result.rows,true);$('#bulk-retry').hidden=!result.summary.failed;toast(`Sources: ${result.summary.created} created, ${result.summary.reused} reused, ${result.summary.failed} failed. No workflows started.`);await loadWorkflows(); }
  catch(err){$('#bulk-error').textContent=err.message;$('#bulk-confirm').disabled=false;throw err;} finally{$('#bulk-retry').disabled=false;['bulk-file','bulk-country','bulk-profile','bulk-preview-button'].forEach(id=>$('#'+id).disabled=false);}
}
async function uploadResume(e) { e.preventDefault(); const file = $('#resume-file').files[0]; if (!file) return; const form = new FormData(); form.append('file', file); form.append('target_country', $('#resume-country').value); form.append('target_domain', $('#resume-domain').value); const result = await api('/api/resumes/upload', { method: 'POST', body: form }); $('#resume-form').reset(); toast(`Registered ${result.profile_id}`); await loadResumes(); }
async function startWorkflowForJob(jobId) { const data=await api('/api/source-jobs/'+encodeURIComponent(jobId)); showIntake({jobId,country:data.destination_country_code||data.country,url:data.source?.url||''}); }

function exportCsv() { window.location.assign('/api/workflows/export-csv'); }

function bind() {
  window.addEventListener('hashchange', () => setView((location.hash || '#home').slice(1)));
  $$('[data-nav]').forEach((a) => a.onclick = () => setView(a.dataset.nav));
  // W7 (G17): collapsible rail (topbar toggle; rail itself is the 62px icon rail).
  $('#rail-toggle').onclick = () => { const hiddenNow = $('#shell').classList.toggle('rail-hidden'); $('#rail-toggle').setAttribute('aria-expanded', String(!hiddenNow)); };
  $('#global-search').addEventListener('input', () => activeView === 'resumes' ? renderResumes() : activeView === 'jobs' ? renderWorkflows() : activeView === 'discovery' ? loadDiscoveryFeed().catch(() => {}) : null);
  $('#home-refresh').onclick = () => { refreshHealth().catch(() => {}); return readView('home', loadHome); }; $('#approvals-refresh').onclick = () => readView('approvals', loadApprovals); $('#needs-refresh').onclick = () => readView('needs', loadNeeds); $('#settings-refresh').onclick = () => readView('settings', loadSettings);
  $('#new-job').onclick = () => showIntake(); $('#bulk-import').onclick = () => $('#bulk-modal').showModal(); $('#export-csv').onclick = exportCsv; $('#upload-resume').onclick = () => { const section = $('#resume-upload-inline'); section.scrollIntoView({ block: 'start', behavior: 'smooth' }); $('#resume-file').focus({ preventScroll: true }); };
  $$('[data-close]').forEach((b) => b.onclick = () => $('#' + b.dataset.close).close()); $$('[data-jobtab]').forEach((b) => b.onclick = () => { setJobTab(b.dataset.jobtab); loadIntakeProfiles(); });
  ['job-country','job-manual-country'].forEach(id=>$('#'+id).onchange=()=>{startOperation=crypto.randomUUID();loadIntakeProfiles();});
  $('#job-form').addEventListener('input',()=>{startOperation=crypto.randomUUID();});
  $('#bulk-file').onchange=invalidateBulk; $('#bulk-country').onchange=()=>{invalidateBulk();bulkProfiles();}; $('#bulk-profile').onchange=invalidateBulk;
  $('#bulk-confirm').onclick=()=>confirmBulk().catch(err=>toast(err.message)); $('#bulk-retry').onclick=()=>confirmBulk(true).catch(err=>toast(err.message));
  $('#job-form').onsubmit = (e) => startJob(e).catch((err) => toast(err.message)); $('#bulk-form').onsubmit = (e) => bulkImport(e).catch((err) => toast(err.message)); $('#resume-form').onsubmit = (e) => uploadResume(e).catch((err) => toast(err.message));
  $('#refresh').onclick = () => loadWorkflows().catch((err) => toast(err.message)); $('#refresh-resumes').onclick = () => loadResumes().catch((err) => toast(err.message)); ['country-filter','status-filter'].forEach((id) => $('#' + id).onchange = () => { page = 1; renderWorkflows(); }); ['resume-country-filter','resume-domain-filter'].forEach((id) => $('#' + id).onchange = renderResumes);
  $('#reset-workflows').onclick = () => { $('#country-filter').value = ''; $('#status-filter').value = ''; activeTab = 'all'; page = 1; renderWorkflows(); }; $('#reset-resumes').onclick = () => { $('#resume-country-filter').value = ''; $('#resume-domain-filter').value = ''; renderResumes(); };
  $('#prev').onclick = () => { if (page > 1) { page -= 1; renderWorkflows(); } }; $('#next').onclick = () => { page += 1; renderWorkflows(); };

  // The workflow drawer previews the draft bound to this workflow.
  document.addEventListener('click', async (e) => {
    const sampleBtn = e.target.closest && e.target.closest('#template-sample');
    const wf = sampleBtn?.dataset.workflow;
    if (!wf) return;
    sampleBtn.disabled = true;
    try {
      const query = '/api/templates/sample?region=' + encodeURIComponent(sampleBtn.dataset.region || 'US')
        + '&workflow_id=' + encodeURIComponent(wf);
      await openTemplatePreview(async () => {
        const draftPreview = await api(query);
        if (draftPreview.actual !== true) throw new Error('The workflow draft is unavailable.');
        return draftPreview;
      });
    } catch (err) { toast('Template preview unavailable: ' + String(err.message || err)); }
    finally { sampleBtn.disabled = false; }
  });

  // W7 (G18): view tabs (client presets), server-side sort via header buttons,
  // column picker with localStorage persistence, review-first-selected.
  $$('[data-view]').forEach((b) => b.onclick = () => { activeTab = b.dataset.view; page = 1; renderWorkflows(); });
  $$('.sort[data-sort]').forEach((b) => b.onclick = (e) => { e.stopPropagation(); const key = b.dataset.sort; if (sortKey === key) sortDir = sortDir === 'asc' ? 'desc' : 'asc'; else { sortKey = key; sortDir = key === 'role' ? 'asc' : 'desc'; } page = 1; loadWorkflows().catch((err) => toast(err.message)); });
  $('#column-options').innerHTML = Object.entries(columns).map(([key, on]) => `<label><input type="checkbox" data-column="${key}"${on ? ' checked' : ''}>${esc(COLUMN_NAMES[key])}</label>`).join('');
  $('#column-options').addEventListener('change', (e) => { const key = e.target.dataset.column; if (!key) return; columns[key] = e.target.checked; try { localStorage.setItem('gce-columns', JSON.stringify(columns)); } catch (_) {} renderWorkflows(); });
  $('#review-selected').onclick = () => { const first = [...selectedIds][0]; if (first) openDrawer(first).catch((err) => toast(err.message)); };
  $('#rows').onclick = (e) => {
    const inspector = e.target.closest('[data-inspect-row]');
    if (inspector) { e.stopPropagation(); (inspector.dataset.kind === 'source_job' ? openSourceJob(inspector.dataset.inspectRow) : openDrawer(inspector.dataset.inspectRow)).catch((err) => toast(err.message)); return; }
    const proofBtn = e.target.closest('[data-proof]');
    if (proofBtn) { e.stopPropagation(); openDrawer(proofBtn.dataset.proof, 'proof').catch((err) => toast(err.message)); return; }
    if (e.target.closest('a,input,select,button')) return;
    const row = e.target.closest('[data-id]'); if (!row) return;
    if (row.dataset.job === '1') { row.focus(); openSourceJob(row.dataset.id).catch((err) => toast(err.message)); } else { row.focus(); openDrawer(row.dataset.id).catch((err) => toast(err.message)); }
  };
  $('#rows').onkeydown = (e) => { if (e.target.matches('tr') && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); const row = e.target; if (row.dataset.job === '1') openSourceJob(row.dataset.id).catch((err) => toast(err.message)); else openDrawer(row.dataset.id).catch((err) => toast(err.message)); } };
  $('#select-all').onchange = (e) => { $$('#rows .row-select:not(:disabled)').forEach((c) => { c.checked = e.target.checked; if (c.checked) selectedIds.add(c.dataset.id); else selectedIds.delete(c.dataset.id); const tr = c.closest('tr'); if (tr) tr.classList.toggle('selected', c.checked); }); updateBulkBar(); };
  $('#rows').addEventListener('change', (e) => { const cb = e.target.closest('.row-select'); if (cb) { if (cb.checked) selectedIds.add(cb.dataset.id); else selectedIds.delete(cb.dataset.id); const tr = cb.closest('tr'); if (tr) tr.classList.toggle('selected', cb.checked); updateBulkBar(); return; } });
  $('#bulk-status').innerHTML = statusOptionsHtml('', 'Select tracking status'); $('#bulk-apply').onclick = () => applyBulkStatus().catch((e) => toast(e.message)); $('#bulk-clear').onclick = clearSelection;
  // Drawer: tabs, proof entry point, overlay-click close, focus return,
  // keyboard tabs, two-click reject (doc 05 §5.4).
  $('#drawer-refresh').onclick = async () => {
    if (!drawerRecordIdentity || !$('#drawer').open) return;
    const record = drawerRecordIdentity, sequence = drawerReadSequence;
    const tab = $('.tabs [aria-selected="true"]').dataset.tab;
    $('#drawer').setAttribute('aria-busy', 'true'); $('#drawer-refresh').disabled = true;
    await loadWorkflows();
    if (sequence !== drawerReadSequence || !$('#drawer').open) return;
    await inspectRecord(record.id, tab, record.sourceJob);
  };
  window.addEventListener('resize', () => { const focused = document.activeElement; if (focused && focused.closest('#rail')) requestAnimationFrame(() => focused.scrollIntoView({block:'nearest',inline:'nearest'})); });
  $('#source-start').onclick = () => { if (current && current.record_type === 'source_job') startWorkflowForJob(current.job_id).catch((err) => toast(err.message)); };
  $('#rail').addEventListener('keydown', (e) => { if (!['ArrowRight','ArrowLeft','ArrowDown','ArrowUp','Home','End'].includes(e.key)) return; const links = $$('#rail a'); const index = links.indexOf(e.target); if (index < 0) return; e.preventDefault(); const next = e.key === 'Home' ? 0 : e.key === 'End' ? links.length - 1 : (index + (['ArrowRight','ArrowDown'].includes(e.key) ? 1 : -1) + links.length) % links.length; links[next].focus(); links[next].scrollIntoView({block:'nearest',inline:'nearest'}); });
  $('#drawer').addEventListener('keydown', (e) => { if (e.key !== 'Tab') return; const controls = [...$('#drawer').querySelectorAll('a[href],button:not(:disabled),input:not(:disabled),select:not(:disabled),textarea:not(:disabled),summary,[tabindex]')].filter((el) => el.tabIndex >= 0 && el.getClientRects().length); const first = controls[0], last = controls[controls.length - 1]; if (!first) return; if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); } else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); } });
  $('#close-drawer').onclick = () => requestDrawerClose();
  $('#show-pipeline').onclick = () => setTab('pipeline');
  // Collapsible nested diff boxes (L1 sections / L2 entities).
  document.body.addEventListener('click', (e) => { const btn = e.target.closest('[data-collapse]'); if (btn) { const box = btn.parentElement; if (box) box.classList.toggle('collapsed'); } });
  document.body.addEventListener('change', (e) => { const mapping = e.target.closest('[data-map]'); if (!mapping) return; const card = mapping.closest('.question-card'); const button = card && card.querySelector('[data-answer]'); if (button) button.dataset.key = mapping.value; const save = card && card.querySelector('[data-save]'); if (save && ['race_ethnicity', 'gender', 'veteran_status', 'disability_status'].includes(mapping.value)) save.checked = false; });
  $$('[data-tab]').forEach((b) => b.onclick = () => setTab(b.dataset.tab));
  $('#show-proof').onclick = () => setTab('proof');
  $('#drawer').addEventListener('keydown', (e) => { if (e.target.closest('.tabs') && ['ArrowRight', 'ArrowLeft', 'Home', 'End'].includes(e.key)) tabKeydown(e); });
  $('#drawer').addEventListener('click', (e) => { if (e.target === $('#drawer') && e.clientX < $('#drawer').getBoundingClientRect().left) requestDrawerClose(); });
  $('#drawer').addEventListener('cancel', (e) => { if (typographyDirty) { e.preventDefault(); requestDrawerClose(); } });
  $('#drawer').addEventListener('close', () => {
    // A native close event can be queued until after another record has opened.
    // Only invalidate the read owned by a drawer that is still closed; a late
    // close event must not strand the new open record in Loading forever.
    if ($('#drawer').open) return;
    drawerReadSequence += 1; drawerRecordIdentity = null; restoreDrawerFocus(); resetRejectButton();
  });
  $('#approve').onclick = () => decide('APPROVE').catch((e) => toast(e.message));
  $('#regenerate').onclick = () => decide('HOLD').catch((e) => toast(e.message));
  // W7 (§5.4): destructive Reject requires a second confirming click.
  $('#reject').onclick = () => {
    if ($('#reject').disabled) return;
    if (!$('#reject').classList.contains('confirm-reject')) {
      $('#reject').classList.add('confirm-reject'); $('#reject').textContent = 'Confirm reject';
      $('#drawer-message').textContent = 'Click again to record the rejection.';
      clearTimeout(rejectTimer); rejectTimer = setTimeout(resetRejectButton, 4000);
      return;
    }
    clearTimeout(rejectTimer); resetRejectButton();
    decide('REJECT').catch((e) => toast(e.message));
  };
  document.body.addEventListener('click', async (e) => { const verifyBtn = e.target.closest('[data-verify-destination]'); if (verifyBtn) return verifyDestination(verifyBtn); const goBtn = e.target.closest('[data-go-apply]'); if (goBtn) { goBtn.disabled = true; try { const r = await api('/api/workflows/' + encodeURIComponent(goBtn.dataset.goApply) + '/go-apply', { method: 'POST', body: '{}' }); toast(r.dedupe_key && r.status !== 'pending' ? 'Go Apply queued — this application is already queued.' : 'Go Apply queued — the headed browser starts when the worker drains it.'); if (current) await openDrawer(current.workflow_id, 'application'); } catch (err) { toast('Go Apply failed: ' + String((err && err.message) || err)); } finally { goBtn.disabled = false; } return; } const resumeBtn = e.target.closest('[data-go-apply-resume]'); if (resumeBtn) { resumeBtn.disabled = true; try { await api('/api/workflows/' + encodeURIComponent(resumeBtn.dataset.goApplyResume) + '/go-apply-resume', { method: 'POST', body: '{}' }); toast('Resume requested — the agent re-observes the page and continues.'); if (current) await openDrawer(current.workflow_id, 'application'); } catch (err) { toast('Resume failed: ' + String((err && err.message) || err)); } finally { resumeBtn.disabled = false; } return; } const man = e.target.closest('[data-manual]'); if (man) { man.disabled = true; try { await handleManually(man.dataset.manual, man.dataset.action); } catch (err) { toast('Action failed: ' + String((err && err.message) || err)); } finally { man.disabled = false; } return; } const open = e.target.closest('[data-open]'); if (open) return (open.dataset.recordType === 'source_job' ? openSourceJob(open.dataset.open) : openDrawer(open.dataset.open)).catch((err) => toast(err.message)); const evl = e.target.closest('[data-proof-link]'); if (evl) { e.preventDefault();s5EvidenceTarget=evl.dataset.proofLink;history.replaceState(null,'','#proof:'+encodeURIComponent(current.workflow_id)+'/'+encodeURIComponent(s5EvidenceTarget));setTab('proof'); return; } const ans = e.target.closest('[data-answer]'); if (ans) { ans.disabled = true; try { const qid = ans.dataset.answer; const save = document.querySelector(`[data-save="${CSS.escape(qid)}"]`); await api('/api/needs-input/' + encodeURIComponent(qid) + '/answer', { method: 'POST', body: JSON.stringify({ value: readTypedValue(qid), workflow_id: ans.dataset.workflow, canonical_key: ans.dataset.key, save_for_future_use: !!(save && save.checked) }) }); toast('Answer saved'); await loadNeeds(); } catch (err) { toast('Answer failed: ' + String((err && err.message) || err)); } finally { ans.disabled = false; } return; }
  // G3 (Astra): suggestion propose / pre-select / dismiss — the human's Save
  // stays the only path to a persisted answer (server re-validates anyway).
  const sugBtn = e.target.closest('[data-suggest]'); if (sugBtn) { sugBtn.disabled = true; try { const r = await api('/api/needs-input/' + encodeURIComponent(sugBtn.dataset.suggest) + '/suggest', { method: 'POST', body: '{}' }); if (r.llm_suggestion && r.llm_suggestion.proposed_exact_option) toast('Suggestion ready — review it and press Save answer yourself.'); else toast(r.reason || 'No suggestion — answer manually.'); await loadNeeds(); } catch (err) { toast('Suggestion unavailable: ' + String((err && err.message) || err)); } finally { sugBtn.disabled = false; } return; }
  const useSug = e.target.closest('[data-use-suggestion]'); if (useSug) { const sel = document.querySelector(`[data-value="${CSS.escape(useSug.dataset.useSuggestion)}"]`); if (sel) { sel.value = useSug.dataset.option; sel.dispatchEvent(new Event('change', { bubbles: true })); toast('Pre-selected for review — press Save answer to commit.'); } else { toast('Open this card to review the suggestion.'); } return; }
  const disSug = e.target.closest('[data-dismiss-suggestion]'); if (disSug) { disSug.disabled = true; try { await api('/api/needs-input/' + encodeURIComponent(disSug.dataset.dismissSuggestion) + '/dismiss-suggestion', { method: 'POST', body: '{}' }); toast('Suggestion dismissed.'); await loadNeeds(); } catch (err) { toast('Could not dismiss: ' + String((err && err.message) || err)); } finally { disSug.disabled = false; } return; }
  const batchBtn = e.target.closest('[data-answer-batch]'); if (batchBtn) { batchBtn.disabled = true; try { const batch = snapshotBatchFor(batchBtn); await answerBatch(batch); } catch (err) { toast('Save All failed: ' + String((err && err.message) || err)); } finally { batchBtn.disabled = false; } return; } const appr = e.target.closest('[data-approval]'); if (appr) { appr.disabled = true; try { const result = await api('/api/approvals/' + encodeURIComponent(appr.dataset.approval) + '/resolve', { method: 'POST', body: JSON.stringify({ action: appr.dataset.action, request_revision: Number(appr.dataset.rev || 1) }) }); const exec = result.application_execution; if (exec && exec.stale) toast(exec.reason || 'Plan changed; review the latest plan.'); else if (exec) toast(exec.status === 'DRY_RUN' ? 'Dry run completed - application was not externally submitted.' : (exec.status || exec.reason || 'Submitted')); else toast(((result.resolution && result.resolution.status) || 'Decision recorded')); await loadApprovals(); } catch (err) { toast(classifyDecisionError(err).toast); } finally { appr.disabled = false; } return; } const plan = e.target.closest('[data-submit-plan]'); if (plan) { plan.disabled = true; try { const r = await api('/api/application-plans/' + encodeURIComponent(plan.dataset.submitPlan) + '/submit-approval', { method: 'POST', body: '{}' }); toast('Submit approval requested: ' + r.approval.approval_id); if(activeView==='approvals')await loadApprovals(); if (current && $('#drawer').open) await openDrawer(current.workflow_id); } catch (err) { toast(classifyDecisionError(err).toast); } finally { plan.disabled = false; } } });
  document.addEventListener('keydown', (e) => { if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); $('#global-search').focus(); } });
  // ---- Discovery view (stage 4) ----
  $$('[data-disc-view]').forEach((b) => b.onclick = () => {
    discTab = b.dataset.discView; discPage = 1;
    $$('[data-disc-view]').forEach((x) => { x.classList.toggle('active', x === b); x.setAttribute('aria-pressed', String(x === b)); });
    loadDiscoveryFeed().catch((err) => toast(err.message));
  });
  const discSearchBtn = $('#disc-search-now'); if (discSearchBtn) discSearchBtn.onclick = () => runDiscoveryNow().catch((err) => toast(err.message));
  const discRefreshBtn = $('#disc-refresh'); if (discRefreshBtn) discRefreshBtn.onclick = () => loadDiscovery().catch((err) => toast(err.message));
  const discSaveBtn = $('#disc-save-profile'); if (discSaveBtn) discSaveBtn.onclick = () => saveDiscoveryProfile().catch((err) => toast(err.message));
  const xraySite = $('#disc-xray-site');
  if (xraySite) xraySite.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter') return;
    let v = e.target.value.trim().toLowerCase();
    if (!v) return;
    if (!v.startsWith('site:')) v = 'site:' + v;
    if (!discXsites.includes(v)) discXsites.push(v);
    e.target.value = '';
    renderDiscoveryXrayChips();
    scheduleDiscoveryXrayPreview();
  });
  ['disc-xray-role', 'disc-xray-loc'].forEach((id) => { const el = $('#' + id); if (el) el.addEventListener('input', scheduleDiscoveryXrayPreview); });
  document.addEventListener('click', (e) => {
    const pop = $('#dv-sites-pop');
    if (pop && !pop.hidden && !pop.contains(e.target)) { pop.hidden = true; const b = $('#dv-sites-btn'); if (b) b.setAttribute('aria-expanded', 'false'); }
  });
  document.body.addEventListener('click', async (e) => {
    const runBtn = e.target.closest('[data-discovery-run]');
    if (runBtn) { runBtn.disabled = true; try { await runDiscoveryNow(); } catch (err) { toast(err.message); } finally { runBtn.disabled = false; } return; }
    const xrm = e.target.closest('[data-xray-remove]');
    if (xrm) { discXsites.splice(Number(xrm.dataset.xrayRemove) || 0, 1); renderDiscoveryXrayChips(); scheduleDiscoveryXrayPreview(); return; }
    const imp = e.target.closest('.disc-import');
    if (imp) { imp.disabled = true; try { await discoveryImportRow(imp); } catch (err) { toast(err.message); } finally { imp.disabled = false; } return; }
    const skp = e.target.closest('.disc-skip');
    if (skp) { skp.disabled = true; try { await discoverySkipRow(skp); } catch (err) { toast(err.message); } finally { skp.disabled = false; } return; }
  });
}

// S4: one typed renderer and private draft/session contract for main and drawer.
const s4Questions = new Map(), s4Cards = new WeakMap(), s4Groups = new WeakMap();
const s4Pending = new Set(); let s4VaultRows = [], s4CardSequence=0;
function s4QuestionCard(q) {
  s4Questions.set(q.question_id,q);
  return `<article class="question-card" data-question-card="${esc(q.question_id)}"><header><strong>${esc(q.question || 'Question')}</strong><span>${esc(q.control || '')}</span></header>${controlForQuestion({...q,_surface:++s4CardSequence})}${saveFutureControl(q)}<p class="muted small" data-draft-status role="status">Loading private draft…</p><div data-draft-recovery></div><button type="button" class="small" data-draft-retry hidden>Retry private draft</button><button class="primary" disabled data-answer="${esc(q.question_id)}" data-workflow="${esc(q.workflow_id)}" data-key="${esc(q.canonical_key || '')}" data-options-hash="${esc(q.options_hash || '')}">Save answer</button></article>`;
}
function renderInlineQuestion(q) { return s4QuestionCard({...q,workflow_id:q.workflow_id || app_workflow_id()}); }
function controlForQuestion(q) {
 const id=esc(q.question_id),opts=(q.options || []).map(o=>typeof o==='object'?(o.label || o.value || ''):o).filter(Boolean);
 if (q.control==='checkbox' && !opts.length) return `<label><input type="checkbox" data-value="${id}" data-boolean="1"> ${esc(q.question || 'Confirm')}</label>`;
 const multi=['multiselect','listbox'].includes(q.control) || (q.control==='checkbox' && opts.length>1);
 if (opts.length && (multi || q.control==='radio' || q.control==='checkbox')) return `<fieldset class="typed-choice" data-typed="${id}" data-multi="${multi?'1':'0'}"><legend>${esc(q.question)} — ${multi?'Select all that apply':'Choose one'}</legend>${opts.map(o=>`<label class="typed-option"><input type="${multi?'checkbox':'radio'}" name="s4-${id}-${q._surface || 'question'}" data-value="${id}" value="${esc(o)}"> ${esc(o)}</label>`).join('')}</fieldset>`;
 if (opts.length) return `<label class="s4-answer">Answer<select aria-label="${esc(q.question)}" data-value="${id}"><option value="">Choose an answer</option>${opts.map(o=>`<option value="${esc(o)}">${esc(o)}</option>`).join('')}</select></label>`;
 if (['radio','select','combobox','multiselect','listbox'].includes(q.control)) return '<p class="state-note">No complete offered options available. Refresh options or resume the headed browser.</p>';
 const initial=q.reason==='validation_error' && q.expected_answer!=null?String(q.expected_answer):String(q.llm_draft || '');
 return `<label class="s4-answer">Answer<textarea aria-label="${esc(q.question)}" data-value="${id}" rows="3">${esc(initial)}</textarea></label>${q.llm_draft?'<p class="muted small">Evidence-based suggestion — review before saving.</p>':''}`;
}
function readTypedValue(qid,root=document) {
 const selector=`[data-value="${CSS.escape(qid)}"]`,els=Array.from(root.querySelectorAll(selector));
 if (!els.length)return '';
 if (els[0].dataset.boolean)return els[0].checked;
 const fieldset=els[0].closest('[data-typed]');
 if (fieldset){const values=els.filter(x=>x.checked).map(x=>x.value);return fieldset.dataset.multi==='1'?values:(values[0] || '');}
 return els[0].multiple?Array.from(els[0].selectedOptions).map(x=>x.value):els[0].value;
}
function s4Apply(card,qid,value) {
 const els=Array.from(card.querySelectorAll(`[data-value="${CSS.escape(qid)}"]`));
 if (!els.length)return;
 if (els[0].dataset.boolean){els[0].checked=value===true;return;}
 if (els[0].closest('[data-typed]')){const values=Array.isArray(value)?value:[value];els.forEach(x=>x.checked=values.includes(x.value));return;}
 if(typeof value==='string')els[0].value=value;
}
function s4Preferences(card,qid) {
 const save=card.querySelector(`[data-save="${CSS.escape(qid)}"]`),mapping=card.querySelector(`[data-map="${CSS.escape(qid)}"]`);
 return {save_for_future_use:!!save?.checked,canonical_key:mapping?mapping.value:(s4Questions.get(qid)?.canonical_key || '')};
}
function s4Draft(card) {
 const qid=card.dataset.questionCard,q=s4Questions.get(qid),state=s4Cards.get(card);
 if(!q || !state)return Promise.resolve();
 const value=readTypedValue(qid,card),preferences=s4Preferences(card,qid);state.dirty=true;
 const status=card.querySelector('[data-draft-status]');status.textContent='Saving private draft…';
  const task=(state.pending || Promise.resolve()).catch(()=>{}).then(async()=>{
   try {
    // A human can use a visible suggestion while refreshed draft hydration is
    // still in flight. Wait for its real revision; never manufacture revision0.
    await state.hydration;
    if(state.hydrationError)throw new Error(state.hydrationError);
    const res=await api('/api/needs-input/'+encodeURIComponent(qid)+'/draft',{method:'POST',keepalive:true,body:JSON.stringify({workflow_id:q.workflow_id,value,preferences,options_hash:q.options_hash,question_revision:q.question_revision,draft_revision:state.revision})});
   state.revision=res.draft.revision;state.conflicted=false;card.querySelector('[data-draft-retry]').hidden=true;status.textContent='Private draft saved — no answer or work queued.';
  } catch(err) {state.conflicted=true;card.querySelector('[data-draft-retry]').hidden=false;status.textContent='Draft save needs review: '+err.message+'. Your edit remains in this form. Retry, or Refresh to compare saved drafts.';}
 });state.pending=task;s4Pending.add(task);task.finally(()=>s4Pending.delete(task));return task;
}
async function s4Hydrate(root) {
 const cards=Array.from(root.querySelectorAll('[data-question-card]'));
 for(const card of cards){
  const qid=card.dataset.questionCard,q=s4Questions.get(qid);if(!q)continue;
   let hydrated;const state={revision:0,dirty:false,pending:Promise.resolve(),hydration:new Promise(resolve=>hydrated=resolve)};s4Cards.set(card,state);
  try {
   const {draft}=await api('/api/needs-input/'+encodeURIComponent(qid)+'/draft?workflow_id='+encodeURIComponent(q.workflow_id));
   if(draft){state.revision=draft.revision;
    if(!state.dirty && !draft.stale){s4Apply(card,qid,draft.value);const p=draft.preferences || {};const save=card.querySelector('[data-save]'),mapping=card.querySelector('[data-map]');if(save && 'save_for_future_use' in p)save.checked=p.save_for_future_use;if(mapping && p.canonical_key!==undefined)mapping.value=p.canonical_key;}
    const recovery=[...(draft.stale?[{value:draft.value,reason:'Question or offered options changed; retained draft'}]:[]),...(draft.conflicts || [])];
    card.querySelector('[data-draft-recovery]').innerHTML=recovery.map(x=>`<details class="state-note"><summary>${esc(x.reason)}</summary><pre style="white-space:pre-wrap">${esc(JSON.stringify(x.value))}</pre><p>Review against current options before saving. The retained copy is not an answer.</p></details>`).join('');
    card.querySelector('[data-draft-status]').textContent=draft.stale?'Retained draft needs review.':'Private draft restored.';
   } else card.querySelector('[data-draft-status]').textContent='Edits are private drafts until you save an answer.';
   }catch(err){state.hydrationError='Draft unavailable; Refresh before saving: '+err.message;card.querySelector('[data-draft-status]').textContent=state.hydrationError;}
   finally{hydrated();}
 }
 for(const group of root.querySelectorAll('[data-question-group]')){
  const shown={};for(const card of group.querySelectorAll('[data-question-card]')){const q=s4Questions.get(card.dataset.questionCard);shown[q.question_id]={question_revision:q.question_revision};}
  if(!Object.keys(shown).length)continue;
  try{const snapshot=await api('/api/needs-input/snapshot',{method:'POST',body:JSON.stringify({workflow_id:group.dataset.questionGroup,questions:shown})});s4Groups.set(group,snapshot);group.querySelectorAll('[data-answer],[data-answer-batch]').forEach(x=>x.disabled=false);}
  catch(err){group.querySelector('[data-group-status]').textContent='Questions changed; reload to capture a fresh list. Drafts are retained.';}
 }
}
function s4Group(wf,questions,title,saved=[]) {
 return `<section class="panel" data-question-group="${esc(wf)}"><header class="s4-application-head"><h3>${esc(title || 'Application')}</h3><span class="muted small">${esc(wf)}</span></header><p class="muted small" data-group-status>${questions.length} displayed question(s) · Save All affects only this application.</p>${questions.length?'<button class="primary" disabled data-answer-batch="1" data-workflow="'+esc(wf)+'">Save All</button>':''}${questions.map(s4QuestionCard).join('')}<button type="button" data-question-refresh>Refresh questions</button>${saved.length?`<details class="saved-answers" open><summary>${saved.length} saved human answer(s) — not verified portal fills</summary>${saved.map(x=>`<p><strong>${esc(x.question)}</strong>: ${esc(typeof x.value==='string'?x.value:JSON.stringify(x.value))}</p>`).join('')}</details>`:''}</section>`;
}
const s4AttentionRenderer=renderNeedsQuestion;
async function loadNeeds() {
 await Promise.allSettled([...s4Pending]);
 const data=await api('/api/needs-input');const companies=new Map();
 const add=(q,saved)=>{const company=q.company || (saved ? 'Saved answers from earlier applications' : 'Unknown company');if(!companies.has(company))companies.set(company,new Map());const apps=companies.get(company);if(!apps.has(q.workflow_id))apps.set(q.workflow_id,{questions:[],saved:[],title:q.role || (saved ? 'Unlinked earlier application' : q.workflow_id)});apps.get(q.workflow_id)[saved?'saved':'questions'].push(q);};
 (data.questions || []).filter(q=>q.kind==='application_question').forEach(q=>add(q,false));
 (data.saved_answers || []).forEach(q=>add(q,true));
 $('#needs-body').innerHTML=[...companies].map(([company,apps])=>`<section class="company-question-group"><h2>${esc(company)}</h2>${[...apps].map(([wf,a])=>s4Group(wf,a.questions,a.title,a.saved)).join('')}</section>`).join('')+(data.questions || []).filter(q=>q.kind!=='application_question').map(s4AttentionRenderer).join('') || '<p class="empty-note">No input required.</p>';
 await s4Hydrate($('#needs-body'));await refreshCounts();
}
const s4OriginalApplication=s4LegacyApplication;
function renderApplication(app){
 if(!app || !app.ok)return s4OriginalApplication(app);
 const copy={...app,pending_questions:[]};
 const saved=(app.questions || []).filter(q=>q.status==='resolved' && q.answer_source==='user_response').map(q=>({...q,value:JSON.parse(q.answer_value_json || 'null')}));
 return s4Group(app.workflow_id,app.pending_questions || [],app.role || 'Application',saved)+s4OriginalApplication(copy);
}
async function s4Submit(group,selected){
 await Promise.allSettled([...s4Pending]);const snapshot=s4Groups.get(group);if(!snapshot)throw new Error('Capture unavailable; refresh this application');
 const answers={};for(const card of group.querySelectorAll('[data-question-card]')){const qid=card.dataset.questionCard;if(card.dataset.saved==='1' || card.querySelector('[data-value]:disabled'))continue;if(selected && qid!==selected)continue;const st=s4Cards.get(card);if(st?.conflicted)throw new Error('A conflicting draft needs review before saving; reload to compare retained edits');answers[qid]={value:readTypedValue(qid,card),...s4Preferences(card,qid)};}
 const body={workflow_id:group.dataset.questionGroup,snapshot_id:snapshot.snapshot_id,operation_id:crypto.randomUUID(),answers};
 // Retain the exact operation body until an acknowledged response, including a lost response retry.
 const key=selected || '*';const state=s4Groups.get(group);state.operations=state.operations || new Map();const fingerprint=JSON.stringify(answers);
 let op=state.operations.get(key);if(!op || op.fingerprint!==fingerprint){op={fingerprint,body};state.operations.set(key,op);}
 const result=await api('/api/needs-input/answer-batch',{method:'POST',body:JSON.stringify(op.body)});
 let failures=0;
 for(const [qid,outcome] of Object.entries(result.results || {})){
  const card=group.querySelector(`[data-question-card="${CSS.escape(qid)}"]`);if(!card)continue;
  const status=card.querySelector('[data-draft-status]');
  if(outcome.ok && !outcome.skipped_optional){const q=s4Questions.get(qid),value=answers[qid].value;card.dataset.saved='1';card.innerHTML=`<header><strong>${esc(q?.question || 'Question')}</strong><span>Saved</span></header><p>${esc(typeof value==='string'?value:JSON.stringify(value))}</p><p class="muted small" role="status">Saved human answer — not a verified portal fill.</p>`;}else if(!outcome.ok){failures++;status.textContent='Not saved: '+outcome.error+'. Your draft is retained.';}
 }
 const summary=`${result.resolved} answer(s) saved; ${result.pending_questions} required question(s) remain. ${result.preparation_queued?'Preparation queued.':'No preparation queued.'} Saved is not portal verification.`;
 group.querySelector('[data-group-status]').textContent=summary;group.querySelector('[data-group-status]').tabIndex=-1;group.querySelector('[data-group-status]').focus();toast(failures?'Partial save — '+summary:summary);
 return result;
}
async function seedVaultFromProfile() {
  const button = $('#vault-seed');
  const status = $('#vault-seed-status');
  if (button.disabled) return;

  button.disabled = true;
  button.setAttribute('aria-busy', 'true');
  status.textContent = 'Reading config/my_profile.yaml…';
  try {
    const result = await api('/api/answer-vault/seed', {method:'POST', body:'{}'});
    if (result.seeded === 0) {
      status.textContent = 'No answers were seeded. Add a supported key and a nonempty answer under answers_seed in config/my_profile.yaml, then try again.';
      return;
    }

    const refreshed = await loadVault();
    const count = result.seeded;
    status.textContent = `Seeded ${count} ${count === 1 ? 'answer' : 'answers'} from config/my_profile.yaml.`;
    if (!refreshed) status.textContent += ' Reopen Answer Vault to refresh the list.';
  } catch (err) {
    status.textContent = `Seed failed: ${err.message}`;
  } finally {
    button.disabled = false;
    button.removeAttribute('aria-busy');
  }
}

async function loadVault(){
 const root=$('#vault-body');if(!root)return false;
 const seed=$('#vault-seed');
 if(seed && $('#vault-seed-status')) seed.onclick=seedVaultFromProfile;
 try{
  const data=await api('/api/answer-vault');s4VaultRows=data.rows || [];
  root.innerHTML=s4VaultRows.map((r,i)=>`<section class="question-card" data-vault-row="${i}"><header><strong>${esc(r.canonical_key)}</strong><span>${esc(r.country_code || 'Profile-wide')} · ${esc(r.profile_id || 'Default profile')}</span></header><p class="muted small">Source: ${esc(r.source || '')}${r.source_note?' · '+esc(r.source_note):''}</p>${r.scope_json?`<p class="muted small">Scope: ${esc(r.scope_json)} · expires ${esc(r.expires_at || 'no expiry')}</p>`:''}<label class="s4-answer">Answer<textarea data-vault-value rows="2">${esc(typeof r.answer==='string'?r.answer:JSON.stringify(r.answer))}</textarea></label><label><input type="checkbox" data-vault-approve> I explicitly approve this edited answer for the existing reuse scope.</label><p class="muted small">${r.edit_kind==='source_correction'?'This action also corrects its source application answer; other workflows keep their own human corrections.':'Country/profile scope is preserved. Application answers already saved keep precedence.'}</p><button data-vault-save="${i}">${r.edit_kind==='source_correction'?'Correct source answer and scoped reuse':'Save Vault answer'}</button><p data-vault-status role="status"></p><label class="s4-answer">Category reuse policy<select data-vault-policy>${['ask','allow','never'].map(m=>`<option value="${m}" ${r.reuse_policy===m?'selected':''}>${m}</option>`).join('')}</select></label><button data-vault-policy-save="${i}">Save category policy</button><p class="muted small">Policy permission does not approve a fact or a portal fill.</p></section>`).join('') || '<p class="empty-note">No reusable Vault facts yet.</p>';
  if(data.hit_rate){const sum=data.hit_rate.summary || {};root.insertAdjacentHTML('beforeend',`<p class="muted small">Recorded answers: ${esc(sum.asked || 0)} asked · ${esc(sum.auto_filled || 0)} reused · ${esc(sum.outstanding || 0)} outstanding.</p>`);}
  return true;
 }catch(err){
  root.innerHTML=`<p class="state-note" role="alert">Vault unavailable: ${esc(err.message)}</p>`;
  return false;
 }
}
function s4Bind(){
 document.body.addEventListener('input',e=>{const card=e.target.closest('[data-question-card]');if(card && e.target.matches('textarea[data-value],input[type="text"][data-value]'))s4Draft(card);});
 document.body.addEventListener('change',e=>{const card=e.target.closest('[data-question-card]');if(card && e.target.matches('input,select') && !e.target.matches('input[type="text"][data-value]'))s4Draft(card);});
 document.body.addEventListener('click',async e=>{
  const retry=e.target.closest('[data-draft-retry]');if(retry){e.preventDefault();e.stopImmediatePropagation();retry.disabled=true;try{await s4Draft(retry.closest('[data-question-card]'));}finally{if(retry.isConnected)retry.disabled=false;}return;}
  const refresh=e.target.closest('[data-question-refresh]');if(refresh){e.preventDefault();e.stopImmediatePropagation();await Promise.allSettled([...s4Pending]);const group=refresh.closest('[data-question-group]');try{if(refresh.closest('#drawer'))await openDrawer(group.dataset.questionGroup,'application');else await loadNeeds();}catch(err){toast('Refresh failed: '+err.message);}return;}
  const save=e.target.closest('[data-answer]'),batch=e.target.closest('[data-answer-batch]');
  if(save || batch){const btn=save || batch,group=btn.closest('[data-question-group]');if(!group)return;e.preventDefault();e.stopImmediatePropagation();btn.disabled=true;
   try{await s4Submit(group,save?.dataset.answer);}catch(err){toast('Save needs review: '+err.message);}finally{if(btn.isConnected && (save?btn.closest('[data-question-card]')?.dataset.saved!=='1':!!group.querySelector('[data-value]:not(:disabled)')))btn.disabled=false;}return;}
  const advice=e.target.closest('[data-suggest],[data-dismiss-suggestion]');if(advice){e.preventDefault();e.stopImmediatePropagation();const group=advice.closest('[data-question-group]'),qid=advice.dataset.suggest || advice.dataset.dismissSuggestion,drawer=!!advice.closest('#drawer');advice.disabled=true;try{await Promise.allSettled([...s4Pending]);const result=await api('/api/needs-input/'+encodeURIComponent(qid)+(advice.dataset.suggest?'/suggest':'/dismiss-suggestion'),{method:'POST',body:'{}'});toast(advice.dataset.suggest?(result.reason || 'Suggestion ready — review before saving.'):'Suggestion dismissed.');if(drawer)await openDrawer(group.dataset.questionGroup,'application');else await loadNeeds();}catch(err){toast('Suggestion unavailable: '+err.message);}finally{if(advice.isConnected)advice.disabled=false;}return;}
  const suggestion=e.target.closest('[data-use-suggestion]');if(suggestion){const card=suggestion.closest('[data-question-card]');if(!card)return;e.preventDefault();e.stopImmediatePropagation();s4Apply(card,suggestion.dataset.useSuggestion,suggestion.dataset.option);s4Draft(card);return;}
  const vs=e.target.closest('[data-vault-save]'),vp=e.target.closest('[data-vault-policy-save]');if(vs || vp){e.preventDefault();e.stopImmediatePropagation();const btn=vs || vp,index=Number(vs?vs.dataset.vaultSave:vp.dataset.vaultPolicySave),row=s4VaultRows[index],card=btn.closest('[data-vault-row]'),status=card.querySelector('[data-vault-status]');btn.disabled=true;
   try{if(vp){await api('/api/answer-vault/reuse-policy',{method:'POST',body:JSON.stringify({canonical_key:row.canonical_key,country_code:row.country_code,profile_id:row.profile_id,mode:card.querySelector('[data-vault-policy]').value,purpose:row.scope?.purpose || '',sensitive_authorized:card.querySelector('[data-vault-approve]').checked})});status.textContent='Category policy saved; fact authority is unchanged.';}
    else{let value=card.querySelector('[data-vault-value]').value;if(typeof row.answer!=='string')value=JSON.parse(value);await api('/api/answer-vault/edit',{method:'POST',body:JSON.stringify({identity:row.identity,row_revision:row.row_revision,value,approve_reuse:card.querySelector('[data-vault-approve]').checked})});status.textContent='Saved. Reload Settings to see the durable value; not a portal verification.';}}
   catch(err){status.textContent='Not saved: '+err.message+' Your edit stays in this form.';}finally{btn.disabled=false;}return;}
 },true);
}

s4Bind(); bind();
refreshHealth().catch(() => {});
window.addEventListener('online', () => refreshHealth().catch(() => {}));
loadCapabilities().catch(() => {}); // S7 extension starts the initial authoritative view.

function s5ExactEvidence(proof){return '<h3>Exact evidence</h3>'+Object.entries(proof.evidence||{}).map(([id,e])=>`<article class="panel" data-evidence-id="${esc(id)}"><strong>${esc(id)}</strong><p>${esc(e.source_quote||'No source quote recorded')}</p><small>${esc(e.source_document||'')} ${esc(e.source_span||'')}</small></article>`).join('');}
async function loadDrawerPipeline(id){const el=$('#panel-pipeline'),seq=drawerReadSequence;el.innerHTML='<p>Loading pipeline…</p>';try{const p=await api('/api/workflows/'+encodeURIComponent(id)+'/pipeline');if(seq===drawerReadSequence&&current?.workflow_id===id)el.innerHTML=`<a href="#pipeline:${encodeURIComponent(id)}">Open dedicated Pipeline bookmark</a>`+renderPipeline(p);}catch(e){if(seq===drawerReadSequence)el.textContent='Pipeline unavailable: '+e.message;}}
function s5Outcome(app){const o=app.outcomes||{};return `<section aria-label="Application outcomes"><h3>Decision, execution and outcome</h3>${o.manual_label?`<p>${esc(o.manual_label)}</p>`:''}<p>Execution: ${esc(o.execution_status||'Not executed')}</p>${o.requires_reconciliation?'<p class="empty-note">Uncertain outcome — reconcile before retry. No automatic retry.</p>':''}${(o.history||[]).map(h=>`<article><strong>${esc(h.label)}</strong><p class="mono small">Plan ${esc(h.plan_id)} · ${esc(h.verified_external?'External receipt':'Internal record')} ${esc(h.receipt_id)}</p>${h.verified_external?`<p>${esc(h.confirmation_ref)}</p>`:''}</article>`).join('')}</section>`;}


function s6SessionLabel(row) {
 if(!row)return 'No browser session';
 if(row.queue_reason==='closure_unconfirmed')return 'LOST · browser closure unconfirmed · slot and host/application locks retained';
 if(row.legacy_history)return 'Unavailable — historical tape; no live tab verified';
 return `${row.state} · ${row.live?'live tab':row.slot?'starting; slot reserved':'no live tab'}${row.queue_reason?' · '+row.queue_reason:''}`;
}
function renderSessionPanel(app) {
 const row=s6SessionView ? s6SessionView.sessions.find(s=>s.workflow_id===app.workflow_id) : app.canonical_session;
 const launch = app.go_apply_available && !row?.live && !row?.slot && row?.state !== 'QUEUED'
   ? `<button class="primary" data-go-apply="${esc(app.workflow_id)}">Go Apply</button>` : '';
 return `<section class="panel" data-session-workflow="${esc(app.workflow_id)}"><h3>Browser session</h3>${launch}<p data-session-label>${esc(s6SessionLabel(row))}</p><div data-session-controls>${s6SessionControls(row)}</div><p class="muted small">${row?.resume_mode==='retained_tab'?'Retained tab; capacity remains reserved.':'Saved browser state can support guarded reopen; it does not establish a live tab.'}</p></section>`;
}
async function loadSessions() {
 const body=$('#sessions-body');if(body && !s6RecoveryInFlight.size){body.textContent='Loading sessions…';delete body.dataset.s6Signature;}
 try {await s6RefreshSessions();}
 catch(e){if(body)body.innerHTML=`<p role="alert">Sessions unavailable. ${esc(e.message)}</p><button data-s6-refresh>Retry / Refresh</button>`;throw e;}
}
async function s6RefreshSessions() {
 const sequence=++s6SessionReadSequence;
 const view=await api('/api/apply-sessions');
 if(sequence!==s6SessionReadSequence)return s6SessionView;
 s6SessionView=view;
 const byWorkflow=new Map(view.sessions.map(row=>[row.workflow_id,row]));
 for(const [wf,pending] of s6ControlAwaiting){
  const row=byWorkflow.get(wf);
  if(!row || row.session_id!==pending.session_id || row.generation!==pending.generation || row.requested_action || (pending.action==='takeover' && row.owner==='human') || (pending.action==='resume' && row.observation_id && row.observation_id!==pending.observation_id))s6ControlAwaiting.delete(wf);
 }
 const meter=$('#session-meter');if(meter)meter.textContent=`Tabs ${view.live}/${view.capacity} · queued ${view.queued} · ${view.worker_online?'worker online':'worker offline'}`;
 const body=$('#sessions-body');
 const sessionsSignature=JSON.stringify([view.live,view.reserved,view.available,view.queued,view.worker_online,view.sessions.map(row=>[row.workflow_id,row.session_id,row.generation,row.state,row.owner,row.live,row.slot,row.queue_reason,row.requested_action,row.resume_mode,row.recovery_pending])]);
 const card=row=>`<article class="panel" data-session-card="${esc(row.workflow_id)}"><button data-open="${esc(row.workflow_id)}">${esc(row.workflow_id)}</button><p>${esc(s6SessionLabel(row))}</p>${s6SessionControls(row)}<p class="muted small">Owner: ${esc(row.owner)} · generation ${row.generation} · ${esc(row.resume_mode)}</p></article>`;
 if(body && body.dataset.s6Signature!==sessionsSignature){
  const summary=`${view.live} live · ${view.reserved} reserved · ${view.available} available · ${view.queued} queued`;
  if(!s6RecoveryInFlight.size){body.innerHTML=`<p data-session-summary>${summary}</p>${view.sessions.length?view.sessions.map(card).join(''):'<p>No sessions yet.</p>'}`;body.dataset.s6Signature=sessionsSignature;}
  else {
   const heading=body.querySelector('[data-session-summary]');if(heading)heading.textContent=summary;
   for(const existing of body.querySelectorAll('[data-session-card]'))if(!s6RecoveryInFlight.has(existing.dataset.sessionCard) && !byWorkflow.has(existing.dataset.sessionCard))existing.remove();
   for(const row of view.sessions){if(s6RecoveryInFlight.has(row.workflow_id))continue;const existing=[...body.querySelectorAll('[data-session-card]')].find(el=>el.dataset.sessionCard===row.workflow_id);const template=document.createElement('template');template.innerHTML=card(row);if(existing)existing.replaceWith(template.content);else body.append(template.content);}
  }
 }
 for(const row of $$('#rows tr[data-id]')){
  let badge=row.querySelector('[data-s6-row-session]');const session=byWorkflow.get(row.dataset.id);
  if(!session){badge?.remove();continue;}
  if(!badge){badge=document.createElement('span');badge.dataset.s6RowSession='';badge.className='small muted';row.querySelector('.primary-col').append(badge);}
  badge.textContent=s6SessionLabel(session);
 }
 for(const panel of $$('[data-session-workflow]')){const row=byWorkflow.get(panel.dataset.sessionWorkflow);panel.querySelector('[data-session-label]').textContent=s6SessionLabel(row);const controls=panel.querySelector('[data-session-controls]');if(controls){const signature=JSON.stringify([row?.session_id,row?.generation,row?.state,row?.owner,row?.requested_action,row?.recovery_pending]);if(controls.dataset.signature!==signature && !s6RecoveryInFlight.has(panel.dataset.sessionWorkflow)){controls.innerHTML=s6SessionControls(row);controls.dataset.signature=signature;}}}
 return view;
}
document.addEventListener('click',e=>{if(e.target.closest('#sessions-refresh,[data-s6-refresh]'))loadSessions().catch(e=>toast(e.message));});
s6RefreshSessions().catch(()=>{const meter=$('#session-meter');if(meter)meter.textContent='Sessions unavailable';});
setInterval(()=>{if(!document.hidden)s6RefreshSessions().catch(()=>{const meter=$('#session-meter');if(meter)meter.textContent='Sessions unavailable';});},3000);

const s6Operations=new Map();
const s6ControlsInFlight=new Set();
const s6ControlAwaiting=new Map();
function s6SessionControls(row) {
 if(!row || row.legacy_history)return '<p class="muted small">No owned tab; use guarded preparation when available.</p>';
 if(row.slot && row.state==='LOST' && !row.closure_confirmed)return '<p class="state-note">Browser closure is unconfirmed. Capacity and host/application locks remain reserved; inspect ownership before recovery. Lease expiry alone does not authorize reopen.</p>';
 const controlBusy=!!(row.requested_action || s6ControlsInFlight.has(row.workflow_id) || s6ControlAwaiting.has(row.workflow_id));
 const recoveryBusy=!!(s6RecoveryInFlight.has(row.workflow_id) || row.recovery_pending);
 const button=(action,label)=>`<button data-session-action="${action}" data-session-workflow-id="${esc(row.workflow_id)}" data-session-generation="${row.generation}"${controlBusy || (recoveryBusy && !['stop','later'].includes(action))?' disabled':''}>${label}</button>`;
 let controls='';
 if(row.live && row.owner!=='human')controls+=button('takeover','Take over');
 if((row.live && ['human','paused'].includes(row.owner)) || ['LOST','FAILED','STOPPED','LATER','BLOCKED'].includes(row.state))controls+=button('resume',row.live?'Resume retained tab':'Reopen saved application');
 if(row.slot || row.state==='QUEUED')controls+=button('later','Later')+button('stop','Stop');
 const disabled=controlBusy||recoveryBusy?' disabled':'';
 const recovery=row.live && row.owner==='paused' && row.state==='NEEDS_INPUT'
   ? `<div data-recovery-workflow="${esc(row.workflow_id)}"><button data-history-inspect="${esc(row.workflow_id)}"${disabled}>Inspect employment history</button><p class="muted small" data-history-status>Inspection is read-only and does not approve or alter the application.</p><div data-history-result></div><button data-recovery-inspect="${esc(row.workflow_id)}"${disabled}>Inspect saved resume duplicates</button><p class="muted small" data-recovery-status>Inspection is read-only; unknown files remain blocked.</p><div data-recovery-result></div></div>` : '';
 return `<div class="manual-actions">${controls}</div><p class="muted small" role="status">${row.requested_action?esc(row.requested_action)+' requested - waiting for worker acknowledgement.':'Ownership changes only after worker acknowledgement.'}</p><p class="muted small">Stop/Later saves supported browser state; unsaved portal text may be lost.</p>${recovery}`;
}
document.addEventListener('click',async e=>{
 const button=e.target.closest('[data-session-action]');if(!button)return;
 const wf=button.dataset.sessionWorkflowId;const row=s6SessionView?.sessions.find(r=>r.workflow_id===wf);
 if(s6ControlsInFlight.has(wf) || (s6RecoveryInFlight.has(wf) && !['stop','later'].includes(button.dataset.sessionAction)))return;
 if(!row)return toast('Refresh session state before controlling this tab.');
 if(s6ControlAwaiting.has(wf))return;
 const action=button.dataset.sessionAction;const key=[row.session_id,row.generation,action,row.state,row.observation_id||''].join(':');
 if(!s6Operations.has(key))s6Operations.set(key,crypto.randomUUID());
 s6ControlsInFlight.add(wf);
 document.querySelectorAll('[data-session-workflow-id]').forEach(control=>{if(control.dataset.sessionWorkflowId===wf)control.disabled=true;});
 try{
  const response=await api(`/api/workflows/${encodeURIComponent(wf)}/apply-control`,{method:'POST',body:JSON.stringify({action,generation:Number(button.dataset.sessionGeneration),operation_key:s6Operations.get(key)})});
  if(response.control.status==='requested')s6ControlAwaiting.set(wf,{...response.control,observation_id:row.observation_id||''});
  toast(response.control.status==='acknowledged'?'Control acknowledged':'Requested — waiting for worker acknowledgement');
 }catch(error){
  // The server may have accepted a request whose response was lost. Keep
  // controls unavailable until a fresh projection resolves the outcome.
  s6ControlAwaiting.set(wf,{session_id:row.session_id,generation:row.generation,action,observation_id:row.observation_id||''});
  toast(error.message);
 }
 finally{
  s6ControlsInFlight.delete(wf);
  // Invalidate the render signature: an unchanged server row must re-enable
  // controls after failure, while a pending row remains disabled.
  document.querySelectorAll('[data-session-workflow]').forEach(panel=>{if(panel.dataset.sessionWorkflow===wf){const controls=panel.querySelector('[data-session-controls]');if(controls)delete controls.dataset.signature;}});
  try{await s6RefreshSessions();}catch(error){toast('Session status unavailable; refresh before controlling this tab.');}
 }
});

async function s6RecoveryCommand(wf, action, observation) {
 const row=s6SessionView?.sessions.find(item=>item.workflow_id===wf);
 if(!row || !row.live || row.owner!=='paused' || row.state!=='NEEDS_INPUT') throw new Error('Refresh the current owned session first.');
 const key=crypto.randomUUID();
 const path=`/api/workflows/${encodeURIComponent(wf)}/apply-recovery`;
 const body={action,generation:row.generation,operation_key:key};
 if(observation){body.observation=observation;body.confirm=true;}
 let command=(await api(path,{method:'POST',body:JSON.stringify(body)})).recovery;
 for(let attempt=0;attempt<40 && ['requested','executing'].includes(command.status);attempt++){
  await new Promise(resolve=>setTimeout(resolve,500));
  command=(await api(`${path}/${encodeURIComponent(command.command_id)}`)).recovery;
 }
 if(['requested','executing'].includes(command.status)) throw new Error('Still waiting for worker acknowledgement; refresh status before another action.');
 if(command.status!=='succeeded') throw new Error(command.result?.reason || `Recovery ${command.status}; inspect actual inventory before retry.`);
 return command.result;
}
document.addEventListener('click',async event=>{
 const inspect=event.target.closest('[data-recovery-inspect]');
 const remove=event.target.closest('[data-recovery-remove]');
 if(!inspect && !remove)return;
 const button=inspect||remove, container=button.closest('[data-recovery-workflow]'), wf=container?.dataset.recoveryWorkflow;
 if(!container || !wf || s6RecoveryInFlight.has(wf))return;
 const status=container.querySelector('[data-recovery-status]'), output=container.querySelector('[data-recovery-result]');
 const saved=s6RecoveryViews.get(wf);
 if(remove && (!saved?.observation || !container.querySelector('[data-recovery-confirm]')?.checked)) {status.textContent='Confirm the exact displayed duplicate removal first.';return;}
 s6RecoveryInFlight.add(wf);
 document.querySelectorAll('[data-session-workflow-id], [data-recovery-inspect], [data-recovery-remove], [data-history-inspect], [data-history-keep]').forEach(el=>{
  if((el.dataset.sessionWorkflowId===wf && !['stop','later'].includes(el.dataset.sessionAction)) || el.dataset.recoveryInspect===wf || el.dataset.recoveryRemove===wf || el.dataset.historyInspect===wf || el.dataset.historyKeep===wf)el.disabled=true;
 });
 if(inspect){s6RecoveryViews.delete(wf);output.innerHTML='';}
 status.textContent='Requested — waiting for the worker; no portal change is claimed yet.';
 try {
  const result=await s6RecoveryCommand(wf,inspect?'observe_attachment':'remove_attachment',remove?saved.observation:null);
  if(inspect){
   s6RecoveryViews.set(wf,{observation:result});
   status.textContent='Fresh owned inventory observed. Review before deciding.';
   output.innerHTML=`<p>${esc(result.filename)} · ${esc(result.expected_count)} successful matching filenames · ${esc(result.artifact_digest)}</p><p>Portal file bytes cannot be read back. Prior same-workflow provenance identifies the approved PDF; it does not verify each saved row’s bytes.</p><label><input type="checkbox" data-recovery-confirm> Remove one duplicate and keep the remaining saved files</label><button data-recovery-remove="${esc(wf)}">Remove one confirmed duplicate</button>`;
  }else{
   s6RecoveryViews.delete(wf); output.innerHTML='';
   status.textContent=`Worker verified one removal; ${result.remaining} identical saved rows remain. This is not final application verification.`;
  }
 }catch(error){
  s6RecoveryViews.delete(wf); output.innerHTML='';
  status.textContent=`${error.message} No automatic retry; inspect the actual inventory.`;
 }finally{
  try{
   await s6RefreshSessions();
   s6RecoveryInFlight.delete(wf);
   const latest=s6SessionView?.sessions.find(row=>row.workflow_id===wf);
   if(latest && !latest.recovery_pending && !latest.requested_action){
    document.querySelectorAll('[data-session-workflow-id], [data-recovery-inspect], [data-history-inspect]').forEach(el=>{
     if(el.dataset.sessionWorkflowId===wf || el.dataset.recoveryInspect===wf || el.dataset.historyInspect===wf)el.disabled=false;
    });
   }
  }catch(_){s6RecoveryInFlight.delete(wf);toast('Session status unavailable; refresh before another action.');}
 }
},true);

const s6HistoryViews=new Map();
document.addEventListener('click',async event=>{
 const inspect=event.target.closest('[data-history-inspect]');
 const keep=event.target.closest('[data-history-keep]');
 if(!inspect && !keep)return;
 const button=inspect||keep, container=button.closest('[data-recovery-workflow]'), wf=container?.dataset.recoveryWorkflow;
 if(!container || !wf || s6RecoveryInFlight.has(wf))return;
 const status=container.querySelector('[data-history-status]'), output=container.querySelector('[data-history-result]');
 const saved=s6HistoryViews.get(wf);
 if(keep && !saved?.observation){status.textContent='Inspect the current history inventory before keeping it.';return;}
 s6RecoveryInFlight.add(wf);
 document.querySelectorAll('[data-session-workflow-id], [data-recovery-inspect], [data-recovery-remove], [data-history-inspect], [data-history-keep]').forEach(el=>{
  if((el.dataset.sessionWorkflowId===wf && !['stop','later'].includes(el.dataset.sessionAction)) || el.dataset.recoveryInspect===wf || el.dataset.recoveryRemove===wf || el.dataset.historyInspect===wf || el.dataset.historyKeep===wf)el.disabled=true;
 });
 if(inspect){s6HistoryViews.delete(wf);output.innerHTML='';}
 status.textContent='Observing the owned page; Stop and Later remain available.';
 try {
  const result=await s6RecoveryCommand(wf,inspect?'observe_history':'keep_history',keep?saved.observation:null);
  if(inspect){
   s6HistoryViews.set(wf,{observation:result});
   status.textContent='Stable owned inventory observed; review it before deciding.';
   output.innerHTML=`<p>${result.record_count} records, ${result.blank_count} blank</p>${result.records.map(item=>`<p>${esc(item.record_id)} - ${esc(item.label)}</p>`).join('')}<button data-history-keep="${esc(wf)}">Keep inventory unchanged</button><p class="muted small">Keep does not add, edit or delete a portal record or approve final submission.</p>`;
  }else{
   s6HistoryViews.delete(wf);output.innerHTML='';
   status.textContent='History kept unchanged; no portal records were written. Other requirements remain subject to verification.';
  }
 }catch(error){
  s6HistoryViews.delete(wf);output.innerHTML='';status.textContent=`${error.message} No history change was claimed.`;
 }finally{
  try{
   await s6RefreshSessions();s6RecoveryInFlight.delete(wf);
   const latest=s6SessionView?.sessions.find(row=>row.workflow_id===wf);
   if(latest && !latest.recovery_pending && !latest.requested_action){
    document.querySelectorAll('[data-session-workflow-id], [data-recovery-inspect], [data-history-inspect]').forEach(el=>{
     if(el.dataset.sessionWorkflowId===wf || el.dataset.recoveryInspect===wf || el.dataset.historyInspect===wf)el.disabled=false;
    });
   }
   await s6RefreshSessions();
  }catch(_){s6RecoveryInFlight.delete(wf);toast('Session status unavailable; refresh before another action.');}
 }
},true);

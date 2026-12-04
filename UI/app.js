'use strict';
const $ = (s) => document.querySelector(s);
const $$ = (s) => [...document.querySelectorAll(s)];
const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
let workflows = [], resumes = [], page = 1, pageSize = 25, current = null, activeView = 'home', currentApplication = null;
const selectedIds = new Set();
const STATUS_LABELS = { READY: 'Queued', RUNNING: 'Running', WAITING_APPROVAL: 'Waiting Approval', PDF_GENERATED: 'PDF Generated', NEEDS_INPUT: 'Needs Input', COMPLETED: 'Completed', FAILED: 'Failed', APPLIED: 'Applied', INTERVIEW: 'Interview', OFFER: 'Offer', REJECTED: 'Rejected', REJECTED_BY_EMPLOYER: 'Rejected by Employer', SAVED: 'Archived (come back later)', IGNORED: 'Archived', CANCELLED: 'Withdrawn' };
const MANUAL_STATUS_ORDER = ['APPLIED', 'INTERVIEW', 'OFFER', 'REJECTED', 'REJECTED_BY_EMPLOYER', 'SAVED', 'IGNORED', 'CANCELLED'];
// W7 (G18): client-side view presets over the server-filtered grid; the server
// remains the single sort/filter authority (aria-sort mirrors server params).
const OPEN_TASK_STATUSES = ['WAITING_APPROVAL', 'NEEDS_INPUT', 'RUNNING', 'READY', 'PDF_GENERATED', 'HELD', 'RECONCILING', 'FAILED'];
const APPLIED_STATUSES = ['APPLIED', 'INTERVIEW', 'OFFER'];
const ARCHIVED_STATUSES = ['REJECTED', 'REJECTED_BY_EMPLOYER', 'COMPLETED', 'CANCELLED', 'IGNORED', 'SAVED'];
const VIEW_LABELS = { all: 'All jobs', 'open-tasks': 'Open tasks', applied: 'Applied', archived: 'Archived' };
let sortKey = 'updated_at', sortDir = 'desc', activeTab = 'all';
const COLUMN_NAMES = { source: 'Source', domain: 'Domain/Profile', approvals: 'Approvals', updated: 'Updated' };
const columns = { source: true, domain: true, approvals: true, updated: false, alignment: true };
try { const saved = JSON.parse(localStorage.getItem('gce-columns') || 'null'); if (saved && typeof saved === 'object') Object.keys(columns).forEach((k) => { if (k in saved) columns[k] = !!saved[k]; }); } catch (_) {}
let drawerReturnFocus = null, rejectTimer = null;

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
function countryLabel(c) { return c === 'GB' ? 'UK' : (c || ''); }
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

function setView(name) {
  // Repeated routing to Needs Input must not replace an unsaved answer.
  // Its explicit Refresh action still calls loadNeeds directly.
  if (name === 'needs' && activeView === name) return;
  if (String(name).startsWith('pipeline:')) { activeView = 'pipeline'; setDiscoveryPolling(false); ['home','jobs','applications','approvals','needs','resumes','settings','pipeline'].forEach((v) => { const el = $('#view-' + v); if (el) el.hidden = v !== 'pipeline'; }); $$('[data-nav]').forEach((a) => a.classList.remove('active')); loadPipeline(String(name).slice(9)).catch((err) => toast(err.message)); return; }
  activeView = name;
  ['home','jobs','discovery','applications','approvals','needs','resumes','settings','pipeline'].forEach((v) => { const el = $('#view-' + v); if (el) el.hidden = v !== name; });
  setDiscoveryPolling(name === 'discovery');
  $$('[data-nav]').forEach((a) => a.classList.toggle('active', a.dataset.nav === name));
  $('#global-search').placeholder = name === 'resumes' ? 'Search base profiles...' : 'Search current view...';
  ({ home: loadHome, discovery: loadDiscovery, jobs: loadWorkflows, applications: loadApplications, approvals: loadApprovals, needs: loadNeeds, resumes: loadResumes, settings: loadSettings }[name] || loadHome)().catch((err) => toast(err.message));
}
function setNavCount(sel, n) { const el = $(sel); if (!el) return; const text = n ? String(n) : ''; el.textContent = text; el.hidden = !text; }
async function refreshCounts() { try { const home = await api('/api/home'); setNavCount('#nav-approvals', home.counts.approvals); setNavCount('#nav-needs', home.counts.needs_input); } catch (_) {} }
async function loadCapabilities() { const caps = await api('/api/capabilities'); const llm = caps.llm || {}; const mode = caps.llm_mode || (llm.enabled ? 'model' : 'deterministic'); const el = $('#llm-status'); if (el) el.innerHTML = llm.enabled ? `<span class="mode-badge mode-model">MODE: MODEL</span> <strong>LLM tailoring enabled:</strong> ${esc(llm.provider || '')}` : `<span class="mode-badge mode-deterministic">MODE: DETERMINISTIC</span> <strong>LLM tailoring not configured.</strong> ${esc(llm.reason || '')}`; }

async function loadHome() { const data = await api('/api/home'); $('#home-body').innerHTML = `<section class="panel"><h2>Active work</h2>${cards(data.active_work, 'No active workflows.')}</section><section class="panel"><h2>Needs attention</h2><div class="attention"><span>Pending approvals <strong>${data.needs_attention.pending_approvals}</strong></span><span>Needs input <strong>${data.needs_attention.pending_questions}</strong></span><span>Failed/reconciling <strong>${data.needs_attention.failed_or_reconciling}</strong></span></div></section><section class="panel"><h2>Recently processed</h2>${cards(data.recent, 'No recent workflows.')}</section>`; await refreshCounts(); }
function cards(rows, empty) { return (rows || []).length ? `<div class="compact-list">${rows.map((r) => `<button class="compact-row" data-open="${esc(r.id || r.workflow_id || '')}"><span><strong>${esc(r.role || 'Untitled role')}</strong><small>${esc(r.company || 'Unknown company')}</small></span><em>${esc(r.status_detail || r.status || '')}</em></button>`).join('')}</div>` : `<p class="empty-note">${empty}</p>`; }

async function loadWorkflows() {
  // Server-side sort (single authority); the grid params mirror aria-sort.
  const rows = await api('/api/workflows?sort=' + encodeURIComponent(sortKey || 'updated_at') + '&dir=' + (sortDir === 'asc' ? 'asc' : 'desc'));
  workflows = Array.isArray(rows) ? rows : (rows.workflows || rows.rows || []);
  renderWorkflows(); await refreshCounts();
}
function tabMatch(r) { if (activeTab === 'all') return true; if (r.is_job) return activeTab === 'open-tasks'; const st = String(r.status || '').toUpperCase(); if (activeTab === 'open-tasks') return OPEN_TASK_STATUSES.includes(st); if (activeTab === 'applied') return APPLIED_STATUSES.includes(st); if (activeTab === 'archived') return ARCHIVED_STATUSES.includes(st); return true; }
function filteredWorkflows() { const q = $('#global-search').value.trim().toLowerCase(), country = $('#country-filter').value, status = $('#status-filter').value; return workflows.filter((r) => (!country || [r.country, r.region, r.target_country, r.destination_country_code].includes(country)) && (!status || r.status === status) && tabMatch(r) && (!q || [r.id, r.workflow_id, r.company, r.role, r.status, r.country, r.source_url].join(' ').toLowerCase().includes(q))); }
function colAttr(key) { return columns[key] ? '' : ' hidden'; }
function updateViewTabs() { const counts = { all: workflows.length, 'open-tasks': 0, applied: 0, archived: 0 }; workflows.forEach((r) => { if (r.is_job) return; const st = String(r.status || '').toUpperCase(); if (OPEN_TASK_STATUSES.includes(st)) counts['open-tasks'] += 1; if (APPLIED_STATUSES.includes(st)) counts.applied += 1; if (ARCHIVED_STATUSES.includes(st)) counts.archived += 1; }); $$('[data-view]').forEach((b) => { const key = b.dataset.view; b.innerHTML = `${esc(VIEW_LABELS[key] || key)} <span class="count">${counts[key] || 0}</span>`; b.classList.toggle('active', key === activeTab); b.setAttribute('aria-pressed', String(key === activeTab)); }); }
function updateAriaSort() { $$('#view-jobs .sort[data-sort]').forEach((b) => { const th = b.closest('th'); if (!th) return; if (b.dataset.sort === sortKey) th.setAttribute('aria-sort', sortDir === 'asc' ? 'ascending' : 'descending'); else th.removeAttribute('aria-sort'); }); }
function applyColumns() { Object.entries(columns).forEach(([key, on]) => { $$(`#view-jobs [data-col="${key}"]`).forEach((el) => { el.hidden = !on; }); }); }
function renderWorkflows() {
  const list = filteredWorkflows();
  page = Math.max(1, Math.min(page, Math.ceil(list.length / pageSize) || 1));
  const visible = list.slice((page - 1) * pageSize, page * pageSize);
  const colspan = 9 + (columns.updated ? 1 : 0);
  $('#rows').innerHTML = visible.length ? visible.map((r) => rowHtml(r)).join('') : `<tr><td colspan="${colspan}" class="empty">${workflows.length ? 'No jobs match these filters or search. <button class="clear" id="empty-reset">Reset filters</button>' : 'No jobs yet. Use + New Job to start one.'}</td></tr>`;
  const resetBtn = $('#empty-reset'); if (resetBtn) resetBtn.onclick = () => { $('#global-search').value = ''; $('#country-filter').value = ''; $('#status-filter').value = ''; activeTab = 'all'; page = 1; renderWorkflows(); };
  const start = list.length ? (page - 1) * pageSize + 1 : 0, end = Math.min(page * pageSize, list.length);
  $('#workflow-result-count').textContent = `${start}-${end} of ${list.length} jobs`;
  $('#workflow-page-label').textContent = `Page ${page}`;
  $('#prev').disabled = page <= 1; $('#next').disabled = end >= list.length;
  updateViewTabs(); updateAriaSort(); applyColumns(); updateBulkBar();
}
function countryCell(r) { const c = r.country || r.destination_country_code || r.target_country || ''; const region = r.region || r.target_country || ''; const sub = region && region !== c ? `<br><span class="muted">${esc(countryLabel(region))}</span>` : ''; return `<td class="mono small">${c ? flagSvg(c) + esc(countryLabel(c)) + sub : '<span class="muted">-</span>'}</td>`; }
// A.1.6: the alignment cell is a button that opens the Proof panel — for every
// workflow (source/extracted proof exists before a score does); "-" until scored.
function alignmentProofCell(r) { if (r.is_job) return '<span class="muted">-</span>'; const score = r.alignment != null ? r.alignment : r.alignment_score; const id = esc(r.id || r.workflow_id); if (score == null || score === '') return `<button class="source" data-proof="${id}" aria-label="Inspect alignment evidence"><span class="align-mini"><span class="align-mini-value muted">-</span></span></button>`; const pct = Math.max(0, Math.min(100, Math.round(Number(score)))); return `<button class="source" data-proof="${id}" aria-label="Inspect alignment evidence"><span class="align-mini"><span class="align-mini-value">${pct}%</span><span class="align-mini-bar"><span class="align-mini-fill" style="width:${pct}%"></span></span></span></button>`; }
function rowHtml(r) {
  const id = r.id || r.workflow_id;
  const checked = selectedIds.has(id) ? ' checked' : '';
  const selectCell = r.is_job ? '<td class="select-col"><input type="checkbox" disabled></td>' : `<td class="select-col"><input type="checkbox" class="row-select" data-id="${esc(id)}"${checked}></td>`;
  const st = String(r.status || '').toLowerCase();
  const statusCell = r.is_job ? '<span class="badge imported">IMPORTED</span>' : `<span class="badge ${esc(st)}">${esc(r.status_detail || statusLabel(r.status) || '')}</span>${r.go_apply_available ? ` <button class="go-apply" data-go-apply="${esc(id)}" title="Start the application session (headed browser)">▶ Go Apply</button>` : (r.application_blockers || []).map(reason => `<div class="small">${esc(reason)}</div>`).join('')}`;
  const jsonBtn = r.is_job ? '' : ` <button class="source" data-proof="${esc(id)}" aria-label="Inspect extracted JSON">{ }</button>`;
  const discBadge = r.source === 'discovery' ? '<span class="badge disc" title="Imported from the Discovery view">DISCOVERY</span> ' : '';
  const sourceCell = discBadge + (r.source_url ? `<a class="reference" href="${esc(r.source_url)}" target="_blank" rel="noopener noreferrer">JD ↗</a>${jsonBtn}` : '<span class="muted">-</span>');
  const baseCell = r.is_job || !r.base_resume ? '<span class="muted">-</span>' : `<button class="source" data-proof="${esc(id)}" aria-label="Inspect base resume used for ${esc(r.company || r.role || 'this application')}">${esc(r.base_resume)} ↗</button>`;
  const updatedCell = columns.updated ? `<td class="mono small">${esc(String(r.updated_at || '').replace('T', ' ').slice(0, 16))}</td>` : '';
  return `<tr tabindex="0" data-id="${esc(id)}" data-job="${r.is_job ? '1' : '0'}" class="row${selectedIds.has(id) ? ' selected' : ''}">${selectCell}<td class="primary-col"><span class="company">${esc(r.role || 'Untitled role')}</span><span class="role">${esc(r.company || 'Unknown company')}</span></td>${countryCell(r)}<td${colAttr('source')}>${sourceCell}</td><td${colAttr('domain')} class="small">${esc(r.domain || r.selected_profile_domain || '')}<br><span class="mono muted">${esc(r.base_resume || '')}</span></td><td class="mono small">${baseCell}</td><td>${statusCell}</td><td${colAttr('alignment')}>${alignmentProofCell(r)}</td><td${colAttr('approvals')} class="mono small">${r.pending_approval_count ? r.pending_approval_count + ' pending' : '-'}</td>${updatedCell}</tr>`;
}

function updateBulkBar() { const bar = $('#bulk-bar'); if (!bar) return; const count = selectedIds.size; bar.hidden = count === 0; $('#bulk-count').textContent = `${count} selected`; const boxes = $$('#rows .row-select:not(:disabled)'); const allChecked = boxes.length > 0 && boxes.every((c) => c.checked); const sa = $('#select-all'); if (sa) { sa.checked = allChecked; sa.indeterminate = count > 0 && !allChecked; } }
async function applyBulkStatus() { const status = $('#bulk-status').value; if (!status) return toast('Select a status first'); const res = await api('/api/workflows/bulk-status', { method: 'PATCH', body: JSON.stringify({ workflow_ids: [...selectedIds], status }) }); toast(`${res.updated_count} workflows updated`); selectedIds.clear(); await loadWorkflows(); }
function clearSelection() { selectedIds.clear(); $$('#rows .row-select').forEach((c) => { c.checked = false; const tr = c.closest('tr'); if (tr) tr.classList.remove('selected'); }); updateBulkBar(); }

async function openDrawer(id, tab) {
  drawerReturnFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  const detail = await api('/api/workflows/' + encodeURIComponent(id));
  current = detail; currentApplication = await api('/api/workflows/' + encodeURIComponent(id) + '/application').catch(() => null);
  renderDrawerHeader(detail); renderDrawerPanels(detail, currentApplication); setTab(tab || 'overview');
  if (!$('#drawer').open) $('#drawer').showModal();
  $('.drawer-content').scrollTop = 0;
}
window.openDrawer = openDrawer;
function baseResumeStatusText(d) { const s = d.base_resume_status; if (d.base_resume_used || d.base_resume_profile_id) return d.base_resume_used || d.base_resume_profile_id; if (s && s.state === 'missing') return `No matching base resume (${s.country || '?'} / ${s.domain || '?'})`; if (s && s.state === 'pending') return 'Not generated yet'; return 'Not selected'; }
function renderDrawerHeader(d) { $('#drawer-id').textContent = ' / ' + (d.workflow_id || ''); $('#drawer-company').textContent = (d.job && d.job.company) || 'Unknown company'; $('#drawer-role').textContent = (d.job && d.job.title) || d.job_id || ''; $('#drawer-country').textContent = countryLabel(d.country || d.destination_country_code || d.target_country || ''); $('#drawer-status').className = 'badge ' + String(d.status || '').toLowerCase(); $('#drawer-status').textContent = d.status_detail || d.status || ''; const source = (d.source && d.source.url) || (d.job && d.job.url) || ''; $('#drawer-source').hidden = !source; if (source) $('#drawer-source').href = source; const originBadge = $('#drawer-origin'); if (originBadge) originBadge.hidden = d.workflow_source !== 'discovery'; }
function resetRejectButton() { $('#reject').classList.remove('confirm-reject'); $('#reject').textContent = 'Reject'; clearTimeout(rejectTimer); }
function renderDrawerPanels(detail, app) {
  const arch = `<p class="architecture">${esc(detail.workflow_id || '')} · ${esc(String(detail.execution_mode || 'UI').toLowerCase())} mode · pinned base · ${esc(detail.current_stage || '')}</p>`;
  $('#panel-overview').innerHTML = arch + renderOverview(detail, app);
  $('#panel-requirements').innerHTML = renderRequirements(detail);
  $('#panel-evidence').innerHTML = renderEvidence(detail);
  $('#panel-resume').innerHTML = renderResume(detail);
  bindResumeTypography(detail);
  $('#panel-application').innerHTML = renderApplication(app);
  $('#audit-body').innerHTML = renderAudit(detail);
  const approval = pendingApproval();
  const applicationApproval = approval && approval.approval_type === 'APPLICATION_SUBMIT';
  $('#approve').textContent = applicationApproval ? 'Approve & Submit' : 'Approve';
  $('#regenerate').textContent = 'Hold';
  ['#approve', '#reject', '#regenerate'].forEach((id) => { const el = $(id); el.disabled = !approval; });
  resetRejectButton();
  $('#drawer-message').textContent = approval ? `${approval.type_label || approval.approval_type} approval ${approval.approval_id} / revision ${approval.request_revision}` : 'No pending approval for this workflow.';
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
    const evLinks = ids.length ? `<span class="ev-links">${ids.slice(0, 4).map((id, i) => `<button class="reference ev-link" data-proof-link="${esc(id)}" title="${esc(id)}">[EV-${i + 1}] ↗</button>`).join('')}${ids.length > 4 ? `<span class="muted small">+${ids.length - 4} more</span>` : ''}</span>` : '';
    const status = String(m.status || 'NOT_EVALUATED');
    return `<div class="compact-row static"><span><span class="req-status req-${esc(status.toLowerCase())}">${esc(status)}</span> <strong>${esc(m.text || '')}</strong> ${adjChip}<small>${chips}${m.rationale ? `${chips ? '<br>' : ''}${esc(m.rationale)}` : ''}</small></span><em>${evLinks || '<span class="muted small">No evidence linked</span>'}</em></div>`;
  }).join('')}</div>` : '';
  const events = d.audit_log || [];
  const audit = events.length ? `<h3>Agent activity</h3><div class="compact-list">${events.map((e) => `<div class="compact-row static"><span><strong>${esc(e.actor || 'AGENT')}</strong><small>${esc(e.message || '')}</small></span><em>${esc(e.occurred_at || '')}</em></div>`).join('')}</div>` : '';
  return issues || matchRows || audit ? issues + matchRows + audit : '<p class="empty-note">Evidence details appear after matching/tailoring.</p>';
}
function fontSelectorHtml(fonts = {}, preview = false) {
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
  button.onclick = async () => {
    const fonts = {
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
      await api('/api/workflows/' + encodeURIComponent(id) + '/font', {
        method: 'POST', body: JSON.stringify({ fonts }),
      });
      saved = true;
      button.textContent = 'Regenerating preview…';
      const preview = await fetch(detail.resume_preview_url, { cache: 'no-store' });
      if (!preview.ok) {
        const failure = await preview.json().catch(() => ({}));
        throw new Error(failure.error || ('HTTP ' + preview.status));
      }
      await preview.arrayBuffer();
      if (button.isConnected && $('#drawer').open) await openDrawer(id, 'resume');
      toast('Typography saved. The new review preview is ready.');
    } catch (error) {
      if (saved && button.isConnected && $('#drawer').open) {
        await openDrawer(id, 'resume').catch(() => {});
      }
      toast((saved ? 'Typography saved. Preview unavailable: ' : 'Font save failed: ') + error.message);
    } finally {
      button.disabled = false;
      button.textContent = 'Save font & regenerate preview';
    }
  };
}

function renderResume(d) {
  const obs = d.tailoring_observability || {};
  const trust = (d.view_models && d.view_models.pdf_trust) || { review_only: d.pdf_review_only || ['NEEDS_INPUT','FAILED'].includes(d.status) || (Number(obs.bullets_considered) > 0 && Number(obs.meaningful_jd_aligned_changes || 0) === 0), label: '' };
  const unverified = trust.review_only;
  const fallbackLabel = unverified ? 'Download PDF for review (not approved as tailored)' : 'Download tailored PDF';
  const preview = d.resume_preview_url ? `<p><a class="button" href="${esc(d.resume_preview_url)}" target="_blank">Preview tailored resume (PDF)</a></p>` : '';
  const pdf = d.pdf_url ? `<p><a class="button primary" href="${esc(d.pdf_url)}" target="_blank">${esc(trust.label || fallbackLabel)}</a></p>` : '';
  const stats = Number.isFinite(Number(obs.bullets_considered)) ? `<p class="muted small">${esc(obs.bullets_changed || 0)} of ${esc(obs.bullets_considered || 0)} experience bullets changed; ${esc(obs.meaningful_jd_aligned_changes || 0)} meaningful JD-aligned rewrites.</p>` : '';
  const noMeaningful = Number(obs.bullets_considered) > 0 && Number(obs.meaningful_jd_aligned_changes || 0) === 0 ? '<p class="empty-note">No meaningful evidence-backed rewrite was produced. Review the requirement evidence before using this PDF.</p>' : '';

  const fonts = d.fonts || {};
  const fontHtml = d.resume_preview_url ? fontSelectorHtml(fonts, unverified) : '';

  const saveBtn = d.resume_preview_url ? `<button type="button" class="primary" id="save-font-and-preview" style="margin-top:8px;">Save font & regenerate preview</button>` : '';

  return `${fontHtml}${saveBtn}${preview}${pdf}${stats}${noMeaningful}<h3>Diff / changes</h3>${renderResumeDiff(d)}<h3>Alignment</h3>${renderAlignment(d)}`;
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
    <section class="panel"><h3>Tailoring verdict</h3><p>${esc(verdict.verdict || 'Tailoring has not run yet.')}</p>${(verdict.enhanced_keywords || []).length ? `<p class="muted small">ATS-enhanced terms: ${verdict.enhanced_keywords.map((t) => esc(t)).join(', ')}</p>` : ''}</section>
    <section class="panel"><h3>Policy & gates</h3><p class="small">Policy: <strong>${esc(policy.verdict || 'n/a')}</strong></p>${(policy.reasons || []).length ? `<p class="muted small">${policy.reasons.map((r) => esc(r)).join(' · ')}</p>` : ''}<p class="small">JEV: <strong>${esc(policy.jev_decision || 'n/a')}</strong></p><p class="muted small">Invocations: ${inv.total || 0} total · ${inv.model || 0} model · ${inv.deterministic || 0} fallback · ${inv.failed || 0} failed</p></section>
  </div>
  ${trace}
  ${flags}`;
}

// W7 (A.2.3): Proof panel — read-only structured JSON from /api/workflows/:id/proof.
async function loadProofPanel(id) {
  const el = $('#panel-proof'); if (!el) return;
  el.innerHTML = '<p class="empty-note">Loading proof...</p>';
  try {
    const proof = await api('/api/workflows/' + encodeURIComponent(id) + '/proof');
    el.innerHTML = renderProof(proof);
  } catch (err) { el.innerHTML = `<p class="empty-note">Proof unavailable: ${esc(String((err && err.message) || err))}</p>`; }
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
function renderApplication(app) { if (!app || !app.ok) return '<p class="empty-note">Application preparation has not started.</p>'; const review = app.final_review; const needs = app.pending_questions || []; let html = renderDestinationVerification(app) + renderSessionPanel(app); if (needs.length) { html += `<h3>Answer to continue</h3><p class="muted small">The session pauses here until these are answered — right here, or from Needs Input / Telegram. Saving auto-resumes the session.</p>${needs.map(renderInlineQuestion).join('')}`; } if (review) { const confirmed = (review.questions || []).every((q) => !q.required || (reviewAnswer(q.value) && reviewAnswer(q.value) !== 'Needs confirmation')); html += `<h3>Final application review</h3><div class="plan-card"><strong>Plan v${esc(review.plan_version)}</strong><span class="mono">${esc(shortDigest(review.plan_digest))}</span><p>${esc(review.application_url || '')}</p>${review.country ? `<p class="muted small">Country: ${esc(countryLabel(review.country))}</p>` : ''}<div>${(review.questions || []).map((q) => `<div class="answer-row"><span>${esc(q.label)}</span><strong>${esc(reviewAnswer(q.value))}</strong><em>${esc(q.source || '')}</em></div>`).join('')}</div><button class="primary" data-submit-plan="${esc(review.plan_id)}" ${review.submission_ready && confirmed ? '' : 'disabled'}>Request APPLICATION_SUBMIT approval</button></div>`; } else if (!needs.length && app.stop_reason && !app.session_events) { const reason = app.stop_reason || ''; const stage = app.current_stage || ''; html += `<p class="empty-note">No application plan yet. A plan is created after browser preparation reaches final review.${app.workflow_status ? ` Current status: ${esc(app.workflow_status)}${stage ? ` at ${esc(stage)}` : ''}.` : ''}${reason ? ` Stop reason: ${esc(reason)}` : ''}</p>`; } return html; }
// W11: the durable session tape + takeover banner (plan 10 §2.3/§2.4).
function renderSessionPanel(app) { const events = app.session_events || []; if (!events.length && !app.go_apply_available) return ''; const state = app.session_state || ''; const badges = { APPLY_QUEUED: 'running', APPLY_RUNNING: 'running', WAITING_OTP: 'waiting', TAKEOVER: 'waiting', NEEDS_INPUT: 'waiting', READY_FOR_FINAL_REVIEW: 'ready', BLOCKED: 'blocked', FAILED: 'blocked' }; let html = `<h3>Live session ${state ? `<span class="badge ${esc(badges[state] || 'info')}" style="margin-left:6px">${esc(state)}</span>` : ''}</h3>`; if (events.length) { html += `<div class="session-tape">${events.map((e) => `<div class="tape-line"><time>${esc(String(e.occurred_at || '').replace('T', ' ').slice(11, 19))}</time><span class="tape-${esc(e.badge || 'info')}">${esc(e.message)}</span></div>`).join('')}</div>`; } else if (app.go_apply_available) { html += '<p class="muted small">No session yet — Go Apply starts a headed browser that fills known answers from your vault and stops honestly where it needs you.</p>'; } if (app.go_apply_available && state !== 'APPLY_QUEUED' && state !== 'APPLY_RUNNING') { html += `<p style="margin-top:8px"><button class="primary" data-go-apply="${esc(app.workflow_id)}">▶ Go Apply</button></p>`; } if (app.takeover_available) { html += `<div class="takeover-banner"><strong>⏸ Takeover ${state === 'TAKEOVER' ? '— you have the wheel' : '— verification step'}</strong><p>${state === 'TAKEOVER' ? 'The agent is fully stopped — no clicks, no timers — until you click Resume. Finish the step in the opened browser window; Resume re-observes the page and continues from wherever you left it.' : 'The site is waiting for a verification code — the Gmail OTP lookup handles it when enabled; otherwise finish it in the browser window and Resume.'}</p><div class="manual-actions"><button class="primary small" data-go-apply-resume="${esc(app.workflow_id)}">Resume agent</button><button class="small" data-manual="${esc(app.workflow_id)}" data-action="APPLIED">I'll apply on my own</button><button class="small" data-manual="${esc(app.workflow_id)}" data-action="SAVED">Come back later</button><button class="small danger" data-manual="${esc(app.workflow_id)}" data-action="IGNORED">Archive</button></div></div>`; } return html; }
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
function pendingApproval() { return ((current && current.approvals) || []).find((a) => ['PENDING', 'HELD'].includes(a.status)); }
// W7 (A.2.6): proper tablist semantics — role=tab wiring lives in index.html;
// roving tabindex + arrow/Home/End keyboard support per doc 05 §5.3.
function setTab(name) { $$('[data-tab]').forEach((b) => { const active = b.dataset.tab === name; b.setAttribute('aria-selected', String(active)); b.tabIndex = active ? 0 : -1; const panel = $('#panel-' + b.dataset.tab); if (panel) panel.hidden = !active; }); if (name === 'proof' && current) loadProofPanel(current.workflow_id); }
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
  try { await loadWorkflows(); } catch (err) { ok = false; }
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
    warning.innerHTML = (stale
      ? '<strong>Failed to load applications. Showing cached data.</strong> These rows may be outdated. '
      : '<strong>Failed to load applications.</strong> No cached rows are available. ')
      + '<button type="button" id="applications-retry">Retry</button>';
    warning.querySelector('#applications-retry').onclick = () => loadApplications();
  } else if (warning) { warning.hidden = true; warning.innerHTML = ''; }
  $('#applications-body').innerHTML = rows.length ? `<div class="table-wrap${stale ? ' is-stale' : ''}"><table><thead><tr><th>Role</th><th>Company</th><th>Country</th><th>Status</th><th>Application</th></tr></thead><tbody>${rows.map((r) => `<tr><td>${esc(r.role)}</td><td>${esc(r.company)}</td><td>${esc(countryLabel(r.country || ''))}</td><td>${stale ? '<span class="badge stale">Stale</span> ' : ''}${esc(r.status)}</td><td><button data-open="${esc(r.id || r.workflow_id)}">Open</button></td></tr>`).join('')}</tbody></table></div>` : (ok ? '<p class="empty-note">No applications yet.</p>' : '<p class="read-state error" role="alert">Applications could not be loaded. Use Retry above.</p>');
}
async function loadApprovals() { const data = await api('/api/approvals'); const rows = data.approvals || []; const pending = rows.filter((a) => ['PENDING','HELD'].includes(a.status)); const history = rows.filter((a) => !['PENDING','HELD'].includes(a.status)); const approvalContext = (a) => { const bits = []; if (a.country) bits.push(countryLabel(a.country)); if (a.selected_profile_domain) bits.push(a.selected_profile_domain); return bits.length ? `<p class="muted small">${esc(bits.join(' / '))}</p>` : ''; };
const card = (a) => `<article class="approval-card"><header><strong>${esc(a.type_label)}</strong><span class="badge ${esc(String(a.status || '').toLowerCase())}">${esc(a.status)}</span></header><p>${esc(a.company || 'Unknown company')} - ${esc(a.role || '')}</p>${approvalContext(a)}<p class="mono small">${esc(shortDigest(a.artifact_digest))}</p>${['PENDING','HELD'].includes(a.status) ? `<button data-approval="${esc(a.approval_id)}" data-action="APPROVE" data-rev="${a.request_revision}" class="primary">${a.approval_type === 'APPLICATION_SUBMIT' ? 'Approve & Submit' : 'Approve'}</button><button data-approval="${esc(a.approval_id)}" data-action="HOLD" data-rev="${a.request_revision}">Hold</button><button data-approval="${esc(a.approval_id)}" data-action="REJECT" data-rev="${a.request_revision}" class="danger">Reject</button>` : ''}</article>`; $('#approvals-body').innerHTML = `<section class="panel"><h2>Pending</h2>${pending.length ? pending.map(card).join('') : '<p class="empty-note">No pending approvals.</p>'}</section><section class="panel secondary"><h2>History</h2>${history.length ? history.map(card).join('') : '<p class="empty-note">No resolved approvals yet.</p>'}</section>`; await refreshCounts(); }
function renderNeedsQuestion(q) { const header = `<header><strong>${esc(q.company || 'Unknown company')} - ${esc(q.role || '')}</strong><span>${esc(q.status)}</span></header>`; const country = q.country ? `<p class="muted small">${esc(countryLabel(q.country))}${q.region && q.region !== q.country ? ' / ' + esc(countryLabel(q.region)) : ''}</p>` : ''; if (q.kind === 'workflow_attention') { const manual = !!q.stop_kind; const actions = manual ? `<div class="manual-actions"><span class="muted small">Handle it manually:</span><button data-manual="${esc(q.workflow_id)}" data-action="APPLIED" class="small primary">I'll apply on my own</button><button data-manual="${esc(q.workflow_id)}" data-action="SAVED" class="small">Come back later</button><button data-manual="${esc(q.workflow_id)}" data-action="IGNORED" class="small danger">Archive</button></div><p class="muted small">Applying on my own moves the row to Applied on the grid · Come back later pauses it (Needs Input clears, return anytime) · Archive parks it under Archived on the grid. Every action is written to the audit trail as a user decision.</p>` : `<p class="muted small">This stop needs a code-level review before the workflow can continue — no manual shortcut is offered.</p>`; return `<article class="question-card">${header}${country}<p><b>${esc(q.question)}</b></p><p class="muted">${esc(q.reason || 'Review this workflow.')}</p>${claimIssuesHtml(q.claim_issues)}<div class="attention-actions"><button data-open="${esc(q.workflow_id)}">Open workflow</button>${actions}</div></article>`; } const grouped = (q.batch_count || 0) > 1; const batchBar = grouped ? `<div class="batch-bar"><span class="muted">${esc(q.batch_count)} questions in one session for this application</span><button class="primary" data-answer-batch="1" data-workflow="${esc(q.workflow_id)}" data-snapshot-question="${esc(q.question_id)}" data-snapshot-hash="${esc(q.options_hash || '')}">Save All</button></div>` : ''; return `<article class="question-card">${header}${country}${batchBar}<p><b>Question:</b> ${esc(q.question)}</p><p class="muted">Reason: ${esc(q.reason || 'No approved reusable answer exists.')}</p>${controlForQuestion(q)}${saveFutureControl(q)}<button class="primary" data-answer="${esc(q.question_id)}" data-workflow="${esc(q.workflow_id)}" data-key="${esc(q.canonical_key)}" data-options-hash="${esc(q.options_hash || '')}">Save answer</button></article>`; }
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
async function saveQuestionDraft(qid) {
  const card = document.querySelector(`[data-answer="${CSS.escape(qid)}"]`);
  const workflowId = card ? card.dataset.workflow : '';
  if (!workflowId) return;
  const value = readTypedValue(qid);
  // Blank text drafts are not persisted; typed choices are saved as typed.
  if (value === '' || (Array.isArray(value) && !value.length)) return;
  const res = await api('/api/needs-input/' + encodeURIComponent(qid) + '/draft', { method: 'POST', body: JSON.stringify({ value, workflow_id: workflowId }) });
  if (res && res.ok === false) toast('Draft not saved: ' + (res.error || 'check the value'));
}
// S4.1: restore a server-stored draft into the rendered control. A stale draft
// (options changed since it was typed) is shown as a notice, never applied.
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
  // S4.2: send the snapshot captured at render time. The server saves only these
  // questions and pins each to this application.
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
async function loadSettings() {
  const h = await api('/api/health'); const caps = await api('/api/capabilities');
  let du = null; try { du = await api('/api/daily-use'); } catch (err) { /* strip degrades to "unavailable" */ }
  $('#health-dot').textContent = h.ok ? 'healthy' : 'check';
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
  <div><span class="label">Prompt logging (${esc((rt.prompt_logging || {}).env || '')})</span><strong>${esc((rt.prompt_logging || {}).level || 'full')}</strong></div>
  </div><p class="muted small">Runtime values are read from the environment and durable settings; the UI never edits .env. Invocation details live in ${(rt.prompt_logging || {}).file || 'logs/llm/invocations.jsonl'} and in each workflow's Pipeline view.</p></article>`;
  const dailyUseHtml = du ? `<article class="panel"><h2>Daily-use gate <span class="muted small" style="margin-left:auto;font-weight:400">v0.7 entry · plan 11 §5</span></h2><div class="dailyuse-strip"><span class="tag${du.gate_met ? ' ok' : ''}">${esc(du.gate_met ? 'GATE MET' : du.days_used + ' / ' + du.target_days + ' days')}</span><span class="empty-note">${esc(du.gate_met ? '28 distinct days recorded — plan 13 §6.1 criterion 1 satisfied' : du.days_needed + ' more day(s) needed · first ' + (du.first || '—') + ' · streak ' + du.current_streak + ' (longest ' + du.longest_streak + ')' + (du.earliest_met_if_daily ? ' · earliest if used daily from first: ' + du.earliest_met_if_daily : ''))}</span></div><p class="muted small">A day counts when you open this UI or send an authorized Telegram command — worker and scheduler activity never counts. Attest days from before the tracker with <code>python -m src.workflow.daily_use --mark YYYY-MM-DD</code>.</p></article>` : '<article class="panel"><h2>Daily-use gate</h2><p class="empty-note">Daily-use status unavailable.</p></article>';
  $('#settings-body').innerHTML = `${runtimeHtml}${dailyUseHtml}<article class="panel"><h2>ATS keyword boost</h2><label class="switch-row"><input id="ats-toggle" type="checkbox" ${caps.ats_mode ? 'checked' : ''}${llmEnabled ? '' : ' disabled aria-disabled="true"'}> ATS keyword boost: ${caps.ats_mode ? 'ON' : 'OFF'}</label>${toggleReason}</article><article class="panel" id="discovery-config-panel"><h2>Discovery configuration <span class="muted small" style="margin-left:auto;font-weight:400">live in <code>data/settings.json</code> · edits write straight to the file</span></h2><p class="empty-note">Loading discovery configuration...</p></article><article class="panel" id="autopilot-config-panel"><h2>Pipeline autopilot</h2><p class="empty-note">Loading autopilot configuration...</p></article><article class="panel"><h2>Health</h2><pre class="health-json">${esc(JSON.stringify(h, null, 2))}</pre></article>`;
  const atsToggle = $('#ats-toggle');
  atsToggle.onchange = async (e) => { if (atsToggle.disabled) return; const r = await api('/api/settings/ats-mode', { method: 'POST', body: JSON.stringify({ enabled: e.target.checked }) }); toast('ATS keyword boost: ' + (r.ats_mode ? 'ON' : 'OFF')); loadSettings(); };
  loadDiscoveryConfig().catch((err) => { const el = $('#discovery-config-panel'); if (el) el.innerHTML = el.innerHTML.replace('Loading discovery configuration...', 'Discovery config unavailable: ' + esc(String(err.message || err))); });
  loadAutopilotConfig().catch((err) => { const el = $('#autopilot-config-panel'); if (el) el.innerHTML = '<h2>Pipeline autopilot</h2><p class="muted">Autopilot config unavailable: ' + esc(String(err.message || err)) + '</p>'; });
  await loadVault();
  await loadMismatchAnalytics();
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
// every run lands at READY_FOR_FINAL_REVIEW — nothing is submitted without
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
  <p class="disc-note">Prepares only — every run lands at <b>READY_FOR_FINAL_REVIEW</b>; nothing is submitted without approval. Effective floor: <span class="mono">${esc(String(cfg.effective_min_score ?? '—'))}</span> (${esc(String(cfg.min_score_source || ''))}). Last run: ${last.ts ? esc(last.ts + ' · ' + last.count + ' picks · ' + last.mode) : 'never'}${lastResults ? esc(' · batch: imported ' + (lastResults.imported || 0) + ', reused ' + (lastResults.reused || 0) + ', prepared ' + (lastResults.prepared || 0) + ((lastResults.failed || 0) ? ', FAILED ' + lastResults.failed : '')) : ''}${nr.schedule_label ? esc(' · next run ' + nr.schedule_label + (nr.is_due ? ' (due now)' : nr.backfill_due ? ' (backfill due)' : '')) : ''}.</p>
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
  return `<option value=""${wanted ? '' : ' selected'}>Unspecified</option>` + DISCOVERY_COUNTRIES.map(([c, d]) => `<option value="${esc(c)}"${c === wanted ? ' selected' : ''}>${esc(d)}</option>`).join('');
}
function countryDisplay(code) { const hit = DISCOVERY_COUNTRIES.find(([c]) => c === String(code || '').toUpperCase()); return hit ? hit[1] : String(code || ''); }
function discoveryInitials(company) { const words = String(company || '').trim().split(/\s+/).filter(Boolean); return words.length ? words.slice(0, 2).map((w) => w[0]).join('').toUpperCase() : '?'; }
function boardLabel(board) { const b = String(board || ''); return b ? b[0].toUpperCase() + b.slice(1) : ''; }
function discoveryListInput(id) { return ($('#' + id)?.value || '').split(/[,\n;]+/).map((value) => value.trim()).filter(Boolean); }
function discoverySetListInput(id, values) { const el = $('#' + id); if (el) el.value = Array.isArray(values) ? values.join(', ') : ''; }
function discoveryProfileDraft() {
  const number = (id) => Number($('#' + id)?.value || 0) || 0;
  return {
    profile_id: discActiveProfile?.profile_id || '',
    name: discActiveProfile?.name || '',
    role_query: $('#disc-role')?.value.trim() || '',
    title: $('#disc-role')?.value.trim() || '',
    country_code: $('#disc-country')?.value || '',
    location_text: $('#disc-location')?.value.trim() || '',
    posted_within_hours: number('disc-posted') || 24,
    sites: [...discSites],
    xray_sites: [...discXsites],
    title_alternatives: discoveryListInput('disc-title-alternatives'),
    aliases: discoveryListInput('disc-aliases'),
    curated_synonyms: discoveryListInput('disc-curated-synonyms'),
    skills: discoveryListInput('disc-skills'),
    seniority: $('#disc-seniority')?.value.trim() || '',
    experience: $('#disc-experience')?.value.trim() || '',
    sector: $('#disc-sector')?.value.trim() || '',
    mode: $('#disc-work-mode')?.value || '',
    authorization: $('#disc-authorization')?.value.trim() || '',
    salary_min: number('disc-salary-min'),
    salary_max: number('disc-salary-max'),
    salary_currency: $('#disc-salary-currency')?.value.trim().toUpperCase() || '',
    salary_type: $('#disc-salary-type')?.value.trim().toLowerCase() || '',
    employment_types: discoveryListInput('disc-employment-types'),
    exclusions: discoveryListInput('disc-exclusions'),
    mode_hard_filter: !!$('#disc-mode-hard-filter')?.checked,
    country_hard_filter: !!$('#disc-country-hard-filter')?.checked,
    salary_hard_filter: !!$('#disc-salary-hard-filter')?.checked,
  };
}
function discoveryProfileDraftIsDirty() {
  if (!discActiveProfile) return false;
  const draft = discoveryProfileDraft();
  const saved = { ...draft };
  for (const key of Object.keys(saved)) {
    if (key === 'profile_id' || key === 'name') continue;
    if (Array.isArray(saved[key])) saved[key] = Array.isArray(discActiveProfile[key]) ? discActiveProfile[key] : [];
    else if (typeof saved[key] === 'boolean') saved[key] = !!discActiveProfile[key];
    else if (key === 'salary_min' || key === 'salary_max' || key === 'posted_within_hours') saved[key] = Number(discActiveProfile[key] || 0) || 0;
    else saved[key] = String(discActiveProfile[key] ?? '');
  }
  return JSON.stringify(draft) !== JSON.stringify(saved);
}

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
    const sel = $('#disc-country'); if (sel) sel.innerHTML = discoveryCountryOptions('');
    return;
  }
  discSites = Array.isArray(p.sites) ? [...p.sites] : [];
  discXsites = Array.isArray(p.xray_sites) ? [...p.xray_sites] : [];
  if (heading) heading.textContent = p.role_query || p.name || p.profile_id;
  if (sub) sub.innerHTML = `Saved profile <b>${esc(p.profile_id)}</b> · posted within ${esc(p.posted_within_hours)}h · <b>${esc(countryDisplay(p.country_code) || 'country unspecified')}</b>${p.location_text ? ` · ${esc(p.location_text)}` : ''} · runs daily ${esc(String(settings.schedule || '—'))}`;
  const role = $('#disc-role'); if (role) role.value = p.role_query || '';
  const loc = $('#disc-location'); if (loc) loc.value = p.location_text || '';
  const country = $('#disc-country'); if (country) country.innerHTML = discoveryCountryOptions(p.country_code);
  discoverySetListInput('disc-title-alternatives', p.title_alternatives);
  discoverySetListInput('disc-aliases', p.aliases);
  discoverySetListInput('disc-curated-synonyms', p.curated_synonyms);
  discoverySetListInput('disc-skills', p.skills);
  discoverySetListInput('disc-employment-types', p.employment_types);
  discoverySetListInput('disc-exclusions', p.exclusions);
  $('#disc-seniority').value = p.seniority || '';
  $('#disc-experience').value = p.experience || '';
  $('#disc-sector').value = p.sector || '';
  $('#disc-work-mode').value = p.mode || '';
  $('#disc-authorization').value = p.authorization || '';
  $('#disc-salary-min').value = Number(p.salary_min || 0) || '';
  $('#disc-salary-max').value = Number(p.salary_max || 0) || '';
  $('#disc-salary-currency').value = p.salary_currency || '';
  $('#disc-salary-type').value = p.salary_type || '';
  $('#disc-mode-hard-filter').checked = !!p.mode_hard_filter;
  $('#disc-country-hard-filter').checked = !!p.country_hard_filter;
  $('#disc-salary-hard-filter').checked = !!p.salary_hard_filter;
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
  if (role) role.value = $('#disc-role')?.value || discActiveProfile?.role_query || '';
  const location = $('#disc-xray-loc');
  if (location) location.value = $('#disc-location')?.value || discActiveProfile?.location_text || '';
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
    if (discActiveProfile) {
      params.set('profile_id', discActiveProfile.profile_id);
      params.set('criteria', JSON.stringify(discoveryProfileDraft()));
    }
    const r = await api('/api/discovery/xray/preview?' + params.toString());
    const revisionNote = r.preview_matches_saved_profile === false
      ? 'staged criteria · Save search before Search now'
      : (r.criteria_revision ? `saved query ${esc(r.criteria_revision.slice(0, 12))}` : 'preview only');
    el.innerHTML = r.query
      ? `<b>${esc(r.query)}</b> <span class="muted">— ${revisionNote}; provider query is not eligibility proof</span>`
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
      ...discoveryProfileDraft(),
      expected_criteria_revision: discActiveProfile.criteria_revision,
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
  if (discoveryProfileDraftIsDirty()) return toast('Save the staged search criteria before running this profile.');
  if (discActiveProfile && !discActiveProfile.criteria_revision) return toast('Refresh the saved search before running to confirm its query revision.');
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
  const url = btn.dataset.url;
  const row = btn.closest('.disc-job');
  if (!url || !row) return;
  const rowBtns = row.querySelector('.disc-rowbtns');
  if (rowBtns) rowBtns.innerHTML = '<span class="chip">Importing…</span>';
  try {
    const r = await api('/api/discovery/jobs/import', { method: 'POST', body: JSON.stringify({ canonical_apply_url: url }) });
    toast(r.reused ? `Already imported → workflow ${r.workflow_id}` : `Imported → workflow ${r.workflow_id} · source=discovery · approval gates unchanged`);
    await Promise.all([loadDiscoveryFeed(), loadDiscoveryImports()]);
  } catch (err) {
    toast('Import failed: ' + String((err && err.message) || err));
    await loadDiscoveryFeed();
  }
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
async function startJob(e) { e.preventDefault(); let body; if (jobTab === 'manual') { const description = $('#job-description').value.trim(); if (!description) return toast('Paste a job description first'); body = { job_description: description, company: $('#job-company').value.trim(), title: $('#job-title').value.trim(), target_country: $('#job-manual-country').value }; } else { const url = $('#job-url').value.trim(); if (!url) return toast('Enter a job URL'); body = { job_url: url, target_country: $('#job-country').value }; } const result = await api('/api/workflows/start', { method: 'POST', body: JSON.stringify(body) }); $('#job-modal').close(); $('#job-form').reset(); setJobTab('url'); toast(`Workflow ${result.workflow_id} started`); await loadWorkflows(); }
async function bulkImport(e) { e.preventDefault(); const file = $('#bulk-file').files[0]; if (!file) return; const form = new FormData(); form.append('file', file); const result = await api('/api/jobs/import-file', { method: 'POST', body: form }); $('#bulk-modal').close(); $('#bulk-form').reset(); toast(`Import: ${(result.intake || {}).created || 0} new`); await loadWorkflows(); }
async function uploadResume(e) { e.preventDefault(); const file = $('#resume-file').files[0]; if (!file) return; const form = new FormData(); form.append('file', file); form.append('target_country', $('#resume-country').value); form.append('target_domain', $('#resume-domain').value); const result = await api('/api/resumes/upload', { method: 'POST', body: form }); $('#resume-modal').close(); $('#resume-form').reset(); toast(`Registered ${result.profile_id}`); await loadResumes(); }
async function startWorkflowForJob(jobId) { const result = await api('/api/workflows/start', { method: 'POST', body: JSON.stringify({ job_id: jobId }) }); toast(`Workflow ${result.workflow_id} started`); await loadWorkflows(); await openDrawer(result.workflow_id); }
function exportCsv() { window.location.assign('/api/workflows/export-csv'); }

function bind() {
  window.addEventListener('hashchange', () => setView((location.hash || '#home').slice(1)));
  $$('[data-nav]').forEach((a) => a.onclick = () => setView(a.dataset.nav));
  // W7 (G17): collapsible rail (topbar toggle; rail itself is the 62px icon rail).
  $('#rail-toggle').onclick = () => { const hiddenNow = $('#shell').classList.toggle('rail-hidden'); $('#rail-toggle').setAttribute('aria-expanded', String(!hiddenNow)); };
  $('#global-search').addEventListener('input', () => activeView === 'resumes' ? renderResumes() : activeView === 'jobs' ? renderWorkflows() : activeView === 'discovery' ? loadDiscoveryFeed().catch(() => {}) : null);
  $('#home-refresh').onclick = () => loadHome().catch((e) => toast(e.message)); $('#approvals-refresh').onclick = () => loadApprovals().catch((e) => toast(e.message)); $('#needs-refresh').onclick = () => loadNeeds().catch((e) => toast(e.message)); $('#settings-refresh').onclick = () => loadSettings().catch((e) => toast(e.message));
  $('#new-job').onclick = () => { setJobTab('url'); $('#job-modal').showModal(); }; $('#bulk-import').onclick = () => $('#bulk-modal').showModal(); $('#export-csv').onclick = exportCsv; $('#upload-resume').onclick = () => $('#resume-modal').showModal();
  $$('[data-close]').forEach((b) => b.onclick = () => $('#' + b.dataset.close).close()); $$('[data-jobtab]').forEach((b) => b.onclick = () => setJobTab(b.dataset.jobtab));
  $('#job-form').onsubmit = (e) => startJob(e).catch((err) => toast(err.message)); $('#bulk-form').onsubmit = (e) => bulkImport(e).catch((err) => toast(err.message)); $('#resume-form').onsubmit = (e) => uploadResume(e).catch((err) => toast(err.message));
  (function initResumeTemplateSample() {
    const form = $('#resume-form');
    if (!form || $('#resume-template-sample')) return;
    const button = document.createElement('button');
    button.type = 'button'; button.id = 'resume-template-sample'; button.className = 'small';
    button.textContent = 'Preview US Letter template sample (synthetic)';
    form.appendChild(button);
    button.onclick = async () => {
      button.disabled = true;
      try {
        const data = await api('/api/templates/sample?region=US');
        let modal = $('#resume-template-preview');
        if (!modal) {
          modal = document.createElement('dialog');
          modal.id = 'resume-template-preview';
          modal.className = 'modal template-preview-modal';
          modal.innerHTML = '<header><strong>Résumé template sample</strong><button type="button" id="resume-template-preview-close">Close</button></header><iframe title="Résumé template sample"></iframe>';
          document.body.appendChild(modal);
          $('#resume-template-preview-close').onclick = () => modal.close();
        }
        modal.querySelector('iframe').srcdoc = data.html || '';
        modal.showModal();
      } catch (err) { toast('Template sample unavailable: ' + String(err.message || err)); }
      finally { button.disabled = false; }
    };
  })();
  $('#refresh').onclick = () => loadWorkflows().catch((err) => toast(err.message)); $('#refresh-resumes').onclick = () => loadResumes().catch((err) => toast(err.message)); ['country-filter','status-filter'].forEach((id) => $('#' + id).onchange = () => { page = 1; renderWorkflows(); }); ['resume-country-filter','resume-domain-filter'].forEach((id) => $('#' + id).onchange = renderResumes);
  $('#reset-workflows').onclick = () => { $('#country-filter').value = ''; $('#status-filter').value = ''; activeTab = 'all'; page = 1; renderWorkflows(); }; $('#reset-resumes').onclick = () => { $('#resume-country-filter').value = ''; $('#resume-domain-filter').value = ''; renderResumes(); };
  $('#prev').onclick = () => { if (page > 1) { page -= 1; renderWorkflows(); } }; $('#next').onclick = () => { page += 1; renderWorkflows(); };
  // W7 (G18): view tabs (client presets), server-side sort via header buttons,
  // column picker with localStorage persistence, review-first-selected.
  $$('[data-view]').forEach((b) => b.onclick = () => { activeTab = b.dataset.view; page = 1; renderWorkflows(); });
  $$('.sort[data-sort]').forEach((b) => b.onclick = (e) => { e.stopPropagation(); const key = b.dataset.sort; if (sortKey === key) sortDir = sortDir === 'asc' ? 'desc' : 'asc'; else { sortKey = key; sortDir = key === 'role' ? 'asc' : 'desc'; } page = 1; loadWorkflows().catch((err) => toast(err.message)); });
  $('#column-options').innerHTML = Object.entries(columns).map(([key, on]) => `<label><input type="checkbox" data-column="${key}"${on ? ' checked' : ''}>${esc(COLUMN_NAMES[key])}</label>`).join('');
  $('#column-options').addEventListener('change', (e) => { const key = e.target.dataset.column; if (!key) return; columns[key] = e.target.checked; try { localStorage.setItem('gce-columns', JSON.stringify(columns)); } catch (_) {} renderWorkflows(); });
  $('#review-selected').onclick = () => { const first = [...selectedIds][0]; if (first) openDrawer(first).catch((err) => toast(err.message)); };
  $('#rows').onclick = (e) => {
    const proofBtn = e.target.closest('[data-proof]');
    if (proofBtn) { e.stopPropagation(); openDrawer(proofBtn.dataset.proof, 'proof').catch((err) => toast(err.message)); return; }
    if (e.target.closest('a,input,select,button')) return;
    const row = e.target.closest('[data-id]'); if (!row) return;
    if (row.dataset.job === '1') startWorkflowForJob(row.dataset.id).catch((err) => toast(err.message)); else { row.focus(); openDrawer(row.dataset.id).catch((err) => toast(err.message)); }
  };
  $('#rows').onkeydown = (e) => { if (e.target.matches('tr') && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); const row = e.target; if (row.dataset.job === '1') startWorkflowForJob(row.dataset.id).catch((err) => toast(err.message)); else openDrawer(row.dataset.id).catch((err) => toast(err.message)); } };
  $('#select-all').onchange = (e) => { $$('#rows .row-select:not(:disabled)').forEach((c) => { c.checked = e.target.checked; if (c.checked) selectedIds.add(c.dataset.id); else selectedIds.delete(c.dataset.id); const tr = c.closest('tr'); if (tr) tr.classList.toggle('selected', c.checked); }); updateBulkBar(); };
  $('#rows').addEventListener('change', (e) => { const cb = e.target.closest('.row-select'); if (cb) { if (cb.checked) selectedIds.add(cb.dataset.id); else selectedIds.delete(cb.dataset.id); const tr = cb.closest('tr'); if (tr) tr.classList.toggle('selected', cb.checked); updateBulkBar(); return; } });
  $('#bulk-status').innerHTML = statusOptionsHtml('', 'Select tracking status'); $('#bulk-apply').onclick = () => applyBulkStatus().catch((e) => toast(e.message)); $('#bulk-clear').onclick = clearSelection;
  // Drawer: tabs, proof entry point, overlay-click close, focus return,
  // keyboard tabs, two-click reject (doc 05 §5.4).
  $('#close-drawer').onclick = () => $('#drawer').close();
  $('#show-pipeline').onclick = () => { $('#drawer').close(); location.hash = '#pipeline:' + (current && current.workflow_id ? current.workflow_id : ''); };
  // Collapsible nested diff boxes (L1 sections / L2 entities).
  document.body.addEventListener('click', (e) => { const btn = e.target.closest('[data-collapse]'); if (btn) { const box = btn.parentElement; if (box) box.classList.toggle('collapsed'); } });
  document.body.addEventListener('change', (e) => { const mapping = e.target.closest('[data-map]'); if (!mapping) return; const card = mapping.closest('.question-card'); const button = card && card.querySelector('[data-answer]'); if (button) button.dataset.key = mapping.value; const save = card && card.querySelector('[data-save]'); if (save && ['race_ethnicity', 'gender', 'veteran_status', 'disability_status'].includes(mapping.value)) save.checked = false; });
  // S4.1: private server-side draft on edit. A draft is never an answer and
  // is not stored in browser storage.
  document.body.addEventListener('change', (e) => { const el = e.target.closest('[data-value]'); if (!el) return; saveQuestionDraft(el.dataset.value).catch(() => {}); });
  document.body.addEventListener('input', (e) => { const el = e.target.closest('input[type="text"][data-value], textarea[data-value]'); if (!el) return; saveQuestionDraft(el.dataset.value).catch(() => {}); });
  // G2 single Save follows the same option-set contract as Save All. Keep the
  // legacy handler for ordinary questions; this capture handles only mismatch
  // cards and prevents a stale DOM choice from bypassing the snapshot hash.
  document.body.addEventListener('click', async (e) => {
    const btn = e.target.closest('[data-answer]'); if (!btn) return;
    const card = btn.closest('.question-card');
    const hash = card && card.querySelector(`[data-options-hash="${CSS.escape(btn.dataset.answer)}"]`);
    if (!hash) return;
    e.preventDefault(); e.stopImmediatePropagation(); btn.disabled = true;
    try {
      const qid = btn.dataset.answer;
      const input = card.querySelector(`[data-value="${CSS.escape(qid)}"]`);
      const save = card.querySelector(`[data-save="${CSS.escape(qid)}"]`);
      const mapping = card.querySelector(`[data-map="${CSS.escape(qid)}"]`);
      const value = input && (input.multiple ? Array.from(input.selectedOptions).map(o => o.value) : input.value);
      const result = await api('/api/needs-input/' + encodeURIComponent(qid) + '/answer', {
        method: 'POST', body: JSON.stringify({ value, workflow_id: btn.dataset.workflow || app_workflow_id(),
          actor: 'ui', save_for_future_use: !!(save && save.checked),
          canonical_key: mapping ? mapping.value : (btn.dataset.key || ''), options_hash: hash.value }),
      });
      toast(result.preparation_queued ? 'Answer saved. Re-observing the application...' : 'Answer saved.');
      await loadNeeds(); if (current) await openDrawer(current.workflow_id, 'application');
    } catch (err) { toast('Answer needs review: ' + String((err && err.message) || err)); await loadNeeds(); }
    finally { btn.disabled = false; }
  }, true);
  $$('[data-tab]').forEach((b) => b.onclick = () => setTab(b.dataset.tab));
  $('#show-proof').onclick = () => setTab('proof');
  $('#drawer').addEventListener('keydown', (e) => { if (e.target.closest('.tabs') && ['ArrowRight', 'ArrowLeft', 'Home', 'End'].includes(e.key)) tabKeydown(e); });
  $('#drawer').addEventListener('click', (e) => { if (e.target === $('#drawer') && e.clientX < $('#drawer').getBoundingClientRect().left) $('#drawer').close(); });
  $('#drawer').addEventListener('close', () => { if (drawerReturnFocus && drawerReturnFocus.isConnected) { drawerReturnFocus.focus(); } drawerReturnFocus = null; resetRejectButton(); });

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
  document.body.addEventListener('click', async (e) => { const verifyBtn = e.target.closest('[data-verify-destination]'); if (verifyBtn) return verifyDestination(verifyBtn); const goBtn = e.target.closest('[data-go-apply]'); if (goBtn) { goBtn.disabled = true; try { const r = await api('/api/workflows/' + encodeURIComponent(goBtn.dataset.goApply) + '/go-apply', { method: 'POST', body: '{}' }); toast(r.dedupe_key && r.status !== 'pending' ? 'Go Apply queued — this application is already queued.' : 'Go Apply queued — the headed browser starts when the worker drains it.'); if (current) await openDrawer(current.workflow_id, 'application'); } catch (err) { toast('Go Apply failed: ' + String((err && err.message) || err)); } finally { goBtn.disabled = false; } return; } const resumeBtn = e.target.closest('[data-go-apply-resume]'); if (resumeBtn) { resumeBtn.disabled = true; try { await api('/api/workflows/' + encodeURIComponent(resumeBtn.dataset.goApplyResume) + '/go-apply-resume', { method: 'POST', body: '{}' }); toast('Resume requested — the agent re-observes the page and continues.'); if (current) await openDrawer(current.workflow_id, 'application'); } catch (err) { toast('Resume failed: ' + String((err && err.message) || err)); } finally { resumeBtn.disabled = false; } return; } const man = e.target.closest('[data-manual]'); if (man) { man.disabled = true; try { await handleManually(man.dataset.manual, man.dataset.action); } catch (err) { toast('Action failed: ' + String((err && err.message) || err)); } finally { man.disabled = false; } return; } const open = e.target.closest('[data-open]'); if (open) return openDrawer(open.dataset.open).catch((err) => toast(err.message)); const evl = e.target.closest('[data-proof-link]'); if (evl) { setTab('proof'); return; } const ans = e.target.closest('[data-answer]'); if (ans) { ans.disabled = true; try { const qid = ans.dataset.answer; const save = document.querySelector(`[data-save="${CSS.escape(qid)}"]`); await api('/api/needs-input/' + encodeURIComponent(qid) + '/answer', { method: 'POST', body: JSON.stringify({ value: readTypedValue(qid), workflow_id: ans.dataset.workflow, canonical_key: ans.dataset.key, save_for_future_use: !!(save && save.checked) }) }); toast('Answer saved'); await loadNeeds(); } catch (err) { toast('Answer failed: ' + String((err && err.message) || err)); } finally { ans.disabled = false; } return; }
  // G3 (Astra): suggestion propose / pre-select / dismiss — the human's Save
  // stays the only path to a persisted answer (server re-validates anyway).
  const sugBtn = e.target.closest('[data-suggest]'); if (sugBtn) { sugBtn.disabled = true; try { const r = await api('/api/needs-input/' + encodeURIComponent(sugBtn.dataset.suggest) + '/suggest', { method: 'POST', body: '{}' }); if (r.llm_suggestion && r.llm_suggestion.proposed_exact_option) toast('Suggestion ready — review it and press Save answer yourself.'); else toast(r.reason || 'No suggestion — answer manually.'); await loadNeeds(); } catch (err) { toast('Suggestion unavailable: ' + String((err && err.message) || err)); } finally { sugBtn.disabled = false; } return; }
  const useSug = e.target.closest('[data-use-suggestion]'); if (useSug) { const sel = document.querySelector(`[data-value="${CSS.escape(useSug.dataset.useSuggestion)}"]`); if (sel) { sel.value = useSug.dataset.option; sel.dispatchEvent(new Event('change', { bubbles: true })); toast('Pre-selected for review — press Save answer to commit.'); } else { toast('Open this card to review the suggestion.'); } return; }
  const disSug = e.target.closest('[data-dismiss-suggestion]'); if (disSug) { disSug.disabled = true; try { await api('/api/needs-input/' + encodeURIComponent(disSug.dataset.dismissSuggestion) + '/dismiss-suggestion', { method: 'POST', body: '{}' }); toast('Suggestion dismissed.'); await loadNeeds(); } catch (err) { toast('Could not dismiss: ' + String((err && err.message) || err)); } finally { disSug.disabled = false; } return; }
  const batchBtn = e.target.closest('[data-answer-batch]'); if (batchBtn) { batchBtn.disabled = true; try { const wf = batchBtn.dataset.workflow; const batch = snapshotBatchFor(batchBtn); await answerBatch(batch); } catch (err) { toast('Save All failed: ' + String((err && err.message) || err)); } finally { batchBtn.disabled = false; } return; } const appr = e.target.closest('[data-approval]'); if (appr) { appr.disabled = true; try { const result = await api('/api/approvals/' + encodeURIComponent(appr.dataset.approval) + '/resolve', { method: 'POST', body: JSON.stringify({ action: appr.dataset.action, request_revision: Number(appr.dataset.rev || 1) }) }); const exec = result.application_execution; if (exec && exec.stale) toast(exec.reason || 'Plan changed; review the latest plan.'); else if (exec) toast(exec.status === 'DRY_RUN' ? 'Dry run completed - application was not externally submitted.' : (exec.status || exec.reason || 'Submitted')); else toast(((result.resolution && result.resolution.status) || 'Decision recorded')); await loadApprovals(); } catch (err) { toast(classifyDecisionError(err).toast); } finally { appr.disabled = false; } return; } const plan = e.target.closest('[data-submit-plan]'); if (plan) { plan.disabled = true; try { const r = await api('/api/application-plans/' + encodeURIComponent(plan.dataset.submitPlan) + '/submit-approval', { method: 'POST', body: '{}' }); toast('Submit approval requested: ' + r.approval.approval_id); if (current) await openDrawer(current.workflow_id); } catch (err) { toast(classifyDecisionError(err).toast); } finally { plan.disabled = false; } } });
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
  [
    'disc-role', 'disc-location', 'disc-country', 'disc-posted',
    'disc-title-alternatives', 'disc-aliases', 'disc-curated-synonyms', 'disc-skills',
    'disc-seniority', 'disc-experience', 'disc-sector', 'disc-work-mode', 'disc-authorization',
    'disc-salary-min', 'disc-salary-max', 'disc-salary-currency', 'disc-salary-type',
    'disc-employment-types', 'disc-exclusions', 'disc-mode-hard-filter',
    'disc-country-hard-filter', 'disc-salary-hard-filter',
  ].forEach((id) => { const el = $('#' + id); if (el) el.addEventListener('input', scheduleDiscoveryXrayPreview); if (el) el.addEventListener('change', scheduleDiscoveryXrayPreview); });
  ['disc-role', 'disc-location'].forEach((id) => { const el = $('#' + id); if (el) el.addEventListener('input', renderDiscoveryXrayChips); });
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
bind(); loadCapabilities().catch(() => {}); setView((location.hash || '#home').slice(1));

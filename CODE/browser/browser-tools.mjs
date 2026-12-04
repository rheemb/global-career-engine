/**
 * browser-tools.mjs — bounded, MCP-style browser capability server (Phase 2).
 *
 * A persistent Node process speaking NDJSON over stdio. Each input line is one
 * tool call; each output line is one typed result. There is NO arbitrary
 * JavaScript execution tool and NO submit tool: final-submission controls are
 * detected and never clicked.
 *
 *   request:  {"id":1,"tool":"open","params":{"url":"http://127.0.0.1:PORT/a.html"}}
 *   response: {"id":1,"ok":true,"result":{...}}
 *   error:    {"id":1,"ok":false,"error":{"code":"stale_field","message":"..."}}
 *
 * Tools: ping | open | snapshot | list_fields | page_state | current_url |
 *   answer_field | click | continue | upload | validation_errors |
 *   wait_for_change | screenshot | session_info | close | shutdown
 *
 * Design notes:
 * - One browser session per process (Python spawns one bridge process per
 *   browser session). `open` replaces any previous session.
 * - Field descriptors are collected inside the page (DOM/ARIA facts only) and
 *   cached server-side; `answer_field` re-resolves the control and verifies its
 *   signature so a mutated page yields `stale_field` instead of a wrong action.
 * - Synchronization uses domcontentloaded + fingerprint polling, never
 *   networkidle. Every tool has a bounded timeout.
 * - Chromium is launched bundled-first, falling back to the system Chrome
 *   channel when the Playwright browser build is absent.
 */

import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import readline from 'node:readline';
import { chromium } from 'playwright';
import { classify_file_control } from './ats-helpers.mjs';
import { attachLever, enterLever, fillLever, guardLever, isLeverHost, observedLeverUrl, observeLever } from './lever-page.mjs';
import { attachIcims, enterIcims, fenceUnverifiedIcims, fillIcims, guardIcims, isIcimsHost, observedIcimsUrl, observeIcims } from './icims-page.mjs';
import { attachAshby, ashbyRoute, enterAshby, fillAshby, guardAshby, inspectAshby, isAshbyHost, observedAshbyUrl, observeAshby } from './ashby-page.mjs';
import { matchesWorkdayOwnerApplication, parseWorkdayTenantUrl, sameWorkdayApplicationsHome } from './workday-urls.mjs';

const NAV_TIMEOUT_MS = 30_000;
const DEFAULT_TOOL_TIMEOUT_MS = 15_000;
const WAIT_CHANGE_TIMEOUT_MS = 10_000;
const POLL_MS = 250;
const SETTLE_MS = 400;
const MAX_FIELDS = 200;
const MAX_SCREENSHOTS = 20;

const USER_AGENT =
  'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36';

import { isSubmitLabel, isContinueLabel } from './label-rules.mjs';

const BLOCKER_PATTERNS = [
  { kind: 'CAPTCHA_REQUIRED', hints: ['captcha', 'recaptcha', 'hcaptcha', 'i am not a robot', 'verify you are human', 'cf-challenge', 'press & hold'] },
  { kind: 'LOGIN_REQUIRED', hints: ['sign in', 'log in', 'login', 'create an account', 'forgot password', 'sign-in'] },
  { kind: 'VERIFICATION_REQUIRED', hints: ['two-factor', '2fa', 'verification code', 'enter the code', 'verify your email', 'verify your identity', 'one-time passcode', 'sms code'] },
  { kind: 'ACCESS_BLOCKED', hints: ['access denied', 'forbidden', 'blocked', 'not authorized', 'account suspended'] },
  { kind: 'SESSION_EXPIRED', hints: ['session expired', 'session timed out', 'please log in again'] },
];
const ERROR_TEXT_HINTS = ['required', 'invalid', 'must ', 'please ', 'error', 'missing'];

function out(payload) {
  process.stdout.write(`${JSON.stringify(payload)}\n`);
}

function err(id, code, message, extra = {}) {
  out({ id, ok: false, error: { code, message, ...extra } });
}

function sha8(text) {
  return crypto.createHash('sha256').update(String(text ?? ''), 'utf8').digest('hex').slice(0, 16);
}

/** Minimal CSS identifier escape for Node-side selector building. */
function cssEscape(value) {
  return String(value ?? '').replace(/[^a-zA-Z0-9_-]/g, (ch) => `\\${ch}`);
}

/** @type {{browser:any,context:any,page:any,session_id:string,url:string,opened_at:string,screenshots:number,fieldsCache:any[]}|null} */
let session = null;

async function launchBrowser() {
  const headless = (process.env.GCE_BROWSER_HEADLESS ?? 'true').toLowerCase() !== 'false';
  const maximize = headless ? {} : { args: ['--start-maximized'] };
  try {
    return await chromium.launch({ headless, ...maximize });
  } catch (error) {
    const message = error && error.message ? error.message : String(error);
    if (!/executable doesn'?t exist/i.test(message)) throw error;
    // Fall back to the system Chrome channel when the bundled build is absent.
    const channel = process.env.GCE_BROWSER_CHANNEL || 'chrome';
    return await chromium.launch({ headless, channel, ...maximize });
  }
}

const leverCookie = cookie => isLeverHost('https://' + String(cookie.domain || '').replace(/^\./, ''));
const leverOrigin = origin => isLeverHost(origin.origin);
const ashbyCookie = cookie => isAshbyHost('https://' + String(cookie.domain || '').replace(/^\./, ''));
const ashbyOrigin = origin => isAshbyHost(origin.origin);
const icimsCookie = cookie => isIcimsHost('https://' + String(cookie.domain || '').replace(/^\./, ''));
const icimsOrigin = origin => isIcimsHost(origin.origin);

async function ensureSession(params) {
  const sessionId = String(params.session_id || `bs_${Date.now().toString(36)}`);
  // S6 owned preflight-to-walk navigation retains the exact tab and cookie context.
  // Resume from human ownership bypasses open in the Python owner and re-observes.
  if (session && params.reuse_page === true) {
    if (String(params.session_id || '') !== session.session_id ||
        new URL(String(params.url || '')).host !== new URL(session.page.url()).host) {
      throw Object.assign(new Error('retained page ownership/host mismatch'), { code: 'stale_session' });
    }
    return session;
  }

  if (session) await closeSession();
  const browser = await launchBrowser();
  const contextOptions = { userAgent: USER_AGENT, locale: 'en-US' };
  // W23g (GE live :49, operator-observed): the default 1280x720 viewport
  // (restore-mode window) clipped the questionnaire popups and left fixed
  // header/footer bands over the option list — options rendered but the
  // click could not land. Use the REAL maximized window when headed, and a
  // tall fixed viewport when headless.
  const headlessSession = (process.env.GCE_BROWSER_HEADLESS ?? 'true').toLowerCase() !== 'false';
  if (headlessSession) contextOptions.viewport = { width: 1600, height: 1000 };
  else contextOptions.viewport = null;
  const lever = params.lever_preparation === true || isLeverHost(params.url);
  const ashby = params.ashby_preparation === true || isAshbyHost(params.url);
  const icims = params.icims_preparation === true || isIcimsHost(params.url);
  if (lever || ashby || icims) {
    contextOptions.serviceWorkers = 'block';
  } else if (params.storage_state && typeof params.storage_state === 'object') {
    const { cookies, origins } = params.storage_state;
    contextOptions.storageState = {
      cookies: (cookies || []).filter(cookie => !leverCookie(cookie) && !ashbyCookie(cookie) && !icimsCookie(cookie)),
      origins: (origins || []).filter(origin => !leverOrigin(origin) && !ashbyOrigin(origin) && !icimsOrigin(origin)),
    };
  }
  const context = await browser.newContext(contextOptions);
  // W6 (G14): record CLOSED shadow-root presence honestly (04 §4.1.4).
  // Open roots are walked by the collector; closed ones are invisible to it,
  // so intercept attachShadow and remember which hosts closed themselves.
  await context.addInitScript(`() => {
    window.__gceShadowClosed = window.__gceShadowClosed || [];
    const orig = Element.prototype.attachShadow;
    Element.prototype.attachShadow = function (init) {
      if (init && init.mode === 'closed') {
        const tag = (this.tagName || '').toLowerCase();
        if (!window.__gceShadowClosed.includes(tag)) window.__gceShadowClosed.push(tag);
      }
      return orig.call(this, init);
    };
  }`);
  const page = await context.newPage();
  const owned = {
    browser, context, page, session_id: sessionId,
    url: '', opened_at: new Date().toISOString(), screenshots: 0, fieldsCache: [],
    leverStorageBlocked: lever,
    ashbyStorageBlocked: ashby,
    icimsStorageBlocked: icims,
  };
  // A context can still hold cookies and storage after a frame navigates away
  // or is removed. Remember a Lever visit for the life of that context.
  const watchLever = tab => {
    if (observedLeverUrl(tab)) owned.leverStorageBlocked = true;
    tab.on('framenavigated', frame => {
      if (isLeverHost(frame.url())) owned.leverStorageBlocked = true;
    });
  };
  watchLever(page);
  context.on('page', watchLever);
  const watchAshby = tab => {
    if (observedAshbyUrl(tab)) owned.ashbyStorageBlocked = true;
    tab.on('framenavigated', frame => {
      if (isAshbyHost(frame.url())) owned.ashbyStorageBlocked = true;
    });
  };
  watchAshby(page);
  context.on('page', watchAshby);
  const watchIcims = tab => {
    if (observedIcimsUrl(tab)) owned.icimsStorageBlocked = true;
    tab.on('framenavigated', frame => {
      if (isIcimsHost(frame.url())) owned.icimsStorageBlocked = true;
    });
  };
  watchIcims(page);
  context.on('page', watchIcims);
  context.on('request', request => {
    if (isIcimsHost(request.url()) && request.isNavigationRequest()) owned.icimsStorageBlocked = true;
  });
  await fenceUnverifiedIcims(context, () => { owned.icimsStorageBlocked = true; });
  session = owned;
  return owned;
}

async function closeSession() {
  const s = session;
  if (!s) return;
  // Never report a successful close after either browser operation failed.
  // Retain the handle so a later attempt can reconcile the actual state.
  await s.context.close();
  await s.browser.close();
  if (session === s) session = null;
}

function requireSession(id) {
  if (!session) throw Object.assign(new Error('no open browser session'), { code: 'no_session' });
  return session;
}

/* ------------------------------------------------------------------ */
/* In-page collection (DOM/ARIA facts; no model reasoning here).       */
/* ------------------------------------------------------------------ */

const COLLECT_SCRIPT = `() => {
  const out = { frames: [], headings: [], buttons: [], links: [], dialogs: [], validation: [], blockers: [], loading: false };
  // References belong to DOM nodes, not their current position in a scan.
  // Conditional fields/popups must never recycle another control's field id.
  const identitySymbol = Symbol.for('gce.browser.controlIdentity');
  const identities = window[identitySymbol] || (window[identitySymbol] = {
    nodes: new WeakMap(), next: 0, documentId: crypto.randomUUID()
  });
  const seen = new Set();
  function accName(el) {
    const aria = el.getAttribute && el.getAttribute('aria-label');
    if (aria) return aria.trim();
    const labelledby = el.getAttribute && el.getAttribute('aria-labelledby');
    if (labelledby) {
      const parts = labelledby.split(/\\s+/).map((id) => {
        try { return document.getElementById(id)?.innerText ?? ''; } catch { return ''; }
      });
      const joined = parts.join(' ').replace(/\\s+/g, ' ').trim();
      if (joined) return joined;
    }
    const id = el.id;
    if (id) {
      try {
        const lab = document.querySelector('label[for="' + CSS.escape(id) + '"]');
        if (lab && lab.innerText.trim()) return lab.innerText.replace(/\\s+/g, ' ').trim();
      } catch {}
    }
    try {
      const wrap = el.closest && el.closest('label');
      if (wrap) {
        // Wrapped controls (Workday-style <label>text<select>) must not leak
        // the control's option text into the label: clone and strip controls.
        const clone = wrap.cloneNode(true);
        const inner = clone.querySelectorAll('input, select, textarea, button');
        for (const n of inner) n.remove();
        const text = (clone.innerText || clone.textContent || '').replace(/\\s+/g, ' ').trim();
        if (text) return text;
      }
    } catch {}
    return '';
  }
  // Custom ATS questions (Ashby/Lever/GE-style): the question text sits in a
  // heading above the control instead of a <label>. Take the nearest
  // PRECEDING heading/legend so an unlabeled control never loses its context
  // (empty label => the engine cannot tell what is being asked).
  function questionFallback(el, control) {
    const allowed = control === 'textbox' || control === 'textarea' || control === 'select'
      || control === 'radio' || control === 'checkbox';
    if (!allowed) return ''; // popups/buttons are not questions
    try {
      const ident = ((el.id || '') + ' ' + (el.name || '') + ' ' + (typeof el.className === 'string' ? el.className : '')).toLowerCase();
      if (ident.includes('captcha')) return ''; // hidden token fields are not questions
      let n = el.parentElement;
      const own = accName(el); // never mistake the control's own text for its question
      const optionish = control === 'radio' || control === 'checkbox';
      // Pass 1: question-shaped text (legend/heading/question class).
      // Pass 2: plain labels/dd — for option controls a label that wraps a
      // single radio/checkbox is an OPTION label, never the question.
      const passes = ['legend, h1, h2, h3, h4, [class*="question" i], [class*="label" i]', 'label, dd'];
      for (const sel of passes) {
        n = el.parentElement;
        for (let k = 0; k < 5 && n; k++) {
          let cands = [];
          try { cands = [...n.querySelectorAll(sel)]; } catch {}
          let best = '';
          for (const h of cands) {
            if (el.compareDocumentPosition(h) & 4) break; // candidate comes after the control
            const t = (h.innerText || h.textContent || '').replace(/\\s+/g, ' ').trim();
            if (!t || t.length > 200 || t === own) continue;
            if (optionish && sel.indexOf('label') !== -1) {
              try {
                const ins = h.querySelectorAll('input[type="radio"], input[type="checkbox"]');
                if (ins.length === 1) continue;
                const associated = h.htmlFor && document.getElementById(h.htmlFor);
                if (associated && /^(radio|checkbox)$/i.test(associated.type || '')) continue;
              } catch {}
            }
            best = t;
          }
          if (best) return best;
          n = n.parentElement;
        }
      }
    } catch {}
    return '';
  }
  function describe(el, frameId, index) {
    if (!identities.nodes.has(el)) identities.nodes.set(el, ++identities.next);
    const tag = (el.tagName || '').toLowerCase();
    const type = (el.getAttribute && el.getAttribute('type') || '').toLowerCase();
    const role = (el.getAttribute && el.getAttribute('role') || '').toLowerCase();
    const haspopup = ((el.getAttribute && el.getAttribute('aria-haspopup')) || '').toLowerCase();
    let control = 'unknown';
    if (tag === 'textarea') control = 'textarea';
    else if (tag === 'select') control = el.multiple ? 'multiselect' : 'select';
    // W23g (GE): a button that opens a listbox is a dropdown, not a plain
    // button — GE's questionnaire "Select One" controls are
    // <button aria-haspopup="listbox">. Collected as 'button' they were
    // invisible to the fill loop: never filled, never asked as questions,
    // so Save just failed with "page did not change". Chrome toggles that
    // carry the same popup attr but no accessible name, no name attr and no
    // form/fieldset context (GE header "English"/"Settings") must STAY
    // buttons — as comboboxes the fill loop stopped to ask questions about
    // the site chrome (live: two bogus needs-input rows on the job page).
    else if (haspopup === 'listbox' && Boolean(
      (el.getAttribute && (el.getAttribute('aria-label') || el.getAttribute('aria-labelledby') || el.getAttribute('name')))
      || (el.closest && el.closest('form, fieldset'))
      // W23g (GE live :48): a nameless popup-listbox button in MAIN CONTENT
      // is a form dropdown (Workday renders fieldset+legend beside it, but a
      // collect pass can race the render and miss the fieldset) — leaving it
      // 'button' made the fill loop skip a required question entirely.
      // Header/nav chrome (GE "English"/"Settings") stays a button.
      || !(el.closest && el.closest('header, nav, [role="banner"]'))
    )) control = 'combobox';
    else if (tag === 'button' || (tag === 'input' && ['submit', 'button'].includes(type)) || role === 'button') control = 'button';
    else if (tag === 'input' && type === 'checkbox') control = 'checkbox';
    else if (tag === 'input' && type === 'radio') control = 'radio';
    else if (tag === 'input' && type === 'file') control = 'file_upload';
    else if (tag === 'input') control = 'textbox';
    else if (role === 'checkbox') control = 'checkbox';
    else if (role === 'radio') control = 'radio';
    else if (role === 'combobox') control = 'combobox';
    else if (role === 'listbox') control = 'listbox';
    else if (role === 'switch') control = 'toggle';
    else if (tag === 'a') control = 'button';
    const rect = (() => { try { const r = el.getBoundingClientRect(); return { x: r.x, y: r.y, w: r.width, h: r.height }; } catch { return null; } })();
    const visible = (() => {
      try {
        const style = window.getComputedStyle(el);
        if (!rect || rect.w === 0 || rect.h === 0) {
          // Hidden native toggle with a styled widget (Ashby custom
          // checkboxes: input display:none, widget is the label) — usable
          // iff its label wrapper is on screen.
          if (tag === 'input' && (type === 'checkbox' || type === 'radio')) {
            const w = el.closest('label') || el.parentElement;
            if (w) {
              const r2 = w.getBoundingClientRect();
              const s2 = window.getComputedStyle(w);
              if (r2 && r2.width > 0 && r2.height > 0 && s2.visibility !== 'hidden' && s2.display !== 'none') return true;
            }
            return false;
          }
          // Hidden file input behind a styled picker widget (Workday renders
          // input[type=file] at 0x0 with a visible "Select files" button in
          // the same wrapper). Without this the resume upload slot is
          // collected as invisible and never filled — Save then fails with
          // "Error-Upload a file (5MB max)" (live-verified 2026-10-03).
          if (tag === 'input' && type === 'file') {
            let n = el.parentElement;
            for (let k = 0; k < 2 && n; k++) {
              const r2 = n.getBoundingClientRect();
              const s2 = window.getComputedStyle(n);
              if (r2 && r2.width > 0 && r2.height > 0 && s2.visibility !== 'hidden' && s2.display !== 'none') return true;
              n = n.parentElement;
            }
            return false;
          }
          return false;
        }
        return style.visibility !== 'hidden' && style.display !== 'none';
      } catch { return true; }
    })();
    // Legion fallback is restricted to a Workday tenant and controls inside
    // the active form/dialog, never header chrome or arbitrary ATS fields.
    const workday = /(^|\\.)myworkdayjobs\\.com$/i.test(location.hostname)
      || (location.hostname === '127.0.0.1' && document.title.startsWith('Workday'));
    const aid = el.getAttribute && el.getAttribute('data-automation-id');
    const wdNames = { email: 'Email address', password: 'Password', verifyPassword: 'Confirm password',
      beecatcher: 'Verification challenge', pageFooterNextButton: 'Save and Continue',
      signInSubmitButton: 'Sign In', createAccountSubmitButton: 'Create Account' };
    const wdFallback = workday && el.closest && el.closest('form, [role="dialog"]')
      && !el.closest('header, nav, [role="banner"]') ? wdNames[aid] : null;
    const dialogs = workday ? [...document.querySelectorAll('[role="dialog"], [role="alertdialog"]')].filter((d) => {
      const r = d.getBoundingClientRect();
      return r.width > 0 && r.height > 0 && window.getComputedStyle(d).visibility !== 'hidden';
    }) : [];
    const d = {
      tag, input_type: type || null, role: role || null, control,
      form_scoped: Boolean(workday && el.closest && el.closest('form, [role="dialog"]') && !el.closest('header, nav, [role="banner"]')),
      active_dialog: Boolean(dialogs.length === 1 && el.closest && el.closest('[role="dialog"], [role="alertdialog"]') === dialogs[0]),
      label: accName(el) || wdFallback || questionFallback(el, control),
      placeholder: el.getAttribute ? (el.getAttribute('placeholder') || null) : null,
      min: el.getAttribute ? el.getAttribute('min') : null,
      max: el.getAttribute ? el.getAttribute('max') : null,
      step: el.getAttribute ? el.getAttribute('step') : null,
      name: el.getAttribute ? (el.getAttribute('name') || null) : null,
      id_attr: el.id || null,
      required: Boolean(el.required || (el.getAttribute && el.getAttribute('aria-required') === 'true') || /(?:\\*|\\brequired)\\s*$/i.test((accName(el) || '').trim())),
      disabled: Boolean(el.disabled || (el.getAttribute && el.getAttribute('aria-disabled') === 'true')),
      readonly: Boolean(el.readOnly || (el.getAttribute && el.getAttribute('aria-readonly') === 'true')),
      visible,
      value: (tag === 'input' && ['checkbox', 'radio'].includes(type)) ? null : (el.value ?? null),
      checked: (tag === 'input' && ['checkbox', 'radio'].includes(type)) ? Boolean(el.checked) : (el.getAttribute ? el.getAttribute('aria-checked') === 'true' : false),
      multiple: Boolean(el.multiple),
      accept: el.getAttribute ? (el.getAttribute('accept') || null) : null,
      invalid: Boolean(el.getAttribute && el.getAttribute('aria-invalid') === 'true'),
      options: null,
    };
    const historyOwner=workday&&String(el.id||'').match(/^(workExperience|education)-(\\d+)--(.+)$/);
    if(historyOwner){
      d.history_section=historyOwner[1]==='workExperience'?'employment':'education';
      d.history_key=historyOwner[1]+'-'+historyOwner[2];
      const names={companyName:'employer',jobTitle:'title',location:'location',roleDescription:'summary',
        currentlyWorkHere:'current',school:'institution',schoolName:'institution',degree:'degree',fieldOfStudy:'field',gradeAverage:'gpa'};
      d.history_field=names[historyOwner[3]]||(historyOwner[3].startsWith('startDate-')?'start_date':historyOwner[3].startsWith('endDate-')?'end_date':null);
    }
    if (control === 'combobox' && tag === 'button') {
      // Workday keeps the committed choice in button text while .value stays
      // empty. The page's selected label, not a saved answer or popup guess,
      // is sufficient evidence that this control is already filled.
      const selected = (el.innerText || '').replace(/\\s+/g, ' ').trim();
      if (selected && !/^(select one|choose|select|please select)( required)?$/i.test(selected)) {
        d.value = selected;
      }
    }
    if (workday && tag === 'input' && control === 'textbox' && (!String(d.value || '').trim() || el.id === 'source--source')) {
      const owner=el.closest('[data-automation-id="multiSelectContainer"]');
      let selected=owner?[...owner.querySelectorAll('[data-automation-id="selectedItemList"] [data-automation-id="selectedItem"]')]:[];
      if(!selected.length && owner)selected=[...owner.querySelectorAll('[data-automation-id="selectedItemList"] [data-automation-id="selectedItemLabel"]')];
      const labels=selected.map(node=>(node.getAttribute('data-automation-label')||node.innerText||'').replace(/\\s+/g,' ').trim()).filter(Boolean);
      if(labels.length===1) d.value=labels[0];
      if(el.id==='source--source' && owner){
        const lists=[...owner.querySelectorAll('[data-automation-id="selectedItemList"]')];
        const norm=text=>String(text||'').replace(/\\s+/g,' ').trim().toLowerCase();
        d.prompt_committed=labels.length===1&&lists.length===1&&norm(lists[0].innerText)===norm(labels[0]);
      }
    }
    if (tag === 'select') {
      d.options = [...el.options].map((o) => ({ value: o.value, label: (o.label || o.text || '').trim(), selected: o.selected, disabled: o.disabled }));
    }
    if (role === 'combobox' || tag === 'select') {
      d.expanded = el.getAttribute ? el.getAttribute('aria-expanded') === 'true' : false;
    }
    // Stable-ish locator: id > name > role+name > nth-of-type path within frame.
    let locator = null;
    if (el.id) locator = { by: 'id', value: el.id };
    else if (d.name) {
      // W23g (GE live :48): questionnaire combo buttons SHARE one name attr
      // (all 7 AQ combos carry the same name="c144...") and the old code
      // never made name-locators for buttons at all. Store the index among
      // the same-name matches (dup_index) so resolveControl resolves THIS
      // element; dup_index 0 behaves exactly like the old unique lookup.
      let dup = 0;
      try {
        const sel = '[name="' + String(d.name).replace(/"/g, '') + '"]';
        const sameName = [...document.querySelectorAll(sel)];
        dup = Math.max(0, sameName.indexOf(el));
      } catch { dup = 0; }
      locator = { by: 'name', value: d.name, dup_index: dup };
    }
    else {
      const parent = el.parentElement;
      if (parent) {
        const ptag = parent.tagName.toLowerCase();
        // W23g (GE live :48): resolveControl runs this query FRAME-GLOBAL,
        // so the index must be the position among ALL matches of the same
        // query — a per-parent index made every same-shaped control in its
        // own container resolve to the FIRST global match (7 same-shaped
        // comb buttons in per-question fieldsets: every answer_field hit
        // whatever button the query found first, some questions were never
        // touched, and Save failed on exactly those).
        let gi = 0;
        try {
          const all = [...document.querySelectorAll(ptag + ' > ' + tag)];
          gi = Math.max(0, all.indexOf(el));
        } catch { gi = 0; }
        locator = { by: 'nth', tag, index: gi, parent_tag: ptag };
      }
    }
    d.locator = locator;
    d.node_key = identities.documentId + ':' + identities.nodes.get(el);
    // sig keeps the accName-only label (mirrored by the verify snippet in
    // resolveControl); the fallback question text enriches d.label only.
    d.sig = [tag, type, role, accName(el), d.name].join('|');
    let groupLabel = null;
    let checkboxOwner = null;
    if (workday && control === 'checkbox') {
      checkboxOwner = el.closest('[data-automation-id^="formField-"]');
      if (checkboxOwner) {
        const labels = [...checkboxOwner.querySelectorAll('label, legend')].filter(label => {
          if (label.closest('[data-automation-id^="formField-"]') !== checkboxOwner) return false;
          if (el.compareDocumentPosition(label) & 4) return false;
          const associated = label.htmlFor && document.getElementById(label.htmlFor);
          return !label.querySelector('input[type="checkbox"],input[type="radio"]')
            && !(associated && /^(checkbox|radio)$/i.test(associated.type || ''));
        }).map(label => (label.innerText || '').replace(/\\s+/g, ' ').trim()).filter(Boolean);
        if (new Set(labels).size === 1) groupLabel = labels[0];
      }
    }
    try {
      const fs = el.closest ? el.closest('fieldset') : null;
      const legend = fs ? fs.querySelector('legend') : null;
      if (!groupLabel && legend && legend.innerText.trim()) groupLabel = legend.innerText.replace(/\\s+/g, ' ').trim();
    } catch {}
    if (!groupLabel && (control === 'radio' || control === 'checkbox')) {
      groupLabel = questionFallback(el, control) || null;
    }
    // W23g (GE): a required marker on the question legend ("…for which you
    // are applying?*") is the questionnaire's own required signal — these
    // controls carry no aria-required.
    if (!d.required && groupLabel && /\\*\\s*$/.test(groupLabel)) d.required = true;
    if (workday) {
      const identity = (aid || '') + ' ' + (el.id || '');
      const part = identity.match(/dateSection(Month|Day|Year)-input/);
      if (part) {
        d.date_component = part[1].toLowerCase();
        d.date_group = (el.id || aid || '').replace(/dateSection(Month|Day|Year)-input.*$/, '');
        const owner = el.closest('[data-automation-id^="formField-"]') || el.closest('fieldset');
        if (owner) {
          const labels = [...owner.querySelectorAll('label,legend')].map(e => (e.innerText || '').trim())
            .filter(t => t && !['month','day','year'].includes(t.toLowerCase()));
          if (!groupLabel && new Set(labels).size === 1) groupLabel = labels[0];
          const parts = [...owner.querySelectorAll('input')].filter(e =>
            (e.id || e.getAttribute('data-automation-id') || '').replace(/dateSection(Month|Day|Year)-input.*$/, '') === d.date_group)
            .map(e => ((e.id || e.getAttribute('data-automation-id') || '').match(/dateSection(Month|Day|Year)-input/) || [])[1]).filter(Boolean);
          if (parts.length === 3 && new Set(parts).size === 3) d.date_order = parts.map(t => t[0]).join('');
        }
      }
    }
    d.group_label = groupLabel;
    if (checkboxOwner && groupLabel) {
      const peers = [...checkboxOwner.querySelectorAll('input[type="checkbox"]')]
        .filter(peer => peer.closest('[data-automation-id^="formField-"]') === checkboxOwner);
      const labels = peers.map(peer => accName(peer));
      if (peers.length > 1 && labels.every(Boolean) && new Set(labels).size === labels.length) {
        d.multiple = true;
        d.options = peers.map((peer, index) => ({label: labels[index], value: labels[index],
          selected: peer.checked === true, disabled: Boolean(peer.disabled)}));
      }
    }
    if (control === 'radio') {
      const owner = el.closest('fieldset, [role="radiogroup"], [data-automation-id^="formField-"]');
      let peers = owner ? [...owner.querySelectorAll('input[type="radio"], [role="radio"]')] : [];
      if (!peers.length && d.name) peers = [...document.querySelectorAll('input[type="radio"]')]
        .filter(peer => peer.name === d.name && peer.form === el.form);
      d.options = peers.filter(peer => {
        // A styled radio's visible label is its widget even when the native
        // input has display:none. Keep hidden steps/labels excluded.
        const visible = e => {
          const r = e.getBoundingClientRect();
          return r.width > 0 && r.height > 0 && getComputedStyle(e).visibility !== 'hidden';
        };
        return visible(peer) || [...(peer.labels || [])].some(visible);
      }).map(peer => ({label: accName(peer), value: peer.getAttribute('value') || accName(peer),
        selected: peer.checked === true || peer.getAttribute('aria-checked') === 'true',
        disabled: peer.disabled || peer.getAttribute('aria-disabled') === 'true'}));
    }
    return d;
  }
  function collectDoc(doc, frameId, frameUrl) {
    // W6 (G14): walk open shadow roots recursively — Workday-style portals
    // host their forms inside nested custom-element shadow roots that
    // querySelectorAll alone never sees. Closed roots are recorded as
    // presence (honest), not silently skipped.
    const fields = [];
    // F1 (Phase 8C review): nearest content-section heading in DOM order, so a
    // bare identity control inside a signature/attestation section carries its
    // section meaning to the policy guard. Site chrome (nav/header/banner/
    // aside) never owns a section.
    let currentSection = '';
    const SEL = 'input, textarea, select, button, [role="button"], [role="checkbox"], [role="radio"], [role="combobox"], [role="listbox"], [role="switch"], a[href]';
    function matchesSel(el) {
      try { return el.matches(SEL); } catch { return false; }
    }
    function walk(root, hosts) {
      // Query ALL elements: interactive ones get described, and custom
      // elements (the shadow hosts) get recursed into via el.shadowRoot.
      let els = [];
      try { els = [...root.querySelectorAll('*')]; } catch { return; }
      for (const el of els) {
        const tag = (el.tagName || '').toLowerCase();
        if (tag === 'h1' || tag === 'h2' || tag === 'h3') {
          try {
            const inChrome = el.closest ? el.closest('nav, header, [role="banner"], [role="navigation"], [role="complementary"], aside') : null;
            if (!inChrome) {
              const t = String(el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
              if (t) currentSection = t;
            }
          } catch {}
        }
        if (matchesSel(el)) {
          const type = (el.getAttribute && el.getAttribute('type') || '').toLowerCase();
          // Popup listboxes are option containers, NOT separate questions.
          // GE leaves a popup mounted after probing it; collecting a nameless
          // container as a required field created a phantom Needs Input (f151).
          const list = el.closest('[role="listbox"]');
          const listName = list ? accName(list).trim().toLowerCase() : '';
          const popupChrome = !!list && (!listName || listName === 'items selected' || listName === 'options expanded');
          // Listbox descendants are transient option widgets, not distinct
          // radio questions. A genuinely labelled standalone listbox remains.
          if (!popupChrome && !(tag === 'input' && ['hidden'].includes(type)) && !(tag === 'a' && !String(el.innerText || el.textContent || '').trim())) {
            // Dedupe by NODE identity, never by id/name: same-name siblings
            // describe distinct questions (live phone_same_name rerender:
            // Phone Number* and Phone Extension share name="phone", and the
            // name-keyed dedupe let whichever input was walked first claim
            // the whole group — after a rerender inserted an Extension ahead,
            // Phone Number* vanished from the page description entirely).
            // The WeakMap node id is the stable identity W23g introduced for
            // exactly this class of bug; id/name are only a fallback.
            if (!identities.nodes.has(el)) identities.nodes.set(el, ++identities.next);
            const key = frameId + '|node:' + identities.nodes.get(el);
            if (!seen.has(key)) {
              seen.add(key);
              const d = describe(el, frameId, fields.length);
              d.frame = frameId; d.frame_url = frameUrl;
              if (currentSection) d.section = currentSection;
              if (hosts.length) { d.shadow_hosts = [...hosts]; d.shadow_root = 'open'; }
              fields.push(d);
            }
          }
        }
        if (el.shadowRoot) {
          walk(el.shadowRoot, [...hosts, tag]);
        } else if (tag.includes('-') && window.__gceShadowClosed && window.__gceShadowClosed.includes(tag)) {
          fields.push({ control: 'notice', label: '[shadow root closed: ' + tag + ']', visible: true, shadow_root: 'closed', frame: frameId, frame_url: frameUrl });
        }
      }
    }
    walk(doc, []);
    return fields;
  }
  function deepQueryAll(selector) {
    // W6 (G14): collect across open shadow roots. Walk EVERY element (the
    // shadow hosts are custom elements that never match the selector, so the
    // recursion must not be limited to matches).
    const results = [];
    const walkDeep = (root) => {
      let els = [];
      try { els = [...root.querySelectorAll('*')]; } catch { return; }
      for (const el of els) {
        let hit = false;
        try { hit = el.matches(selector); } catch { hit = false; }
        if (hit) results.push(el);
        if (el.shadowRoot) walkDeep(el.shadowRoot);
      }
    };
    walkDeep(document);
    return results;
  }
  try {
    const visibleHeadings = deepQueryAll('h1, h2, h3').filter((h) => {
      try { return h.offsetParent !== null; } catch { return true; }
    });
    out.headings = visibleHeadings.map((h) => String(h.innerText || h.textContent || '').replace(/\\s+/g, ' ').trim()).filter(Boolean).slice(0, 10);
    const contentHeadings = visibleHeadings.filter((h) => !h.closest('nav, aside, header, footer, [role="navigation"], [role="banner"], [role="complementary"]'));
    const dialog = [...document.querySelectorAll('[role="dialog"], [role="alertdialog"]')].find((d) => d.offsetParent !== null);
    const content = dialog || document.querySelector('main, [role="main"]');
    out.active_headings = contentHeadings.filter((h) => !content || content.contains(h))
      .map((h) => String(h.innerText || h.textContent || '').replace(/\\s+/g, ' ').trim()).filter(Boolean).slice(0, 10);
    // Workday's site chrome can exceed both 30-item budgets. Prioritize
    // controls inside the CURRENT visible modal, or Apply Manually disappears
    // from both buttons and links even though its anchor is on screen.
    const workdayModal = /(^|\\.)myworkdayjobs\\.com$/i.test(location.hostname)
      || (location.hostname === '127.0.0.1' && document.title.startsWith('Workday'));
    const activeDialogs = workdayModal ? deepQueryAll('[role="dialog"], [role="alertdialog"]').filter((d) => {
      const r = d.getBoundingClientRect();
      return r.width > 0 && r.height > 0 && window.getComputedStyle(d).visibility !== 'hidden';
    }) : [];
    const activeDialog = activeDialogs.length === 1 ? activeDialogs[0] : null;
    const modalFirst = (els) => activeDialog
      ? [...els.filter((el) => el.closest('[role="dialog"], [role="alertdialog"]') === activeDialog),
         ...els.filter((el) => el.closest('[role="dialog"], [role="alertdialog"]') !== activeDialog)]
      : els;
    out.buttons = modalFirst(deepQueryAll('button, input[type="submit"], input[type="button"], [role="button"]').filter(b => {
      const r=b.getBoundingClientRect(), style=getComputedStyle(b);
      return r.width>0 && r.height>0 && style.visibility!=='hidden' && style.display!=='none';
    })).map((b) => {
      const text = (b.innerText || b.value || b.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim();
      if (text) return text;
      const workday = /(^|\\.)myworkdayjobs\\.com$/i.test(location.hostname)
        || (location.hostname === '127.0.0.1' && document.title.startsWith('Workday'));
      if (!workday || !b.closest('form, [role="dialog"]') || b.closest('header, nav, [role="banner"]')) return '';
      return ({ pageFooterNextButton: 'Save and Continue', signInSubmitButton: 'Sign In', createAccountSubmitButton: 'Create Account' })[b.getAttribute('data-automation-id')] || '';
    }).filter(Boolean).slice(0, 30);
    // G4 session 2 (TRI/Lever live, 2026-10-11): the Lever apply entry is an
    // anchor element ("Apply for this job"), invisible to the button-only scan.
    // Include short link-only anchors so the adapter's entry labels resolve.
    // A Workday choice anchor with role=button was already collected as a
    // button. Counting it again as a link makes the exact-one manual-choice
    // safety check reject the real option as ambiguous.
    out.links = modalFirst(deepQueryAll('a[href]').filter((a) => {
      const r=a.getBoundingClientRect(), style=getComputedStyle(a);
      return r.width>0 && r.height>0 && style.visibility!=='hidden' && style.display!=='none'
        && (!workdayModal || a.getAttribute('role') !== 'button');
    }))
      .map((a) => (a.innerText || a.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim()).filter((t) => t && t.length <= 80).slice(0, 30);
    out.dialogs = [...document.querySelectorAll('[role="dialog"], [role="alertdialog"]')].filter((d) => {
      try { return d.offsetParent !== null; } catch { return true; }
    }).map((d) => String(d.innerText || d.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 300)).filter(Boolean).slice(0, 5);
    out.validation = [...document.querySelectorAll('[role="alert"], .error, [class*="error"], [class*="invalid"]')].filter((e) => {
      try { return e.offsetParent !== null; } catch { return true; }
    }).filter((e) => {
      // Workday announces completed uploads with role=alert too. Exclude
      // only an owned success marker (or its text-identical announcement),
      // never an error mixed into that container or an unrelated alert.
      const text = node => String(node.innerText || node.textContent || '').replace(/\\s+/g, ' ').trim();
      const errorSelector = '.error, [class*="error"], [class*="invalid"], [aria-invalid="true"]';
      if (e.matches(errorSelector) || e.querySelector(errorSelector)) return true;
      if (e.matches('[data-automation-id="ariaLiveMessage"]') && e.closest('[data-automation-id="ariaLive"]')) {
        const rows = [...document.querySelectorAll('[data-automation-id="attachments-FileUpload"] [data-automation-id="file-upload-item"]')];
        if (rows.some(row => {
          const name = row.querySelector('[data-automation-id="file-upload-item-name"]');
          const success = row.querySelector('[data-automation-id="file-upload-successful"]');
          return name && text(name) && success && success.getClientRects().length
            && getComputedStyle(success).visibility !== 'hidden' && !row.querySelector(errorSelector)
            && text(e) === text(name) + ' successfully uploaded';
        })) return false;
      }
      const successes = [...e.querySelectorAll('[data-automation-id="file-upload-successful"]')];
      if (e.matches('[data-automation-id="file-upload-successful"]')) successes.push(e);
      return !successes.some(node => node.closest('[data-automation-id="attachments-FileUpload"]')
        && text(node) && text(node) === text(e));
    }).map((e) => String(e.innerText || e.textContent || '').replace(/\\s+/g, ' ').trim()).filter(Boolean).slice(0, 20);
    out.loading = [...document.querySelectorAll('[role="progressbar"], [aria-busy="true"], .spinner, .loading')].some((e) => { try { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; } catch { return false; } });
    out.frames = [{ id: 'main', url: location.href, fields: collectDoc(document, 'main', location.href) }];
  } catch (e) {
    out.error = String(e && e.message || e);
  }
  return out;
}`;

async function collectAllFrames(page) {
  if (observedLeverUrl(page) || observedIcimsUrl(page)) return { frames: [] };
  const main = await page.evaluate(`(${COLLECT_SCRIPT})()`);
  const frames = [...(main.frames || [])];
  for (const frame of page.frames()) {
    if (frame === page.mainFrame() || isLeverHost(frame.url()) || isIcimsHost(frame.url())) continue;
    let info = null;
    try {
      info = await frame.evaluate(`(${COLLECT_SCRIPT})()`);
    } catch {
      frames.push({ id: `frame:${frames.length}`, url: frame.url(), inaccessible: true, fields: [] });
      continue;
    }
    const first = (info.frames || [])[0];
    if (first) {
      const fid = `frame:${sha8(frame.url() + ':' + frames.length)}`;
      for (const f of first.fields || []) { f.frame = fid; }
      frames.push({ id: fid, url: frame.url(), fields: first.fields || [] });
    }
  }
  // Merge cross-frame shared signals.
  const merged = {
    headings: main.headings || [], active_headings: main.active_headings || [], buttons: main.buttons || [], links: main.links || [], dialogs: main.dialogs || [],
    validation: main.validation || [], blockers_text: '', loading: main.loading || false, frames,
  };
  try {
    merged.blockers_text = (await page.evaluate(() => (document.body?.innerText ?? '').slice(0, 8000))).toLowerCase();
  } catch { merged.blockers_text = ''; }
  return merged;
}

function fingerprintOf(collected, url) {
  const fieldBits = [];
  for (const fr of collected.frames || []) {
    for (const f of fr.fields || []) {
      if (!f.visible) continue;
      fieldBits.push([f.label, f.control, f.name, f.tag, (f.options || []).map((o) => o.label).join('~')].join('|'));
    }
  }
  const payload = {
    url: String(url || ''),
    headings: collected.headings || [],
    fields: fieldBits,
    buttons: collected.buttons || [],
    dialogs: collected.dialogs || [],
    validation: collected.validation || [],
  };
  return sha8(JSON.stringify(payload));
}

function detectBlockers(text) {
  const found = [];
  for (const entry of BLOCKER_PATTERNS) {
    const hit = entry.hints.find((h) => text.includes(h));
    if (hit) found.push({ kind: entry.kind, hint: hit });
  }
  return found;
}

// G4 session 2 (TRI live, 2026-10-11): cookie/privacy banners overlay the
// posting and intercept the first click ("APPLY FOR THIS JOB" clicked the
// banner, the page did not advance). Dismiss the banner FIRST: bounded,
// consent-class labels only, never submit-class controls.
// G4 session 3 (Palantir/Lever live, 2026-10-12): the old handle query swept
// up navigation ANCHORS (a banner link labelled with a consent-ish phrase or
// a bare "ok" footer link) — force-clicking it navigated to the cookies/about
// page and the session dead-ended. Banner ACCEPT/REJECT controls are buttons;
// dismissal now targets buttons and role=button elements that are NOT real
// navigation anchors (no href), so a link can never hijack the walk.
const DISMISS_LABELS = ['dismiss', 'accept', 'accept all', 'accept all cookies', 'i accept', 'got it', 'ok', 'agree', 'allow all', "allow all cookies", 'reject', 'reject all', 'deny', 'no thanks', 'continue without agreeing', 'consent', 'i understand'];

async function toolDismissOverlays() {
  const s = requireSession();
  const frames = s.page.frames().filter(frame => !isLeverHost(frame.url()) && !isIcimsHost(frame.url()));
  const clicked = [];
  for (const frame of frames) {
    let handles = [];
    try { handles = await frame.$$('button, [role="button"]'); } catch { continue; }
    for (const h of handles.slice(0, 120)) {
      let text = '';
      try { text = ((await h.innerText().catch(() => '')) || (await h.getAttribute('aria-label').catch(() => '')) || '').replace(/\s+/g, ' ').trim(); } catch { continue; }
      if (!text) continue;
      // Real links are never consent controls — clicking one navigates away.
      try { if (await h.evaluate((el) => el.closest('a[href]') !== null)) continue; } catch { continue; }
      const t = text.toLowerCase();
      const matched = DISMISS_LABELS.some((d) => t === d || t === d + ' cookies' || t === d + ' selection');
      // One fingerprinted exception: a visibly-highlighted banner button whose
      // text merely CONTAINS a consent phrase (e.g. "accept & continue"),
      // still never a link (checked above).
      if (!matched) continue; // exact consent phrases only; never 'includes' matching near submit-class words
      if (isSubmitLabel(text)) continue;
      const cookieOwned = await h.evaluate(el => {
        if (/\bcookies?\b/i.test(el.innerText || '') && !el.closest('form')) return true;
        for (let node=el.parentElement, depth=0; node && depth<8; node=node.parentElement,depth++) {
          if (['BODY','HTML','MAIN','FORM'].includes(node.tagName) || node.getAttribute('role')==='main') continue;
          const metadata=[node.id,node.className,node.getAttribute('aria-label'),node.getAttribute('data-automation-id')].join(' ');
          if (/cookie|onetrust|cookiebot|osano-cm/i.test(metadata)) return true;
          if (['dialog','region','banner'].includes(node.getAttribute('role')) && !node.closest('form')) {
            const heading=node.querySelector('h1,h2,h3,[role="heading"]');
            if (heading && /^cookies?\b/i.test((heading.textContent || '').trim())) return true;
          }
        }
        return false;
      }).catch(() => false);
      if (!cookieOwned) continue; // application legal decisions are never cookie dismissal
      let visible = false;
      try { visible = await h.isVisible(); } catch { continue; }
      if (!visible) continue;
      try {
        await rejectNativeSubmitFieldTrigger(h);
        await h.click({ timeout: 1500 });
        clicked.push(text);
      } catch { continue; }
      if (clicked.length >= 3) { /* bounded */ break; }
    }
    if (clicked.length >= 3) break;
  }
  if (clicked.length) {
    await s.page.waitForTimeout(SETTLE_MS);
    const current = s.page.url();
    // Navigation safety net: a dismissal must never change the page. If the
    // clicked control navigated anyway (banner DOM surprises), go back once.
    if (clicked.length && !current.startsWith(s.url)) {
      try { await s.page.goBack({ waitUntil: 'domcontentloaded', timeout: 5000 }); await s.page.waitForTimeout(SETTLE_MS); } catch { /* keep the honest state */ }
    }
    const { fp } = await refreshCache(s);
    return { dismissed: clicked, fingerprint: fp };
  }
  return { dismissed: [], fingerprint: s.lastFingerprint || '' };
}


function toBrowserField(raw, fieldId) {
  const options = (raw.options || []).map((o) => ({ value: o.value, label: o.label, selected: Boolean(o.selected), disabled: Boolean(o.disabled) }));
  return {
    field_id: fieldId,
    label: raw.label || '', control: raw.control || 'unknown',
    input_type: raw.input_type, role: raw.role,
    required: Boolean(raw.required), disabled: Boolean(raw.disabled),
    readonly: Boolean(raw.readonly), visible: Boolean(raw.visible),
    value: raw.value, checked: Boolean(raw.checked),
    options, placeholder: raw.placeholder, name: raw.name,
    min: raw.min, max: raw.max, step: raw.step,
    group: raw.tag === 'input' && ['radio', 'checkbox'].includes(raw.input_type) ? (raw.name || raw.label) : null,
    group_label: raw.group_label || null,
    date_component: raw.date_component || null, date_group: raw.date_group || null, date_order: raw.date_order || null,
    section: raw.section || null,
    history_section: raw.history_section || null, history_key: raw.history_key || null,
    history_field: raw.history_field || null,
    prompt_committed: typeof raw.prompt_committed === 'boolean' ? raw.prompt_committed : null,
    form_scoped: Boolean(raw.form_scoped), active_dialog: Boolean(raw.active_dialog),
    frame: raw.frame || 'main', multiple: Boolean(raw.multiple), accept: raw.accept,
    invalid: Boolean(raw.invalid),
  };
}

async function refreshCache(s) {
  const collected = await collectAllFrames(s.page);
  const fp = fingerprintOf(collected, s.page.url());
  const fields = [];
  s.fieldIds ||= new Map();
  s.nextFieldId ||= 0;
  let n = 0;
  for (const fr of collected.frames || []) {
    for (const raw of fr.fields || []) {
      n += 1;
      if (n > MAX_FIELDS) break;
      const key = raw.node_key;
      if (!s.fieldIds.has(key)) s.fieldIds.set(key, `f${++s.nextFieldId}`);
      const field = toBrowserField(raw, s.fieldIds.get(key));
      field._raw = raw;
      fields.push(field);
    }
  }
  s.fieldsCache = fields;
  s.lastCollected = collected;
  s.lastFingerprint = fp;
  return { collected, fp, fields };
}

function publicFields(fields) {
  return fields.map(({ _raw, ...rest }) => rest);
}

async function resolveControl(s, fieldId) {
  const entry = (s.fieldsCache || []).find((f) => f.field_id === fieldId);
  if (!entry) {
    const e = new Error(`unknown field reference: ${fieldId}`);
    e.code = 'field_not_found';
    throw e;
  }
  const raw = entry._raw;
  const frame = raw.frame && raw.frame !== 'main'
    ? s.page.frames().find((fr) => fr.url() === raw.frame_url)
    : s.page.mainFrame();
  const target = frame || s.page.mainFrame();
  if (s.icimsStorageBlocked || observedIcimsUrl(s.page)) {
    throw Object.assign(new Error('an iCIMS frame requires dedicated destination verification'), { code: 'icims_scope_required' });
  }
  if (observedLeverUrl(s.page)) {
    throw Object.assign(new Error('a Lever frame requires dedicated destination verification'), { code: 'lever_scope_required' });
  }
  if (observedAshbyUrl(s.page)) {
    throw Object.assign(new Error('an Ashby frame requires dedicated destination verification'), { code: 'ashby_scope_required' });
  }
  let handle = null;
  let scope = target;
  if (raw.active_dialog) {
    const dialogs = await target.$$('[role="dialog"], [role="alertdialog"]');
    const visible = [];
    for (const dialog of dialogs) if (await dialog.isVisible()) visible.push(dialog);
    if (visible.length !== 1) throw Object.assign(new Error('active dialog ownership is ambiguous'), {code:'stale_field'});
    scope = visible[0];
  }
  try {
    const loc = raw.locator || {};
    if (loc.by === 'id') handle = await scope.$(`#${cssEscape(loc.value)}`);
    else if (loc.by === 'name') {
      const sel = `[name="${String(loc.value).replace(/"/g, '')}"]`;
      if (loc.dup_index) {
        // Shared name attribute (Workday questionnaire combos): pick THIS
        // element among the same-name matches, not the first.
        const kids = await target.$$(sel);
        handle = kids[loc.dup_index] || null;
      } else {
        handle = await scope.$(sel);
      }
    }
    else if (loc.by === 'nth') {
      const kids = await target.$$(`${loc.parent_tag} > ${loc.tag}`);
      handle = kids[loc.index] || null;
    }
    if (!handle) handle = await scope.$(`[aria-label="${(raw.label || '').replace(/"/g, '')}"]`);
  } catch {
    handle = null;
  }
  if (!handle) {
    const e = new Error(`element for ${fieldId} disappeared or page changed`);
    e.code = 'stale_field';
    throw e;
  }
  async function requireActiveDialog(candidate) {
    if (!raw.active_dialog) return;
    const stillOwned = await candidate.evaluate((el) => {
      const dialogs = [...document.querySelectorAll('[role="dialog"], [role="alertdialog"]')].filter((d) => {
        const rect = d.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0 && window.getComputedStyle(d).visibility !== 'hidden';
      });
      return dialogs.length === 1 && el.closest('[role="dialog"], [role="alertdialog"]') === dialogs[0];
    }).catch(() => false);
    if (!stillOwned) {
      const e = new Error(`field ${fieldId} left the active Workday dialog`);
      e.code = 'stale_field';
      throw e;
    }
  }
  await requireActiveDialog(handle);
  // Verify the control signature so a mutated page cannot silently act wrong.
  let sig = '';
  try {
    sig = await target.evaluate((el) => {
      const norm = (t) => String(t || '').replace(/\s+/g, ' ').trim();
      const acc = el.getAttribute && (el.getAttribute('aria-label') || '');
      const lab = (() => {
        try {
          if (acc) return norm(acc);
          const lb = el.getAttribute && el.getAttribute('aria-labelledby');
          if (lb) {
            const txt = String(lb).split(' ').map((id) => {
              try { return document.getElementById(id) ? document.getElementById(id).innerText : ''; } catch { return ''; }
            }).join(' ');
            if (norm(txt)) return norm(txt);
          }
          if (el.id) {
            const labEl = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
            if (labEl && labEl.innerText.trim()) return norm(labEl.innerText);
          }
          const w = el.closest ? el.closest('label') : null;
          if (w && w.innerText) {
            // Mirror the collector: option text must not leak into the label.
            const clone = w.cloneNode(true);
            const inner = clone.querySelectorAll('input, select, textarea, button');
            for (const n of inner) n.remove();
            return norm(clone.innerText || clone.textContent || '');
          }
          return '';
        } catch { return ''; }
      })();
      return [(el.tagName || '').toLowerCase(), (el.getAttribute && el.getAttribute('type') || '').toLowerCase(), (el.getAttribute && el.getAttribute('role') || '').toLowerCase(), (acc || lab || '').replace(/\s+/g, ' ').trim(), el.getAttribute ? (el.getAttribute('name') || '') : ''].join('|');
    }, handle);
  } catch {
    const e = new Error(`element for ${fieldId} is no longer attached`);
    e.code = 'stale_field';
    throw e;
  }
  if (sig !== raw.sig) {
    // Re-resolve by shape before declaring stale: stored locators drift when
    // the page inserts rows/widgets (nth-index shift) or the empty-label
    // fallback grabs a sibling — the live GE resume slot resolved to the
    // neighbouring skills textbox (expected `input|file|||`, observed
    // `input|||Type to Add Skills|`), which made the fill loop silently skip
    // the resume upload. A control that still matches the captured shape
    // (tag/type/name) is not stale.
    const parts = String(raw.sig || '').split('|');
    const tagSel = ['input', 'textarea', 'select', 'button', 'a'].includes(parts[0]) ? parts[0] : 'input';
    let sel = tagSel;
    if (parts[1]) sel += `[type="${parts[1]}"]`;
    if (parts[4]) sel += `[name="${parts[4]}"]`;
    let cands = [];
    try { cands = await target.$$(sel); } catch { cands = []; }
    let pick = -1;
    if (cands.length > 1) {
      // Same-shape siblings describe DIFFERENT questions (live rerender:
      // Phone Number* vs an inserted Phone Extension share name="phone";
      // DOM order picked the Extension and wrote the mobile number into it
      // while Phone Number* stayed empty — Allstate, Astra-G2). The captured
      // accessible label, not position, picks the element.
      const wantLabel = String(parts[3]).replace(/\s+/g, ' ').trim().toLowerCase();
      pick = await target.evaluate((args) => {
        const sel2 = args[0];
        const want = args[1];
        const group = args[2];
        const norm = (t) => String(t == null ? '' : t).replace(/\s+/g, ' ').trim().toLowerCase();
        const accOf = (el) => {
          const aria = el.getAttribute && el.getAttribute('aria-label');
          if (aria) return norm(aria);
          const lb = el.getAttribute && el.getAttribute('aria-labelledby');
          if (lb) {
            const txt = String(lb).split(/\s+/).map((id) => { try { return document.getElementById(id) ? document.getElementById(id).innerText : ''; } catch { return ''; } }).join(' ');
            if (norm(txt)) return norm(txt);
          }
          if (el.id) {
            try { const l = document.querySelector('label[for="' + el.id + '"]'); if (l && l.innerText.trim()) return norm(l.innerText); } catch {}
          }
          const w = el.closest ? el.closest('label') : null;
          if (w) { const c = w.cloneNode(true); const inner = c.querySelectorAll('input, select, textarea, button'); for (const n of inner) n.remove(); return norm(c.innerText || c.textContent || ''); }
          return '';
        };
        const els = [...document.querySelectorAll(sel2)];
        const groupOf = (el) => norm(el.closest('fieldset')?.querySelector('legend')?.innerText || '');
        const both = els.map((el, index) => ({ index, label: accOf(el), group: groupOf(el) }))
          .filter(item => (!want || item.label === want) && (!group || item.group === group));
        if (both.length === 1) return both[0].index;
        const labels = els.map((el, index) => ({ index, label: accOf(el) })).filter(item => want && item.label === want);
        if (labels.length === 1) return labels[0].index;
        const groups = els.map((el, index) => ({ index, group: groupOf(el) })).filter(item => group && item.group === group);
        return groups.length === 1 ? groups[0].index : -1;
      }, [sel, wantLabel, String(raw.group_label || '').replace(/\s+/g, ' ').trim().toLowerCase()]).catch(() => -1);
    }
    if (cands.length === 1 || (parts[4] && pick >= 0 && pick < cands.length)) {
      const candidate = cands.length === 1 ? cands[0] : cands[pick];
      await requireActiveDialog(candidate);
      return { handle: candidate, frame: target, raw, entry };
    }
    const e = new Error(`field ${fieldId} changed since snapshot (stale reference)`);
    e.code = 'stale_field';
    e.details = { expected: raw.sig, observed: sig };
    throw e;
  }
  return { handle, frame: target, raw, entry };
}

/* ------------------------------------------------------------------ */
/* Tool implementations                                                */
/* ------------------------------------------------------------------ */

async function toolOpen(params) {
  const url = String(params.url || '');
  if (!/^https?:\/\//i.test(url)) {
    const e = new Error(`unsupported protocol (http/https only): ${url}`);
    e.code = 'unsupported_protocol';
    throw e;
  }
  const s = await ensureSession(params);
  const timeout = Number(params.timeout_ms || NAV_TIMEOUT_MS);
  if (params.icims_preparation === true) {
    s.icimsTarget = await guardIcims(s.context, s.page, url);
    await s.icimsTarget.navigate(url, timeout);
    return { session_id: s.session_id, url: s.page.url() };
  }
  if (isIcimsHost(url)) return { session_id: s.session_id, url, unverified_icims: true };
  if (params.lever_preparation === true) {
    s.leverTarget = await guardLever(s.context, s.page, url);
    await s.page.goto(url, { waitUntil: 'domcontentloaded', timeout });
    return { session_id: s.session_id, url: s.page.url() };
  }
  if (params.ashby_preparation === true) {
    s.ashbyTarget = await guardAshby(s.context, s.page, url);
    await s.page.goto(url, { waitUntil: 'domcontentloaded', timeout });
    return { session_id: s.session_id, url: s.page.url() };
  }
  await s.page.goto(url, { waitUntil: 'domcontentloaded', timeout });
  await s.page.waitForTimeout(SETTLE_MS);
  s.url = s.page.url();
  if (s.icimsStorageBlocked || observedIcimsUrl(s.page)) return { session_id: s.session_id, url: s.url, unverified_icims: true };
  if (observedLeverUrl(s.page)) return { session_id: s.session_id, url: s.url, unverified_lever: true };
  const { fp, fields } = await refreshCache(s);
  return { session_id: s.session_id, url: s.url, title: await s.page.title().catch(() => ''), fingerprint: fp, fields_count: fields.length };
}

async function toolSnapshot() {
  const s = requireSession();
  const { collected, fp, fields } = await refreshCache(s);
  return {
    session_id: s.session_id, url: s.page.url(),
    title: await s.page.title().catch(() => ''),
    headings: collected.headings, buttons: [...(collected.buttons || []), ...(collected.links || [])], dialogs: collected.dialogs,
    loading: collected.loading, blockers: detectBlockers(collected.blockers_text || ''),
    fields_count: fields.length, fingerprint: fp,
  };
}

// Read-only visible text of the current page (bounded). Used by the Workday
// duplicate check to read My Applications; never clicks or types.
async function toolPageText() {
  const s = requireSession();
  const text = await s.page.evaluate(() => (document.body ? document.body.innerText : '') || '').catch(() => '');
  return { session_id: s.session_id, url: s.page.url(), text: String(text).slice(0, 20000) };
}

// Row-scoped duplicate/draft evidence. A separate same-context tab preserves
// the application page and its field identities while sharing authenticated cookies.
async function toolWorkdayApplications(params) {
  const s=requireSession(), current=new URL(s.page.url());
  const fixture=current.hostname==='127.0.0.1' && await s.page.evaluate(()=>document.documentElement.dataset.ats==='workday-fixture');
  const target = fixture ? new URL(String(params.job_url || '')) : parseWorkdayTenantUrl(params.job_url);
  if (!fixture && (!target || target.origin !== parseWorkdayTenantUrl(s.page.url())?.origin))
    throw Object.assign(new Error('applications probe requires the same Workday origin'),{code:'invalid_value'});
  const at=target.pathname.indexOf('/job/');
  if(at<0) throw Object.assign(new Error('target posting path is required'),{code:'invalid_value'});
  const home=fixture?s.page.url():target.origin+target.pathname.slice(0,at)+'/userHome';
  const probe=fixture?s.page:await s.context.newPage();
  let retainedDraftPage=null;
  const read=async (forcedFilter='')=>{
    const deadline=Date.now()+15000; let previous='', snapshot={}, stable=false;
    do {
      snapshot=await probe.evaluate(({email,forcedFilter})=>{
        const norm=t=>String(t || '').replace(/\s+/g,' ').trim();
        const visible=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0&&getComputedStyle(e).visibility!=='hidden';};
        const section=document.querySelector('[data-automation-id="applicationsSectionHeading"]');
        const tables=[...document.querySelectorAll('table[data-automation-id="taskListContainer"]')].filter(visible);
        const scope=section || tables[0]?.parentElement;
        const nodes=scope?[...scope.querySelectorAll('[data-automation-id="taskListRow"]')].filter(visible):[];
        const statuses=new Map(['Not Submitted','Draft','Submitted','Application Received','Under Review','Interview','Inactive','Withdrawn','Not Selected','In Progress'].map(t=>[t.toLowerCase().replace(/[^a-z]/g,''),t]));
        const rows=nodes.slice(0,200).map(row=>{
          const cells=[...row.querySelectorAll('td,[role="cell"]')].map(c=>norm(c.innerText));
          const cellIds=cells.filter(t=>/^(JR-?|R-?)?\d+(-\d+)?$/i.test(t));
          const links=[...row.querySelectorAll('a[href]')].map(a=>{try{
            const u=new URL(a.href);return u.origin===new URL(location.href).origin || location.hostname==='127.0.0.1'?
              u.pathname.match(/_((?:JR-?|R-)\d+)(?:-\d+)?(?:\/|$)/i)?.[1] || '':'';
          }catch{return '';}}).filter(Boolean);
          const textIds=(row.innerText || '').match(/\b(?:JR-?|R-)\d+(?:-\d+)?\b/gi) || [];
          const ids=[...new Set([...cellIds,...links,...textIds].map(t=>t.toUpperCase()))];
          const status=row.querySelector('[data-automation-id="applicationStatus"]');
          const values=(status?[(status.innerText || '').split(/\r?\n/).map(norm).find(Boolean) || '']:cells)
            .map(t=>statuses.get(t.toLowerCase().replace(/[^a-z]/g,''))).filter(Boolean);
          row.setAttribute('data-gce-row-requisition',ids.length===1?ids[0]:'');
          return {requisition_id:ids.length===1?ids[0]:'',status:values.length===1?values[0]:''};
        });
        const controls=[...document.querySelectorAll('button,a,[role="button"]')].filter(visible);
        const account=email&&controls.some(e=>norm(e.innerText).toLowerCase()===email.trim().toLowerCase());
        const logout=controls.some(e=>/^(sign out|log out)$/i.test(norm(e.innerText)));
        const passwords=[...document.querySelectorAll('input[type="password"]')].some(visible);
        const authenticated=!passwords&&!!scope&&(email?!!account:(logout||rows.some(r=>r.requisition_id)));
        const busy=!!scope&&(scope.getAttribute('aria-busy')==='true'||[...scope.querySelectorAll('[aria-busy="true"],[role="progressbar"]')].some(visible));
        const empty=!!scope&&/no applications|have not applied|no job applications/i.test(scope.innerText || '');
        const filters=scope?[...scope.querySelectorAll('button,[role="tab"]')].filter(visible).map(e=>({
          label:norm(e.innerText),selected:e.getAttribute('aria-selected')==='true'||e.getAttribute('aria-pressed')==='true'
        })).filter(f=>/^(active|inactive)(\s*\(\d+\))?$/i.test(f.label)).map(f=>({...f,count:f.label.match(/\((\d+)\)$/)?.[1]??null})):[];
        const selected=filters.filter(f=>f.selected), chosen=selected.length===1?selected[0]:filters.find(f=>f.label===forcedFilter);
        const next=!!scope&&[...scope.querySelectorAll('button,a,[role="button"]')].some(e=>visible(e)&&!e.disabled&&e.getAttribute('aria-disabled')!=='true'&&/^(next|next page|load more|view more)$/i.test(norm(e.getAttribute('aria-label')||e.innerText)));
        const table=tables[0], attr=table?.getAttribute('data-total-count')??table?.getAttribute('aria-rowcount');
        const headings=scope?[...scope.querySelectorAll('h1,h2,h3,[role="heading"]')].filter(visible).map(e=>norm(e.innerText)):[];
        const headingCount=filters.length?null:headings.map(t=>t.match(/^My Applications\s*\((\d+)\)$/i)?.[1]).find(t=>t!=null);
        const declared=attr??chosen?.count??headingCount;
        const total=declared==null?null:Number(declared);
        const counted=total!==null&&Number.isFinite(total)&&(total===rows.length||(attr!=null&&table?.querySelector('thead')&&total===rows.length+1));
        const pageComplete=authenticated&&!busy&&!next&&nodes.length<=200&&rows.every(r=>r.requisition_id)&&(counted||(!filters.length&&empty&&rows.length===0));
        return {authenticated,rows,ready:passwords||(authenticated&&!busy&&(rows.length>0||empty||total===0)),pageComplete,
          filters,current_filter:chosen?.label||'',diagnostics:{scope_found:!!scope,table_count:tables.length,row_count:nodes.length,
          declared_total:total,busy,empty,next_page:next,missing_requisition_rows:rows.filter(r=>!r.requisition_id).length,
          row_actions:nodes.map((row,i)=>({requisition_id:rows[i]?.requisition_id,status:rows[i]?.status,actions:[...row.querySelectorAll('a,button,[role=button]')].map(a=>({label:norm(a.innerText),href:a.getAttribute('href')||'',automation:a.getAttribute('data-automation-id')||''}))}))}};
      },{email:String(params.expected_email||''),forcedFilter});
      const here=new URL(probe.url());
      if(!fixture&&!sameWorkdayApplicationsHome(home,here.href))
        snapshot.authenticated=snapshot.pageComplete=false;
      const signature=JSON.stringify(snapshot);
      if(snapshot.ready&&(!forcedFilter||snapshot.current_filter===forcedFilter)&&signature===previous){stable=true;break;}
      previous=signature;await probe.waitForTimeout(500);
    }while(Date.now()<deadline);
    return {...snapshot,stable};
  };
  const finish=async(result,scans=[])=>{
    const normReq=value=>{const m=String(value||'').match(/^(JR-?|R-?)?0*(\d+)(?:-\d+)?$/i);return m?((m[1]||'').toUpperCase().startsWith('JR')?'JR':m[1]?'R-':'')+m[2].replace(/^0+(?=\d)/,''):'';};
    const req=normReq(target.pathname.replace(/\/apply(?:\/[^/]*)?$/i,'').match(/_((?:JR-?|R-)?\d+)(?:-\d+)?$/i)?.[1]);
    const matches=result.rows.filter(row=>normReq(row.requisition_id)===req);
    const snapshotIdentity={
      account_identity:String(params.expected_email||''),
      account_verified:!!result.authenticated,
      // Emit the same normalized identity as the draft-Continue path below;
      // the Python seam compares these values, so raw/normalized drift here
      // would over-block an owned draft after a fresh process.
      target_row_id:req&&matches.length===1?req:'',
      draft_row_id:req&&matches.length===1 && ['notsubmitted','draft','draftapplication'].includes(String(matches[0].status).toLowerCase().replace(/[^a-z]/g,''))?req:'',
      tab_stale:false
    };
    if(params._draft_entry!==true)return {...result,
      account_identity:String(params.expected_email||''),
      account_verified:!!result.authenticated,
      target_row_id:snapshotIdentity.target_row_id,
      draft_row_id:snapshotIdentity.draft_row_id,
      tab_stale:false};
    const refused=reason=>({...result,entry_verified:false,entry_reason:reason});
    if(!params.expected_email||!result.authenticated||!result.complete||!result.ready||!req||matches.length!==1
        ||!['notsubmitted','draft','draftapplication'].includes(String(matches[0].status).toLowerCase().replace(/[^a-z]/g,'')))return refused('exact owned draft clearance is required');
    const scan=scans.find(scan=>scan.rows.some(row=>normReq(row.requisition_id)===req));
    if(scan?.current_filter){
      const tabs=probe.locator('[data-automation-id="applicationsSectionHeading"]').getByRole('button',{name:scan.current_filter,exact:true})
        .or(probe.locator('[data-automation-id="applicationsSectionHeading"]').getByRole('tab',{name:scan.current_filter,exact:true}));
      if(await tabs.count()!==1)return refused('draft filter is ambiguous');
      await tabs.click();
      const fresh=await read(scan.current_filter);
      if(!fresh.authenticated||!fresh.stable||!fresh.pageComplete)return refused('draft filter changed');
    }
    // The marker is on the row itself, so use its exact current identity.
    const row=probe.locator(`[data-automation-id="taskListRow"][data-gce-row-requisition="${matches[0].requisition_id}"]`);
    if(await row.count()!==1)return refused('exact draft row is unavailable');
    const actions=row.locator('[data-automation-id="actionMenuTarget"]');
    if(await actions.count()!==1)return refused('draft action menu is ambiguous');
    const beforeChoices=await probe.evaluateHandle(()=>new Set([...document.querySelectorAll('a,button,[role="menuitem"],[role="button"],span,div')].filter(e=>{const r=e.getBoundingClientRect();return r.width&&r.height&&getComputedStyle(e).visibility!=='hidden';})));
    await actions.click({timeout:1500});await probe.waitForTimeout(300);
    const choiceHandle=await probe.evaluateHandle(previous=>{
      const visible=e=>{const r=e.getBoundingClientRect();return r.width&&r.height&&getComputedStyle(e).visibility!=='hidden';};
      const candidates=[...document.querySelectorAll('a,button,[role="menuitem"],[role="button"],span,div')].filter(e=>visible(e)&&!previous.has(e)&&!e.closest('form')&&!e.disabled
        && /^(continue application|resume application|view application)$/i.test((e.getAttribute('aria-label')||e.innerText||'').replace(/\s+/g,' ').trim()));
      const leaves=candidates.filter(e=>!candidates.some(other=>other!==e&&e.contains(other)));
      return leaves.length===1?leaves[0]:null;
    },beforeChoices);
    await beforeChoices.dispose();
    const choice=choiceHandle.asElement();
    if(!choice){await choiceHandle.dispose();return {...refused('draft Continue action is unavailable or ambiguous'),entry_actions:await probe.locator('[role=menuitem],[data-automation-id=actionMenuItem]').allTextContents()};}
    const old=probe.url();
    const popupPromise=probe.waitForEvent('popup',{timeout:2000}).catch(()=>null);
    await choice.click({timeout:1500});await choiceHandle.dispose();
    const draftPopup=await popupPromise;
    const destination=draftPopup||probe;
    if(draftPopup)await draftPopup.waitForLoadState('domcontentloaded',{timeout:10000}).catch(()=>{});
    for(let poll=0;poll<20&&(destination.url()===old||destination.url()==='about:blank');poll++)await destination.waitForTimeout(500);
    const actual=new URL(destination.url());
    const viewActions=(await destination.locator('button,a,[role=button]').allTextContents()).map(t=>t.trim())
      .filter(t=>/^(continue application|resume application|edit application|back to job posting|close|review)$/i.test(t));
    if(draftPopup&&params.activate!==true)await draftPopup.close().catch(()=>{});
    const actualReq=normReq(actual.pathname.replace(/\/apply(?:\/[^/]*)?$/i,'').match(/_((?:JR-?|R-)?\d+)(?:-\d+)?$/i)?.[1]);
    const targetSite=target.pathname.split('/job/')[0].split('/').pop().toLowerCase();
    const actualSite=actual.pathname.split('/job/')[0].split('/').pop().toLowerCase();
    if(actual.origin!==(fixture?new URL(old).origin:target.origin)||actualReq!==req||actualSite!==targetSite){
      if(draftPopup&&params.activate===true)await draftPopup.close().catch(()=>{});
      return {...refused('draft Continue left the exact requisition/site'),draft_view_url:actual.href,draft_view_actions:viewActions};
    }
    if(params.activate===true){
      // Keep the actual Continue destination: tab-local draft state is not part
      // of Playwright storage_state and cannot be recreated from the URL alone.
      const previous=s.page;
      s.page=destination;s.url=actual.href;s.fieldsCache=[];retainedDraftPage=destination;
      await destination.bringToFront();
      if(previous!==destination)await previous.close().catch(()=>{});
    }
    return {...result,entry_verified:true,draft_entry_url:actual.href,
      account_identity:String(params.expected_email||''),account_verified:true,
      target_row_id:req,draft_row_id:req,tab_stale:false,
      ...(params.activate===true?{active_draft_resumed:true}:{})};
  };
  try {
    if(!fixture)await probe.goto(home,{waitUntil:'domcontentloaded',timeout:15000});
    let snapshot=await read();
    const initialFilters=snapshot.filters||[], visited=new Map();
    if(!initialFilters.length) return await finish({authenticated:snapshot.authenticated,complete:!!(snapshot.pageComplete&&snapshot.stable),ready:snapshot.stable,rows:snapshot.rows,
      ...(params.diagnostics===true?{diagnostics:snapshot.diagnostics}:{})},[snapshot]);
    if(initialFilters.length>2||new Set(initialFilters.map(f=>f.label)).size!==initialFilters.length)
      return {authenticated:snapshot.authenticated,complete:false,ready:snapshot.stable,rows:snapshot.rows};
    if(snapshot.current_filter)visited.set(snapshot.current_filter,snapshot);
    for(const filter of initialFilters){
      if(visited.has(filter.label))continue;
      if(filter.count==='0' && snapshot.authenticated && snapshot.stable){
        visited.set(filter.label,{...snapshot,rows:[],pageComplete:true});continue;
      }
      if(!snapshot.authenticated)break;
      const controls=probe.locator('[data-automation-id="applicationsSectionHeading"]').getByRole('button',{name:filter.label,exact:true})
        .or(probe.locator('[data-automation-id="applicationsSectionHeading"]').getByRole('tab',{name:filter.label,exact:true}));
      if(await controls.count()!==1)break;
      await controls.click();snapshot=await read(filter.label);
      if(JSON.stringify(snapshot.filters.map(f=>[f.label,f.count]))!==JSON.stringify(initialFilters.map(f=>[f.label,f.count])))break;
      if(snapshot.current_filter!==filter.label)break;
      visited.set(filter.label,snapshot);
    }
    const scans=[...visited.values()], rows=scans.flatMap(scan=>scan.rows);
    const complete=visited.size===initialFilters.length&&scans.every(scan=>scan.authenticated&&scan.stable&&scan.pageComplete);
    return await finish({authenticated:!!snapshot.authenticated,complete,ready:!!snapshot.stable,rows,
      ...(params.diagnostics===true?{diagnostics:{...snapshot.diagnostics,row_actions:scans.flatMap(scan=>scan.diagnostics?.row_actions||[]),filters_visited:visited.size,filters_total:initialFilters.length}}:{})},scans);
  }finally{if(!fixture&&probe!==retainedDraftPage)await probe.close().catch(()=>{});}
}

async function toolEditReviewQuestion(params) {
  const s=requireSession();
  const target=await s.page.evaluateHandle(question=>{
    const norm=t=>String(t || '').replaceAll('*',' ').replace(/\s+/g,' ').trim().toLowerCase();
    const visible=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0&&getComputedStyle(e).visibility!=='hidden';};
    const matches=[...document.querySelectorAll('label,legend,dt,p,div,span,h3,h4')].filter(e=>visible(e)&&norm(e.innerText)===norm(question));
    const leaves=matches.filter(e=>!matches.some(o=>o!==e&&e.contains(o)));
    if(leaves.length!==1)return null;
    let owner=leaves[0].parentElement;
    for(let depth=0;owner&&depth<7;depth++,owner=owner.parentElement){
      if(owner.matches('body,main,[role="main"]'))break;
      const edits=[...owner.querySelectorAll('button,a,[role="button"]')].filter(e=>visible(e)&&!e.disabled
        &&e.getAttribute('aria-disabled')!=='true'&&!['submit','image'].includes((e.type||'').toLowerCase())&&/^(edit|edit application questions)$/i.test((e.getAttribute('aria-label')||e.innerText||'').trim()));
      if(edits.length===1)return edits[0];
      if(edits.length>1)break;
    }
    return null;
  },String(params.question||''));
  const element=target.asElement();
  if(!element){await target.dispose();return {clicked:false};}
  await element.click();await s.page.waitForTimeout(500);
  await target.dispose();return {clicked:true};
}

async function toolReviewValues(params) {
  const s = requireSession();
  const questions = Array.isArray(params.questions) ? params.questions.slice(0,50) : [];
  const values = await s.page.evaluate(questions => {
    const norm = t => String(t || '').replaceAll('*',' ').replace(/\s+/g,' ').trim().toLowerCase();
    const visible = e => { const r=e.getBoundingClientRect(); return r.width>0 && r.height>0 && getComputedStyle(e).visibility!=='hidden'; };
    return questions.map(q => {
      const candidates = [...document.querySelectorAll('label,legend,dt,p,div,span,h3,h4')]
        .filter(e => visible(e) && norm(e.innerText)===norm(q.question));
      const leaves = candidates.filter(e => !candidates.some(other => other!==e && e.contains(other)));
      if (leaves.length!==1) return {question_id:q.question_id,found:false};
      // Read-only summaries also use adjacent question/answer paragraphs.
      const sibling=leaves[0].nextElementSibling;
      const adjacent=(sibling?.innerText||'').trim();
      if(sibling&&!sibling.querySelector('input,select,textarea')
          && /^(?:\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}[/-]\d{4})$/.test(adjacent)){
        let heading=leaves[0].previousElementSibling;
        while(heading&&!heading.matches('h1,h2,h3,h4,[role="heading"]'))heading=heading.previousElementSibling;
        if(!q.section||(heading&&norm(heading.innerText)===norm(q.section)))
          return {question_id:q.question_id,found:true,value:adjacent};
      }
      let owner=leaves[0].parentElement;
      for (let depth=0;owner && depth<4;depth++,owner=owner.parentElement) {
        if (owner.matches('body,main,section,[role="main"]')) break;
        const lines=(owner.innerText || '').split(/\r?\n/).map(t=>t.trim()).filter(Boolean);
        const indices=lines.map((line,i)=>norm(line)===norm(q.question)?i:-1).filter(i=>i>=0);
        if (indices.length!==1) continue;
        const answer=lines[indices[0]+1] || '';
        if (/^(?:\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}[/-]\d{4})$/.test(answer))
          return {question_id:q.question_id,found:true,value:answer};
      }
      return {question_id:q.question_id,found:false};
    });
  }, questions);
  return {supported:true,values};
}

async function toolListFields() {
  const s = requireSession();
  await refreshCache(s);
  return { session_id: s.session_id, url: s.page.url(), fingerprint: s.lastFingerprint, fields: publicFields(s.fieldsCache) };
}

async function toolPageState() {
  const s = requireSession();
  if (s.icimsStorageBlocked || observedIcimsUrl(s.page)) {
    return { session_id: s.session_id, url: s.page.url(), unverified_icims: !s.icimsTarget };
  }
  if (s.leverTarget || observedLeverUrl(s.page)) {
    return { session_id: s.session_id, url: s.page.url(), unverified_lever: !s.leverTarget };
  }
  if (s.ashbyTarget || observedAshbyUrl(s.page)) {
    return { session_id: s.session_id, url: s.page.url(), unverified_ashby: !s.ashbyTarget };
  }
  const { collected, fp, fields } = await refreshCache(s);
  // A bare Workday "Apply" is an entry control, never proof that the page is
  // at final review. The router may click it only with allowEntryApply.
  const submitButtons = (collected.buttons || []).filter((label) => isSubmitLabel(label, { allowEntryApply: true }));
  const continueButtons = (collected.buttons || []).filter(isContinueLabel);
  return {
    session_id: s.session_id, url: s.page.url(),
    title: await s.page.title().catch(() => ''),
    headings: collected.headings, active_headings: collected.active_headings, field_labels: fields.filter((f) => f.visible).map((f) => f.label).filter(Boolean),
    buttons: [...(collected.buttons || []), ...(collected.links || [])], submit_buttons: submitButtons, continue_buttons: continueButtons,
    dialogs: collected.dialogs, validation_messages: collected.validation,
    blockers: detectBlockers(collected.blockers_text || ''),
    loading: collected.loading, fingerprint: fp,
  };
}

async function toolCurrentUrl() {
  const s = requireSession();
  return { session_id: s.session_id, url: s.page.url() };
}

const normText = (s) => String(s == null ? '' : s).replace(/\s+/g, ' ').trim();

// Pick the dropdown option that should commit for `want`.
// GE-style answers arrive as shorthand ("1") or paraphrase
// ("GE Aerospace careers site" vs the real "GE Aerospace Careers Website"),
// so: exact -> phone code in parens -> containment -> token overlap.
function pickTypeaheadOption(labels, want) {
  const norm = (s) => String(s || '').toLowerCase().replace(/\s+/g, ' ').trim();
  const w = norm(want);
  if (!w || !(labels || []).length) return null;
  const exact = labels.find((l) => norm(l) === w);
  if (exact) return exact;
  if (/^[+\d][\d\s()+-]*$/.test(w)) {
    const digits = w.replace(/\D/g, '');
    if (digits) {
      const re = new RegExp('\\(\\+' + digits + '\\)$');
      const byCode = labels.find((l) => re.test(norm(l)));
      if (byCode) return byCode;
    }
  }
  if (w.length >= 2) {
    const contains = labels.find((l) => {
      const n = norm(l);
      return n.includes(w) || (n.length >= 3 && w.includes(n));
    });
    if (contains) return contains;
  }
  const tokens = w.split(/[^a-z0-9]+/).filter((t) => t.length >= 2);
  let best = null;
  let bestScore = 0;
  for (const l of labels) {
    const n = norm(l);
    let score = 0;
    for (const t of tokens) if (n.includes(t)) score += 1;
    if (score > bestScore) { bestScore = score; best = l; }
  }
  const need = tokens.length >= 2 ? 2 : 1;
  return best && bestScore >= need ? best : null;
}

// Visible [role=option] entries near this input (shadow-piercing). Proximity
// keeps a second popup open elsewhere on the page from shadowing the answer.
// `beforeListboxes` are ids of listboxes already visible before this fill
// started: a popup this input neither declares (aria-controls/aria-owns) nor
// opened belongs to a NEIGHBOUR control (live Allstate 2026-10-05: the
// leftover country-code popup shadowed the plain Phone Number textbox and the
// fill died option_not_found). Its options are never candidates here.
async function typeaheadScan(handle, beforeListboxes) {
  return await handle.evaluate((el, staleIds) => {
    const norm = (s) => String(s == null ? '' : s).replace(/\s+/g, ' ').trim();
    const r = el.getBoundingClientRect();
    const controls = ((el.getAttribute('aria-controls') || '') + ' ' + (el.getAttribute('aria-owns') || '')).trim();
    const owns = (o) => {
      const lb = o.closest ? o.closest('[role="listbox"]') : null;
      if (!lb) return true; // unidentified container: keep the proximity rule
      const id = lb.id || '';
      if (!id) return true;
      if (controls.indexOf(id) !== -1) return true; // this input's declared popup
      return (staleIds || []).indexOf(id) === -1;   // popup opened for THIS control
    };
    const out = [];
    const seen = new Set();
    const walk = (root) => {
      let opts = [];
      try { opts = [...root.querySelectorAll('[role="option"]')]; } catch { return; }
      for (const o of opts) {
        const or = o.getBoundingClientRect();
        if (!or.width || !or.height) continue;
        if (or.y < r.y - 100 || or.y > r.y + 560) continue;
        if (!owns(o)) continue;
        const t = norm(o.innerText || o.textContent);
        if (!t || seen.has(t)) continue;
        seen.add(t);
        const inner = o.querySelector('input[type="radio"], input[type="checkbox"]');
        const lab = (o.getAttribute('aria-label') || '').toLowerCase();
        const selected = (inner && (inner.checked || inner.getAttribute('aria-checked') === 'true')) ||
          (/ checked$/.test(lab) && !/not checked$/.test(lab)) ||
          (o.getAttribute('aria-selected') === 'true' && !/not checked$/.test(lab));
        out.push({ text: t, selected: !!selected });
      }
      let all = [];
      try { all = [...root.querySelectorAll('*')]; } catch { return; }
      for (const e of all) if (e.shadowRoot) walk(e.shadowRoot);
    };
    walk(document);
    return { options: out.slice(0, 60) };
  }, beforeListboxes || []);
}

// Did `label` actually commit: chip rendered outside the open listbox, option
// marked selected, or the input itself now showing the option text?
async function typeaheadState(handle, label) {
  return await handle.evaluate((el, target) => {
    const norm = (s) => String(s == null ? '' : s).replace(/\s+/g, ' ').trim();
    const t = norm(target).toLowerCase();
    let chip = false;
    let chipSrc = '';
    let selected = false;
    const visible = (e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
    // Popup chrome, not a chip: GE's open-popup header
    // (data-automation-id=multiSelectHeader) mirrors the typed text, and its
    // parent holds the live listbox — counting it made the engine believe a
    // commit happened when no pill existed (live-verified 2026-10-03).
    const isChrome = (e) => {
      if (e.closest('[role="listbox"], [data-automation-id="multiSelectHeader"]')) return true;
      const p = e.parentElement;
      if (p) {
        let opts = [];
        try { opts = [...p.querySelectorAll('[role="option"]')]; } catch { opts = []; }
        if (opts.some(visible)) return true; // text sits right beside live options
      }
      return false;
    };
    const walk = (root) => {
      let els = [];
      try { els = [...root.querySelectorAll('*')]; } catch { return; }
      for (const e of els) {
        const role = (e.getAttribute && e.getAttribute('role')) || '';
        const txt = norm(e.innerText || e.textContent).toLowerCase();
        if (txt && txt === t && visible(e)) {
          // Committed pill in the selected-items list (GE renders the chip as
          // role=option inside selectedItemList — count it as committed).
          if (e.closest('[data-automation-id="selectedItemList"]') ||
              (e.getAttribute && e.getAttribute('data-automation-id') === 'selectedItem')) {
            chip = true;
            chipSrc = 'pill:' + e.tagName.toLowerCase();
          } else if (role === 'option') {
            // aria-selected alone lies (GE marks the ACTIVE item with it);
            // trust the inner toggle or the "checked" state in aria-label.
            const inner = e.querySelector('input[type="radio"], input[type="checkbox"]');
            const lab = (e.getAttribute('aria-label') || '').toLowerCase();
            if ((inner && (inner.checked || inner.getAttribute('aria-checked') === 'true')) ||
                (/ checked$/.test(lab) && !/not checked$/.test(lab)) ||
                (e.getAttribute('aria-selected') === 'true' && !/not checked$/.test(lab))) {
              selected = true;
            }
          } else if (!isChrome(e)) {
            chip = true;
            if (!chipSrc) {
              let par = e.parentElement;
              chipSrc = 'text:' + e.tagName.toLowerCase() + ':' +
                ((e.getAttribute && e.getAttribute('data-automation-id')) || '') + '<-' +
                (par ? par.tagName.toLowerCase() + '[' + ((par.getAttribute && par.getAttribute('role')) || '') + ']' : '');
            }
          }
        }
        if (e.shadowRoot) walk(e.shadowRoot);
      }
    };
    walk(document);
    // Is the field's popup still open? GE leaves the typed text in the input
    // when a click fails to select — input==label alone must not pass for it.
    let open = false;
    const er = (() => { try { return el.getBoundingClientRect(); } catch { return null; } })();
    const checkOpen = (root) => {
      let opts = [];
      try { opts = [...root.querySelectorAll('[role="option"]')]; } catch { return; }
      for (const o of opts) {
        if (!visible(o)) continue;
        if (o.closest('[data-automation-id="selectedItemList"]')) continue;
        if (!er) { open = true; return; }
        const r = o.getBoundingClientRect();
        if (r.y >= er.y - 100 && r.y <= er.y + 560) { open = true; return; }
      }
      let all = [];
      try { all = [...root.querySelectorAll('*')]; } catch { return; }
      for (const e of all) if (e.shadowRoot && !open) checkOpen(e.shadowRoot);
    };
    checkOpen(document);
    let input = '';
    try { input = el.value || ''; } catch {}
    return { chip, chipSrc, selected, input, open };
  }, label);
}

// Did the committed option survive a popup REOPEN? Scan-only (never clicks an
// option — a re-click toggles GE chips off): aria-selected="true", a checked
// inner toggle, or a "checked" aria-label on the exact option text. This is
// the hard-evidence fallback for widgets that commit without a chip (Workday
// select-one keeps the label in the input and marks the option selected).
async function typeaheadReopenVerify(handle, frame, label) {
  try {
    await handle.click({ timeout: 1500 });
    await frame.waitForTimeout(400);
    const ok = await handle.evaluate((el, target) => {
      const norm = (s) => String(s == null ? '' : s).replace(/\s+/g, ' ').trim().toLowerCase();
      const t = norm(target);
      const visible = (e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
      const walk = (root) => {
        let opts = [];
        try { opts = [...root.querySelectorAll('[role="option"]')]; } catch { return false; }
        for (const o of opts) {
          if (!visible(o) || norm(o.innerText || o.textContent) !== t) continue;
          const inner = o.querySelector('input[type="radio"], input[type="checkbox"]');
          const lab = (o.getAttribute('aria-label') || '').toLowerCase();
          if ((inner && (inner.checked || inner.getAttribute('aria-checked') === 'true')) ||
              (/ checked$/.test(lab) && !/not checked$/.test(lab)) ||
              o.getAttribute('aria-selected') === 'true') return true;
        }
        let all = [];
        try { all = [...root.querySelectorAll('*')]; } catch { return false; }
        for (const e of all) if (e.shadowRoot && walk(e.shadowRoot)) return true;
        return false;
      };
      return walk(document);
    }, label);
    await handle.press('Escape').catch(() => {});
    return !!ok;
  } catch { return false; }
}

async function answerTextbox(handle, frame, value) {
  const want = String(value ?? '');
  const dateComponent = await handle.evaluate(el => {
    const host = location.hostname;
    const workday = /(^|\.)myworkdayjobs\.com$/i.test(host)
      || (host === '127.0.0.1' && document.title.startsWith('Workday'));
    const identity = (el.getAttribute('data-automation-id') || '') + ' ' + el.id;
    return workday && el.tagName === 'INPUT' && /dateSection(?:Month|Day|Year)-input/.test(identity);
  }).catch(() => false);
  if (dateComponent) {
    // Calendar components commit through keyboard/blur handlers. A temporary
    // DOM value after fill is not proof that the date model accepted it.
    if (!/^\d{1,4}$/.test(want)) throw Object.assign(new Error('date component must be numeric'), {code:'invalid_value'});
    const componentId=await handle.getAttribute('id');
    const dateOwner=await handle.evaluateHandle(el=>el.closest('[data-automation-id^="formField-"]')||el.closest('fieldset'));
    await handle.focus();
    await handle.press('Control+A');
    await handle.type(want, {delay:60});
    // Some controlled split calendars display the second digit while their
    // model retains the first. A real spin-key event exposes that model and
    // bounded visible-key reconciliation commits the intended component.
    await handle.press('ArrowUp');
    for(let step=0;step<32;step++){
      const current=await handle.inputValue();
      if(/^\d+$/.test(current)&&Number(current)===Number(want))break;
      if(!/^\d+$/.test(current))break;
      const key=Number(current)<Number(want)?'ArrowUp':'ArrowDown';
      await handle.press(key);
      if(await handle.inputValue()===current)break;
    }
    await handle.press('Tab');
    for(let step=0;step<6;step++){
      const inside=await frame.evaluate(owner=>!!owner&&owner.contains(document.activeElement),dateOwner);
      if(!inside)break;
      await frame.page().keyboard.press('Tab');
    }
    await dateOwner.dispose();
    await frame.waitForTimeout(400);
    const committed = await frame.evaluate(({id,expected})=>{
      const matches=[...document.querySelectorAll('input')].filter(el=>el.id===id&&el.getBoundingClientRect().width>0);
      return matches.length===1&&String(matches[0].value||'').trim()!==''&&Number(matches[0].value)===Number(expected);
    },{id:componentId,expected:want}).catch(()=>false);
    if (!committed) throw Object.assign(new Error('date component did not commit after blur'), {code:'commit_failed'});
    return want;
  }
  const workdayPlain = await workdayPlainCheck(handle);
  if (workdayPlain) {
    // Workday's ordinary name/address/phone inputs are not typeaheads. A
    // neighboring popup must never turn a valid postal/phone answer into an
    // option mismatch. Re-read the actual control after its input handlers.
    await handle.fill(want);
    await frame.waitForTimeout(300);
    const ok = await handle.evaluate((el, expected) => el.isConnected && el.value === expected, want).catch(() => false);
    if (!ok) {
      const e = new Error('Workday text value did not read back');
      e.code = 'stale_field';
      throw e;
    }
    return want;
  }
  const workdayAuth = await handle.evaluate((el) => {
    const host = location.hostname;
    const workday = /(^|\.)myworkdayjobs\.com$/i.test(host)
      || (host === '127.0.0.1' && document.title.startsWith('Workday'));
    return workday && !!el.closest('form, [role="dialog"]')
      && ['email', 'password', 'verifyPassword'].includes(el.getAttribute('data-automation-id'));
  }).catch(() => false);
  if (workdayAuth) {
    // Escape closes Legion auth overlays. These are plain credential inputs,
    // never typeaheads; fill directly and verify the same live form after a
    // short render settle without disclosing the value.
    await handle.fill(want);
    await frame.waitForTimeout(500);
    const committed = await handle.evaluate((el, expected) =>
      el.isConnected && !!el.closest('form, [role="dialog"]') && el.value === expected, want
    ).catch(() => false);
    if (!committed) {
      const e = new Error('Workday authentication control changed after fill');
      e.code = 'stale_field';
      throw e;
    }
    return want;
  }
  // No blind fill: for typeahead controls a fill before the commit check
  // pollutes GE's search box (unmatched text => Save refuses the field).
  // commitTypeahead fills only when it actually commits.
  return await commitTypeahead(handle, frame, want);
}

// Fill-then-commit for search-box typeaheads (GE Phone Code, How Did You
// Hear): typed text never survives a blur — only clicking a dropdown option
// commits it (as a chip). No popup near the input => plain textbox, untouched.
async function commitOwnedWorkdayPrompt(handle, frame, want, searched=false, queryOnlySource=false) {
  const source=await handle.evaluate(el=>{
    const host=location.hostname,owner=el.closest('[data-automation-id="multiSelectContainer"]');
    return (/myworkdayjobs\.com$/i.test(host)||(host==='127.0.0.1'&&document.title.startsWith('Workday')))
      && /^(?:source--source|education-\d+--(?:schoolName|school|fieldOfStudy))$/.test(el.id||'')&&owner?{input_id:el.id,owner_id:owner.id}:null;
  });
  if(!source)return null;
  const committed=()=>frame.evaluate(({source,want})=>{
    const norm=t=>String(t||'').replace(/\s+/g,' ').trim().toLowerCase();
    const inputs=[...document.querySelectorAll('input')].filter(el=>el.id===source.input_id&&el.getBoundingClientRect().width>0);
    if(inputs.length!==1)return false;
    const owner=inputs[0].closest('[data-automation-id="multiSelectContainer"]');
    const lists=owner?[...owner.querySelectorAll('[data-automation-id="selectedItemList"]')]:[];
    return lists.length===1&&norm(lists[0].innerText)===norm(want);
  },{source,want});
  if(await committed())return want;
  const before=await frame.evaluateHandle(()=>new Set([...document.querySelectorAll('[role="listbox"]')]
    .filter(el=>{const r=el.getBoundingClientRect();return r.width&&r.height;})));
  const continuingBranch=await frame.evaluate(id=>[...document.querySelectorAll('[role="listbox"][data-gce-source-branch-input]')].some(el=>el.getAttribute('data-gce-source-branch-input')===id&&el.getBoundingClientRect().width>0),source.input_id);
  if(!searched&&!continuingBranch)await handle.click({timeout:1500});
  await frame.waitForTimeout(350);
  const findPopup=()=>frame.evaluateHandle(({input,previous})=>{
    const vis=el=>{const r=el.getBoundingClientRect();return r.width>0&&r.height>0;};
    const owner=input.closest('[data-automation-id="multiSelectContainer"]');
    const local=owner?[...owner.querySelectorAll('[role="listbox"]')].filter(vis):[];
    if(local.length===1)return local[0];
    const controls=input.getAttribute('aria-controls')||input.getAttribute('aria-owns');
    const all=[...document.querySelectorAll('[role="listbox"]')].filter(vis);
    const controlled=all.filter(el=>controls&&el.id===controls);
    if(controlled.length===1)return controlled[0];
    const observed=all.filter(el=>input.id&&(el.getAttribute('data-gce-prompt-input')===input.id||el.getAttribute('data-gce-source-observed-input')===input.id));
    if(observed.length===1)return observed[0];
    // A portalled Workday prompt can be replaced when a read-only query is
    // cleared. Its public expanded-menu label and focused source trigger,
    // plus a unique nearby menu-item catalog, establish current ownership.
    // Selected-item listboxes (such as the phone-code chip) cannot qualify.
    const anchor=input.getBoundingClientRect();
    const expanded=all.filter(el=>document.activeElement===input
      && el.getAttribute('aria-label')==='Options Expanded'
      && el.querySelector('[data-automation-id="menuItem"][aria-setsize]')
      && (()=>{const r=el.getBoundingClientRect();return Math.abs(r.top-anchor.bottom)<600&&Math.abs(r.left-anchor.left)<600;})());
    if(expanded.length===1)return expanded[0];
    const norm=t=>String(t||'').replaceAll('*',' ').replace(/\s+/g,' ').trim().toLowerCase();
    const label=input.getAttribute('aria-label') || (input.getAttribute('aria-labelledby')||'').split(/\s+/).map(id=>document.getElementById(id)?.textContent||'').join(' ') || input.labels?.[0]?.textContent || '';
    const named=all.filter(el=>label&&norm(el.getAttribute('aria-label'))===norm(label)+' options');
    if(named.length===1)return named[0];
    const fresh=all.filter(el=>!previous.has(el));
    return fresh.length===1?fresh[0]:null;
  },{input:handle,previous:before});
  let popupHandle;
  for(let poll=0;poll<12;poll++){
    popupHandle=await findPopup();
    if(popupHandle.asElement())break;
    await popupHandle.dispose();
    await frame.waitForTimeout(250);
  }
  const popup=popupHandle.asElement();
  if(!popup){
    await popupHandle.dispose();
    if(!searched&&(/^education-/.test(source.input_id) || (queryOnlySource && source.input_id==='source--source'))){
      await handle.press('Control+A');await handle.type(String(want),{delay:40});
      await handle.press('Enter');await frame.waitForTimeout(400);
      if(await committed()){await before.dispose();return want;}
      for(let poll=0;poll<12;poll++){
        const opened=await findPopup();
        const owned=opened.asElement();
        if(owned)await owned.evaluate((el,id)=>el.setAttribute('data-gce-prompt-input',id),source.input_id);
        await opened.dispose();
        if(owned)break;
        await frame.waitForTimeout(250);
      }
      await before.dispose();
      return commitOwnedWorkdayPrompt(handle,frame,want,true);
    }
    await before.dispose();
    return null;
  }
  await before.dispose();
  let selected=false,keyboardSearch=false;
  const choiceBefore=await frame.evaluateHandle(()=>new Set([...document.querySelectorAll('[role="listbox"]')].filter(el=>el.getBoundingClientRect().width>0)));
  const retainSearchOwnership=async()=>{
    for(let poll=0;poll<12;poll++){
      const found=await frame.evaluate(({previous,id})=>{
        const visible=[...document.querySelectorAll('[role="listbox"]')].filter(el=>{const r=el.getBoundingClientRect();return r.width&&r.height;});
        const existing=visible.filter(el=>el.getAttribute('data-gce-source-observed-input')===id||el.getAttribute('data-gce-prompt-input')===id);
        const fresh=visible.filter(el=>!previous.has(el));
        const target=existing.length===1?existing[0]:(fresh.length===1?fresh[0]:null);
        if(!target)return false;
        target.setAttribute('data-gce-prompt-input',id);return true;
      },{previous:choiceBefore,id:source.input_id});
      if(found)return;
      await frame.waitForTimeout(250);
    }
  };
  const sourceToken='source-'+Math.random().toString(36).slice(2);
  await popup.evaluate((el,token)=>el.setAttribute('data-gce-source-owner',token),sourceToken);
  try {
    await popup.evaluate(el=>{el.scrollTop=0;});await frame.waitForTimeout(150);
    for(let step=0;step<20;step++){
      const scan=await popup.evaluate((el,want)=>{
        const norm=t=>String(t||'').replace(/\s+/g,' ').trim().toLowerCase();
        const choices=[...el.querySelectorAll('[data-automation-id="promptOption"]')].filter(node=>node.getBoundingClientRect().width>0);
        const matches=choices.filter(node=>norm(node.getAttribute('data-automation-label')||node.innerText)===norm(want));
        if(matches.length>1)return {ambiguous:true};
        if(matches.length===1){matches[0].setAttribute('data-gce-source-match','true');return {found:true};}
        return {end:el.scrollTop+el.clientHeight>=el.scrollHeight-2};
      },want);
      if(scan.ambiguous)break;
      if(scan.found){
        // Virtual scrolling can replace a row between observation and click.
        // Re-resolve the exact label inside the same owned popup at actuation.
        const escaped=String(want).replace(/[.*+?^${}()|[\]\\]/g,'\\$&');
        const labels=frame.locator(`[data-gce-source-owner="${sourceToken}"] [data-automation-id="promptOption"][data-automation-label="${cssEscape(want)}"]`);
        const option=await labels.count()===1?labels:frame.locator(`[data-gce-source-owner="${sourceToken}"] [data-automation-id="promptOption"]`)
          .filter({hasText:new RegExp('^\\s*'+escaped+'\\s*$','i')});
        if(await option.count()!==1)break;
        // The text node can have pointer-events:none. The public leaf owns
        // that exact option and is the stable interactive action.
        const leaf=frame.locator(`[data-gce-source-owner="${sourceToken}"] [data-automation-id="promptLeafNode"]`).filter({has:frame.locator(`[data-automation-id="promptOption"][data-automation-label="${cssEscape(want)}"]`)});
        const action=await leaf.count()===1?leaf:option;
        const branchRow=await option.evaluate(el=>el.closest('[data-automation-id="promptLeafNode"],[data-automation-id="menuItem"]')?.getAttribute('data-uxi-multiselectlistitem-hassidecharm')==='true');
        if(await leaf.count()===1&&!branchRow){
          const exposed=await popup.evaluate(el=>{
            const r=el.getBoundingClientRect(),x=Math.max(0,r.left)+Math.min(r.width,innerWidth-Math.max(0,r.left))/2;
            const y=Math.max(0,r.top)+Math.min(r.height,innerHeight-Math.max(0,r.top))/2;
            const hit=document.elementFromPoint(x,y);return !!hit&&el.contains(hit);
          });
          if(!exposed)throw Object.assign(new Error('owned prompt is covered'),{code:'control_obscured'});
          const focusedPrompt=await popup.evaluate((el,id)=>document.activeElement?.id===id||el.contains(document.activeElement),source.input_id);
          const readyQuery=await handle.inputValue();
          if(!searched&&readyQuery.trim().toLowerCase()!==String(want).trim().toLowerCase()){
            // Native Workday search: Enter can initiate the result request;
            // the second Enter selects its highlighted leaf. Never count the
            // query itself as a fill, and never perform an unbounded retry.
            const query=source.input_id==='source--source'?String(want).split(/\s+/)[0]:String(want);
            await handle.press('Control+A');await handle.type(query,{delay:40});
            await handle.press('Enter');await frame.waitForTimeout(400);
            if(await committed()){await choiceBefore.dispose();return want;}
            keyboardSearch=true;break;
          }
          const highlighted=await option.evaluate(el=>{
            const row=el.closest('[data-automation-id="menuItem"]'),list=el.closest('[role="listbox"]');
            if(!row||!list)return false;
            const active=list.getAttribute('aria-activedescendant');
            if(active)return row.id===active;
            const selected=[...list.querySelectorAll('[data-automation-id="menuItem"]')].filter(n=>n.getAttribute('aria-selected')==='true'||n.getAttribute('data-automation-selected')==='true');
            return selected.length?selected.length===1&&selected[0]===row:list.querySelector('[data-automation-id="menuItem"]')===row;
          });
          if(highlighted&&focusedPrompt){
            // Enter belongs to the active prompt, which may have moved focus
            // into its result list. ElementHandle.press would refocus the query
            // and restart native search instead of selecting the highlighted row.
            await frame.page().keyboard.press('Enter');
            for(let poll=0;poll<8;poll++){
              if(await committed()){await choiceBefore.dispose();return want;}
              await frame.waitForTimeout(200);
            }
          }
        }
        const inView=await action.evaluate(el=>{
          const r=el.getBoundingClientRect();
          let left=Math.max(0,r.left),right=Math.min(innerWidth,r.right),top=Math.max(0,r.top),bottom=Math.min(innerHeight,r.bottom);
          for(let p=el.parentElement;p;p=p.parentElement){
            const css=getComputedStyle(p),clip=p.getBoundingClientRect();
            if(/auto|scroll|hidden|clip/.test(css.overflowY)){top=Math.max(top,clip.top);bottom=Math.min(bottom,clip.bottom);}
            if(/auto|scroll|hidden|clip/.test(css.overflowX)){left=Math.max(left,clip.left);right=Math.min(right,clip.right);}
          }
          return right>left&&bottom>top;
        });
        if(!inView)await action.scrollIntoViewIfNeeded({timeout:1500});
        // A pointer click blurs the search input before click dispatch. Some
        // Workday prompts clear the uncommitted popup on that blur. Dispatch
        // the exact native leaf action while preserving focus, but only after
        // hit-testing proves the visible row is not covered by another control.
        const activate=()=>action.evaluate((el,{token,want})=>{
          const norm=t=>String(t||'').replace(/\s+/g,' ').trim().toLowerCase();
          const owner=el.closest('[data-gce-source-owner]');
          if(!el.isConnected||!owner||owner.getAttribute('data-gce-source-owner')!==token
              ||el.closest('[aria-disabled="true"],[disabled]'))return false;
          const choices=el.matches('[data-automation-id="promptOption"]')?[el]:[...el.querySelectorAll('[data-automation-id="promptOption"]')];
          if(choices.length!==1||norm(choices[0].getAttribute('data-automation-label')||choices[0].innerText)!==norm(want))return false;
          const r=el.getBoundingClientRect();
          let left=Math.max(0,r.left),right=Math.min(innerWidth,r.right),top=Math.max(0,r.top),bottom=Math.min(innerHeight,r.bottom);
          for(let p=el.parentElement;p;p=p.parentElement){
            const css=getComputedStyle(p),clip=p.getBoundingClientRect();
            if(/auto|scroll|hidden|clip/.test(css.overflowY)){top=Math.max(top,clip.top);bottom=Math.min(bottom,clip.bottom);}
            if(/auto|scroll|hidden|clip/.test(css.overflowX)){left=Math.max(left,clip.left);right=Math.min(right,clip.right);}
          }
          const hit=right>left&&bottom>top?document.elementFromPoint((left+right)/2,(top+bottom)/2):null;
          const row=el.closest('[data-automation-id="menuItem"]');
          const sameRow=row&&hit&&hit.closest('[data-automation-id="menuItem"]')===row
            &&row.querySelectorAll('[data-automation-id="promptOption"]').length===1;
          if(!r.width||!r.height||!hit||(!el.contains(hit)&&!sameRow))return false;
          el.click();return true;
        },{token:sourceToken,want});
        // A virtualized row can finish repainting after scrollIntoView returns.
        // False means no action occurred. Re-observe the same exact owned leaf
        // briefly; click at most once, and only after its hit point is exposed.
        let activated=false;
        for(let poll=0;poll<5&&!activated;poll++){
          if(poll)await frame.waitForTimeout(100);
          activated=await activate();
        }
        if(!activated)throw Object.assign(new Error('owned prompt action is obscured or changed'),{code:'control_obscured'});
        selected=true;break;
      }
      if(scan.end)break;
      await popup.evaluate(el=>{el.scrollTop+=Math.max(40,el.clientHeight);});await frame.waitForTimeout(200);
    }
  } finally {
    await popup.evaluate((el,id)=>{el.setAttribute('data-gce-source-observed-input',id);el.removeAttribute('data-gce-source-owner');},source.input_id).catch(()=>{});
    await popupHandle.dispose();
  }
  if(keyboardSearch){
    await retainSearchOwnership();
    await choiceBefore.dispose();
    const inputs=frame.locator(`[id="${cssEscape(source.input_id)}"]`);
    if(await inputs.count()===1)return commitOwnedWorkdayPrompt(await inputs.elementHandle(),frame,want,true);
    throw Object.assign(new Error('prompt changed after keyboard search'),{code:'stale_field'});
  }
  if(process.env.GCE_DEBUG_SHOTS&&!selected){
    const catalog=await frame.evaluate(()=>[...document.querySelectorAll('[role="listbox"]')].filter(el=>el.getBoundingClientRect().width>0).map(el=>({label:el.getAttribute('aria-label'),tree:el.outerHTML})));
    fs.writeFileSync(path.join(process.env.GCE_DEBUG_SHOTS,'source_catalog_'+Date.now()+'.json'),JSON.stringify(catalog,null,2));
  }
  if(!selected && !searched){
    // Workday search menus can listen to keyboard events rather than input
    // assignment. A category catalog is not the filtered source inventory.
    await handle.press('Control+A');await handle.type(String(want),{delay:45});await handle.press('Enter');
    for(let poll=0;poll<12;poll++){
      const ready=await frame.evaluate(want=>[...document.querySelectorAll('[data-automation-id="promptOption"]')].some(el=>{
        const r=el.getBoundingClientRect();return r.width&&r.height&&(el.getAttribute('data-automation-label')||el.innerText||'').trim().toLowerCase()===String(want).trim().toLowerCase();
      }),want);
      if(ready)break;
      await frame.waitForTimeout(250);
    }
    await retainSearchOwnership();
    const inputs=frame.locator(`[id="${cssEscape(source.input_id)}"]`);
    if(await inputs.count()===1){await choiceBefore.dispose();return commitOwnedWorkdayPrompt(await inputs.elementHandle(),frame,want,true);}
  }
  if(!selected){await choiceBefore.dispose();return null;} // Query-only sources retain the existing keyboard path.
  for(let poll=0;poll<5;poll++){
    if(await committed()){await choiceBefore.dispose();await frame.page().keyboard.press('Escape').catch(()=>{});return want;}
    await frame.waitForTimeout(200);
  }
  let branch=null;
  for(let poll=0;poll<12;poll++){
    if(await committed()){await choiceBefore.dispose();return want;}
    const branchHandle=await frame.evaluateHandle(({id,want,previous})=>{
      const vis=el=>{const r=el.getBoundingClientRect();return r.width&&r.height&&getComputedStyle(el).visibility!=='hidden';};
      const lists=[...document.querySelectorAll('[role="listbox"]')].filter(el=>vis(el)
        &&el.getAttribute('aria-label')!=='items selected'&&el.querySelector('[data-automation-id="promptOption"]')
        &&(el.getAttribute('data-gce-source-observed-input')===id||!previous.has(el)));
      if(lists.length!==1)return null;
      const popup=lists[0];
      const labels=[...popup.querySelectorAll('[data-automation-id="promptOption"]')].map(el=>(el.getAttribute('data-automation-label')||el.innerText||'').trim());
      if(labels.some(label=>label.toLowerCase()===String(want).toLowerCase()))return null;
      return popup;
    },{id:source.input_id,want,previous:choiceBefore});
    const branchPopup=branchHandle.asElement();
    if(branchPopup){
      const labels=[],selectable=new Set(),declaredCounts=new Set();let endStable=0;
      await branchPopup.evaluate(el=>{el.scrollTop=0;});
      for(let step=0;step<20;step++){
        const scan=await branchPopup.evaluate(el=>({
          labels:[...el.querySelectorAll('[data-automation-id="promptOption"]')].map(n=>(n.getAttribute('data-automation-label')||n.innerText||'').trim()).filter(Boolean),
          selectable:[...el.querySelectorAll('[data-automation-id="promptOption"]')]
            .filter(n=>!n.closest('[aria-disabled="true"],[disabled],[data-uxi-multiselectlistitem-hassidecharm="true"]'))
            .map(n=>(n.getAttribute('data-automation-label')||n.innerText||'').trim()).filter(Boolean),
          declared:[...el.querySelectorAll('[data-automation-id="menuItem"][aria-setsize]')].map(n=>Number(n.getAttribute('aria-setsize'))||0),
          end:el.scrollTop+el.clientHeight>=el.scrollHeight-2
        }));
        const priorSize=labels.length;
        for(const label of scan.labels)if(!labels.includes(label))labels.push(label);
        for(const label of scan.selectable)selectable.add(label);
        for(const count of scan.declared)if(count)declaredCounts.add(count);
        endStable=scan.end&&priorSize===labels.length?endStable+1:0;
        if(endStable>=1&&declaredCounts.size===1&&declaredCounts.has(labels.length)){
          await branchPopup.evaluate((el,id)=>{el.setAttribute('data-gce-source-branch-input',id);el.setAttribute('data-gce-prompt-input',id);},source.input_id);
          branch={source_navigation:true,options:labels,selectable_options:labels.filter(label=>selectable.has(label)),complete:true};break;
        }
        await branchPopup.evaluate(el=>{el.scrollTop+=Math.max(40,el.clientHeight);});
        await frame.waitForTimeout(200);
      }
    }
    await branchHandle.dispose();
    if(branchPopup)break;
    await frame.waitForTimeout(250);
  }
  await choiceBefore.dispose();
  if(branch){if(await handle.inputValue())await handle.fill('');return branch;}
  if(process.env.GCE_DEBUG_SHOTS){
    const stem=path.join(process.env.GCE_DEBUG_SHOTS,'source_after_choice_'+Date.now());
    const observation=await handle.evaluate(el=>{
      const parents=[];for(let p=el;p&&parents.length<7;p=p.parentElement){
        parents.push({tag:p.tagName,automation:p.getAttribute('data-automation-id'),role:p.getAttribute('role'),
          selected:[...p.querySelectorAll('[data-automation-id="selectedItemList"],[data-automation-id="selectedItem"]')].map(n=>({automation:n.getAttribute('data-automation-id'),label:n.getAttribute('data-automation-label'),text:n.innerText,aria:n.getAttribute('aria-label')}))});
        if(p.matches('[data-automation-id^="formField-"]'))break;
      }return parents;
    });
    const menus=await frame.evaluate(()=>[...document.querySelectorAll('[role="listbox"]')].filter(el=>el.getBoundingClientRect().width>0).map(el=>({label:el.getAttribute('aria-label'),tree:el.outerHTML})));
    fs.writeFileSync(stem+'.json',JSON.stringify({observation,menus},null,2));
    await frame.page().screenshot({path:stem+'.png'}).catch(()=>{});
  }
  throw Object.assign(new Error('owned source choice did not commit'),{code:'commit_failed'});
}

async function verifyPlainTextCommit(handle, want) {
  const committed = await handle.evaluate((el, expected) =>
    el.isConnected && String(el.value) === expected, String(want)).catch(() => false);
  if (!committed) throw Object.assign(new Error('owned text value did not read back after input handlers'), {code:'commit_failed'});
  return want;
}

async function commitTypeahead(handle, frame, want) {
  if (!want) return want;
  const sourceChoice=await commitOwnedWorkdayPrompt(handle,frame,want);
  if(sourceChoice!==null)return sourceChoice;
  const inDialog = await handle.evaluate((el) => !!el.closest('[role="dialog"], dialog')).catch(() => false);
  // Snapshot the listboxes ALREADY visible BEFORE we touch anything: their
  // options belong to a neighbour control and must never match below. This
  // MUST precede the Escape press — ElementHandle.press focuses the element
  // first, and focus is what opens this field's OWN popup (GE wire()).
  const beforeListboxes = await frame.evaluate(() => {
    const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
    try { return [...document.querySelectorAll('[role="listbox"]')].filter(vis).map((lb) => lb.id || '').filter(Boolean); }
    catch { return []; }
  }).catch(() => []);
  // Dismiss any popup left open by a previous control: its options sit in
  // the same proximity window and would shadow this field's own list. Escape
  // closes Workday sign-in dialogs, so never send it from a dialog textbox.
  if (!inDialog) await handle.press('Escape').catch(() => {});
  let scan = await typeaheadScan(handle, beforeListboxes);
  if (!(scan.options || []).length) {
    // W23g (GE live, f10): a multiselect whose answer is ALREADY committed
    // (chip/pill from an earlier run) shows no popup — scanning found zero
    // options, the fill then opened GE's suggestion popup whose filtered
    // list missed the exact text and the field died option_not_found.
    // Ask the state probe first: a rendered chip or selected option IS the
    // committed answer; nothing to type, nothing to click.
    const committed = await typeaheadState(handle, want);
    if (committed.chip || committed.selected) return want;
    // The popup may hydrate after the fill; poll instead of one blind wait.
    for (let i = 0; i < 2 && !(scan.options || []).length; i++) {
      await frame.waitForTimeout(300);
      scan = await typeaheadScan(handle, beforeListboxes);
    }
  }
  if (!(scan.options || []).length) {
    await handle.click({ timeout: 1500 });
    for (let i = 0; i < 4 && !(scan.options || []).length; i++) {
      await frame.waitForTimeout(350);
      scan = await typeaheadScan(handle, beforeListboxes);
    }
  }
  let labels = [];
  let matched = null;
  let typed = false;
  if (!(scan.options || []).length) {
    // Plain textbox (no popup on click): fill, then give a popup that only
    // opens once the field has text one short chance before settling.
    // Some Workday sign-in dialogs dismiss on a synthetic fill event but keep
    // keystroke input in their controlled field. Type only on the established
    // plain-text path; typeahead controls still use their commit flow below.
    await handle.click({ timeout: 1500 });
    await handle.press('Control+A').catch(() => {});
    await handle.type(want).catch(() => {});
    typed = true;
    for (let i = 0; i < 2 && !(scan.options || []).length; i++) {
      await frame.waitForTimeout(300);
      scan = await typeaheadScan(handle, beforeListboxes);
    }
    if (!(scan.options || []).length) return await verifyPlainTextCommit(handle, want);
    labels = (scan.options || []).map((o) => o.text);
    matched = pickTypeaheadOption(labels, want);
    if (!matched) return await verifyPlainTextCommit(handle, want); // unrelated popup never supplies the value
  } else {
    labels = (scan.options || []).map((o) => o.text);
    matched = pickTypeaheadOption(labels, want);
  }
  if (!matched) {
    // One reopen retry: the visible list may belong to a neighbouring control.
    await handle.press('Escape').catch(() => {});
    await handle.click({ timeout: 1500 });
    await frame.waitForTimeout(500);
    scan = await typeaheadScan(handle, beforeListboxes);
    labels = (scan.options || []).map((o) => o.text);
    matched = pickTypeaheadOption(labels, want);
  }
  // Keyboard-first commit (Pax8 live 2026-10-17, agent-browser verified):
  // typing a query + Enter commits a filtered match (LinkedIn) that the
  // UNFILTERED inventory never lists, while pointer-clicking this widget's
  // visible rows does not commit. Runs for matched AND unmatched want —
  // only chip/selected hard evidence returns. Anything else falls through
  // to the click paths below (matched) or the option_not_found throw
  // (!matched). The committed check comes first: on an already-answered
  // field nothing is typed or clicked (GE clears a committed pill's form
  // value on empty-input events, live-verified 2026-10-03).
  {
    const kwant = String(matched || want || '');
    if (kwant) {
      const already = await typeaheadState(handle, kwant);
      const alreadySel = (scan.options || []).some((o) => o.text === kwant && o.selected);
      if (alreadySel || already.chip || already.selected) {
        await handle.press('Escape').catch(() => {});
        return kwant;
      }
      // Pax8 live (2026-10-17): typing the full two-token label ("Job
      // Board") + Enter never commits, while a single token ("link",
      // "LinkedIn") does — the widget's filter chokes on the space.
      // Type the first token only; verification below stays strict, so a
      // wrong highlight can never pass. The full-text typed dance further
      // below remains the fallback.
      const kquery = kwant.includes(' ') ? kwant.split(/\s+/)[0] : kwant;
      // GCE_DEBUG_SHOTS is an ABSOLUTE directory (the node child runs with
      // cwd=src/document-processor, so relative paths land in the wrong place).
      const kshot = async (tag) => {
        try {
          const dir = process.env.GCE_DEBUG_SHOTS || '';
          if (dir) await frame.page().screenshot({ path: `${dir}/kb_${tag}.png` });
        } catch {}
      };
      await handle.fill('').catch(() => {});
      await handle.type(kquery, { delay: 40 }).catch(() => {});
      await frame.waitForTimeout(700);
      await kshot('typed');
      await handle.press('Enter').catch(() => {});
      await frame.waitForTimeout(600);
      await kshot('entered');
      let kst = await typeaheadState(handle, kwant);
      let kok = kst.chip || kst.selected;
      for (let i = 0; i < 3 && !kok; i++) {
        await frame.waitForTimeout(300);
        kst = await typeaheadState(handle, kwant);
        kok = kst.chip || kst.selected;
      }
      if (kok) {
        await handle.press('Escape').catch(() => {});
        return kwant;
      }
      // Unverified: restore the pre-attempt state (empty search box, popup
      // open with the unfiltered list) so the click paths below start clean.
      // Nothing is committed at this point — verified above — so clearing
      // cannot destroy a value.
      await handle.fill('').catch(() => {});
      await handle.press('Escape').catch(() => {});
      await handle.click({ timeout: 1500 });
      await frame.waitForTimeout(500);
      scan = await typeaheadScan(handle, beforeListboxes);
      labels = (scan.options || []).map((o) => o.text);
      // Never blank a good match: an empty rescan (popup still reopening)
      // must not destroy the option the click paths below were going to use.
      if (matched && labels.length) matched = pickTypeaheadOption(labels, want) || matched;
    }
  }
  if (!matched) {
    await handle.press('Escape').catch(() => {});
    const e = new Error(`typeahead option not available: ${want}`);
    e.code = 'option_not_found';
    // W23g: carry what the popup actually offered so the tape explains the
    // miss (the combobox path already does this).
    e.details = { options: (labels || []).slice(0, 30), value: String(want ?? '').slice(0, 120) };
    throw e;
  }
  const norm = (s) => String(s || '').toLowerCase().replace(/\s+/g, ' ').trim();
  const pre = await typeaheadState(handle, matched);
  const preSelected = scan.options.some((o) => o.text === matched && o.selected);
  // NOTE: the input's text NEVER proves a commit — a single-answer live run
  // (2026-10-03) showed GE closing the popup with the typed text still in a
  // clean input and an EMPTY form value (Save flagged the field invalid).
  // Only a rendered pill or a checked toggle is hard evidence.
  // Already committed: never re-click — re-clicking a selected chip toggles
  // the answer off (GE behavior), destroying a good value. Do NOT clear the
  // search input either: an empty input event on GE's multiselect clears the
  // committed pill's form value (live-verified 2026-10-03 — Save then flags
  // the field invalid). Leftover typed text is harmless; the page eats it.
  if (preSelected || pre.chip || pre.selected) {
    await handle.press('Escape').catch(() => {});
    return matched;
  }
  // The option is ALREADY offered without typing. A select-one popup (Workday
  // "How Did You Hear About Us?", Allstate live 2026-10-05) closes on the
  // input events of the fill('')+type dance, leaving zero clickable rows and
  // a false option_not_found for an answer the user had already given. Click
  // the visible option directly; only an UNVERIFIED commit falls through to
  // the typed gesture below (GE filtering typeaheads keep that path).
  if (!typed) {
    const inputBefore = String(pre.input || '');
    let directClicked = false;
    try {
      const opts = await frame.locator('[role="option"]:visible').all();
      for (const h of opts) {
        const t = normText(await h.innerText().catch(() => ''));
        if (norm(t) === norm(matched)) {
          await h.click({ timeout: 1500 });
          directClicked = true;
          break;
        }
      }
    } catch { directClicked = false; }
    if (!directClicked) {
      directClicked = await handle.evaluate((_el, label) => {
        const nm = (s) => String(s == null ? '' : s).replace(/\s+/g, ' ').trim().toLowerCase();
        const found = [];
        const walk = (root) => {
          let els = [];
          try { els = [...root.querySelectorAll('[role="option"]')]; } catch { return; }
          for (const el of els) if (nm(el.innerText || el.textContent) === label) found.push(el);
          let all = [];
          try { all = [...root.querySelectorAll('*')]; } catch { return; }
          for (const e of all) if (e.shadowRoot) walk(e.shadowRoot);
        };
        walk(document);
        const el = found.find((e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; });
        if (!el) return false;
        try { el.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true })); } catch {}
        el.click();
        return true;
      }, norm(matched)).catch(() => false);
    }
    if (directClicked) {
      let st = await typeaheadState(handle, matched);
      // Input text counts as evidence here ONLY because nothing was typed in
      // this call: the widget itself must have written the label, and a
      // pre-existing echo is excluded via inputBefore (GE's typed text with
      // an empty form value can never pass this branch).
      let ok = st.chip || st.selected || (!!st.input && st.input !== inputBefore && norm(st.input) === norm(matched));
      for (let i = 0; i < 3 && !ok; i++) {
        await frame.waitForTimeout(300);
        st = await typeaheadState(handle, matched);
        ok = st.chip || st.selected || (!!st.input && st.input !== inputBefore && norm(st.input) === norm(matched));
      }
      if (!ok) ok = await typeaheadReopenVerify(handle, frame, matched);
      if (ok) {
        await handle.press('Escape').catch(() => {});
        return matched;
      }
    }
  }
  // Verified gesture (live bisect 2026-10-03, probe_ge_howheard3 U2 vs U3):
  // fill('') + real keystrokes, then a TEXT-ONLY option click. Any Playwright
  // locator query against the option's inner radio/checkbox made BEFORE that
  // click makes GE's commit silently no-op on an identical DOM (U3/T_diag fail
  // vs U2 pass), so no toggle probes happen up front — only via in-page JS
  // after a failed commit, below.
  await handle.fill('').catch(() => {});
  // handle is an ElementHandle: pressSequentially() does not exist there
  // (the old leaf-check's call threw and was silently swallowed by its
  // try/catch, so GE never got typed keystrokes at all). Type the REAL option
  // text, not the operator's raw answer: substring-filtering typeaheads drop
  // options that don't literally match the typed prefix, and this mirrors the
  // exact gesture verified in the live bisect (probe_ge_howheard3 U2).
  await handle.type(matched, { delay: 40 }).catch(() => {});
  await frame.waitForTimeout(700);
  scan = await typeaheadScan(handle);
  labels = (scan.options || []).map((o) => o.text);
  const rematched = pickTypeaheadOption(labels, want);
  if (rematched) matched = rematched;
  let clicked = false;
  // W23g (GE live :51, operator-observed): suggestion rows can sit below the
  // popup's visible window (inner scroll) — the pointer click misses. Try
  // the keyboard commit first: ArrowDown highlights the first (already
  // text-filtered) suggestion, Enter commits. The chip/selected verify below
  // decides; on failure the pointer path still runs unchanged.
  try {
    await handle.press('ArrowDown').catch(() => {});
    await frame.waitForTimeout(150);
    await handle.press('Enter').catch(() => {});
    await frame.waitForTimeout(600);
    const stK = await typeaheadState(handle, matched);
    if (stK.chip || stK.selected) clicked = true;
  } catch { /* fall through to the pointer path */ }
  if (!clicked) {
    try {
      // Text-only click (see the verified-gesture note above): locating or
      // clicking inner radios here was the exact regression — never
      // reintroduce a toggle query between finding the option and clicking it.
      const opts = await frame.locator('[role="option"]:visible').all();
    for (const h of opts) {
      const t = normText(await h.innerText().catch(() => ''));
      if (norm(t) === norm(matched)) {
        await h.click({ timeout: 1500 });
        clicked = true;
        break;
      }
    }
    } catch (err) { /* fall through to the deep click below */ }
  }
  if (!clicked) {
    clicked = await handle.evaluate((_el, label) => {
      const norm = (s) => String(s == null ? '' : s).replace(/\s+/g, ' ').trim();
      const found = [];
      const walk = (root) => {
        let els = [];
        try { els = [...root.querySelectorAll('[role="option"]')]; } catch { return; }
        for (const el of els) if (norm(el.innerText || el.textContent).toLowerCase() === label) found.push(el);
        let all = [];
        try { all = [...root.querySelectorAll('*')]; } catch { return; }
        for (const e of all) if (e.shadowRoot) walk(e.shadowRoot);
      };
      walk(document);
      const el = found.find((e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; });
      if (!el) return false;
      try { el.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true })); } catch {}
      el.click();
      return true;
    }, norm(matched));
  }
  if (!clicked) {
    await handle.press('Escape').catch(() => {});
    const e = new Error(`typeahead option not clickable: ${matched}`);
    e.code = 'option_not_found';
    // Carry what the popup offered so the mismatch card shows the REAL
    // options instead of an empty set (the combobox path already does this).
    e.details = { options: (labels || []).slice(0, 30), value: String(want ?? '').slice(0, 120) };
    throw e;
  }
  // Committed only with hard evidence: a rendered pill or a checked toggle.
  // The input's text and popup visibility are diagnostics, never proof (GE
  // shows the typed label with an empty form value after a missed select).
  const isSet = (st) => st.chip || st.selected;
  const pollState = async () => {
    let st = await typeaheadState(handle, matched);
    let ok = isSet(st);
    for (let i = 0; i < 4 && !ok; i++) {
      await frame.waitForTimeout(300);
      st = await typeaheadState(handle, matched);
      ok = isSet(st);
    }
    return [st, ok];
  };
  let [post, committed] = await pollState();
  if (!committed) {
    // Last resort: actuate the option's inner toggle from in-page JS — safe,
    // because locator-based toggle queries before the click are what broke
    // GE's commit (live bisect evidence, probe_ge_howheard3 U3).
    const jsToggled = await handle.evaluate((_el, label) => {
      const nm = (s) => String(s == null ? '' : s).replace(/\s+/g, ' ').trim();
      const wantT = nm(label).toLowerCase();
      const found = [];
      const walk = (root) => {
        let els = [];
        try { els = [...root.querySelectorAll('[role="option"]')]; } catch { return; }
        for (const el of els) if (nm(el.innerText || el.textContent).toLowerCase() === wantT) found.push(el);
        let all = [];
        try { all = [...root.querySelectorAll('*')]; } catch { return; }
        for (const e of all) if (e.shadowRoot) walk(e.shadowRoot);
      };
      walk(document);
      const el = found.find((e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; });
      const tog = el && el.querySelector('input[type="radio"], input[type="checkbox"]');
      if (!tog) return false;
      try { tog.click(); } catch { return false; }
      return true;
    }, norm(matched));
    if (jsToggled) [post, committed] = await pollState();
  }
  if (!committed && await typeaheadReopenVerify(handle, frame, matched)) {
    committed = true;
  }
  if (!committed) {
    await handle.press('Escape').catch(() => {});
    const e = new Error(`typeahead value did not commit: ${want} -> ${matched}`);
    e.code = 'commit_failed';
    throw e;
  }
  return matched;
}
async function answerTextarea(handle, frame, value) {
  await handle.fill(String(value ?? ''));
  return await verifyPlainTextCommit(handle, String(value ?? ''));
}
async function answerSelect(handle, frame, value, raw) {
  const want = String(value ?? '').trim().toLowerCase();
  const options = await handle.$$('option');
  let matched = null;
  for (const o of options) {
    const label = ((await o.innerText().catch(() => '')) || '').trim();
    const val = (await o.getAttribute('value').catch(() => '')) || '';
    if (label.toLowerCase() === want || val.toLowerCase() === want) { matched = val || label; break; }
  }
  if (matched === null) {
    for (const o of options) {
      const label = ((await o.innerText().catch(() => '')) || '').trim();
      if (label.toLowerCase().includes(want) && want) { matched = (await o.getAttribute('value').catch(() => '')) || label; break; }
    }
  }
  if (matched === null) {
    const e = new Error(`option not available: ${value}`);
    e.code = 'option_not_found';
    throw e;
  }
  await handle.selectOption(matched);
  return matched;
}
async function answerRadio(handle, frame, value, raw, s) {
  const want = String(value ?? '').trim().toLowerCase();
  // Resolve only within the source question. A nameless radio used to fall
  // back to every radio in the frame and select another question's No.
  const groupHandle = await handle.evaluateHandle(el =>
    el.closest('fieldset, [role="radiogroup"], [data-automation-id^="formField-"]'));
  const group = groupHandle.asElement();
  let candidates = [];
  if (group) candidates = await group.$$('input[type="radio"], [role="radio"]');
  else if (raw.name) {
    const all = await frame.$$('input[type="radio"], [role="radio"]');
    for (const candidate of all) {
      const same = await candidate.evaluate((el, name) => (el.getAttribute('name') || '') === name, raw.name);
      if (same) candidates.push(candidate);
    }
  } else candidates = [handle];
  const matches = [];
  for (const c of candidates) {
    const nativeVisible = await c.isVisible();
    const labelHandle = await c.evaluateHandle(el => el.labels?.[0] || el.closest('label'));
    const labelWidget = labelHandle.asElement();
    const labelVisible = labelWidget && await labelWidget.isVisible();
    if ((!nativeVisible && !labelVisible) || await c.isDisabled()) continue;
    const info = await c.evaluate(el => ({
      label: (el.labels?.[0]?.innerText || el.getAttribute('aria-label') || el.closest('label')?.innerText || el.innerText || '').trim(),
      value: el.getAttribute('value') || '',
    }));
    // Exact choice semantics: 'No' must never match 'Notifications'.
    if (want && [info.label, info.value].some(v => v.trim().toLowerCase() === want)) {
      matches.push({handle:c, labelWidget, labelVisible, nativeVisible, ...info});
    }
  }
  if (matches.length === 1) {
    const target = matches[0];
    const already = await target.handle.evaluate(el => el.checked === true || el.getAttribute('aria-checked') === 'true');
    if (!already) {
      if (target.labelWidget && target.labelVisible) await target.labelWidget.click({timeout:1500});
      else await target.handle.check({ timeout: 1500 }).catch(() => target.handle.click({ timeout: 1500 }));
    }
    const checked = await target.handle.evaluate(el => el.checked === true || el.getAttribute('aria-checked') === 'true');
    if (checked) return target.label || target.value;
    const e = new Error('radio selection did not read back');
    e.code = 'commit_failed';
    throw e;
  }
  const e = new Error(`radio option not available: ${value}`);
  e.code = 'option_not_found';
  throw e;
}
async function answerCheckbox(handle, frame, value, raw) {
  const truthy = ['true', 'yes', '1', 'checked', 'on'];
  const falsy = ['false', 'no', '0', 'unchecked', 'off', ''];
  const v = String(value ?? '').trim().toLowerCase();
  const want = truthy.includes(v) ? true : falsy.includes(v) ? false : null;
  if (want === null) {
    const e = new Error(`checkbox needs a boolean-like value, got: ${value}`);
    e.code = 'invalid_value';
    throw e;
  }
  const isChecked = await handle.isChecked().catch(() => false);
  if (isChecked !== want) {
    try {
      if (want) await handle.check({ timeout: 1500 });
      else await handle.uncheck({ timeout: 1500 });
    } catch {
      try { await handle.click({ timeout: 1500 }); } catch { /* widget below */ }
    }
    let now = await handle.isChecked().catch(() => false);
    if (now !== want) {
      // Hidden native input with a styled widget (Ashby custom checkboxes):
      // actuate the label/sibling widget instead of the display:none input.
      const widgets = [
        'xpath=ancestor::label[1]',
        'xpath=following-sibling::*[@role="checkbox" or @role="radio"]',
        'xpath=preceding-sibling::*[@role="checkbox" or @role="radio"]',
        'xpath=following-sibling::span',
      ];
      for (const sel of widgets) {
        try {
          const w = await handle.$(sel);
          if (w) { await rejectNativeSubmitFieldTrigger(w); await w.click({ timeout: 1500 }); }
        } catch { /* try the next widget */ }
        now = await handle.isChecked().catch(() => false);
        if (now === want) break;
      }
      if (now !== want) {
        // Last resort: actuate the wrapping label, then set the native
        // state + dispatch the events a controlled form listens for.
        try {
          await handle.evaluate((el, wantNow) => {
            const lab = el.closest('label');
            if (lab) lab.click();
            if (el.checked !== wantNow) {
              el.checked = wantNow;
              el.dispatchEvent(new Event('change', { bubbles: true }));
              el.dispatchEvent(new Event('input', { bubbles: true }));
            }
            return el.checked;
          }, want);
        } catch { /* fall through to the honest failure below */ }
        now = await handle.isChecked().catch(() => false);
      }
      if (now !== want) {
        const e = new Error(`checkbox could not be set to ${want}`);
        e.code = 'invalid_value';
        throw e;
      }
    }
  }
  return want;
}
async function rejectNativeSubmitFieldTrigger(handle) {
  const submits = await handle.evaluate(el => {
    const candidates = [el, el.closest('button,input[type="submit"],input[type="image"]'),
      ...el.querySelectorAll('button,input[type="submit"],input[type="image"]')].filter(Boolean);
    return candidates.some(node => node.form && ['submit','image'].includes(String(node.type || '').toLowerCase()));
  });
  if (submits) {
    const error = new Error('a field operation cannot activate a native submit control');
    error.code = 'submit_not_allowed';
    throw error;
  }
}

async function answerCombobox(handle, frame, value, s) {
  const norm = t => String(t || '').replace(/\s+/g, ' ').trim().toLowerCase();
  const want = norm(value);
  const host = new URL(s.page.url()).hostname;
  const exactWorkday = /\.myworkdayjobs\.com$/i.test(host)
    || (host === '127.0.0.1' && await s.page.evaluate(() => document.documentElement.dataset.ats === 'workday-fixture'));
  const selected = async label => handle.evaluate((el, args) => {
    const n = t => String(t || '').replace(/\s+/g, ' ').trim().toLowerCase();
    const text = n(el.innerText), aria = n(el.getAttribute('aria-label')).replace(/\s+required$/, '');
    return args.exact ? (text === n(args.label) || aria === n(args.label))
      : (text.includes(n(args.label)) || aria.includes(n(args.label)));
  }, { label, exact: exactWorkday }).catch(() => false);
  if (want && await selected(value)) return String(value);
  await rejectNativeSubmitFieldTrigger(handle);
  const original = await handle.evaluate(el => (el.innerText || '').replace(/\s+/g, ' ').trim());
  const token = crypto.randomUUID();
  const before = await frame.evaluateHandle(() => new Set([...document.querySelectorAll('[role="listbox"]')]
    .filter(el => { const r = el.getBoundingClientRect(); return r.width && r.height; })));
  const read = async () => frame.evaluate(({ trigger, prior, scope }) => {
    const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
    const lists = [...document.querySelectorAll('[role="listbox"]')].filter(visible);
    const id = trigger.getAttribute('aria-controls') || trigger.getAttribute('aria-owns') || '';
    let owner = null;
    if (id) {
      const matches = lists.filter(el => el.id === id);
      if (matches.length === 1) owner = matches[0];
    } else {
      const fresh = lists.filter(el => !prior.has(el));
      if (fresh.length === 1) owner = fresh[0];
      else if (fresh.length > 1) {
        const a = trigger.getBoundingClientRect();
        const ranked = fresh.map(el => { const r = el.getBoundingClientRect(); return { el,
          distance: Math.max(0, r.left-a.right, a.left-r.right) + Math.min(Math.abs(r.top-a.bottom), Math.abs(r.bottom-a.top)) };
        }).sort((a,b) => a.distance-b.distance);
        if (ranked[0].distance <= 600 && ranked[1].distance-ranked[0].distance > 50) owner=ranked[0].el;
      }
    }
    if (!owner) return { options: [], complete: false };
    owner.setAttribute('data-gce-choice-scope', scope);
    let nodes = [...owner.querySelectorAll('[role="option"]')];
    if (!nodes.length) nodes = [...owner.querySelectorAll('li')];
    nodes = nodes.filter(el => visible(el) && !el.disabled && el.getAttribute('aria-disabled') !== 'true');
    const options = nodes.map(el => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim()).filter(Boolean);
    const declared = Math.max(0, ...nodes.map(el => Number(el.getAttribute('aria-setsize')) || 0));
    return { options: options.slice(0, 400), complete: options.length > 0 && options.length <= 400
      && (!declared || declared <= nodes.length) && owner.scrollHeight <= owner.clientHeight+1
      && owner.getAttribute('aria-busy') !== 'true' };
  }, { trigger: handle, prior: before, scope: token });
  const fail = code => { const error = new Error('owned combobox choice could not be verified'); error.code = code; throw error; };
  try {
    let info = await read();
    if (!info.options.length) {
      try { await handle.click({ timeout: 1500 }); } catch { fail('control_obscured'); }
      await frame.waitForTimeout(300);
      info = await read();
    }
    for (let i=0; i<3 && !info.options.length; i++) { await frame.waitForTimeout(300); info=await read(); }
    let hits = info.options.filter(label => norm(label) === want);
    if (!hits.length && !exactWorkday && !['yes','no'].includes(want)) hits=info.options.filter(label => norm(label).includes(want));
    if (hits.length !== 1) fail('option_not_found');
    const matched = hits[0];
    const root = frame.locator(`[data-gce-choice-scope="${token}"]`);
    const escaped = matched.replace(/[.*+?^${}()|[\]\\]/g, '\\$&').replace(/\s+/g, '\\s+');
    const exactText = new RegExp(`^\\s*${escaped}\\s*$`, 'i');
    let choice = root.locator('[role="option"]:visible:not([aria-disabled="true"]):not([disabled])').filter({hasText: exactText});
    if (!(await choice.count())) choice=root.locator('li:visible:not([aria-disabled="true"]):not([disabled])').filter({hasText: exactText});
    if (await choice.count() !== 1) fail('option_not_found');
    // Pointer/DOM selection targets the exact owned option first. Never commit
    // an ambiguous keyboard prefix ("U" can select Uruguay before the US).
    await choice.click({ timeout: 1500 }).catch(() => {});
    await frame.waitForTimeout(250);
    if (!(await selected(matched))) {
      await root.evaluate((owner, label) => {
        const n = t => String(t || '').replace(/\s+/g,' ').trim().toLowerCase();
        const nodes=[...owner.querySelectorAll('[role="option"],li')].filter(el => {
          const r=el.getBoundingClientRect(); return r.width && r.height && n(el.innerText)===n(label)
            && !el.disabled && el.getAttribute('aria-disabled')!=='true';
        });
        if(nodes.length===1) nodes[0].click();
      }, matched).catch(() => {});
      await frame.waitForTimeout(250);
    }
    if (!(await selected(matched)) && info.complete
        && info.options.filter(label => norm(label).startsWith(norm(matched.charAt(0)))).length === 1) {
      // Keyboard-only widgets require an owned, exact active-option proof
      // BEFORE Enter, with focus still in this popup/trigger.
      await root.focus().catch(() => {});
      await s.page.keyboard.press(matched.charAt(0));
      await frame.waitForTimeout(150);
      if (!(await selected(matched))) {
        const exactActive = await root.evaluate((owner, args) => {
          const active=document.activeElement;
          if (!owner.contains(active) && active!==args.trigger) return false;
          if (active.form && active.matches('input,textarea,select,button[type="submit"],button:not([type])')) return false;
          const id=active.getAttribute('aria-activedescendant') || owner.getAttribute('aria-activedescendant')
            || args.trigger.getAttribute('aria-activedescendant');
          const option=id ? document.getElementById(id) : active.closest('[role="option"]');
          return !!(option && owner.contains(option) && (option.innerText || '').replace(/\s+/g,' ').trim().toLowerCase()
            === String(args.label).replace(/\s+/g,' ').trim().toLowerCase());
        }, {label: matched, trigger: handle}).catch(() => false);
        if (exactActive) { await s.page.keyboard.press('Enter'); await frame.waitForTimeout(250); }
      }
    }
    if (!(await selected(matched))) {
      const current=await handle.evaluate(el => (el.innerText || '').replace(/\s+/g,' ').trim()).catch(() => null);
      if (current===null || (norm(current)!==norm(original) && !/^(select|choose|please select)/i.test(current))) fail('actuation_changed_value');
      fail('option_not_found');
    }
    try { await root.waitFor({state:'hidden', timeout:1000}); }
    catch { fail('popup_dismissal_unverified'); }
    return matched;
  } finally {
    await frame.evaluate(scope => document.querySelectorAll('[data-gce-choice-scope]').forEach(el => {
      if(el.getAttribute('data-gce-choice-scope')===scope) el.removeAttribute('data-gce-choice-scope');
    }), token).catch(() => {});
    await before.dispose().catch(() => {});
  }
}
async function answerToggle(handle, frame, value, raw) {
  return answerCheckbox(handle, frame, value, raw);
}
async function answerButtonGroup(handle, frame, value, s, raw) {
  // Button groups behave like radios: find the sibling button with matching text.
  const want = String(value ?? '').trim().toLowerCase();
  const clicked = await frame.evaluate((wantText) => {
    const btns = [...document.querySelectorAll('button, [role="button"]')];
    const target = btns.find((b) => (b.innerText || '').replace(/\s+/g, ' ').trim().toLowerCase() === wantText);
    if (!target) return null;
    target.click();
    return (target.innerText || '').trim();
  }, want);
  if (!clicked) {
    const e = new Error(`button-group option not available: ${value}`);
    e.code = 'option_not_found';
    throw e;
  }
  return clicked;
}

function requireWorkdayOwnerTarget(s, frame, raw, expectedUrl) {
  if (!expectedUrl) return;
  if (raw.active_dialog || !matchesWorkdayOwnerApplication(expectedUrl, s.page.url(), raw.frame, frame === s.page.mainFrame()))
    throw Object.assign(new Error('owner facts require the exact owned Workday application page'), {code: 'workday_owner_scope'});
}

async function toolAnswerField(params) {
  const s = requireSession();
  const fieldId = String(params.field_id || '');
  const value = params.value;
  const { handle, frame, raw } = await resolveControl(s, fieldId);
  requireWorkdayOwnerTarget(s, frame, raw, params.workday_target_url);
  if (raw.disabled || raw.readonly) {
    const e = new Error(`field ${fieldId} is not editable`);
    e.code = 'field_disabled';
    throw e;
  }
  if (raw.control === 'button') {
    const e = new Error(`field ${fieldId} is a button; use the click tool`);
    e.code = 'invalid_value';
    throw e;
  }
  if (raw.control === 'file_upload') {
    const e = new Error(`field ${fieldId} is a file upload; use the upload tool`);
    e.code = 'invalid_value';
    throw e;
  }
  if(params.source_reset===true){
    const allowed=await handle.evaluate(el=>/(^|\.)myworkdayjobs\.com$/i.test(location.hostname)||(location.hostname==='127.0.0.1'&&document.title.startsWith('Workday')));
    const source=await handle.evaluate(el=>el.id==='source--source'&&!!el.closest('[data-automation-id="multiSelectContainer"]'));
    if(!allowed||!source||raw.control!=='textbox')throw Object.assign(new Error('source reset requires its owned source input'),{code:'invalid_value'});
    await handle.press('Escape');await handle.press('Tab');await frame.waitForTimeout(150);
    await frame.evaluate(id=>{for(const el of document.querySelectorAll('[data-gce-source-branch-input],[data-gce-prompt-input]')){
      if(el.getAttribute('data-gce-source-branch-input')===id)el.removeAttribute('data-gce-source-branch-input');
      if(el.getAttribute('data-gce-prompt-input')===id)el.removeAttribute('data-gce-prompt-input');
    }},'source--source');
  }
  let setValue = value;
  switch (raw.control) {
    case 'textbox': setValue = await answerTextbox(handle, frame, value); break;
    case 'textarea': await answerTextarea(handle, frame, value); break;
    case 'select':
    case 'multiselect':
    case 'listbox': setValue = await answerSelect(handle, frame, value, raw); break;
    case 'radio': setValue = await answerRadio(handle, frame, value, raw, s); break;
    case 'checkbox': setValue = await answerCheckbox(handle, frame, value, raw); break;
    case 'combobox': setValue = await answerCombobox(handle, frame, value, s); break;
    case 'toggle': setValue = await answerToggle(handle, frame, value, raw); break;
    case 'button_group': setValue = await answerButtonGroup(handle, frame, value, s, raw); break;
    default: {
      // Unknown custom control: try a textbox-style fill, else fail loudly.
      try { await handle.fill(String(value ?? '')); }
      catch {
        const e = new Error(`unsupported control for ${fieldId}: ${raw.control}`);
        e.code = 'unsupported_control';
        throw e;
      }
    }
  }
  await frame.waitForTimeout(SETTLE_MS);
  const before = s.lastFingerprint;
  const { fp } = await refreshCache(s);
  if(setValue&&typeof setValue==='object'&&setValue.source_navigation)
    return {field_id:fieldId,control:raw.control,...setValue,fingerprint:fp};
  return { field_id: fieldId, control: raw.control, value_set: setValue, changed: fp !== before, fingerprint: fp };
}

async function toolWorkdaySourceSelect(params) {
  const s = requireSession();
  const preferred = String(params.preferred || '').trim();
  const fieldId = String(params.field_id || '');
  const { handle, frame, raw } = await resolveControl(s, fieldId);
  requireWorkdayOwnerTarget(s, frame, raw, params.workday_target_url);
  const owned = handle && await handle.evaluate(el => {
    const tenant = location.protocol === 'https:' && location.hostname.endsWith('.myworkdayjobs.com');
    const fixture = location.hostname === '127.0.0.1' && document.documentElement.dataset.ats === 'workday-fixture';
    return (tenant || fixture) && el.id === 'source--source' && document.querySelectorAll('[id="source--source"]').length === 1
      && !!el.closest('[data-automation-id="multiSelectContainer"]');
  });
  if (!preferred || preferred.length > 120 || !owned || raw.control !== 'textbox')
    throw Object.assign(new Error('source policy requires the owned Workday source prompt'), {code:'invalid_value'});
  if (raw.prompt_committed === true && raw.value) return {value: raw.value, strategy: 'preserved'};
  if (raw.value)
    throw Object.assign(new Error('source already carries an unverified value'), {code:'commit_failed'});
  const exact = await commitOwnedWorkdayPrompt(handle, frame, preferred, false, true);
  if (typeof exact === 'string') {
    await refreshCache(s);
    return {value: exact, strategy: 'preferred'};
  }
  if (exact)
    throw Object.assign(new Error('preferred source label is a category'), {code:'commit_failed'});
  const selected = await handle.evaluate(el => {
    const owner = el.closest('[data-automation-id="multiSelectContainer"]');
    return owner && [...owner.querySelectorAll('[data-automation-id="selectedItemList"]')]
      .some(list => !!list.textContent.trim());
  });
  if (selected)
    throw Object.assign(new Error('preferred search changed an unverified selection'), {code:'commit_failed'});

  // Reopen from an empty query. A filtered search or a partial catalog cannot
  // establish the order of the tenant's offered top-level categories.
  if (await handle.inputValue()) await handle.fill('');
  await handle.press('Escape');
  await handle.press('Tab');
  const roots = await toolFieldOptions({field_id: fieldId});
  const categories = roots.diag?.workday_source_categories;
  if (!roots.complete || !Array.isArray(categories) || !categories.length
      || roots.options.some(option => option.trim().toLowerCase() === preferred.toLowerCase()))
    throw Object.assign(new Error('complete owned Workday source category list is unavailable'), {code:'option_not_found'});
  const category = categories.at(-1);
  const branch = await commitOwnedWorkdayPrompt(handle, frame, category);
  if (!branch?.source_navigation || !branch.complete || !branch.selectable_options?.length)
    throw Object.assign(new Error('last Workday source category has no verified selectable leaves'), {code:'option_not_found'});
  const leaf = branch.selectable_options.find(option => option.toLowerCase() === preferred.toLowerCase())
    || branch.selectable_options[0];
  const selectedLeaf = await commitOwnedWorkdayPrompt(handle, frame, leaf);
  if (typeof selectedLeaf !== 'string')
    throw Object.assign(new Error('Workday source leaf did not commit'), {code:'commit_failed'});
  await refreshCache(s);
  return {value: selectedLeaf, strategy: leaf.toLowerCase() === preferred.toLowerCase() ? 'preferred' : 'fallback'};
}

async function toolFieldOptions(params) {
  const s = requireSession();
  const { handle, frame, raw } = await resolveControl(s, String(params.field_id || ''));
  if (!['combobox', 'listbox', 'select', 'multiselect'].includes(raw.control)) {
    // Step-6 (How-Heard): a Workday search-typeahead prompt observes as a
    // textbox until typed into — its promptOption divs mount only for a
    // query. On explicit per-field request: focus, type the optional query
    // as a SEARCH string, inventory visible promptOptions, then clear and
    // let the finally-block Escape close the popup. Read-only: never
    // selects, never commits a value.
    if (raw.control !== 'textbox' || !handle) return { options: [], complete: false };
    const query = String(params.query || '');
    const original = await handle.inputValue().catch(()=>'');
    if(original || raw.value) return {options:[],complete:false,diag:{populated_search_protected:true}};
    const probeToken=crypto.randomUUID();
    await frame.evaluate(token=>{for(const el of document.querySelectorAll('[data-automation-id="promptOption"]')){const r=el.getBoundingClientRect();if(r.width&&r.height)el.setAttribute('data-gce-probe-before',token);}},probeToken);
    try {
    try { await handle.click({ timeout: 1500 }); }
    catch { throw Object.assign(new Error('field trigger is covered or unavailable'), {code:'control_obscured'}); }
    await frame.waitForTimeout(350);
    if (query) {await handle.press('Control+A');await handle.type(query,{delay:45});}
    await frame.waitForTimeout(400);
    const readPrompts = () => frame.evaluate(({trigger,token}) => {
      const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
      const owner=trigger.closest('[data-automation-id="multiSelectContainer"]');
      const norm=t=>String(t||'').replaceAll('*',' ').replace(/\s+/g,' ').trim().toLowerCase();
      const label=trigger.getAttribute('aria-label') || (trigger.getAttribute('aria-labelledby')||'').split(/\s+/).map(id=>document.getElementById(id)?.textContent||'').join(' ') || trigger.labels?.[0]?.textContent || '';
      const namedLists=[...document.querySelectorAll('[role="listbox"]')].filter(el=>vis(el)&&label&&norm(el.getAttribute('aria-label'))===norm(label)+' options');
      const named=namedLists.length===1?namedLists[0]:null;
      const nodes = [...document.querySelectorAll('div[data-automation-id="promptOption"]')].filter(el=>vis(el)&&(owner?.contains(el)||named?.contains(el)||el.getAttribute('data-gce-probe-before')!==token));
      const labels = nodes.map(el => (el.getAttribute('data-automation-label') || el.innerText || '').replace(/\s+/g, ' ').trim()).filter(Boolean);
      const declared = Math.max(0, ...[...document.querySelectorAll('[data-automation-id="menuItem"][aria-setsize]')].map(el => Number(el.getAttribute('aria-setsize')) || 0));
      const structure=nodes.slice(0,20).map(el=>({label:el.getAttribute('data-automation-label')||'',role:el.getAttribute('role'),haspopup:el.getAttribute('aria-haspopup'),expanded:el.getAttribute('aria-expanded'),
        parent:{tag:el.parentElement?.tagName,role:el.parentElement?.getAttribute('role'),automation:el.parentElement?.getAttribute('data-automation-id'),haspopup:el.parentElement?.getAttribute('aria-haspopup'),expanded:el.parentElement?.getAttribute('aria-expanded')},
        children:[...(el.parentElement||el).querySelectorAll('*')].slice(0,20).map(e=>({tag:e.tagName,automation:e.getAttribute('data-automation-id'),role:e.getAttribute('role'),label:e.getAttribute('aria-label'),title:e.getAttribute('title'),haspopup:e.getAttribute('aria-haspopup')}))}));
      const lists=[...new Set(nodes.map(el=>el.closest('[role="listbox"]')).filter(Boolean))];
      if(lists.length===1){lists[0].setAttribute('data-gce-owned-prompt',token);if(trigger.id)lists[0].setAttribute('data-gce-prompt-input',trigger.id);}
      const ownedSourceList = lists.length === 1 && trigger.id === 'source--source'
        && (owner?.contains(lists[0]) || named === lists[0]
          || (trigger.getAttribute('aria-controls') || trigger.getAttribute('aria-owns')) === lists[0].id
          || (lists[0].getAttribute('aria-label') === 'Options Expanded' && document.activeElement === trigger
            && Math.abs(lists[0].getBoundingClientRect().top - trigger.getBoundingClientRect().bottom) < 600
            && Math.abs(lists[0].getBoundingClientRect().left - trigger.getBoundingClientRect().left) < 600));
      const categories = ownedSourceList ? nodes.filter(el => el.closest('[data-uxi-multiselectlistitem-hassidecharm="true"]')
        && !el.closest('[aria-disabled="true"],[disabled]')).map(el =>
          (el.getAttribute('data-automation-label') || el.innerText || '').replace(/\s+/g,' ').trim()) : [];
      return { labels: [...new Set(labels)], declared, structure, popup_owned:lists.length===1, categories,
        query_evidence:{trigger:{automation:trigger.getAttribute('data-automation-id'),connected:trigger.isConnected,active:document.activeElement===trigger,length:(trigger.value||'').length},
        searches:[...document.querySelectorAll('input[data-automation-id="searchBox"]')].filter(vis).map(el=>({id:el.id,active:document.activeElement===el,length:(el.value||'').length,same_node:el===trigger,same_owner:!!owner?.contains(el)}))} };
    },{trigger:handle,token:probeToken});
    const normalizedPending=query.toLowerCase().replace(/[^a-z0-9]/g,'');
    let first=await readPrompts();
    // Search responses are asynchronous. A stable old category catalog is
    // not the filtered result just because two early reads agree.
    for(let poll=0;normalizedPending&&poll<12;poll++){
      if(first.labels.length&&first.labels.every(label=>label.toLowerCase().replace(/[^a-z0-9]/g,'').includes(normalizedPending)))break;
      await frame.waitForTimeout(250);first=await readPrompts();
    }
    await frame.waitForTimeout(250);
    const second = await readPrompts();
    const stable = first.labels.length === second.labels.length
      && first.labels.every((label, i) => label && label === second.labels[i]);
    // A typed query FILTERS the set: the declared setsize counts the
    // unfiltered list, so it can only gate the unfiltered case. For a
    // filtered read, completeness is a stable non-empty visible inventory —
    // sound because the query is the match token itself, so no option that
    // could match is filtered out. Callers must pass the matched value.
    const normalizedQuery=query.toLowerCase().replace(/[^a-z0-9]/g,'');
    const filtered = normalizedQuery.length > 0 && second.labels.length > 0
      && second.labels.every(label=>label.toLowerCase().replace(/[^a-z0-9]/g,'').includes(normalizedQuery));
    let catalog=second.labels, catalogComplete=false;
    if(!filtered && second.declared>catalog.length && second.popup_owned){
      const popup=await frame.$('[data-gce-owned-prompt="'+probeToken+'"]');
      if(popup){
        const savedTop=await popup.evaluate(el=>el.scrollTop);
        const all=new Set();
        try {
          await popup.evaluate(el=>{el.scrollTop=0;});await frame.waitForTimeout(200);
          for(let step=0;step<20;step++){
            const scan=await popup.evaluate(el=>({labels:[...el.querySelectorAll('[data-automation-id="promptOption"]')]
              .map(node=>(node.getAttribute('data-automation-label')||node.innerText||'').trim()).filter(Boolean),
              end:el.scrollTop+el.clientHeight>=el.scrollHeight-2}));
            for(const label of scan.labels)all.add(label);
            if(scan.end){catalogComplete=all.size===second.declared;break;}
            await popup.evaluate(el=>{el.scrollTop+=Math.max(40,el.clientHeight);});await frame.waitForTimeout(200);
          }
          if(catalogComplete)catalog=[...all];
        } finally {await popup.evaluate((el,top)=>{el.scrollTop=top;},savedTop).catch(()=>{});await popup.dispose();}
      }
    }
    const sourceCategories = !query && stable && second.popup_owned && second.declared === second.labels.length
      && first.categories.join('\n') === second.categories.join('\n')
      && second.labels.length <= 300 ? second.categories : [];
    return { options: [...new Set(catalog)].slice(0, 300),
      complete: catalog.length > 0 && (catalogComplete || (stable
        && (filtered || !second.declared || second.declared <= catalog.length))),
      diag: { declared: second.declared, visible: second.labels.length, promptOptions: true, filtered, structure:second.structure,query_evidence:second.query_evidence,
        workday_source_categories:sourceCategories } };
    } finally {
      if(query) await handle.fill(original).catch(()=>{});
      await handle.press('Escape').catch(()=>{});
    }
  }
  if (raw.control === 'select' || raw.control === 'multiselect') {
    return { options: (raw.options || []).filter(o => !o.disabled).map(o => o.label || o.value), complete: true };
  }
  await rejectNativeSubmitFieldTrigger(handle);
  const listProbeToken=crypto.randomUUID();
  await frame.evaluate(token=>{for(const el of document.querySelectorAll('[role="listbox"]')){const r=el.getBoundingClientRect();if(r.width&&r.height)el.setAttribute('data-gce-probe-before',token);}},listProbeToken);
  try { await handle.click({ timeout: 1500 }); }
  catch { throw Object.assign(new Error('field trigger is covered or unavailable'), {code:'control_obscured'}); }
  await frame.waitForTimeout(350);
  let ownedPopupId = '';
  try {
    const anchor = await handle.evaluate(el => {
      const r = el.getBoundingClientRect();
      return { x: r.left, right: r.right, top: r.top, bottom: r.bottom,
        controls: el.getAttribute('aria-controls') || el.getAttribute('aria-owns') || '' };
    });
    ownedPopupId = anchor.controls;
    const readOwned = () => frame.evaluate(({anchor,token}) => {
      const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
      const lists = [...document.querySelectorAll('[role="listbox"]')].filter(visible);
      const controlled = anchor.controls ? lists.find(lb => lb.id === anchor.controls) : null;
      // Stale listboxes can remain visible later in DOM order (GE typeahead).
      // The popup nearest THIS trigger, not the last document listbox, owns it.
      const ranked = lists.map(lb => {
        const r = lb.getBoundingClientRect();
        const dx = Math.max(0, r.left - anchor.right, anchor.x - r.right);
        const dy = Math.min(Math.abs(r.top - anchor.bottom), Math.abs(r.bottom - anchor.top));
        return { lb, distance: dx + dy };
      }).sort((a, b) => a.distance - b.distance);
      const fresh=ranked.filter(item=>item.lb.getAttribute('data-gce-probe-before')!==token&&item.distance<=600);
      const active = anchor.controls ? controlled : (fresh.length===1?fresh[0].lb:null);
      if (!active || (!controlled && ranked[0].distance > 600)) return { options: [], complete: false };
       const allOptions = [...active.querySelectorAll('[role="option"]')];
       const visibleOptions = allOptions.filter(visible);
       const labels = visibleOptions.map(el => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim()).filter(Boolean);
       const declared = Math.max(0, ...visibleOptions.map(el => Number(el.getAttribute('aria-setsize')) || 0));
       const overflow = active.scrollHeight > active.clientHeight + 1;
       const diag = { declared, overflow, visible: visibleOptions.length, total: allOptions.length,
         scrollHeight: active.scrollHeight, clientHeight: active.clientHeight, controlled: Boolean(controlled) };
       return { options: [...new Set(labels)].slice(0, 300), diag,
         complete: labels.length > 0 && labels.length <= 300 &&
           (declared ? declared <= visibleOptions.length : (!overflow && allOptions.length === visibleOptions.length)) };
    }, {anchor,token:listProbeToken});
    let result=await readOwned();
    for(let attempt=0;attempt<6&&!result.options?.length;attempt++){await frame.waitForTimeout(250);result=await readOwned();}
    // A Workday list can keep every option mounted while its 200px viewport
    // scrolls over them. Overflow alone cannot prove partiality OR completeness:
    // keep the old partial result unless a controlled popup has a stable,
    // contiguous option inventory all the way to the end of its scroll range.
    const host = new URL(s.page.url()).hostname;
    const workday = /\.myworkdayjobs\.com$/i.test(host)
      || (host === '127.0.0.1' && await s.page.evaluate(() => document.documentElement.dataset.ats === 'workday-fixture'));
    // A saved Workday form can mount a controlled popup containing only its
    // placeholder before fetching the real catalog/default selection. That is
    // not a complete one-option inventory. Re-observe this owned control with
    // a bounded render wait, never select the placeholder or change its value.
    const placeholderOnly = result.options?.length > 0
      && result.options.every(label => /^select\s+(?:one|an?\s+option)[.\u2026]*$/i.test(String(label).trim()));
    if (workday && result.diag?.controlled && placeholderOnly) {
      const retry = Math.max(0, Math.min(12, Number(params._placeholder_retry) || 0));
      if (retry >= 12) return { options: [], complete: false,
        diag: { ...result.diag, placeholder_only: true, render_retries: retry } };
      await s.page.keyboard.press('Escape').catch(() => {});
      await frame.waitForTimeout(400);
      try {
        return await toolFieldOptions({ ...params, _placeholder_retry: retry + 1 });
      } catch (error) {
        if (['field_not_found', 'stale_field'].includes(error?.code)) {
          return { options: [], complete: false, diag: { placeholder_only: true, owner_rerendered: true } };
        }
        throw error;
      }
    }
    if (!workday || result.complete || !result.diag?.controlled || !result.diag.overflow
        || result.diag.declared || !anchor.controls || !result.options?.length) return result;
    const inspect = async (toEnd) => frame.evaluate(({ id, scroll }) => {
      const matches = [...document.querySelectorAll('[role="listbox"]')].filter((lb) => lb.id === id);
      if (matches.length !== 1) return null;
      const list = matches[0];
      const rect = list.getBoundingClientRect();
      if (!rect.width || !rect.height) return null;
      if (scroll) list.scrollTop = list.scrollHeight;
      const options = [...list.querySelectorAll('[role="option"]')];
      const labels = options.map((o) => (o.innerText || o.textContent || '').replace(/\s+/g, ' ').trim());
      const first = options[0]?.getBoundingClientRect();
      const last = options[options.length - 1]?.getBoundingClientRect();
      const busy = list.getAttribute('aria-busy') === 'true'
        || !!list.querySelector('[aria-busy="true"], [role="progressbar"]');
      return { labels, count: options.length, top: list.scrollTop,
        end: list.scrollTop + list.clientHeight >= list.scrollHeight - 2,
        coverage: !!(first && last && first.top + list.scrollTop <= rect.top + 3
          && last.bottom + list.scrollTop >= rect.top + list.scrollHeight - 3),
        busy };
    }, { id: anchor.controls, scroll: toEnd });
    const bottom = await inspect(true);
    await frame.waitForTimeout(250);
    const settled = await inspect(false);
    await frame.waitForTimeout(250);
    const final = await inspect(false);
    const equal = (a, b) => !!(a && b && a.length === b.length && a.every((label, i) => label && label === b[i]));
    const stable = !!(bottom && settled && final && equal(result.options, bottom.labels)
      && equal(bottom.labels, settled.labels) && equal(settled.labels, final.labels)
      && final.count === result.diag.total && new Set(final.labels).size === final.count
      && !bottom.busy && !settled.busy && !final.busy && final.coverage);
    return { ...result, complete: stable && final.end,
      diag: { ...result.diag, end_reached: !!final?.end, stable_after_scroll: stable } };
  } finally {
    await s.page.keyboard.press('Escape').catch(() => {});
    let popupDismissed = true;
    if (ownedPopupId) {
      const dismissed = async (timeout) => {
        try {
          await frame.waitForFunction(id => {
            const popup = document.getElementById(id);
            if (!popup) return true;
            const rect = popup.getBoundingClientRect();
            return !rect.width || !rect.height;
          }, ownedPopupId, { timeout, polling: 50 });
          return true;
        } catch { return false; }
      };
      // Some controlled Workday popups ignore Escape. Leaving one open
      // makes the next question's first click dismiss its neighbor instead
      // of opening its own options. Toggle THIS owner once, then prove close.
      if (!(await dismissed(500))) {
        // Never force a covered owner click: the pointer would hit an option
        // covering the trigger and turn a read-only probe into a selection.
        await handle.click({ timeout: 750 }).catch(() => {});
        if (!(await dismissed(1000))) {
          // A neutral content heading can dismiss a click-away popup without
          // forcing through an option covering the trigger. It is never a
          // link/button/form control, and normal hit-testing must succeed.
          const headings = await frame.$$('main h1, main h2, [role="main"] h1, [role="main"] h2');
          for (const heading of headings) {
            const neutral = await heading.evaluate(el => !el.closest('a,button,[role="button"],form,[onclick]')
              && !el.querySelector('a,button,input,select,textarea,[role="button"],[onclick]')).catch(() => false);
            if (neutral && await heading.isVisible()) {
              await heading.click({ timeout: 500 }).catch(() => {});
              break;
            }
          }
          popupDismissed = await dismissed(500);
        }
      }
    }
    if (typeof raw.value === 'string' && raw.value.trim()) {
      const currentValue = await handle.evaluate(el => String(
        el.tagName === 'BUTTON' ? (el.innerText || el.value || '') : (el.value || '')
      ).replace(/\s+/g, ' ').trim()).catch(() => null);
      if (currentValue === null || currentValue.toLowerCase() !== raw.value.replace(/\s+/g, ' ').trim().toLowerCase()) {
        const error = new Error('option observation changed the existing selection or lost its owner; stop for review');
        error.code = 'observation_changed_value';
        throw error;
      }
    }
    if (!popupDismissed) return { options: [], complete: false, diag: { popup_dismissal_unverified: true } };
  }
}

// ---- Work Experience / Education (Step 8, Phase 8A) -----------------------
// Cards are owned by Workday's own id prefixes (workExperience-N / education-N).
// Add buttons are owned by document order: the nearest preceding section heading
// decides which section a button belongs to. Python owns matching and approval.
const HISTORY_CONFIG = {
  employment: { heading: '^work experience(?: \\d+)?$' },
  education: { heading: '^education(?: \\d+)?$' },
};
const HISTORY_SUFFIX = {
  employment: { employer: 'companyName', title: 'jobTitle', location: 'location', summary: 'roleDescription' },
  education: { institution: 'schoolName', field: 'fieldOfStudy', gpa: 'gradeAverage', degree: 'degree' },
};
const HISTORY_SET_FIELDS = { employment: ['employer', 'title', 'location', 'summary'], education: ['gpa'] };
const HISTORY_CHOOSE_FIELDS = { employment: [], education: ['institution', 'field', 'degree'] };

function historyCoded(code, message) {
  const e = new Error(message);
  e.code = code;
  return e;
}

const historyNorm = (t) => String(t || '').toLowerCase().replace(/[^\p{L}\p{N}]+/gu, ' ').trim();

async function historyAllowed(s) {
  const host = new URL(s.page.url()).hostname;
  if (/\.myworkdayjobs\.com$/i.test(host)) return true;
  return host === '127.0.0.1' && await s.page.evaluate(() => document.documentElement.dataset.ats === 'workday-fixture');
}

// Runs inside the page: read-only observation of every section-owned card.
function historyObserve(config) {
  const norm = (t) => String(t || '').replace(/\s+/g, ' ').trim();
  const shown = (el) => !!el && el.getClientRects().length > 0;
  const groups = new Map();
  for (const el of document.querySelectorAll('[id]')) {
    const m = /^(workExperience|education)-(\d+)--(.+)$/.exec(el.id);
    if (!m) continue;
    const kind = m[1] === 'workExperience' ? 'employment' : 'education';
    const key = m[1] + '-' + m[2];
    if (!groups.has(key)) groups.set(key, { kind, key, parts: {} });
    groups.get(key).parts[m[3]] = el;
  }
  const owners = { employment: 0, education: 0 };
  let owner = null;
  for (const el of document.querySelectorAll('h1,h2,h3,h4,h5,h6,[role="heading"],button')) {
    if (el.tagName === 'BUTTON') {
      const label = norm(el.textContent);
      if (owner && (label === 'Add' || label === 'Add Another') && shown(el)) owners[owner] += 1;
      continue;
    }
    const text = norm(el.textContent);
    owner = null;
    for (const name of ['employment', 'education']) {
      if (new RegExp(config[name].heading, 'i').test(text)) owner = name;
    }
  }
  const headings = [...document.querySelectorAll('h1,h2,h3,h4,h5,h6,[role="heading"]')].map((el) => norm(el.textContent));
  const value = (el) => (el && 'value' in el ? String(el.value || '') : '');
  const text = (el) => norm(el && el.textContent);
  // Ephemeral per-document identities detect replacement/reload of a same-key card.
  // This does not alter portal fields, storage state, or application records.
  if (!window.__gceHistoryOwnerTokens) window.__gceHistoryOwnerTokens = { owners: new WeakMap(), nonce: Math.random().toString(36).slice(2), next: 0 };
  const ownerTokens = window.__gceHistoryOwnerTokens;
  const cardOf = (group) => {
    const p = group.parts;
    const anchor = p.companyName || p.jobTitle || p.schoolName || p.school || Object.values(p)[0];
    if (anchor && !ownerTokens.owners.has(anchor)) ownerTokens.owners.set(anchor, ownerTokens.nonce + ':' + (++ownerTokens.next));
    const domOwner = anchor ? ownerTokens.owners.get(anchor) : '';
    const values = {};
    const has = {};
    const required = {};
    const committed = {};
    const add = (name, el, read) => {
      has[name] = !!el;
      required[name] = !!el && (el.required || el.getAttribute('aria-required') === 'true');
      values[name] = el ? read(el) : '';
    };
    if (group.kind === 'employment') {
      add('employer', p.companyName, value);
      add('title', p.jobTitle, value);
      add('location', p.location, value);
      add('summary', p.roleDescription, value);
      has.current = !!p.currentlyWorkHere;
      values.current = !!(p.currentlyWorkHere && p.currentlyWorkHere.checked);
    } else {
      const promptValue=(name,el)=>{
        const owner=el.closest('[data-automation-id="multiSelectContainer"]');
        const selected=owner?[...owner.querySelectorAll('[data-automation-id="selectedItemList"]')]
          .filter(list=>list.closest('[data-automation-id="multiSelectContainer"]')===owner):[];
        const pill=selected.length===1?norm(selected[0].textContent):'';
        committed[name]=!owner||!!pill;
        // Search text is retained as an identity hint only. The explicit flag
        // prevents the history service from treating that hint as commitment.
        return pill||value(el);
      };
      add('institution', p.schoolName || p.school, el=>promptValue('institution',el));
      add('field', p.fieldOfStudy, el=>promptValue('field',el));
      add('gpa', p.gradeAverage, value);
      add('degree', p.degree, (el) => (text(el) === 'Select One' ? '' : text(el)));
    }
    for (const which of ['start', 'end']) {
      const month = p[which + 'Date-dateSectionMonth-input'];
      const year = p[which + 'Date-dateSectionYear-input'];
      has[which] = !!(month && year);
      values[which + '_month'] = month ? value(month) : '';
      values[which + '_year'] = year ? value(year) : '';
      const requiredInput = (el) => !!el && (el.required || el.getAttribute('aria-required') === 'true');
      required[which + '_date'] = !!(month && year && (requiredInput(month) || requiredInput(year)));
    }
    return { key: group.key, dom_owner: domOwner, values, has, required, committed };
  };
  // Defect 1: any visible busy/progress marker means the inventory may still be
  // mounting; Python then refuses to trust or extend the card set.
  const loading = [...document.querySelectorAll('[aria-busy="true"],[role="progressbar"]')]
    .some((el) => el.getClientRects().length > 0);
  const sections = {};
  for (const kind of ['employment', 'education']) {
    const cards = [...groups.values()].filter((g) => g.kind === kind).map(cardOf);
    const pattern = new RegExp(config[kind].heading, 'i');
    const headed = headings.some((t) => pattern.test(t));
    sections[kind] = { present: headed || cards.length > 0, add_available: owners[kind] > 0, loading, cards };
  }
  return { sections };
}

async function toolWorkdayReviewEmployment() {
  const s = requireSession();
  if (!(await historyAllowed(s))) return {complete: false, roles: []};
  return s.page.evaluate(() => {
    const unknown = {complete: false, roles: []};
    const visible = el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
    const mains = [...document.querySelectorAll('main,[role="main"]')].filter(visible);
    if (mains.length !== 1) return unknown;
    const main = mains[0];
    const headings = [...main.querySelectorAll('h1,h2,h3,h4,h5,h6,[role="heading"]')].filter(visible);
    const named = pattern => headings.filter(el => pattern.test(el.innerText.trim()));
    if (named(/^review(?: your application)?$/i).length !== 1 || named(/^my experience$/i).length !== 1
        || named(/^work experience$/i).length !== 1) return unknown;
    const lines = main.innerText.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
    const start = lines.findIndex(line => /^work experience$/i.test(line));
    if (start < 0) return unknown;
    const end = lines.findIndex((line, index) => index > start
      && /^(?:education|resume(?:\/cv)?|skills|certifications|languages|websites|application questions(?: \d+.*)?|voluntary disclosures|self identif(?:y|ication)|submit application)$/i.test(line));
    const summary = lines.slice(start + 1, end < 0 ? lines.length : end);
    const roles = [];
    const labels = new Map(Object.entries({
      'company': 'employer', 'company name': 'employer', 'job title': 'title',
      'location': 'location', 'role description': 'summary', 'from': 'start', 'to': 'end',
      'i currently work here': 'current',
    }));
    let role, key;
    for (const raw of summary) {
      const line = raw.replace(/\*+$/, '').trim();
      if (/^work experience \d+$/i.test(line)) {
        role = {};
        roles.push(role);
        key = '';
      } else if (labels.has(line.toLowerCase()) && role) {
        key = labels.get(line.toLowerCase());
        if (Object.hasOwn(role, key)) return unknown;
        role[key] = '';
      } else if (role && key) {
        role[key] += (role[key] ? ' ' : '') + line;
      } else if (!/^edit(?: work experience)?$/i.test(line)) {
        return unknown;
      }
    }
    const count = named(/^work experience \d+$/i).length;
    return roles.length && roles.length === count && roles.every(row => row.employer && row.title && row.start)
      ? {complete: true, roles} : unknown;
  });
}

async function toolWorkdayHistorySnapshot() {
  const s = requireSession();
  if (!(await historyAllowed(s))) return { supported: false, sections: {} };
  const observed = await s.page.evaluate(historyObserve, HISTORY_CONFIG);
  return { supported: true, sections: observed.sections };
}

async function historyVisible(locator, label) {
  try {
    await locator.first().waitFor({ state: 'visible', timeout: 5000 });
  } catch {
    throw historyCoded('control_not_found', `Workday history control missing: ${label}`);
  }
}

async function historyKeys(page, kind) {
  return page.evaluate((wanted) => {
    const keys = [];
    for (const el of document.querySelectorAll('[id]')) {
      const m = /^(workExperience|education)-(\d+)--/.exec(el.id);
      if (!m) continue;
      if ((m[1] === 'workExperience') !== (wanted === 'employment')) continue;
      const key = m[1] + '-' + m[2];
      if (!keys.includes(key)) keys.push(key);
    }
    return keys;
  }, kind);
}

// Runs inside the page: the last Add/Add Another owned by the requested section.
function historyAddButton(args) {
  const owned = [];
  let owner = null;
  for (const el of document.querySelectorAll('h1,h2,h3,h4,h5,h6,[role="heading"],button')) {
    if (el.tagName === 'BUTTON') {
      const label = (el.textContent || '').replace(/\s+/g, ' ').trim();
      if (owner === args.kind && (label === 'Add' || label === 'Add Another') && el.getClientRects().length > 0) owned.push(el);
      continue;
    }
    const text = (el.textContent || '').replace(/\s+/g, ' ').trim();
    owner = null;
    for (const name of ['employment', 'education']) {
      if (new RegExp(args.config[name].heading, 'i').test(text)) owner = name;
    }
  }
  return owned[owned.length - 1] || null;
}

async function historyAdd(s, kind) {
  const page = s.page;
  const before = await historyKeys(page, kind);
  const button = (await page.evaluateHandle(historyAddButton, { kind, config: HISTORY_CONFIG })).asElement();
  if (!button) throw historyCoded('control_not_found', `Workday ${kind} Add control not found`);
  await button.click();
  let added = [];
  const deadline = Date.now() + 6000;
  while (Date.now() < deadline) {
    await page.waitForTimeout(150);
    added = (await historyKeys(page, kind)).filter((k) => !before.includes(k));
    if (added.length) break;
  }
  if (added.length > 1) throw historyCoded('ambiguous_add', 'more than one Workday card appeared');
  if (added.length !== 1) throw historyCoded('add_not_observed', 'Workday did not show the added card');
  const anchors=kind==='employment'?['jobTitle']:['schoolName','school'];
  await historyVisible(page.locator(anchors.map(anchor=>`[id="${added[0]}--${anchor}"]`).join(',')), 'new card');
  await refreshCache(s);
  return { key: added[0], section: kind, committed: true };
}

// Shared classification (extracted from the text-answer path so history choosers
// make the SAME plain-vs-search decision): plain Workday textboxes are fillable;
// anything search-like or popup-bearing must commit via its own popup option.
async function workdayPlainCheck(handle) {
  return handle.evaluate((el) => {
    const workday = /(^|\.)myworkdayjobs\.com$/i.test(location.hostname)
      || (location.hostname === '127.0.0.1' && document.title.startsWith('Workday'));
    if (!workday) return false;
    if (['email', 'password', 'verifyPassword'].includes(el.getAttribute('data-automation-id'))) return false;
    const search = /search|start typing|select/i.test(el.getAttribute('placeholder') || '')
      || /search|source--source/i.test((el.getAttribute('data-automation-id') || '') + ' ' + el.id);
    const popup = el.getAttribute('role') === 'combobox' || el.hasAttribute('aria-controls')
      || el.hasAttribute('aria-owns') || el.hasAttribute('list')
      || ['listbox', 'true', 'menu'].includes(el.getAttribute('aria-haspopup'));
    const field = el.closest('[data-automation-id^="formField-"]');
    const localPopup = field && field.querySelector('[role="listbox"], [data-automation-id="selectedItemList"]');
    return !search && !popup && !localPopup;
  }).catch(() => false);
}

// Runs inside the page: ids of the currently visible listboxes.
function historyVisibleListboxIds() {
  const visible = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  return [...document.querySelectorAll('[role="listbox"]')].filter(visible).map((lb) => lb.id || '').filter(Boolean);
}

function historyScanPopup(popup) {
  const options = [...popup.querySelectorAll('[role="option"]')].filter((o) => o.getClientRects().length > 0);
  return {
    labels: options.map((o) => (o.textContent || '').replace(/\s+/g, ' ').trim()),
    end: popup.scrollTop + popup.clientHeight >= popup.scrollHeight - 2,
  };
}

async function historyOwnedPopup(page, trigger, beforeIds) {
  // Ownership is proven, never assumed: the trigger's aria-controls target
  // when visible, or the single listbox that became visible as a result of
  // the trigger action. Pre-existing (neighbour) popups never own.
  const controlled = await trigger.evaluate((el) => (el.getAttribute('aria-controls') || '').trim());
  const owned = async (id) => {
    const handle = await page.evaluateHandle((pid) => document.getElementById(pid), id);
    const el = handle.asElement();
    if (!el) return null;
    const ok = await el.evaluate((node) => {
      const r = node.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    });
    return ok ? el : null;
  };
  if (controlled) {
    const el = await owned(controlled);
    if (el) return el;
  }
  const now = await page.evaluate(historyVisibleListboxIds);
  const newly = now.filter((id) => !beforeIds.includes(id));
  return newly.length === 1 ? owned(newly[0]) : null;
}

async function historyEsc(page) {
  await page.keyboard.press('Escape').catch(() => {});
}

// Freshly resolve the unique exactly-matching option inside the OWNED popup
// and click that element. Virtualized lists re-render while scrolling, so an
// index from an inventory accumulated across scrolls is never clicked.
async function historyClickOption(page, popup, want) {
  let wrapped = false;
  for (let i = 0; i < 24; i++) {
    const scan = await popup.evaluate(historyScanPopup);
    const hits = scan.labels.map((label, index) => [label, index])
      .filter(([label]) => historyNorm(label) === historyNorm(want));
    if (hits.length > 1) return 'ambiguous';
    if (hits.length === 1) {
      const option = (await page.evaluateHandle(({ node, index }) => {
        const options = [...node.querySelectorAll('[role="option"]')].filter((o) => o.getClientRects().length > 0);
        return options[index] || null;
      }, { node: popup, index: hits[0][1] })).asElement();
      if (!option) { await page.waitForTimeout(200); continue; }
      await option.click();
      return 'selected';
    }
    if (scan.end) {
      if (wrapped) return null;
      // Virtualized lists render windows: restart the walk from the top once.
      wrapped = true;
      await popup.evaluate((el) => { el.scrollTop = 0; });
      await page.waitForTimeout(250);
      continue;
    }
    await popup.evaluate((el) => { el.scrollTop += Math.max(el.clientHeight, 40); });
    await page.waitForTimeout(250);
  }
  return null;
}

// Bounded scroll-walk inventory of the OWNED popup, with completeness proof.
async function historyInventory(page, popup) {
  if (!popup) return { options: [], complete: false };
  const labels = [];
  for (let i = 0; i < 20; i++) {
    const scan = await popup.evaluate(historyScanPopup);
    let grew = false;
    for (const label of scan.labels) {
      if (!labels.includes(label)) { labels.push(label); grew = true; }
    }
    if (scan.end || !grew) return { options: labels, complete: scan.end };
    await popup.evaluate((el) => { el.scrollTop = el.scrollHeight; });
    await page.waitForTimeout(250);
  }
  return { options: labels, complete: false };
}

// Mirrors typeaheadScan's ownership/proximity rules to resolve the option
// ELEMENT for an exact label. Keep the two selectors in sync.
// Single object arg: Playwright evaluate accepts only one argument.
function historyOptionElement(args) {
  const { input, label, staleIds } = args;
  const norm = (s) => String(s == null ? '' : s).replace(/\s+/g, ' ').trim().toLowerCase();
  const r = input.getBoundingClientRect();
  const controls = ((input.getAttribute('aria-controls') || '') + ' ' + (input.getAttribute('aria-owns') || '')).trim();
  const owns = (o) => {
    const lb = o.closest ? o.closest('[role="listbox"]') : null;
    if (!lb) return true; // unidentified container: keep the proximity rule
    const id = lb.id || '';
    if (!id) return true;
    if (controls.indexOf(id) !== -1) return true; // this input's declared popup
    return (staleIds || []).indexOf(id) === -1;   // popup opened for THIS control
  };
  const hits = [];
  const walk = (root) => {
    let opts = [];
    try { opts = [...root.querySelectorAll('[role="option"]')]; } catch { return; }
    for (const o of opts) {
      const or = o.getBoundingClientRect();
      if (!or.width || !or.height) continue;
      if (or.y < r.y - 100 || or.y > r.y + 560) continue;
      if (!owns(o)) continue;
      const text = (o.textContent || '').replace(/\s+/g, ' ').trim();
      if (text && norm(text) === norm(label)) hits.push(o);
    }
    let all = [];
    try { all = [...root.querySelectorAll('*')]; } catch { return; }
    for (const e of all) if (e.shadowRoot) walk(e.shadowRoot);
  };
  walk(document);
  return hits.length === 1 ? hits[0] : null;
}

async function historyRetouch(handle, value) {
  // Playwright fills as a single replacement input on the same node.
  await handle.fill(value);
  await handle.press('Tab');
}

async function historySet(page, key, kind, params) {
  const field = String(params.field || '');
  if (!(HISTORY_SET_FIELDS[kind] || []).includes(field)) throw historyCoded('invalid_value', 'unsupported Workday history text field');
  const el = page.locator(`[id="${key}--${HISTORY_SUFFIX[kind][field]}"]`);
  await historyVisible(el, field);
  const value = String(params.value ?? '');
  if (params.retouch === true) {
    const target = await el.elementHandle();
    try {
      await historyRetouch(target, value);
      const got = await target.inputValue();
      return { committed: got.trim() === value.trim(), value: got };
    } finally {
      await target.dispose();
    }
  }
  await el.fill(value);
  const got = await el.inputValue();
  return { committed: got.trim() === value.trim(), value: got };
}

async function historyDate(page, key, params) {
  const which = params.which === 'end' ? 'endDate' : (params.which === 'start' ? 'startDate' : '');
  if (!which) throw historyCoded('invalid_value', 'unsupported Workday date selector');
  const month = Number(params.month);
  const year = String(params.year ?? '');
  if (!Number.isInteger(month) || month < 1 || month > 12 || !/^(19|20)\d{2}$/.test(year)) {
    throw historyCoded('invalid_value', 'date must be a month 1-12 and a four-digit year');
  }
  const m = page.locator(`[id="${key}--${which}-dateSectionMonth-input"]`);
  const y = page.locator(`[id="${key}--${which}-dateSectionYear-input"]`);
  await historyVisible(m, 'date month');
  await historyVisible(y, 'date year');
  if (params.retouch === true) {
    const monthInput = await m.elementHandle();
    const yearInput = await y.elementHandle();
    try {
      await historyRetouch(monthInput, String(month));
      await historyRetouch(yearInput, year);
      const gotMonth = Number(await monthInput.inputValue());
      const gotYear = (await yearInput.inputValue()).trim();
      return { committed: gotMonth === month && gotYear === year, month: gotMonth || null, year: gotYear };
    } finally {
      await Promise.all([monthInput.dispose(), yearInput.dispose()]);
    }
  }
  await m.fill(String(month));
  await y.fill(year);
  const gotMonth = Number(await m.inputValue());
  const gotYear = (await y.inputValue()).trim();
  return { committed: gotMonth === month && gotYear === year, month: gotMonth || null, year: gotYear };
}

async function historyCurrent(page, key, checked) {
  const el = page.locator(`[id="${key}--currentlyWorkHere"]`);
  await historyVisible(el, 'current role');
  if (checked) await el.check({ timeout: 1500 });
  else await el.uncheck({ timeout: 1500 });
  const now = await el.isChecked();
  return { committed: now === checked, checked: now };
}

// Degree is a button that opens an owned listbox. commit=false only reads options.
async function historyDegree(page, btn, want, commit) {
  await historyVisible(btn, 'Degree');
  const before = await page.evaluate(historyVisibleListboxIds);
  await btn.click({ timeout: 1500 });
  const popup = await historyOwnedPopup(page, btn, before);
  if (!commit || !want) {
    const read = await historyInventory(page, popup);
    await historyEsc(page);
    return { options: read.options, complete: read.complete };
  }
  if (!popup) {
    await historyEsc(page);
    return { committed: false, value: ((await btn.textContent()) || '').trim(), options: [], complete: false };
  }
  const outcome = await historyClickOption(page, popup, want);
  if (outcome !== 'selected') {
    const read = await historyInventory(page, popup);
    await historyEsc(page);
    return { committed: false, value: ((await btn.textContent()) || '').trim(), options: read.options, complete: read.complete };
  }
  await page.waitForTimeout(200);
  const after = ((await btn.textContent()) || '').replace(/\s+/g, ' ').trim();
  return { committed: historyNorm(after) === historyNorm(want), value: after };
}

// Typeahead/text prompt. A search control commits ONLY by clicking its own
// popup option: typed text that merely survives is not proof (an unselected
// search field clears on blur). The owned-popup scan runs FIRST because the
// shared Workday plain-input rules cannot be trusted for marker-less
// typeaheads; only after the scan finds no popup is leftover typed text
// accepted, and only then if the value actually survives a blur probe.
async function historyTyped(page, el, want) {
  await historyVisible(el, 'typeahead');
  const handle = await el.elementHandle();
  if (!handle) throw historyCoded('control_not_found', 'Workday history typeahead field missing');
  const prompt=await handle.evaluate(el=>/^education-\d+--(?:schoolName|school|fieldOfStudy)$/.test(el.id||'')&&!!el.closest('[data-automation-id="multiSelectContainer"]'));
  if(prompt){
    const result=await commitOwnedWorkdayPrompt(handle,page.mainFrame(),want);
    if(typeof result==='string')return {committed:true,value:result};
    if(result&&result.source_navigation)return {committed:false,value:'',options:result.options,complete:result.complete};
    return {committed:false,value:'',options:[]};
  }
  const before = await page.evaluate(historyVisibleListboxIds);
  const scanFor = async (timeoutMs) => {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const scan = await typeaheadScan(handle, before);
      const labels = (scan.options || []).map((o) => o.text);
      if (labels.length) return labels;
      await page.waitForTimeout(200);
    }
    return [];
  };
  await el.click({ timeout: 1500 });
  await el.fill(want);
  let labels = await scanFor(2500);
  if (!labels.length) {
    // Disclose the semantics: blurring an unselected search field normally
    // clears the typed text. A cleared field is refilled with one bounded
    // extra chance for a late-arriving popup.
    await handle.evaluate((node) => { node.blur(); });
    await page.waitForTimeout(400);
    if ((await el.inputValue()).trim() !== want.trim()) {
      await el.click({ timeout: 1500 });
      await el.fill(want);
      labels = await scanFor(4000);
      if (!labels.length) return { committed: false, value: await el.inputValue(), options: [] };
    }
  }
  const hits = labels.filter((label) => historyNorm(label) === historyNorm(want));
  if (hits.length !== 1) {
    if (!labels.length) {
      // No popup anywhere: a plain textbox whose value survived the blur probe.
      const value = await el.inputValue();
      return { committed: value.trim() === want.trim() && value.trim() !== '', value, options: [] };
    }
    return { committed: false, value: await el.inputValue(), options: labels };
  }
  const option = (await page.evaluateHandle(historyOptionElement, { input: handle, label: want, staleIds: before })).asElement();
  if (!option) {
    await historyEsc(page);
    return { committed: false, value: await el.inputValue(), options: labels };
  }
  await option.click();
  await page.waitForTimeout(200);
  const value = await el.inputValue();
  const committed = historyNorm(value) === historyNorm(hits[0]);
  if (!committed) await historyEsc(page);
  return { committed, value, options: labels };
}

function historyCardContent(card) {
  return JSON.stringify([card.values, card.has, card.required, card.committed]);
}

async function historyRemoveDuplicate(s, params, cards) {
  const url = new URL(s.page.url());
  const tenant = url.protocol === 'https:' && !url.port && url.hostname === 'tihinsurance.wd1.myworkdayjobs.com'
    && /^\/(?:[a-z]{2}-[a-z]{2}\/)?CRC_Careers\/job\//i.test(url.pathname);
  const fixture = url.hostname === '127.0.0.1'
    && await s.page.evaluate(() => document.documentElement.dataset.ats === 'workday-fixture');
  const retired = cards.find(card => card.key === params.key);
  const retained = cards.find(card => card.key === params.retained_key);
  if ((!tenant && !fixture) || !retired || !retained || retired === retained
      || !retired.dom_owner || retired.dom_owner === retained.dom_owner
      || retained.dom_owner !== params.expected_history.retained_owner
      || historyCardContent(retained) !== historyCardContent(retired)) {
    throw historyCoded('history_observation_stale', 'an exact retained employment copy is required');
  }

  const button = await s.page.evaluateHandle(key => {
    const anchors = [...document.querySelectorAll('[id$="--companyName"]')];
    const matching = anchors.filter(anchor => anchor.id === key + '--companyName' && anchor.getClientRects().length);
    if (matching.length !== 1) return null;
    const section = matching[0].closest('[data-automation-id="workExperienceSection"]');
    if (!section) return null;
    for (let root = matching[0].parentElement; root && root !== section; root = root.parentElement) {
      if (anchors.filter(anchor => root.contains(anchor)).length !== 1) break;
      const titles = [...root.querySelectorAll('[id$="--jobTitle"]')];
      const heading = [...root.children].find(el => el.matches('h3,h4,h5,h6,[role="heading"]')
        && /^work experience \d+$/i.test(el.innerText.trim()) && el.getClientRects().length);
      if (titles.length !== 1 || titles[0].id !== key + '--jobTitle' || !heading) continue;
      const buttons = [...root.querySelectorAll('button[type="button"]')].filter(button => {
        const label = (button.getAttribute('aria-label') || button.title || button.innerText || '').trim();
        const owned = /^(?:delete|remove) work experience$/i.test(label)
          || (button.parentElement === root && /^(?:delete|remove)$/i.test(label));
        return owned && button.getClientRects().length && !button.disabled
          && button.getAttribute('aria-disabled') !== 'true';
      });
      return buttons.length === 1 ? buttons[0] : null;
    }
    return null;
  }, retired.key);
  try {
    const element = button.asElement();
    if (!element) throw historyCoded('control_not_found', 'the duplicate card has no unique owned delete button');
    await element.click({timeout: 1500});
  } finally {
    await button.dispose();
  }
  const remaining = cards.filter(card => card !== retired).map(historyCardContent).sort();
  for (let poll = 0; poll < 8; poll++) {
    const after = (await s.page.evaluate(historyObserve, HISTORY_CONFIG)).sections.employment;
    if (!after.loading && JSON.stringify(after.cards.map(historyCardContent).sort()) === JSON.stringify(remaining)) {
      await refreshCache(s);
      return {committed: true};
    }
    await s.page.waitForTimeout(250);
  }
  return {committed: false};
}

async function toolWorkdayHistoryAct(params) {
  const s = requireSession();
  if (!(await historyAllowed(s))) throw historyCoded('unsupported_control', 'Workday history tools are not available on this page');
  const op = String(params.op || '');
  if (params.expected_history && op !== 'options') {
    const expected = params.expected_history;
    const observed = await s.page.evaluate(historyObserve, HISTORY_CONFIG);
    const section = observed.sections?.[expected.section];
    const actual = section?.cards || [];
    const keys = actual.map(card => card.key).sort();
    const key = String(params.key || '');
    const card = key ? actual.find(item => item.key === key) : null;
    const comparable = card ? { key: card.key, values: card.values, has: card.has, required: card.required, committed: card.committed, ...(expected.card?.dom_owner ? {dom_owner: card.dom_owner} : {}) } : null;
    if (!section?.present || section.loading || !Array.isArray(expected.keys)
        || JSON.stringify(keys) !== JSON.stringify(expected.keys)
        || (key && (!card || !expected.card || JSON.stringify(comparable) !== JSON.stringify(expected.card)))) {
      throw historyCoded('history_observation_stale', 'Workday history changed since observation; nothing was changed');
    }
    if (op === 'remove_duplicate' && expected.section === 'employment')
      return historyRemoveDuplicate(s, params, actual);
  }
  if (op === 'add') {
    const kind = String(params.section || '');
    if (!HISTORY_SUFFIX[kind]) throw historyCoded('invalid_value', 'unknown Workday history section');
    return historyAdd(s, kind);
  }
  const m = /^(workExperience|education)-(\d+)$/.exec(String(params.key || ''));
  if (!m) throw historyCoded('invalid_value', 'invalid Workday history card key');
  const key = `${m[1]}-${m[2]}`;
  const kind = m[1] === 'workExperience' ? 'employment' : 'education';
  const page = s.page;
  let result;
  if (op === 'set') {
    result = await historySet(page, key, kind, params);
  } else if (op === 'date') {
    result = await historyDate(page, key, params);
  } else if (op === 'current') {
    if (kind !== 'employment') throw historyCoded('invalid_value', 'current-role status applies to employment only');
    result = await historyCurrent(page, key, !!params.checked);
  } else if (op === 'choose' || op === 'options') {
    const field = String(params.field || '');
    if (op === 'options' && field !== 'degree') throw historyCoded('invalid_value', 'options are read for Degree only');
    if (op === 'choose' && !(HISTORY_CHOOSE_FIELDS[kind] || []).includes(field)) throw historyCoded('invalid_value', 'unsupported Workday history choice field');
    const suffixes=kind==='education'&&field==='institution'?['schoolName','school']:[HISTORY_SUFFIX[kind][field]||''];
    const el=page.locator(suffixes.map(suffix=>`[id="${key}--${suffix}"]`).join(','));
    if(await el.count()!==1)throw historyCoded('control_not_found','history choice requires one exact owned control');
    if (field === 'degree') result = await historyDegree(page, el, String(params.value || ''), op === 'choose');
    else result = await historyTyped(page, el, String(params.value ?? ''));
  } else {
    throw historyCoded('invalid_value', 'unsupported Workday history operation');
  }
  await refreshCache(s);
  return result;
}

async function findButtonHandle(s, params) {
  const want = String(params.label || params.field_id || '').trim().toLowerCase();
  const frames = s.page.frames().filter(frame => !isLeverHost(frame.url()) && !isIcimsHost(frame.url()));
  const host = new URL(s.page.url()).hostname;
  const workday = /(^|\.)myworkdayjobs\.com$/i.test(host)
    || (host === '127.0.0.1' && (await s.page.title()).startsWith('Workday'));
  for (const frame of frames) {
    let handles = [];
    try { handles = await frame.$$('button, input[type="submit"], input[type="button"], [role="button"], a'); } catch { continue; }
    if (workday && params.exact === true && want === 'create account') {
      // Legion's decorative click_filter div echoes the action text ahead of
      // the real signup submit. Only an explicit, confirmation-bearing Create
      // Account form can resolve this marker to its unique native submit.
      const signup = frame.locator('form:has([data-automation-id="verifyPassword"]) button[type="submit"]');
      const headings = frame.locator('h1, h2, h3');
      const explicit = (await headings.allTextContents()).some((text) => text.trim().toLowerCase() === 'create account');
      if (explicit) {
        const candidates = await signup.elementHandles();
        const matching = [];
        for (const candidate of candidates) {
          if ((await candidate.innerText()).trim().toLowerCase() === want && await candidate.isVisible()) matching.push(candidate);
        }
        if (matching.length === 1) return { handle: matching[0], frame, label: 'Create Account' };
        if (matching.length > 1) return null;
      }
    }
    if (workday) {
      const dialogs = frame.locator('[role="dialog"]:visible, [role="alertdialog"]:visible');
      if(params.exact===true&&want==='sign in with email'){
        if(await dialogs.count()>1)return null;
        const scope=await dialogs.count()===1?dialogs:frame.locator('body');
        const candidates=await scope.locator('button,a,[role="button"]').elementHandles();
        const matching=[];
        for(const candidate of candidates){
          const text=String(await candidate.innerText().catch(()=>'')||await candidate.getAttribute('aria-label')||'').replace(/\s+/g,' ').trim().toLowerCase();
          if(text===want&&await candidate.isVisible())matching.push(candidate);
        }
        if(matching.length===1)return {handle:matching[0],frame,label:'Sign in with email'};
        if(matching.length>1||await dialogs.count())return null;
        continue;
      }
      if (await dialogs.count() === 1) {
        if (params.exact === true && want === 'sign in') {
          const signin = dialogs.locator('form:has([data-automation-id="email"]):has([data-automation-id="password"]) button[data-automation-id="signInSubmitButton"]');
          if (await signin.count() === 1 && await signin.isVisible()) {
            return { handle: await signin.elementHandle(), frame, label: 'Sign In' };
          }
        }
        const panel = await dialogs.locator('button, input[type="submit"], input[type="button"], [role="button"], a').elementHandles();
        handles = [...panel, ...handles.filter((h) => !panel.includes(h))];
      }
    }
    for (const h of handles.slice(0, 60)) {
      let text = '';
      try {
        text = ((await h.innerText().catch(() => '')) || (await h.getAttribute('value').catch(() => '')) || (await h.getAttribute('aria-label').catch(() => '')) || '').replace(/\s+/g, ' ').trim();
      } catch { continue; }
      if (!text) continue;
      // G4 session 2 (TRI/Lever live): anchors joined the locator net. Only a
      // submit-phrase ANCHOR is skipped here (it must never resolve as an
      // 'apply' match); a submit-phrase BUTTON still resolves so toolClick
      // can refuse it with the honest submit_not_allowed instead of
      // control_not_found (live regression fixture 2026-10-12).
      let _isAnchor = false;
      try { _isAnchor = await h.evaluate((el) => (el.tagName || '').toLowerCase() === 'a'); } catch { _isAnchor = false; }
      if (_isAnchor && isSubmitLabel(text, { allowEntryApply: params.allow_entry_apply === true })) {
        continue;
      }
      const matched = params.exact === true
        ? text.toLowerCase() === want
        : (!want || text.toLowerCase() === want || text.toLowerCase().includes(want));
      if (matched) {
        try {
          if (!(await h.isVisible())) continue;
        } catch { continue; }
        return { handle: h, frame, label: text };
      }
    }
  }
  return null;
}

async function toolControlObservation(params) {
  const s=requireSession(), resolved=await resolveControl(s,String(params.field_id||''));
  return resolved.handle.evaluate(el=>{
    const rect=el.getBoundingClientRect(), css=getComputedStyle(el), hit=document.elementFromPoint(rect.x+rect.width/2,rect.y+rect.height/2);
    const structure=e=>e?{tag:e.tagName,type:e.type||'',role:e.getAttribute('role')||'',automation:e.getAttribute('data-automation-id')||'',id:e.id||'',name:e.getAttribute('name')||'',controls:e.getAttribute('aria-controls')||'',owns:e.getAttribute('aria-owns')||''}:null;
    const ancestors=[];for(let e=el.parentElement;e&&ancestors.length<4;e=e.parentElement)ancestors.push(structure(e));
    const form=el.closest('form');
    return {element:structure(el),width:rect.width,height:rect.height,display:css.display,visibility:css.visibility,
      opacity:css.opacity,pointer_events:css.pointerEvents,center_hit:structure(hit),ancestors,
      source_popups:/source--source$/.test(el.id||'')?[...document.querySelectorAll('[role="listbox"]')].filter(p=>p.getBoundingClientRect().width>0).map(p=>({id:p.id,role:p.getAttribute('role'),label:p.getAttribute('aria-label'),
        owned:!!el.closest('[data-automation-id="multiSelectContainer"]')?.contains(p),
        options:[...p.querySelectorAll('[data-automation-id="promptOption"]')].map(o=>({label:o.getAttribute('data-automation-label')||o.innerText,parent:o.parentElement?.getAttribute('data-automation-id')}))})):[],
      form_email_count:form?.querySelectorAll('[data-automation-id="email"]').length||0,
      form_password_count:form?.querySelectorAll('input[type="password"]').length||0,
      form_submit_count:form?.querySelectorAll('input[type="submit"],button[type="submit"]').length||0};
  });
}

async function ownedAuthSubmitWidget(handle) {
  const widget=await handle.evaluateHandle(el=>{
    const host=location.hostname;
    if(!(/(^|\.)myworkdayjobs\.com$/i.test(host)||(host==='127.0.0.1'&&document.title.startsWith('Workday'))))return null;
    const aid=el.getAttribute('data-automation-id');
    if(!['signInSubmitButton','createAccountSubmitButton'].includes(aid)||String(el.type).toLowerCase()!=='submit')return null;
    const visible=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0&&getComputedStyle(e).visibility!=='hidden';};
    const dialogs=[...document.querySelectorAll('[role="dialog"],[role="alertdialog"]')].filter(visible);
    if(dialogs.length>1||(dialogs.length===1&&!dialogs[0].contains(el)))return null;
    const form=el.closest('form');
    if(!form||form.querySelectorAll('[data-automation-id="email"]').length!==1||!form.querySelector('[data-automation-id="password"]'))return null;
    const native=[...form.querySelectorAll('input[type="submit"],button[type="submit"]')];
    if(native.length!==1||native[0]!==el)return null;
    const rect=el.getBoundingClientRect(),hit=document.elementFromPoint(rect.x+rect.width/2,rect.y+rect.height/2);
    const sibling=hit?.closest('[data-automation-id="click_filter"][role="button"]');
    const authOwner=sibling?.closest('[data-automation-id="noCaptchaWrapper"]');
    // Workday's public auth action overlays its native button. Actuate that
    // observed action normally; do not remove the filter or invoke submit JS.
    if(sibling && authOwner && form.contains(authOwner) && authOwner.contains(el)
        && sibling.closest('form')===form && visible(sibling)
        && sibling.getAttribute('aria-disabled')!=='true'
        && authOwner.querySelectorAll('input[type="submit"],button[type="submit"]').length===1)
      return sibling;
    const wrapper=el.parentElement?.closest('button,[role="button"],label');
    if(!wrapper||!form.contains(wrapper)||!wrapper.contains(el)||!visible(wrapper)||wrapper.disabled)return null;
    const text=(wrapper.innerText||wrapper.getAttribute('aria-label')||'').replace(/\s+/g,' ').trim();
    if(!/^(sign in|create account|submit)?$/i.test(text))return null;
    // Choose an owned visible widget BEFORE any click when CSS proves that
    // its native input cannot receive pointer events. Never retry a timed-out
    // click: it could already have submitted credentials.
    if(getComputedStyle(el).pointerEvents==='none'||rect.width===0||rect.height===0||(hit&&hit!==el&&wrapper.contains(hit)))return wrapper;
    return null;
  });
  const element=widget.asElement();
  if(!element){await widget.dispose();return null;}
  return element;
}

async function ownedAuthKeyboardAction(handle) {
  return handle.evaluate(el=>{
    const workday=/(^|\.)myworkdayjobs\.com$/i.test(location.hostname)||(location.hostname==='127.0.0.1'&&document.title.startsWith('Workday'));
    if(!workday||!['signInSubmitButton','createAccountSubmitButton'].includes(el.getAttribute('data-automation-id'))||el.type!=='submit'||el.disabled)return false;
    const form=el.closest('form');
    if(!form||form.querySelectorAll('[data-automation-id="email"]').length!==1||!form.querySelector('[data-automation-id="password"]')
        ||form.querySelectorAll('input[type="submit"],button[type="submit"]').length!==1)return false;
    if([...form.querySelectorAll('input,select,textarea')].some(f=>!['email','password','verifyPassword'].includes(f.getAttribute('data-automation-id'))&&f.type!=='submit'))return false;
    if(document.querySelector('iframe[title*="captcha" i],[data-automation-id="noCaptchaWrapper"]')||/verify you are human|human verification|verification code/i.test(form.innerText))return false;
    const r=el.getBoundingClientRect(),hit=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
    const cover=hit?.closest('[data-automation-id="click_filter"][role="button"]');
    return !!(cover&&cover.parentElement===el.parentElement&&cover.closest('form')===form
      && /^(submit|sign in|create account)$/i.test((cover.getAttribute('aria-label')||cover.innerText||'').trim()));
  });
}

async function toolClick(params) {
  const s = requireSession();
  let target = null;
  if (params.field_id) {
    const resolved = await resolveControl(s, String(params.field_id));
    if (resolved.raw.control !== 'button') {
      const e = new Error(`field ${params.field_id} is not a button`);
      e.code = 'invalid_value';
      throw e;
    }
    target = { handle: resolved.handle, frame: resolved.frame, label: resolved.raw.label };
  } else {
    target = await findButtonHandle(s, params);
  }
  if (!target) {
    const e = new Error(`button not found: ${params.label || params.field_id || ''}`);
    e.code = 'control_not_found';
    throw e;
  }
  if (isSubmitLabel(target.label, { allowEntryApply: params.allow_entry_apply === true })) {
    const e = new Error(`refusing to click final-submission control: "${target.label}"`);
    // L43 anchor path: anchors reaching toolClick re-check here.
    e.code = 'submit_not_allowed';
    e.ready_for_final_review = true;
    throw e;
  }
  const authWidget=await ownedAuthSubmitWidget(target.handle);
  try {
    if(!authWidget&&await ownedAuthKeyboardAction(target.handle))await target.handle.press('Enter',{timeout:1500});
    else await (authWidget || target.handle).click({ timeout: 1500 });
  } catch(error) {
    error.code=error.code || 'click_not_actuated_or_uncertain';
    throw error;
  } finally {if(authWidget)await authWidget.dispose();}
  await target.frame.waitForTimeout(SETTLE_MS);
  const { fp } = await refreshCache(s);
  return { clicked: target.label, fingerprint: fp };
}

async function toolContinue(params) {
  const s = requireSession();
  const before = s.lastFingerprint;
  const workdayPage = /(^|\.)myworkdayjobs\.com$/i.test(new URL(s.page.url()).hostname)
    || (/^127\.0\.0\.1$/i.test(new URL(s.page.url()).hostname)
      && /workday_legion_next\.html/i.test(s.page.url()));
  // Prefer an explicit continue-labeled control; never a submit-labeled one.
  let best = null;
  const frames = s.page.frames().filter(frame => !isLeverHost(frame.url()) && !isIcimsHost(frame.url()));
  const legionCandidates = [];
  outer: for (const frame of frames) {
    let handles = [];
    try { handles = await frame.$$('button, input[type="submit"], input[type="button"], [role="button"]'); } catch { continue; }
    for (const h of handles.slice(0, 60)) {
      let text = '';
      try { text = ((await h.innerText().catch(() => '')) || (await h.getAttribute('value').catch(() => '')) || '').replace(/\s+/g, ' ').trim(); } catch { continue; }
      // Entry-only Apply is router-owned. It must neither be clicked by the
      // generic continue path nor make this public posting page look ready.
      if (!text && workdayPage) {
        const aid = await h.getAttribute('data-automation-id').catch(() => '');
        if (aid === 'pageFooterNextButton' && await h.evaluate((el) => !!el.closest('form, [role="dialog"], main') && !el.closest('header, nav, [role="banner"]'))) {
          if (await h.isVisible()) legionCandidates.push({ handle: h, frame, label: 'Save and Continue' });
        }
      }
      if (!text || isSubmitLabel(text) || text.toLowerCase().trim() === 'apply') continue;
      if (workdayPage && !(await h.evaluate((el) => !!el.closest('form, [role="dialog"], main') && !el.closest('header, nav, [role="banner"]')))) continue;
      let visible = false;
      try { visible = await h.isVisible(); } catch { visible = false; }
      if (!visible) continue;
      if (isContinueLabel(text)) { best = { handle: h, frame, label: text }; break outer; }
    }
  }
  if (!best && legionCandidates.length === 1) best = legionCandidates[0];
  if (!best) {
    const state = await toolPageState();
    const workday = /(^|\.)myworkdayjobs\.com$/i.test(new URL(s.page.url()).hostname)
      || (/^127\.0\.0\.1$/i.test(new URL(s.page.url()).hostname)
        && /^Workday/i.test(state.title || ''));
    // S8-C04: a visible Submit elsewhere is not proof of Review. On Workday
    // the ACTIVE review page carries a full-phrase title ("Review Your
    // Application", "Review and Submit", ...). A bare "Review" sidebar
    // step only qualifies when no required question remains (mirroring the
    // Python review gate); a titled section still asking required questions
    // is never final review, however its nav labels read.
    const workdayHeadings = (state.active_headings || []).map((heading) => String(heading || ''));
    const workdayReviewTitle = workdayHeadings.some((heading) =>
      /review your application|review application|review and submit|confirm your application|review your details/i.test(heading));
    // F3 (Phase 8C review): a bare "Review" beside an active section title
    // is the sidebar step, not the page. Only an untitled page (submit
    // control, nothing required left to ask) still qualifies.
    const workdaySectionActive = workdayHeadings.some((heading) =>
      /application questions|voluntary disclosures|self.identification|equal opportunity|diversity/i.test(heading));
    let workdayReviewReady = workdayReviewTitle;
    // The actual Review can include read-only headings for every completed
    // section. Mirror the shared Python classifier: content-owned Review +
    // summary headings + Submit + no editable controls is a Review candidate.
    // Python still independently verifies validation and unresolved questions.
    const summaryTitled = workdayHeadings.some(heading =>
      /^(my information|my experience|application questions|voluntary disclosures)/i.test(heading));
    const editableControls = new Set(['textbox', 'textarea', 'select', 'combobox', 'listbox',
      'multiselect', 'radio', 'checkbox', 'toggle', 'file_upload']);
    const editablePresent = (s.fieldsCache || []).some(field =>
      field.visible && !field.disabled && editableControls.has(field.control));
    if (summaryTitled && !editablePresent && workdayHeadings.some(heading => /\breview\b/i.test(heading))) {
      workdayReviewReady = true;
    }
    if (!workdayReviewReady && !workdaySectionActive && workdayHeadings.some((heading) => /\breview\b/i.test(heading))) {
      try {
        workdayReviewReady = !(await s.page.evaluate(() => {
          const els = [...document.querySelectorAll('input,select,textarea,[role="combobox"],[role="listbox"],[role="radiogroup"]')];
          return els.some((el) => {
            if (!el.matches('[required],[aria-required="true"]')) return false;
            try {
              const r = el.getBoundingClientRect();
              return r.width > 0 && r.height > 0;
            } catch { return true; }
          });
        }));
      } catch { workdayReviewReady = false; }
    }
    if ((state.submit_buttons || []).length > 0 && (!workday || workdayReviewReady)) {
      return { clicked: null, ready_for_final_review: true, submit_buttons: state.submit_buttons, fingerprint: state.fingerprint };
    }
    const e = new Error('no continue/next control found');
    e.code = 'no_continue_control';
    throw e;
  }
  await best.handle.click({ timeout: Math.min(Number(params.timeout_ms || DEFAULT_TOOL_TIMEOUT_MS), DEFAULT_TOOL_TIMEOUT_MS) });
  const timeout = Math.min(Number(params.timeout_ms || WAIT_CHANGE_TIMEOUT_MS), 30_000);
  const changed = await pollFingerprint(s, before, timeout);
  const { fp } = await refreshCache(s);
  return { clicked: best.label, changed, fingerprint: fp };
}

async function pollFingerprint(s, before, timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    await s.page.waitForTimeout(POLL_MS).catch(() => {});
    let fp = before;
    try {
      const collected = await collectAllFrames(s.page);
      fp = fingerprintOf(collected, s.page.url());
    } catch { /* page may be mid-navigation */ }
    if (fp !== before) return true;
  }
  return false;
}

async function toolNavigate(params) {
  const s = requireSession();
  const url = String(params.url || '');
  if (!/^https?:\/\//i.test(url)) {
    const e = new Error(`unsupported protocol (http/https only): ${url}`);
    e.code = 'unsupported_protocol';
    throw e;
  }
  const before = s.lastFingerprint;
  const timeout = Math.min(Number(params.timeout_ms || NAV_TIMEOUT_MS), 60_000);
  await s.page.goto(url, { waitUntil: 'domcontentloaded', timeout });
  await s.page.waitForTimeout(SETTLE_MS);
  s.url = s.page.url();
  const { fp, fields } = await refreshCache(s);
  return { url: s.url, changed: fp !== before, fingerprint: fp, fields_count: fields.length };
}

async function toolWaitForChange(params) {
  const s = requireSession();
  const before = String(params.last_fingerprint || s.lastFingerprint || '');
  const timeout = Math.min(Number(params.timeout_ms || WAIT_CHANGE_TIMEOUT_MS), 60_000);
  const changed = await pollFingerprint(s, before, timeout);
  const state = await toolPageState();
  return { changed, fingerprint: state.fingerprint, page_state: state };
}

async function toolValidationErrors() {
  const s = requireSession();
  const { collected } = await refreshCache(s);
  const issues = [];
  let position = 0;
  for (const fr of collected.frames || []) {
    for (const f of fr.fields || []) {
      const field = (s.fieldsCache || [])[position++];
      if (f.invalid || (f.required && !f.value && f.control !== 'button' && f.control !== 'file_upload')) {
        // Only report required-empty when the page already shows error text;
        // otherwise bare required fields would all be "errors" before submit.
        if (f.invalid) issues.push({ field_id: field?.field_id || null,
          label: f.group_label || f.label, message: 'marked invalid by the page', frame: fr.id });
      }
    }
  }
  for (const msg of collected.validation || []) {
    issues.push({ field_id: null, label: '', message: msg, frame: 'main' });
  }
  // Link messages to fields by label overlap where possible.
  const fields = s.fieldsCache || [];
  for (const issue of issues) {
    if (!issue.field_id && issue.label) {
      const match = fields.find((f) => f.label && f.label.toLowerCase() === issue.label.toLowerCase());
      if (match) issue.field_id = match.field_id;
    }
  }
  return { issues };
}

async function workdayUploadAcknowledgement(handle, filename) {
  return handle.evaluate((el, expected) => {
    const owner = el.closest('[data-automation-id="attachments-FileUpload"]');
    if (!owner || !el.isConnected) return null;
    const norm = value => String(value || '').trim().toLowerCase();
    const visible = node => {
      const r = node.getBoundingClientRect();
      return r.width > 0 && r.height > 0 && getComputedStyle(node).visibility !== 'hidden';
    };
    const rows = [...owner.querySelectorAll('[data-automation-id="file-upload-item"]')];
    const matching = rows.filter(row => norm(row.querySelector('[data-automation-id="file-upload-item-name"]')?.textContent) === norm(expected));
    const complete = matching.filter(row => [...row.querySelectorAll('[data-automation-id="file-upload-successful"]')].some(visible));
    return { total: rows.length, matching: matching.length, complete: complete.length };
  }, filename).catch(() => null);
}

async function toolUpload(params) {
  const s = requireSession();
  const fieldId = String(params.field_id || '');
  const filePath = String(params.file_path || '');
  if (!filePath) {
    const e = new Error('file_path is required');
    e.code = 'invalid_value';
    throw e;
  }
  const roots = String(process.env.GCE_BROWSER_UPLOAD_ROOTS || '')
    .split(path.delimiter).map((r) => r.trim()).filter(Boolean);
  const resolved = path.resolve(filePath);
  const allowed = roots.length === 0
    ? true
    : roots.some((r) => resolved === path.resolve(r) || resolved.startsWith(path.resolve(r) + path.sep));
  if (!allowed) {
    const e = new Error(`upload path not in allowed roots: ${filePath}`);
    e.code = 'upload_not_allowed';
    throw e;
  }
  if (!fs.existsSync(resolved)) {
    const e = new Error(`upload file does not exist: ${filePath}`);
    e.code = 'file_not_found';
    throw e;
  }
  const { handle, frame, raw } = await resolveControl(s, fieldId);
  if (raw.control !== 'file_upload') {
    const e = new Error(`field ${fieldId} is not a file upload`);
    e.code = 'invalid_value';
    throw e;
  }
  const base = path.basename(resolved);
  const expectedDigest = params.approved_digest;
  let upload = resolved;
  let attachedDigest = '';
  if (expectedDigest !== undefined) {
    const buffer = fs.readFileSync(resolved);
    attachedDigest = 'sha256:' + crypto.createHash('sha256').update(buffer).digest('hex');
    if (attachedDigest !== expectedDigest) {
      const e = new Error('upload bytes differ from approved resume');
      e.code = 'upload_digest_mismatch';
      throw e;
    }
    upload = { name: base, mimeType: 'application/pdf', buffer };
  }
  const beforeAck = await workdayUploadAcknowledgement(handle, base);
  // Hidden slot (Workday hides input[type=file] behind a visible "Select
  // files" picker): attach through the NATIVE file chooser — click the
  // picker widget and hand it the file. That is the path that actually
  // uploads on GE; direct setInputFiles stays as the visible-input route and
  // as a fallback.
  let attachMode = 'setInputFiles';
  let chooserDone = false;
  const hidden = await handle.evaluate((el) => {
    const r = el.getBoundingClientRect();
    return !r.width || !r.height;
  }).catch(() => false);
  if (hidden) {
    chooserDone = await clickFilePickerAndSet(s, handle, upload).catch(() => false);
    if (chooserDone) attachMode = 'filechooser';
  }
  if (!chooserDone) {
    await handle.setInputFiles(upload);
  }
  await frame.waitForTimeout(SETTLE_MS);
  let filesLength = 0;
  let echoedName = null;
  try {
    filesLength = await handle.evaluate((el) => (el.files ? el.files.length : 0));
    if (filesLength > 0) {
      echoedName = await handle.evaluate((el) => (el.files && el.files[0] ? el.files[0].name : null));
    }
  } catch { filesLength = 0; }
  if (filesLength < 1 && chooserDone) {
    // The picker may feed a sibling input (the chooser routes to the widget's
    // own input): accept a file registered on ANY file input in the frame.
    const any = await frame.evaluate(() => {
      const ins = Array.from(document.querySelectorAll('input[type="file"]'));
      let count = 0;
      let name = null;
      for (const el of ins) {
        if (el.files && el.files.length > 0) {
          count = Math.max(count, el.files.length);
          if (!name && el.files[0]) name = el.files[0].name;
        }
      }
      return { count, name };
    }).catch(() => ({ count: 0, name: null }));
    if (any.count > 0) {
      filesLength = any.count;
      echoedName = any.name;
    }
  }
  if (filesLength < 1 && chooserDone && beforeAck === null) {
    // Chooser did not register on this input: fall back to setInputFiles.
    // Structured Workday widgets clear the picker during XHR; wait for their
    // acknowledgement instead of injecting the same file a second time.
    await handle.setInputFiles(upload).catch(() => {});
    await frame.waitForTimeout(SETTLE_MS);
    try {
      filesLength = await handle.evaluate((el) => (el.files ? el.files.length : 0));
      if (filesLength > 0) {
        echoedName = await handle.evaluate((el) => (el.files && el.files[0] ? el.files[0].name : null));
      }
    } catch { filesLength = 0; }
  }
  if (beforeAck !== null) {
    // Workday clears input.files while its asynchronous upload is in flight.
    // Wait for a NEW exact-filename success in THIS widget. A filename alone,
    // a neighboring widget, or an older successful duplicate is not proof.
    filesLength = 0;
    let ack = null;
    const deadline = Date.now() + 6000;
    do {
      ack = await workdayUploadAcknowledgement(handle, base);
      if (ack && ack.complete > beforeAck.matching) {
        filesLength = 1;
        echoedName = base;
        attachMode += '+echo';
        break;
      }
      await frame.waitForTimeout(250);
    } while (Date.now() < deadline);
    if (!filesLength && ack && ack.total > beforeAck.total) {
      const e = new Error('new upload item is present but its exact successful acknowledgement is not verified');
      e.code = ack.matching > beforeAck.matching ? 'upload_pending' : 'upload_unverified';
      throw e; // Do not re-upload while an existing item may still complete.
    }
  }
  if (filesLength < 1) {
    const e = new Error(`attach failed: input.files is empty after upload for ${fieldId}`);
    e.code = 'attach_failed';
    throw e;
  }
  await refreshCache(s);
  return { field_id: fieldId, filename: base, files_attached: filesLength, echoed_name: echoedName, attach_mode: attachMode, attached_digest: attachedDigest };
}

// Click the visible file-picker widget next to a hidden input[type=file] and
// feed the native file chooser (Workday's "Select files" button). Returns
// false when no safe picker widget is found — the caller then falls back to
// setInputFiles. Never clicks generic action buttons (Delete/Save): only
// file-picker text or the input's own label.
async function clickFilePickerAndSet(s, handle, upload) {
  const pickerHandle = await handle.evaluateHandle((el) => {
    const vis = (e) => {
      if (!e || !e.getBoundingClientRect) return false;
      const r = e.getBoundingClientRect();
      const cs = window.getComputedStyle(e);
      return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none';
    };
    const isPicker = (e) => {
      const aria = (e.getAttribute && e.getAttribute('aria-label') || '').toLowerCase();
      const txt = ((e.innerText || e.textContent || '') + ' ' + aria).toLowerCase();
      return /select files?|choose files?|browse|upload|add (a )?file|file select/.test(txt);
    };
    let n = el.parentElement;
    for (let up = 0; up < 4 && n; up++, n = n.parentElement) {
      const cands = n.querySelectorAll('button, [role="button"], label, a, span');
      for (const c of cands) {
        if (c !== el && vis(c) && isPicker(c)) return c;
      }
      if (el.id) {
        try {
          const lab = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
          if (lab && vis(lab)) return lab;
        } catch { /* keep searching */ }
      }
      const own = el.closest ? el.closest('label') : null;
      if (own && vis(own)) return own;
    }
    return null;
  }).catch(() => null);
  const picker = pickerHandle && pickerHandle.asElement ? pickerHandle.asElement() : null;
  if (!picker) return false;
  const chooserP = s.page.waitForEvent('filechooser', { timeout: 5000 }).catch(() => null);
  await picker.click({ timeout: 5000 }).catch(() => {});
  const chooser = await chooserP;
  if (!chooser) return false;
  await chooser.setFiles(upload);
  return true;
}

async function workdayAttachmentInventory(handle) {
  return handle.evaluate(el => {
    const selector = '[data-automation-id="attachments-FileUpload"]';
    const owner = el.matches(selector) ? el : el.closest(selector);
    if (!owner || !el.isConnected) return { supported: false };
    const visible = node => {
      const rect = node.getBoundingClientRect();
      return rect.width > 0 && rect.height > 0 && getComputedStyle(node).visibility !== 'hidden';
    };
    const rows = [...owner.querySelectorAll('[data-automation-id="file-upload-item"]')]
      .filter(row => row.closest(selector) === owner && visible(row));
    const items = rows.map(row => ({
      filename: String(row.querySelector('[data-automation-id="file-upload-item-name"]')?.textContent || '').trim(),
      successful: [...row.querySelectorAll('[data-automation-id="file-upload-successful"]')].some(visible),
    }));
    const busy = owner.getAttribute('aria-busy') === 'true'
      || [...owner.querySelectorAll('[aria-busy="true"],[role="progressbar"]')].some(visible);
    return { supported: true, complete: visible(owner) && !busy && items.every(item => !!item.filename), items };
  }).catch(() => ({ supported: true, complete: false, items: [] }));
}

async function toolWorkdayAttachmentsSnapshot() {
  const s = requireSession();
  const owners = await s.page.$$('[data-automation-id="attachments-FileUpload"]');
  const widgets = [];
  s.attachmentOwners = new Map();
  for (const owner of owners.slice(0, 20)) {
    if (!(await owner.isVisible())) continue;
    const parts = await owner.evaluate(el => {
      const parts = [];
      let node = el;
      for (let up = 0; up < 4 && node; up++, node = node.parentElement) {
        if (['BODY', 'MAIN', 'FORM'].includes(node.tagName)
            || node.querySelectorAll('[data-automation-id="attachments-FileUpload"]').length > (node === el ? 0 : 1)) break;
        parts.push(node.getAttribute('data-automation-id') || '');
        // File names do not establish slot meaning. Exclude saved-row text,
        // and never borrow another widget's Resume heading through an ancestor.
        const copy = node.cloneNode(true);
        copy.querySelectorAll('[data-automation-id="file-upload-item"]').forEach(row => row.remove());
        parts.push(String(copy.textContent || '').slice(0, 500));
      }
      return parts;
    });
    const widgetId = crypto.randomUUID();
    s.attachmentOwners.set(widgetId, owner);
    widgets.push({ widget_id: widgetId, kind: classify_file_control({ contextParts: parts }).kind,
                   ...await workdayAttachmentInventory(owner) });
  }
  return { supported: true, complete: owners.length <= 20, widgets };
}

async function toolRemoveDuplicateAttachment(params) {
  const s = requireSession();
  const refuse = () => {
    const error = new Error('exact owned duplicate recovery predicates did not match; nothing removed');
    error.code = 'attachment_recovery_refused'; throw error;
  };
  const filename = String(params.filename || '');
  const count = Number(params.expected_count);
  const owner = s.attachmentOwners?.get(String(params.widget_id || ''));
  if (!owner || !filename || path.basename(filename) !== filename || params.keep_one !== true
      || !Number.isInteger(count) || count < 2 || count > 20) return refuse();
  const valid = inventory => inventory.complete && inventory.items?.length === count
    && inventory.items.every(item => item.filename === filename && item.successful);
  if (!valid(await workdayAttachmentInventory(owner))) return refuse();
  let target = null;
  // Rows are equivalent by their exact filename and successful owned state.
  // No list index or unrelated Delete button identifies a removable record.
  for (const row of await owner.$$('[data-automation-id="file-upload-item"]')) {
    const same = await row.evaluate((el, expected) =>
      String(el.querySelector('[data-automation-id="file-upload-item-name"]')?.textContent || '').trim() === expected,
      filename);
    if (!same || !(await row.isVisible())) continue;
    const candidates = [];
    for (const button of await row.$$('button,[role="button"]')) {
      const label = String(await button.getAttribute('aria-label') || await button.getAttribute('title')
        || await button.innerText().catch(() => '')).trim();
      if (/^(remove|delete)\b/i.test(label) && !isSubmitLabel(label) && await button.isVisible()
          && await button.isEnabled() && (await button.getAttribute('type')) !== 'submit') candidates.push(button);
    }
    if (candidates.length === 1) { target = candidates.find(Boolean); break; }
  }
  if (!target || !valid(await workdayAttachmentInventory(owner))) return refuse();
  await rejectNativeSubmitFieldTrigger(target);
  await target.click({ timeout: 1500 });
  const deadline = Date.now() + 5000;
  do {
    await s.page.waitForTimeout(250);
    const after = await workdayAttachmentInventory(owner);
    if (after.complete && after.items?.length === count - 1
        && after.items.every(item => item.filename === filename && item.successful)) {
      await refreshCache(s);
      return { removed: 1, remaining: count - 1, kept_one: true };
    }
  } while (Date.now() < deadline);
  const error = new Error('duplicate removal was clicked but the exact remaining inventory is unverified; re-observe before another action');
  error.code = 'attachment_recovery_unverified'; throw error;
}

// W12 (T1/T2): deterministic file-slot classification from the shared module.
async function toolFileControl(params) {
  const s = requireSession();
  const fieldId = String(params.field_id || '');
  const { handle, raw } = await resolveControl(s, fieldId);
  if (raw.control !== 'file_upload') {
    const e = new Error(`field ${fieldId} is not a file upload`);
    e.code = 'invalid_value';
    throw e;
  }
  const meta = {
    label: raw.label || '',
    name: raw.name || '',
    accept: raw.accept || '',
    ariaLabel: raw.aria_label || raw.ariaLabel || '',
  };
  // Slot context: Workday-style pickers carry no label/name/accept at all
  // (live GE slot: all four empty => kind=other => the walk would refuse the
  // resume slot). Capture, most-local-first: each ancestor's
  // data-automation-id (structured section signals like "resumeSection"),
  // then its visible text, then the nearest preceding heading — the
  // classifier looks for the section's own wording without guessing from
  // page-wide text.
  try {
    meta.contextParts = await handle.evaluate((el) => {
      const norm = (t) => String(t == null ? '' : t).replace(/\s+/g, ' ').trim();
      const parts = [];
      const seen = {};
      const push = (t) => { const v = norm(t); if (v && !seen[v]) { seen[v] = 1; parts.push(v); } };
      let n = el.parentElement;
      for (let up = 0; up < 5 && n; up++, n = n.parentElement) {
        const aid = n.getAttribute && n.getAttribute('data-automation-id');
        if (aid) push('automation:' + aid);
        push(String(n.innerText || n.textContent || '').slice(0, 200));
      }
      // Nearest preceding heading/legend (section title).
      try {
        const hs = document.querySelectorAll('h1, h2, h3, h4, h5, h6, legend, [role="heading"]');
        let best = '';
        for (const h of hs) {
          if (el.compareDocumentPosition(h) & 4) break; // heading is after the control
          const t = norm(h.innerText || h.textContent || '');
          if (t) best = t;
        }
        if (best) push('heading:' + best);
      } catch { /* headings are optional */ }
      return parts;
    });
  } catch { meta.contextParts = []; }
  // Saved Workday files belong to this exact picker, independently of the
  // Delete button's accessible wording. Neighbor widgets cannot prove reuse.
  const attachments = await workdayAttachmentInventory(handle);
  return { field_id: fieldId, ...classify_file_control(meta), attachments,
    context: (meta.contextParts || []).join(' || ').slice(0, 800) };
}

async function toolScreenshot(params) {
  const s = requireSession();
  if (s.screenshots >= MAX_SCREENSHOTS) {
    const e = new Error('screenshot budget exhausted for this session');
    e.code = 'budget_exceeded';
    throw e;
  }
  const roots = String(process.env.GCE_BROWSER_UPLOAD_ROOTS || '')
    .split(path.delimiter).map((r) => r.trim()).filter(Boolean);
  let dest = params.path ? path.resolve(String(params.path)) : null;
  if (dest) {
    const allowed = roots.length === 0 ? true : roots.some((r) => dest === path.resolve(r) || dest.startsWith(path.resolve(r) + path.sep));
    if (!allowed) {
      const e = new Error('screenshot path not in allowed roots');
      e.code = 'upload_not_allowed';
      throw e;
    }
  } else {
    const dir = roots[0] || process.cwd();
    dest = path.join(path.resolve(dir), `browser-${s.session_id}-${s.screenshots + 1}.png`);
  }
  await s.page.screenshot({ path: dest });
  s.screenshots += 1;
  return { path: dest };
}

async function toolSessionInfo() {
  const s = requireSession();
  let storageState = null;
  if (!s.leverStorageBlocked && !observedLeverUrl(s.page)
          && !s.ashbyStorageBlocked && !observedAshbyUrl(s.page)
          && !s.icimsStorageBlocked && !observedIcimsUrl(s.page)) {
    try {
      const snapshot = await s.context.storageState();
      if (!s.leverStorageBlocked && !snapshot.cookies.some(leverCookie) && !snapshot.origins.some(leverOrigin)
          && !s.ashbyStorageBlocked && !snapshot.cookies.some(ashbyCookie) && !snapshot.origins.some(ashbyOrigin)
          && !s.icimsStorageBlocked && !snapshot.cookies.some(icimsCookie) && !snapshot.origins.some(icimsOrigin)) {
        storageState = snapshot;
      }
    } catch { storageState = null; }
  }
  return {
    session_id: s.session_id, url: s.page.url(), opened_at: s.opened_at,
    fingerprint: s.lastFingerprint || null,
    fields_cached: (s.fieldsCache || []).length,
    screenshots_taken: s.screenshots,
    storage_state: storageState,
    note: 'storage_state restores cookies/localStorage only; page position, uploads, and in-flight form state are NOT restored after process death.',
  };
}

/* ------------------------------------------------------------------ */
/* Dispatch                                                            */
/* ------------------------------------------------------------------ */

const TOOLS = {
  ping: async () => ({ pong: true }),
  open: toolOpen,
  icims_observe: () => observeIcims(requireSession()),
  icims_enter: params => enterIcims(requireSession(), params),
  icims_fill: params => fillIcims(requireSession(), params),
  icims_attach: params => attachIcims(requireSession(), params),
  lever_observe: () => observeLever(requireSession()),
  lever_enter: params => enterLever(requireSession(), params),
  lever_fill: params => fillLever(requireSession(), params),
  lever_attach: params => attachLever(requireSession(), params),
  ashby_observe: () => observeAshby(requireSession()),
  ashby_enter: params => enterAshby(requireSession(), params),
  ashby_fill: params => fillAshby(requireSession(), params),
  ashby_attach: params => attachAshby(requireSession(), params),
  snapshot: toolSnapshot,
  list_fields: toolListFields,
  navigate: toolNavigate,
  page_state: toolPageState,
  page_text: toolPageText,
  workday_applications: toolWorkdayApplications,
  workday_draft_entry: params=>toolWorkdayApplications({...params,_draft_entry:true}),
  control_observation: toolControlObservation,
  review_values: toolReviewValues,
  edit_review_question: toolEditReviewQuestion,
  current_url: toolCurrentUrl,
  answer_field: toolAnswerField,
  field_options: toolFieldOptions,
  workday_source_select: toolWorkdaySourceSelect,
  workday_history_snapshot: toolWorkdayHistorySnapshot,
  workday_review_employment: toolWorkdayReviewEmployment,
  workday_history_act: toolWorkdayHistoryAct,
  click: toolClick,
  dismiss_overlays: toolDismissOverlays,
  continue: toolContinue,
  upload: toolUpload,
  file_control: toolFileControl,
  workday_attachments_snapshot: toolWorkdayAttachmentsSnapshot,
  remove_duplicate_attachment: toolRemoveDuplicateAttachment,
  validation_errors: toolValidationErrors,
  wait_for_change: toolWaitForChange,
  screenshot: toolScreenshot,
  session_info: toolSessionInfo,
  close: async () => { const hadSession = Boolean(session); await closeSession(); return { closed: hadSession }; },
};

async function dispatch(line) {
  let msg;
  try {
    msg = JSON.parse(line);
  } catch {
    out({ id: null, ok: false, error: { code: 'invalid_request', message: 'request is not valid JSON' } });
    return;
  }
  const { id, tool, params } = msg;
  if (tool === 'shutdown') {
    await closeSession();
    out({ id, ok: true, result: { shutdown: true } });
    process.exit(0);
  }
  const fn = TOOLS[tool];
  if (!fn) {
    err(id, 'unknown_tool', `unknown browser tool: ${tool}`);
    return;
  }
  try {
    if (session && (session.icimsStorageBlocked || observedIcimsUrl(session.page)) && ![
      'ping', 'open', 'close', 'session_info', 'current_url', 'screenshot', 'page_state',
      'icims_observe', 'icims_enter', 'icims_fill', 'icims_attach',
    ].includes(tool)) {
      return err(id, 'icims_scope_required', 'this iCIMS session admits only dedicated preparation tools');
    }
    if (session && (session.leverTarget || observedLeverUrl(session.page)) && ![
      'ping', 'open', 'close', 'session_info', 'current_url', 'screenshot', 'page_state',
      'lever_observe', 'lever_enter', 'lever_fill', 'lever_attach',
    ].includes(tool)) {
      return err(id, 'lever_scope_required', 'this Lever session admits only dedicated preparation tools');
    }
    if (session && (session.ashbyTarget || observedAshbyUrl(session.page)) && ![
      'ping', 'open', 'close', 'session_info', 'current_url', 'screenshot', 'page_state',
      'ashby_observe', 'ashby_enter', 'ashby_fill', 'ashby_attach',
    ].includes(tool)) {
      return err(id, 'ashby_scope_required', 'this Ashby session admits only dedicated preparation tools');
    }
    const waitExtra = tool === 'wait_for_change'
      ? Math.min(Number((params || {}).timeout_ms || WAIT_CHANGE_TIMEOUT_MS) + 10_000, 120_000)
      : tool === 'continue'
        ? Math.min(Number((params || {}).timeout_ms || WAIT_CHANGE_TIMEOUT_MS) + 15_000, 120_000)
        : Math.min(Number((params || {}).timeout_ms || DEFAULT_TOOL_TIMEOUT_MS), 120_000);
    const result = await Promise.race([
      fn(params || {}),
      new Promise((_, reject) => setTimeout(() => {
        const e = new Error(`browser tool timed out: ${tool}`);
        e.code = 'timeout';
        reject(e);
      }, waitExtra)),
    ]);
    out({ id, ok: true, result });
  } catch (error) {
    const code = (error && error.code) || 'browser_error';
    const message = (error && error.message ? error.message.split('\n')[0] : String(error)).slice(0, 500);
    const extra = {};
    if (error && error.ready_for_final_review) extra.ready_for_final_review = true;
    if (error && error.details) extra.details = error.details;
    err(id, code, message, extra);
  }
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on('line', (line) => {
  if (!line.trim()) return;
  dispatch(line).catch((e) => err(null, 'dispatch_failed', String(e && e.message || e)));
});

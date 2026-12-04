/**
 * application-executor.mjs â€” bounded Playwright executor for ONE authorized
 * application plan.
 *
 * Contract (consumed by src/workflow/application_executor.py):
 *   node application-executor.mjs --plan <plan.json> [--submit] [--timeout=<ms>]
 * prints ONE JSON line:
 *   { status, effects, confirmation_ref?, observed_url?, reason?, question?, kind? }
 *
 * Statuses: dry_run | confirmed | submitted | uncertain | needs_input |
 *           captcha | login | blocked | failed
 *
 * Safety rules (Phase 12):
 *   - This script NEVER decides to apply; it executes only the supplied plan.
 *   - Live submit is refused unless --submit AND GCE_ALLOW_LIVE_SUBMIT=1.
 *   - Approved answers are the ONLY answers filled; any required visible
 *     question without an approved answer returns needs_input (never invented).
 *   - CAPTCHA / login barriers return needs_input-style status; the caller
 *     routes to human input.
 *   - A submit whose outcome is not observably confirmed returns "uncertain"
 *     so the workflow reconciles instead of retrying.
 */

import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { chromium } from 'playwright';
import { withSubmitAuthority } from './submit-authority.mjs';
import { isLeverHost, observedLeverUrl } from './lever-page.mjs';
import { fenceUnverifiedIcims, isIcimsHost, observedIcimsUrl } from './icims-page.mjs';

const NAV_TIMEOUT_MS = 30_000;
const SETTLE_MS = 2_000;
const SUBMIT_SETTLE_MS = 4_000;
const MAX_INPUTS = 60;

const USER_AGENT =
  'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36';

const CAPTCHA_HINTS = ['captcha', 'recaptcha', 'hcaptcha', 'i am not a robot', 'verify you are human', 'cf-challenge'];
const LOGIN_HINTS = ['sign in', 'log in', 'login', 'create an account', 'forgot password'];
const VERIFICATION_HINTS = ['verification code', 'security code', 'one-time passcode', 'one time passcode', 'enter the code', 'authentication code', 'sms code'];
const SUBMIT_HINTS = ['submit application', 'submit', 'apply now', 'send application', 'complete application'];
const CONFIRM_PATTERNS = [
  /thank you/i,
  /application (?:was )?submitted/i,
  /successfully submitted/i,
  /we(?:'ve| have) received/i,
  /your application has been/i,
];

function print(payload) {
  process.stdout.write(`${JSON.stringify(payload)}\n`);
}

function parseArgs(argv) {
  const args = { plan: '', submit: false, timeout: NAV_TIMEOUT_MS };
  for (const arg of argv) {
    if (arg.startsWith('--plan=')) args.plan = arg.slice('--plan='.length);
    else if (arg === '--plan') args._planNext = true;
    else if (args._planNext) {
      args.plan = arg;
      args._planNext = false;
    } else if (arg === '--submit') args.submit = true;
    else if (arg.startsWith('--timeout=')) args.timeout = Number(arg.slice('--timeout='.length)) || args.timeout;
  }
  return args;
}

// Mirror the liveness/fetch-jd private-host guard: only public http(s) hosts.
function privateHostBlocked(raw) {
  let parsed;
  try {
    parsed = new URL(raw);
  } catch {
    return 'invalid_url';
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return 'unsupported_protocol';
  let host = parsed.hostname.toLowerCase();
  if (host.startsWith('[') && host.endsWith(']')) host = host.slice(1, -1);
  if (host.endsWith('.')) host = host.slice(0, -1);
  if (!host.includes('.')) return 'blocked_host';
  const patterns = [
    /^localhost$/,
    /^0\.0\.0\.0$/,
    /^127\./,
    /^10\./,
    /^192\.168\./,
    /^172\.(1[6-9]|2\d|3[01])\./,
    /^169\.254\./,
    /^::1$/,
    /^::$/,
    /^fc[0-9a-f]{2}:/,
    /^fe80:/,
  ];
  return patterns.some((pattern) => pattern.test(host)) ? 'blocked_host' : null;
}

async function labelFor(page, handle) {
  return page.evaluate((element) => {
    if (!element) return '';
    const parts = [
      element.getAttribute('aria-label'),
      element.getAttribute('name'),
      element.getAttribute('placeholder'),
      element.id ? document.querySelector(`label[for="${CSS.escape(element.id)}"]`)?.innerText : '',
      element.closest('label')?.innerText,
    ].filter(Boolean);
    return parts.join(' ').replace(/\s+/g, ' ').trim();
  }, handle);
}

async function isRequired(page, handle) {
  return page.evaluate((element) => Boolean(element && (element.required || element.getAttribute('aria-required') === 'true')), handle);
}

function normalizeLabel(value) {
  return String(value ?? '').toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim();
}

function safeAnswer(value) {
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    if (value.protected === true) return undefined;
    for (const key of ['value', 'label', 'answer', 'text', 'name']) {
      if (value[key] != null && value[key] !== '') return value[key];
    }
    return undefined;
  }
  return value;
}

function answerEntries(plan) {
  const entries = [];
  // Prepared fields preserve typed choice arrays and exact page labels; legacy
  // string answers are a fallback only.
  for (const item of plan.prepared_fields || []) {
    const value = safeAnswer(item.answer);
    if (value === undefined || value === null || value === '') continue;
    if (item.label) entries.push([item.label, value]);
    if (item.canonical_key) entries.push([item.canonical_key, value]);
  }
  for (const item of plan.answers || []) {
    const value = safeAnswer(item.answer);
    if (value === undefined || value === null || value === '') continue;
    entries.push([item.question, value]);
  }
  const normalized = entries.map(([key, value]) => [normalizeLabel(key), value]).filter(([key]) => key);
  // Chrome-artifact scrub (live TRI, 2026-10-12): needs_input rows from
  // earlier failed walks were honestly recorded as answers with the literal
  // value 'na' (question text 'login', 'submit control not found', the
  // executor's own field label 'name Full name ✱'). One of those keys exactly
  // matched the real Full name field and filled it with 'na'. Real candidate
  // answers are never the bare string 'na', so such entries cannot actuate a
  // fill anywhere.
  const cleaned = normalized.filter(([, value]) => String(value).trim().toLowerCase() !== 'na');
  // Dedupe by key, first-wins: answerFor's containment fallback needs an
  // unambiguous lookup, and prepared_fields legitimately contribute the same
  // key twice (label + canonical_key) — treating that as ambiguity broke
  // every fallback match (live: email unresolved while carrying the value).
  const seen = new Map();
  for (const [key, value] of cleaned) if (!seen.has(key)) seen.set(key, value);
  return [...seen.entries()];
}

function answerFor(label, entries) {
  const wanted = normalizeLabel(label);
  if (!wanted) return undefined;
  const exact = entries.find(([key]) => key === wanted);
  if (exact) return exact[1];
  const matches = entries.filter(([key]) => key.length >= 5 && (wanted.includes(key) || key.includes(wanted)));
  return matches.length === 1 ? matches[0][1] : undefined;
}

function normalizeOption(value) {
  return normalizeLabel(value);
}

function answerMatchesOption(answer, option) {
  const normalizedAnswer = normalizeOption(answer);
  const normalizedOption = normalizeOption(option);
  if (normalizedAnswer === normalizedOption) return true;
  const yesNo = { true: 'yes', false: 'no', '1': 'yes', '0': 'no' };
  return (yesNo[normalizedAnswer] || normalizedAnswer) === (yesNo[normalizedOption] || normalizedOption);
}

async function parentGroupLabel(page, handle) {
  return page.evaluate((element) => {
    const group = element.closest('fieldset,[role="radiogroup"],[role="group"]');
    return group?.querySelector('legend')?.innerText || group?.getAttribute('aria-label') || '';
  }, handle);
}

// Lever custom questions render as `cards[<uuid>][fieldN]` inputs with the
// question text in a heading ABOVE the control and no <label> — the name
// attribute leaks through labelFor but can never match a plan key. Mirror
// browser-tools.mjs's questionFallback: the nearest PRECEDING heading/label
// text inside a bounded ancestor walk (read-only).
async function precedingQuestionText(page, handle) {
  return page.evaluate((element) => {
    if (!element) return '';
    let node = element.parentElement;
    // 7 levels: the Lever custom-question container (li.application-question)
    // sits 6 ancestors up from a card radio; its question text lives in
    // div.application-label > div.text (not a heading tag).
    for (let level = 0; level < 7 && node; level++) {
      const cands = [...node.querySelectorAll('h1, h2, h3, h4, [class*="question" i], [class*="label" i]')];
      let best = '';
      for (const h of cands.reverse()) {
        const pos = element.compareDocumentPosition(h);
        if (!(pos & 2)) continue; // only PRECEDING candidates
        if (pos & 8) continue; // skip candidates that CONTAIN the control (option wrapper labels) — their own words are option text, never the question
        const text = (h.innerText || '').replace(/\s+/g, ' ').trim();
        if (text) { best = text; break; }
      }
      if (best) return best;
      node = node.parentElement;
    }
    return '';
  }, handle);
}

async function fillApprovedControls(page, plan, effects) {
  const entries = answerEntries(plan);
  const controls = (await page.$$('input:not([type="hidden"]):not([type="submit"]), textarea, select')).slice(0, MAX_INPUTS);
  const handledRadioGroups = new Set();
  for (const control of controls) {
    const disabled = await control.isDisabled().catch(() => false);
    const visible = await control.isVisible().catch(() => false);
    if (disabled || !visible) continue;
    const tag = await control.evaluate((element) => element.tagName.toLowerCase());
    const type = String(await control.getAttribute('type') || '').toLowerCase();
    let label = await labelFor(page, control);
    // Custom-question fallback keeps Lever card fields resolvable; never
    // applied to radios (option labels come from the wrapping label) or file
    // inputs.
    if (tag === 'textarea' || tag === 'select' || (tag === 'input' && ['text', 'email', 'tel', 'url', 'number'].includes(type))) {
      const question = await precedingQuestionText(page, control);
      // A control's own label that resolves to an approved answer takes
      // precedence over a broad page heading. The fallback remains available
      // for unlabeled custom questions (for example Lever cards).
      if (question && answerFor(label, entries) === undefined) label = question;
    }
    const required = await isRequired(page, control);

  // DBG (remove before live submit)
  if (process.env.GCE_EXEC_DEBUG === '1') console.error('DBG ctl:', tag, type, JSON.stringify(label), 'req=', required, 'ans=', JSON.stringify(answerFor(label, entries)));
    if (type === 'radio') {
      const name = String(await control.getAttribute('name') || await control.getAttribute('id') || label);
      if (handledRadioGroups.has(name)) continue;
      handledRadioGroups.add(name);
      // Lever cards have no fieldset/legend: fall back to the question
      // heading above the card (same fallback the text fields use). The
      // name-attribute label ('cards[uuid][fieldN] Yes') can never match a
      // plan key, so parentGroupLabel must not fail silently into it.
      const groupLabel = (await parentGroupLabel(page, control)) || (await precedingQuestionText(page, control));
      const answer = answerFor(groupLabel || label, entries);
      // DBG (remove before live submit)
      if (process.env.GCE_EXEC_DEBUG === '1') console.error('DBG radio group:', JSON.stringify(groupLabel), 'ans=', JSON.stringify(answer));
      const controlName = await control.getAttribute('name');
      const options = [];
      for (const option of await page.$$('input[type="radio"]')) {
        const optionName = await option.getAttribute('name');
        if ((controlName && optionName === controlName) || (!controlName && option === control)) options.push(option);
      }
      let selected = false;
      for (const option of options) {
        const optionLabel = await labelFor(page, option);
        const value = await option.getAttribute('value') || '';
        if (answer !== undefined && (answerMatchesOption(answer, optionLabel) || answerMatchesOption(answer, value))) {
          await option.check();
          selected = true;
          effects.push('fill');
          break;
        }
      }
      // Single-option cards (live TRI: the export-control acknowledgment's
      // only radio is labelled "I have read and understand the selection
      // criteria.") are opt-ins — the plan answer affirms the question text,
      // never the option label, so no label/value match can fire. With an
      // approved answer present, selecting the ONLY option is the faithful
      // fill; with none, required cards still stop honestly.
      if (!selected && answer !== undefined && options.length === 1) {
        await options[0].check();
        selected = true;
        effects.push('fill');
      }
      if (!selected && required) {
        return { status: 'needs_input', kind: 'unknown', question: groupLabel || label };
      }
      continue;
    }

    const answer = answerFor(label, entries);
    if (tag === 'select') {
      if (answer !== undefined) {
        const options = await control.evaluate((element) => [...element.options].map((option) => ({ value: option.value, label: option.label })));
        if (Array.isArray(answer)) {
          const selected = answer.map((value) => options.find((option) => answerMatchesOption(value, option.label) || answerMatchesOption(value, option.value)));
          if (selected.length && selected.every(Boolean) && await control.evaluate((element) => element.multiple)) {
            await control.selectOption(selected.map((option) => option.value));
            effects.push('fill');
          } else if (required) {
            return { status: 'needs_input', kind: 'unknown', question: label };
          }
          continue;
        }
        const matched = options.find((option) => answerMatchesOption(answer, option.label) || answerMatchesOption(answer, option.value));
        if (matched) {
          await control.selectOption(matched.value);
          effects.push('fill');
        } else if (required) {
          return { status: 'needs_input', kind: 'unknown', question: label };
        }
      } else if (required) {
        return { status: 'needs_input', kind: 'unknown', question: label };
      }
      continue;
    }

    if (type === 'checkbox') {
      // Shared-name checkbox groups (Lever "Check all that apply" cards)
      // carry their question text in the card heading, not in the per-box
      // label — the per-box label is the name attribute plus the option
      // text and can never match a plan key. Use the same fallback chain
      // as the radio branch; the per-box answerFor stays for standalone
      // consent boxes.
      const groupLabel = (await parentGroupLabel(page, control)) || (await precedingQuestionText(page, control));
      const groupAnswer = groupLabel ? answerFor(groupLabel, entries) : undefined;
      const answer = groupAnswer !== undefined ? groupAnswer : answerFor(label, entries);
      if (answer !== undefined) {
        const value = String(await control.getAttribute('value') || '');
        const checked = Array.isArray(answer)
          ? answer.some((item) => answerMatchesOption(item, label) || answerMatchesOption(item, value))
          : (
            ['yes', 'true', '1', 'checked'].includes(normalizeOption(answer))
            || answerMatchesOption(answer, label)
            || answerMatchesOption(answer, value)
          );
        if (checked) await control.check();
        else await control.uncheck();
        effects.push('fill');
      } else if (required) {
        return { status: 'needs_input', kind: 'unknown', question: groupLabel || label };
      }
      continue;
    }

    if (['text', 'email', 'tel', 'url', 'number', ''].includes(type) || tag === 'textarea') {
      if (answer !== undefined && !Array.isArray(answer)) {
        await control.fill(String(answer));
        effects.push('fill');
      } else if (required) {
        return { status: 'needs_input', kind: 'unknown', question: label };
      }
    }
  }
  return null;
}

async function launchBrowser() {
  const options = { headless: true };
  const executablePath = String(process.env.GCE_CHROME_PATH || '').trim();
  if (executablePath) options.executablePath = executablePath;
  try {
    return await chromium.launch(options);
  } catch (error) {
    if (executablePath || !/executable doesn'?t exist/i.test(String(error?.message || error))) throw error;
    return chromium.launch({ headless: true, channel: process.env.GCE_BROWSER_CHANNEL || 'chrome' });
  }
}

async function findSubmit(page) {
  // Search every frame (Lever sometimes renders the apply form in an
  // iframe) and include custom role=button controls. Order: main frame
  // first, then the rest; handle budget bounded like the Python agent.
  const frames = page.frames().filter(frame => !isLeverHost(frame.url()) && !isIcimsHost(frame.url()));
  for (const frame of frames) {
    let handles = [];
    try { handles = await frame.$$('button, input[type="submit"], input[type="button"], [role="button"], a'); } catch { continue; }
    for (const handle of handles.slice(0, 60)) {
      // Text-only submit buttons carry no aria-label/label[for] — read the
      // element's OWN words (innerText, or value for submit inputs) here;
      // labelFor stays field-shaped (scripted for inputs) and must not leak
      // name attributes or option values into button labels.
      const text = (await page.evaluate((el) => {
        if (!el) return '';
        const tag = (el.tagName || '').toLowerCase();
        const raw = tag === 'input'
          ? (el.value || el.getAttribute('aria-label') || '')
          : (el.innerText || el.getAttribute('aria-label') || '');
        return String(raw).replace(/\s+/g, ' ').trim();
      }, handle)).toLowerCase();
      if (text && SUBMIT_HINTS.some((hint) => text.includes(hint))) return handle;
    }
  }
  return null;
}

// G4 session 3 (Palantir/TRI live, 2026-10-12): the executor's simplified
// single-shot walk never left the POSTING page — the application form only
// exists after the "Apply for this Job" entry click, and the consent banner
// must be dismissed with its BUTTON first (the banner's <a> link was what
// hijacked the old overlay dismissal to a cookies/about page). Bounded,
// consent-phrase-exact, never submit-class, never an anchor.
const CONSENT_LABELS = ['dismiss', 'accept', 'accept all', 'accept all cookies', 'i accept', 'got it', 'ok', 'agree', 'allow all', 'allow all cookies', 'reject', 'reject all', 'deny', 'no thanks', 'continue without agreeing', 'consent', 'i understand'];
const ENTRY_LABELS = ['apply', 'apply for this job', 'apply for this role', 'apply for this position'];

// Mirror of browser-tools.mjs's submit-class guard (consent/banner controls
// and the Lever "Apply for this Job" entry anchor are never final submits;
// everything else with a submit hint is).
function isSubmitLabel(label) {
  const t = String(label || '').toLowerCase().trim();
  if (['dismiss', 'accept', 'accept all', 'accept all cookies', 'i accept', 'got it', 'ok', 'agree', 'allow all', 'reject all', 'deny', 'reject'].includes(t)) return false;
  if (t === 'apply for this job' || t === 'apply for this role' || t === 'apply for this position') return false;
  return SUBMIT_HINTS.some((hint) => t.includes(hint));
}

async function handleText(page, handle) {
  return (await labelFor(page, handle)).toLowerCase();
}

// Button/anchor classification text: consent banners, entry anchors and
// submit controls carry their words as inner text (no aria-label, no
// label[for]) — labelFor is field-shaped and returns '' for them. Read the
// element's OWN words here, exactly like findSubmit does.
async function buttonText(page, handle) {
  return page.evaluate((el) => {
    if (!el) return '';
    const tag = (el.tagName || '').toLowerCase();
    const raw = tag === 'input'
      ? (el.value || el.getAttribute('aria-label') || '')
      : (el.innerText || el.getAttribute('aria-label') || '');
    return String(raw).replace(/\s+/g, ' ').trim();
  }, handle);
}

async function dismissConsentBanner(page, baseUrl = '') {
  const frames = page.frames().filter(frame => !isLeverHost(frame.url()) && !isIcimsHost(frame.url()));
  const urlBefore = page.url();
  const clicked = [];
  for (const frame of frames) {
    let handles = [];
    try { handles = await frame.$$('button, [role="button"]'); } catch { continue; }
    for (const h of handles.slice(0, 120)) {
      try { if (await h.evaluate((el) => el.closest('a[href]') !== null)) continue; } catch { continue; }
      const text = (await buttonText(page, h)).toLowerCase();
      if (!text || isSubmitLabel(text)) continue;
      // Live Palantir (2026-10-13): the operator watched a consent-phrase
      // variant navigate to the about-cookies page — an ACCEPT that arrives
      // as "Accept and continue" / "Accept Cookies" with extra words. Match
      // the bounded consent variants exactly (never includes-matching near
      // submit-class wording); real anchors are excluded above.
      const matched = CONSENT_LABELS.some(
        (d) => text === d || text === d + ' cookies' || text === d + ' selection'
          || text === d + ' & continue' || text === d + ' and continue' || text === d + ' all'
      );
      if (!matched) continue;
      try { if (!(await h.isVisible())) continue; } catch { continue; }
      try { await h.click({ force: true }); clicked.push(text); } catch { continue; }
      if (clicked.length >= 3) break; // bounded
    }
    if (clicked.length >= 3) break;
  }
  if (clicked.length) {
    await page.waitForTimeout(SETTLE_MS);
    // Safety net (was a noop — a hijacking click dead-ended the whole walk
    // on the cookies page): a dismissal must never change the page. If it
    // did anyway, go back once so the walk continues on the real posting.
    if (baseUrl && !page.url().startsWith(baseUrl)) {
      try {
        await page.goBack({ waitUntil: 'domcontentloaded', timeout: 5000 });
        await page.waitForTimeout(SETTLE_MS);
      } catch { /* keep the honest state */ }
    }
  }
  return clicked;
}

async function clickApplyEntry(page) {
  const frames = page.frames().filter(frame => !isLeverHost(frame.url()) && !isIcimsHost(frame.url()));
  for (const frame of frames) {
    let handles = [];
    try { handles = await frame.$$('button, input[type="button"], [role="button"], a'); } catch { continue; }
    for (const h of handles.slice(0, 60)) {
      const text = (await buttonText(page, h)).toLowerCase();
      if (!text) continue;
      // A labelled entry control sitting INSIDE a consent/cookie container is
      // banner chrome, never the real entry (cheap containment check).
      try { if (await h.evaluate((el) => !!(el.closest('[class*="cookie" i], [id*="cookie" i], [class*="consent" i], [id*="consent" i], [aria-label*="cookie" i]')))) continue; } catch { continue; }
      // Exact entry phrases only — none of them collides with a final-submit
      // hint ('submit application', 'send application', …), so this can never
      // actuate the real submit. Bare 'apply' is the W13 router-only entry
      // allowance mirrored here (the generic loop needed the same carve-out).
      if (!ENTRY_LABELS.some((d) => text === d)) continue;
      try { if (!(await h.isVisible())) continue; } catch { continue; }
      await h.click({ force: true });
      await page.waitForTimeout(SETTLE_MS + SETTLE_MS);
      return text;
    }
  }
  return null;
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (!args.plan) {
    print({ status: 'failed', reason: 'missing --plan' });
    return;
  }
  let plan;
  try {
    plan = JSON.parse(fs.readFileSync(args.plan, 'utf8'));
  } catch {
    print({ status: 'failed', reason: 'invalid plan json' });
    return;
  }

  const url = String(plan.apply_url || '');
  if (String(plan.ats || '').toLowerCase() === 'lever' || isLeverHost(url)) {
    print({ status: 'blocked', reason: 'Lever requires manual final review on the owned application', effects: [] });
    return;
  }
  if (String(plan.ats || '').toLowerCase() === 'icims' || isIcimsHost(url)) {
    print({ status: 'blocked', reason: 'iCIMS requires manual final review on the owned application', effects: [] });
    return;
  }
  const guard = privateHostBlocked(url);
  if (guard) {
    print({ status: 'blocked', reason: guard });
    return;
  }

  const liveAllowed = process.env.GCE_ALLOW_LIVE_SUBMIT === '1';
  const submit = Boolean(args.submit) && liveAllowed;
  if (submit && !plan._submit_authority) {
    print({ status: 'blocked', reason: 'current submit authority is unavailable', effects: [] });
    return;
  }
  const effects = [];
  let browser;

  try {
    browser = await launchBrowser();
    const context = await browser.newContext({ userAgent: USER_AGENT, locale: 'en-US' });
    const page = await context.newPage();
    let icimsNavigation = '';
    context.on('request', request => {
      if (request.isNavigationRequest() && isIcimsHost(request.url())) icimsNavigation = request.url();
    });
    await fenceUnverifiedIcims(context, url => { icimsNavigation = url; });
    const refusedDedicatedLanding = () => {
      const icimsUrl = icimsNavigation || observedIcimsUrl(page);
      if (icimsUrl) {
        print({ status: 'blocked', reason: 'iCIMS requires fresh verification of the exact hosted application',
          effects, observed_url: icimsUrl });
        return true;
      }
      const leverUrl = observedLeverUrl(page);
      if (!leverUrl) return false;
      print({ status: 'blocked', reason: 'Lever redirect or embedded page requires fresh verification of the exact hosted application',
        effects, observed_url: leverUrl });
      return true;
    };
    await page.goto(url, { waitUntil: 'domcontentloaded', timeout: args.timeout });
    await page.waitForTimeout(SETTLE_MS);
    effects.push('read');
    if (refusedDedicatedLanding()) return;

    const body = (await page.evaluate(() => document.body?.innerText ?? '')).toLowerCase();
    const captcha = CAPTCHA_HINTS.find((hint) => body.includes(hint));
    if (captcha) {
      print({ status: 'captcha', kind: 'captcha', question: captcha, effects, observed_url: page.url() });
      return;
    }
    // G4 session 3 (TRI/Lever live, 2026-10-12): the naive body-text login
    // guard false-positived on the posting page — the JD/footer on Lever
    // hosts literally contains the word "login" even though the guest apply
    // flow has NO auth wall (the Python agent's W23g guest-flow rule already
    // handles this class). A login wall is a hint PLUS an actual auth field
    // (password input or sign-in/create-account email field on a non-entry
    // page). Hints alone on a job/app page are chrome noise — keep walking.
    const login = LOGIN_HINTS.find((hint) => body.includes(hint));
    if (login) {
      const authField = await page.$('input[type="password"]');
      const isAuthPath = /\/login|\/signin|\/sign-in|\/register|\/users\/?/i.test(new URL(page.url()).pathname || '');
      if (authField || isAuthPath) {
        print({ status: 'login', kind: 'login', question: login, effects, observed_url: page.url() });
        return;
      }
    }

    // G4 session 3: dismiss the consent banner (buttons only — the banner
    // link click once hijacked the whole walk to a cookies page), then open
    // the real application form through the posting's entry control. Banner
    // and entry hydrate LATE on a cold load (the 00:07 walk raced both and
    // saw nothing), so bound up to three settle rounds and re-read before
    // moving on; a page already on the form has neither control and exits
    // after the first pass.
    for (let round = 0; round < 3; round++) {
      if (refusedDedicatedLanding()) return;
      const banners = await dismissConsentBanner(page, url);
      if (banners.length) effects.push('overlay_dismissed');
      if (refusedDedicatedLanding()) return;
      const entry = await clickApplyEntry(page);
      if (entry) {
        effects.push('apply_entry');
        await page.waitForTimeout(SETTLE_MS);
      }
      const formFields = await page.$$('input:not([type="hidden"]), textarea, select');
      if (formFields.length || round >= 2) break;
      await page.waitForTimeout(SETTLE_MS);
    }

    // Job-description text can mention codes without the application form
    // containing a verification challenge. Only inspect actual visible fields.
    for (const field of await page.$$('input:not([type="hidden"]), textarea')) {
      if (!await field.isVisible().catch(() => false)) continue;
      const label = await labelFor(page, field);
      const verification = VERIFICATION_HINTS.find((hint) => label.toLowerCase().includes(hint));
      if (verification && answerFor(label, answerEntries(plan)) === undefined) {
        print({ status: 'needs_input', kind: 'verification', question: label, effects, observed_url: page.url() });
        return;
      }
    }

    if (refusedDedicatedLanding()) return;
    const fillResult = await fillApprovedControls(page, plan, effects);
    if (refusedDedicatedLanding()) return;
    if (fillResult) {
      print({ ...fillResult, effects, observed_url: page.url() });
      return;
    }

    let fileInput = null;
    for (const candidate of await page.$$('input[type="file"]')) {
      const label = await labelFor(page, candidate);
      if (/resume|cv\b|curriculum vitae/i.test(label)) { fileInput = candidate; break; }
    }
    if (!fileInput && (await page.$$('input[type="file"]')).length) {
      print({ status: 'blocked', kind: 'resume', reason: 'Resume upload field could not be identified', effects, observed_url: page.url() });
      return;
    }
    if (fileInput) {
      if (!plan.resume_path || !fs.existsSync(String(plan.resume_path))) {
        print({ status: 'blocked', kind: 'resume', reason: 'Approved resume PDF is unavailable for upload', effects, observed_url: page.url() });
        return;
      }
      const buffer = fs.readFileSync(String(plan.resume_path));
      const digest = 'sha256:' + crypto.createHash('sha256').update(buffer).digest('hex');
      if (digest !== plan.resume_digest) {
        print({ status: 'blocked', kind: 'resume', code: 'upload_digest_mismatch',
          reason: 'Resume bytes differ from the approved plan. Request a fresh material review.', effects, observed_url: page.url() });
        return;
      }
      if (refusedDedicatedLanding()) return;
      await fileInput.setInputFiles({ name: path.basename(String(plan.resume_path)), mimeType: 'application/pdf', buffer });
      effects.push('upload');
    }

    if (!submit) {
      print({ status: 'dry_run', effects, observed_url: page.url(), reason: 'dry-run; no submit clicked' });
      return;
    }

    const control = await findSubmit(page);
    if (!control) {
      print({ status: 'needs_input', kind: 'unknown', question: 'submit control not found', effects, observed_url: page.url() });
      return;
    }
    if (refusedDedicatedLanding()) return;
    const authority = await withSubmitAuthority(plan._submit_authority, async () => {
      effects.push('submit');
      await control.click();
    });
    if (!authority.allowed) {
      print({ status: 'blocked', reason: authority.reason, effects, observed_url: page.url() });
      return;
    }
    await page.waitForTimeout(SUBMIT_SETTLE_MS);
    if (refusedDedicatedLanding()) return;

    const finalUrl = page.url();
    const finalBody = await page.evaluate(() => document.body?.innerText ?? '');
    const confirmed = CONFIRM_PATTERNS.some((pattern) => pattern.test(finalBody));
    // W12 (T8): capture the matching confirmation snippet (read-only) so the
    // receipt carries the page's own words, not just the URL.
    let confirmationText = '';
    if (confirmed) {
      for (const line of finalBody.split(/\r?\n/)) {
        if (CONFIRM_PATTERNS.some((pattern) => pattern.test(line))) { confirmationText = line.trim().slice(0, 300); break; }
      }
    }
    if (confirmed) {
      print({ status: 'confirmed', confirmation_ref: finalUrl, confirmation_text: confirmationText, observed_url: finalUrl, effects });
    } else {
      print({ status: 'uncertain', reason: 'no confirmation observed after submit', observed_url: finalUrl, effects });
    }
  } catch (error) {
    const message = error && error.message ? error.message.split('\n')[0] : String(error);
    print({ status: 'failed', reason: message, effects });
  } finally {
    if (browser) {
      try {
        await browser.close();
      } catch {
        // best-effort teardown
      }
    }
  }
}

main();

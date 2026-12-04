/**
 * fetch-jd.mjs — bounded Playwright fallback for job-description extraction.
 *
 * Contract (consumed by src/layoff_pilot/jd_extraction.py):
 *   node fetch-jd.mjs <url> [--timeout=<ms>] [--max-frames=<n>] [--headless|--headed]
 * prints ONE JSON line:
 *   { title, body, finalUrl, status }            on success
 *   { error }                                    on failure (never throws)
 *
 * Bounded by design: a navigation timeout, a settle wait, and a cap on the
 * number of frames inspected (so an ATS iframe is read without walking an
 * unbounded frame tree). Returns full text up to a large safety cap.
 */

import { chromium } from 'playwright';

const MIN_CONTENT = 200;
const CONTENT_CAP = 500_000;
const SETTLE_MS = 2_500;

const JD_SELECTORS = [
  '[data-automation-id="jobPostingDescription"]',
  'article',
  'main',
  '[role="main"]',
  '[class*="job-description"]',
  '[class*="jobDescription"]',
  '[class*="description"]',
];

function parseArgs(argv) {
  const args = { url: '', timeout: 30000, maxFrames: 4, headless: true, greenhouseForm: false };
  for (const arg of argv) {
    if (arg.startsWith('--timeout=')) {
      args.timeout = Number(arg.slice('--timeout='.length)) || args.timeout;
    } else if (arg.startsWith('--max-frames=')) {
      args.maxFrames = Number(arg.slice('--max-frames='.length)) || args.maxFrames;
    } else if (arg === '--greenhouse-form') {
      args.greenhouseForm = true;
    } else if (arg === '--headed') {
      args.headless = false;
    } else if (arg === '--headless') {
      args.headless = true;
    } else if (!arg.startsWith('--') && !args.url) {
      args.url = arg;
    }
  }
  return args;
}

// Inspect the raw authority before the browser canonicalizes it.
function hasAllowedAuthority(raw) {
  const authority = /^https?:\/\/([^/?#]+)/i.exec(raw)?.[1];
  const match = /^(\[[0-9a-f:.]+\]|[a-z0-9.-]+)(?::([0-9]+))?$/i.exec(authority || '');
  if (!match || (match[2] && ![80, 443].includes(Number(match[2])))) return false;
  const host = match[1].toLowerCase();
  if (host.startsWith('[')) return true;
  return host.length <= 253 && host.split('.').every(label =>
    !label.startsWith('xn--') && /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(label));
}

function redirectAllowed(current, location) {
  if (!location || /[\u0000-\u0020\u007f\s\\]/u.test(location)) return false;
  if (location.startsWith('//')) {
    if (!hasAllowedAuthority(new URL(current).protocol + location)) return false;
  } else if (/^[a-z][a-z0-9+.-]*:/i.test(location) && !hasAllowedAuthority(location)) {
    return false;
  }
  try {
    const target = new URL(location, current);
    return !privateHostBlocked(target.href) &&
      !(current.startsWith('https:') && target.protocol !== 'https:');
  } catch {
    return false;
  }
}

// Reject non-http(s) and private/loopback hosts, mirroring the liveness guard.
function privateHostBlocked(raw) {
  let parsed;
  try {
    parsed = new URL(raw);
  } catch {
    return 'invalid_url';
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    return 'unsupported_protocol';
  }
  if (parsed.username || parsed.password) return 'blocked_userinfo';
  if (/[\u0000-\u0020\u007f\s\\]/u.test(raw) || !hasAllowedAuthority(raw)) return 'invalid_url';
  let host = parsed.hostname.toLowerCase();
  if (host.startsWith('[') && host.endsWith(']')) host = host.slice(1, -1);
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
  for (const pattern of patterns) {
    if (pattern.test(host)) return 'blocked_host';
  }
  return null;
}

// Every request Chromium makes (navigation, redirects, subresources, frames)
// must pass the same host checks as the initial URL; otherwise abort it.
async function enforceRequestTrust(context) {
  await context.route('**/*', (route) => {
    const request = route.request();
    const current = request.url();
    const previous = request.isNavigationRequest() ? request.frame().url() : '';
    // Script-driven navigations are new requests, not HTTP redirect hops.
    const downgrade = previous.startsWith('https:') && current.startsWith('http:');
    return (privateHostBlocked(current) || downgrade) ? route.abort('blockedbyclient') : route.continue();
  });
}

async function extractFromFrame(frame) {
  let title = '';
  try {
    title = await frame.title();
  } catch {
    title = '';
  }
  for (const selector of JD_SELECTORS) {
    try {
      const element = await frame.$(selector);
      if (element) {
        const text = await element.innerText();
        if (text && text.length > MIN_CONTENT) {
          return { title, body: text };
        }
      }
    } catch {
      // selector/frame not available — continue
    }
  }
  const body = await frame
    .evaluate(() => {
      const clone = document.body ? document.body.cloneNode(true) : null;
      if (!clone) return document.body ? document.body.innerText : '';
      clone.querySelectorAll('nav, header, footer, script, style, noscript').forEach((node) => node.remove());
      return clone.innerText || '';
    })
    .catch(() => '');
  return { title, body: body || '' };
}

async function inspectGreenhouseForm(page, response) {
  const statusCode = response?.status();
  if (statusCode !== 200) return { error: 'posting_http_' + (statusCode || 'unavailable') };
  return page.evaluate(() => {
    const headings = document.querySelectorAll('h1');
    const descriptions = document.querySelectorAll('.job__description');
    const forms = document.querySelectorAll('form#application-form');
    const form = forms.length === 1 ? forms[0] : null;
    const action = form?.getAttribute('action');
    const fields = [];
    for (const control of form?.querySelectorAll('input, select, textarea') || []) {
      if (['hidden', 'submit', 'button', 'reset'].includes(control.type)) continue;
      const fileGroup = control.type === 'file' && control.closest('.file-upload')?.querySelector('.upload-label');
      const label = (fileGroup?.textContent || Array.from(control.labels || [])
        .map(item => item.textContent).join(' ') || control.getAttribute('aria-label') || '').trim();
      if (!label || control.disabled) continue;
      fields.push({
        label: label.replace(/\s+/g, ' ').replace(/\s*\*$/, '').slice(0, 1200),
        required: control.required || control.getAttribute('aria-required') === 'true' || label.includes('*'),
        type: control.getAttribute('role') || control.type,
      });
    }
    return {
      statusCode: 200,
      finalUrl: location.href,
      action: action ? form.action : '',
      title: document.title,
      heading: headings.length === 1 ? headings[0].textContent.trim() : '',
      body: descriptions.length === 1 ? descriptions[0].textContent.trim().slice(0, 500000) : '',
      fields: fields.slice(0, 100),
    };
  });
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (!args.url) {
    console.log(JSON.stringify({ error: 'missing url' }));
    return;
  }
  const guard = privateHostBlocked(args.url);
  if (guard) {
    console.log(JSON.stringify({ error: guard }));
    return;
  }

  if (args.greenhouseForm && !/^https:\/\/job-boards\.greenhouse\.io\/[a-z0-9_-]+\/jobs\/[0-9]+$/.test(args.url)) {
    console.log(JSON.stringify({ error: 'unsupported_greenhouse_posting_url' }));
    return;
  }

  let browser;
  try {
    // Standalone callers must also provide the connection-pinning proxy; a
    // hostname-only browser guard cannot protect against private DNS answers.
    let proxy;
    try { proxy = JSON.parse(process.env.GCE_FETCH_PROXY || ''); } catch { throw new Error('missing_pinned_proxy'); }
    if (!proxy || !/^http:\/\/127\.0\.0\.1:\d+$/.test(proxy.server || '')) {
      throw new Error('invalid_pinned_proxy');
    }
    const launchOptions = { headless: args.headless, args: [
      '--disable-quic', '--proxy-bypass-list=<-loopback>',
      '--force-webrtc-ip-handling-policy=disable_non_proxied_udp',
    ] };
    if (process.env.GCE_CHROME_PATH) launchOptions.executablePath = process.env.GCE_CHROME_PATH;
    browser = await chromium.launch(launchOptions);
    const context = await browser.newContext({
      proxy,
      serviceWorkers: 'block',
      javaScriptEnabled: !args.greenhouseForm,
      userAgent:
        'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
      locale: 'en-US',
    });
    const page = await context.newPage();
    await enforceRequestTrust(context);
    // Playwright route handlers are not invoked for every HTTP redirect hop.
    // Intercept each Chromium network request, including redirect continuations,
    // before it is sent.  Do not infer trust from the previous URL.
    const cdp = await context.newCDPSession(page);
    await cdp.send('Fetch.enable', { patterns: [
      { urlPattern: '*', requestStage: 'Request' },
      { urlPattern: '*', requestStage: 'Response' },
    ] });
    const requestUrls = new Map();
    let postingRedirected = false;
    cdp.on('Fetch.requestPaused', async event => {
      try {
        if (event.responseStatusCode !== undefined || event.responseErrorReason) {
          const locations = (event.responseHeaders || [])
            .filter(header => header.name.toLowerCase() === 'location');
          const redirects = [301, 302, 303, 307, 308].includes(event.responseStatusCode);
          if (redirects && args.greenhouseForm) postingRedirected = true;
          if (redirects && (args.greenhouseForm || (locations.length &&
              (locations.length !== 1 || !redirectAllowed(event.request.url, locations[0].value))))) {
            await cdp.send('Fetch.failRequest', { requestId: event.requestId, errorReason: 'BlockedByClient' });
          } else {
            await cdp.send('Fetch.continueResponse', { requestId: event.requestId });
          }
          return;
        }
        const previous = event.redirectedRequestId ? requestUrls.get(event.redirectedRequestId) : null;
        const current = event.request.url;
        requestUrls.set(event.requestId, current);
        const downgrade = previous && new URL(previous).protocol === 'https:' && new URL(current).protocol !== 'https:';
        const outsideInspection = args.greenhouseForm &&
          (current !== args.url || event.request.method !== 'GET' || event.resourceType !== 'Document');
        if (privateHostBlocked(current) || downgrade || outsideInspection) {
          await cdp.send('Fetch.failRequest', { requestId: event.requestId, errorReason: 'BlockedByClient' });
        } else {
          await cdp.send('Fetch.continueRequest', { requestId: event.requestId });
        }
      } catch {
        // A navigation may have ended while an intercepted request was pending.
      }
    });
    const response = await page.goto(args.url, { waitUntil: 'domcontentloaded', timeout: args.timeout })
      .catch(error => { throw postingRedirected ? new Error('posting_redirected') : error; });
    if (args.greenhouseForm) {
      console.log(JSON.stringify(await inspectGreenhouseForm(page, response)));
      return;
    }
    if (!response || response.status() >= 400) throw new Error('navigation_failed');
    await page.waitForTimeout(SETTLE_MS);

    const frameLimit = Math.max(1, Math.min(args.maxFrames, 10));
    const frames = page.frames().slice(0, frameLimit);
    let best = { title: '', body: '' };
    for (const frame of frames) {
      const candidate = await extractFromFrame(frame);
      if ((candidate.body || '').length > (best.body || '').length) {
        best = candidate;
      }
      if ((best.body || '').length > MIN_CONTENT * 4) break;
    }
    const title = best.title || (await page.title().catch(() => ''));
    const body = (best.body || '').slice(0, CONTENT_CAP);
    console.log(JSON.stringify({ title, body, finalUrl: page.url(), status: 'ok' }));
  } catch (error) {
    const message = error && error.message ? error.message.split('\n')[0] : String(error);
    console.log(JSON.stringify({ error: message }));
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

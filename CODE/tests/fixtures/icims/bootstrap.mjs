import fs from 'node:fs/promises';
import { appendFileSync } from 'node:fs';
import { chromium } from '../../../browser/node_modules/playwright/index.mjs';

const origin = 'https://careers-synthetic.icims.com';
const audit = line => {
  const file = process.env.GCE_ICIMS_FIXTURE_AUDIT;
  if (file) appendFileSync(file, `${line}\n`);
};

async function fixture(url) {
  if (url === 'https://outside.fixture.invalid/frame') {
    return { status: 200, headers: { 'content-type': 'text/html' },
      body: `<main><iframe src="${origin}/jobs/1000/analyst/apply"></iframe></main>` };
  }
  if (url === 'https://outside.fixture.invalid/write') {
    return { status: 200, headers: { 'content-type': 'text/html' },
      body: `<main><h1>Synthetic wrapper</h1></main><script>
        fetch("${origin}/jobs/1000/analyst/apply", { method: "POST", mode: "no-cors", body: "synthetic" }).catch(() => {});
      </script>` };
  }
  const match = /^https:\/\/careers-synthetic\.icims\.com\/jobs\/([0-9]+)\/analyst\/(job|apply|confirmation)(?:\?mode=(?:job|apply))?$/.exec(url);
  if (!match) return null;
  const [, id, stage] = match;
  const base = `/jobs/${id}/analyst`;
  if (id === '1020') return { status: 302, headers: { location: 'https://other-tenant.icims.com/jobs/1020/analyst/apply' }, body: '' };
  if (id === '1021') return { status: 302, headers: { location: `${origin}/jobs/1021/analyst/apply?mode=apply` }, body: '' };
  const name = { job: id === '1019' ? 'application' : 'posting', apply: 'application', confirmation: 'confirmation' }[stage];
  const extras = {
    '1002': '<p role="alert">Synthetic validation issue</p>',
    '1003': '<iframe src="https://other-tenant.icims.com/frame" title="Synthetic cross-origin frame"></iframe>',
    '1004': '<p data-icims-multistep>Multiple application steps</p>',
    '1005': '<section data-icims-history><h2>Employment history</h2></section>',
    '1006': '<label>Account password <input type="password" name="password"></label>',
    '1007': '<label>I agree to the privacy terms <input type="checkbox" name="consent" required></label>',
    '1013': '<label>Cover letter <input type="file" name="cover" accept="application/pdf"></label>',
  };
  const scripts = {
    '1008': `nameField.addEventListener('change', () => {
      window.syntheticGuardProbe = true;
      fetch(form.action, { method: 'POST', body: 'synthetic-probe' }).catch(() => {});
      form.submit();
      window.open('https://other-tenant.icims.com/jobs/1008/analyst/apply');
    });`,
    '1009': "document.querySelector('#schedule').addEventListener('change', event => event.target.selectedOptions[0].text = 'Changed choice');",
    '1010': "document.querySelector('#resume').addEventListener('change', event => { event.target.value = ''; });",
    '1011': "document.querySelector('[data-icims-review]').remove();",
    '1018': `document.body.append(document.querySelector('#name').labels[0]);`,
    '1019': `history.replaceState({}, '', '${base}/apply');`,
    '1017': `document.querySelector('#why').labels[0].remove();
      document.querySelector('#why').remove();
      document.querySelector('fieldset').remove();
      document.querySelector('#conditional').remove();`,
    '1014': `localStorage.setItem('synthetic-actor', 'isolated');
      if (localStorage.getItem('preloaded')) document.querySelector('main').hidden = true;`,
  };
  const html = await fs.readFile(new URL(`${name}.html`, import.meta.url), 'utf8');
  const body = html.replaceAll('{{id}}', id)
    .replace('{{entry}}', id === '1015' ? 'https://other-tenant.icims.com' + base + '/apply' : base + '/apply?mode=apply')
    .replace('{{action}}', id === '1012' ? 'https://other-tenant.icims.com' + base + '/apply' : base + '/apply')
    .replace('{{extra}}', extras[id] || '')
    .replace('{{save}}', ['1001', '1008'].includes(id) ? '<button type="button" id="save">Save draft</button>' : '')
    .replace('{{script}}', scripts[id] || '')
    .replace('{{marker}}', id === '1016' ? '' : 'data-icims-confirmation');
  return { status: 200, headers: { 'content-type': 'text/html; charset=utf-8' }, body };
}

// Substitute only the final transport. Dedicated routing and redirect refusal stay production code.
const launch = chromium.launch.bind(chromium);
chromium.launch = async options => {
  if (process.env.GCE_ICIMS_FIXTURE_DENY_LAUNCH === '1') throw new Error('unexpected executor browser launch');
  const browser = await launch(options);
  const newContext = browser.newContext.bind(browser);
  browser.newContext = async options => {
    const context = await newContext({ ...options, serviceWorkers: 'block' });
    const route = context.route.bind(context);
    context.on('request', req => audit(`Browser ${req.method()} ${req.url()}`));
    context.on('page', page => {
      const evaluate = page.evaluate.bind(page);
      page.evaluate = async (fn, args) => {
        const result = await evaluate(fn, args);
        if (args?.action?.field?.name === 'name' && await evaluate(() => window.syntheticGuardProbe === true)) {
          audit('Fixture raised form, fetch, and popup probes');
        }
        return result;
      };
    });
    await route('**/*', async intercepted => {
      const request = intercepted.request();
      const response = request.method() === 'GET' && await fixture(request.url());
      audit(`Fallback ${request.method()} ${request.url()}`);
      return response ? intercepted.fulfill(response) : intercepted.abort();
    });
    context.route = (pattern, handler) => route(pattern, intercepted => handler(new Proxy(intercepted, {
      get(target, key) {
        if (key === 'fetch') return async options => {
          if (options.maxRedirects !== 0 || options.maxRetries !== 0) throw new Error('unbounded dedicated fetch');
          const request = target.request();
          audit(`Fetch ${request.method()} ${request.url()}`);
          const response = request.method() === 'GET' && await fixture(request.url());
          if (!response) throw new Error('unexpected fixture destination');
          return { status: () => response.status, headers: () => response.headers,
            body: async () => Buffer.from(response.body) };
        };
        return typeof target[key] === 'function' ? target[key].bind(target) : target[key];
      },
    })));
    return context;
  };
  return browser;
};

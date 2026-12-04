import fs from 'node:fs/promises';
import { appendFileSync } from 'node:fs';
import { chromium } from '../../../browser/node_modules/playwright/index.mjs';

// Route the hosted origin into this corpus without performing any network request.
const launch = chromium.launch.bind(chromium);
chromium.launch = async options => {
  if (process.env.GCE_LEVER_FIXTURE_DENY_LAUNCH === '1') throw new Error('unexpected executor browser launch');
  const browser = await launch(options);
  const newContext = browser.newContext.bind(browser);
  browser.newContext = async contextOptions => {
    const context = await newContext({ ...contextOptions, serviceWorkers: 'block' });
    const audit = message => {
      if (process.env.GCE_LEVER_FIXTURE_AUDIT) appendFileSync(process.env.GCE_LEVER_FIXTURE_AUDIT, message + '\n');
    };
    const probe = 'https://jobs.lever.co/synthetic/req-101/apply?fixture=deny-write-probe';
    context.on('request', request => {
      if (request.method() === 'POST' && request.url() === probe) audit('POST attempted by fixture');
    });
    context.on('page', page => {
      let injected = false;
      const evaluate = page.evaluate.bind(page);
      const evaluateHandle = page.evaluateHandle.bind(page);
      const inject = async () => {
        const type = new URL(page.url()).searchParams.get('fixture');
        if (injected || !['owner-race', 'option-race'].includes(type)) return;
        injected = true;
        await evaluate(mode => {
          const field = document.querySelector('select[name="schedule"]');
          field.addEventListener('change', () => window.__forbiddenScheduleCommit = true);
          if (mode === 'option-race') field.options[1].text = 'Different shift';
          else {
            const foreign = document.createElement('form');
            foreign.id = 'foreign-form';
            document.body.append(foreign);
            field.setAttribute('form', foreign.id);
          }
        }, type);
        audit('mutated connected schedule before commit');
      };
      page.evaluate = async (fn, args) => {
        if (args?.action?.upload && new URL(page.url()).searchParams.get('fixture') === 'worker') {
          const outcome = await evaluate(fn, args);
          if (outcome.acted) audit('worker attached the approved PDF');
          return outcome;
        }
        if (args?.action?.field?.name === 'schedule') {
          await inject();
          const outcome = await evaluate(fn, args);
          if (await evaluate(() => !!window.__forbiddenScheduleCommit)) audit('stale schedule committed');
          return outcome;
        }
        return evaluate(fn, args);
      };
      page.evaluateHandle = async (fn, args) => {
        const handle = await evaluateHandle(fn, args);
        if (args?.fieldId) {
          const observation = await handle.getProperty('snapshot');
          const snapshot = await observation.jsonValue();
          if (snapshot?.fields.some(field => field.field_id === args.fieldId && field.name === 'schedule')) await inject();
          await observation.dispose();
        }
        return handle;
      };
    });
    await context.route('**/*', async route => {
      const request = route.request();
      const url = new URL(request.url());
      if (request.method() === 'POST' && request.url() === probe) {
        audit('POST escaped production guard');
        return route.fulfill({ status: 204 });
      }
      if (request.method() === 'GET' && request.url() === 'https://redirect.fixture.invalid/application') {
        return route.fulfill({ contentType: 'text/html',
          body: '<script>location.replace("https://jobs.lever.co/synthetic/req-101/apply")</script>' });
      }
      if (request.method() === 'GET' && request.url() === 'https://frame.fixture.invalid/application') {
        return route.fulfill({ contentType: 'text/html',
          body: '<label>Full name <input name="name" required></label><iframe src="https://jobs.lever.co/synthetic/req-101/apply"></iframe>' });
      }
      if (request.method() === 'GET' && url.origin === 'https://brief-frame.fixture.invalid') {
        if (url.pathname === '/clean') {
          return route.fulfill({ contentType: 'text/html',
            body: '<main><h1>Clean synthetic context</h1><script>localStorage.setItem("syntheticGeneric","retained")</script></main>' });
        }
        if (url.pathname === '/application') {
          return route.fulfill({ contentType: 'text/html', body: `
            <main><h1 id="status">Waiting for synthetic frame</h1>
            <script>
              addEventListener('message', event => {
                const frame = document.querySelector('iframe');
                if (event.origin !== 'https://jobs.lever.co' ||
                    event.source !== frame?.contentWindow || event.data !== 'synthetic-frame-ready') return;
                frame.remove();
                document.querySelector('#status').textContent = 'Synthetic frame removed';
              });
            </script>
            <iframe src="https://jobs.lever.co/synthetic/req-101/apply?fixture=transient-frame"></iframe></main>` });
        }
      }
      const match = /^\/synthetic\/req-101(?:\/(apply|thanks))?$/.exec(url.pathname);
      if (url.origin !== 'https://jobs.lever.co' || request.method() !== 'GET' || !match) {
        return route.abort();
      }
      const name = match[1] === 'thanks' ? 'confirmation' : match[1] === 'apply' ? 'application' : 'posting';
      const html = await fs.readFile(new URL(`${name}.html`, import.meta.url), 'utf8');
      return route.fulfill({ contentType: 'text/html', body: html });
    });
    return context;
  };
  return browser;
};

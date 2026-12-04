// Test-only transport: real Playwright and application executor, synthetic ATS content.
const fs = require('node:fs');
const script = String(process.argv[1] || '');
if (/[/\\](browser-tools|application-executor)\.mjs$/.test(script)) {
  const { chromium } = require(require('node:path').join(require('node:path').dirname(process.argv[1]),'node_modules','playwright'));
  const launch = chromium.launch.bind(chromium);
  chromium.launch = async function(options) {
    const browser = await launch(options);
    const originalNewContext = browser.newContext.bind(browser);
    browser.newContext = async function(options) {
      const context = await originalNewContext(options);
      await context.route('**/*', async route => {
        const url = new URL(route.request().url());
        if (url.hostname === 's9-fixture.acme.com' && url.pathname === '/s9_local_application.html') {
          return route.fulfill({status:200,contentType:'text/html',body:fs.readFileSync(process.env.S9_ATS_HTML,'utf8')});
        }
        if (url.hostname === 's9-fixture.acme.com' && url.pathname === '/s9-submit-sentinel') {
          fs.appendFileSync(process.env.S9_SUBMIT_SENTINEL,'attempted\n');
        }
        return route.abort();
      });
      return context;
    };
    return browser;
  };
}


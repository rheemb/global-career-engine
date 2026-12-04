const path = require('node:path');
const playwright = require(path.resolve(process.cwd(), 'CODE/browser/node_modules/playwright'));
const originalLaunch = playwright.chromium.launch.bind(playwright.chromium);
playwright.chromium.launch = options => originalLaunch({...options, args: [...(options.args || []), '--no-proxy-server', '--host-resolver-rules=MAP fixture.gce.invalid 127.0.0.1']});

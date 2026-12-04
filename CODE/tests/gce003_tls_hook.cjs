const path = require('node:path');
const playwright = require(path.resolve(__dirname, '../browser/node_modules/playwright'));
const launch = playwright.chromium.launch.bind(playwright.chromium);
playwright.chromium.launch = async options => {
  const browser = await launch(options);
  const newContext = browser.newContext.bind(browser);
  browser.newContext = options => newContext({...options, ignoreHTTPSErrors: true});
  return browser;
};

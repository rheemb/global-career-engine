// Operator-run helper: opens a visible Chromium window on a URL so the operator
// can sign in by hand. When the operator presses Enter in the terminal, the
// browser storage state (cookies/localStorage) is written to the output file.
// No credentials are read or typed by this script.
//
// Usage: node capture-session.mjs <url> <out.json>
// CAPTURE_HEADLESS=1 runs without a window (automated tests only).
import fs from 'node:fs';
import readline from 'node:readline';
import { chromium } from 'playwright';

const [url, outPath] = process.argv.slice(2);
if (!url || !outPath) {
  console.error('usage: capture-session.mjs <url> <out.json>');
  process.exit(2);
}

const headless = process.env.CAPTURE_HEADLESS === '1';
const browser = await chromium.launch({ headless });
try {
  const context = await browser.newContext();
  const page = await context.newPage();
  await page.goto(url, { waitUntil: 'domcontentloaded' });
  console.log('Sign in in the browser window. Open My Applications, then press Enter here to save the session.');

  const rl = readline.createInterface({ input: process.stdin });
  await new Promise((resolve) => rl.once('line', resolve));
  rl.close();

  const state = await context.storageState();
  fs.writeFileSync(outPath, JSON.stringify(state), 'utf8');
  console.log(`captured ${state.cookies.length} cookies`);
} catch (error) {
  console.error(`capture failed: ${String(error && error.message ? error.message : error).split('\n')[0]}`);
  process.exitCode = 1;
} finally {
  await browser.close().catch(() => {});
}

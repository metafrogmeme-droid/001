'use strict';
/**
 * Log in with Telegram works under the site's script-src, which has no
 * 'unsafe-eval' and gets none.
 *
 * The page used to draw Telegram's iframe widget with data-onauth. Telegram's
 * telegram-widget.js turns that attribute into a function with eval()
 * (`__parseFunction`), and under this CSP that throws EvalError: the login
 * could not have completed even with the operator's switch on (reproduced in
 * headless Chrome against the live policy, 13 Dec 2026). The page now loads
 * the script bare, which only defines Telegram.Login, draws its own button,
 * and calls Telegram.Login.auth({bot_id}) on click; Telegram's popup returns
 * the signed payload to the callback, and the page posts it to
 * /api/auth/telegram as before.
 *
 * No test reaches telegram.org. A stub stands in for telegram-widget.js and
 * does the two things the real script does that this page depends on: it
 * evaluates data-onauth when the tag carries one (as `__parseFunction` does),
 * and it defines Telegram.Login.auth, which here records its options and
 * hands back a payload instead of opening a popup. The old page fails this
 * file on the eval; the new one must not.
 *
 * Only `script-src` is sent, computed by the function server.js calls.
 *
 * Needs a Chromium binary. Where there is none (CI's web-app runner) it SKIPS
 * and says so -- a skip is not a pass, and preflight on a box with the
 * browser runs it for real.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const express = require('express');

const csp = require('../lib/csp');
const { FAKE_TELEGRAM_BOT_ID: BOT_ID } = require('./fake_secrets');

const PUBLIC = path.join(__dirname, '..', 'public');
const WIDGET = 'https://telegram.org/js/telegram-widget.js?22';

function findChromium() {
  const cands = [process.env.RC_SMOKE_CHROMIUM, process.env.PLAYWRIGHT_CHROMIUM].filter(Boolean);
  const root = process.env.PLAYWRIGHT_BROWSERS_PATH || '/opt/pw-browsers';
  try {
    for (const d of fs.readdirSync(root)) {
      if (/^chromium-\d+$/.test(d)) cands.push(path.join(root, d, 'chrome-linux', 'chrome'));
    }
  } catch (e) { /* no browsers dir */ }
  return cands.find((p) => { try { return fs.statSync(p).isFile(); } catch (e) { return false; } }) || null;
}

let pw = null;
try { pw = require('playwright-core'); } catch (e) { pw = null; }
const CHROMIUM = findChromium();
const SKIP = !pw ? 'playwright-core is not installed'
  : !CHROMIUM ? 'no Chromium binary found (set PLAYWRIGHT_BROWSERS_PATH or RC_SMOKE_CHROMIUM)' : null;

// The stand-in for telegram-widget.js (see the header).
const STUB_WIDGET = `(function () {
  var me = document.currentScript;
  if (me && me.hasAttribute('data-onauth')) {
    window.__onauth = eval('(function(user){' + me.getAttribute('data-onauth') + '})');
  }
  window.Telegram = window.Telegram || {};
  window.Telegram.Login = { auth: function (options, callback) {
    window.__authCalls.push(options);
    callback(window.__authUser);
  } };
})();`;

const USER = { id: 9003, first_name: 'Ann', username: 'ann', auth_date: 1800000000, hash: 'ab'.repeat(32) };

async function serve() {
  const app = express();
  const policy = `script-src ${csp.scriptSrc()}`;
  app.use((req, res, next) => { res.setHeader('Content-Security-Policy', policy); next(); });
  app.get('/favicon.ico', (q, r) => r.status(204).end());
  app.use(express.static(PUBLIC));
  const server = http.createServer(app);
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  return { server, base: `http://127.0.0.1:${server.address().port}` };
}

/** The landing page with /api/auth/config answering `config`, and the widget answered by `widget`. */
async function landing(browser, base, config, widget) {
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 }, deviceScaleFactor: 1 });
  await ctx.addInitScript((user) => { window.__authCalls = []; window.__authUser = user; }, USER);
  const posted = [];
  const asked = [];
  // Playwright runs the LAST matching route first: the catch-all goes first.
  await ctx.route(/^https?:\/\/(?!127\.0\.0\.1)/, (r) => r.abort());
  await ctx.route('https://telegram.org/**', (r) => {
    asked.push(r.request().url());
    return widget(r);
  });
  await ctx.route('**/api/**', (route) => {
    const u = new URL(route.request().url());
    if (u.pathname === '/api/auth/config') {
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(config) });
    }
    if (u.pathname === '/api/auth/telegram') {
      posted.push(route.request().postDataJSON());
      return route.fulfill({ status: 401, contentType: 'application/json', body: JSON.stringify({ error: 'Telegram verification failed' }) });
    }
    return route.fulfill({ status: 200, contentType: 'application/json', body: '{}' });
  });
  const page = await ctx.newPage();
  const violations = [];
  const errors = [];
  page.on('console', (msg) => {
    if (/Content Security Policy|unsafe-eval|EvalError/i.test(msg.text())) violations.push(msg.text());
  });
  page.on('pageerror', (e) => errors.push(String(e)));
  await page.goto(`${base}/`, { waitUntil: 'load' });
  return { page, posted, asked, violations, errors };
}

const CONFIG = {
  telegram_bot: 'HTRUNECLAW_bot', telegram_bot_id: BOT_ID,
  oauth_providers: [], wallet_login: true, social_links: {}, venues: [],
};
const stub = (r) => r.fulfill({ status: 200, contentType: 'application/javascript', body: STUB_WIDGET });

test('the Telegram button opens the popup with the server\'s bot id and posts what it returns, with nothing eval\'d',
  SKIP ? { skip: SKIP } : {}, async () => {
    const { server, base } = await serve();
    const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
    try {
      const { page, posted, asked, violations, errors } = await landing(browser, base, CONFIG, stub);
      await page.waitForSelector('#telegram-btn button', { timeout: 10000 })
        .catch(() => { /* asserted below, with what the page did instead */ });
      assert.deepEqual(errors, [], `the page threw: ${errors.join(' | ')}`);
      assert.deepEqual(violations, [], `the browser refused script: ${violations.join(' | ')}`);
      assert.deepEqual(asked, [WIDGET], 'the page did not load the Telegram script once, at its pinned URL');
      assert.equal(await page.$eval('#telegram-btn button', (b) => b.textContent), 'Continue with Telegram');
      assert.equal(await page.$eval('#telegram-btn', (el) => el.querySelectorAll('iframe, script').length), 0,
        'the iframe widget is back');

      await page.click('#telegram-btn button');
      await page.waitForFunction(() => window.__authCalls.length === 1, null, { timeout: 5000 });
      assert.deepEqual(await page.evaluate(() => window.__authCalls), [{ bot_id: BOT_ID, request_access: 'write' }]);
      await page.waitForFunction(() => document.getElementById('social-err').textContent.length > 0, null, { timeout: 5000 });
      assert.deepEqual(posted, [USER], 'the payload Telegram returned is not what reached POST /api/auth/telegram');
      assert.deepEqual(violations, []);
      assert.deepEqual(errors, []);
    } finally {
      await browser.close();
      server.close();
    }
  });

test('with no bot id from the server, no Telegram script is loaded and no button is drawn',
  SKIP ? { skip: SKIP } : {}, async () => {
    const { server, base } = await serve();
    const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
    try {
      const { page, asked, errors } = await landing(browser, base, { ...CONFIG, telegram_bot_id: null }, stub);
      await page.waitForSelector('#wallet-btns button', { timeout: 10000 });
      await page.waitForTimeout(300);
      assert.deepEqual(asked, [], 'a Telegram script was loaded for a login the server did not offer');
      assert.equal(await page.$('#telegram-btn button'), null);
      assert.deepEqual(errors, []);
    } finally {
      await browser.close();
      server.close();
    }
  });

test('when the Telegram script cannot load, no button is drawn',
  SKIP ? { skip: SKIP } : {}, async () => {
    const { server, base } = await serve();
    const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
    try {
      const { page, asked, errors } = await landing(browser, base, CONFIG, (r) => r.abort());
      await page.waitForSelector('#wallet-btns button', { timeout: 10000 });
      await page.waitForTimeout(500);
      assert.deepEqual(asked, [WIDGET]);
      assert.equal(await page.$('#telegram-btn button'), null, 'a button that cannot open the popup was drawn');
      assert.deepEqual(errors, []);
    } finally {
      await browser.close();
      server.close();
    }
  });

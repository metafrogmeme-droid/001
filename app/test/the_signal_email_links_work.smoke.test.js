'use strict';
/**
 * The two links a signal email carries land on /email-preferences, and this
 * drives that page in Chromium, in both arms:
 *
 *   - the confirmation link (`?signal_confirm=`): opening the page only
 *     READS the link (a mail scanner that follows links must not confirm
 *     anything); the member's own click confirms, by POST, with the token;
 *     an expired or used link says so and offers no button;
 *   - the signal list link (`?signal_token=`): the page says whether signal
 *     emails are on, and its one button stops them on the signal list's own
 *     door, never the plan-notice opt-out;
 *   - the plan-notice link (`?token=`) still reaches only its own door.
 *
 * The routes themselves are driven in signal_prefs.test.js and
 * signal_email_unsubscribe.test.js. Needs a Chromium binary; where there is
 * none the tests SKIP and say so (a skip is not a pass).
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const express = require('express');

const PUBLIC = path.join(__dirname, '..', 'public');

function findChromium() {
  const cands = [process.env.RC_SMOKE_CHROMIUM, process.env.PLAYWRIGHT_CHROMIUM].filter(Boolean);
  const root = process.env.PLAYWRIGHT_BROWSERS_PATH || '/opt/pw-browsers';
  try {
    for (const d of fs.readdirSync(root)) {
      // chrome-linux on some Playwright builds, chrome-linux64 on others.
      if (/^chromium-\d+$/.test(d)) cands.push(path.join(root, d, 'chrome-linux', 'chrome'), path.join(root, d, 'chrome-linux64', 'chrome'));
    }
  } catch (e) { /* no browsers dir */ }
  return cands.find((p) => { try { return fs.statSync(p).isFile(); } catch (e) { return false; } }) || null;
}

let pw = null;
try { pw = require('playwright-core'); } catch (e) { pw = null; }
const CHROMIUM = findChromium();
const SKIP = !pw ? 'playwright-core is not installed' : !CHROMIUM ? 'no Chromium binary found (set PLAYWRIGHT_BROWSERS_PATH or RC_SMOKE_CHROMIUM)' : null;

async function serve() {
  const app = express();
  app.get('/email-preferences', (req, res) => res.sendFile(path.join(PUBLIC, 'email-preferences.html')));
  app.use(express.static(PUBLIC));
  const server = http.createServer(app);
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  return { server, base: `http://127.0.0.1:${server.address().port}` };
}

/**
 * Open /email-preferences with this query. `answers['METHOD /path']` is
 * `{ status, body }`; every API request is recorded (method, path, query,
 * body) so a test can say what reached the server and what did not.
 */
async function open(browser, base, query, answers) {
  const ctx = await browser.newContext();
  const seen = [];
  await ctx.route('**/api/**', (route) => {
    const req = route.request();
    const u = new URL(req.url());
    let body = null;
    try { body = req.postData() ? JSON.parse(req.postData()) : null; } catch (e) { body = req.postData(); }
    seen.push({ method: req.method(), path: u.pathname, query: u.search, body });
    const a = answers[`${req.method()} ${u.pathname}`] || { status: 404, body: { error: 'not_stubbed' } };
    return route.fulfill({ status: a.status || 200, contentType: 'application/json', body: JSON.stringify(a.body) });
  });
  await ctx.route(/^https?:\/\/(?!127\.0\.0\.1)/, (route) => route.abort());
  const page = await ctx.newPage();
  await page.goto(`${base}/email-preferences${query}`, { waitUntil: 'load' });
  await page.waitForFunction(() => !/Reading/.test(document.getElementById('status').textContent), null, { timeout: 10000 });
  return { ctx, page, seen };
}

const shown = (page, sel) => page.$eval(sel, (el) => !el.hidden && el.offsetParent !== null).catch(() => false);
const text = (page, sel) => page.$eval(sel, (el) => el.textContent.trim()).catch(() => null);

async function withBrowser(fn) {
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  try {
    await fn(browser, base);
  } finally {
    await browser.close();
    server.close();
  }
}

test('a confirmation link is read on open and confirmed only by the member\'s click', SKIP ? { skip: SKIP } : {}, async () => {
  await withBrowser(async (browser, base) => {
    const { ctx, page, seen } = await open(browser, base, '?signal_confirm=7.abc', {
      'GET /api/email-preferences/signals': { body: { state: 'waiting' } },
      'POST /api/email-preferences/signals/confirm': { body: { confirmed: true } },
    });
    try {
      assert.deepStrictEqual(seen.map((r) => [r.method, r.path, r.query]),
        [['GET', '/api/email-preferences/signals', '?confirm=7.abc']], 'opening the page only reads the link');
      assert.ok(await shown(page, '#sig-confirm'), 'the confirm button is offered');
      assert.ok(!(await shown(page, '#pref-off')) && !(await shown(page, '#pref-on')), 'the plan-notice buttons stay hidden');
      await page.click('#sig-confirm');
      await page.waitForFunction(() => /confirmed/.test(document.getElementById('status').textContent));
      const post = seen.find((r) => r.method === 'POST');
      assert.deepStrictEqual([post.path, post.body], ['/api/email-preferences/signals/confirm', { token: '7.abc' }]);
      assert.ok(!(await shown(page, '#sig-confirm')), 'a used link offers no second click');
    } finally {
      await ctx.close();
    }
  });
});

test('an expired or used confirmation link says so and offers no button', SKIP ? { skip: SKIP } : {}, async () => {
  await withBrowser(async (browser, base) => {
    for (const [answer, words] of [
      [{ body: { state: 'expired' } }, /expired/],
      [{ status: 400, body: { error: 'invalid_link' } }, /not valid/],
      [{ status: 503, body: { error: 'signal_prefs_unreadable' } }, /could not be read/],
    ]) {
      const { ctx, page, seen } = await open(browser, base, '?signal_confirm=7.abc', {
        'GET /api/email-preferences/signals': answer,
      });
      try {
        assert.match(await text(page, '#status'), words);
        assert.ok(!(await shown(page, '#sig-confirm')), `no confirm button (${JSON.stringify(answer.body)})`);
        assert.ok(!seen.some((r) => r.method === 'POST'), 'nothing is written');
      } finally {
        await ctx.close();
      }
    }
  });
});

test('the signal list link stops signal emails on its own door', SKIP ? { skip: SKIP } : {}, async () => {
  await withBrowser(async (browser, base) => {
    const { ctx, page, seen } = await open(browser, base, '?signal_token=sig.tok', {
      'GET /api/email-preferences/signals': { body: { email: true, via: 'link' } },
      'POST /api/email-preferences/signals/unsubscribe': { body: { email: false, via: 'link' } },
    });
    try {
      assert.match(await text(page, '#status'), /You get signal emails/);
      assert.ok(await shown(page, '#sig-off'), 'the stop button is offered');
      assert.ok(!(await shown(page, '#pref-off')), 'not the plan-notice one');
      await page.click('#sig-off');
      await page.waitForFunction(() => /will not get signal emails/.test(document.getElementById('status').textContent));
      assert.deepStrictEqual(seen.map((r) => [r.method, r.path, r.query]), [
        ['GET', '/api/email-preferences/signals', '?token=sig.tok'],
        ['POST', '/api/email-preferences/signals/unsubscribe', '?token=sig.tok'],
      ], 'the signal list door, never /api/email-preferences itself');
      assert.ok(!(await shown(page, '#sig-off')));
    } finally {
      await ctx.close();
    }
    // Already off: said, and no button to press.
    const off = await open(browser, base, '?signal_token=sig.tok', {
      'GET /api/email-preferences/signals': { body: { email: false, via: 'link' } },
    });
    try {
      assert.match(await text(off.page, '#status'), /no signal emails/);
      assert.ok(!(await shown(off.page, '#sig-off')));
    } finally {
      await off.ctx.close();
    }
  });
});

test('the plan-notice link still reaches only its own door', SKIP ? { skip: SKIP } : {}, async () => {
  await withBrowser(async (browser, base) => {
    const { ctx, page, seen } = await open(browser, base, '?token=plan.tok', {
      'GET /api/email-preferences': { body: { subscribed: true, via: 'link' } },
    });
    try {
      assert.deepStrictEqual(seen.map((r) => [r.method, r.path, r.query]),
        [['GET', '/api/email-preferences', '?token=plan.tok']]);
      assert.ok(await shown(page, '#pref-off'));
      assert.ok(!(await shown(page, '#sig-off')) && !(await shown(page, '#sig-confirm')));
    } finally {
      await ctx.close();
    }
  });
});

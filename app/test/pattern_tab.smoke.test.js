'use strict';
/**
 * The Patterns tab in a real browser: the dashboard bundle, the bridge's
 * answers for the fixture store (tests/fixtures/patterns/web_*.json) served
 * at /api/chartpatterns/*, and the DOM asked what it shows.
 *
 *   - a desktop window draws layout B, a phone draws layout A;
 *   - the panels hold no button, link, form or input: no order, confirm,
 *     execute or copy door anywhere in the tab;
 *   - the filters hide and show cards, and say when nothing matches;
 *   - every pattern name fits its box;
 *   - with the flag off the tab is one sentence and the scoreboard is hidden;
 *   - nothing logs an error.
 *
 * Needs Chromium. Where there is none it SKIPS and says so: a skip is not a
 * pass, and preflight on a box with the browser runs it for real.
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const express = require('express');

const PUBLIC = path.join(__dirname, '..', 'public');
const FIX = path.join(__dirname, '..', '..', 'tests', 'fixtures', 'patterns');
const FEED = JSON.parse(fs.readFileSync(path.join(FIX, 'web_feed.json'), 'utf8'));
const BOARD = JSON.parse(fs.readFileSync(path.join(FIX, 'web_scoreboard.json'), 'utf8'));

function findChromium() {
  const cands = [process.env.RC_SMOKE_CHROMIUM, process.env.PLAYWRIGHT_CHROMIUM].filter(Boolean);
  const root = process.env.PLAYWRIGHT_BROWSERS_PATH || '/opt/pw-browsers';
  try {
    for (const d of fs.readdirSync(root)) {
      if (/^chromium-\d+$/.test(d)) {
        cands.push(path.join(root, d, 'chrome-linux', 'chrome'));
        cands.push(path.join(root, d, 'chrome-linux64', 'chrome'));
      }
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
  app.get('/dashboard', (req, res) => res.sendFile(path.join(PUBLIC, 'dashboard.html')));
  app.use(express.static(PUBLIC));
  const server = http.createServer(app);
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  return { server, base: `http://127.0.0.1:${server.address().port}` };
}

async function openTab(browser, base, viewport, feed, board, errors) {
  const ctx = await browser.newContext({ viewport });
  await ctx.addCookies([{ name: 'rc_auth', value: '1', url: base }]);
  await ctx.route('**/api/**', (route) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ ok: true, data: {}, rows: [], items: [] }) }));
  await ctx.route('**/api/stream*', (route) => route.fulfill({ status: 200, contentType: 'text/event-stream', body: ': ok\n\n' }));
  await ctx.route('**/api/chartpatterns/feed', (route) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(feed) }));
  await ctx.route('**/api/chartpatterns/scoreboard', (route) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(board) }));
  await ctx.route(/^https?:\/\/(?!127\.0\.0\.1)/, (route) => route.abort());
  const page = await ctx.newPage();
  page.on('pageerror', (e) => errors.push(`pageerror: ${e.message}`));
  page.on('console', (m) => { if (m.type() === 'error') errors.push(`console.error: ${m.text()}`); });
  await page.goto(`${base}/dashboard#patterns`, { waitUntil: 'load' });
  await page.waitForFunction(() => {
    const feed = document.getElementById('c-patfeed');
    return feed && !feed.querySelector('.skel');
  }, null, { timeout: 15000 });
  await page.waitForTimeout(400);
  return { ctx, page };
}

async function doors(page) {
  return page.$$eval('#p-patfeed *, #p-patboard *', (els) => els
    .filter((e) => /^(BUTTON|A|FORM|INPUT|TEXTAREA)$/.test(e.tagName) || e.getAttribute('role') === 'button' || e.onclick)
    .map((e) => e.outerHTML.slice(0, 120)));
}

test('the Patterns tab draws B on a desktop, A on a phone, and holds no order door', SKIP ? { skip: SKIP } : {}, async () => {
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  const errors = [];
  try {
    for (const [viewport, layout] of [[{ width: 1280, height: 900 }, 'B'], [{ width: 390, height: 844 }, 'A']]) {
      const { ctx, page } = await openTab(browser, base, viewport, FEED, BOARD, errors);
      const title = await page.$eval('.view-head h1', (h) => h.textContent);
      assert.strictEqual(title, 'Pattern signals · PAPER ONLY');
      const got = await page.$$eval('[data-pc-card] .pc', (cs) => cs.map((c) => c.dataset.layout));
      assert.deepStrictEqual(got, FEED.cards.map(() => layout), `${viewport.width}px`);
      assert.deepStrictEqual(await doors(page), [], 'an actionable element in the Patterns tab');
      // Each name fits its box, on one line or two.
      const over = await page.$$eval('[data-pc-name]', (ns) => ns
        .filter((n) => n.scrollWidth > n.parentElement.clientWidth + 1 || n.scrollHeight > n.parentElement.clientHeight + 1)
        .map((n) => n.textContent));
      assert.deepStrictEqual(over, [], 'a pattern name overflows its box');
      // A card is scaled to its box, not drawn at 1080 px inside it.
      const fits = await page.$$eval('[data-pc-card]', (ws) => ws.every((w) => {
        const r = w.firstElementChild.getBoundingClientRect();
        return Math.abs(r.width - w.clientWidth) <= 2;
      }));
      assert.ok(fits, 'a card is not scaled to its box');
      // The filters hide and show.
      await page.selectOption('[data-pc-filter="direction"]', 'short');
      const shown = await page.$$eval('[data-pc-card]', (ws) => ws.filter((w) => !w.hidden).map((w) => w.dataset.direction));
      assert.deepStrictEqual(shown, FEED.cards.filter((c) => c.direction === 'short').map(() => 'short'));
      await page.selectOption('[data-pc-filter="pattern"]', 'flag');
      assert.strictEqual(await page.$eval('[data-pc-none]', (p) => p.hidden), false, 'no match is said, not left blank');
      await page.selectOption('[data-pc-filter="direction"]', '');
      assert.strictEqual(await page.$$eval('[data-pc-card]', (ws) => ws.filter((w) => !w.hidden).length), 1);
      // The scoreboard is the payload's.
      const label = await page.$eval('#c-patboard .pcs-label', (p) => p.textContent);
      assert.strictEqual(label, BOARD.label);
      await ctx.close();
    }
    // Flag off: one sentence, no cards, no scoreboard.
    const off = { state: 'off', message: 'Pattern signals are not on yet', admin_preview: false };
    const { ctx, page } = await openTab(browser, base, { width: 1280, height: 900 }, off, off, errors);
    assert.strictEqual((await page.$eval('#c-patfeed', (c) => c.textContent)).trim(), 'Pattern signals are not on yet');
    assert.strictEqual(await page.$$eval('[data-pc-card]', (ws) => ws.length), 0);
    assert.strictEqual(await page.$eval('#p-patboard', (p) => p.hidden), true);
    await ctx.close();
  } finally {
    await browser.close();
    server.close();
  }
  assert.deepStrictEqual(errors, [], 'errors while rendering the Patterns tab:\n  ' + errors.join('\n  '));
});

'use strict';
/**
 * Render every dashboard view in a real browser and fail on a runtime error.
 *
 * 2026-09-03: a helper declared in one view and called from another shipped
 * to production. `node --check` passed (valid syntax), the seam test passed
 * (it ran the function's text in a VM), preflight was green, and the Account
 * view's yield panel threw ReferenceError on every render. Nothing in the
 * suite RAN the page. This does: headless Chromium, the real bundle, the
 * APIs stubbed to minimal JSON, every view in VIEWS switched to in turn.
 *
 * What fails it: an uncaught page error, a console.error, or a panel that
 * fell into renderPanel's GENERIC error state ("Couldn't load this panel"),
 * which is what a loader that threw looks like. Empty states are fine --
 * stubbed data is empty by design. Named failure states (sign in, offline)
 * are fine too; they are honest answers to the stubs.
 *
 * Needs a Chromium binary. Where there is none (a CI runner without
 * browsers) it SKIPS and says so in the TAP output -- a skip is not a pass,
 * and preflight on a box with the browser runs it for real.
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const express = require('express');

const PUBLIC = process.env.RC_SMOKE_PUBLIC || path.join(__dirname, '..', 'public');
const BUNDLE_OVERRIDE = process.env.RC_SMOKE_DASHBOARD_JS || null;   // serve another dashboard.js (to prove the test bites)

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
const SKIP = !pw ? 'playwright-core is not installed' : !CHROMIUM ? 'no Chromium binary found (set PLAYWRIGHT_BROWSERS_PATH or RC_SMOKE_CHROMIUM)' : null;

// Minimal but SHAPED responses. Empty stubs only exercise every panel's
// empty branch -- the shipped defect this smoke exists for lived in the
// yield panel's populated branch, which `{data:{}}` never reaches.
const FIXTURES = require('./fixtures/dashboard_smoke_fixtures.js');
function fixtureFor(pathname) {
  for (const [prefix, body] of FIXTURES) if (pathname === prefix || pathname.startsWith(prefix + '/') || pathname.startsWith(prefix + '?')) return body;
  return { ok: true, data: {}, rows: [], items: [] };
}

function viewIds() {
  const src = fs.readFileSync(path.join(PUBLIC, 'js', 'dashboard.js'), 'utf8');
  const i = src.indexOf('const VIEWS = [');
  const block = src.slice(i, src.indexOf('];', i));
  return [...block.matchAll(/id:\s*'([a-z-]+)'/g)].map((m) => m[1]);
}

async function serve() {
  const app = express();
  if (BUNDLE_OVERRIDE) app.get('/js/dashboard.js', (req, res) => res.type('application/javascript').send(fs.readFileSync(BUNDLE_OVERRIDE, 'utf8')));
  app.get('/dashboard', (req, res) => res.sendFile(path.join(PUBLIC, 'dashboard.html')));
  app.use(express.static(PUBLIC));
  const server = http.createServer(app);
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  return { server, base: `http://127.0.0.1:${server.address().port}` };
}

test('every dashboard view renders in Chromium without a runtime error', SKIP ? { skip: SKIP } : {}, async (t) => {
  const ids = viewIds();
  assert.ok(ids.length >= 15, `expected the VIEWS list, got ${ids.length}`);
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  const errors = [];
  try {
    const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    await ctx.addCookies([{ name: 'rc_auth', value: '1', url: base }]);
    // Playwright consults routes newest-first: the generic stub is registered
    // FIRST so the specific ones below win.
    await ctx.route('**/api/**', (route) => {
      const u = new URL(route.request().url());
      const fx = fixtureFor(u.pathname);
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(fx) });
    });
    // The live stream: an open, empty event-stream, so EventSource neither
    // errors on the MIME type nor reconnects in a loop.
    await ctx.route('**/api/stream*', (route) => route.fulfill({ status: 200, contentType: 'text/event-stream', body: ': ok\n\n' }));
    await ctx.route(/^https?:\/\/(?!127\.0\.0\.1)/, (route) => route.abort());   // no third-party fetches
    const page = await ctx.newPage();
    page.on('pageerror', (e) => errors.push(`pageerror: ${e.message}\n      ${String(e.stack || '').split('\n').slice(1, 4).join('\n      ')}`));
    page.on('console', (m) => { if (m.type() === 'error') errors.push(`console.error: ${m.text()}`); });
    await page.goto(`${base}/dashboard#home`, { waitUntil: 'load' });

    for (const id of ids) {
      await page.evaluate((v) => { location.hash = '#' + v; }, id);
      await page.waitForTimeout(700);
      const generic = await page.$$eval('.state-block p[data-i18n="dd.err_panel"]',
        (ps) => ps.map((p) => (p.closest('[id]') || {}).id || '?'));
      if (generic.length) errors.push(`view ${id}: panel(s) in the generic error state (a loader threw): ${generic.join(', ')}`);
      t.diagnostic(`view ${id}: ${generic.length} generic panel error(s), ${errors.length} problem(s) so far`);
    }
  } finally {
    await browser.close();
    server.close();
  }
  assert.deepStrictEqual(errors, [], 'runtime errors while rendering the dashboard:\n  ' + errors.join('\n  '));
});

// REACHABILITY, which no source scan can see. The home shell is a template
// string, and `${LOGGED_IN ? \`<section id="p-metrics">…\` : ''}` mutated to
// `${false ? …}` keeps the id in the SOURCE, in order, so every scan that
// pins the deck's panel order stays green while the browser renders nothing
// there. This asks the DOM: the deck's account panels exist, in the order the
// layout guards pin, and each holds its RENDERED component rather than the
// skeleton or the error state.
test('the signed-in home renders the deck\'s account panels, in order, each with its component', SKIP ? { skip: SKIP } : {}, async () => {
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  try {
    const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    await ctx.addCookies([{ name: 'rc_auth', value: '1', url: base }]);
    await ctx.route('**/api/**', (route) => {
      const u = new URL(route.request().url());
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(fixtureFor(u.pathname)) });
    });
    await ctx.route('**/api/stream*', (route) => route.fulfill({ status: 200, contentType: 'text/event-stream', body: ': ok\n\n' }));
    await ctx.route(/^https?:\/\/(?!127\.0\.0\.1)/, (route) => route.abort());
    const page = await ctx.newPage();
    await page.goto(`${base}/dashboard#home`, { waitUntil: 'load' });
    await page.waitForSelector('#c-metrics .mcl', { timeout: 8000 });
    await page.waitForSelector('#c-ctx .ctxrow', { timeout: 8000 });
    const seen = await page.$$eval('.stack > section.panel[id]', (els) => els.map((e) => e.id));
    const deck = ['p-mode', 'p-hero', 'p-metrics', 'p-cmd', 'p-ctx'];
    assert.deepStrictEqual(seen.filter((id) => deck.includes(id)), deck, `deck panels in DOM order; saw ${seen.join(', ')}`);
    assert.ok(await page.$('#c-mode .ms-strip'), 'the status strip rendered');
    assert.ok(await page.$('#c-metrics .mcl'), 'the metric cluster rendered');
    // The context row read the fixture's scan: five subjects, each a chip,
    // and nothing named as not reported.
    const ctxKeys = await page.$$eval('#c-ctx .ctxrow .ctx-k', (els) => els.map((e) => e.textContent.trim()));
    assert.deepStrictEqual(ctxKeys, ['TICK', 'VENUE', 'REGIME', 'MACRO', 'GATE'], `the row's chips, saw ${JSON.stringify(ctxKeys)}`);
    assert.strictEqual(await page.$('#c-ctx .skel'), null, 'the row is past its skeleton');
    assert.strictEqual(await page.$('#c-ctx .state-block'), null, 'the row is not in an error state');
    assert.strictEqual(await page.$('#c-metrics .skel'), null, 'the cluster is past its skeleton');
    assert.strictEqual(await page.$('#c-metrics .state-block'), null, 'the cluster is not in an error state');
    // And the cluster read the fixture: three cells, a figure in each.
    const cells = await page.$$eval('#c-metrics .v', (els) => els.map((e) => e.textContent.trim()));
    assert.strictEqual(cells.length, 3, `three cells, saw ${JSON.stringify(cells)}`);
    assert.ok(cells.every((t) => /\d/.test(t)), `every cell shows a figure: ${JSON.stringify(cells)}`);
  } finally {
    await browser.close();
    server.close();
  }
});

// THE SIGNED-OUT HOME, driven. The context row's shell is deliberately not
// gated on LOGGED_IN, so its loader has to sit OUTSIDE the signed-in block of
// renderHome — placed inside it, every signed-out visitor gets a permanently
// animating skeleton under a heading that announced itself, which is neither
// the empty state nor the error state, and which no scan of loaders can see,
// because the loader exists. Only the browser can say whether it ran.
test('the signed-out home renders the context row, not a skeleton under its heading', SKIP ? { skip: SKIP } : {}, async () => {
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  try {
    const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    // No rc_auth cookie and no token: LOGGED_IN is false.
    await ctx.route('**/api/**', (route) => {
      const u = new URL(route.request().url());
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(fixtureFor(u.pathname)) });
    });
    await ctx.route('**/api/stream*', (route) => route.fulfill({ status: 200, contentType: 'text/event-stream', body: ': ok\n\n' }));
    await ctx.route(/^https?:\/\/(?!127\.0\.0\.1)/, (route) => route.abort());
    const page = await ctx.newPage();
    await page.goto(`${base}/dashboard#home`, { waitUntil: 'load' });
    await page.waitForSelector('#c-ctx .ctxrow', { timeout: 8000 });
    const seen = await page.$$eval('.stack > section.panel[id]', (els) => els.map((e) => e.id));
    for (const gated of ['p-mode', 'p-metrics', 'p-cmd']) assert.ok(!seen.includes(gated), `${gated} is a signed-in panel; saw ${seen.join(', ')}`);
    assert.deepStrictEqual(seen.filter((id) => ['p-hero', 'p-ctx', 'p-next'].includes(id)), ['p-hero', 'p-ctx', 'p-next'], `the row sits under the hero; saw ${seen.join(', ')}`);
    assert.strictEqual(await page.$('#c-ctx .skel'), null, 'the signed-out row is past its skeleton');
    assert.strictEqual(await page.$('#c-ctx .state-block'), null, 'the signed-out row is not in an error state');
    const ctxKeys = await page.$$eval('#c-ctx .ctxrow .ctx-k', (els) => els.map((e) => e.textContent.trim()));
    assert.deepStrictEqual(ctxKeys, ['TICK', 'VENUE', 'REGIME', 'MACRO', 'GATE'], `the row's chips, saw ${JSON.stringify(ctxKeys)}`);
  } finally {
    await browser.close();
    server.close();
  }
});

// The Engine view's risk backstop, driven: the panel reads the shared scan
// through its own guard, and only the browser can say whether the loader is
// reached and the four rows render off the fixture's backstop block.
test('the engine view renders the risk backstop panel with its four rows', SKIP ? { skip: SKIP } : {}, async () => {
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  try {
    const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    await ctx.addCookies([{ name: 'rc_auth', value: '1', url: base }]);
    await ctx.route('**/api/**', (route) => {
      const u = new URL(route.request().url());
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(fixtureFor(u.pathname)) });
    });
    await ctx.route('**/api/stream*', (route) => route.fulfill({ status: 200, contentType: 'text/event-stream', body: ': ok\n\n' }));
    await ctx.route(/^https?:\/\/(?!127\.0\.0\.1)/, (route) => route.abort());
    const page = await ctx.newPage();
    await page.goto(`${base}/dashboard#engine`, { waitUntil: 'load' });
    await page.waitForSelector('#c-ebackstop .rb-row', { timeout: 8000 });
    const labels = await page.$$eval('#c-ebackstop .rb-label', (els) => els.map((e) => e.textContent.trim()));
    // textContent is the source text; the uppercase is the stylesheet's.
    assert.deepStrictEqual(labels, ['Drawdown backstop', 'Position slots', 'New entries', 'Override'], `four rows, saw ${JSON.stringify(labels)}`);
    assert.strictEqual(await page.$('#c-ebackstop .skel'), null, 'past its skeleton');
    assert.strictEqual(await page.$('#c-ebackstop .state-block'), null, 'not in an error state');
    assert.strictEqual((await page.$$('#c-ebackstop .rb-track')).length, 2, 'a bar over the drawdown and one over the slots');
    const seen = await page.$$eval('.stack section.panel[id]', (els) => els.map((e) => e.id));
    const i = seen.indexOf('p-ebackstop');
    assert.ok(i > seen.indexOf('p-ecb') && i < seen.indexOf('p-emods'), `between the engine account and the modules; saw ${seen.join(', ')}`);
  } finally {
    await browser.close();
    server.close();
  }
});

// The v2.1 90m panel, driven in both arms. Off, every door answers 404
// `v21_90m_off` and the panel stays hidden, so a smoke whose stub only ever
// says "off" (or that the panel quietly refused) would pass the view sweep
// above without the board being drawn once. On, the board door's answer is
// the fixture's, and the rows expected are read from the bot's own contract
// snapshot, not from that fixture: a fixture checked against itself agrees
// with itself.
test('the signals view draws the 90m board from the door\'s answer, and keeps the panel hidden while the view is off', SKIP ? { skip: SKIP } : {}, async () => {
  const snapshot = require('../../tests/fixtures/v21_90m/web_snapshot.json').snapshot;
  const { OFF_CODE, OFF_NOTE } = require('../lib/v21_90m_flag');
  const readSymbols = snapshot.rows.filter((r) => r.state === 'read').map((r) => r.symbol).sort();
  const unread = snapshot.rows.filter((r) => r.state === 'unread').length;
  assert.ok(readSymbols.length > 0 && unread > 0, 'the snapshot holds read and unread rows');
  // Counts, never element handles: a failed comparison of a handle has the
  // reporter serialise Playwright's whole client graph, which ran this box
  // out of memory instead of printing the assertion.
  const count = (page, sel) => page.$$eval(sel, (els) => els.length);
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  const open = async (off) => {
    const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    await ctx.addCookies([{ name: 'rc_auth', value: '1', url: base }]);
    await ctx.route('**/api/**', (route) => {
      const u = new URL(route.request().url());
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(fixtureFor(u.pathname)) });
    });
    if (off) {
      await ctx.route('**/api/v21-90m/**', (route) => route.fulfill({
        status: 404, contentType: 'application/json', body: JSON.stringify({ code: OFF_CODE, note: OFF_NOTE }),
      }));
    }
    await ctx.route('**/api/stream*', (route) => route.fulfill({ status: 200, contentType: 'text/event-stream', body: ': ok\n\n' }));
    await ctx.route(/^https?:\/\/(?!127\.0\.0\.1)/, (route) => route.abort());
    const page = await ctx.newPage();
    const asked = [];
    page.on('request', (rq) => { if (rq.url().includes('/api/v21-90m/')) asked.push(new URL(rq.url()).pathname); });
    await page.goto(`${base}/dashboard#signals`, { waitUntil: 'load' });
    return { ctx, page, asked };
  };
  try {
    // On: the board, one row per pair, a Card button on every read row and
    // none on the unread one, the record from its own door, no error state.
    const on = await open(false);
    await on.page.waitForSelector('#c-live90m table.rc90-board', { timeout: 8000 });
    assert.strictEqual(await on.page.$eval('#p-live90m', (s) => s.hidden), false, 'the panel is shown');
    assert.strictEqual(await count(on.page, '#c-live90m .state-block'), 0, 'the board is in no empty or error state');
    assert.strictEqual(await count(on.page, '#c-live90m .skel'), 0, 'the board is past its skeleton');
    assert.strictEqual(await count(on.page, '#c-live90m table.rc90-board tbody tr'), snapshot.rows.length, 'one row per pair');
    assert.strictEqual(await count(on.page, '#c-live90m tr.rc90-unread'), unread, 'the unread pair says so');
    const cards = (await on.page.$$eval('#c-live90m [data-rc90-symbol]', (bs) => bs.map((b) => b.getAttribute('data-rc90-symbol')))).sort();
    assert.deepStrictEqual(cards, readSymbols, 'a Card button on every read pair, and only there');
    // The record read from its own door: one column per window the bot's
    // record shows, under that window's label. The heading alone is drawn for
    // an unreadable record too, so it proves nothing.
    const byId = new Map(snapshot.record.windows.map((w) => [w.id, w.label]));
    const shownLabels = snapshot.record.shown.map((id) => byId.get(id));
    assert.ok(shownLabels.length >= 2 && shownLabels.every((l) => typeof l === 'string'), 'the snapshot record shows labelled windows');
    const drawn = await on.page.$$eval('#c-live90m .rc90-record .rc90-win .rc90-wl', (els) => els.map((e) => e.textContent));
    assert.deepStrictEqual(drawn, shownLabels, 'the record\'s windows, as the bot shows them');
    assert.ok(on.asked.includes('/api/v21-90m/stats'), `the record was asked of its own door; asked ${on.asked.join(', ')}`);
    await on.ctx.close();

    // Off: the same page, every door 404 `v21_90m_off`. The panel stays
    // hidden and draws neither a board nor the generic error. (Its host holds
    // renderPanel's empty state, inside the hidden section.)
    const off = await open(true);
    await off.page.waitForSelector('#p-live90m', { state: 'attached', timeout: 8000 });
    await off.page.waitForTimeout(1200);
    assert.ok(off.asked.includes('/api/v21-90m/board'), `the board door was asked; asked ${off.asked.join(', ')}`);
    assert.strictEqual(await off.page.$eval('#p-live90m', (s) => s.hidden), true, 'off keeps the panel hidden');
    assert.strictEqual(await count(off.page, '#c-live90m table.rc90-board'), 0, 'off draws no board');
    assert.strictEqual(await count(off.page, '#c-live90m p[data-i18n="dd.err_panel"]'), 0, 'off is not an error');
    await off.ctx.close();
  } finally {
    await browser.close();
    server.close();
  }
});

test('the smoke reports itself as SKIPPED, never as passed, when it cannot run', () => {
  // A skip is visible in TAP as "# SKIP <reason>"; this test exists so the
  // reason is printed even when the run above is skipped.
  if (SKIP) console.log(`# SMOKE SKIPPED: ${SKIP}`);
  assert.ok(true);
});

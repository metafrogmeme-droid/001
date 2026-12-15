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

const { findChromium } = require('./helpers/find_chromium');

let pw = null;
try { pw = require('playwright-core'); } catch (e) { pw = null; }
const CHROMIUM = findChromium();
const SKIP = !pw ? 'playwright-core is not installed' : !CHROMIUM ? 'no Chromium binary found (set PLAYWRIGHT_BROWSERS_PATH or RC_SMOKE_CHROMIUM)' : null;

// Minimal but SHAPED responses. Empty stubs only exercise every panel's
// empty branch -- the shipped defect this smoke exists for lived in the
// yield panel's populated branch, which `{data:{}}` never reaches.
const FIXTURES = require('./fixtures/dashboard_smoke_fixtures.js');
// What every door the fixtures do not name answers: a 200 with no reading in it.
const GENERIC_BODY = { ok: true, data: {}, rows: [], items: [] };
function fixtureFor(pathname) {
  for (const [prefix, body] of FIXTURES) if (pathname === prefix || pathname.startsWith(prefix + '/') || pathname.startsWith(prefix + '?')) return body;
  return GENERIC_BODY;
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

// THE 90M PANEL, IN EACH STATE ITS DOOR CAN ANSWER. The Signals view's 90m
// panel is in the page hidden, and only an answer that is not the off 404
// shows it (mountLive90m). The walk above draws one state, a member's board.
// These drive three, each to its own rendering: off keeps the panel hidden
// and asks for nothing more; a board shows it drawn from the answer; and a
// 200 that is not a board shows it in the error state, never hidden and never
// an empty board. That last body is GENERIC_BODY, which is what the walk was
// sent, and failed on, before the fixtures had the 90m doors. The answers are
// the doors' own (helpers/v21_90m_answers.js; v21_90m_view.test.js holds
// them to the real routes).
const Answers90m = require('./helpers/v21_90m_answers');

/** The Signals view with the 90m board door answering `[status, body]`; `fn(page, asked, errors)` once the panel settled. */
async function signalsWith90m([status, body], fn) {
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  const asked = [];
  const errors = [];
  try {
    const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    await ctx.addCookies([{ name: 'rc_auth', value: '1', url: base }]);
    await ctx.route('**/api/**', (route) => {
      const u = new URL(route.request().url());
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(fixtureFor(u.pathname)) });
    });
    await ctx.route('**/api/stream*', (route) => route.fulfill({ status: 200, contentType: 'text/event-stream', body: ': ok\n\n' }));
    await ctx.route(/^https?:\/\/(?!127\.0\.0\.1)/, (route) => route.abort());
    // Registered last, so it wins: every 90m door, and what each was asked.
    await ctx.route('**/api/v21-90m/**', (route) => {
      const u = new URL(route.request().url());
      asked.push(u.pathname + u.search);
      const door = u.pathname.slice('/api/v21-90m/'.length);
      const [st, b] = door === 'board' ? [status, body]
        : door === 'stats' ? [200, Answers90m.statsAnswer()]
          : door === 'symbol' ? [200, Answers90m.symbolAnswer(u.searchParams.get('symbol'))]
            : [404, { error: 'not_found' }];
      return route.fulfill({ status: st, contentType: 'application/json', body: JSON.stringify(b) });
    });
    const page = await ctx.newPage();
    // Page errors only: Chromium logs a 404 to the console, and off IS a 404.
    page.on('pageerror', (e) => errors.push(`pageerror: ${e.message}`));
    await page.goto(`${base}/dashboard#signals`, { waitUntil: 'load' });
    // Settled: empty before the loader runs, skeletons while it does, then what it drew.
    await page.waitForFunction(() => {
      const el = document.getElementById('c-live90m');
      return !!el && el.children.length > 0 && !el.querySelector('.skel');
    }, null, { timeout: 8000 });
    return await fn(page, asked, errors);
  } finally {
    await browser.close();
    server.close();
  }
}

const hidden90m = (page) => page.$eval('#p-live90m', (s) => s.hidden);

test('the 90m panel: off, the door\'s 404 keeps it hidden, and nothing more is asked', SKIP ? { skip: SKIP } : {}, async () => {
  await signalsWith90m([404, Answers90m.offAnswer()], async (page, asked, errors) => {
    // The panel starts hidden, so "hidden" alone would pass on a loader that never ran.
    assert.deepStrictEqual(asked, ['/api/v21-90m/board'], 'the board door was asked, and the record door was not');
    assert.strictEqual(await hidden90m(page), true, 'the panel is hidden');
    assert.strictEqual(await page.$('#c-live90m .rc90-board'), null, 'no board drawn');
    assert.strictEqual(await page.$('#c-live90m [data-i18n="dd.err_panel"]'), null, 'not the error state');
    assert.deepStrictEqual(errors, []);
  });
});

test('the 90m panel: a member\'s board shows it, drawn from the answer, and a card is asked for by query', SKIP ? { skip: SKIP } : {}, async () => {
  const answer = Answers90m.boardAnswer(true);
  const rows = answer.v21_90m.rows;
  const read = rows.filter((r) => r.state === 'read');
  const fresh = read.find((r) => r.state_now === 'fresh');
  assert.ok(read.length && read.length < rows.length && fresh, 'the reading has a fresh pair, pairs read and a pair not read');
  await signalsWith90m([200, answer], async (page, asked, errors) => {
    assert.strictEqual(await hidden90m(page), false, 'the panel is shown');
    assert.strictEqual(await page.$('#c-live90m .state-block'), null, 'neither the error state nor the empty one');
    assert.deepStrictEqual([...asked].sort(), ['/api/v21-90m/board', '/api/v21-90m/stats'], 'the board and its record');
    const names = await page.$$eval('#c-live90m .rc90-board tbody tr', (trs) => trs.map((tr) => tr.querySelector('td').textContent.trim()));
    assert.deepStrictEqual([...names].sort(), rows.map((r) => r.base).sort(), 'a row per pair the board holds');
    const buttons = await page.$$eval('#c-live90m [data-rc90-symbol]', (bs) => bs.map((b) => b.getAttribute('data-rc90-symbol')));
    assert.deepStrictEqual([...buttons].sort(), read.map((r) => r.symbol).sort(), 'a card button per read pair, none for a pair not read');
    assert.strictEqual((await page.$$('#c-live90m .rc90-win')).length, 2, 'the record\'s two windows');
    // The panel's one control: a pair's card, the pair sent as a query parameter.
    await page.click(`#c-live90m [data-rc90-symbol="${fresh.symbol}"]`);
    await page.waitForFunction(() => {
      const el = document.getElementById('c-live90m-card');
      return !!el && el.children.length > 0 && !el.querySelector('.skel');
    }, null, { timeout: 8000 });
    assert.ok(asked.includes(`/api/v21-90m/symbol?symbol=${fresh.symbol}`), `the card door, by query; asked ${JSON.stringify(asked)}`);
    assert.ok(await page.$('#c-live90m-card .rc90-card'), 'the card is drawn');
    assert.match(await page.$eval('#c-live90m-card .rc90-card', (c) => c.textContent), /FRESH until/);
    assert.deepStrictEqual(errors, []);
  });
});

test('the 90m panel: a 200 that is not a board shows it in the error state, never hidden and never an empty board', SKIP ? { skip: SKIP } : {}, async () => {
  await signalsWith90m([200, GENERIC_BODY], async (page, asked, errors) => {
    assert.ok(asked.includes('/api/v21-90m/board'), 'the board door was asked');
    assert.strictEqual(await hidden90m(page), false, 'a failed read is shown, not hidden');
    assert.ok(await page.$('#c-live90m .state-block p[data-i18n="dd.err_panel"]'), 'the error state');
    assert.strictEqual(await page.$('#c-live90m .rc90-board'), null, 'no board drawn');
    assert.deepStrictEqual(errors, []);
  });
});

/** The 90m panel's failure state, as values: a failed comparison of an element handle eats the box (see below). */
const failure90m = (page) => page.$eval('#c-live90m', (el) => ({
  generic: el.querySelectorAll('.state-block [data-i18n="dd.err_panel"]').length,
  unlinked: el.querySelectorAll('.state-block [data-i18n="dd.err_bot_unlinked"]').length,
  unlinkedWords: /not connected to the trading bot/.test(el.textContent),
  retry: el.querySelectorAll('.state-block button').length,
}));

// routes/v21_90m.js answers 503 {error: 'v21_90m_unavailable'} when the website
// cannot read the reading it holds from the bot's push, or a door faults. On 14
// Dec 2026 the panel read that as "This site is not connected to the trading
// bot", with no Retry: the error model took any 503 code it did not know for
// the site's isConfigured() refusal. It no longer does (panel-error-model.js,
// panelFailure), and this is that rule in the page. The control, a 503 with no
// code, draws the unlinked sentence, so its absence in the first arm is a
// reading and not a selector that never matches.
test('the 90m panel: the board door\'s own 503 is its failed read, with a Retry, not a site with no bot', SKIP ? { skip: SKIP } : {}, async () => {
  await signalsWith90m([503, { error: 'v21_90m_unavailable' }], async (page, asked, errors) => {
    assert.strictEqual(await hidden90m(page), false, 'a failed read is shown, not hidden');
    const s = await failure90m(page);
    assert.strictEqual(s.unlinked, 0, 'the 90m door\'s 503 was read as a site not connected to the bot');
    assert.strictEqual(s.unlinkedWords, false, 'the unlinked sentence is on the panel');
    assert.strictEqual(s.generic, 1, 'the panel\'s own "could not load" state');
    assert.strictEqual(s.retry, 1, 'with a Retry');
    // The Retry is a working door: it asks the board again, and the panel says the same.
    const boards = () => asked.filter((a) => a === '/api/v21-90m/board').length;
    const before = boards();
    await page.click('#c-live90m .state-block button');
    const end = Date.now() + 8000;
    while (boards() === before && Date.now() < end) await new Promise((r) => setTimeout(r, 50));
    assert.ok(boards() > before, `Retry did not ask the board door again; asked ${JSON.stringify(asked)}`);
    await page.waitForFunction(() => {
      const el = document.getElementById('c-live90m');
      return !!el && !el.querySelector('.skel') && el.querySelectorAll('.state-block button').length === 1;
    }, null, { timeout: 8000 });
    assert.deepStrictEqual(await failure90m(page), s, 'after Retry, the same failed read');
    assert.deepStrictEqual(errors, []);
  });
  await signalsWith90m([503, {}], async (page, asked, errors) => {
    assert.strictEqual(await hidden90m(page), false);
    const s = await failure90m(page);
    assert.strictEqual(s.unlinked, 1, 'a 503 with no code is the unlinked sentence');
    assert.strictEqual(s.unlinkedWords, true);
    assert.strictEqual(s.retry, 0, 'and no Retry');
    assert.strictEqual(s.generic, 0);
    assert.deepStrictEqual(errors, []);
  });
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

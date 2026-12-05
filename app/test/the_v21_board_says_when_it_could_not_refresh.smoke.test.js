'use strict';
/**
 * The dashboard's v2.1 board in a real browser: a refresh that fails is drawn
 * as that.
 *
 * A panel keeps what it last drew when a later read fails (stale beats
 * blank). For most panels that is right. For this one the last drawing holds
 * a coloured side and "until 02:45 UTC", and both are claims about now. So
 * the board keeps its last reading and redraws it: "Not refreshed", no
 * colour, no entry window. And the redraw has to land: a panel stops
 * listening after its own wait, so the board's read gives up before that.
 *
 * The parts are driven without a browser in v21_board_model.test.js (the page
 * model, and the dashboard's wiring with stand-ins for the panel frame and
 * the view's timer). This drives the page itself, with the real frame and
 * the real timers, on a clock the test moves:
 *  - the Signals view draws the board the door answers, in colour, with an
 *    entry window;
 *  - the door answers 503 on the next refresh: the same rows, said to be not
 *    refreshed, with no colour and no window;
 *  - the door answers nothing at all: the same, once the read gives up and
 *    before the panel stops waiting;
 *  - the door answers again: the board is drawn as it is.
 * And the two failures with no board to keep:
 *  - a door that cannot be read is the panel's error state, with no row;
 *  - a website that is still starting is waited out by the panel itself, as
 *    on every other panel, and the board then fills in with no click. That
 *    is what the strict read is for: it carries the website's reason to the
 *    panel.
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const express = require('express');

const PUBLIC = path.join(__dirname, '..', 'public');
const FIXTURES = require('./fixtures/dashboard_smoke_fixtures.js');
function fixtureFor(pathname) {
  for (const [prefix, body] of FIXTURES) if (pathname === prefix || pathname.startsWith(prefix + '/') || pathname.startsWith(prefix + '?')) return body;
  return { ok: true, data: {}, rows: [], items: [] };
}
const BOARD = fixtureFor('/api/signals/v21');

function findChromium() {
  const cands = [process.env.RC_SMOKE_CHROMIUM].filter(Boolean);
  const root = process.env.PLAYWRIGHT_BROWSERS_PATH || '/opt/pw-browsers';
  try { for (const d of fs.readdirSync(root)) if (/^chromium-\d+$/.test(d)) cands.push(path.join(root, d, 'chrome-linux', 'chrome')); } catch (e) { /* none */ }
  return cands.find((p) => { try { return fs.statSync(p).isFile(); } catch (e) { return false; } }) || null;
}
let pw = null; try { pw = require('playwright-core'); } catch (e) { pw = null; }
const CHROMIUM = findChromium();
const SKIP = !pw ? 'playwright-core is not installed' : !CHROMIUM ? 'no Chromium binary found (set PLAYWRIGHT_BROWSERS_PATH or RC_SMOKE_CHROMIUM)' : null;

// A market the fixture's reading holds with an open entry window.
const OPEN = 'ARBUSDT';
// How often the view draws the board again, and a little more.
const A_REFRESH_MS = 31000;

async function serve() {
  const app = express();
  app.get('/dashboard', (req, res) => res.sendFile(path.join(PUBLIC, 'dashboard.html')));
  app.use(express.static(PUBLIC));
  const server = http.createServer(app);
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  return { server, base: `http://127.0.0.1:${server.address().port}` };
}

/** What the board panel shows right now. */
function drawn(symbol) {
  const el = document.getElementById('c-v21');
  if (!el) return null;
  const row = el.querySelector(`tr[data-v21="${symbol}"]`);
  const entry = row && row.querySelector('td[data-label="Entry"]');
  return {
    rows: el.querySelectorAll('tr[data-v21]').length,
    coloured: el.querySelectorAll('.chip--up, .chip--down').length,
    notRefreshed: /Not refreshed/.test(el.textContent),
    failed: el.querySelectorAll('.state-block').length,
    generic: el.querySelectorAll('[data-i18n="dd.err_panel"]').length,
    waiting: el.querySelectorAll('[data-i18n="dd.err_starting_auto"]').length,
    unlinked: el.querySelectorAll('[data-i18n="dd.err_bot_unlinked"]').length,
    retry: el.querySelectorAll('.state-block button').length,
    entry: entry ? entry.textContent.trim() : null,
  };
}

/** Ask the page until `ok(state)`, in this process's own time. */
async function until(page, ok, what, ms = 15000) {
  const end = Date.now() + ms;
  let state = null;
  for (;;) {
    state = await page.evaluate(drawn, OPEN);
    if (state && ok(state)) return state;
    if (Date.now() > end) assert.fail(`${what}: the panel shows ${JSON.stringify(state)}`);
    await new Promise((r) => setTimeout(r, 50));
  }
}

test('a board that could not be refreshed says so, and takes its colour and its entry window back', SKIP ? { skip: SKIP } : {}, async () => {
  assert.equal(BOARD.state, 'read', 'the fixture is a current reading');
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  try {
    const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    await ctx.addCookies([{ name: 'rc_auth', value: '1', url: base }]);
    // Playwright consults routes newest-first: the generic stub goes in
    // first so the board door's own route wins.
    await ctx.route('**/api/**', (route) => {
      const u = new URL(route.request().url());
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(fixtureFor(u.pathname)) });
    });
    await ctx.route('**/api/stream*', (route) => route.fulfill({ status: 200, contentType: 'text/event-stream', body: ': ok\n\n' }));
    await ctx.route(/^https?:\/\/(?!127\.0\.0\.1)/, (route) => route.abort());
    let door = 'answers';
    const asked = [];
    await ctx.route('**/api/signals/v21', (route) => {
      asked.push(door);
      if (door === 'refuses') {
        return route.fulfill({ status: 503, contentType: 'application/json', body: JSON.stringify({ error: 'v21_unavailable' }) });
      }
      // Never answered: only the page's own deadline ends this read.
      if (door === 'silent') return undefined;
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(BOARD) });
    });

    const page = await ctx.newPage();
    const errors = [];
    page.on('pageerror', (e) => errors.push(e.message));
    await page.clock.install();
    await page.goto(`${base}/dashboard#signals`, { waitUntil: 'load' });

    // The door answers: the board is drawn in colour, with an entry window.
    const first = await until(page, (s) => s.rows > 0, 'the board was never drawn');
    assert.equal(first.rows, BOARD.v21.rows.length, 'a member is drawn every market');
    assert.ok(first.coloured > 0, JSON.stringify(first));
    assert.match(first.entry, /^until \d\d:\d\d UTC$/);
    assert.equal(first.notRefreshed, false);

    // The door refuses the next refresh. The rows stay, said to be not refreshed.
    door = 'refuses';
    await page.clock.runFor(A_REFRESH_MS);
    const refused = await until(page, (s) => s.notRefreshed, 'a refused refresh was not said');
    assert.equal(refused.rows, first.rows, 'the last reading is still shown');
    assert.equal(refused.coloured, 0, 'a side kept its colour on a board that could not be refreshed');
    assert.equal(refused.entry, 'not offered: reading not current');
    assert.equal(refused.failed, 0, 'the panel is not in its error state: it has a board to show');

    // The door answers again, and the board is drawn as it is.
    door = 'answers';
    await page.clock.runFor(A_REFRESH_MS);
    const back = await until(page, (s) => !s.notRefreshed && s.coloured > 0, 'the board did not come back');
    assert.deepStrictEqual(back, first);

    // The door answers nothing. The read gives up by itself, and soon enough
    // that the panel is still listening when it does.
    door = 'silent';
    const before = asked.length;
    await page.clock.runFor(A_REFRESH_MS);
    assert.ok(asked.length > before, 'the refresh never asked the door');
    await page.clock.runFor(8000);
    const silent = await until(page, (s) => s.notRefreshed, 'a read that never answered left the board as it was');
    assert.equal(silent.coloured, 0);
    assert.equal(silent.entry, 'not offered: reading not current');
    assert.equal(silent.rows, first.rows);

    assert.deepStrictEqual(errors, []);
    await ctx.close();
  } finally { await browser.close(); server.close(); }
});

test('with no board to keep, a door that cannot be read is the panel\'s error state', SKIP ? { skip: SKIP } : {}, async () => {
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
    await ctx.route('**/api/signals/v21', (route) => route.fulfill({
      status: 503, contentType: 'application/json', body: JSON.stringify({ error: 'v21_unavailable' }) }));
    const page = await ctx.newPage();
    await page.goto(`${base}/dashboard#signals`, { waitUntil: 'load' });
    const state = await until(page, (s) => s.failed > 0, 'the panel never said it failed');
    assert.equal(state.generic, 1, 'the panel\'s own "could not load" state');
    // Not the sentence a 503 gets by default: the website failed to read its
    // own saved scan, which is not a missing link to the bot, and can be retried.
    assert.equal(state.unlinked, 0, 'the board door\'s 503 was read as a site not connected to the bot');
    assert.equal(state.retry, 1, 'with a Retry');
    assert.equal(state.rows, 0, 'no row is drawn for a board nobody read');
    assert.equal(state.coloured, 0);
    assert.equal(state.notRefreshed, false, 'there was no earlier board to call not refreshed');
    await ctx.close();
  } finally { await browser.close(); server.close(); }
});

test('the board waits out a starting website by itself', SKIP ? { skip: SKIP } : {}, async () => {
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
    // The website's own not-ready answer (lib/not_ready_gate.js), then the board.
    let starting = true;
    await ctx.route('**/api/signals/v21', (route) => (starting
      ? route.fulfill({ status: 503, contentType: 'application/json', headers: { 'Retry-After': '15' },
        body: JSON.stringify({ error: 'starting', reason: 'starting' }) })
      : route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(BOARD) })));
    const page = await ctx.newPage();
    await page.clock.install();
    await page.goto(`${base}/dashboard#signals`, { waitUntil: 'load' });
    const during = await until(page, (s) => s.waiting > 0, 'the panel never said the site is starting');
    assert.equal(during.generic, 0, 'a starting website is not a panel that failed');
    assert.equal(during.rows, 0);
    // The website is ready. With no click, the board fills in.
    starting = false;
    await page.clock.runFor(60000);
    const after = await until(page, (s) => s.rows > 0, 'the board never filled in by itself');
    assert.equal(after.rows, BOARD.v21.rows.length);
    assert.ok(after.coloured > 0);
    assert.deepStrictEqual([after.waiting, after.generic, after.notRefreshed], [0, 0, false]);
    await ctx.close();
  } finally { await browser.close(); server.close(); }
});

test('the smoke reports itself as SKIPPED, never as passed, when it cannot run', () => {
  const src = fs.readFileSync(__filename, 'utf8');
  const browserTests = src.match(/^test\('[^\n]*', SKIP \? \{ skip: SKIP \} : \{\}, async/gm) || [];
  assert.equal(browserTests.length, 3, 'every browser test is gated on SKIP');
  if (SKIP) assert.match(SKIP, /not installed|no Chromium/);
});

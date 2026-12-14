'use strict';
/**
 * The Signals view's v2.1 90m panel in a real browser: a board door that
 * answers 503 is the website's own read failing, and the panel says that.
 *
 * The 90m reading reaches the website by the bot's push, and the website
 * holds it (lib/v21_90m_board.js). routes/v21_90m.js answers 503
 * `{error: 'v21_90m_unavailable'}` when it cannot read what it holds, or a
 * door faults. On 14 Dec 2026, in headless Chromium, that 503 fell to the
 * error model's bare-503 row: "This site is not connected to the trading
 * bot", with no Retry. That names a cause nobody measured, and takes away
 * the one control that can help.
 *
 * The model is driven without a browser in panel_error_reasons.test.js, and
 * the door's real answer through the model in v21_90m_web.test.js. This
 * drives the page: the real bundle, the real panel frame, the real
 * mustRead. Both arms:
 *  - the door's 503 with its code: the panel shows, in its own failure
 *    state, with a Retry, and without the unlinked sentence; and Retry asks
 *    the door again;
 *  - the control, a 503 with no code: the unlinked sentence, with no Retry.
 *    It shows the page can draw that sentence here, so its absence above is
 *    a reading and not a selector that never matches.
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

function findChromium() {
  const cands = [process.env.RC_SMOKE_CHROMIUM].filter(Boolean);
  const root = process.env.PLAYWRIGHT_BROWSERS_PATH || '/opt/pw-browsers';
  try { for (const d of fs.readdirSync(root)) if (/^chromium-\d+$/.test(d)) cands.push(path.join(root, d, 'chrome-linux', 'chrome')); } catch (e) { /* none */ }
  return cands.find((p) => { try { return fs.statSync(p).isFile(); } catch (e) { return false; } }) || null;
}
let pw = null; try { pw = require('playwright-core'); } catch (e) { pw = null; }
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

/** What the 90m panel shows right now. */
function drawn() {
  const section = document.getElementById('p-live90m');
  const el = document.getElementById('c-live90m');
  if (!section || !el) return null;
  return {
    hidden: section.hidden,
    failed: el.querySelectorAll('.state-block').length,
    generic: el.querySelectorAll('.state-block [data-i18n="dd.err_panel"]').length,
    unlinked: el.querySelectorAll('.state-block [data-i18n="dd.err_bot_unlinked"]').length,
    unlinkedWords: /not connected to the trading bot/.test(el.textContent),
    retry: el.querySelectorAll('.state-block button').length,
  };
}

/** Ask the page until `ok(state)`, in this process's own time. */
async function until(page, ok, what, ms = 15000) {
  const end = Date.now() + ms;
  let state = null;
  for (;;) {
    state = await page.evaluate(drawn);
    if (state && ok(state)) return state;
    if (Date.now() > end) assert.fail(`${what}: the panel shows ${JSON.stringify(state)}`);
    await new Promise((r) => setTimeout(r, 50));
  }
}

/** A signed-in Signals view whose 90m board door answers `status` with `body`. */
async function signalsWithBoardDoor(browser, base, status, body) {
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  await ctx.addCookies([{ name: 'rc_auth', value: '1', url: base }]);
  // Playwright consults routes newest-first: the generic stub goes in first
  // so the board door's own route wins.
  await ctx.route('**/api/**', (route) => {
    const u = new URL(route.request().url());
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(fixtureFor(u.pathname)) });
  });
  await ctx.route('**/api/stream*', (route) => route.fulfill({ status: 200, contentType: 'text/event-stream', body: ': ok\n\n' }));
  await ctx.route(/^https?:\/\/(?!127\.0\.0\.1)/, (route) => route.abort());
  const asked = { board: 0 };
  await ctx.route('**/api/v21-90m/board', (route) => {
    asked.board += 1;
    return route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
  });
  const page = await ctx.newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  await page.goto(`${base}/dashboard#signals`, { waitUntil: 'load' });
  return { ctx, page, asked, errors };
}

test('the 90m board door\'s 503 is the panel\'s own failure, with a Retry, not a site with no bot', SKIP ? { skip: SKIP } : {}, async () => {
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  try {
    // The door's own code.
    const coded = await signalsWithBoardDoor(browser, base, 503, { error: 'v21_90m_unavailable' });
    const state = await until(coded.page, (s) => s.failed > 0, 'the 90m panel never said it failed');
    assert.equal(state.hidden, false, 'a 90m view that answered is not hidden: only "off" hides it');
    assert.equal(state.unlinked, 0, 'the 90m door\'s 503 was read as a site not connected to the bot');
    assert.equal(state.unlinkedWords, false, 'the unlinked sentence is on the panel');
    assert.equal(state.generic, 1, 'the panel\'s own "could not load" state');
    assert.equal(state.retry, 1, 'with a Retry');
    // The Retry is a working door: it asks the board again.
    const before = coded.asked.board;
    await coded.page.click('#c-live90m .state-block button');
    const end = Date.now() + 8000;
    while (coded.asked.board === before && Date.now() < end) await new Promise((r) => setTimeout(r, 50));
    assert.ok(coded.asked.board > before, 'Retry did not ask the board door again');
    await until(coded.page, (s) => s.failed > 0 && s.retry === 1, 'after Retry the panel lost its failure state');
    assert.deepStrictEqual(coded.errors, []);
    await coded.ctx.close();

    // The control: a 503 with no code is the site not linked to the bot,
    // with no Retry. The same page and selectors can see that sentence.
    const bare = await signalsWithBoardDoor(browser, base, 503, {});
    const control = await until(bare.page, (s) => s.failed > 0, 'the 90m panel never said it failed (control)');
    assert.equal(control.hidden, false);
    assert.equal(control.unlinked, 1, 'a 503 with no code is the unlinked sentence');
    assert.equal(control.unlinkedWords, true);
    assert.equal(control.retry, 0, 'and no Retry');
    assert.equal(control.generic, 0);
    assert.deepStrictEqual(bare.errors, []);
    await bare.ctx.close();
  } finally { await browser.close(); server.close(); }
});

test('the smoke reports itself as SKIPPED, never as passed, when it cannot run', () => {
  const src = fs.readFileSync(__filename, 'utf8');
  const browserTests = src.match(/^test\('[^\n]*', SKIP \? \{ skip: SKIP \} : \{\}, async/gm) || [];
  assert.equal(browserTests.length, 1, 'every browser test is gated on SKIP');
  if (SKIP) assert.match(SKIP, /not installed|no Chromium/);
});

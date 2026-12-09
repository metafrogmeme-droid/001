'use strict';
/**
 * The Gate Passport draws on the real agent page, in a real browser, and fits
 * a phone. Driven in Chromium: the module is unit-tested in
 * gate_passport_ui.test.js, and what those tests cannot see is whether
 * strategy.html loads it, calls it with its own host, and lays out a
 * four-column gate table and 64-character seal hashes inside 360px.
 *
 *   1. on a phone the page does not scroll sideways, the passport is on
 *      screen, and every call row and the table's scroll box fit inside it;
 *   2. a published sheet draws every gate, its verdict, and "Not reported"
 *      for a gate it leaves out;
 *   3. an agent with no sheet reads "No gate sheet published yet", beside its
 *      calls; a passport that could not be fetched says so, and nothing else.
 *
 * Needs a Chromium binary. Where there is none it SKIPS and says so: a skip is
 * not a pass, and preflight on a box with the browser runs it for real.
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const express = require('express');

const { GATES } = require('../public/js/strategy-gates');

const PUBLIC = path.join(__dirname, '..', 'public');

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

const AGENT = { id: 'scalper', name: 'Scalper', icon: '⚡', tagline: 'Short holds on liquid pairs.',
  how: 'Enters on a short-term trend and exits fast.', risk_label: 'Medium', regime: 'Any', horizon: 'Minutes' };

function publishedSheet() {
  const gates = GATES.map((g) => ({ id: g.id, label: g.label, blocking: g.blocking, reported: true,
    status: g.blocking ? 'pass' : 'info', date: '2026-12-07', lab_commit: '0123456789abcdef0123456789abcdef01234567' }));
  gates.find((g) => g.id === 'cost_2x').status = 'fail';
  gates.find((g) => g.id === 'cost_2x').note = 'Net result turned negative once fees and slippage were doubled on every window.';
  const gap = gates.find((g) => g.id === 'delay_1bar');
  for (const k of ['status', 'date', 'lab_commit']) delete gap[k];
  gap.reported = false;
  return { state: 'published', sheet: { schema: 'runeclaw.gate-sheet/1', slug: 'scalper', published_at: '2026-12-08', gates },
    verdict: { state: 'rejected', blocking_total: 8, blocking_reported: 7, blocking_failed: ['cost_2x'] } };
}

const CALLS = {
  state: 'read',
  calls: [
    { key: 'arena:000000000000000001', seal: 'a1'.repeat(32), sealed_at: '2026-12-09T08:00:00.000Z', day: '2026-12-09', source: 'own', in_root: null },
    { key: 'arena:000000000000000002', seal: 'b2'.repeat(32), sealed_at: '2026-12-08T08:00:00.000Z', day: '2026-12-08', source: 'copied', in_root: true },
  ],
  days: [
    { day: '2026-12-09', state: 'open' },
    { day: '2026-12-08', state: 'rooted', root: 'c3'.repeat(32), seal_count: 41,
      anchors: [{ chain: 'base', tx: '0x' + 'd4'.repeat(32) }, { chain: 'dogeos', tx: '0x' + 'e5'.repeat(32) }] },
  ],
};

async function serve() {
  const app = express();
  app.get('/agents/:slug', (req, res) => res.sendFile(path.join(PUBLIC, 'strategy.html')));
  app.use(express.static(PUBLIC));
  const server = http.createServer(app);
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  return { server, base: `http://127.0.0.1:${server.address().port}` };
}

async function render(viewport, passport) {
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  const errors = [];
  try {
    const ctx = await browser.newContext({ viewport, deviceScaleFactor: 1 });
    await ctx.route('**/api/**', (route) => {
      const u = new URL(route.request().url());
      if (u.pathname === '/api/public/strategies') {
        return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ agents: [AGENT] }) });
      }
      if (u.pathname === '/api/public/gate-passport/scalper') {
        if (passport === 'fail') return route.fulfill({ status: 502, contentType: 'application/json', body: '{"error":"Passport unavailable"}' });
        return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(passport) });
      }
      return route.fulfill({ status: 404, contentType: 'application/json', body: '{}' });
    });
    await ctx.route(/^https?:\/\/(?!127\.0\.0\.1)/, (r) => r.abort());
    const page = await ctx.newPage();
    page.on('pageerror', (e) => errors.push(String(e && e.message)));
    await page.goto(`${base}/agents/scalper`, { waitUntil: 'load' });
    await page.waitForSelector('#gatePassportSection', { timeout: 10000 });
    const m = await page.evaluate(() => {
      const vw = document.documentElement.clientWidth;
      const fit = (el) => {
        const r = el.getBoundingClientRect();
        return { left: r.left, right: r.right, fits: el.scrollWidth <= el.clientWidth + 1 };
      };
      const sec = document.getElementById('gatePassportSection');
      return {
        vw,
        scrollW: document.documentElement.scrollWidth,
        section: fit(sec),
        text: sec.innerText,
        rows: [...sec.querySelectorAll('tr[data-gate]')].map((tr) => tr.getAttribute('data-gate')),
        calls: [...sec.querySelectorAll('.gp-calls li')].map(fit),
        scrollBox: sec.querySelector('.gp-scroll') ? fit(sec.querySelector('.gp-scroll')) : null,
        verify: [...sec.querySelectorAll('.gp-calls a')].map((a) => a.getAttribute('href')),
      };
    });
    return { ...m, errors };
  } finally {
    await browser.close();
    server.close();
  }
}

const onScreen = (b, vw) => b.left >= -1 && b.right <= vw + 1;

for (const vp of [{ width: 360, height: 800 }, { width: 390, height: 844 }]) {
  test(`on a ${vp.width}px phone the agent page draws the Gate Passport and fits the screen`,
    SKIP ? { skip: SKIP } : {}, async (t) => {
      const m = await render(vp, { slug: 'scalper', gate_sheet: publishedSheet(), seals: CALLS });
      t.diagnostic(`viewport ${m.vw} · scroll ${m.scrollW} · section ${Math.round(m.section.right)} · ${m.rows.length} gate rows`);
      assert.deepEqual(m.errors, [], 'the page threw while drawing the passport');
      assert.ok(m.scrollW <= m.vw + 1, `the page scrolls sideways: ${m.scrollW}px in a ${m.vw}px screen`);
      assert.ok(onScreen(m.section, m.vw), 'the passport runs off the screen');
      assert.ok(m.calls.length === 2, `${m.calls.length} call rows drawn`);
      for (const c of m.calls) assert.ok(onScreen(c, m.vw) && c.fits, `a call row spills: ${JSON.stringify(c)}`);
      // The table may scroll inside its own box; the box itself must fit.
      assert.ok(m.scrollBox && onScreen(m.scrollBox, m.vw), 'the gate table’s scroll box runs off the screen');

      assert.deepEqual(m.rows, GATES.map((g) => g.id));
      assert.match(m.text, /Rejected: 1 of 8 blocking gates failed\./);
      assert.match(m.text, /Not reported/);
      assert.match(m.text, /Day still open/);
      assert.match(m.text, /anchored on base, dogeos/);
      assert.deepEqual(m.verify, ['/call/arena%3A000000000000000001', '/call/arena%3A000000000000000002']);
    });
}

test('an agent with no sheet says so beside its calls; a failed fetch says only that',
  SKIP ? { skip: SKIP } : {}, async () => {
    const none = await render({ width: 390, height: 844 }, { slug: 'scalper', gate_sheet: { state: 'absent' }, seals: CALLS });
    assert.deepEqual(none.errors, []);
    assert.match(none.text, /No gate sheet published yet\./);
    assert.equal(none.rows.length, 0, 'an absent sheet drew gate rows');
    assert.equal(none.calls.length, 2, 'the calls went missing with the sheet');

    const failed = await render({ width: 390, height: 844 }, 'fail');
    assert.deepEqual(failed.errors, []);
    assert.match(failed.text, /The Gate Passport could not be read right now\./);
    assert.doesNotMatch(failed.text, /No gate sheet published yet|No sealed calls/,
      'a failed fetch read as an answer of "none"');
  });

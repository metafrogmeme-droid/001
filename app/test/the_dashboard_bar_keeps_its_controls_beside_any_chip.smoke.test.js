'use strict';
/**
 * The dashboard's top bar keeps the language control and Account on screen
 * whatever its status chips say, and the engine chip keeps its scan time.
 *
 * On 24 Oct the engine chip gained "· updated HH:MM UTC" and grew from 112px
 * to 253px. Every item in the bar was `flex: 0 0 auto`, so from 360px up to
 * about 780px the row ran off the screen and took the language control and
 * Account with it (845px beside a signed-in reader's mode chip).
 * a_language_can_be_chosen_on_every_page.smoke.test.js caught the signed-out
 * LIVE case at 360 and 390px; CI has no Chromium, so it skipped. The chips
 * now yield instead (styles.css, "the status chips yield"): they shrink and
 * their words wrap, and below the rail breakpoint the bar grows rather than
 * letting a chip spill over the page.
 *
 * That test's fixture produces one state. This one drives the page through
 * the widest the engine chip can say (OFFLINE with its time), the one with no
 * time (STATUS UNKNOWN, a failed read), and LIVE, each signed out and signed
 * in, the mode chip's two widths included (PAPER, and LIVE with its balance
 * unavailable), at phone, tablet and desktop widths. Each case first checks
 * the page really says the state it names.
 */
const test = require('node:test');
const assert = require('node:assert');
const path = require('node:path');
const http = require('node:http');
const express = require('express');
const { findChromium } = require('./helpers/find_chromium');

const PUBLIC = path.join(__dirname, '..', 'public');
const FIXTURES = require('./fixtures/dashboard_smoke_fixtures.js');
function fixtureFor(pathname) {
  for (const [prefix, body] of FIXTURES) if (pathname === prefix || pathname.startsWith(prefix + '/') || pathname.startsWith(prefix + '?')) return body;
  return { ok: true, data: {}, rows: [], items: [] };
}
const SCAN = new Map(FIXTURES).get('/api/bot/sync/scan');
const PORTFOLIO = new Map(FIXTURES).get('/api/portfolio');

let pw = null; try { pw = require('playwright-core'); } catch (e) { pw = null; }
const CHROMIUM = findChromium();
const SKIP = !pw ? 'playwright-core is not installed' : !CHROMIUM ? 'no Chromium binary found' : null;

// 430 sits in the band just above the site's 420px rules where, with the
// wordmark still showing, a signed-in reader's bar overflowed (421 to 465px):
// without it a phone held sideways was never measured.
const WIDTHS = [360, 390, 430, 480, 640, 720, 800, 1280];
// What the scan route answers, and the verdict the chip must then print.
const ENGINE = {
  live: { reply: { status: 200, body: SCAN }, says: /^● ENGINE LIVE · updated \d\d:\d\d UTC$/ },
  offline: { reply: { status: 200, body: { scan: { ...SCAN.scan, received_at: new Date(Date.now() - 3 * 3600e3).toISOString() } } },
    says: /^● ENGINE OFFLINE · updated \d\d:\d\d UTC$/ },
  unknown: { reply: { status: 500, body: { error: 'database unavailable' } }, says: /^● ENGINE STATUS UNKNOWN$/ },
};
const READER = {
  'signed out': { cookie: false, mode: null },
  'signed in, paper': { cookie: true, portfolio: PORTFOLIO, mode: /^PAPER$/ },
  'signed in, balance unavailable': { cookie: true, portfolio: { ...PORTFOLIO, mode: 'LIVE', live_unavailable: true }, mode: /^LIVE — BALANCE UNAVAILABLE$/ },
};

async function serve() {
  const app = express(); app.use(express.static(PUBLIC));
  const server = http.createServer(app); await new Promise((r) => server.listen(0, '127.0.0.1', r));
  return { server, base: `http://127.0.0.1:${server.address().port}` };
}

// Runs in the page.
function measure() {
  const bar = document.querySelector('header.topbar');
  const sel = document.querySelector('.rc-lang-select');
  const acc = document.getElementById('accountLink');
  const chip = document.getElementById('connChip');
  const mode = document.getElementById('modeChip');
  const W = innerWidth;
  const hb = bar.getBoundingClientRect();
  const onScreen = (b) => b.width > 0 && b.left >= -0.5 && b.right <= W + 0.5;
  const tappable = (el) => { const b = el.getBoundingClientRect(); return document.elementFromPoint((b.left + b.right) / 2, (b.top + b.bottom) / 2) === el; };
  const inBar = (el) => { const b = el.getBoundingClientRect(); return b.top >= hb.top - 0.5 && b.bottom <= hb.bottom + 0.5; };
  const dot = document.getElementById('pulseDot');
  const face = sel.parentElement && sel.parentElement.querySelector('.rc-lang-face');
  const langShown = getComputedStyle(sel).opacity !== '0' ? sel : face;
  return {
    chip: chip.textContent,
    mode: mode.classList.contains('hidden') ? null : mode.textContent,
    problems: [
      bar.scrollWidth > bar.clientWidth + 0.5 && `the bar scrolls sideways (${bar.scrollWidth} in ${bar.clientWidth})`,
      !(onScreen(langShown.getBoundingClientRect()) && tappable(sel)) && 'the language control is off screen or covered',
      !(onScreen(acc.getBoundingClientRect()) && tappable(acc)) && 'Account is off screen or covered',
      !inBar(chip) && `the engine chip spills out of the bar (${Math.round(chip.getBoundingClientRect().height)}px in ${Math.round(hb.height)}px)`,
      !mode.classList.contains('hidden') && !inBar(mode) && 'the mode chip spills out of the bar',
      // The words wrap inside the chip; none is pushed past its edge or cut.
      (chip.scrollWidth > chip.clientWidth + 1 || chip.scrollHeight > chip.clientHeight + 1)
        && `the chip's words spill out of it (${chip.scrollWidth}x${chip.scrollHeight} in ${chip.clientWidth}x${chip.clientHeight})`,
      dot.checkVisibility() && dot.getBoundingClientRect().width < 7.5 && 'the stream dot was squeezed away',
    ].filter(Boolean),
  };
}

test('the dashboard bar keeps its controls on screen beside anything its chips say', SKIP ? { skip: SKIP } : {}, async () => {
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  const problems = [];
  let cases = 0;
  try {
    for (const [engine, e] of Object.entries(ENGINE)) {
      for (const [reader, r] of Object.entries(READER)) {
        const ctx = await browser.newContext({ viewport: { width: WIDTHS[0], height: 800 } });
        if (r.cookie) await ctx.addCookies([{ name: 'rc_auth', value: '1', url: base }]);
        await ctx.route('**/api/**', (route) => {
          const p = new URL(route.request().url()).pathname;
          if (p === '/api/bot/sync/scan') return route.fulfill({ status: e.reply.status, contentType: 'application/json', body: JSON.stringify(e.reply.body) });
          if (p === '/api/portfolio' && r.portfolio) return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(r.portfolio) });
          return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(fixtureFor(p)) });
        });
        await ctx.route(/^https?:\/\/(?!127\.0\.0\.1)/, (route) => route.abort());
        const page = await ctx.newPage();
        await page.goto(`${base}/dashboard.html`, { waitUntil: 'load', timeout: 20000 });
        // The state this case names, read off the page before anything is measured.
        await page.waitForFunction(([src, flags]) => new RegExp(src, flags).test(document.getElementById('connChip').textContent),
          [e.says.source, e.says.flags], { timeout: 10000 }).catch(() => null);
        if (r.mode) {
          await page.waitForFunction(([src, flags]) => { const m = document.getElementById('modeChip'); return !m.classList.contains('hidden') && new RegExp(src, flags).test(m.textContent); },
            [r.mode.source, r.mode.flags], { timeout: 10000 }).catch(() => null);
        }
        for (const width of WIDTHS) {
          await page.setViewportSize({ width, height: 800 });
          await page.waitForTimeout(60);
          const m = await page.evaluate(measure);
          const at = `${width}px, engine ${engine}, ${reader}`;
          cases += 1;
          if (!e.says.test(m.chip)) { problems.push(`${at}: the chip says "${m.chip}", not the state this case names`); continue; }
          if (r.mode ? !(m.mode && r.mode.test(m.mode)) : m.mode !== null) { problems.push(`${at}: the mode chip says ${JSON.stringify(m.mode)}, not the state this case names`); continue; }
          for (const p of m.problems) problems.push(`${at}: ${p}`);
        }
        await ctx.close();
      }
    }
  } finally { await browser.close(); server.close(); }
  assert.strictEqual(cases, WIDTHS.length * Object.keys(ENGINE).length * Object.keys(READER).length);
  assert.deepStrictEqual(problems, [], problems.join('\n'));
});

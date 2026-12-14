'use strict';
/**
 * The dashboard's app bar keeps the language control and Account on screen,
 * whatever the engine and mode chips say, at every width from a phone up.
 *
 * Found on 14 Dec 2026, when the browser smoke tests first ran on a box with
 * the chrome-linux64 Chromium layout: on a 360px and a 390px phone the
 * engine chip ("● ENGINE LIVE · updated 14:22 UTC") pushed Account and the
 * language control off the screen. The "updated" time was added on 24 Oct
 * and nothing that ran in CI had a browser. Measured then, every engine
 * verdict with a mode chip beside it pushed Account off somewhere below
 * about 930px: the row had no item that could give way.
 *
 * Now the two chips give way (styles.css, "The dashboard's app bar"). This
 * drives the real states through the real code: the scan read decides the
 * engine verdict (engine-status-model.js), the portfolio read decides the
 * mode chip. For each pair it resizes through the breakpoints and asserts:
 *  - the chips say what the fixture was built to make them say;
 *  - nothing a visitor taps in the bar is past either edge;
 *  - neither chip's text runs out of its box, and no chip is taller than the
 *    bar;
 *  - a tap at the language control's centre reaches it;
 *  - the "updated" time shows from 960px and not below.
 *
 * Needs Chromium. Where there is none it SKIPS and says so: a skip is not a
 * pass.
 */
const test = require('node:test');
const assert = require('node:assert');
const path = require('node:path');
const http = require('node:http');
const express = require('express');

const PUBLIC = path.join(__dirname, '..', 'public');
const SHARED = require('./fixtures/dashboard_smoke_fixtures.js');
const { findChromium } = require('./helpers/find_chromium');
let pw = null; try { pw = require('playwright-core'); } catch (e) { pw = null; }
const CHROMIUM = findChromium();
const SKIP = !pw ? 'playwright-core is not installed' : !CHROMIUM ? 'no Chromium binary found (set PLAYWRIGHT_BROWSERS_PATH or RC_SMOKE_CHROMIUM)' : null;

const shared = new Map(SHARED);
const SCAN = shared.get('/api/bot/sync/scan').scan;
const PORTFOLIO = shared.get('/api/portfolio');
const ago = (ms) => new Date(Date.now() - ms).toISOString();

// Each engine verdict, from the read that makes it. `when` says whether the
// chip carries an "updated" time in that state.
const ENGINE = [
  { says: '● ENGINE LIVE', when: true, scan: () => ({ status: 200, body: { scan: { ...SCAN, received_at: ago(60e3) } } }) },
  { says: '● ENGINE STALE', when: true, scan: () => ({ status: 200, body: { scan: { ...SCAN, received_at: ago(20 * 60e3) } } }) },
  { says: '● ENGINE OFFLINE', when: true, scan: () => ({ status: 200, body: { scan: { ...SCAN, received_at: ago(2 * 3600e3) } } }) },
  { says: '● NO ENGINE DATA', when: false, scan: () => ({ status: 200, body: { scan: null } }) },
  { says: '● ENGINE STATUS UNKNOWN', when: false, scan: () => ({ status: 503, body: { error: 'not_ready' } }) },
];
// Each mode chip, from the portfolio that makes it.
const MODE = [
  { says: 'PAPER', pf: PORTFOLIO },
  { says: 'LIVE', pf: { ...PORTFOLIO, mode: 'LIVE' } },
  { says: 'LIVE — BALANCE UNAVAILABLE', pf: { ...PORTFOLIO, mode: 'LIVE', live_unavailable: true } },
  { says: 'MODE ?', pf: { ...PORTFOLIO, stale: true, source: 'cache' } },
];
// Either side of every breakpoint the bar has: the globe (420), the tighter
// app bar (479), the phone face (639), the wordmark (859) and the time (959).
const WIDTHS = [360, 390, 420, 421, 479, 480, 639, 640, 859, 860, 959, 960, 1280];

function fixtureFor(pathname) {
  for (const [prefix, body] of SHARED) if (pathname === prefix || pathname.startsWith(prefix + '/') || pathname.startsWith(prefix + '?')) return body;
  return { ok: true, data: {}, rows: [], items: [] };
}

async function serve() {
  const app = express();
  app.get('/dashboard', (req, res) => res.sendFile(path.join(PUBLIC, 'dashboard.html')));
  app.use(express.static(PUBLIC));
  const server = http.createServer(app);
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  return { server, base: `http://127.0.0.1:${server.address().port}` };
}

// Runs in the page. What a visitor can reach, measured.
function measure() {
  const W = innerWidth;
  const bar = document.querySelector('header.topbar--app');
  const b = bar.getBoundingClientRect();
  const off = Array.from(bar.querySelectorAll('a, button, summary, select, .chip, .rc-lang-face'))
    .filter((e) => e.checkVisibility())
    .filter((e) => { const r = e.getBoundingClientRect(); return r.width > 0 && (r.right > W + 0.5 || r.left < -0.5); })
    .map((e) => e.id || (e.textContent || e.tagName).trim().slice(0, 20));
  const chips = ['connChip', 'modeChip'].map((id) => {
    const el = document.getElementById(id);
    const r = el.getBoundingClientRect();
    // Both widths are rounded to whole pixels, so a chip that fits can read
    // one over (a 46.27px box: client 46, scroll 47). A word that does not
    // fit is many pixels over.
    return { id, overflows: el.scrollWidth > el.clientWidth + 1, outOfBar: r.top < b.top - 0.5 || r.bottom > b.bottom + 0.5 };
  });
  const sel = bar.querySelector('.rc-lang-select');
  const s = sel.getBoundingClientRect();
  const when = document.querySelector('#connChip .chip-when');
  return {
    off,
    chips,
    langTap: document.elementFromPoint(s.left + s.width / 2, s.top + s.height / 2) === sel,
    whenShown: !!(when && when.checkVisibility()),
  };
}

test('the app bar keeps every control on screen, whatever its chips say', SKIP ? { skip: SKIP } : {}, async (t) => {
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  const problems = [];
  try {
    for (const engine of ENGINE) {
      for (const mode of MODE) {
        const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
        await ctx.addCookies([{ name: 'rc_auth', value: '1', url: base }]);
        await ctx.route('**/api/**', (route) => {
          const p = new URL(route.request().url()).pathname;
          if (p === '/api/bot/sync/scan') {
            const a = engine.scan();
            return route.fulfill({ status: a.status, contentType: 'application/json', body: JSON.stringify(a.body) });
          }
          const body = p === '/api/portfolio' ? mode.pf : fixtureFor(p);
          return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
        });
        await ctx.route('**/api/stream*', (route) => route.fulfill({ status: 200, contentType: 'text/event-stream', body: ': ok\n\n' }));
        await ctx.route(/^https?:\/\/(?!127\.0\.0\.1)/, (route) => route.abort());
        const page = await ctx.newPage();
        await page.goto(`${base}/dashboard#home`, { waitUntil: 'load' });
        // The fixture can produce the state it names: both chips say it.
        await page.waitForFunction(([c, m]) => {
          const conn = document.getElementById('connChip');
          const mc = document.getElementById('modeChip');
          return conn && conn.textContent.startsWith(c) && mc && !mc.classList.contains('hidden') && mc.textContent === m;
        }, [engine.says, mode.says], { timeout: 10000 });
        const label = `${engine.says} / ${mode.says}`;
        if (engine.when) {
          assert.match(await page.textContent('#connChip'), / · updated \d\d:\d\d UTC$/, `${label}: the chip carries its time`);
        }
        for (const width of WIDTHS) {
          await page.setViewportSize({ width, height: 800 });
          const m = await page.evaluate(measure);
          const at = `${width}px ${label}`;
          if (m.off.length) problems.push(`${at}: pushed off the screen: ${m.off.join(', ')}`);
          for (const c of m.chips) {
            if (c.overflows) problems.push(`${at}: #${c.id}'s text runs out of its box`);
            if (c.outOfBar) problems.push(`${at}: #${c.id} is taller than the bar`);
          }
          if (!m.langTap) problems.push(`${at}: a tap on the language control lands on something else`);
          if (engine.when && m.whenShown !== (width >= 960)) {
            problems.push(`${at}: the "updated" time is ${m.whenShown ? 'shown' : 'hidden'}`);
          }
        }
        await ctx.close();
      }
    }
  } finally {
    await browser.close();
    server.close();
  }
  t.diagnostic(`${ENGINE.length} engine verdicts x ${MODE.length} mode chips x ${WIDTHS.length} widths`);
  assert.deepStrictEqual(problems, [], problems.join('\n'));
});

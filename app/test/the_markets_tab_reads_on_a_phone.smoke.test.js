'use strict';
/**
 * The Markets tab, rendered in Chromium at a desktop and a phone width over
 * shaped answers, then over failed and empty ones.
 *
 * the_markets_tab_prints_what_it_read.test.js drives every loader in a vm and
 * reads the stylesheet's rules. Neither can see what a browser does with them,
 * and both defects this file exists for were only visible in one:
 *
 *   COLOUR    every 24h move, basis and funding rate on the tab printed grey.
 *             The cells carried `up`/`down`/`pos`/`neg`, but `.tbl td` and
 *             `.stat .v` set a colour more specific than `.pos`/`.neg`, and
 *             `.up`/`.down` had no rule at all. Read as COMPUTED colour here.
 *   WRAPPING  at 360 px "+1.7 bps", "2058h / 2765h", "8 pools" and "96 thin"
 *             broke over two lines, and the panel badges "READ-ONLY" and
 *             "MANUAL-FIRST" broke at the hyphen. Read as line boxes here.
 *
 * And the failure arms, which the vm test drives one loader at a time: a
 * failed ticker read and a failed scan read paint the error state with its
 * Retry, and an empty order book paints the empty state, not two bare
 * headings.
 *
 * Needs a Chromium binary. Where there is none (CI's web-app runner) it SKIPS
 * and says so -- a skip is not a pass, and preflight on a box with the
 * browser runs it for real.
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const express = require('express');
const { buildRadar } = require('../lib/rwa');

const PUBLIC = path.join(__dirname, '..', 'public');

function findChromium() {
  const cands = [process.env.RC_SMOKE_CHROMIUM, process.env.PLAYWRIGHT_CHROMIUM].filter(Boolean);
  const root = process.env.PLAYWRIGHT_BROWSERS_PATH || '/opt/pw-browsers';
  try {
    for (const d of fs.readdirSync(root)) {
      if (!/^chromium-\d+$/.test(d)) continue;
      // Playwright names the directory chrome-linux on some releases and
      // chrome-linux64 on others.
      cands.push(path.join(root, d, 'chrome-linux', 'chrome'), path.join(root, d, 'chrome-linux64', 'chrome'));
    }
  } catch (e) { /* no browsers dir */ }
  return cands.find((p) => { try { return fs.statSync(p).isFile(); } catch (e) { return false; } }) || null;
}

let pw = null;
try { pw = require('playwright-core'); } catch (e) { pw = null; }
const CHROMIUM = findChromium();
const SKIP = !pw ? 'playwright-core is not installed' : !CHROMIUM ? 'no Chromium binary found (set PLAYWRIGHT_BROWSERS_PATH or RC_SMOKE_CHROMIUM)' : null;

const SHARED = require('./fixtures/dashboard_smoke_fixtures.js');

// Shaped like the routes' own answers on 11 Dec 2026, trimmed, with a move
// in each direction wherever a column is coloured.
const MARKETS = [
  ['/api/market/tickers', { code: '00000', data: [
    { symbol: 'BTCUSDT', lastPr: '46820.9', change24h: '-0.0282', quoteVolume: '2400000000' },
    { symbol: 'ETHUSDT', lastPr: '1461.2', change24h: '0.0125', quoteVolume: '1100000000' },
  ] }],
  ['/api/market/depth', { code: '00000', data: {
    asks: [['46822.4', '1.6676'], ['46823.2', '0.0002']],
    bids: [['46822.3', '2.7514'], ['46821.6', '0.0004']],
  } }],
  ['/api/market/funding', { code: '00000', data: [{ symbol: 'BTCUSDT', fundingRate: '-0.000018', fundingRateInterval: '8' }] }],
  ['/api/market/dex', { read_only: true, dex: 'Hyperliquid', cex: 'Bitget', avg_abs_delta_bps: 1.2,
    execution_note: 'Read-only.', rows: [
      { base: 'BTC', dex_mid: 46826.5, cex_price: 46818.4, delta_bps: 1.73 },
      { base: 'ETH', dex_mid: 1461.1, cex_price: 1461.2, delta_bps: -0.68 }] }],
  ['/api/market/venue-router', { read_only: true, manual_first: 'Recommendations only.', mechanics: 'Positive funding is paid by longs.',
    report_age_minutes: 58, stale: false, rows: [
      { base: 'BTC', long_venue: 'bybit', long_apr: -9.62, short_venue: 'hyperliquid', short_apr: 0.1, spread_apr: 9.7, dex_basis_bps: 1.73 },
      { base: 'BNB', long_venue: 'bybit', long_apr: -9.97, short_venue: 'bitget', short_apr: 3.39, spread_apr: 13.36, dex_basis_bps: null }] }],
  ['/api/market/onchain-flow', { read_only: true, note: 'Taker flow, not netflow.', unavailable: [], bases: [
    { base: 'BTC', pairs: 8, flow_bias: 0.125, buy_share_pct: 56.2, txns_24h: 255065, sample: 'ok', volume_24h_usd: 22503076 },
    { base: 'DOGE', pairs: 8, flow_bias: -0.05, buy_share_pct: 47.5, txns_24h: 96, sample: 'thin', volume_24h_usd: 612 }] }],
  ['/api/market/rwa', buildRadar({
    BTCUSDT: { price: 46820.9, change: -2.82, volume: 2.4e9 },
    ONDOUSDT: { price: 0.2177, change: -4.22, volume: null },
    CFGUSDT: { price: 0.04585, change: 1.06, volume: 187582 },
  })],
  ['/api/market/meme', { feed_read: true, disclaimer: 'Most memecoins go to zero.',
    summary: { tokens: 1, volume_24h_usd: null, volume_scored: 0, volume_total: 1, extreme_risk: 1, risk_unread: 0 },
    tokens: [{ symbol: 'PEPE', chain_label: 'Solana', price_usd: 1.368e-6, change_24h_pct: -84.2,
      volume_24h_usd: null, liquidity_usd: 6193, risk: { tier: 'extreme', flags: [], unread: [] } }] }],
  ['/api/reports', { reports: { generated_at: new Date().toISOString(), received_at: new Date().toISOString(),
    arb: { notional_usd: 1000, snapshots: 24704, carries: [
      { base: 'AVAX', held_hours: 2058.18, observed_hours: 2764.5, entries: 191, last_spread_apr: 5.2112, earned_pct: 3.5233 },
      { base: 'LINK', held_hours: 0, observed_hours: 2764.5, entries: 0, last_spread_apr: -1.2, earned_pct: -0.4 }] } } }],
];

function bodyFor(pathname, extra) {
  for (const [prefix, body] of [...extra, ...MARKETS, ...SHARED]) {
    if (pathname === prefix || pathname.startsWith(prefix + '/') || pathname.startsWith(prefix + '?')) return body;
  }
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

/**
 * Open the Markets tab at `width`. `extra` is a list of [prefix, body] that
 * wins over the shaped answers; `fail` is a list of prefixes answered 500.
 */
async function openMarkets(browser, base, width, { extra = [], fail = [] } = {}) {
  const ctx = await browser.newContext({ viewport: { width, height: 900 }, deviceScaleFactor: 1 });
  await ctx.addCookies([{ name: 'rc_auth', value: '1', url: base }]);
  await ctx.route('**/api/**', (route) => {
    const p = new URL(route.request().url()).pathname;
    if (fail.some((f) => p === f || p.startsWith(f + '/'))) {
      return route.fulfill({ status: 500, contentType: 'application/json', body: '{"error":"internal"}' });
    }
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(bodyFor(p, extra)) });
  });
  await ctx.route('**/api/stream*', (route) => route.fulfill({ status: 200, contentType: 'text/event-stream', body: ': ok\n\n' }));
  await ctx.route(/^https?:\/\/(?!127\.0\.0\.1)/, (route) => route.abort());
  const page = await ctx.newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push(`pageerror: ${e.message}`));
  await page.goto(`${base}/dashboard#markets`, { waitUntil: 'load' });
  return { ctx, page, errors };
}

const POPULATED = ['#c-rwa table', '#c-dex table', '#c-flow table', '#c-router table', '#c-arb table',
  '#c-universe table', '#c-depth b.muted', '#c-funding .stat .v'];

test('a move on the Markets tab is drawn in the colour of its direction', SKIP ? { skip: SKIP } : {}, async () => {
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  try {
    const { page, errors } = await openMarkets(browser, base, 1280);
    for (const sel of POPULATED) await page.waitForSelector(sel, { timeout: 10000 });
    const seen = await page.evaluate(() => {
      const probe = (v) => {
        const s = document.createElement('span');
        s.style.color = `var(${v})`;
        document.body.appendChild(s);
        const c = getComputedStyle(s).color;
        s.remove();
        return c;
      };
      const colour = (sel) => [...document.querySelectorAll(sel)].map((e) => getComputedStyle(e).color);
      return {
        up: probe('--up'), down: probe('--down'), muted: probe('--text-2'),
        cells: {
          'rwa up': colour('#c-rwa td.up'), 'rwa down': colour('#c-rwa td.down'),
          'dex up': colour('#c-dex td.up'), 'dex down': colour('#c-dex td.down'),
          'flow up': colour('#c-flow td.up'), 'flow down': colour('#c-flow td.down'),
          'universe up': colour('#c-universe td.pos'), 'universe down': colour('#c-universe td.neg'),
          'funding down': colour('#c-funding .stat .v.neg'),
        },
        // The other arm: a cell with no move class keeps the muted colour.
        plain: colour('#c-rwa td.num:not(.up):not(.down)'),
      };
    });
    assert.notStrictEqual(seen.up, seen.muted, 'the probe could not tell --up from --text-2');
    for (const [what, cols] of Object.entries(seen.cells)) {
      assert.ok(cols.length > 0, `${what}: no such cell rendered; the fixture no longer reaches it`);
      const want = what.endsWith('up') ? seen.up : seen.down;
      assert.deepStrictEqual([...new Set(cols)], [want], `${what} is drawn ${cols[0]}, not ${want}`);
    }
    assert.ok(seen.plain.length > 0, 'no uncoloured number cell rendered');
    assert.deepStrictEqual([...new Set(seen.plain)], [seen.muted], 'a cell with no direction took a direction colour');
    assert.deepStrictEqual(errors, []);
  } finally {
    await browser.close();
    server.close();
  }
});

test('on a 360 px phone a figure and its unit stay on one line, and so does a badge', SKIP ? { skip: SKIP } : {}, async () => {
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  try {
    const { page, errors } = await openMarkets(browser, base, 360);
    for (const sel of POPULATED) await page.waitForSelector(sel, { timeout: 10000 });
    const broken = await page.evaluate(() => {
      // The line boxes an element's TEXT occupies, by distinct top edge. A
      // spark bar inside a cell is a box, not text, so it is not counted.
      const lines = (el) => {
        const tops = new Set();
        const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
        for (let n = walker.nextNode(); n; n = walker.nextNode()) {
          if (!n.textContent.trim()) continue;
          const r = document.createRange();
          r.selectNodeContents(n);
          for (const b of r.getClientRects()) if (b.width > 0) tops.add(Math.round(b.top));
        }
        return tops.size;
      };
      const out = [];
      const checked = [];
      // The asset cell may put "8 pools" under the name; what may not break
      // is "8 / pools" itself, so the span is checked, not the cell.
      const sels = ['#viewContainer .panel-title .badge', '#c-dex td.num', '#c-router td.num', '#c-arb td.num',
        '#c-flow td.num', '#c-flow td > span.muted'];
      for (const sel of sels) {
        for (const el of document.querySelectorAll(sel)) {
          checked.push(sel);
          if (lines(el) > 1) out.push(`${sel}: "${el.textContent.trim()}" spans ${lines(el)} lines`);
        }
      }
      return { out, checked: [...new Set(checked)] };
    });
    assert.strictEqual(broken.checked.length, 6, `every selector reached a rendered element: ${broken.checked.join(', ')}`);
    assert.deepStrictEqual(broken.out, []);
    assert.deepStrictEqual(errors, []);
  } finally {
    await browser.close();
    server.close();
  }
});

test('a failed read is the error state with its Retry, and an empty book is the empty state', SKIP ? { skip: SKIP } : {}, async () => {
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  try {
    const { page } = await openMarkets(browser, base, 390, {
      fail: ['/api/market/tickers', '/api/bot/sync/scan'],
      extra: [['/api/market/depth', { code: '00000', data: { asks: [], bids: [] } }]],
    });
    const retry = '.state-block button[data-i18n="dd.retry"]';
    await page.waitForSelector(`#c-universe ${retry}`, { timeout: 15000 });
    await page.waitForSelector(`#c-mkpat ${retry}`, { timeout: 15000 });
    await page.waitForSelector('#c-depth .state-block', { timeout: 15000 });
    const text = (sel) => page.$eval(sel, (e) => e.textContent.replace(/\s+/g, ' ').trim());
    assert.doesNotMatch(await text('#c-universe'), /proxy may be unreachable/i);
    assert.doesNotMatch(await text('#c-mkpat'), /No deep scan in the last/i,
      'a scan read that failed said no deep scan had run');
    const depth = await text('#c-depth');
    assert.match(depth, /empty order book/i);
    assert.doesNotMatch(depth, /BIDS/);
    // The other arm, on the same page: the panels whose reads worked still render.
    assert.ok(await page.$('#c-rwa table'), 'the RWA radar did not render beside the failed panels');
  } finally {
    await browser.close();
    server.close();
  }
});

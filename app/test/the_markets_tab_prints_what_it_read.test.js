'use strict';
/**
 * The Markets tab prints what it read: every digit the venue stated, a dash
 * where it stated nothing, and its empty state only over a read that worked.
 *
 * Found on 11 December 2026 by rendering the tab over the live public
 * /api/market/* answers at 1280, 390 and 360 px, then again over empty and
 * failed answers:
 *
 *   ORDER BOOK   sizes went through fmtK, a VOLUME formatter that rounds
 *                anything under 1,000 to a whole number: 0.0002 BTC printed
 *                "0" and 2.7514 printed "3". An empty book drew two bare
 *                BIDS / ASKS headings; a body with no book drew the empty
 *                state.
 *   PRICES       fmtPrice kept six decimals, so a sub-cent memecoin lost its
 *                digits: 1.368e-6 printed "$0.000001", and anything under
 *                $0.000005 would print "$0.00".
 *   FLOW BIAS    printed raw: "+0", "+0.125", "-0.05" in one column.
 *   VENUE ROUTER APRs printed raw: "+0.1%" beside "-9.62%".
 *   RWA RADAR    an unreported volume printed "$--"; the sector's volume and
 *                24h change over a partial sample printed as the whole (the
 *                Telegram card says "(18 of 19 reported one)", the web panel
 *                said nothing); and with every ticker read and none of its
 *                tokens listed, it said it "lights up when live tickers are
 *                reachable".
 *   MEME RADAR   an unreported total volume printed "$--".
 *   UNIVERSE     a failed ticker read painted the EMPTY state ("the exchange
 *                proxy may be unreachable") with no Retry; a filter that
 *                matched nothing drew a table of headings.
 *   PATTERN READ a failed scan read said "No deep scan in the last 6 hours"
 *                on the Markets tab, the Deep Scan view and the Signals view.
 *   AIRDROPS     a catalog that loaded and lists nothing said it "is loading".
 *
 * Every panel is driven for real: its inline loader is cut out of
 * dashboard.js by the shared loader walker and run in a vm with the real
 * formatters from app.js and the real helpers from dashboard.js, over a
 * stubbed read. Each defect has both arms here: the value that was wrong is
 * right, and the value that was right stays right.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { codeOnly } = require('./helpers/code_only');
const { loaderBodies } = require('./helpers/loaders');
const { fnText, inlineLoader } = require('./helpers/fn_slice');

const PUB = path.join(__dirname, '..', 'public');
const DASH = codeOnly(fs.readFileSync(path.join(PUB, 'js', 'dashboard.js'), 'utf8'));
const APPJS = codeOnly(fs.readFileSync(path.join(PUB, 'js', 'app.js'), 'utf8'));

// Sliced on first use, so a helper that is missing fails the tests that run
// a panel, each naming it, rather than the whole file before any test starts.
let HELPERS_SRC = null;
const helpers = () => (HELPERS_SRC ??= [
  ...['esc', 'fmt', 'fmtPrice', 'fmtK', 'signed', 'pnlClass', 'mustRead'].map((n) => fnText(APPJS, n)),
  ...['moveClass', 'sparkBar', 'riskTitle', 'fmtQty', 'usdVol', 'sampleNote'].map((n) => fnText(DASH, n)),
].join('\n'));

const ok = (body) => ({ ok: true, status: 200, data: body });

/** The one inline loader whose target is `C('<id>')`, in the n-th match. */
function loaderOf(id, nth = 0) {
  const calls = loaderBodies(DASH).filter((l) => l.target === `C('${id}')`);
  assert.ok(calls.length > nth, `expected renderPanel(C('${id}')) #${nth + 1}, found ${calls.length}`);
  assert.ok(calls[nth].inline, `the ${id} loader is no longer inline; re-derive this test`);
  return calls[nth];
}

/** The empty-state sentence a renderPanel call hands its panel. */
function emptyText(id, nth = 0) {
  const m = loaderOf(id, nth).body.match(/empty:\s*\{[^}]*?text:\s*(?:T\('[^']*',\s*)?'((?:[^'\\]|\\.)*)'/);
  assert.ok(m, `the ${id} panel names no empty-state sentence`);
  return m[1];
}

/** Run the panel's real loader over `read` (a fetchJSON result). `ctx` declares the names it reads. */
function run(id, read, ctx = '', nth = 0) {
  return vm.runInNewContext(
    `${helpers()}
     const window = {}; const self = window;
     const T = (k, en) => en;
     const fetchJSON = async () => read;
     ${ctx}
     (${inlineLoader(loaderOf(id, nth).body)})()`,
    { read }, { timeout: 5000 });
}

/**
 * The loader THREW — renderPanel's error state and its Retry. A ReferenceError
 * or TypeError is a stub this test forgot or a crash, not a refusal to read,
 * and accepting one would pass this file against a loader that does nothing.
 */
async function failsToRead(promise, why) {
  await assert.rejects(promise, (e) => {
    assert.ok(!['ReferenceError', 'TypeError', 'SyntaxError'].includes(e && e.name),
      `the loader crashed (${e && e.name}: ${e && e.message}) instead of refusing the read`);
    return true;
  }, why);
}

/** Each `<td>` of the table row whose first cell names `base`. */
function cellsOf(html, base) {
  const row = html.split('<tr').find((r) => r.includes(`<b>${base}</b>`));
  assert.ok(row, `no row for ${base} in:\n${html}`);
  return [...row.matchAll(/<td[^>]*>([\s\S]*?)<\/td>/g)].map((m) => m[1].trim());
}

// ── prices ────────────────────────────────────────────────────────────────

test('a sub-cent price keeps four significant digits; a price over a cent is unchanged', () => {
  const fmtPrice = vm.runInNewContext(`${fnText(APPJS, 'fmtPrice')}; fmtPrice`);
  // The live meme radar's rows on 11 Dec 2026.
  assert.equal(fmtPrice(1.368e-6), '$0.000001368');
  assert.equal(fmtPrice(7.259e-6), '$0.000007259');
  assert.equal(fmtPrice(0.0005957), '$0.0005957');
  assert.equal(fmtPrice(3e-9), '$0.000000003', 'a price below $0.000005 used to print $0.00');
  // The other arm: every price from a cent up prints as it always did.
  assert.equal(fmtPrice(0.04585), '$0.04585');
  assert.equal(fmtPrice(0.9858), '$0.9858');
  assert.equal(fmtPrice(57.2415), '$57.2415');
  assert.equal(fmtPrice(46822.3), '$46,822.30');
  assert.equal(fmtPrice(0), '$0.00', 'a stated zero is a stated zero');
  assert.equal(fmtPrice(null), '--');
  assert.equal(fmtPrice(NaN), '--');
});

// ── order book ────────────────────────────────────────────────────────────

const SYM = 'const symSel = { value: "BTCUSDT" };';

test('the order book prints the size each level states, not a rounded whole number', async () => {
  // Bitget's merge-depth for BTCUSDT, 11 Dec 2026, trimmed.
  const html = await run('depth', ok({ code: '00000', data: {
    asks: [[46822.4, 1.6676], [46823.2, 0.0002], [46823.7, 12500]],
    bids: [[46822.3, 2.7514], [46821.6, 0.0004], [46821.5, 0.19]],
  } }), SYM);
  const sizes = [...html.matchAll(/<b class="muted">([^<]*)<\/b>/g)].map((m) => m[1]);
  assert.deepEqual(sizes, ['2.751', '0.0004', '0.19', '1.668', '0.0002', '12.5K']);
  assert.match(html, /\$46,822\.30/, 'the price column is unchanged');
});

test('an empty order book is the empty state, and a body with no book is a failed read', async () => {
  const empty = await run('depth', ok({ code: '00000', data: { asks: [], bids: [] } }), SYM);
  assert.equal(empty, null, 'two bare BIDS / ASKS headings are not an answer');
  assert.doesNotMatch(emptyText('depth'), /unavailable/i,
    'the empty state is reached only by a read that worked, so it may not say the book was unavailable');
  await failsToRead(run('depth', ok({ code: '00000', data: {} }), SYM),
    'a 200 carrying no book is unreadable, not empty');
  await failsToRead(run('depth', { ok: false, status: 502, data: null }, SYM));
});

// ── on-chain flow and the venue router ────────────────────────────────────

test('the flow bias prints at one precision, coloured by the shared move reading', async () => {
  const row = (base, bias) => ({ base, pairs: 8, flow_bias: bias, buy_share_pct: 50, txns_24h: 96,
    sample: 'thin', volume_24h_usd: 612 });
  const html = await run('flow', ok({ note: 'n', unavailable: [],
    bases: [row('BTC', 0.125), row('SOL', 0), row('DOGE', -0.05)] }));
  assert.equal(cellsOf(html, 'BTC')[1], '+0.125');
  assert.equal(cellsOf(html, 'SOL')[1], '+0.000');
  assert.equal(cellsOf(html, 'DOGE')[1], '-0.050');
  assert.match(html, /<td class="num r down">-0\.050</);
  assert.match(cellsOf(html, 'SOL')[3], /^96&nbsp;/, 'the count and its "thin" stay on one line');
  assert.match(cellsOf(html, 'SOL')[0], /8&nbsp;pools/);
});

test('the venue router prints every APR at two decimals', async () => {
  const html = await run('router', ok({ mechanics: 'm', manual_first: 'f', stale: false, report_age_minutes: 58,
    rows: [{ base: 'BTC', long_venue: 'bybit', long_apr: -9.62, short_venue: 'hyperliquid', short_apr: 0.1,
      spread_apr: 9.7, dex_basis_bps: 1.73 },
    { base: 'BNB', long_venue: 'bybit', long_apr: -9.97, short_venue: 'bitget', short_apr: 3.39,
      spread_apr: 13.36, dex_basis_bps: null }] }));
  const btc = cellsOf(html, 'BTC');
  assert.match(btc[1], />-9\.62%</);
  assert.match(btc[2], />\+0\.10%</);
  assert.equal(btc[3], '9.70%');
  assert.equal(btc[4], '+1.7&nbsp;bps');
  assert.equal(cellsOf(html, 'BNB')[4], '—', 'no DEX basis on record is a dash');
});

// ── RWA and meme radars ───────────────────────────────────────────────────

const rwa = (sector, tokens) => ok({ markets_read: 926, universe: 26, sector: { listed: tokens.length, ...sector },
  categories: [{ title: 'Platforms', blurb: 'b', listed: tokens.length, tracked: 9, change_24h_pct: -1, tokens }] });

test('the RWA radar prints a dash for an unreported volume and says when a total is partial', async () => {
  const html = await run('rwa', rwa(
    { change_24h_pct: -0.95, change_scored: 2, vs_btc_pct: 1.87, volume_24h_usd: 187582, volume_scored: 1 },
    [{ base: 'CFG', price: 0.04585, change_24h_pct: -1.06, volume_24h_usd: 187582 },
      { base: 'ONDO', price: 0.2177, change_24h_pct: -4.22, volume_24h_usd: null }]));
  assert.equal(cellsOf(html, 'ONDO')[3], '—', 'an unreported volume printed "$--"');
  assert.equal(cellsOf(html, 'CFG')[3], '$187.6K');
  assert.match(html, /\$187\.6K volume <span class="muted">\(1 of 2 reported one\)<\/span>/,
    'a sector volume over one of two tokens is not the sector\'s volume');
  const change = html.slice(html.indexOf('Sector 24h'), html.indexOf('tokens listed'));
  assert.match(change, /-0\.95%/, 'the slice holds the sector change it is about');
  assert.doesNotMatch(change, /reported one/, 'the 24h change was read on both tokens, so it carries no caveat');
});

test('the RWA radar says nothing beside a volume nobody reported', async () => {
  const html = await run('rwa', rwa({ change_24h_pct: 1.2, change_scored: 1, volume_24h_usd: null, volume_scored: 0 },
    [{ base: 'CFG', price: 0.04585, change_24h_pct: 1.2, volume_24h_usd: null }]));
  assert.match(html, /· — volume\./);
  assert.doesNotMatch(html, /\$--/);
  assert.doesNotMatch(html, /reported one/, 'a sample caveat beside a dash hedges a number that is not there');
});

test('the RWA radar tells "none listed" from "not read"', async () => {
  const none = await run('rwa', ok({ markets_read: 926, universe: 26, sector: { listed: 0 }, categories: [] }));
  assert.equal(none, null);
  assert.match(emptyText('rwa'), /none of the/i);
  assert.doesNotMatch(emptyText('rwa'), /reachable/i,
    'the empty state is a read that worked; it may not suggest the tickers were unreachable');
  await failsToRead(run('rwa', ok({ markets_read: 0, universe: 26, sector: { listed: 0 }, categories: [] })),
    'a feed that answered with no markets at all read nothing');
  await failsToRead(run('rwa', ok({})), 'a body with no sector is unreadable');
});

test('the meme radar prints a dash for a total volume nobody reported', async () => {
  const html = await run('meme', ok({ feed_read: true, disclaimer: 'd',
    summary: { tokens: 1, volume_24h_usd: null, volume_scored: 0, volume_total: 1, extreme_risk: 0, risk_unread: 0 },
    tokens: [{ symbol: 'PEPE', chain_label: 'Solana', price_usd: 7.259e-6, change_24h_pct: -84.2,
      volume_24h_usd: null, liquidity_usd: 6193, risk: { tier: 'extreme', flags: [], unread: [] } }] }));
  assert.match(html, /1 trending on-chain tokens · — 24h volume/);
  assert.doesNotMatch(html, /\$--/);
  assert.equal(cellsOf(html, 'PEPE')[1], '$0.000007259');
});

test('the meme radar still says how many rows its volume total covers', async () => {
  const html = await run('meme', ok({ feed_read: true, disclaimer: 'd',
    summary: { tokens: 2, volume_24h_usd: 2.5e6, volume_scored: 1, volume_total: 2, extreme_risk: 1, risk_unread: 0 },
    tokens: [{ symbol: 'PEPE', chain_label: 'Solana', price_usd: 0.001591, change_24h_pct: 18, volume_24h_usd: 2.5e6,
      liquidity_usd: 86948, risk: { tier: 'extreme', flags: [], unread: [] } }] }));
  assert.match(html, /\$2\.5M 24h volume <span class="muted">\(1 of 2 reported one\)<\/span>/);
});

// ── universe ──────────────────────────────────────────────────────────────

const universeCtx = (tickers, cached, filter = '') => `
  const cache = { tickers: ${JSON.stringify(cached)} };
  const readRefTickers = async () => (${JSON.stringify(tickers)});
  const getTickers = async () => cache.tickers;
  const getScan = async () => null;
  const getUserProfile = async () => ({ watchlist: [] });
  const updateConnChip = () => {};
  const document = { getElementById: (id) => (id === 'uniSearch' ? { value: ${JSON.stringify(filter)} } : null) };`;
const BTC = { symbol: 'BTCUSDT', lastPr: '46820.9', change24h: '-0.0282', quoteVolume: '2400000000' };

test('a failed ticker read with nothing on hand is the error state, not "no market data"', async () => {
  await failsToRead(run('universe', null, universeCtx({ state: 'unreadable', map: null }, {})),
    'the Universe painted its empty state over a failed read, with no Retry');
});

test('a failed refresh keeps the last prices on screen and says they are the previous read', async () => {
  const html = await run('universe', null, universeCtx({ state: 'unreadable', map: null }, { BTCUSDT: BTC }));
  assert.match(html, /<b>BTC<\/b>/);
  assert.match(html, /last ticker read failed/i);
});

test('the universe prints a read ticker as before, with its volume in dollars like every other volume', async () => {
  const html = await run('universe', null, universeCtx({ state: 'read', map: { BTCUSDT: BTC } }, {}));
  const cells = cellsOf(html, 'BTC');
  assert.equal(cells[2], '$46,820.90');
  assert.equal(cells[3], '-2.82%');
  assert.equal(cells[4], '$2.4B');
  assert.doesNotMatch(html, /failed/i);
});

test('an unreadable 24h change is a dash, not "--%"', async () => {
  const html = await run('universe', null, universeCtx({ state: 'read', map: { BTCUSDT: { ...BTC, change24h: '' } } }, {}));
  assert.equal(cellsOf(html, 'BTC')[3], '—');
});

test('a filter that matches nothing says so instead of drawing a table of headings', async () => {
  const html = await run('universe', null, universeCtx({ state: 'read', map: { BTCUSDT: BTC } }, {}, 'zzz'));
  assert.doesNotMatch(html, /<table/);
  assert.match(html, /No pair matches/);
  assert.match(html, /ZZZ/);
});

test('a ticker read that worked and listed nothing is the empty state', async () => {
  assert.equal(await run('universe', null, universeCtx({ state: 'read', map: {} }, {})), null);
});

// ── the pattern read, on the Markets tab and the Deep Scan view ───────────

const scanCtx = (scan, scanOk) => `
  ${fnText(DASH, 'dsBase')}
  ${fnText(DASH, 'deepScanIndex')}
  const cache = { scan: ${JSON.stringify(scan)}, scanOk: ${JSON.stringify(scanOk)} };
  const getScan = async () => cache.scan;
  const isLocked = () => false;
  const dsCardsHtml = (hits) => hits.map((h) => '<div class="ds">' + h.symbol + '</div>').join('');
  const deepScanFreshness = () => ({ text: 'fresh' });`;

// The Signals view's pattern panel reads the same scan and said the same thing.
for (const [id, view] of [['mkpat', 'Markets tab'], ['dscards', 'Deep Scan view'], ['spat', 'Signals view']]) {
  test(`a failed scan read is not "no deep scan" (${view})`, async () => {
    const signals = ok({ signals: [] });   // only the Signals panel reads one
    await failsToRead(run(id, signals, scanCtx(null, false)),
      'with the read failed and nothing cached, the panel said no deep scan had run');
    // The other arms: a read that worked and carried no deep scan is the
    // empty state, and a scan already on hand still renders after a failed refresh.
    assert.equal(await run(id, signals, scanCtx({ deepscan: null }, true)), null);
    const kept = await run(id, signals, scanCtx({ deepscan: { hits: [{ symbol: 'SEI' }], tf: '4h' } }, false));
    assert.match(kept, /SEI/);
  });
}

// ── airdrops ──────────────────────────────────────────────────────────────

test('an airdrop catalog that loaded and lists nothing does not say it is loading', async () => {
  assert.equal(await run('airdrops', ok({ campaigns: [] }), 'const LOGGED_IN = false;'), null);
  assert.doesNotMatch(emptyText('airdrops'), /loading/i);
  assert.match(emptyText('airdrops'), /no campaign/i);
});

// ── colour and wrapping ───────────────────────────────────────────────────
// A stylesheet is not something node can render, so these two read the rule.
// the_markets_tab_reads_on_a_phone.smoke.test.js renders the tab in Chromium
// and reads the COMPUTED colour and line count, which is the real assertion;
// it needs a browser, and CI's runner has none, so this is the half CI runs.

const CSS = fs.readFileSync(path.join(PUB, 'styles.css'), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '');

/** The value the LAST rule naming exactly `selector` gives `prop`, or null. */
function declared(selector, prop) {
  let found = null;
  for (const m of CSS.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
    const sels = m[1].split(',').map((s) => s.trim().replace(/\s+/g, ' '));
    if (!sels.includes(selector)) continue;
    const d = m[2].match(new RegExp(`(?:^|;)\\s*${prop}\\s*:\\s*([^;]+)`));
    if (d) found = d[1].trim();
  }
  return found;
}

test('a move class colours the table cell and the stat figure it sits on', () => {
  // `.tbl td` (0,1,1) and `.stat .v` (0,2,0) each set a colour that beat the
  // bare `.pos`/`.neg` (0,1,0), and `.up`/`.down` had no rule at all: every
  // move on the Markets tab printed grey beside a spark bar that was green
  // or red. The rule has to be at least as specific as the one it overrides.
  for (const sel of ['.tbl td.up', '.tbl td.pos', '.stat .v.up', '.stat .v.pos']) {
    assert.equal(declared(sel, 'color'), 'var(--up)', `${sel} is not coloured up`);
  }
  for (const sel of ['.tbl td.down', '.tbl td.neg', '.stat .v.down', '.stat .v.neg']) {
    assert.equal(declared(sel, 'color'), 'var(--down)', `${sel} is not coloured down`);
  }
  // The other arm: a cell with no move class — nothing read — stays muted.
  assert.equal(declared('.tbl td', 'color'), 'var(--text-2)');
  assert.equal(declared('.stat .v', 'color'), 'var(--text)');
});

test('a panel-title badge stays one word on a phone', () => {
  // "READ-ONLY" broke at its hyphen at 390 px and "MANUAL-FIRST" beside it.
  assert.equal(declared('.panel-title .badge', 'white-space'), 'nowrap');
});

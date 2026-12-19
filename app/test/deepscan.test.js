/**
 * Deep Scan web plumbing:
 *  - POST /api/bot/sync/scan preserves the `deepscan` pattern block across a
 *    regular scan that doesn't carry one (so the Deep Scan view keeps the last
 *    readout between deep scans), and a fresh block replaces it.
 *  - GET /api/patterns proxies the bot bridge's /patterns/{symbol} (mocked),
 *    validates the symbol/timeframe, and degrades honestly when the bridge is
 *    unreachable.
 *
 * Run: npm test  (node --test test/)
 */

process.env.JWT_SECRET = 'j'.repeat(64);
process.env.BOT_SYNC_SECRET = 's'.repeat(48);

const test = require('node:test');
const assert = require('node:assert');
const http = require('node:http');

const SECRET = process.env.BOT_SYNC_SECRET;

// ── A stub "bot bridge" so /api/patterns has something to proxy ──────────────
let bridge, server, base;
const bridgeReplies = {};

test.after(() => { if (bridge) bridge.close(); if (server) server.close(); });
function req(method, path, { secret, body } = {}) {
  return new Promise((resolve, reject) => {
    const payload = body ? JSON.stringify(body) : null;
    const r = http.request(`${base}${path}`, {
      method,
      headers: {
        ...(secret ? { 'x-bot-secret': secret } : {}),
        ...(payload ? { 'Content-Type': 'application/json' } : {}),
      },
    }, (res) => {
      let d = '';
      res.on('data', c => d += c);
      res.on('end', () => resolve({ status: res.statusCode, data: d ? JSON.parse(d) : {} }));
    });
    r.on('error', reject);
    if (payload) r.write(payload);
    r.end();
  });
}

test.before(async () => {
  // Bring the stub bridge up and set BOT_API_URL BEFORE requiring the proxy —
  // patterns.js reads BOT_API_URL at module load, so ordering matters.
  bridge = http.createServer((req, res) => {
    const url = new URL(req.url, 'http://x');
    // THIS STUB MODELS THE EDGE, not Starlette. In-process, Starlette decodes
    // `%2F` straight back into the path param and everything works — which is
    // exactly why a stub written to imitate Starlette could not see the live
    // defect. The proxy in front of the real bridge decodes FIRST and then
    // matches a route, so a symbol carried in a path segment arrives as two
    // segments, matches nothing, and comes back as the website's HTML 404.
    // Keyed by the whole decoded path AND the symbol query param, so the
    // route may use either and only the shape that survives the hop passes.
    const decoded = decodeURIComponent(url.pathname);
    if (decoded.split('/').filter(Boolean).length > 1) {
      res.writeHead(404, { 'Content-Type': 'text/html' })
         .end('<!DOCTYPE html><html><title>Not found</title></html>');
      return;
    }
    const sym = url.searchParams.get('symbol');
    const reply = bridgeReplies[sym ? `${decoded}/${sym}` : decoded];
    if (!reply) { res.writeHead(404).end(JSON.stringify({ detail: 'no data' })); return; }
    res.writeHead(reply.status, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify(reply.body));
  });
  await new Promise(r => bridge.listen(0, '127.0.0.1', r));
  process.env.BOT_API_URL = `http://127.0.0.1:${bridge.address().port}`;

  const express = require('express');
  const app = express();
  app.use(express.json());
  app.use('/api/bot/sync', require('../routes/sync'));
  app.use('/api/patterns', require('../routes/patterns'));
  await new Promise((res) => { server = app.listen(0, '127.0.0.1', res); });
  base = `http://127.0.0.1:${server.address().port}`;
});

const DEEPSCAN = {
  hits: [{
    symbol: 'BTC/USDT', price: 65000, chg: -0.3, rsi: 35, vol_spike: false,
    chart_patterns: [{ name: 'Double Top', signal: 'bearish', confidence: 0.74 }],
    candle_patterns: { doji: 'neutral' },
  }],
  count: 1, tf: '4h', generated_at: '2026-07-18 17:19 UTC',
};

test('a deepscan sync stores the block, and a plain scan preserves it', async () => {
  // Deep scan arrives with the pattern block.
  let r = await req('POST', '/api/bot/sync/scan', { secret: SECRET,
    body: { symbols: {}, deepscan: DEEPSCAN } });
  assert.strictEqual(r.status, 200);
  let g = await req('GET', '/api/bot/sync/scan');
  assert.ok(g.data.scan.deepscan, 'deepscan block should be stored');
  assert.strictEqual(g.data.scan.deepscan.hits[0].symbol, 'BTC/USDT');

  // A regular scan (no deepscan) must NOT wipe it.
  r = await req('POST', '/api/bot/sync/scan', { secret: SECRET,
    body: { symbols: { ETHUSDT: { price: 3000 } } } });
  assert.strictEqual(r.status, 200);
  g = await req('GET', '/api/bot/sync/scan');
  assert.ok(g.data.scan.deepscan, 'deepscan must survive a plain scan');
  assert.strictEqual(g.data.scan.deepscan.hits[0].symbol, 'BTC/USDT');
  assert.ok(g.data.scan.symbols.ETHUSDT, 'the plain scan payload still applies');
});

test('a fresh deepscan replaces the previous one', async () => {
  const fresh = { ...DEEPSCAN, hits: [{ ...DEEPSCAN.hits[0], symbol: 'SOL/USDT' }] };
  await req('POST', '/api/bot/sync/scan', { secret: SECRET,
    body: { symbols: {}, deepscan: fresh } });
  const g = await req('GET', '/api/bot/sync/scan');
  assert.strictEqual(g.data.scan.deepscan.hits[0].symbol, 'SOL/USDT');
});

// A hit as the ranked sweep sends it: the side the patterns agree on, how far
// they agree, the timeframe(s) that read it, and the levels the same helper
// that prices a scan card placed.
const RANKED = {
  symbol: 'ETH/USDT', price: 1582.5, chg: -0.4, rsi: 44.1, vol_spike: true, score: 1,
  tf: '90m+4h',
  chart_patterns: [{ name: 'Double Top', signal: 'bearish', confidence: 0.74 }],
  candle_patterns: { shooting_star: 'bearish' },
  direction: 'SHORT', consensus: -0.71, raw_score: 4, score_norm: 1, vol_ratio: 1.63,
  entry: '1586.1', stop_loss: '1612.0', tp1: '1540.2', tp2: '1520.0', rr: '1.77',
  entry_offset_atr: 0.15, sl_pct: 1.633, sl_basis: 'cap_pct', tp_basis: 'r_multiple',
};
const MIXED = {
  symbol: 'ADA/USDT', price: 0.4, chg: 0.1, rsi: 50, vol_spike: false, score: 0.2, tf: '4h',
  chart_patterns: [], candle_patterns: { doji: 'neutral' },
  direction: null, consensus: 0.05, raw_score: 2, score_norm: 0.2, vol_ratio: 0.9,
  no_levels: 'mixed',
};

test('a ranked hit keeps its side, consensus, timeframe and levels through the door', async () => {
  const block = { hits: [{ ...RANKED, contracts: 0.06, margin: 9.5 }, MIXED],
    count: 2, tf: '90m+4h', generated_at: '2026-12-19 12:00 UTC' };
  const r = await req('POST', '/api/bot/sync/scan', { secret: SECRET, body: { symbols: {}, deepscan: block } });
  assert.strictEqual(r.status, 200);
  const g = await req('GET', '/api/bot/sync/scan');
  const ds = g.data.scan.deepscan;
  assert.strictEqual(ds.tf, '90m+4h', 'the block names the timeframes it read');
  // This reader is a visitor: the first hits of the list are the sample,
  // marked as one, and whole.
  const { teaser, ...hit } = ds.hits[0];
  assert.strictEqual(teaser, true);
  assert.deepStrictEqual(hit, RANKED, 'every field of the reading, and no size beside the levels');
  for (const k of ['entry', 'stop_loss', 'tp1', 'tp2', 'rr']) {
    assert.strictEqual(typeof hit[k], 'string', `${k} travels as the bot wrote it`);
  }
  // A hit the patterns disagree on names no side and carries no levels.
  const { teaser: t2, ...mixed } = ds.hits[1];
  assert.strictEqual(t2, true);
  assert.deepStrictEqual(mixed, MIXED);
  assert.ok(!('entry' in mixed) && !('stop_loss' in mixed));
});

test('a hit from an older bot is sent as it was: no side, no levels, no reason', async () => {
  await req('POST', '/api/bot/sync/scan', { secret: SECRET, body: { symbols: {}, deepscan: DEEPSCAN } });
  const g = await req('GET', '/api/bot/sync/scan');
  const { teaser, ...hit } = g.data.scan.deepscan.hits[0];
  assert.strictEqual(teaser, true);
  assert.deepStrictEqual(hit, DEEPSCAN.hits[0]);
  for (const k of ['direction', 'consensus', 'entry', 'no_levels']) assert.ok(!(k in hit), k);
});

test('a setup card keeps how its levels were placed and its gate badges through the door', async () => {
  const card = {
    symbol: 'SOL', direction: 'LONG', score: 0.62, entry: '171.2', stop_loss: '167.8',
    tp1: '177.4', tp2: '180.1', rr: '1.82', net_rr: 1.71, rr_fee_losing: false,
    trigger: 'Bull Flag', entry_offset_atr: 0.15, sl_basis: 'swing', tp_basis: 'structure',
    sl_pct: 1.986, rsi: 55.2, limit_rests_until: '2026-12-19T16:00:00+00:00',
    expiry_basis: 'bar_tied',
    gates: [{ gate: 'MTF_ALIGNMENT', state: 'pass', note: '4h trend agrees' },
            { gate: 'TAKER_3BAR', state: 'soft', note: 'does not confirm' }],
  };
  const r = await req('POST', '/api/bot/sync/scan', { secret: SECRET,
    body: { symbols: {}, entry_cards: [{ ...card, margin: '5.0', contracts: 0.58 }] } });
  assert.strictEqual(r.status, 200);
  const g = await req('GET', '/api/bot/sync/scan');
  const { teaser, ...got } = g.data.scan.entry_cards[0];
  assert.strictEqual(teaser, true);
  assert.deepStrictEqual(got, card);
});

test('GET /api/patterns proxies the bridge and validates input', async () => {
  bridgeReplies['/patterns/BTC/USDT'] = { status: 200, body: {
    symbol: 'BTC/USDT', timeframe: '4h',
    chart_patterns: [{ name: 'Head & Shoulders', signal: 'bearish', confidence: 0.89 }],
    candlestick_patterns: { shooting_star: 'bearish' }, price: 65000,
  } };
  let r = await req('GET', '/api/patterns?symbol=BTC/USDT&timeframe=4h');
  assert.strictEqual(r.status, 200);
  assert.strictEqual(r.data.chart_patterns[0].name, 'Head & Shoulders');
  assert.strictEqual(r.data.candlestick_patterns.shooting_star, 'bearish');

  // Bad symbol / timeframe are rejected before hitting the bridge.
  assert.strictEqual((await req('GET', '/api/patterns?symbol=..%2Fetc')).status, 400);
  assert.strictEqual((await req('GET', '/api/patterns?symbol=BTC/USDT&timeframe=99z')).status, 400);
});

test('GET /api/patterns degrades to 502 when the bridge has no data', async () => {
  const r = await req('GET', '/api/patterns?symbol=DOGE/USDT&timeframe=1h');
  assert.ok(r.status === 502 || r.status === 404, `expected upstream failure, got ${r.status}`);
});

'use strict';
/**
 * A v2.1 flip is sealed before it is sent, and its receipt says when
 * Telegram delivered it (Provable Calls v12, lib/v21_receipts.js).
 *
 * Driven through the routes the bot and a reader use, on the in-memory
 * database:
 *
 * - behind the website's own V21_RECEIPTS_ENABLED, off by default: off, the
 *   bot's sync routes are 404 and seal nothing, and the list, the page and
 *   its script are 404 for the public; the operator previews the list;
 * - one flip, one seal: the same flip again gets the first receipt back, and
 *   the same market and bar with another side gets `conflict` and no seal;
 *   a request with one bad flip seals none; a flip more than an hour past its
 *   close gets `late` and no seal, and a close that has not happened is a bad
 *   flip;
 * - the request and the report the bot's own code makes
 *   (fixtures/v21_receipts_wire.json, written by
 *   tests/test_a_v21_flip_is_sealed_before_it_is_sent.py) are read as sent;
 * - "delivered N s after the seal" is Telegram's timestamp minus the seal's
 *   time, the first report is the one kept, and "not reported", "not
 *   delivered" and "delivered" are three answers, never two;
 * - the side and the levels are a member's: a visitor's answer holds neither,
 *   anywhere in its bytes; a member's holds the payload that was hashed;
 * - a store that does not answer is 503, never days with no receipts;
 * - the seal is a leaf of its day's root, and GET /api/call/v21:<seal>
 *   serves it, shaped for the viewer.
 */
process.env.JWT_SECRET = 'j'.repeat(64);
process.env.BOT_SYNC_SECRET = 's'.repeat(48);
delete process.env.DATABASE_URL;
delete process.env.V21_RECEIPTS_ENABLED;

const test = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const http = require('node:http');
const path = require('node:path');
const fs = require('node:fs');
const express = require('express');
const jwt = require('jsonwebtoken');

const { pool } = require('../db');
const flag = require('../lib/v21_receipts_flag');
const receipts = require('../lib/v21_receipts');
const sealRoots = require('../lib/seal_roots');
const model = require('../public/js/v21-receipts-model');

const OPERATOR = 61;
const MEMBER_ID = 62;
pool.users.push({ id: OPERATOR, email: 'receipts-op@example.com', plan: 'admin', token_epoch: 0 });
pool.users.push({ id: MEMBER_ID, email: 'receipts-member@example.com', plan: 'free', token_epoch: 0 });
const OP = jwt.sign({ user_id: OPERATOR, email: 'receipts-op@example.com' }, process.env.JWT_SECRET);
const MEMBER = jwt.sign({ user_id: MEMBER_ID, email: 'receipts-member@example.com' }, process.env.JWT_SECRET);
const BOT = { 'X-Bot-Secret': process.env.BOT_SYNC_SECRET };
const CHECK = 15 * 60 * 1000;

// Prices that occur nowhere else, so an absence is an absence of THESE levels.
const LEVELS = { close: '97012.53917', stop_ref: '95100.27183', take_profit_ref: '101000.31415' };

function closeAgo(n) {
  return (Math.floor(Date.now() / CHECK) - n) * CHECK;
}

function flip(over = {}) {
  const asOf = over.as_of_ms === undefined ? closeAgo(1) : over.as_of_ms;
  return {
    symbol: 'BTCUSDT', base: 'BTC', tier: 'crypto', from_side: 'short', side: 'long',
    bar_ts: asOf - 4 * CHECK, as_of_ms: asOf, ...LEVELS, ...over,
  };
}

let server;
let base;

test.before(async () => {
  const app = express();
  app.use(express.json());
  app.use(flag.pageGate);
  app.get('/v21-receipts', (req, res) => { flag.sendPage(req, res); });
  app.get('/js/v21-receipts-page.js', (_req, res) => { res.type('js').send('/* page */'); });
  app.get('/js/v21-receipts-model.js', (_req, res) => { res.type('js').send('/* model */'); });
  app.use('/api/bot/sync', require('../routes/sync'));
  app.use('/api/v21/receipts', require('../routes/v21_receipts'));
  app.use('/api/call', require('../routes/call'));
  app.use('/api/verify', require('../routes/verify'));
  await new Promise((resolve) => { server = app.listen(0, '127.0.0.1', resolve); });
  base = `http://127.0.0.1:${server.address().port}`;
});

test.after(() => { if (server) server.close(); });

test.beforeEach(() => {
  pool.v21Receipts.length = 0;
  delete process.env.V21_RECEIPTS_ENABLED;
});

function call(method, p, { body, token, headers } = {}) {
  return new Promise((resolve, reject) => {
    const payload = body === undefined ? null : JSON.stringify(body);
    const h = { ...(payload ? { 'Content-Type': 'application/json' } : {}), ...(headers || {}) };
    if (token) h.Authorization = 'Bearer ' + token;
    const r = http.request(base + p, { method, headers: h }, (res) => {
      let raw = '';
      res.on('data', (c) => { raw += c; });
      res.on('end', () => {
        let data = null;
        try { data = JSON.parse(raw); } catch (e) { data = null; }
        resolve({ status: res.statusCode, data, raw, cache: res.headers['cache-control'] || '' });
      });
    });
    r.on('error', reject);
    if (payload) r.write(payload);
    r.end();
  });
}

const seal = (flips) => call('POST', '/api/bot/sync/v21/seal', { body: { flips }, headers: BOT });
const deliver = (report) => call('POST', '/api/bot/sync/v21/delivered', { body: report, headers: BOT });

function on() {
  process.env.V21_RECEIPTS_ENABLED = '1';
}

// ── the switch ───────────────────────────────────────────────────────────────

test('off by default: the bot\'s routes seal nothing and the public gets 404 everywhere', async () => {
  assert.equal(flag.flagOn({}), false);
  for (const v of ['yes', 'on', '0', '', 'TRUE ']) {
    assert.equal(flag.flagOn({ V21_RECEIPTS_ENABLED: v }), v === 'TRUE ', `"${v}"`);
  }
  assert.equal((await seal([flip()])).status, 404);
  assert.equal((await deliver({ keys: ['v21:' + 'a'.repeat(64)], recipients: 0, delivered_s: [], unclocked: 0, failed: 0 })).status, 404);
  assert.equal(pool.v21Receipts.length, 0, 'nothing was sealed');
  for (const p of ['/api/v21/receipts', '/v21-receipts', '/v21-receipts.html', '/js/v21-receipts-page.js']) {
    assert.equal((await call('GET', p)).status, 404, p);
    assert.equal((await call('GET', p, { token: MEMBER })).status, 404, p + ' for a signed-in member');
  }
  assert.equal((await call('GET', '/js/v21-receipts-model.js')).status, 200,
    'the model is not gated: /call/<key> draws a receipt\'s delivery with it');
});

test('off, the operator previews the list and the page, with the banner', async () => {
  const list = await call('GET', '/api/v21/receipts', { token: OP });
  assert.equal(list.status, 200);
  assert.equal(list.data.banner, 'Admin preview. Not public.');
  const page = await call('GET', '/v21-receipts', { token: OP });
  assert.equal(page.status, 200);
  assert.match(page.raw, /<p class="receipts-banner" role="status">Admin preview\. Not public\.<\/p>/);
  on();
  const open = await call('GET', '/v21-receipts');
  assert.equal(open.status, 200);
  assert.ok(!open.raw.includes('receipts-banner" role'), 'no banner once it is public');
  assert.equal((await call('GET', '/api/v21/receipts')).data.banner, undefined);
});

// ── one flip, one seal ───────────────────────────────────────────────────────

test('a flip is sealed as v12: the payload is what was hashed, in whole seconds, on its close\'s day', async () => {
  on();
  const f = flip();
  const before = Date.now();
  const r = await seal([f]);
  assert.equal(r.status, 200);
  const [got] = r.data.receipts;
  assert.equal(got.existing, false);
  assert.match(got.key, /^v21:[0-9a-f]{64}$/);
  assert.equal(got.key, 'v21:' + got.seal);
  const row = pool.v21Receipts.find((x) => x.receipt_key === got.key);
  assert.equal(crypto.createHash('sha256').update(row.seal_payload, 'utf8').digest('hex'), got.seal);
  const p = JSON.parse(row.seal_payload);
  assert.deepEqual([p.v, p.kind, p.symbol, p.tier, p.from_side, p.side],
    [12, 'v21_flip', 'BTCUSDT', 'crypto', 'short', 'long']);
  assert.equal(p.close_at, new Date(f.as_of_ms).toISOString());
  assert.equal(p.bar_at, new Date(f.bar_ts).toISOString());
  assert.deepEqual([p.close, p.stop_ref, p.take_profit_ref], [LEVELS.close, LEVELS.stop_ref, LEVELS.take_profit_ref]);
  assert.match(p.nonce, /^[0-9a-f]{32}$/);
  assert.equal(p.sealed_at, got.sealed_at);
  assert.ok(p.sealed_at.endsWith('.000Z'), 'whole seconds: the stored time and the sealed one are one instant');
  assert.equal(new Date(row.sealed_at).toISOString(), p.sealed_at);
  assert.ok(Date.parse(p.sealed_at) >= Math.floor(before / 1000) * 1000 && Date.parse(p.sealed_at) <= Date.now());
  assert.equal(row.day, new Date(f.as_of_ms - CHECK).toISOString().slice(0, 10));
});

test('the close at 00:00 belongs to the day it ends: every day has 96 closes', () => {
  const midnight = Date.parse('2026-12-06T00:00:00.000Z');
  assert.equal(receipts.dayOfClose(midnight), '2026-12-05');
  assert.equal(receipts.dayOfClose(midnight + CHECK), '2026-12-06');
  assert.equal(receipts.dayOfClose(midnight - CHECK), '2026-12-05');
  const days = new Map();
  for (let c = midnight + CHECK; c <= midnight + 24 * 3600 * 1000; c += CHECK) {
    const d = receipts.dayOfClose(c);
    days.set(d, (days.get(d) || 0) + 1);
  }
  assert.deepEqual([...days], [['2026-12-06', 96]]);
});

test('the same flip again gets the first receipt back; another side on the same bar gets no seal', async () => {
  on();
  const first = (await seal([flip()])).data.receipts[0];
  const again = (await seal([flip()])).data.receipts[0];
  assert.equal(again.key, first.key);
  assert.equal(again.existing, true);
  assert.equal(pool.v21Receipts.length, 1, 'one flip, one seal');

  const other = (await seal([flip({ from_side: 'long', side: 'short' })])).data.receipts[0];
  assert.deepEqual(other, { symbol: 'BTCUSDT', bar_ts: flip().bar_ts, error: 'conflict' });
  const moved = (await seal([flip({ stop_ref: '1.5' })])).data.receipts[0];
  assert.equal(moved.error, 'conflict', 'other levels on the same bar are another claim, not this flip');
  assert.equal(pool.v21Receipts.length, 1, 'a conflict mints nothing');

  const eth = (await seal([flip({ symbol: 'ETHUSDT', base: 'ETH' })])).data.receipts[0];
  assert.equal(eth.existing, false, 'another market on the same bar is another flip');
  assert.equal(pool.v21Receipts.length, 2);
});

test('two requests for one flip at once get one seal between them', async () => {
  const f = flip({ symbol: 'ADAUSDT', base: 'ADA' });
  const now = f.as_of_ms + 20000;
  const [a, b] = await Promise.all([receipts.sealFlips([f], { now }), receipts.sealFlips([f], { now: now + 1000 })]);
  assert.equal(pool.v21Receipts.length, 1, 'the index kept one');
  assert.equal(a[0].key, b[0].key, 'and both were answered with it');
  assert.deepEqual([a[0].existing, b[0].existing].sort(), [false, true]);
});

test('a request with one bad flip seals none, and says which', async () => {
  on();
  const bad = [
    [flip({ side: 'up' }), 1],
    [flip({ from_side: 'long', side: 'long' }), 1],
    [flip({ as_of_ms: closeAgo(1) + 1 }), 1],
    [flip({ bar_ts: closeAgo(1) }), 1],
    [flip({ close: 97012.5 }), 1],
    [flip({ stop_ref: '' }), 1],
    [flip({ symbol: 'BTC/USDT' }), 1],
    [flip({ tier: 'meme' }), 1],
    [{ ...flip(), take_profit_ref: undefined }, 1],
    [flip({ symbol: 'SOLUSDT', base: 'SOL' }), 1],
  ];
  for (const [b, at] of bad.slice(0, 9)) {
    const r = await seal([flip({ symbol: 'SOLUSDT', base: 'SOL' }), b]);
    assert.equal(r.status, 400, JSON.stringify(b));
    assert.deepEqual([r.data.field, r.data.index], ['flip', at]);
  }
  const twice = await seal([flip({ symbol: 'SOLUSDT', base: 'SOL' }), bad[9][0]]);
  assert.deepEqual([twice.status, twice.data.field], [400, 'duplicate_flip']);
  assert.equal((await seal([])).status, 400);
  assert.equal((await seal(Array.from({ length: receipts.MAX_FLIPS + 1 }, (_, i) => flip({ bar_ts: flip().bar_ts - i })))).status, 400);
  assert.equal(pool.v21Receipts.length, 0, 'nothing was sealed by any of them');
  // A missing level is null, never "", 0 or left out.
  const ok = await seal([flip({ stop_ref: null })]);
  assert.equal(ok.status, 200);
  assert.strictEqual(JSON.parse(pool.v21Receipts[0].seal_payload).stop_ref, null);
});

test('a flip more than an hour past its close is not sealed; one already sealed keeps its receipt', async () => {
  on();
  const close = closeAgo(8);
  const old = flip({ as_of_ms: close, bar_ts: close - 4 * CHECK });
  const r = await seal([old, flip()]);
  assert.equal(r.status, 200);
  assert.deepEqual(r.data.receipts[0], { symbol: 'BTCUSDT', bar_ts: old.bar_ts, error: 'late' });
  assert.equal(r.data.receipts[1].existing, false, 'the fresh flip beside it is sealed');
  assert.equal(pool.v21Receipts.length, 1, 'a late flip mints nothing');

  // At the edge: an hour after the close is still in time, a second more is late.
  const edge = flip({ symbol: 'ETHUSDT', base: 'ETH', as_of_ms: close, bar_ts: close - 4 * CHECK });
  const lateBy1 = await receipts.sealFlips([edge], { now: close + receipts.MAX_SEAL_LAG_MS + 1 });
  assert.equal(lateBy1[0].error, 'late');
  const inTime = await receipts.sealFlips([edge], { now: close + receipts.MAX_SEAL_LAG_MS });
  assert.equal(inTime[0].existing, false);
  // Asked again a day later, the flip that holds a receipt gets it back.
  const later = await receipts.sealFlips([edge], { now: close + 86400000 });
  assert.deepEqual([later[0].key, later[0].existing], [inTime[0].key, true]);
  const payload = JSON.parse(pool.v21Receipts.find((x) => x.receipt_key === inTime[0].key).seal_payload);
  assert.ok(Date.parse(payload.sealed_at) - Date.parse(payload.close_at) <= receipts.MAX_SEAL_LAG_MS,
    'the payload holds both times, so anyone can check the bound');
});

test('a close that has not happened is a bad flip; two clocks may differ by seconds', async () => {
  on();
  // Two closes ahead: at least 15 minutes past this clock, whenever the test runs.
  const ahead2 = closeAgo(-2);
  const ahead = await seal([flip({ symbol: 'SOLUSDT', base: 'SOL' }), flip({ as_of_ms: ahead2, bar_ts: ahead2 - CHECK })]);
  assert.deepEqual([ahead.status, ahead.data.field, ahead.data.index], [400, 'as_of_ms', 1]);
  assert.equal(pool.v21Receipts.length, 0, 'and the good flip beside it is not sealed either');
  const next = closeAgo(-1);
  const f = flip({ as_of_ms: next, bar_ts: next - CHECK });
  await assert.rejects(receipts.sealFlips([f], { now: next - 3 * 60000 }), { name: 'ReceiptInputError', field: 'as_of_ms' });
  const skew = await receipts.sealFlips([f], { now: next - 60000 });
  assert.equal(skew[0].existing, false, 'a minute of clock difference is not a close in the future');
});

test('the request and the report the bot\'s own code makes are read as sent', async () => {
  const wire = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures', 'v21_receipts_wire.json'), 'utf8'));
  const [sent] = wire.seal_request.flips;
  const at = sent.as_of_ms + 20 * 1000;   // the feed reads 20 s after the close
  const [r] = await receipts.sealFlips(wire.seal_request.flips, { now: at });
  assert.equal(r.existing, false);
  assert.match(r.key, receipts.FLIP_KEY_RE);
  const payload = JSON.parse(pool.v21Receipts[0].seal_payload);
  for (const k of ['symbol', 'tier', 'from_side', 'side', 'close', 'stop_ref', 'take_profit_ref']) {
    assert.equal(payload[k], sent[k], k);
  }
  // The bot's report names the receipt the website minted for its message.
  const report = { ...wire.delivery_report, keys: [r.key] };
  assert.deepEqual(await receipts.recordDelivery(report, { now: at + 60000 }),
    { recorded: [r.key], already: [], unknown: [] });
  const row = pool.v21Receipts[0];
  assert.deepEqual(receipts.deliveryOf(row), {
    state: 'delivered',
    first_after_s: wire.delivery_report.delivered_s[0] - Math.floor(at / 1000),
    last_after_s: wire.delivery_report.delivered_s[0] - Math.floor(at / 1000),
    partial: true,
    unclocked: true,
  });
});

test('the bot\'s routes are the bot\'s: no secret, no seal', async () => {
  on();
  const r = await call('POST', '/api/bot/sync/v21/seal', { body: { flips: [flip()] } });
  assert.equal(r.status, 403);
  assert.equal(pool.v21Receipts.length, 0);
});

// ── delivery ─────────────────────────────────────────────────────────────────

async function sealedNow() {
  on();
  const got = (await seal([flip()])).data.receipts[0];
  return { ...got, sealedS: Date.parse(got.sealed_at) / 1000 };
}

async function deliveryOf(key, token) {
  const r = await call('GET', '/api/call/' + key, { token });
  assert.equal(r.status, 200);
  return r.data.delivery;
}

test('"delivered N s after the seal" is Telegram\'s timestamp minus the seal\'s time, and the first report is kept', async () => {
  const s = await sealedNow();
  assert.deepEqual(await deliveryOf(s.key), { state: 'not_reported' }, 'nothing reported is not "not delivered"');

  const r = await deliver({ keys: [s.key], recipients: 3, delivered_s: [s.sealedS + 4, s.sealedS + 2, s.sealedS + 7], unclocked: 0, failed: 0 });
  assert.deepEqual(r.data, { ok: true, recorded: [s.key], already: [], unknown: [] });
  const d = await deliveryOf(s.key);
  assert.deepEqual(d, { state: 'delivered', first_after_s: 2, last_after_s: 7, partial: false, unclocked: false });
  assert.equal(model.deliveryText(d), 'Delivered 2–7 s after the seal.');

  const late = await deliver({ keys: [s.key], recipients: 1, delivered_s: [s.sealedS + 99], unclocked: 0, failed: 0 });
  assert.deepEqual(late.data.already, [s.key]);
  assert.deepEqual(await deliveryOf(s.key), d, 'a second report changes nothing');

  const ghost = 'v21:' + 'e'.repeat(64);
  assert.deepEqual((await deliver({ keys: [ghost], recipients: 0, delivered_s: [], unclocked: 0, failed: 0 })).data.unknown, [ghost]);
});

test('not delivered says why, and a partial or unclocked delivery says so', async () => {
  const cases = [
    [{ recipients: 0, delivered_s: [], unclocked: 0, failed: 0 },
      { state: 'not_delivered', reason: 'no_recipients' }, 'Not delivered: no chat was watching.'],
    [{ recipients: 2, delivered_s: [], unclocked: 0, failed: 2 },
      { state: 'not_delivered', reason: 'send_failed' }, 'Not delivered: every send failed.'],
    [{ recipients: 3, delivered_s: [1], unclocked: 1, failed: 1 },
      { state: 'delivered', first_after_s: 1, last_after_s: 1, partial: true, unclocked: true },
      'Delivered 1 s after the seal. Telegram’s time could not be read for every chat. Not every chat could be reached.'],
    [{ recipients: 1, delivered_s: [], unclocked: 1, failed: 0 },
      { state: 'delivered', first_after_s: null, last_after_s: null, partial: false, unclocked: true },
      'Delivered. Telegram’s time on the message could not be read.'],
    [{ recipients: 1, delivered_s: [-2], unclocked: 0, failed: 0 },
      { state: 'delivered', first_after_s: -2, last_after_s: -2, partial: false, unclocked: false },
      'Delivered. Telegram stamped it 2 s before the seal’s time, so the two clocks disagree by at least that much: the message carried the seal, so it came after it.'],
  ];
  for (const [report, want, text] of cases) {
    pool.v21Receipts.length = 0;
    const s = await sealedNow();
    const times = report.delivered_s.map((dt) => s.sealedS + dt);
    assert.equal((await deliver({ keys: [s.key], ...report, delivered_s: times })).status, 200);
    const d = await deliveryOf(s.key);
    assert.deepEqual(d, want, JSON.stringify(report));
    assert.equal(model.deliveryText(d), text);
  }
});

test('a report that does not add up, or names no flip key, is refused and changes nothing', async () => {
  const s = await sealedNow();
  const bad = [
    { keys: [s.key], recipients: 2, delivered_s: [s.sealedS], unclocked: 0, failed: 0 },
    { keys: [s.key], recipients: 1, delivered_s: [s.sealedS + 0.5], unclocked: 0, failed: 0 },
    { keys: [s.key], recipients: -1, delivered_s: [], unclocked: 0, failed: -1 },
    { keys: ['sig:1'], recipients: 0, delivered_s: [], unclocked: 0, failed: 0 },
    { keys: [s.key, s.key], recipients: 0, delivered_s: [], unclocked: 0, failed: 0 },
    { keys: [], recipients: 0, delivered_s: [], unclocked: 0, failed: 0 },
    { keys: [s.key], recipients: 0, unclocked: 0, failed: 0 },
  ];
  for (const b of bad) {
    assert.equal((await deliver(b)).status, 400, JSON.stringify(b));
  }
  assert.deepEqual(await deliveryOf(s.key), { state: 'not_reported' });
});

test('a stored report the reader cannot make sense of is "unreadable", never a delivery', () => {
  const row = { delivery_reported_at: new Date(), sealed_at: new Date('2026-12-05T10:00:00Z'),
    recipients: 2, delivered: 2, unclocked: 0, failed: 0, first_delivered_s: null, last_delivered_s: null };
  assert.deepEqual(receipts.deliveryOf(row), { state: 'unreadable' }, 'delivered with a clock and no time');
  assert.deepEqual(receipts.deliveryOf({ ...row, recipients: 3 }), { state: 'unreadable' }, 'counts that do not add up');
  assert.deepEqual(receipts.deliveryOf({ ...row, recipients: 'x' }), { state: 'unreadable' });
  const sealedS = Date.parse('2026-12-05T10:00:00Z') / 1000;
  const fine = { ...row, first_delivered_s: sealedS + 3, last_delivered_s: sealedS + 5 };
  assert.deepEqual(receipts.deliveryOf(fine),
    { state: 'delivered', first_after_s: 3, last_after_s: 5, partial: false, unclocked: false });
  assert.equal(model.deliveryText({ state: 'unreadable' }), 'The delivery report could not be read.');
});

// ── who sees what ────────────────────────────────────────────────────────────

const SIDE_WORDS = ['"side"', 'from_side', 'nonce', LEVELS.close, LEVELS.stop_ref, LEVELS.take_profit_ref];

test('a visitor gets the market, the close, the seal and the delivery, and no side or level anywhere', async () => {
  on();
  const s = (await seal([flip()])).data.receipts[0];
  // Every door onto the receipt: the list, the receipt, its bundle, and this server's reading of it.
  const doors = ['/api/v21/receipts', '/api/call/' + s.key, '/api/call/' + s.key + '/bundle', '/api/verify/' + s.key];
  for (const p of doors) {
    const r = await call('GET', p);
    assert.equal(r.status, 200, p);
    for (const w of SIDE_WORDS) assert.ok(!r.raw.includes(w), `${p} leaks ${w}`);
    assert.ok(r.raw.includes(s.seal), `${p} carries the seal`);
    assert.match(r.cache, /^private/, `${p} is the viewer's own answer`);
  }
  const list = (await call('GET', '/api/v21/receipts')).data;
  assert.equal(list.member, false);
  const [rc] = list.days.flatMap((d) => d.receipts);
  assert.deepEqual([rc.base, rc.locked, rc.seal_payload], ['BTC', true, null]);
  assert.equal(model.viewHtml(model.readView(list)).includes('Side and levels: signed-in members.'), true);
});

test('a signed-in member gets the payload that was hashed, and the side the page draws is from it', async () => {
  on();
  const s = (await seal([flip()])).data.receipts[0];
  const list = (await call('GET', '/api/v21/receipts', { token: MEMBER })).data;
  assert.equal(list.member, true);
  const [rc] = list.days.flatMap((d) => d.receipts);
  assert.equal(crypto.createHash('sha256').update(rc.seal_payload, 'utf8').digest('hex'), s.seal);
  const html = model.viewHtml(model.readView(list));
  assert.ok(html.includes('SHORT → <b>LONG</b>'), 'the side, read from the payload');
  assert.ok(html.includes(LEVELS.stop_ref));
  const one = await call('GET', '/api/call/' + s.key, { token: MEMBER });
  assert.equal(one.data.seal_payload, rc.seal_payload);
  assert.equal(one.data.locked, false);
});

// ── the days ─────────────────────────────────────────────────────────────────

test('today is open, a past day with a flip has calls, and a day with nothing sealed is pending, then has no record', async () => {
  on();
  const yesterdayClose = closeAgo(96 + 4);
  // Sealed when it was announced, 20 s after its close: a seal asked for now would be late.
  await receipts.sealFlips([flip({ as_of_ms: yesterdayClose, bar_ts: yesterdayClose - 8 * CHECK })],
    { now: yesterdayClose + 20000 });
  const view = (await call('GET', '/api/v21/receipts?days=3')).data;
  model.readView(view);
  const today = new Date().toISOString().slice(0, 10);
  assert.equal(view.today, today);
  assert.deepEqual(view.days.map((d) => d.day), [0, 1, 2].map((i) => new Date(Date.now() - i * 86400000).toISOString().slice(0, 10)));
  const byDay = Object.fromEntries(view.days.map((d) => [d.day, d]));
  assert.equal(byDay[today].state, 'open');
  const flipDay = receipts.dayOfClose(yesterdayClose);
  assert.notEqual(flipDay, today, 'a close 25 hours ago is on an earlier day');
  assert.equal(byDay[flipDay].state, 'calls');
  assert.equal(byDay[flipDay].calls, 1);
  const quiet = view.days.find((d) => d.day !== today && d.day !== flipDay);
  // Over with nothing sealed: pending while its no-call could still be sealed
  // (until a day after it ended), no record after that (Provable Calls v13).
  const sinceEnd = Date.parse(view.as_of) - (Date.parse(quiet.day + 'T00:00:00.000Z') + 86400000);
  assert.equal(quiet.state, sinceEnd <= 86400000 ? 'pending' : 'no_record');
  assert.equal(quiet.calls, 0);
  assert.equal(quiet.no_call, null);
  assert.match(model.viewHtml(view), quiet.state === 'pending'
    ? /Over, and nothing is sealed for it yet\./
    : /No record: neither a call nor a “no call” was sealed for this day, so nothing is claimed about it\./);
});

test('days is a whole number from 1 to 31, 7 when not given', async () => {
  on();
  assert.equal((await call('GET', '/api/v21/receipts')).data.days.length, 7);
  assert.equal((await call('GET', '/api/v21/receipts?days=31')).data.days.length, 31);
  for (const bad of ['0', '32', '2.5', 'x', '-1']) {
    assert.equal((await call('GET', '/api/v21/receipts?days=' + bad)).status, 400, bad);
  }
});

test('a store that does not answer is 503, never days with no receipts', async () => {
  on();
  const real = pool.execute.bind(pool);
  pool.execute = async (sql, params) => {
    if (/FROM v21_receipts WHERE day/.test(sql)) throw Object.assign(new Error('gone'), { name: 'StoreDown' });
    return real(sql, params);
  };
  try {
    const r = await call('GET', '/api/v21/receipts');
    assert.equal(r.status, 503);
    assert.deepEqual(r.data, { error: 'unreadable', detail: 'StoreDown' });
  } finally {
    pool.execute = real;
  }
});

test('the page model refuses an answer it cannot read rather than draw an empty day', () => {
  const day = (over) => ({ day: '2026-12-05', state: 'calls', calls: 0, receipts: [], no_call: null, ...over });
  const doc = (days) => ({ as_of: new Date().toISOString(), today: '2026-12-06', member: false, days });
  for (const bad of [
    null,
    doc([]),
    doc([day({})]),
    doc([day({ state: 'no_record', calls: 1, receipts: [{}] })]),
    doc([day({ state: 'open' })]),
    { ...doc([day({ state: 'no_record' })]), member: 'no' },
  ]) {
    assert.throws(() => model.readView(bad), /v2\.1 receipts unreadable/);
  }
  assert.doesNotThrow(() => model.readView(doc([day({ day: '2026-12-06', state: 'open' }), day({ state: 'no_record' })])));
});

// ── the root ─────────────────────────────────────────────────────────────────

test('the seal is a leaf of the day it was minted on, beside every other surface\'s', async () => {
  on();
  const s = (await seal([flip()])).data.receipts[0];
  const leaves = await sealRoots.sealsForDay(s.sealed_at.slice(0, 10));
  assert.ok(leaves.includes(s.seal));
  const elsewhere = await sealRoots.sealsForDay('2001-01-01');
  assert.ok(!elsewhere.includes(s.seal));
  const one = await call('GET', '/api/call/' + s.key);
  assert.equal(one.data.anchor, null, 'today is still open: no root, never an early one');
  assert.equal(one.data.kind, 'v21_flip');
  assert.equal((await call('GET', '/api/call/v21:' + 'f'.repeat(64))).status, 404);
  assert.equal((await call('GET', '/api/call/v21:xyz')).status, 400);
});

test('the per-receipt page draws a v2.1 flip as one, with the model\'s delivery line', () => {
  const html = fs.readFileSync(path.join(__dirname, '..', 'public', 'call.html'), 'utf8');
  assert.match(html, /<script src="\/js\/v21-receipts-model\.js\?v=\d+"><\/script>/);
  assert.match(html, /d\.locked === true && d\.kind === 'v21_flip'/);
  assert.match(html, /p && p\.kind === 'v21_flip'/);
  assert.ok(html.indexOf("p.kind === 'v21_flip'") < html.indexOf("p.kind === 'duel_round' || p.kind === 'duel_pick'"),
    'drawn before the generic signal branch could take it');
});

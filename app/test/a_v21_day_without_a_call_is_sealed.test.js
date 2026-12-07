'use strict';
/**
 * A v2.1 day without a call is sealed too (Provable Calls v13,
 * lib/v21_receipts.js claimNoCall), so a track record cannot drop a day and
 * pass the gap off as a quiet one.
 *
 * Driven through the library and the routes the bot and a reader use, on the
 * in-memory database:
 *
 * - behind the website's own V21_RECEIPTS_ENABLED, off by default: off, the
 *   bot's claim route is 404 and seals nothing;
 * - the payload is what was hashed, in whole seconds, and a day has one
 *   receipt: a second claim, or two at once, get the first one back;
 * - the claim opens once no flip of the day can still be sealed (an hour
 *   after the day's last close) and closes a day after the day ended, so
 *   there is no instant at which a flip of the day and its no-call are both
 *   sealed; a day holding a flip receipt is refused, and a count that cannot
 *   be read seals nothing;
 * - a day reads as calls, no call, pending, or no record, and a day whose
 *   records disagree says so and shows everything it holds;
 * - the claim the bot's own code makes (fixtures/v21_receipts_wire.json,
 *   written by tests/test_a_v21_flip_is_sealed_before_it_is_sent.py) is read
 *   as sent, and the bot waits as long as the website does;
 * - GET /api/call/nocall:<day> serves the receipt to everyone, and the seal
 *   is a leaf of the day it was sealed on.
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
const { sealV21NoCall } = require('../lib/callseal');
const sealRoots = require('../lib/seal_roots');
const model = require('../public/js/v21-receipts-model');

const MEMBER_ID = 72;
pool.users.push({ id: MEMBER_ID, email: 'nocall-member@example.com', plan: 'free', token_epoch: 0 });
const MEMBER = jwt.sign({ user_id: MEMBER_ID, email: 'nocall-member@example.com' }, process.env.JWT_SECRET);
const BOT = { 'X-Bot-Secret': process.env.BOT_SYNC_SECRET };
const CHECK = 15 * 60 * 1000;
const HOUR = 60 * 60 * 1000;
const DAY = 24 * HOUR;

const DAY_D = '2026-12-05';
const END_D = Date.parse('2026-12-06T00:00:00.000Z');

/** The instant a UTC day ends: its last close. */
function endOf(day) {
  return Date.parse(day + 'T00:00:00.000Z') + DAY;
}

function dayAgo(n) {
  return new Date(Date.now() - n * DAY).toISOString().slice(0, 10);
}

function flipAt(asOf, over = {}) {
  return {
    symbol: 'BTCUSDT', base: 'BTC', tier: 'crypto', from_side: 'short', side: 'long',
    bar_ts: asOf - 4 * CHECK, as_of_ms: asOf, close: '97012.53917', stop_ref: null, take_profit_ref: null, ...over,
  };
}

const claim = (day, now) => receipts.claimNoCall({ day, closes_read: 96 }, { now });

let server;
let base;

test.before(async () => {
  const app = express();
  app.use(express.json());
  app.use('/api/bot/sync', require('../routes/sync'));
  app.use('/api/v21/receipts', require('../routes/v21_receipts'));
  app.use('/api/call', require('../routes/call'));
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
        resolve({ status: res.statusCode, data, raw });
      });
    });
    r.on('error', reject);
    if (payload) r.write(payload);
    r.end();
  });
}

const claimRoute = (body, headers = BOT) => call('POST', '/api/bot/sync/v21/no-call', { body, headers });

function on() {
  process.env.V21_RECEIPTS_ENABLED = '1';
}

// ── the switch ───────────────────────────────────────────────────────────────

test('off by default: the bot\'s claim route is 404 and seals nothing', async () => {
  const r = await claimRoute({ day: dayAgo(1), closes_read: 96 });
  assert.equal(r.status, 404);
  assert.equal(pool.v21Receipts.length, 0, 'nothing was sealed');
});

// ── the seal ─────────────────────────────────────────────────────────────────

test('a day without a call is sealed as v13: the payload is what was hashed, in whole seconds', async () => {
  const got = await claim(DAY_D, END_D + HOUR + 1500);
  assert.equal(got.sealed_at, '2026-12-06T01:00:01.000Z', 'the second the seal carries, not the millisecond');
  const payload = '{"v":13,"kind":"v21_no_call","day":"2026-12-05","closes_read":96,"calls":0,'
    + '"sealed_at":"2026-12-06T01:00:01.000Z"}';
  assert.equal(got.seal, crypto.createHash('sha256').update(payload, 'utf8').digest('hex'));
  assert.deepEqual(got, { day: DAY_D, key: 'nocall:' + DAY_D, seal: got.seal, sealed_at: '2026-12-06T01:00:01.000Z',
    existing: false });
  const [row] = pool.v21Receipts;
  assert.equal(pool.v21Receipts.length, 1);
  assert.equal(row.kind, 'no_call');
  assert.equal(row.day, DAY_D);
  assert.equal(row.seal_payload, payload, 'the stored payload is the hashed one, byte for byte');
  assert.equal(new Date(row.sealed_at).toISOString(), got.sealed_at, 'the stored time is the sealed one');
  assert.equal(sealV21NoCall({ day: DAY_D, closes_read: 96, sealed_at: new Date(got.sealed_at) }).seal, got.seal);
});

test('a day has one receipt: the same claim again gets it back, even once the window has closed', async () => {
  const first = await claim(DAY_D, END_D + 2 * HOUR);
  const again = await claim(DAY_D, END_D + 5 * HOUR);
  assert.deepEqual(again, { ...first, existing: true });
  const late = await claim(DAY_D, END_D + 3 * DAY);
  assert.deepEqual(late, { ...first, existing: true }, 'the receipt held is the answer, whenever it is asked for');
  assert.equal(pool.v21Receipts.length, 1);
});

test('two claims for one day at once get one seal between them', async () => {
  const [a, b] = await Promise.all([claim(DAY_D, END_D + 2 * HOUR), claim(DAY_D, END_D + 2 * HOUR)]);
  assert.equal(a.seal, b.seal);
  assert.equal(pool.v21Receipts.length, 1);
  assert.deepEqual([a.existing, b.existing].sort(), [false, true]);
});

// ── the window ───────────────────────────────────────────────────────────────

test('the claim opens once no flip of the day can still be sealed, and closes a day after the day ended', async () => {
  for (const [now, error] of [
    [END_D - 1, 'too_early'],
    [END_D, 'too_early'],
    [END_D + HOUR, 'too_early'],
    [END_D + HOUR + 999, 'too_early'],
    [END_D + DAY + 1000, 'late'],
    [END_D + 9 * DAY, 'late'],
  ]) {
    assert.deepEqual(await claim(DAY_D, now), { day: DAY_D, error }, `at end ${now - END_D >= 0 ? '+' : ''}${now - END_D} ms`);
  }
  assert.equal(pool.v21Receipts.length, 0, 'nothing outside the window was sealed');
  const opens = await claim(DAY_D, END_D + HOUR + 1000);
  assert.equal(opens.sealed_at, '2026-12-06T01:00:01.000Z', 'the first second after the hour is in');
  const closes = await claim('2026-12-01', endOf('2026-12-01') + DAY + 999);
  assert.equal(closes.sealed_at, '2026-12-03T00:00:00.000Z', 'the last second of the next day is in');
});

test('there is no instant at which the day\'s last flip and its no-call are both sealed', async () => {
  const outcomes = [];
  for (const offset of [HOUR - 1000, HOUR, HOUR + 1, HOUR + 999, HOUR + 1000, HOUR + 5000]) {
    pool.v21Receipts.length = 0;
    const now = END_D + offset;
    // The flip of the close at 00:00 that ends the day: the last one the day has.
    const [f] = await receipts.sealFlips([flipAt(END_D)], { now });
    const n = await claim(DAY_D, now);
    const flipSealed = typeof f.seal === 'string';
    const daySealed = typeof n.seal === 'string';
    assert.ok(!(flipSealed && daySealed), `at end + ${offset} ms both were sealed`);
    outcomes.push([flipSealed, daySealed]);
  }
  assert.ok(outcomes.some(([f]) => f), 'a flip inside its hour is sealed');
  assert.ok(outcomes.some(([, d]) => d), 'and a no-call after it is');
});

test('a day holding a flip receipt is refused, and a flip is the day\'s its candle opened on', async () => {
  // The close at 00:00 ends the day: its flip is the day's.
  await receipts.sealFlips([flipAt(END_D)], { now: END_D + 20000 });
  assert.deepEqual(await claim(DAY_D, END_D + 2 * HOUR), { day: DAY_D, error: 'day_has_calls', calls: 1 });
  assert.equal(pool.v21Receipts.filter((r) => r.kind === 'no_call').length, 0, 'no seal for a day with a call');
  // The close at 00:15 is the next day's first: it leaves the day before alone.
  pool.v21Receipts.length = 0;
  await receipts.sealFlips([flipAt(END_D + CHECK)], { now: END_D + CHECK + 20000 });
  assert.equal(typeof (await claim(DAY_D, END_D + 2 * HOUR)).seal, 'string');
  assert.deepEqual(await claim('2026-12-06', endOf('2026-12-06') + 2 * HOUR),
    { day: '2026-12-06', error: 'day_has_calls', calls: 1 });
});

test('a count that cannot be read is not zero: nothing is sealed on it', async () => {
  const real = pool.execute.bind(pool);
  for (const [answer, name] of [
    [() => { throw Object.assign(new Error('gone'), { name: 'StoreDown' }); }, 'StoreDown'],
    [() => [[{ n: 'x' }], []], 'UnreadableCount'],
    [() => [[], []], 'UnreadableCount'],
  ]) {
    pool.execute = async (sql, params) => (/COUNT\(\*\)/.test(sql) ? answer() : real(sql, params));
    try {
      await assert.rejects(claim(DAY_D, END_D + 2 * HOUR), { name });
    } finally {
      pool.execute = real;
    }
  }
  assert.equal(pool.v21Receipts.length, 0);
});

// ── the route ────────────────────────────────────────────────────────────────

test('a claim read wrong is 400 and seals nothing, and says which field', async () => {
  on();
  for (const [body, field] of [
    [[], 'claim'],
    [{ day: '2026-13-01', closes_read: 96 }, 'day'],
    [{ day: '2026-02-30', closes_read: 96 }, 'day'],
    [{ day: '2026-12-5', closes_read: 96 }, 'day'],
    [{ day: 20261205, closes_read: 96 }, 'day'],
    [{ closes_read: 96 }, 'day'],
    [{ day: dayAgo(1), closes_read: 95 }, 'closes_read'],
    [{ day: dayAgo(1), closes_read: '96' }, 'closes_read'],
    [{ day: dayAgo(1), closes_read: 96.0001 }, 'closes_read'],
    [{ day: dayAgo(1) }, 'closes_read'],
  ]) {
    const r = await claimRoute(body);
    assert.equal(r.status, 400, JSON.stringify(body));
    assert.deepEqual(r.data, { error: 'bad_request', field, index: null }, JSON.stringify(body));
  }
  assert.equal(pool.v21Receipts.length, 0);
});

test('the route is the bot\'s, and answers what the window says', async () => {
  on();
  const day = dayAgo(1);
  const denied = await claimRoute({ day, closes_read: 96 }, {});
  assert.ok(denied.status === 401 || denied.status === 403, `no secret: ${denied.status}`);
  assert.equal(pool.v21Receipts.length, 0, 'no secret, no seal');
  const before = Date.now();
  const r = await claimRoute({ day, closes_read: 96 });
  const after = Date.now();
  assert.equal(r.status, 200);
  assert.equal(r.data.ok, true);
  // Yesterday is open from 01:00 UTC today: before that, it is too early. Each
  // arm is checked against the instant the request was made in.
  const sinceEnd = [before, after].map((t) => Math.floor(t / 1000) * 1000 - endOf(day));
  if (sinceEnd[0] > HOUR) {
    assert.equal(r.data.claim.key, 'nocall:' + day);
    assert.equal(r.data.claim.existing, false);
  } else if (sinceEnd[1] <= HOUR) {
    assert.deepEqual(r.data.claim, { day, error: 'too_early' });
  }
});

// ── the list ─────────────────────────────────────────────────────────────────

test('a sealed day reads "no call", and everyone gets its payload', async () => {
  on();
  const day = dayAgo(2);
  const sealed = await claim(day, endOf(day) + HOUR + 1000);
  const view = (await call('GET', '/api/v21/receipts?days=5')).data;
  model.readView(view);
  const d = view.days.find((x) => x.day === day);
  assert.equal(d.state, 'no_call');
  assert.equal(d.calls, 0);
  assert.deepEqual(d.receipts, []);
  assert.deepEqual(d.no_call, {
    key: 'nocall:' + day, kind: 'v21_no_call', day, closes_read: 96, seal: sealed.seal,
    seal_payload: pool.v21Receipts[0].seal_payload, sealed_at: sealed.sealed_at, locked: false,
  });
  for (const other of view.days.filter((x) => x.day !== day)) assert.equal(other.no_call, null, other.day);
  const html = model.viewHtml(view);
  assert.match(html, /No call\. v2\.1 read every market it announces at all 96 of the day’s closes and announced no flip, and that claim is sealed\./);
  assert.ok(html.includes('href="/call/' + encodeURIComponent('nocall:' + day) + '"'), 'the day links its receipt');
  assert.ok(html.includes(sealed.seal.slice(0, 16)), 'and prints its seal');
});

test('a day over with nothing sealed is pending while a no-call can be sealed, and no record after', async () => {
  on();
  const view = (await call('GET', '/api/v21/receipts?days=5')).data;
  model.readView(view);
  const asOf = Date.parse(view.as_of);
  for (const d of view.days) {
    if (d.day === view.today) {
      assert.equal(d.state, 'open');
      continue;
    }
    // A day's no-call can be sealed until a day after it ended, judged on
    // the whole second its seal would carry.
    assert.equal(d.state, Math.floor(asOf / 1000) * 1000 - endOf(d.day) <= DAY ? 'pending' : 'no_record', d.day);
  }
  assert.equal(view.days[1].state, 'pending', 'yesterday is pending all of today');
  assert.equal(view.days[4].state, 'no_record', 'four days ago is long past its window');
  const html = model.viewHtml(view);
  assert.match(html, /Over, and nothing is sealed for it yet\. A day without a call is sealed the next day, from an hour after it ends, once no flip of it can still be sealed\./);
  assert.match(html, /No record: neither a call nor a “no call” was sealed for this day, so nothing is claimed about it\./);
});

test('the list and the claim read one clock: a day is pending exactly until a claim for it is late', async () => {
  const reached = { sealed: 0, late: 0 };
  for (const offset of [DAY - 1000, DAY - 1, DAY, DAY + 1, DAY + 500, DAY + 999, DAY + 1000, DAY + 1001, DAY + 5000]) {
    pool.v21Receipts.length = 0;
    const now = END_D + offset;
    const listed = (await receipts.daysView({ days: 3, now })).days.find((x) => x.day === DAY_D);
    const answer = await claim(DAY_D, now);
    const late = answer.error === 'late';
    assert.equal(listed.state, late ? 'no_record' : 'pending',
      `at end + ${offset} ms the list said ${listed.state} and the claim was ${answer.error || 'sealed'}`);
    if (late) {
      reached.late += 1;
      continue;
    }
    assert.equal(typeof answer.seal, 'string', `at end + ${offset} ms a claim that is not late is sealed`);
    reached.sealed += 1;
    const after = (await receipts.daysView({ days: 3, now })).days.find((x) => x.day === DAY_D);
    assert.equal(after.state, 'no_call', `the no-call sealed at end + ${offset} ms is the day's answer`);
  }
  assert.ok(reached.sealed > 0 && reached.late > 0, `both arms reached: ${JSON.stringify(reached)}`);
});

test('a day whose records disagree is contradicted, and shows everything it holds', async () => {
  on();
  const day = dayAgo(3);
  await claim(day, endOf(day) + 2 * HOUR);
  // A flip of the same day, written as if it had been sealed in its hour:
  // the website never seals both, so this is a store that was changed.
  const close = endOf(day) - 4 * CHECK;
  await receipts.sealFlips([flipAt(close)], { now: close + 20000 });
  let view = (await call('GET', '/api/v21/receipts?days=5')).data;
  model.readView(view);
  let d = view.days.find((x) => x.day === day);
  assert.equal(d.state, 'contradicted');
  assert.equal(d.calls, 1);
  assert.equal(d.receipts.length, 1, 'the flip is listed');
  assert.equal(d.no_call.key, 'nocall:' + day, 'and so is the no-call');
  assert.match(model.viewHtml(view), /The records disagree: a “no call” is sealed for this day, and so are the calls below\. Neither is taken as the day’s answer\./);
  assert.ok(model.viewHtml(view).includes('class="rc-day tone-warn" data-day="' + day + '"'), 'drawn in the warning colour');

  // A no-call sealed before the day's last flip could no longer be: written
  // straight into the store, as the claim never would.
  pool.v21Receipts.length = 0;
  const early = new Date(endOf(day) + 10 * 60 * 1000);
  const { seal, seal_payload: payload } = sealV21NoCall({ day, closes_read: 96, sealed_at: early });
  await pool.execute("INSERT INTO v21_receipts (receipt_key, kind, day, seal, seal_payload, sealed_at) VALUES (?, 'no_call', ?, ?, ?, ?)",
    ['nocall:' + day, day, seal, payload, early]);
  view = (await call('GET', '/api/v21/receipts?days=5')).data;
  model.readView(view);
  d = view.days.find((x) => x.day === day);
  assert.equal(d.state, 'contradicted');
  assert.equal(d.calls, 0);
  assert.match(model.viewHtml(view), /The records disagree: this day’s “no call” was sealed outside the hours one is sealed in, so it is not taken as the day’s answer\./);
});

test('the page model refuses a day whose no-call it cannot read', () => {
  const noCall = (over) => ({
    key: 'nocall:2026-12-05', kind: 'v21_no_call', day: '2026-12-05', closes_read: 96, seal: 'a'.repeat(64),
    seal_payload: '{}', sealed_at: '2026-12-06T01:00:01.000Z', locked: false, ...over,
  });
  const day = (over) => ({ day: '2026-12-05', state: 'no_call', calls: 0, receipts: [], no_call: noCall({}), ...over });
  const doc = (days) => ({ as_of: '2026-12-07T12:00:00.000Z', today: '2026-12-07', member: false,
    days: [{ day: '2026-12-07', state: 'open', calls: 0, receipts: [], no_call: null }, ...days] });
  assert.doesNotThrow(() => model.readView(doc([day({})])));
  for (const [bad, why] of [
    [day({ no_call: null }), 'no_call without its receipt'],
    [day({ state: 'calls', calls: 0 }), 'a no-call on a day that is not one'],
    [day({ state: 'pending' }), 'pending holds no receipt'],
    [day({ state: 'no_record' }), 'no record holds no receipt'],
    [day({ no_call: undefined }), 'the field is always sent'],
    [day({ no_call: noCall({ closes_read: 95 }) }), 'every close or none'],
    [day({ no_call: noCall({ key: 'nocall:2026-12-04' }) }), 'another day\'s key'],
    [day({ no_call: noCall({ day: '2026-12-04' }) }), 'another day'],
    [day({ no_call: noCall({ locked: true, seal_payload: null }) }), 'nothing in it is locked'],
    [day({ no_call: noCall({ seal: 'xyz' }) }), 'a seal is 64 hex'],
    [day({ no_call: noCall({ sealed_at: 'yesterday' }) }), 'a time'],
    [day({ no_call: noCall({ kind: 'v21_flip' }) }), 'a no-call is one'],
    [day({ state: 'pending', no_call: null, receipts: [{}], calls: 1 }), 'pending holds no flip'],
    [{ day: '2026-12-07', state: 'pending', calls: 0, receipts: [], no_call: null }, 'today is open, not pending'],
  ]) {
    assert.throws(() => model.readView(doc([bad])), /v2\.1 receipts unreadable/, why);
  }
  assert.doesNotThrow(() => model.readView(doc([day({ state: 'pending', no_call: null })])));
  assert.doesNotThrow(() => model.readView({ ...doc([]), days: [{ day: '2026-12-07', state: 'contradicted', calls: 0, receipts: [],
    no_call: noCall({ key: 'nocall:2026-12-07', day: '2026-12-07' }) }] }), 'today can disagree with itself');
});

// ── one receipt ──────────────────────────────────────────────────────────────

test('GET /api/call/nocall:<day> serves it to everyone, with what it proves and what it does not', async () => {
  on();
  const day = dayAgo(2);
  const sealed = await claim(day, endOf(day) + HOUR + 1000);
  const visitor = await call('GET', '/api/call/nocall:' + day);
  assert.equal(visitor.status, 200);
  const b = visitor.data;
  assert.equal(b.kind, 'v21_no_call');
  assert.equal(b.seal, sealed.seal);
  assert.equal(b.locked, false);
  assert.equal(b.closes_read, 96);
  assert.equal(crypto.createHash('sha256').update(b.seal_payload, 'utf8').digest('hex'), b.seal, 'anyone can check it');
  assert.match(b.proves, /read every market it announces at all 96 of the day's 15m closes/);
  assert.match(b.does_not_prove, /^that no market moved\./);
  assert.match(b.verify, /sha256 over the UTF-8 bytes of seal_payload/);
  const member = await call('GET', '/api/call/nocall:' + day, { token: MEMBER });
  assert.deepEqual(member.data, b, 'nothing in it is a member\'s');
  const none = await call('GET', '/api/call/nocall:2001-01-01');
  assert.equal(none.status, 404);
  assert.deepEqual(none.data, { error: 'No sealed v2.1 no-call for that day.' });
  assert.equal((await call('GET', '/api/call/nocall:2026-1-1')).status, 400);
  assert.equal((await call('GET', '/api/call/v21:' + sealed.seal)).status, 404, 'a no-call is not a flip');
});

test('the seal is a leaf of the day it was sealed on, the day after the one it names', async () => {
  const sealed = await claim(DAY_D, END_D + 2 * HOUR);
  assert.ok((await sealRoots.sealsForDay('2026-12-06')).includes(sealed.seal));
  assert.ok(!(await sealRoots.sealsForDay(DAY_D)).includes(sealed.seal));
});

// ── the bot's side of the wire ───────────────────────────────────────────────

test('the claim the bot\'s own code makes is read as sent, and the bot waits as long as the website does', async () => {
  const wire = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures', 'v21_receipts_wire.json'), 'utf8'));
  const asked = wire.no_call_request;
  assert.deepEqual(Object.keys(asked).sort(), ['closes_read', 'day']);
  const got = await receipts.claimNoCall(asked, { now: endOf(asked.day) + HOUR + 1000 });
  assert.equal(got.key, 'nocall:' + asked.day);
  assert.equal(wire.no_call_opens_after_ms, receipts.MAX_SEAL_LAG_MS,
    'the bot claims a day an hour after it ends because that is when this site opens the claim');
});

test('the per-receipt page draws a no-call as one, and both pages load the model that reads it', () => {
  const callHtml = fs.readFileSync(path.join(__dirname, '..', 'public', 'call.html'), 'utf8');
  const listHtml = fs.readFileSync(path.join(__dirname, '..', 'public', 'v21-receipts.html'), 'utf8');
  assert.match(callHtml, /p && p\.kind === 'v21_no_call'/);
  assert.ok(callHtml.indexOf("p.kind === 'v21_no_call'") < callHtml.indexOf("p.kind === 'duel_round' || p.kind === 'duel_pick'"),
    'drawn before the generic branch could take it');
  for (const html of [callHtml, listHtml]) {
    assert.match(html, /<script src="\/js\/v21-receipts-model\.js\?v=2"><\/script>/);
  }
  assert.match(listHtml, /\.tone-warn \.rc-day-line \{ color: var\(--warn\); \}/);
});

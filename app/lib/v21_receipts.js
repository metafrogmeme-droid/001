'use strict';
/**
 * v2.1 receipts: each flip the bot announces, sealed before it is sent
 * (Provable Calls v12, lib/callseal.js), with how its delivery went.
 *
 * The bot asks for the seals after a flip is on its flip record and before
 * the message leaves (POST /api/bot/sync/v21/seal), prints each seal in the
 * message, and reports afterwards how many chats it sent the message to and
 * Telegram's own timestamp on each message that landed
 * (POST /api/bot/sync/v21/delivered). The public view lists the receipts of
 * the last days, newest first (GET /api/v21/receipts).
 *
 * One flip, one seal. A receipt is keyed by market and signal bar, so a
 * request that repeats a flip gets the first receipt back, and a request
 * that names the same market and bar with anything else different gets
 * `conflict` and no seal: a second seal for one flip is what cherry-picking
 * would need.
 *
 * A flip is sealed within an hour of its close or not at all (`late`). Its
 * receipt is listed under the day of its close and is a leaf of the root of
 * the day it was sealed, so every flip of a day is in that day's root or the
 * next one's, and a flip slipped into a day after the next day's root was
 * mirrored would carry its own late seal time.
 *
 * Three answers about delivery, never two: reported (delivered, or not
 * delivered and why), and not reported. The first report is the one kept.
 *
 * A day on which v2.1 announced nothing gets a receipt too (Provable Calls
 * v13, POST /api/bot/sync/v21/no-call). The bot claims it once the day is
 * over and only when it read every market it announces at all 96 of the
 * day's closes and found each on one side throughout. The website seals the
 * claim once no flip of the day can still be sealed (an hour after the day's
 * last close) and before the next day ends, or not at all, and refuses it
 * for a day that holds a flip receipt. A day then reads as calls, no call,
 * pending (over, nothing sealed yet, a no-call can still be), or no record,
 * and a day whose records disagree says so rather than showing either alone.
 *
 * The side, the levels and the nonce are a member's (lib/signal_access.js):
 * a visitor gets the market, the close, the seal and the delivery. Nothing
 * here carries an amount, a size or a chat.
 */

const crypto = require('crypto');
const { pool } = require('../db');
const { canonicalV21FlipPayload, sealV21Flip, sealV21NoCall } = require('./callseal');

const MINUTE_MS = 60 * 1000;
const CHECK_MS = 15 * MINUTE_MS;
const DAY_MS = 24 * 60 * MINUTE_MS;
/** The most flips one seal request may carry. */
const MAX_FLIPS = 50;
/** The most receipt keys one delivery report may carry. */
const MAX_KEYS = 50;
/** The most chats one delivery report may name a time for. */
const MAX_RECIPIENTS = 100000;
const DEFAULT_DAYS = 7;
const MAX_DAYS = 31;
/** A flip is sealed within this long after its close, or not at all. */
const MAX_SEAL_LAG_MS = 60 * MINUTE_MS;
/** How far past this site's clock a close may lie: two clocks differ by seconds, never by a close. */
const MAX_CLOCK_AHEAD_MS = 2 * MINUTE_MS;
/** Every 15m close of a UTC day: the close at 00:00 ends the day before. */
const CLOSES_PER_DAY = DAY_MS / CHECK_MS;
/**
 * A no-call is sealed after the day's last flip could still be sealed
 * (MAX_SEAL_LAG_MS past the day's last close) and no later than a day after
 * the day ended, or not at all.
 */
const MAX_CLAIM_LAG_MS = DAY_MS;

const SIDES = new Set(['long', 'short']);
const TIERS = new Set(['crypto', 'non_crypto']);
const SYMBOL_RE = /^[A-Z0-9]{1,24}USDT$/;
const BASE_RE = /^[A-Z0-9]{1,24}$/;
const PRICE_RE = /^-?\d{1,30}(\.\d{1,30})?$/;
const FLIP_KEY_RE = /^v21:[0-9a-f]{64}$/;
const NO_CALL_KEY_RE = /^nocall:\d{4}-\d{2}-\d{2}$/;
const DAY_RE = /^\d{4}-\d{2}-\d{2}$/;

const COLUMNS = 'receipt_key, kind, day, symbol, base, tier, bar_ts, close_ms, seal, seal_payload, sealed_at, '
  + 'delivery_reported_at, recipients, delivered, unclocked, failed, first_delivered_s, last_delivered_s';

const SQL = Object.freeze({
  byKey: `SELECT ${COLUMNS} FROM v21_receipts WHERE receipt_key = ?`,
  byFlip: `SELECT ${COLUMNS} FROM v21_receipts WHERE kind = 'flip' AND symbol = ? AND bar_ts = ?`,
  byDays: `SELECT ${COLUMNS} FROM v21_receipts WHERE day >= ? AND day <= ?`,
  flipsOnDay: "SELECT COUNT(*) AS n FROM v21_receipts WHERE kind = 'flip' AND day = ?",
  delivered: 'UPDATE v21_receipts SET delivery_reported_at = ?, recipients = ?, delivered = ?, unclocked = ?, '
    + 'failed = ?, first_delivered_s = ?, last_delivered_s = ? '
    + "WHERE receipt_key = ? AND kind = 'flip' AND delivery_reported_at IS NULL",
});

/** A request the bot made wrong: 400, never a seal. `field` names what. */
class ReceiptInputError extends Error {
  constructor(field, index) {
    super('bad ' + field);
    this.name = 'ReceiptInputError';
    this.field = field;
    this.index = index === undefined ? null : index;
  }
}

const dayOf = (ms) => new Date(ms).toISOString().slice(0, 10);

/**
 * The UTC day a 15m close belongs to: the day its candle opened. The close
 * at 00:00 ends the day before, so every day has 96 closes.
 */
function dayOfClose(closeMs) {
  return dayOf(closeMs - CHECK_MS);
}

/** A whole second, so the stored time and the sealed one are the same instant. */
function wholeSecond(ms) {
  return new Date(Math.floor(ms / 1000) * 1000);
}

function isMs(x) {
  return Number.isSafeInteger(x) && x > 0;
}

function priceOrNull(x) {
  if (x === null) return { ok: true, value: null };
  if (typeof x === 'string' && PRICE_RE.test(x)) return { ok: true, value: x };
  return { ok: false };
}

/** One flip as the bot sends it, or null when any field is not what a flip holds. */
function readFlip(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const { symbol, base, tier, from_side: fromSide, side, bar_ts: barTs, as_of_ms: asOfMs } = raw;
  if (typeof symbol !== 'string' || !SYMBOL_RE.test(symbol)) return null;
  if (typeof base !== 'string' || !BASE_RE.test(base)) return null;
  if (!TIERS.has(tier) || !SIDES.has(side) || !SIDES.has(fromSide) || side === fromSide) return null;
  if (!isMs(barTs) || !isMs(asOfMs) || asOfMs % CHECK_MS !== 0 || barTs >= asOfMs) return null;
  const levels = {};
  for (const k of ['close', 'stop_ref', 'take_profit_ref']) {
    const p = priceOrNull(Object.prototype.hasOwnProperty.call(raw, k) ? raw[k] : undefined);
    if (!p.ok) return null;
    levels[k] = p.value;
  }
  return { symbol, base, tier, from_side: fromSide, side, bar_ts: barTs, as_of_ms: asOfMs, ...levels };
}

function readFlips(flips) {
  if (!Array.isArray(flips) || flips.length < 1 || flips.length > MAX_FLIPS) {
    throw new ReceiptInputError('flips');
  }
  const seen = new Set();
  return flips.map((raw, i) => {
    const f = readFlip(raw);
    if (!f) throw new ReceiptInputError('flip', i);
    const id = f.symbol + '@' + f.bar_ts;
    if (seen.has(id)) throw new ReceiptInputError('duplicate_flip', i);
    seen.add(id);
    return f;
  });
}

function iso(x) {
  if (x == null) return null;
  const t = new Date(x).getTime();
  return Number.isFinite(t) ? new Date(t).toISOString() : null;
}

/**
 * What a held receipt says about the flip asked for: the same flip (the
 * canonical payload rebuilt with the held nonce and time is the held one,
 * byte for byte) or a conflict.
 */
function answerFor(f, row) {
  let held = null;
  try { held = JSON.parse(row.seal_payload); } catch (e) { held = null; }
  const same = held && typeof held.nonce === 'string' && typeof held.sealed_at === 'string'
    && canonicalV21FlipPayload({ ...f, nonce: held.nonce, sealed_at: held.sealed_at }) === row.seal_payload;
  if (!same) return { symbol: f.symbol, bar_ts: f.bar_ts, error: 'conflict' };
  return { symbol: f.symbol, bar_ts: f.bar_ts, key: row.receipt_key, seal: row.seal,
    sealed_at: iso(row.sealed_at), existing: true };
}

async function heldFlip(f) {
  const [rows] = await pool.execute(SQL.byFlip, [f.symbol, f.bar_ts]);
  return rows[0] || null;
}

async function sealOne(f, now) {
  const held = await heldFlip(f);
  if (held) return answerFor(f, held);
  if (now - f.as_of_ms > MAX_SEAL_LAG_MS) return { symbol: f.symbol, bar_ts: f.bar_ts, error: 'late' };
  const sealedAt = wholeSecond(now);
  const nonce = crypto.randomBytes(16).toString('hex');
  const { seal, seal_payload: payload } = sealV21Flip({ ...f, nonce, sealed_at: sealedAt });
  const key = 'v21:' + seal;
  try {
    await pool.execute('INSERT INTO v21_receipts (receipt_key, kind, day, symbol, base, tier, bar_ts, close_ms, '
      + "seal, seal_payload, sealed_at) VALUES (?, 'flip', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
    [key, dayOfClose(f.as_of_ms), f.symbol, f.base, f.tier, f.bar_ts, f.as_of_ms, seal, payload, sealedAt]);
  } catch (err) {
    // Two requests for the same flip at once: the index kept one, and that
    // one is the receipt.
    if (err && err.code === 'ER_DUP_ENTRY') {
      const again = await heldFlip(f);
      if (again) return answerFor(f, again);
    }
    throw err;
  }
  return { symbol: f.symbol, bar_ts: f.bar_ts, key, seal, sealed_at: sealedAt.toISOString(), existing: false };
}

/**
 * Seal each flip, in order. Every flip is read before any is sealed, so a
 * request with one bad flip seals none (ReceiptInputError), and a close that
 * has not happened yet is a bad flip. Each answer is a receipt
 * `{symbol, bar_ts, key, seal, sealed_at, existing}` or
 * `{symbol, bar_ts, error}`: `conflict`, or `late` for a flip more than an
 * hour past its close that holds no receipt.
 */
async function sealFlips(flips, { now = Date.now() } = {}) {
  const read = readFlips(flips);
  read.forEach((f, i) => {
    if (f.as_of_ms > now + MAX_CLOCK_AHEAD_MS) throw new ReceiptInputError('as_of_ms', i);
  });
  const out = [];
  for (const f of read) out.push(await sealOne(f, now));
  return out;
}

function count(x, max) {
  return Number.isSafeInteger(x) && x >= 0 && x <= max;
}

/**
 * One delivery report as the bot sends it: the receipts of one message, how
 * many chats it went to, Telegram's timestamp (epoch seconds) for each that
 * landed with one, how many landed without a readable one, and how many
 * failed. The three add up to the chats.
 */
function readReport(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) throw new ReceiptInputError('report');
  const keys = raw.keys;
  if (!Array.isArray(keys) || keys.length < 1 || keys.length > MAX_KEYS
      || !keys.every((k) => typeof k === 'string' && FLIP_KEY_RE.test(k))
      || new Set(keys).size !== keys.length) {
    throw new ReceiptInputError('keys');
  }
  const { recipients, unclocked, failed } = raw;
  const times = raw.delivered_s;
  if (!count(recipients, MAX_RECIPIENTS)) throw new ReceiptInputError('recipients');
  if (!Array.isArray(times) || !times.every((s) => Number.isSafeInteger(s) && s > 0)) {
    throw new ReceiptInputError('delivered_s');
  }
  if (!count(unclocked, MAX_RECIPIENTS) || !count(failed, MAX_RECIPIENTS)) throw new ReceiptInputError('counts');
  if (times.length + unclocked + failed !== recipients) throw new ReceiptInputError('sum');
  return { keys, recipients, times, unclocked, failed };
}

/**
 * Put one delivery report on its receipts. The first report for a receipt
 * is the one kept: `recorded` are the receipts it landed on, `already` those
 * that had one, `unknown` keys that name no flip receipt.
 */
async function recordDelivery(raw, { now = Date.now() } = {}) {
  const r = readReport(raw);
  const first = r.times.length ? Math.min(...r.times) : null;
  const last = r.times.length ? Math.max(...r.times) : null;
  const out = { recorded: [], already: [], unknown: [] };
  for (const key of r.keys) {
    const [rows] = await pool.execute(SQL.byKey, [key]);
    const row = rows[0];
    if (!row || row.kind !== 'flip') { out.unknown.push(key); continue; }
    const [res] = await pool.execute(SQL.delivered, [new Date(now), r.recipients, r.times.length + r.unclocked,
      r.unclocked, r.failed, first, last, key]);
    (res && res.affectedRows === 1 ? out.recorded : out.already).push(key);
  }
  return out;
}

function intOrNull(x) {
  if (x == null) return null;
  const n = Number(x);
  return Number.isSafeInteger(n) ? n : NaN;
}

/**
 * What a receipt says about delivery, read from its row:
 * `not_reported`; `not_delivered` with `no_recipients` (no chat was
 * watching) or `send_failed`; or `delivered` with the seconds from the seal
 * to Telegram's first and last timestamp (null when none could be read),
 * `partial` when a chat it was sent to did not get it, and `unclocked` when
 * a chat got it without a readable timestamp. A row that holds a report this
 * cannot read is `unreadable`, never a delivery.
 */
function deliveryOf(row) {
  if (row.delivery_reported_at == null) return { state: 'not_reported' };
  const recipients = intOrNull(row.recipients);
  const delivered = intOrNull(row.delivered);
  const unclocked = intOrNull(row.unclocked);
  const failed = intOrNull(row.failed);
  const firstS = intOrNull(row.first_delivered_s);
  const lastS = intOrNull(row.last_delivered_s);
  const sealedMs = new Date(row.sealed_at).getTime();
  const whole = [recipients, delivered, unclocked, failed].every((n) => Number.isSafeInteger(n));
  if (!whole || Number.isNaN(firstS) || Number.isNaN(lastS) || !Number.isFinite(sealedMs)
      || delivered + failed !== recipients || unclocked > delivered
      || (firstS === null) !== (lastS === null) || (firstS === null) !== (delivered === unclocked)) {
    return { state: 'unreadable' };
  }
  if (recipients === 0) return { state: 'not_delivered', reason: 'no_recipients' };
  if (delivered === 0) return { state: 'not_delivered', reason: 'send_failed' };
  const sealedS = Math.floor(sealedMs / 1000);
  return {
    state: 'delivered',
    first_after_s: firstS === null ? null : firstS - sealedS,
    last_after_s: lastS === null ? null : lastS - sealedS,
    partial: failed > 0,
    unclocked: unclocked > 0,
  };
}

/** A UTC day written as YYYY-MM-DD that names a real date, or null. */
function readDay(raw) {
  if (typeof raw !== 'string' || !DAY_RE.test(raw)) return null;
  const t = Date.parse(raw + 'T00:00:00.000Z');
  return Number.isFinite(t) && dayOf(t) === raw ? raw : null;
}

async function heldNoCall(key) {
  const [rows] = await pool.execute(SQL.byKey, [key]);
  const row = rows[0];
  return row && row.kind === 'no_call' ? row : null;
}

function noCallAnswer(row) {
  return { day: row.day, key: row.receipt_key, seal: row.seal, sealed_at: iso(row.sealed_at), existing: true };
}

/** The instant a UTC day ends: its last close, the 00:00 that starts the next day. */
function endOfDay(day) {
  return Date.parse(day + 'T00:00:00.000Z') + DAY_MS;
}

/**
 * Whether a no-call sealed at `atMs` was sealed in its day's window: after
 * the last flip of the day could still be sealed, and before a day had
 * passed. `atMs` is the whole second the seal carries, so the claim and
 * every later reading of it judge the same instant.
 */
function inClaimWindow(atMs, day) {
  const after = atMs - endOfDay(day);
  return Number.isFinite(after) && after > MAX_SEAL_LAG_MS && after <= MAX_CLAIM_LAG_MS;
}

/**
 * Whether a no-call for `day` asked for at `nowMs` is too late to be sealed.
 * Judged on the whole second the seal would carry: the claim and the list
 * both ask this, so a day listed as pending is one a claim would still seal.
 */
function claimLate(nowMs, day) {
  return wholeSecond(nowMs).getTime() - endOfDay(day) > MAX_CLAIM_LAG_MS;
}

/**
 * Seal "no call" for one UTC day, `{day, closes_read}` as the bot sends it.
 * The bot claims a day only when it read every market it announces at all
 * of the day's closes, so `closes_read` is 96 or the request is read wrong.
 * The claim must come once no flip of the day can still be sealed (a flip is
 * sealed within MAX_SEAL_LAG_MS of its close, and the day's last close is
 * its end) and before a day has passed, and no flip receipt may be held for
 * the day. The answer is the receipt `{day, key, seal, sealed_at, existing}`
 * (the same one again for a day already sealed) or `{day, error}`:
 * `too_early`, `late`, or `day_has_calls` with `calls`, the flips the day
 * holds.
 */
async function claimNoCall(raw, { now = Date.now() } = {}) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) throw new ReceiptInputError('claim');
  const day = readDay(raw.day);
  if (day === null) throw new ReceiptInputError('day');
  if (raw.closes_read !== CLOSES_PER_DAY) throw new ReceiptInputError('closes_read');
  const key = 'nocall:' + day;
  const held = await heldNoCall(key);
  if (held) return noCallAnswer(held);
  const sealedAt = wholeSecond(now);
  if (!inClaimWindow(sealedAt.getTime(), day)) {
    return { day, error: claimLate(now, day) ? 'late' : 'too_early' };
  }
  const [counted] = await pool.execute(SQL.flipsOnDay, [day]);
  const calls = Number(counted[0] && counted[0].n);
  if (!Number.isSafeInteger(calls) || calls < 0) {
    // A count that cannot be read is not zero: nothing is sealed on it.
    throw Object.assign(new Error('flip count unreadable'), { name: 'UnreadableCount' });
  }
  if (calls > 0) return { day, error: 'day_has_calls', calls };
  const { seal, seal_payload: payload } = sealV21NoCall({ day, closes_read: CLOSES_PER_DAY, sealed_at: sealedAt });
  try {
    await pool.execute("INSERT INTO v21_receipts (receipt_key, kind, day, seal, seal_payload, sealed_at) "
      + "VALUES (?, 'no_call', ?, ?, ?, ?)", [key, day, seal, payload, sealedAt]);
  } catch (err) {
    // Two claims for one day at once: the index kept one, and that one is the receipt.
    if (err && err.code === 'ER_DUP_ENTRY') {
      const again = await heldNoCall(key);
      if (again) return noCallAnswer(again);
    }
    throw err;
  }
  return { day, key, seal, sealed_at: sealedAt.toISOString(), existing: false };
}

/**
 * One no-call receipt. Nothing in it is a member's, so everyone gets the
 * payload. `closes_read` is read from the payload, null when it cannot be.
 */
function noCallReceiptOf(row) {
  let closesRead = null;
  try { closesRead = JSON.parse(row.seal_payload).closes_read; } catch (e) { closesRead = null; }
  return {
    key: row.receipt_key,
    kind: 'v21_no_call',
    day: row.day,
    closes_read: Number.isSafeInteger(closesRead) ? closesRead : null,
    seal: row.seal,
    seal_payload: row.seal_payload,
    sealed_at: iso(row.sealed_at),
    locked: false,
  };
}

/** One flip receipt as `member` (signed in) or a visitor sees it. */
function flipReceiptOf(row, member) {
  return {
    key: row.receipt_key,
    kind: 'v21_flip',
    symbol: row.symbol,
    base: row.base,
    tier: row.tier,
    close_at: iso(Number(row.close_ms)),
    seal: row.seal,
    seal_payload: member === true ? row.seal_payload : null,
    sealed_at: iso(row.sealed_at),
    locked: member !== true,
    delivery: deliveryOf(row),
  };
}

/** Newest close first, then the market's name: one order for every reader. */
function byCloseThenSymbol(a, b) {
  return Number(b.close_ms) - Number(a.close_ms) || String(a.symbol).localeCompare(String(b.symbol));
}

function readDays(raw) {
  if (raw === undefined || raw === null || raw === '') return DEFAULT_DAYS;
  const s = String(raw);
  if (!/^\d{1,2}$/.test(s)) return null;
  const n = Number(s);
  return n >= 1 && n <= MAX_DAYS ? n : null;
}

/**
 * The receipts of the last `days` UTC days, today first.
 *
 * A day is `open` while it runs (its receipts are listed all the same:
 * each was sealed when it was announced), `calls` once it is over with at
 * least one flip sealed, `no_call` when a no-call was sealed for it,
 * `pending` while it is over with nothing sealed and a no-call can still be,
 * and `no_record` once that time has passed with nothing sealed. `no_record`
 * is not "no call": a day the bot did not read in full, or read with
 * receipts off, has no record either. A day holding a no-call and a flip, or
 * a no-call sealed outside its window, is `contradicted`, and everything it
 * holds is listed.
 */
async function daysView({ days = DEFAULT_DAYS, member = false, now = Date.now() } = {}) {
  const today = dayOf(now);
  const list = [];
  for (let i = 0; i < days; i += 1) list.push(dayOf(now - i * DAY_MS));
  const [rows] = await pool.execute(SQL.byDays, [list[list.length - 1], today]);
  const flipsByDay = new Map(list.map((d) => [d, []]));
  const noCallByDay = new Map();
  for (const row of rows) {
    if (!flipsByDay.has(row.day)) continue;
    if (row.kind === 'flip') flipsByDay.get(row.day).push(row);
    else if (row.kind === 'no_call') noCallByDay.set(row.day, row);
  }
  return {
    as_of: new Date(now).toISOString(),
    today,
    member: member === true,
    days: list.map((day) => {
      const flips = flipsByDay.get(day).sort(byCloseThenSymbol).map((row) => flipReceiptOf(row, member));
      const noCall = noCallByDay.has(day) ? noCallReceiptOf(noCallByDay.get(day)) : null;
      let state = 'no_record';
      if (noCall && (flips.length > 0 || !inClaimWindow(Date.parse(noCall.sealed_at), day))) state = 'contradicted';
      else if (day === today) state = 'open';
      else if (noCall) state = 'no_call';
      else if (flips.length) state = 'calls';
      else if (!claimLate(now, day)) state = 'pending';
      return { day, state, calls: flips.length, receipts: flips, no_call: noCall };
    }),
  };
}

const VERIFY = 'sha256 over the UTF-8 bytes of seal_payload, verbatim, is `seal`. The seal is a leaf in the '
  + 'Merkle root of the UTC day of `sealed_at` (see /api/roots).';

/**
 * GET /api/call/v21:<seal> and /api/call/nocall:<day> (routes/call.js
 * lookupCall): one receipt, shaped for the viewer, with its place in its
 * day's root.
 */
async function lookupReceipt(key, { member = false } = {}) {
  const noCall = NO_CALL_KEY_RE.test(key);
  if (!noCall && !FLIP_KEY_RE.test(key)) return { code: 400, body: { error: 'Invalid v2.1 receipt id' } };
  const [rows] = await pool.execute(SQL.byKey, [key]);
  const row = rows[0];
  if (!row || row.kind !== (noCall ? 'no_call' : 'flip')) {
    return { code: 404, body: { error: noCall ? 'No sealed v2.1 no-call for that day.' : 'No sealed v2.1 flip with that id.' } };
  }
  let anchor = null;
  try {
    anchor = await require('./seal_roots').anchorFor(row.seal, row.sealed_at);
  } catch (e) {
    anchor = null;
  }
  if (noCall) {
    return { code: 200, body: {
      ...noCallReceiptOf(row),
      anchor,
      proves: 'that once the day was over the bot claimed v2.1 announced no flip that day: it read every market it '
        + 'announces at all 96 of the day\'s 15m closes and found each on the side it held at the close before the '
        + 'day. And that this site held no flip receipt for the day when it sealed the claim, after the last flip of '
        + 'the day could have been sealed.',
      does_not_prove: 'that no market moved. It is the bot\'s claim about its own announcements, sealed so it '
        + 'cannot be changed or dropped later.',
      verify: VERIFY,
    } };
  }
  return { code: 200, body: {
    ...flipReceiptOf(row, member),
    anchor,
    ...(member === true ? {} : { note: 'The side and the levels of a v2.1 flip are shown to signed-in members.' }),
    proves: 'what v2.1 announced, and that it was sealed before the bot sent it to anyone: the message carried the seal.',
    does_not_prove: 'how the flip did, or that acting on it was right. A flip is information; it places no order.',
    verify: VERIFY,
  } };
}

module.exports = {
  CHECK_MS, MAX_FLIPS, MAX_KEYS, DEFAULT_DAYS, MAX_DAYS, MAX_SEAL_LAG_MS, CLOSES_PER_DAY, MAX_CLAIM_LAG_MS,
  SQL, FLIP_KEY_RE, NO_CALL_KEY_RE,
  ReceiptInputError, dayOfClose, wholeSecond, readFlip, readDay, readDays,
  sealFlips, recordDelivery, deliveryOf, claimNoCall, daysView, lookupReceipt,
};

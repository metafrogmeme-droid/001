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
 * The side, the levels and the nonce are a member's (lib/signal_access.js):
 * a visitor gets the market, the close, the seal and the delivery. Nothing
 * here carries an amount, a size or a chat.
 */

const crypto = require('crypto');
const { pool } = require('../db');
const { canonicalV21FlipPayload, sealV21Flip } = require('./callseal');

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

const SIDES = new Set(['long', 'short']);
const TIERS = new Set(['crypto', 'non_crypto']);
const SYMBOL_RE = /^[A-Z0-9]{1,24}USDT$/;
const BASE_RE = /^[A-Z0-9]{1,24}$/;
const PRICE_RE = /^-?\d{1,30}(\.\d{1,30})?$/;
const FLIP_KEY_RE = /^v21:[0-9a-f]{64}$/;

const COLUMNS = 'receipt_key, kind, day, symbol, base, tier, bar_ts, close_ms, seal, seal_payload, sealed_at, '
  + 'delivery_reported_at, recipients, delivered, unclocked, failed, first_delivered_s, last_delivered_s';

const SQL = Object.freeze({
  byKey: `SELECT ${COLUMNS} FROM v21_receipts WHERE receipt_key = ?`,
  byFlip: `SELECT ${COLUMNS} FROM v21_receipts WHERE kind = 'flip' AND symbol = ? AND bar_ts = ?`,
  byDays: `SELECT ${COLUMNS} FROM v21_receipts WHERE day >= ? AND day <= ?`,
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
 * least one flip sealed, and `no_record` when nothing was sealed for it.
 * `no_record` is not "no call": a day the bot did not read, or read with
 * receipts off, has no record either.
 */
async function daysView({ days = DEFAULT_DAYS, member = false, now = Date.now() } = {}) {
  const today = dayOf(now);
  const list = [];
  for (let i = 0; i < days; i += 1) list.push(dayOf(now - i * DAY_MS));
  const [rows] = await pool.execute(SQL.byDays, [list[list.length - 1], today]);
  const flipsByDay = new Map(list.map((d) => [d, []]));
  for (const row of rows) {
    if (row.kind === 'flip' && flipsByDay.has(row.day)) flipsByDay.get(row.day).push(row);
  }
  return {
    as_of: new Date(now).toISOString(),
    today,
    member: member === true,
    days: list.map((day) => {
      const flips = flipsByDay.get(day).sort(byCloseThenSymbol).map((row) => flipReceiptOf(row, member));
      let state = 'no_record';
      if (day === today) state = 'open';
      else if (flips.length) state = 'calls';
      return { day, state, calls: flips.length, receipts: flips };
    }),
  };
}

/**
 * GET /api/call/v21:<seal> (routes/call.js lookupCall): one receipt, shaped
 * for the viewer, with its place in its day's root.
 */
async function lookupReceipt(key, { member = false } = {}) {
  if (!FLIP_KEY_RE.test(key)) return { code: 400, body: { error: 'Invalid v2.1 receipt id' } };
  const [rows] = await pool.execute(SQL.byKey, [key]);
  const row = rows[0];
  if (!row || row.kind !== 'flip') {
    return { code: 404, body: { error: 'No sealed v2.1 flip with that id.' } };
  }
  let anchor = null;
  try {
    anchor = await require('./seal_roots').anchorFor(row.seal, row.sealed_at);
  } catch (e) {
    anchor = null;
  }
  return { code: 200, body: {
    ...flipReceiptOf(row, member),
    anchor,
    ...(member === true ? {} : { note: 'The side and the levels of a v2.1 flip are shown to signed-in members.' }),
    proves: 'what v2.1 announced, and that it was sealed before the bot sent it to anyone: the message carried the seal.',
    does_not_prove: 'how the flip did, or that acting on it was right. A flip is information; it places no order.',
    verify: 'sha256 over the UTF-8 bytes of seal_payload, verbatim, is `seal`. The seal is a leaf in the Merkle root of the UTC day of `sealed_at` (see /api/roots).',
  } };
}

module.exports = {
  CHECK_MS, MAX_FLIPS, MAX_KEYS, DEFAULT_DAYS, MAX_DAYS, MAX_SEAL_LAG_MS, SQL, FLIP_KEY_RE,
  ReceiptInputError, dayOfClose, wholeSecond, readFlip, readDays,
  sealFlips, recordDelivery, deliveryOf, daysView, lookupReceipt,
};

'use strict';
/**
 * Per-source signal preferences, and the double opt-in that signal email
 * needs. The website's MySQL is the one store: the Account panel
 * (routes/signal_prefs.js) and Telegram's `/signals settings` (through
 * routes/sync.js, for a linked account) edit the same rows.
 *
 * NO ROW IS TODAY'S BEHAVIOUR. A source with no row reads Telegram on and
 * email off, so nobody changes at deploy and there is nothing to migrate. A
 * source is one of config/signal_sources.json's ids (lib/signal_registry.js);
 * anything else is refused before it reaches the database.
 *
 * UNREADABLE IS NEVER THE DEFAULTS. Every read throws when the store does
 * not answer, or answers a switch that is neither 0 nor 1: a caller paints
 * an error, never "Telegram on, email off".
 *
 * THE OPT-IN. Switching email on for any source sends ONE confirmation to
 * the account's address; nothing else is mailed until its link is used.
 * The token is `<user id>.<32 random bytes, base64url>`; only its SHA-256 is
 * stored, compared in constant time, and cleared when used. It lasts 48
 * hours. A confirmation belongs to the ADDRESS it was asked for: when the
 * account's address is no longer that one, the state is "none" again, and
 * an old link cannot confirm the new address. (No route changes an address
 * today; this holds for any that will.)
 */
const crypto = require('crypto');
const registry = require('./signal_registry');

const OPTIN_TTL_MS = 48 * 60 * 60 * 1000;
const TOKEN = /^([1-9][0-9]{0,18})\.([A-Za-z0-9_-]{43})$/;
const SWITCHES = ['telegram', 'email'];

const SQL = Object.freeze({
  rows: 'SELECT source, telegram, email, email_since FROM signal_prefs WHERE user_id = ?',
  put: 'REPLACE INTO signal_prefs (user_id, source, telegram, email, email_since, updated_at) VALUES (?, ?, ?, ?, ?, ?)',
  off: 'SELECT u.telegram_id, p.source FROM signal_prefs p JOIN users u ON u.id = p.user_id '
    + 'WHERE p.telegram = 0 AND u.telegram_linked = 1 AND u.telegram_id IS NOT NULL',
  member: 'SELECT id, email, plan, email_verified, email_opted_out_at, telegram_linked FROM users WHERE id = ?',
  optin: 'SELECT email, token_hash, requested_at, confirmed_at FROM signal_email_optin WHERE user_id = ?',
  optinPut: 'REPLACE INTO signal_email_optin (user_id, email, token_hash, requested_at, confirmed_at) VALUES (?, ?, ?, ?, NULL)',
  optinConfirm: 'UPDATE signal_email_optin SET confirmed_at = ?, token_hash = NULL '
    + 'WHERE user_id = ? AND token_hash = ? AND confirmed_at IS NULL',
});

class UnknownSourceError extends Error {
  constructor() {
    super('not a signal source');
    this.name = 'UnknownSourceError';
    this.code = 'UNKNOWN_SOURCE';
  }
}

function _pool(deps) {
  return (deps && deps.pool) || require('../db').pool;
}

/** The id when the registry holds it; throws UnknownSourceError otherwise. */
function assertSource(id) {
  if (!registry.has(id)) throw new UnknownSourceError();
  return id;
}

/** A stored switch: 1/true is on, 0/false is off, anything else unreadable. */
function _switch(v) {
  if (v === 1 || v === true) return true;
  if (v === 0 || v === false) return false;
  throw new Error('a stored signal switch is neither 0 nor 1');
}

function _time(v) {
  if (v == null) return null;
  const d = v instanceof Date ? v : new Date(v);
  if (Number.isNaN(d.getTime())) throw new Error('a stored signal time is not a time');
  return d;
}

/**
 * Every registered source for this member, in registry order:
 * [{ id, label, paper, telegram, email, email_since }]. Throws when unreadable.
 */
async function read(userId, deps) {
  const [rows] = await _pool(deps).execute(SQL.rows, [Number(userId)]);
  if (!Array.isArray(rows)) throw new Error('signal_prefs did not answer rows');
  const byId = new Map();
  for (const r of rows) byId.set(r.source, r);
  return registry.sources().map((s) => {
    const r = byId.get(s.id);
    return {
      id: s.id, label: s.label, paper: s.paper,
      telegram: r ? _switch(r.telegram) : true,
      email: r ? _switch(r.email) : false,
      email_since: r ? _time(r.email_since) : null,
    };
  });
}

/**
 * A change is `{ telegram?, email? }`: booleans, at least one, nothing else.
 * Returns the change, or null when it is not one.
 */
function parseChange(body) {
  if (!body || typeof body !== 'object' || Array.isArray(body)) return null;
  const keys = Object.keys(body);
  if (!keys.length || keys.some((k) => !SWITCHES.includes(k))) return null;
  if (keys.some((k) => typeof body[k] !== 'boolean')) return null;
  return { ...body };
}

/**
 * Set one source's switches for a member. Returns the source as `read`
 * returns it. `email_since` moves only when email goes from off to on.
 */
async function setPref(userId, source, change, now = new Date(), deps) {
  assertSource(source);
  const c = parseChange(change);
  if (!c) throw new Error('a change is telegram and/or email, each true or false');
  const current = (await read(userId, deps)).find((s) => s.id === source);
  const telegram = Object.prototype.hasOwnProperty.call(c, 'telegram') ? c.telegram : current.telegram;
  const email = Object.prototype.hasOwnProperty.call(c, 'email') ? c.email : current.email;
  let since = null;
  if (email) since = current.email && current.email_since ? current.email_since : now;
  const [r] = await _pool(deps).execute(SQL.put,
    [Number(userId), source, telegram ? 1 : 0, email ? 1 : 0, since, now]);
  if (!r || !(r.affectedRows >= 1)) throw new Error('signal_prefs did not take the write');
  return { ...current, telegram, email, email_since: since };
}

/**
 * The Telegram ids of LINKED accounts that switched each source off on
 * Telegram: `{ <source>: ['<telegram id>', ...] }`, every registered source
 * present. An unlinked account is never here: its chat is not known to be
 * that account's. Throws when unreadable.
 */
async function telegramOff(deps) {
  const [rows] = await _pool(deps).execute(SQL.off, []);
  if (!Array.isArray(rows)) throw new Error('signal_prefs did not answer rows');
  const out = {};
  for (const id of registry.ids()) out[id] = [];
  for (const r of rows) {
    if (!Object.prototype.hasOwnProperty.call(out, r.source)) continue;
    const tg = String(r.telegram_id == null ? '' : r.telegram_id).trim();
    if (tg) out[r.source].push(tg);
  }
  return out;
}

/**
 * The member as this module reads them, or null when there is no such row:
 * { id, email, plan, verified, opted_out, linked }. Throws when a column it
 * needs did not come back.
 */
async function member(userId, deps) {
  const [rows] = await _pool(deps).execute(SQL.member, [Number(userId)]);
  const row = rows && rows[0];
  if (!row) return null;
  for (const col of ['email', 'plan', 'email_verified', 'email_opted_out_at', 'telegram_linked']) {
    if (!Object.prototype.hasOwnProperty.call(row, col)) throw new Error(`users.${col} was not returned`);
  }
  // Taken off the row as it is read: the in-memory store hands back the live
  // row, and a later write must not change what this read said.
  return {
    id: Number(row.id),
    email: row.email == null ? '' : String(row.email),
    plan: row.plan,
    verified: row.email_verified === true || row.email_verified === 1,
    opted_out: row.email_opted_out_at != null,
    linked: row.telegram_linked === true || row.telegram_linked === 1,
  };
}

async function optInRow(userId, deps) {
  const [rows] = await _pool(deps).execute(SQL.optin, [Number(userId)]);
  if (!Array.isArray(rows)) throw new Error('signal_email_optin did not answer rows');
  const r = rows[0];
  if (!r) return null;
  return {
    email: r.email == null ? '' : String(r.email),
    token_hash: r.token_hash == null ? null : String(r.token_hash),
    requested_at: _time(r.requested_at),
    confirmed_at: _time(r.confirmed_at),
  };
}

/**
 * 'none' | 'waiting' | 'expired' | 'confirmed', for the address the account
 * holds NOW. A row for another address is 'none'.
 */
function optInState(row, currentEmail, now = new Date()) {
  if (!row || !currentEmail || row.email !== currentEmail) return 'none';
  if (row.confirmed_at) return 'confirmed';
  if (row.token_hash && row.requested_at
      && now.getTime() - row.requested_at.getTime() <= OPTIN_TTL_MS) return 'waiting';
  return 'expired';
}

function hashToken(token) {
  return crypto.createHash('sha256').update(String(token)).digest('hex');
}

function _sameHash(a, b) {
  const x = Buffer.from(String(a || ''), 'hex');
  const y = Buffer.from(String(b || ''), 'hex');
  return x.length === 32 && y.length === 32 && crypto.timingSafeEqual(x, y);
}

/**
 * Start (or restart) the opt-in for the address the account holds. Returns
 * the token for the confirmation link; only its hash is stored, and any
 * earlier link stops working.
 */
async function requestOptIn(userId, email, now = new Date(), deps) {
  const token = `${Number(userId)}.${crypto.randomBytes(32).toString('base64url')}`;
  const [r] = await _pool(deps).execute(SQL.optinPut, [Number(userId), String(email), hashToken(token), now]);
  if (!r || !(r.affectedRows >= 1)) throw new Error('signal_email_optin did not take the write');
  return token;
}

/**
 * What a confirmation token names, without changing anything:
 * { state: 'waiting'|'expired', uid } or { state: 'invalid' }.
 */
async function tokenState(token, now = new Date(), deps) {
  const m = TOKEN.exec(String(token == null ? '' : token).trim());
  if (!m) return { state: 'invalid' };
  const uid = Number(m[1]);
  if (!Number.isSafeInteger(uid)) return { state: 'invalid' };
  const row = await optInRow(uid, deps);
  if (!row || row.confirmed_at || !_sameHash(hashToken(m[0]), row.token_hash)) return { state: 'invalid' };
  const who = await member(uid, deps);
  if (!who || who.plan === 'deleted') return { state: 'invalid' };
  // optInState is the one reading of "the address it was sent to is still
  // the account's": a changed address reads 'none', which is invalid here.
  const state = optInState(row, who.email, now);
  if (state !== 'waiting' && state !== 'expired') return { state: 'invalid' };
  return { state, uid };
}

/**
 * Use a confirmation token: { ok: true, uid } or { ok: false, reason:
 * 'invalid' | 'expired' }. Single use: the hash is cleared in the same write,
 * and that write is conditional on the hash, so two clicks confirm once.
 */
async function confirmOptIn(token, now = new Date(), deps) {
  const t = await tokenState(token, now, deps);
  if (t.state === 'invalid') return { ok: false, reason: 'invalid' };
  if (t.state === 'expired') return { ok: false, reason: 'expired' };
  const [r] = await _pool(deps).execute(SQL.optinConfirm,
    [now, t.uid, hashToken(String(token).trim())]);
  if (!r || r.affectedRows !== 1) return { ok: false, reason: 'invalid' };
  return { ok: true, uid: t.uid };
}

/**
 * Switch email off for every source, and nothing else: the signal mails'
 * unsubscribe. Telegram switches stay as they are. Resolves to how many
 * sources were switched off; throws when unreadable.
 */
async function emailOffAll(userId, now = new Date(), deps) {
  let off = 0;
  for (const s of await read(userId, deps)) {
    if (!s.email) continue;
    await setPref(userId, s.id, { email: false }, now, deps);
    off += 1;
  }
  return off;
}

/** Does any source have email switched on? */
function anyEmailOn(sources) {
  return sources.some((s) => s.email === true);
}

module.exports = {
  OPTIN_TTL_MS, SQL, UnknownSourceError, assertSource, parseChange,
  read, setPref, telegramOff, member, optInRow, optInState,
  hashToken, requestOptIn, tokenState, confirmOptIn, anyEmailOn, emailOffAll,
};

'use strict';
/**
 * Signal email: the events the bot hands over, and (in the job) the mail
 * that tells an opted-in member about them.
 *
 * WHAT IS STORED. One row per public signal the bot sent, while
 * SIGNAL_EMAIL_ENABLED is on: its source (a config/signal_sources.json id),
 * the bot's own dedup key, the bot's alert TITLE, and when it came. Never
 * the alert body: the bodies carry prices and reference levels, and a mail
 * carries none of that (app/test/email_templates.test.js holds every mail
 * to the same rule). While the flag is off nothing is stored, so switching
 * it on never mails a backlog.
 *
 * A TITLE THAT A MAIL MAY NOT SAY IS REFUSED, not cleaned: a dollar or
 * currency amount, a profit, return or target claim, a guarantee, a win
 * rate, a yield figure, "safe" or "scam", a control character, or more than
 * 200 characters. The bot's titles today are "Signal: <asset>" and
 * "v2.1 flip: <markets>", which pass; a new source whose title does not is
 * told so (400) instead of having its words rewritten here.
 */
const registry = require('./signal_registry');

const TITLE_MAX = 200;
const KEY_MAX = 191;
// Ahead of the website's clock by more than this, an event time is not one.
const CLOCK_SKEW_MS = 5 * 60 * 1000;

// What no signal mail may say. The first eight are the template test's own
// rules for money, claims and yields; the last two are the wording rule for
// anything a member reads.
const TITLE_REFUSED = [
  /\$\s?\d/,
  /\b\d[\d,.]*\s?(USD|USDT|USDC|EUR|vUSDT)\b/i,
  /\bprofit/i,
  /\breturns?\b/i,
  /\btargets?\b/i,
  /\b(ROI|APY|APR)\b/,
  /guarantee/i,
  /win rate/i,
  /\bsafe(ty|ly)?\b/i,
  /\bscam/i,
];
// eslint-disable-next-line no-control-regex
const CONTROL = /[\u0000-\u001f\u007f-\u009f\u2028\u2029]/;

const SQL = Object.freeze({
  // IGNORE: the bot may hand the same signal over twice (a retry, a restart);
  // the unique (source, event_key) keeps one, and affectedRows says which.
  insertEvent: 'INSERT IGNORE INTO signal_events (source, event_key, title, event_at, created_at) VALUES (?, ?, ?, ?, ?)',
});

function _pool(deps) {
  return (deps && deps.pool) || require('../db').pool;
}

/** May a mail say this title? */
function mailableTitle(title) {
  if (typeof title !== 'string') return false;
  const t = title.trim();
  if (!t || t.length > TITLE_MAX || t !== title || CONTROL.test(t)) return false;
  return !TITLE_REFUSED.some((re) => re.test(t));
}

/**
 * Check an event the bot posted: { ok: true, event } or { ok: false, error }.
 * Exactly { source, key, title, at }.
 */
function parseEvent(body, now = new Date()) {
  if (!body || typeof body !== 'object' || Array.isArray(body)) return { ok: false, error: 'not_an_event' };
  const keys = Object.keys(body).sort();
  if (keys.join(',') !== 'at,key,source,title') return { ok: false, error: 'not_an_event' };
  const { source, key, title, at } = body;
  if (typeof source !== 'string' || !registry.has(source)) return { ok: false, error: 'unknown_source' };
  if (typeof key !== 'string' || !key.trim() || key.length > KEY_MAX || CONTROL.test(key)) {
    return { ok: false, error: 'bad_key' };
  }
  if (!mailableTitle(title)) return { ok: false, error: 'title_not_mailable' };
  const when = typeof at === 'string' ? new Date(at) : null;
  if (!when || Number.isNaN(when.getTime()) || when.getTime() - now.getTime() > CLOCK_SKEW_MS) {
    return { ok: false, error: 'bad_time' };
  }
  return { ok: true, event: { source, key, title, at: when } };
}

/**
 * Store one event. { stored: true, id } | { stored: false, duplicate: true }.
 * Throws when the store does not answer.
 */
async function recordEvent(event, now = new Date(), deps) {
  const [r] = await _pool(deps).execute(SQL.insertEvent,
    [event.source, event.key, event.title, event.at, now]);
  if (r && r.affectedRows === 1) return { stored: true, id: r.insertId };
  if (r && r.affectedRows === 0) return { stored: false, duplicate: true };
  throw new Error('signal_events did not answer the write');
}

module.exports = {
  TITLE_MAX, TITLE_REFUSED, SQL, mailableTitle, parseEvent, recordEvent,
};

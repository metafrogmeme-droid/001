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
 *
 * THE JOB (runOnce, run by scripts/signal_email_job.js). Off unless
 * SIGNAL_EMAIL_ENABLED is 1 or true: an off run reads nothing and sends
 * nothing. A member is mailed a signal only when ALL of these hold:
 *   - email is switched on for that signal's source;
 *   - the opt-in is confirmed for the address the account holds NOW;
 *   - the address can receive mail, is verified, and is not opted out;
 *   - the signal came after email was switched on for that source and after
 *     the confirmation, and is at most a day old;
 *   - it was not mailed to them before.
 * Anything about a member that cannot be read skips that member, counted:
 * unreadable is never "nothing sent yet" and never "confirmed".
 *
 * AT MOST ONCE. Each signal is claimed for a member (a row in
 * signal_email_deliveries, INSERT IGNORE on its primary key) before the
 * mail goes, and only a claim that took goes on to send. A send that fails
 * after its claim is not retried, and the first failure stops the run, so
 * everyone after it is still unclaimed for the next run.
 *
 * THE RATE. At most MAX_PER_HOUR signal mails a member an hour. When every
 * pending signal fits what is left of the hour and none was held back
 * (that is, none arrived while that member's hour was already full), each
 * goes as its own mail. Otherwise they all go as one digest, and when
 * the hour is spent nothing goes until it is not. A lone signal is never a
 * digest. MODE 'digest' (decision 2's other answer) sends at most one
 * digest an hour instead.
 */
const registry = require('./signal_registry');
const SP = require('./signal_prefs');
const { flagOn } = require('./signal_email_flag');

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
  events: 'SELECT id, source, title, event_at, created_at FROM signal_events '
    + 'WHERE created_at >= ? AND created_at <= ? ORDER BY id',
  candidates: 'SELECT user_id, source, email_since FROM signal_prefs WHERE email = 1 ORDER BY user_id',
  deliveries: 'SELECT event_id, kind, sent_at FROM signal_email_deliveries WHERE user_id = ? AND sent_at >= ?',
  // IGNORE: the primary key (user_id, event_id) is the claim; affectedRows 1
  // is "this run has it", 0 is "someone already had it".
  claim: 'INSERT IGNORE INTO signal_email_deliveries (user_id, event_id, kind, sent_at) VALUES (?, ?, ?, ?)',
});

const MINUTE_MS = 60 * 1000;
const HOUR_MS = 60 * MINUTE_MS;
const WINDOW_MS = 24 * HOUR_MS;
// Decision 2 (instant vs digest): one mail per signal up to this many an
// hour, then one digest. A constant, not a flag: SIGNAL_EMAIL_ENABLED is the
// one switch this feature adds.
const MAX_PER_HOUR = 6;
const MODE = 'instant';
// A digest lists this many signals and counts the rest.
const DIGEST_LINES = 20;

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

function _time(v) {
  const d = v instanceof Date ? v : new Date(v);
  if (v == null || Number.isNaN(d.getTime())) throw new Error('a stored signal time is not a time');
  return d;
}

/**
 * What the mail says about these events: { title, source_label, paper } for
 * one (its time is the notice's own `when`: account_mail.compose writes it
 * from the time the job passes, which is the signal's), { count, lines,
 * paper } for a digest.
 */
function mailVars(events) {
  const { whenText } = require('./email_templates');
  const paper = events.some((e) => registry.get(e.source) && registry.get(e.source).paper === true);
  if (events.length === 1) {
    const e = events[0];
    return { title: e.title, source_label: registry.get(e.source).label, paper };
  }
  const lines = events.slice(0, DIGEST_LINES)
    .map((e) => `${whenText(e.event_at)} · ${registry.get(e.source).label} · ${e.title}`);
  if (events.length > DIGEST_LINES) lines.push(`and ${events.length - DIGEST_LINES} more on the signal board`);
  return { count: String(events.length), lines, paper };
}

/**
 * How this member's pending signals go: { hold: true } or { kind, mails }
 * where each mail is a list of events. `deliveries` are their rows of the
 * last day. Pure: the rate rule in one place, driven by tests.
 */
/**
 * Signal mails sent in the hour up to `atMs` (after atMs − 1 hour, up to and
 * including atMs). One mail is one instant row, or one digest's rows, which
 * share their time.
 */
function _mailsInHourTo(deliveries, atMs) {
  const inHour = deliveries.filter((d) => {
    const t = d.sent_at.getTime();
    return t > atMs - HOUR_MS && t <= atMs;
  });
  return inHour.filter((d) => d.kind === 'instant').length
    + new Set(inHour.filter((d) => d.kind === 'digest').map((d) => d.sent_at.getTime())).size;
}

function planMail(pending, deliveries, now, mode = MODE) {
  const sentThisHour = _mailsInHourTo(deliveries, now.getTime());
  if (mode === 'digest') {
    if (sentThisHour > 0) return { hold: true };
    return pending.length === 1 ? { kind: 'instant', mails: [pending] } : { kind: 'digest', mails: [pending] };
  }
  const allowance = MAX_PER_HOUR - sentThisHour;
  if (allowance <= 0) return { hold: true };
  // Held back: it arrived while that member's hour was already full, so a
  // run then had to keep it. Those, and anything with them, go as a digest.
  const heldBack = pending.some((e) => _mailsInHourTo(deliveries, e.created_at.getTime()) >= MAX_PER_HOUR);
  if (pending.length === 1 || (pending.length <= allowance && !heldBack)) {
    return { kind: 'instant', mails: pending.map((e) => [e]) };
  }
  return { kind: 'digest', mails: [pending] };
}

/** Why this run cannot send, before anyone is claimed. Empty when it can. */
function preflight({ mailer, accountMail, now }) {
  const problems = [];
  if (!mailer.isConfigured()) problems.push('mailer_not_configured');
  else if (!mailer.sender()) problems.push('mailer_has_no_from');
  if (!/^https:\/\/[^/\s]+$/.test(mailer.baseUrl())) problems.push('public_origin_not_https');
  try {
    accountMail.compose('signal', now, {
      userId: 1, title: 'Signal: preflight', source_label: 'preflight', paper: false,
    });
  } catch (err) {
    problems.push(err && err.code === 'EMAIL_PREFS_NO_KEY' ? 'no_unsubscribe_key' : 'render_failed');
  }
  return problems;
}

function _bump(counts, key) {
  counts[key] = (counts[key] || 0) + 1;
}

/**
 * One member's pending signals, or { skip: <count key> }. Throws when a read
 * fails; the caller counts it as unreadable.
 */
async function _pendingFor(pool, accountMail, uid, sourcesOn, events, now, lo) {
  const who = await SP.member(uid, { pool });
  if (!who || who.plan === 'deleted') return { skip: 'gone' };
  if (!accountMail.deliverable(who.email)) return { skip: 'undeliverable' };
  if (!who.verified) return { skip: 'unverified' };
  if (who.opted_out) return { skip: 'opted_out' };
  const optin = await SP.optInRow(uid, { pool });
  if (SP.optInState(optin, who.email, now) !== 'confirmed') return { skip: 'not_confirmed' };
  // An hour before the oldest signal it may mail: the rate asks what was
  // sent in the hour before each one arrived.
  const [rows] = await pool.execute(SQL.deliveries, [uid, new Date(lo.getTime() - HOUR_MS)]);
  if (!Array.isArray(rows)) throw new Error('signal_email_deliveries did not answer rows');
  const deliveries = rows.map((d) => ({ event_id: Number(d.event_id), kind: d.kind, sent_at: _time(d.sent_at) }));
  const done = new Set(deliveries.map((d) => d.event_id));
  const confirmed = optin.confirmed_at.getTime();
  const pending = events.filter((e) => sourcesOn.has(e.source) && !done.has(e.id)
    && e.created_at.getTime() > confirmed
    && e.created_at.getTime() > sourcesOn.get(e.source));
  return { who, deliveries, pending };
}

/**
 * One run. Resolves to { ran: false, reason, problems? } when it did
 * nothing, or { ran: true, counts, stopped }. Never sends when the flag is
 * off; never names a member or an address in what it returns.
 */
async function runOnce({
  pool,
  now = new Date(),
  env = process.env,
  dryRun = false,
  mode = MODE,
  mailer = require('./mailer'),
  accountMail = require('./account_mail'),
} = {}) {
  if (flagOn(env) !== true) return { ran: false, reason: 'flag_off' };
  const problems = preflight({ mailer, accountMail, now });
  if (problems.length) return { ran: false, reason: 'cannot_run', problems };
  const lo = new Date(now.getTime() - WINDOW_MS);
  let events;
  let prefRows;
  try {
    const [ev] = await pool.execute(SQL.events, [lo, now]);
    events = ev.map((e) => ({
      id: Number(e.id), source: e.source, title: e.title,
      event_at: _time(e.event_at == null ? e.created_at : e.event_at), created_at: _time(e.created_at),
    })).filter((e) => registry.has(e.source));
  } catch (err) {
    return { ran: false, reason: 'cannot_run', problems: ['events_unreadable'] };
  }
  const counts = { events: events.length, members: 0, sent: 0, sent_digest: 0, would_send: 0, held: 0, not_sent: {} };
  if (!events.length) return { ran: true, counts, stopped: null };
  try {
    [prefRows] = await pool.execute(SQL.candidates, []);
    if (!Array.isArray(prefRows)) throw new Error('signal_prefs did not answer rows');
  } catch (err) {
    return { ran: false, reason: 'cannot_run', problems: ['candidates_unreadable'] };
  }
  // user id → Map(source → since, as ms). A row whose time cannot be read
  // makes that member unreadable, not "since forever".
  const members = new Map();
  const unreadableMembers = new Set();
  for (const r of prefRows) {
    const uid = Number(r.user_id);
    if (!registry.has(r.source)) continue;
    if (!members.has(uid)) members.set(uid, new Map());
    try {
      members.get(uid).set(r.source, _time(r.email_since).getTime());
    } catch (err) {
      unreadableMembers.add(uid);
    }
  }
  let stopped = null;
  for (const [uid, sourcesOn] of members) {
    counts.members += 1;
    if (unreadableMembers.has(uid)) { _bump(counts, 'unreadable'); continue; }
    let p;
    try {
      p = await _pendingFor(pool, accountMail, uid, sourcesOn, events, now, lo);
    } catch (err) {
      _bump(counts, 'unreadable');
      continue;
    }
    if (p.skip) { _bump(counts, p.skip); continue; }
    if (!p.pending.length) { _bump(counts, 'nothing_new'); continue; }
    const plan = planMail(p.pending, p.deliveries, now, mode);
    if (plan.hold) { counts.held += 1; continue; }
    if (dryRun) { counts.would_send += plan.mails.length; continue; }
    for (const mailEvents of plan.mails) {
      let took = 0;
      try {
        for (const e of mailEvents) {
          const [c] = await pool.execute(SQL.claim, [uid, e.id, plan.kind, now]);
          if (c && c.affectedRows === 1) took += 1;
        }
      } catch (err) {
        stopped = 'claim_failed';
        break;
      }
      if (took !== mailEvents.length) { _bump(counts, 'already_claimed'); continue; }
      const template = mailEvents.length === 1 ? 'signal' : 'signal_digest';
      // A single signal's mail says when the bot sent it; a digest's lines do.
      const at = mailEvents.length === 1 ? mailEvents[0].event_at : now;
      const r = await accountMail.notify(template, p.who.email, at, { userId: uid, ...mailVars(mailEvents) });
      if (r.sent) { counts[template === 'signal' ? 'sent' : 'sent_digest'] += 1; continue; }
      counts.not_sent[r.reason] = (counts.not_sent[r.reason] || 0) + 1;
      // A relay that failed or went away fails the next send too.
      if (r.reason === 'failed' || r.reason === 'not_configured') { stopped = `send_${r.reason}`; break; }
    }
    if (stopped) break;
  }
  return { ran: true, counts, stopped };
}

module.exports = {
  TITLE_MAX, TITLE_REFUSED, SQL, MAX_PER_HOUR, MODE, DIGEST_LINES, WINDOW_MS,
  flagOn, mailableTitle, parseEvent, recordEvent, mailVars, planMail, preflight, runOnce,
};

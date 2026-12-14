'use strict';
/**
 * /api/signal-prefs: a member's own per-source signal switches, and the
 * double opt-in signal email needs. The Account panel reads and writes here;
 * Telegram's `/signals settings` writes the same rows through
 * routes/sync.js. The rows and their rules are lib/signal_prefs.js.
 *
 *   GET  /api/signal-prefs               → { sources, email, telegram_linked, preview }
 *   PUT  /api/signal-prefs               { source, telegram?, email? }
 *   POST /api/signal-prefs/email/resend  a new confirmation link
 *
 * A session is required on every route: these are one member's settings and
 * nobody else's.
 *
 * EMAIL ON IS GATED; EMAIL OFF NEVER IS. Switching email on needs the public
 * flag SIGNAL_EMAIL_ENABLED (or an admin preview, `flag_on_for`), a mail
 * relay, the unsubscribe key, a real address, a verified address, and an
 * account that has not opted out of mail. The first gate that fails is the
 * answer (409, its reason), and nothing is written. Switching anything off,
 * and every Telegram switch, is always allowed.
 *
 * ONE CONFIRMATION. The first switch to email on sends one confirmation mail
 * to the account's address. While that link waits, or once it is used,
 * further switches send nothing. A member who lost the mail asks for a new
 * link (resend, rate limited), which retires the old one.
 *
 * UNREADABLE IS AN ERROR. When the store does not answer, every route says
 * 503 `signal_prefs_unreadable` and hands out no switches at all: a panel
 * must never paint "Telegram on, email off" from a read that failed. Logs
 * name the exception class, never its message, an address or a token.
 */
const express = require('express');
const { authMiddleware } = require('../auth');
const { rateLimit, userKey } = require('../lib/rate_limit');
const { flag_on_for } = require('../lib/admin_preview');
const { flagOn } = require('../lib/signal_email_flag');
const SP = require('../lib/signal_prefs');
const registry = require('../lib/signal_registry');
const mailer = require('../lib/mailer');
const accountMail = require('../lib/account_mail');
const emailPrefs = require('../lib/email_prefs');
const { durationText } = require('../lib/email_templates');

const router = express.Router();
router.use(authMiddleware);

const resendLimit = rateLimit({
  name: 'signal_prefs.resend',
  windowMs: 60 * 60 * 1000,
  max: 5,
  key: userKey,
  message: 'Too many confirmation emails asked for. Try again later.',
});

function _private(res) {
  res.set('Cache-Control', 'private, no-store');
}

function _unreadable(res, where, err) {
  console.error(`[signal_prefs] ${where}: ${err && err.name}`);
  return res.status(503).json({ error: 'signal_prefs_unreadable' });
}

/**
 * Can this member switch email on? { available, reason, preview }. The
 * reasons, in the order they are asked: off, mail_not_configured,
 * no_unsubscribe_key, email_undeliverable, email_unverified, email_opted_out.
 */
async function emailGate(req, who) {
  const publicOn = flagOn() === true;
  const on = publicOn || (await flag_on_for(req, 'SIGNAL_EMAIL_ENABLED')) === true;
  const preview = on && !publicOn;
  let reason = null;
  if (!on) reason = 'off';
  else if (!mailer.isConfigured()) reason = 'mail_not_configured';
  else if (!emailPrefs.available()) reason = 'no_unsubscribe_key';
  else if (!accountMail.deliverable(who.email)) reason = 'email_undeliverable';
  else if (!who.verified) reason = 'email_unverified';
  else if (who.opted_out) reason = 'email_opted_out';
  return { available: reason === null, reason, preview };
}

const REFUSAL = { off: 'signal_email_off' };

/** Start a fresh opt-in and send its one mail: 'sent' | 'not_sent'. */
async function sendConfirmation(who, now) {
  const token = await SP.requestOptIn(who.id, who.email, now);
  const confirmUrl = `${mailer.baseUrl()}/email-preferences?signal_confirm=${encodeURIComponent(token)}`;
  const r = await accountMail.notify('signal_email_confirm', who.email, now, {
    userId: who.id,
    confirm_url: confirmUrl,
    expires_in: durationText(SP.OPTIN_TTL_MS),
  });
  return r && r.sent === true ? 'sent' : 'not_sent';
}

async function _member(req) {
  const who = await SP.member(req.user.user_id);
  if (!who || who.plan === 'deleted') return null;
  return who;
}

router.get('/', async (req, res) => {
  _private(res);
  try {
    const who = await _member(req);
    if (!who) return res.status(401).json({ error: 'sign_in' });
    const sources = await SP.read(who.id);
    const optin = await SP.optInRow(who.id);
    const gate = await emailGate(req, who);
    return res.json({
      sources: sources.map((s) => ({ id: s.id, label: s.label, paper: s.paper, telegram: s.telegram, email: s.email })),
      email: {
        state: SP.optInState(optin, who.email, new Date()),
        available: gate.available,
        ...(gate.reason ? { reason: gate.reason } : {}),
      },
      telegram_linked: who.linked,
      preview: gate.preview,
    });
  } catch (err) {
    return _unreadable(res, 'read', err);
  }
});

router.put('/', async (req, res) => {
  _private(res);
  const body = req.body;
  if (!body || typeof body !== 'object' || Array.isArray(body)) {
    return res.status(400).json({ error: 'a change is { source, telegram?, email? }' });
  }
  const { source, ...rest } = body;
  if (typeof source !== 'string' || !registry.has(source)) {
    return res.status(400).json({ error: 'unknown_source' });
  }
  const change = SP.parseChange(rest);
  if (!change) return res.status(400).json({ error: 'telegram and email are true or false, at least one' });
  try {
    const who = await _member(req);
    if (!who) return res.status(401).json({ error: 'sign_in' });
    const now = new Date();
    if (change.email === true) {
      const gate = await emailGate(req, who);
      if (!gate.available) {
        return res.status(409).json({ error: REFUSAL[gate.reason] || gate.reason });
      }
    }
    const saved = await SP.setPref(who.id, source, change, now);
    const out = { source: { id: saved.id, telegram: saved.telegram, email: saved.email } };
    if (change.email === true) {
      const state = SP.optInState(await SP.optInRow(who.id), who.email, now);
      out.confirmation = state === 'none' || state === 'expired' ? await sendConfirmation(who, now) : state;
    }
    return res.json(out);
  } catch (err) {
    return _unreadable(res, 'write', err);
  }
});

router.post('/email/resend', resendLimit, async (req, res) => {
  _private(res);
  try {
    const who = await _member(req);
    if (!who) return res.status(401).json({ error: 'sign_in' });
    const gate = await emailGate(req, who);
    if (!gate.available) return res.status(409).json({ error: REFUSAL[gate.reason] || gate.reason });
    if (!SP.anyEmailOn(await SP.read(who.id))) return res.status(409).json({ error: 'email_not_on' });
    const now = new Date();
    if (SP.optInState(await SP.optInRow(who.id), who.email, now) === 'confirmed') {
      return res.status(409).json({ error: 'already_confirmed' });
    }
    return res.json({ confirmation: await sendConfirmation(who, now) });
  } catch (err) {
    return _unreadable(res, 'resend', err);
  }
});

module.exports = router;
module.exports.emailGate = emailGate;

'use strict';
/**
 * Signal email, behind SIGNAL_EMAIL_ENABLED.
 *
 * Off unless the variable is "1" or "true" (any case, surrounding space
 * ignored). Unset, empty, "0", "false", "yes", "on" and an environment that
 * cannot be read are all off. It lives in the website's settings (web.env),
 * never the bot's .env. While it is off:
 *  - the signal email job (scripts/signal_email_job.js) reads nothing and
 *    sends nothing;
 *  - the website stores no signal event, so switching it on never mails a
 *    backlog;
 *  - a member cannot switch email on, and is told it is not on yet. An admin
 *    can, as a preview (`flag_on_for`, lib/admin_preview.js), to walk the
 *    confirmation; the job still sends nothing.
 * Switching email OFF is always allowed.
 */

const FLAG = 'SIGNAL_EMAIL_ENABLED';

function flagOn(env) {
  try {
    const src = env || process.env;
    const raw = src[FLAG];
    if (raw == null) return false;
    const v = String(raw).trim().toLowerCase();
    return v === '1' || v === 'true';
  } catch (err) {
    return false;
  }
}

module.exports = { FLAG, flagOn };

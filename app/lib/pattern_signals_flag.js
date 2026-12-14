'use strict';
/**
 * Pattern signals (paper only), behind PATTERN_SIGNALS_ENABLED.
 *
 * Off unless the variable is "1" or "true" (any case, surrounding space
 * ignored). "yes", "on", an empty value, an unset variable and an
 * environment that cannot be read are all off. While it is off,
 * `flag_on_for` (app/lib/admin_preview.js) admits an admin
 * (users.plan === 'admin', read through isOperator) and everyone else is
 * told NOT_ON.
 *
 * This is the website's own switch. The bot reads a variable of the same
 * name in bot/patterns/flag.py; turning one on does not turn on the other.
 * Nothing here places, confirms or signs anything: the feed is paper only.
 */

const FLAG = 'PATTERN_SIGNALS_ENABLED';
const NOT_ON = 'Pattern signals are not on yet';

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

module.exports = { FLAG, NOT_ON, flagOn };

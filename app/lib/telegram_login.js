'use strict';
/**
 * Log in with Telegram: on only when the operator turns it on, and only when a
 * login can be verified.
 *
 * Three settings, all in the WEB's environment (~/runeclaw-persist/web.env,
 * never the bot's .env):
 *
 *   TELEGRAM_LOGIN_ENABLED  The switch. Off unless it is 1, true, yes or on.
 *                           This is the one the operator sets.
 *   TELEGRAM_LOGIN_KEY      The verification key: SHA-256 of the bot token, as
 *                           64 hex characters. scripts/prepare_web_env.py
 *                           derives it from the bot's .env on every deploy, so
 *                           the web can check the widget's signature without
 *                           holding the bot token, which could run the bot.
 *   TELEGRAM_BOT_USERNAME   The bot the widget names. Public; defaults to the
 *                           username the site already prints everywhere.
 *
 * The key is what Telegram's check uses (core.telegram.org/widgets/login:
 * secret = SHA256(bot_token); hash = HMAC_SHA256(data_check_string, secret)),
 * so holding the key is exactly enough to verify and not enough to send a
 * message as the bot. Where the bot token is in the web's environment anyway
 * (a developer's machine), it still verifies; the boot audit warns about it.
 *
 * A switch that is on with nothing to verify against is OFF: a button that
 * cannot complete a login is worse than no button (app/test/
 * telegram_login_widget.test.js). `state` says which of the four it is, for
 * the audit to name.
 *
 * The domain is the other half and lives outside this repository: BotFather's
 * /setdomain must name the site's domain for that bot, or the widget refuses
 * to draw.
 */

const crypto = require('node:crypto');

const DEFAULT_BOT_USERNAME = 'HTRUNECLAW_bot';
/** A widget payload older than this is refused: it is a bearer credential. */
const MAX_AGE_S = 86400;
const ON_WORDS = new Set(['1', 'true', 'yes', 'on']);

function switchedOn(env) {
  return ON_WORDS.has(String(env.TELEGRAM_LOGIN_ENABLED || '').trim().toLowerCase());
}

/** {key: Buffer|null, source: 'key'|'bot_token'|'bad_key'|'none'} */
function verificationKey(env) {
  const hex = String(env.TELEGRAM_LOGIN_KEY || '').trim().toLowerCase();
  if (hex) {
    return /^[0-9a-f]{64}$/.test(hex)
      ? { key: Buffer.from(hex, 'hex'), source: 'key' }
      : { key: null, source: 'bad_key' };
  }
  const token = String(env.TELEGRAM_BOT_TOKEN || env.BOT_TOKEN || '').trim();
  if (token) return { key: crypto.createHash('sha256').update(token).digest(), source: 'bot_token' };
  return { key: null, source: 'none' };
}

function botUsername(env) {
  return String(env.TELEGRAM_BOT_USERNAME || '').trim().replace(/^@/, '') || DEFAULT_BOT_USERNAME;
}

/**
 * The login as the environment configures it, read at call time.
 * @returns {{enabled: boolean, state: 'off'|'no_key'|'bad_key'|'on',
 *            username: string, key: Buffer|null, keySource: string}}
 */
function telegramLogin(env = process.env) {
  const { key, source } = verificationKey(env);
  let state = 'on';
  if (!switchedOn(env)) state = 'off';
  else if (source === 'bad_key') state = 'bad_key';
  else if (!key) state = 'no_key';
  return {
    enabled: state === 'on',
    state,
    username: botUsername(env),
    key: state === 'on' ? key : null,
    keySource: source,
  };
}

/**
 * Check one Login Widget payload against the key (SHA-256 of the bot token).
 * The data_check_string is every field but `hash`, sorted, as `k=v` lines.
 */
function verifyLogin(data, key, nowSec) {
  if (!data || !data.hash || !Buffer.isBuffer(key) || key.length !== 32) return false;
  const now = nowSec || Math.floor(Date.now() / 1000);
  const authDate = parseInt(data.auth_date, 10);
  if (!Number.isFinite(authDate) || now - authDate > MAX_AGE_S) return false;
  const checkString = Object.keys(data)
    .filter((k) => k !== 'hash')
    .sort()
    .map((k) => `${k}=${data[k]}`)
    .join('\n');
  const hmac = crypto.createHmac('sha256', key).update(checkString).digest();
  const given = Buffer.from(String(data.hash), 'hex');
  // Constant-time compare to avoid timing leaks.
  return hmac.length === given.length && crypto.timingSafeEqual(hmac, given);
}

module.exports = { DEFAULT_BOT_USERNAME, MAX_AGE_S, telegramLogin, verifyLogin };

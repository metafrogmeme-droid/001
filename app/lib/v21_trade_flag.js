'use strict';
/**
 * Admin v2.1 trading on the website, behind ADMIN_V21_TRADE_ENABLED.
 *
 * Off unless the variable is "1" or "true". "yes" and "on" stay off. Read on
 * each request. This is the website's own switch. The bot has a switch of
 * the same name in its own environment, and the two are separate: with this
 * one off the page and its routes are 404 for everyone; with this one on and
 * the bot's off, the page prints the bot saying the path is off.
 *
 * There is no admin preview. Every other flagged page here lets the
 * operator look while the flag is off. This one is a trading page, and a
 * trading page that opens while its switch is off is the wrong lesson. So
 * off is 404 for the operator too, and the flag is not registered with
 * lib/admin_preview.
 *
 * While it is on the page is the operator's (users.plan, re-read from the
 * database by lib/operator_view). Signed in is not enough. A read that
 * fails is closed.
 */

const path = require('node:path');

const FLAG = 'ADMIN_V21_TRADE_ENABLED';

function flagOn(env) {
  const src = env || process.env;
  const v = String(src[FLAG] == null ? '' : src[FLAG]).trim().toLowerCase();
  return v === '1' || v === 'true';
}

function pageFile() {
  return path.join(__dirname, '..', 'public', 'v21trade.html');
}

function className(err) {
  return err && err.constructor ? err.constructor.name : 'Error';
}

/** The operator, while the switch is on. Nobody while it is off. */
async function accessFor(req) {
  if (flagOn() !== true) return { ok: false, status: 404 };
  try {
    // identify() loads auth only when the request carries a credential.
    await require('./admin_preview').identify(req);
    const admin = await require('./operator_view').isOperator(req);
    if (admin !== true) return { ok: false, status: 404 };
    return { ok: true };
  } catch (err) {
    return { ok: false, status: 404, error: className(err) };
  }
}

function notFound(res) {
  return res.status(404).type('text/plain').send('Not found');
}

/** The /v21trade document. 404 for anyone who is not the operator, and for everyone while off. */
async function sendPage(req, res) {
  try {
    const access = await accessFor(req);
    if (!access.ok) return notFound(res);
    res.setHeader('Cache-Control', 'no-store');
    return res.sendFile(pageFile());
  } catch (err) {
    console.error('[v21trade] page failed:', className(err));
    return notFound(res);
  }
}

/**
 * Blocks the on-disk names ahead of express.static. /v21trade itself is
 * app.get('/v21trade') in server.js.
 */
async function pageGate(req, res, next) {
  const p = req.path;
  if (p !== '/v21trade.html' && p !== '/js/v21trade.js') return next();
  try {
    const access = await accessFor(req);
    if (!access.ok) return notFound(res);
    if (p === '/js/v21trade.js') return next();
    res.setHeader('Cache-Control', 'no-store');
    return res.sendFile(pageFile());
  } catch (err) {
    console.error('[v21trade] page gate failed:', className(err));
    return notFound(res);
  }
}

module.exports = { FLAG, flagOn, accessFor, pageGate, pageFile, sendPage };

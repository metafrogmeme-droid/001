'use strict';
/**
 * /api/v21trade — the website's door to the admin v2.1 trading path.
 *
 *   GET  /status   the caller's own mode, limits and positions
 *   POST /ticket   ask for a ticket   body: { market, close }
 *   POST /kill     throw the kill switch
 *
 * That is all of it, on purpose. The bot takes this server's word for who
 * is asking, so it does not take this server's word for an OK: a ticket
 * asked for here is sent to the admin's own Telegram chat, and the tap
 * there is what places the order. Releasing the kill switch is also done in
 * Telegram. This server relays the bot's words. It holds no key and it
 * signs nothing.
 *
 * Off unless ADMIN_V21_TRADE_ENABLED is set for the website: every route is
 * then 404 for everyone, before the session is read. On: the operator only
 * (users.plan, re-read), with a linked Telegram id, because that id is how
 * the bot knows an admin. The id sent to the bot is read from the caller's
 * own row. Nothing in the request can choose it.
 *
 * auth is loaded lazily. Loading it at require time exits the process when
 * JWT_SECRET is absent, and scans load route files without one.
 */

const express = require('express');
const { rateLimit, userKey } = require('../lib/rate_limit');
const gateway = require('../lib/gateway');

const router = express.Router();

// A market is a few letters. The bot decides whether it is one it trades.
const MARKET_RE = /^[A-Za-z0-9/:_-]{1,24}$/;

function className(err) {
  return err && err.constructor ? err.constructor.name : 'Error';
}

function notFound(res) {
  return res.status(404).json({ error: 'Not found' });
}

function flagGate(req, res, next) {
  if (require('../lib/v21_trade_flag').flagOn() !== true) return notFound(res);
  return next();
}

function authMiddleware(req, res, next) {
  return require('../auth').authMiddleware(req, res, next);
}

async function operatorGate(req, res, next) {
  try {
    const admin = await require('../lib/operator_view').isOperator(req);
    if (admin !== true) return notFound(res);
    return next();
  } catch (err) {
    console.error('[v21trade] operator:', className(err));
    return notFound(res);
  }
}

router.use(flagGate);
router.use(authMiddleware);
router.use(operatorGate);

const statusLimit = rateLimit({ name: 'v21trade.status', windowMs: 60000, max: 30, key: userKey });
const ticketLimit = rateLimit({ name: 'v21trade.ticket', windowMs: 60000, max: 6, key: userKey });
// Generous: the switch is idempotent, and a stop must not be the thing that is throttled.
const killLimit = rateLimit({ name: 'v21trade.kill', windowMs: 60000, max: 30, key: userKey });

function secLog(event, req, extra) {
  const uid = req.user && req.user.user_id;
  console.log(`[SECURITY] ${event} user=${uid}${extra ? ' ' + extra : ''}`);
}

/**
 * The caller's linked Telegram id, or null after the refusal was sent.
 *
 * A web-only account has no identity on this path. An id that is also on
 * another account is two subjects, and is refused instead of guessed.
 */
async function linkedTelegramId(req, res) {
  const { resolveBotIdentity, foreignIdentityBlock } = require('../lib/identity');
  const ident = await resolveBotIdentity(req);
  if (ident.linked !== true || !/^[0-9]{1,20}$/.test(ident.id)) {
    res.status(403).json({ error: 'telegram_link_required' });
    return null;
  }
  const mismatch = await foreignIdentityBlock(ident.id, req.user.user_id);
  if (mismatch) {
    secLog('WEB_V21_IDENTITY_MISMATCH', req);
    res.status(mismatch.status).json(mismatch.body);
    return null;
  }
  return ident.id;
}

/** Ask the bot as the caller. `ask(id)` makes the one gateway call. */
async function relayed(what, req, res, ask) {
  try {
    if (!gateway.isConfigured()) return res.status(503).json({ error: 'gateway_not_configured' });
    const id = await linkedTelegramId(req, res);
    if (id === null) return undefined;
    const r = await ask(id);
    res.set('Cache-Control', 'no-store');
    return gateway.relay(res, r);
  } catch (err) {
    console.error(`[v21trade] ${what}:`, className(err));
    if (res.headersSent) return undefined;
    return res.status(502).json({ error: 'bot_unreachable' });
  }
}

router.get('/status', statusLimit, (req, res) => relayed('status', req, res, (id) => (
  gateway.getGateway(`/v21trade/status?telegram_id=${encodeURIComponent(id)}`, 15000)
)));

router.post('/ticket', ticketLimit, (req, res) => {
  const body = req.body || {};
  const market = typeof body.market === 'string' ? body.market.trim() : '';
  if (!MARKET_RE.test(market)) return res.status(400).json({ error: 'market_required' });
  const close = body.close === true;
  return relayed('ticket', req, res, (id) => {
    secLog('WEB_V21_TICKET', req, `${close ? 'close' : 'entry'} ${market}`);
    return gateway.postGateway('/v21trade/ticket', { telegram_id: id, market, close }, 30000);
  });
});

router.post('/kill', killLimit, (req, res) => relayed('kill', req, res, (id) => {
  secLog('WEB_V21_KILL', req);
  return gateway.postGateway('/v21trade/kill', { telegram_id: id }, 15000);
}));

module.exports = router;

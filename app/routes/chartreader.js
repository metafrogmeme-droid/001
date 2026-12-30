'use strict';
/**
 * /api/chartreader — the website's door to the ChartReader beta
 * (docs/chartreader-beta.md).
 *
 *   POST /predict   body: { image_b64, timeframe?, symbol? }
 *
 * One route. It relays a picture to the bot (POST /gateway/chartreader/predict)
 * and relays back the bot's state and lines. The bot checks the picture,
 * strips its metadata, applies the allowlist and the per-user limits and asks
 * the inference backend, which is on a private network this server cannot
 * reach. Nothing is stored here, and nothing here can place, change or
 * confirm anything: the reply is text.
 *
 * Off unless CHARTREADER_BETA is set for the website: the route is then 404
 * for everyone, before the session is read. On: a signed-in member. The
 * identity sent to the bot is read from the caller's own row (the linked
 * Telegram id, or web:<user id>). Nothing in the request can choose it.
 *
 *   200 { state, lines }                the bot's answer; lines[0] is the label
 *   400 { error: 'image_required' }     no picture in the body
 *   404 { error: 'not_found' }          off here, off on the bot, or outside the allowlist
 *   413 { error: 'image_too_large' }    over 5 MB
 *   502 { error: 'bot_unreachable' }    the bot failed or sent something else
 *   503 { error: 'gateway_not_configured' }
 *
 * auth is loaded lazily. Loading it at require time exits the process when
 * JWT_SECRET is absent, and scans load route files without one.
 */

const express = require('express');
const { rateLimit, userKey } = require('../lib/rate_limit');
const gateway = require('../lib/gateway');

const router = express.Router();

// Base64 of 5 MB (5 * 1024 * 1024 bytes), padding included.
const IMAGE_B64_MAX = 6990508;
const BASE64_RE = /^[A-Za-z0-9+/]+={0,2}$/;
const HINT_MAX = 32;
// The bot allows the backend 20 s and one retry.
const GATEWAY_TIMEOUT_MS = 50000;
const STATES = new Set(['read', 'offline', 'rate_limited', 'bad_image', 'backend_error']);
const LABEL_RE = /Experimental/;

function className(err) {
  return err && err.constructor ? err.constructor.name : 'Error';
}

function notFound(res) {
  return res.status(404).json({ error: 'not_found' });
}

function flagGate(req, res, next) {
  if (require('../lib/chartreader_flag').flagOn() !== true) return notFound(res);
  return next();
}

function authMiddleware(req, res, next) {
  return require('../auth').authMiddleware(req, res, next);
}

function hint(value) {
  return typeof value === 'string' && value.length <= HINT_MAX ? value : '';
}

/** The bot's answer as { state, lines }, or null when it is not one. */
function reading(data) {
  if (!data || typeof data !== 'object' || Array.isArray(data) || !STATES.has(data.state)) return null;
  const lines = data.lines;
  if (!Array.isArray(lines) || lines.length < 2 || lines.length > 4) return null;
  if (!lines.every((l) => typeof l === 'string' && l.length > 0 && l.length <= 400)) return null;
  if (!LABEL_RE.test(lines[0])) return null;
  return { state: data.state, lines: lines.slice() };
}

router.use(flagGate);
router.use(authMiddleware);

// A bound on this server's own work. The beta's limits (ten a day, one per
// 30 s) are the bot's, where Telegram and the website share one count.
const predictLimit = rateLimit({ name: 'chartreader.predict', windowMs: 60000, max: 6, key: userKey });

router.post('/predict', predictLimit, async (req, res) => {
  res.set('Cache-Control', 'no-store');
  try {
    const body = req.body || {};
    const image = typeof body.image_b64 === 'string' ? body.image_b64 : '';
    if (image.length > IMAGE_B64_MAX) return res.status(413).json({ error: 'image_too_large' });
    if (!image || !BASE64_RE.test(image)) return res.status(400).json({ error: 'image_required' });
    if (!gateway.isConfigured()) return res.status(503).json({ error: 'gateway_not_configured' });
    const ident = await require('../lib/identity').resolveBotIdentity(req);
    const r = await gateway.postGateway('/chartreader/predict', {
      telegram_id: ident.id, image_b64: image, timeframe: hint(body.timeframe), symbol: hint(body.symbol),
    }, GATEWAY_TIMEOUT_MS);
    if (r && r.status === 404) return notFound(res);
    const answer = r && r.status === 200 ? reading(r.data) : null;
    if (answer === null) return res.status(502).json({ error: 'bot_unreachable' });
    return res.json(answer);
  } catch (err) {
    console.error('[chartreader] predict:', className(err));
    if (res.headersSent) return undefined;
    return res.status(502).json({ error: 'bot_unreachable' });
  }
});

module.exports = router;

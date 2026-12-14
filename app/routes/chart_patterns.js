'use strict';
/**
 * GET /api/chartpatterns/feed        the open paper pattern signals, as card models
 * GET /api/chartpatterns/scoreboard  the paper scoreboard, from results.json only
 *
 * PAPER ONLY. A proxy to the bot bridge's two read-only routes
 * (bot/api/patterns.py, GET /chartpatterns/*), in the shape of
 * routes/lab.js: optionalAuth, a per-IP limit, a relay. There is no POST and
 * no other path, and nothing the caller sends (query, params, body) is
 * forwarded: the two bridge paths are fixed strings.
 *
 * Not /api/patterns: that prefix is Deep Scan's live chart read for one
 * symbol (routes/patterns.js, GET /:symbol), and /api/patterns/feed would be
 * its symbol FEED.
 *
 * PATTERN_SIGNALS_ENABLED (lib/pattern_signals_flag.js) is off by default.
 * While it is off, everyone is answered { state: 'off', message: NOT_ON }
 * without the bridge being asked, and an admin (users.plan === 'admin',
 * through flag_on_for) gets the feed with admin_preview: true and the banner.
 * "Off" carries no cards and no rows: it is a sentence, not an empty feed.
 *
 * A bridge that is down, slow or answers garbage is { state: 'unavailable',
 * error: <ClassName> }, never an empty list. An error names a class, never a
 * message.
 *
 * optionalAuth is lazy: loading app/auth.js at require time exits when
 * JWT_SECRET is absent, and the public-route scan loads this file without one.
 */

const express = require('express');
const http = require('http');
const https = require('https');

const { flag_on_for, BANNER } = require('../lib/admin_preview');
const { FLAG, NOT_ON, flagOn } = require('../lib/pattern_signals_flag');
const { rateLimit, ipKey } = require('../lib/rate_limit');

const router = express.Router();
const BOT_API_URL = (process.env.BOT_API_URL || 'http://localhost:8000').replace(/\/+$/, '');
const CLASS_NAME = /^[A-Za-z_][A-Za-z0-9_]{0,63}$/;

function optionalAuth(req, res, next) {
  let auth;
  try {
    auth = require('../auth');
  } catch (err) {
    // Anonymous: a caller nobody could identify is not the admin.
    return next();
  }
  return auth.optionalAuth(req, res, next);
}

router.use(optionalAuth);
// The tab polls at most once a minute; this bounds a script, not a person.
router.use(rateLimit({ name: 'chartpatterns', windowMs: 60000, max: 60, key: ipKey, message: 'Too many requests' }));

function defaultRelay(method, path) {
  return new Promise((resolve) => {
    const url = `${BOT_API_URL}${path}`;
    const mod = url.startsWith('https:') ? https : http;
    const req = mod.request(url, { method, timeout: 15000 }, (res) => {
      let d = '';
      res.on('data', (c) => { d += c; });
      res.on('end', () => {
        try { resolve({ status: res.statusCode, data: JSON.parse(d) }); }
        catch (e) { resolve({ status: 502, data: { error: 'BadBridgeResponse' } }); }
      });
    });
    req.on('timeout', () => { req.destroy(); resolve({ status: 504, data: { error: 'BridgeTimeout' } }); });
    req.on('error', () => resolve({ status: 503, data: { error: 'BridgeOffline' } }));
    req.end();
  });
}

let relay = defaultRelay;

function setRelayForTests(fn) {
  relay = fn || defaultRelay;
}

function className(err) {
  const name = err && err.constructor && err.constructor.name;
  return typeof name === 'string' && CLASS_NAME.test(name) ? name : 'Error';
}

function unavailable(error, preview) {
  const out = { state: 'unavailable', error, admin_preview: preview };
  if (preview) out.banner = BANNER;
  return out;
}

function serve(bridgePath) {
  return async function (req, res) {
    res.set('Cache-Control', 'private, no-store');
    let preview = false;
    try {
      const open = await flag_on_for(req, FLAG);
      if (open !== true) return res.json({ state: 'off', message: NOT_ON, admin_preview: false });
      preview = flagOn() !== true;
      const r = await relay('GET', bridgePath);
      const body = r && r.data;
      if (!body || typeof body !== 'object' || Array.isArray(body)) {
        return res.status(502).json(unavailable('BadBridgeResponse', preview));
      }
      if (r.status !== 200) {
        const named = typeof body.error === 'string' && CLASS_NAME.test(body.error) ? body.error : 'BridgeError';
        return res.status(r.status >= 500 && r.status <= 599 ? r.status : 502).json(unavailable(named, preview));
      }
      const out = Object.assign({}, body, { admin_preview: preview });
      if (preview) out.banner = BANNER;
      else delete out.banner;
      return res.json(out);
    } catch (err) {
      console.error('[chartpatterns] failed:', className(err));
      if (!res.headersSent) return res.status(503).json(unavailable(className(err), preview));
    }
  };
}

router.get('/feed', serve('/chartpatterns/feed'));
router.get('/scoreboard', serve('/chartpatterns/scoreboard'));

module.exports = router;
module.exports.setRelayForTests = setRelayForTests;

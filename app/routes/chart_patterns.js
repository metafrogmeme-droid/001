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
 * message. The reply's status decides the class before its body does:
 *
 *   2xx, a JSON object        the feed
 *   2xx, anything else        BadBridgeResponse
 *   404, any body             BridgeRouteMissing, bridge_status 404
 *   other status, a class     that class (the bridge's own, or the relay's
 *     named in `error`        BridgeOffline / BridgeTimeout)
 *   other status, otherwise   BridgeError, bridge_status <the status>
 *
 * A 404 is about the ROUTE, not the feed. The Cloudflare tunnel's bridge rule
 * matched ^/(insight|patterns|lab|health), so /chartpatterns reached the
 * tunnel's catch-all, http_status:404 with an empty body, and that read as
 * BadBridgeResponse ("the bridge sent garbage") while the bridge was serving
 * the feed fine.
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

// A body that is not JSON keeps the reply's own status: `data` is undefined
// and serve() decides from the status. A transport failure is the relay's own
// named class, which serve() keeps.
function relayTo(base) {
  return function (method, path) {
    return new Promise((resolve) => {
      const url = `${base}${path}`;
      const mod = url.startsWith('https:') ? https : http;
      const req = mod.request(url, { method, timeout: 15000 }, (res) => {
        let d = '';
        res.on('data', (c) => { d += c; });
        res.on('end', () => {
          let data;
          try { data = JSON.parse(d); } catch (e) { data = undefined; }
          resolve({ status: res.statusCode, data });
        });
      });
      req.on('timeout', () => { req.destroy(); resolve({ status: 504, data: { error: 'BridgeTimeout' } }); });
      req.on('error', () => resolve({ status: 503, data: { error: 'BridgeOffline' } }));
      req.end();
    });
  };
}

const defaultRelay = relayTo(BOT_API_URL);
let relay = defaultRelay;

function setRelayForTests(fn) {
  relay = fn || defaultRelay;
}

function className(err) {
  const name = err && err.constructor && err.constructor.name;
  return typeof name === 'string' && CLASS_NAME.test(name) ? name : 'Error';
}

function unavailable(error, preview, bridgeStatus) {
  const out = { state: 'unavailable', error, admin_preview: preview };
  if (bridgeStatus !== undefined) out.bridge_status = bridgeStatus;
  if (preview) out.banner = BANNER;
  return out;
}

// A reply that is not 2xx, by its status first. The page's own status is the
// bridge's 5xx where it sent one, else 502: the website's route exists and the
// one behind it failed.
function notOk(status, body) {
  const code = Number.isInteger(status) && status >= 100 && status <= 599 ? status : undefined;
  const page = code !== undefined && code >= 500 ? code : 502;
  if (code === 404) return { page, error: 'BridgeRouteMissing', bridgeStatus: 404 };
  const named = body && typeof body === 'object' && !Array.isArray(body) && typeof body.error === 'string'
    && CLASS_NAME.test(body.error) && body.error !== 'BadBridgeResponse' ? body.error : null;
  if (named) return { page, error: named, bridgeStatus: undefined };
  return { page, error: 'BridgeError', bridgeStatus: code };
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
      const status = r && r.status;
      const body = r && r.data;
      if (!(Number.isInteger(status) && status >= 200 && status <= 299)) {
        const no = notOk(status, body);
        return res.status(no.page).json(unavailable(no.error, preview, no.bridgeStatus));
      }
      if (!body || typeof body !== 'object' || Array.isArray(body)) {
        return res.status(502).json(unavailable('BadBridgeResponse', preview));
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
module.exports.relayTo = relayTo;

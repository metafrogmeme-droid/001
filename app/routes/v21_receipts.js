'use strict';
/**
 * GET /api/v21/receipts?days=N — the v2.1 receipts of the last N UTC days
 * (1 to 31, 7 when not given), today first (lib/v21_receipts.js daysView).
 *
 * Behind the website's V21_RECEIPTS_ENABLED (lib/v21_receipts_flag.js). Off,
 * it is 404 for everyone but the operator, who gets the list with `banner`
 * set.
 *
 * A visitor gets each flip's market, close, seal and delivery; a signed-in
 * member also gets the sealed payload, which holds the side and the levels.
 * The answer depends on the viewer, so no shared cache may keep it.
 *
 * Unreadable is never an empty list: a store that did not answer is 503
 * {error: 'unreadable', detail: <class>}, never days with no receipts.
 *
 * optionalAuth is lazy: loading auth at require time exits when JWT_SECRET
 * is absent, and the public-route scan loads this file without one.
 */

const express = require('express');

const { rateLimit, ipKey } = require('../lib/rate_limit');
const { signedIn, viewerCacheControl } = require('../lib/signal_access');
const { BANNER, decisionFor } = require('../lib/v21_receipts_flag');
const receipts = require('../lib/v21_receipts');

const router = express.Router();

function optionalAuth(req, res, next) {
  let auth;
  try {
    auth = require('../auth');
  } catch (err) {
    return res.status(404).json({ error: 'Not found' });
  }
  return auth.optionalAuth(req, res, next);
}

router.use(optionalAuth);
router.use(rateLimit({ name: 'v21.receipts', windowMs: 60000, max: 30, key: ipKey }));

router.get('/', async (req, res) => {
  const decision = await decisionFor(req);
  if (decision === 'deny') {
    res.setHeader('Cache-Control', 'private, no-store');
    return res.status(404).json({ error: 'Not found' });
  }
  const days = receipts.readDays(req.query.days);
  if (days === null) {
    res.setHeader('Cache-Control', 'private, no-store');
    return res.status(400).json({ error: 'bad_days', detail: `a whole number from 1 to ${receipts.MAX_DAYS}` });
  }
  try {
    const view = await receipts.daysView({ days, member: signedIn(req), now: Date.now() });
    if (decision === 'preview') view.banner = BANNER;
    viewerCacheControl(res, 30);
    return res.json(view);
  } catch (err) {
    console.error('v2.1 receipts error:', err.name || 'Error');
    res.setHeader('Cache-Control', 'private, no-store');
    return res.status(503).json({ error: 'unreadable', detail: err.name || 'Error' });
  }
});

module.exports = router;

'use strict';
/**
 * GET /api/pricing — the price list /pricing renders.
 *
 * Relayed from the bot (GET /gateway/public/pricing, bot/token/stars.py
 * price_list): what /upgrade would charge for one period of Pro and Elite in
 * Telegram Stars, what each adds for a newcomer's role, and whether it is on
 * sale. The website keeps no price of its own.
 *
 * Behind the website's STARS_PAYMENTS_ENABLED (lib/pricing_flag.js). Off, it
 * is 404 for everyone but the operator, who gets the list with `banner` set.
 *
 * Unreadable is never a price. A gateway that is not configured, that does
 * not answer, or that answers something the model cannot read is a 503
 * {error: 'unreadable', reason}, never an empty list and never a default.
 *
 * `price_source` (set, placeholder, unreadable) is served to the operator
 * only. The public reads the price /upgrade charges.
 *
 * optionalAuth is lazy: loading auth at require time exits when JWT_SECRET
 * is absent, and the public-route scan loads this file without one.
 */

const express = require('express');

const gateway = require('../lib/gateway');
const { rateLimit, ipKey } = require('../lib/rate_limit');
const { flag_on_for } = require('../lib/admin_preview');
const { isOperator } = require('../lib/operator_view');
const { FLAG, BANNER, flagOn } = require('../lib/pricing_flag');
const model = require('../public/js/pricing-model');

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
router.use(rateLimit({ name: 'pricing', windowMs: 60000, max: 30, key: ipKey }));

function className(err) {
  return err && err.constructor && err.constructor.name ? err.constructor.name : 'Error';
}

function unreadable(res, reason, detail) {
  const body = { error: 'unreadable', reason };
  if (detail) body.detail = String(detail);
  return res.status(503).json(body);
}

async function operatorAsks(req) {
  try {
    return (await isOperator(req)) === true;
  } catch (err) {
    return false;
  }
}

router.get('/', async (req, res) => {
  res.setHeader('Cache-Control', 'private, no-store');
  let on = false;
  try {
    on = (await flag_on_for(req, FLAG)) === true;
  } catch (err) {
    on = false;
  }
  if (!on) return res.status(404).json({ error: 'Not found' });
  const preview = flagOn() !== true;

  if (!gateway.isConfigured()) return unreadable(res, 'gateway_not_configured');
  let r;
  try {
    r = await gateway.getGateway('/public/pricing', 8000);
  } catch (err) {
    return unreadable(res, 'bot_unreachable', className(err));
  }
  if (!r || r.status !== 200) {
    const detail = r && r.data && typeof r.data.detail === 'string' ? r.data.detail : null;
    return unreadable(res, 'bot_status_' + (r ? r.status : 'none'), detail);
  }
  let list;
  try {
    list = model.readPriceList(r.data);
  } catch (err) {
    return unreadable(res, 'bot_answer_unreadable');
  }
  const operator = preview ? true : await operatorAsks(req);
  const body = model.viewFor(list, { operator });
  if (preview) body.banner = BANNER;
  return res.json(body);
});

module.exports = router;

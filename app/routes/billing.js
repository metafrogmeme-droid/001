'use strict';
/**
 * Pro by the month, by card, on the website (lib/stripe_billing.js).
 *
 *   GET  /api/billing/plan       { plan: { tier, name, currency, unit_amount, interval }, checkout }
 *   POST /api/billing/checkout   {} -> { url }   a Stripe Checkout Session, signed-in member only
 *   POST /api/billing/webhook    Stripe's events, raw body, Stripe-Signature checked
 *
 * Behind the website's STRIPE_BILLING_ENABLED, off by default. Off, all three
 * are 404 for everyone (no operator preview: a Checkout takes real money, and
 * an event nobody syncs is a payment nobody honours), and neither the bot nor
 * Stripe is asked.
 *
 * THE BOT IS THE RECORD. This server keeps no subscription state. Before a
 * Checkout opens it asks the bot whether a subscription would buy anything
 * (GET /gateway/billing/stripe/eligible): a second subscription, or one on
 * top of an open-ended Pro or higher, is a 409 and Stripe is not asked. The
 * webhook sends what each verified event says to the bot
 * (POST /gateway/billing/stripe/sync), whose member store applies an event
 * id once and ignores an event older than the last one applied, so Stripe's
 * at-least-once, any-order delivery cannot grant twice or undo a cancel.
 *
 * WHAT STRIPE IS TOLD. 2xx once the bot has recorded the event, or for an
 * event that changes no Pro. 400 for a body without Stripe's signature. 5xx
 * whenever the event could not be recorded and might be later (the bot or
 * Stripe could not be reached, the event could not be read), so Stripe
 * delivers it again: a lost payment is never answered 2xx. An event the bot
 * can never apply (no such member, a second subscription) is acknowledged
 * and logged for the operator, rather than retried for three days.
 *
 * The router carries optionalAuth (it only identifies), as every /api route
 * carries an auth middleware; /checkout adds authMiddleware. The webhook's
 * authentication is Stripe's signature. Both are lazy: loading auth at
 * require time exits when JWT_SECRET is absent, and the public-route scan
 * loads every router without it.
 *
 * Mounted in server.js BEFORE the global JSON parser: the signature is over
 * the raw bytes, and a body that was parsed and re-serialised is not them.
 */

const express = require('express');

const billing = require('../lib/stripe_billing');
const gateway = require('../lib/gateway');
const { resolveBotIdentity } = require('../lib/identity');
const publicOrigin = require('../lib/public_origin');
const { rateLimit, ipKey, userKey } = require('../lib/rate_limit');

const router = express.Router();

function optionalAuth(req, res, next) {
  let auth;
  try { auth = require('../auth'); } catch (err) { return res.status(404).json({ error: 'Not found' }); }
  return auth.optionalAuth(req, res, next);
}

function authMiddleware(req, res, next) {
  let auth;
  try { auth = require('../auth'); } catch (err) { return res.status(404).json({ error: 'Not found' }); }
  return auth.authMiddleware(req, res, next);
}

/** Off is 404, read on each request, before anything else is read. */
function billingOn(req, res, next) {
  if (billing.flagOn() !== true) return res.status(404).json({ error: 'Not found' });
  return next();
}

function className(err) {
  return err && err.constructor && err.constructor.name ? err.constructor.name : 'Error';
}

const REASON_RE = /^[a-z_]{1,40}$/;
function reasonOf(data) {
  const r = data ? data.reason : null;
  return typeof r === 'string' && REASON_RE.test(r) ? r : null;
}

router.use(optionalAuth);

router.get('/plan', billingOn,
  rateLimit({ name: 'billing.plan', windowMs: 60000, max: 30, key: ipKey }),
  (req, res) => {
    res.setHeader('Cache-Control', 'no-cache');
    const plan = billing.proPlan();
    if (!plan) return res.status(503).json({ error: 'price_unreadable' });
    return res.json({ plan, checkout: billing.configured() });
  });

router.post('/checkout', billingOn, authMiddleware, express.json({ limit: '1kb' }),
  rateLimit({ name: 'billing.checkout', windowMs: 60000, max: 10, key: userKey }),
  async (req, res) => {
    res.setHeader('Cache-Control', 'private, no-store');
    if (!billing.proPlan()) return res.status(503).json({ error: 'price_unreadable' });
    if (!billing.configured()) return res.status(503).json({ error: 'not_configured' });
    if (!gateway.isConfigured()) return res.status(503).json({ error: 'bot_not_configured' });
    let ident;
    try {
      ident = await resolveBotIdentity(req);
    } catch (err) {
      return res.status(503).json({ error: 'identity_unreadable', detail: className(err) });
    }
    let r;
    try {
      r = await gateway.getGateway(
        '/billing/stripe/eligible?member=' + encodeURIComponent(ident.id), 8000);
    } catch (err) {
      return res.status(503).json({ error: 'bot_unreachable', detail: className(err) });
    }
    if (r && r.status === 403) return res.status(403).json({ error: 'not_admitted' });
    if (!r || r.status !== 200 || !r.data || typeof r.data.eligible !== 'boolean') {
      return res.status(503).json({ error: 'bot_answer_unreadable' });
    }
    if (r.data.eligible !== true) {
      return res.status(409).json({ error: 'not_eligible', reason: reasonOf(r.data) });
    }
    const origin = publicOrigin.resolve(req);
    if (!origin.origin) return res.status(503).json({ error: 'origin_unknown' });
    try {
      const session = await billing.createCheckoutSession(
        { member: ident.id, email: ident.email, origin: origin.origin });
      return res.json({ url: session.url });
    } catch (err) {
      return res.status(502).json({ error: 'stripe_refused', detail: className(err) });
    }
  });

router.post('/webhook', billingOn, express.raw({ type: () => true, limit: '256kb' }),
  async (req, res) => {
    const secret = billing.webhookSecret();
    if (!secret) return res.status(503).json({ error: 'not_configured' });
    const raw = req.body;
    if (!Buffer.isBuffer(raw)
        || !billing.verifySignature(raw, req.get('stripe-signature'), secret, Math.floor(Date.now() / 1000))) {
      return res.status(400).json({ error: 'bad_signature' });
    }
    let e;
    try { e = JSON.parse(raw.toString('utf8')); } catch (err) {
      return res.status(400).json({ error: 'not_json' });
    }
    let read;
    try {
      read = await billing.syncFromEvent(e);
    } catch (err) {
      console.warn('stripe webhook: %s could not be read back from Stripe (%s)', e && e.id, className(err));
      return res.status(503).json({ error: 'stripe_unreachable' });
    }
    if (read.ignore) return res.json({ received: true, ignored: read.ignore });
    if (!read.sync) {
      console.error('stripe webhook: %s could not be read (%s)', e && e.id, read.unreadable);
      return res.status(503).json({ error: 'unreadable', what: read.unreadable });
    }
    if (!gateway.isConfigured()) return res.status(503).json({ error: 'bot_not_configured' });
    let r;
    try {
      r = await gateway.postGateway('/billing/stripe/sync', read.sync, 8000);
    } catch (err) {
      return res.status(503).json({ error: 'bot_unreachable' });
    }
    const reason = reasonOf(r && r.data);
    if (r && r.status === 200) return res.json({ received: true, reason });
    // Final answers: a body the bot can never apply (400), no such member
    // (404), a second subscription (409), or a member its guard no longer
    // authorises (403). Acknowledged and logged, so Stripe does not retry
    // for three days. A rate limit (429) or anything else is retried.
    if (r && r.status === 403) {
      const why = reasonOf({ reason: r.data && r.data.error });
      console.error('stripe webhook: %s for %s was refused by the bot (%s)',
        read.sync.event_id, read.sync.subscription, why);
      return res.json({ received: true, reason: why });
    }
    if (r && (r.status === 400 || r.status === 404 || r.status === 409)) {
      console.error('stripe webhook: %s for %s was not applied by the bot (%s)',
        read.sync.event_id, read.sync.subscription, reason);
      return res.json({ received: true, reason });
    }
    return res.status(503).json({ error: 'bot_status_' + (r ? r.status : 'none') });
  });

module.exports = router;

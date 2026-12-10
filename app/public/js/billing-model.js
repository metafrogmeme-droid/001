/**
 * PRO BY CARD on /pricing: the website's monthly plan, read from
 * GET /api/billing/plan (lib/stripe_billing.js proPlan), and the sentences
 * for what POST /api/billing/checkout answers.
 *
 * The page carries no price of its own: the amount, the currency and the
 * interval are the server's, which is the object Stripe Checkout charges.
 * `readPlan` throws on an answer it cannot read, so the page shows no card
 * rather than a guessed price.
 *
 * Card payment is the website's. The Telegram bot sells in Stars, and this
 * card says so rather than sending a bot member here.
 *
 * A module rather than a closure in the page, so a test can drive it.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.BillingModel = api;
}(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  const SYMBOL = { EUR: '€' };

  function fail(what) {
    throw new Error('plan unreadable: ' + what);
  }

  /** The server's answer, checked field by field. Throws when it cannot be read. */
  function readPlan(doc) {
    if (!doc || typeof doc !== 'object' || Array.isArray(doc)) fail('not an object');
    const p = doc.plan;
    if (!p || typeof p !== 'object') fail('plan');
    if (p.tier !== 'pro') fail('tier');
    if (typeof p.name !== 'string' || p.name.trim() === '') fail('name');
    if (!Object.prototype.hasOwnProperty.call(SYMBOL, p.currency)) fail('currency');
    if (!Number.isInteger(p.unit_amount) || p.unit_amount <= 0) fail('amount');
    if (p.interval !== 'month') fail('interval');
    if (typeof doc.checkout !== 'boolean') fail('checkout');
    return {
      plan: { tier: p.tier, name: p.name, currency: p.currency, unit_amount: p.unit_amount, interval: p.interval },
      checkout: doc.checkout,
    };
  }

  function esc(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  /** 1500 EUR cents -> "€15"; 1550 -> "€15.50". */
  function amountText(plan) {
    const whole = plan.unit_amount % 100 === 0;
    const n = whole ? String(plan.unit_amount / 100) : (plan.unit_amount / 100).toFixed(2);
    return SYMBOL[plan.currency] + n;
  }

  /** The card for a plan `readPlan` accepted. */
  function planHtml(view) {
    const p = view.plan;
    const action = view.checkout
      ? '<p><button type="button" class="btn" id="billing-subscribe">Subscribe with a card</button></p>'
        + '<p class="pricing-state" id="billing-msg" role="status"></p>'
      : '<p class="pricing-state">Card payments are not open yet.</p>';
    return '<article class="pricing-card' + (view.checkout ? '' : ' tone-muted') + '" data-plan="card">'
      + '<h2>' + esc(p.name) + ' by card</h2>'
      + '<p class="pricing-price"><span class="pricing-num">' + esc(amountText(p))
      + '</span> <span class="pricing-per">a month, renews until you cancel</span></p>'
      + action
      + '<p class="disc">Paid on this website through Stripe, for your account here. The same '
      + esc(p.name) + ' as in the Telegram bot, where plans are paid in Telegram Stars instead. '
      + 'Your plan starts when Stripe confirms the payment.</p>'
      + '</article>';
  }

  const REFUSAL = {
    subscribed: 'You already have a card subscription to Pro.',
    has_plan: 'You already hold Pro or a higher plan, so a subscription would add nothing.',
  };

  /** The sentence for what POST /api/billing/checkout answered (other than a redirect). */
  function checkoutMessage(status, body) {
    if (status === 401) return 'Sign in to your account first, then subscribe.';
    if (status === 409) {
      const r = body && body.reason;
      return REFUSAL[r] || 'A subscription would add nothing to your plan right now.';
    }
    if (status === 403) return 'Your account is not admitted to the bot yet, so it cannot hold a plan.';
    return 'Checkout could not be opened just now. Nothing was charged. Please try again in a minute.';
  }

  /** The line for Stripe's return to /pricing?checkout=done|cancelled, or ''. */
  function returnNotice(search) {
    const v = new URLSearchParams(String(search || '')).get('checkout');
    if (v === 'done') return 'Thank you. Pro starts as soon as Stripe confirms the payment, usually within a minute.';
    if (v === 'cancelled') return 'Checkout was cancelled. Nothing was charged.';
    return '';
  }

  return { readPlan, planHtml, checkoutMessage, returnNotice, amountText };
}));

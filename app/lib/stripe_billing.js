'use strict';
/**
 * Pro by the month, paid by card on the website with Stripe. Off unless the
 * website's STRIPE_BILLING_ENABLED is "1" or "true".
 *
 *   STRIPE_BILLING_ENABLED=false   the switch, website only (web.env), off by default
 *   STRIPE_SECRET_KEY=sk_...       server-only; never sent to a page or the bot
 *   STRIPE_WEBHOOK_SECRET=whsec_...the endpoint's signing secret
 *   STRIPE_PRO_EUR_CENTS=1500      one month of Pro, in euro cents
 *
 * STRIPE IS THE WEBSITE'S. The Telegram bot sells in Telegram Stars only
 * (bot/token/stars.py) and no reply of the bot names or links to this. The
 * bot is told what each verified Stripe event says, and its member store is
 * the one record of who holds Pro (UserStore.apply_stripe_sync).
 *
 * WHAT IS SOLD IS ONE READING. Checkout charges `proPlan().unit_amount` as
 * inline price data, and /pricing prints the same object, so the page cannot
 * show one price while Stripe charges another. A price that is not a whole
 * number of cents above zero sells nothing and is never the default.
 *
 * WHAT AN EVENT SAYS IS READ FROM STRIPE, NEVER FROM A PAGE. The webhook body
 * is accepted only with Stripe's signature over the raw bytes
 * (`verifySignature`). A completed Checkout names its subscription, which is
 * read back from Stripe with the secret key for its status and period end
 * (`fetchSubscription`): the session itself carries neither.
 *
 * Three answers from Stripe, as in lib/pi_payments.js: an object, or a throw
 * (Stripe could not be asked, refused our key, or answered something
 * unusable). A throw names only its class to a person: Stripe's error text
 * can quote the key.
 *
 * No Stripe SDK: two REST calls and one HMAC, in the dependency-free style of
 * lib/pi_payments.js.
 */

const crypto = require('node:crypto');

const FLAG = 'STRIPE_BILLING_ENABLED';
const API_BASE = 'https://api.stripe.com/v1';
const TIMEOUT_MS = 10000;
/** Stripe's own default tolerance for a signed event's timestamp. */
const TOLERANCE_S = 300;
const DEFAULT_PRO_CENTS = 1500;

/** The two member keys lib/identity.js resolves: a Telegram id or web:<id>. */
const MEMBER_RE = /^(?:-?[0-9]{1,20}|web:[1-9][0-9]{0,18})$/;
const SUBSCRIPTION_RE = /^sub_[A-Za-z0-9]{1,64}$/;
/** Statuses that hold Pro, the same two the bot reads (STRIPE_HOLDING_STATUSES). */
const HOLDING = new Set(['active', 'trialing']);

class StripeNotConfigured extends Error {}
class StripeUnavailable extends Error {}
class StripeRefused extends Error {}

function flagOn(env) {
  const src = env || process.env;
  const v = String(src[FLAG] == null ? '' : src[FLAG]).trim().toLowerCase();
  return v === '1' || v === 'true';
}

function secretKey(env) {
  return String((env || process.env).STRIPE_SECRET_KEY || '').trim() || null;
}

function webhookSecret(env) {
  return String((env || process.env).STRIPE_WEBHOOK_SECRET || '').trim() || null;
}

/** Both keys are set: a Checkout can open AND its events can be read. */
function configured(env) {
  return secretKey(env) !== null && webhookSecret(env) !== null;
}

/**
 * What is sold: one month of Pro, in euro cents. Unset or empty is 1500
 * (€15). Anything that is not a whole number of cents above zero is null:
 * nothing is sold, and a typo is never read as the default.
 */
function proPlan(env) {
  const raw = String((env || process.env).STRIPE_PRO_EUR_CENTS == null
    ? '' : (env || process.env).STRIPE_PRO_EUR_CENTS).trim();
  let cents = DEFAULT_PRO_CENTS;
  if (raw !== '') {
    if (!/^[1-9][0-9]{0,6}$/.test(raw)) return null;
    cents = Number(raw);
  }
  return { tier: 'pro', name: 'Pro', currency: 'EUR', unit_amount: cents, interval: 'month' };
}

/**
 * Stripe's webhook signature: `Stripe-Signature: t=<unix>,v1=<hex>[,v1=...]`,
 * where v1 is HMAC-SHA256 over `<t>.<raw body>` with the endpoint secret.
 * One v1 per active secret while a secret rolls; any one matching is enough.
 * A timestamp further than `tolerance` seconds from now is refused, so a
 * captured delivery cannot be replayed later.
 */
function verifySignature(raw, header, secret, nowSec, tolerance = TOLERANCE_S) {
  if (!secret || typeof header !== 'string' || header === '') return false;
  let t = null;
  const sigs = [];
  for (const part of header.split(',')) {
    const i = part.indexOf('=');
    if (i < 0) continue;
    const k = part.slice(0, i).trim();
    const v = part.slice(i + 1).trim();
    if (k === 't') t = v;
    else if (k === 'v1') sigs.push(v);
  }
  if (t === null || !/^[0-9]{1,12}$/.test(t) || sigs.length === 0) return false;
  if (!Number.isFinite(nowSec) || Math.abs(nowSec - Number(t)) > tolerance) return false;
  const body = Buffer.isBuffer(raw) ? raw : Buffer.from(String(raw), 'utf8');
  const expected = crypto.createHmac('sha256', secret)
    .update(Buffer.concat([Buffer.from(t + '.', 'utf8'), body])).digest();
  return sigs.some((s) => /^[0-9a-f]{64}$/.test(s)
    && crypto.timingSafeEqual(Buffer.from(s, 'hex'), expected));
}

function memberOf(meta) {
  const m = meta && typeof meta.member === 'string' ? meta.member.trim() : '';
  return MEMBER_RE.test(m) ? m : null;
}

function idOf(v) {
  if (typeof v === 'string') return v;
  return v && typeof v.id === 'string' ? v.id : null;
}

/** The current period end: on the subscription, or (newer API versions) on its first item. */
function periodEnd(sub) {
  if (Number.isInteger(sub.current_period_end) && sub.current_period_end > 0) {
    return sub.current_period_end;
  }
  const item = sub.items && Array.isArray(sub.items.data) ? sub.items.data[0] : null;
  if (item && Number.isInteger(item.current_period_end) && item.current_period_end > 0) {
    return item.current_period_end;
  }
  return null;
}

function fromSubscription(base, sub, member) {
  const subscription = idOf(sub && sub.id);
  if (!subscription || typeof sub.status !== 'string') return { unreadable: 'subscription' };
  // Our Checkout writes the member on the session and the subscription. One
  // that names no member of ours was not opened here: nothing to sync.
  if (!member) return { ignore: 'not_ours' };
  const holds = HOLDING.has(sub.status);
  const until = holds ? periodEnd(sub) : null;
  if (holds && until === null) return { unreadable: 'period_end' };
  return { sync: Object.assign({}, base, {
    member,
    subscription,
    customer: idOf(sub.customer),
    status: sub.status,
    until,
    renews: holds && sub.cancel_at_period_end !== true,
  }) };
}

/**
 * What one verified event says of a member's Pro, as the bot's sync takes it:
 *
 *   { sync: { member, event_id, created, subscription, customer, status, until, renews } }
 *   { ignore: reason }      an event that changes no Pro (another type, a
 *                           one-off payment, an unpaid session)
 *   { unreadable: what }    an event that should change Pro and cannot be read
 *
 * `member` is the key the Checkout was opened for, from the session's or the
 * subscription's metadata, or null (the bot then matches the subscription).
 * `opts.fetchSubscription(id)` reads a subscription back from Stripe; it may
 * throw, and the caller answers Stripe 5xx so the event comes again.
 */
async function syncFromEvent(e, opts) {
  const fetchSub = (opts && opts.fetchSubscription) || ((id) => fetchSubscription(id));
  if (!e || typeof e !== 'object' || typeof e.id !== 'string' || e.id === ''
      || !Number.isFinite(e.created) || !e.data || typeof e.data.object !== 'object'
      || e.data.object === null) {
    return { unreadable: 'event' };
  }
  const o = e.data.object;
  const base = { event_id: e.id, created: e.created };
  switch (e.type) {
    case 'customer.subscription.updated':
      return fromSubscription(base, o, memberOf(o.metadata));
    case 'customer.subscription.deleted': {
      const subscription = idOf(o.id);
      if (!subscription) return { unreadable: 'subscription' };
      const member = memberOf(o.metadata);
      if (!member) return { ignore: 'not_ours' };
      return { sync: Object.assign({}, base, {
        member, subscription, customer: idOf(o.customer),
        status: 'canceled', until: null, renews: false,
      }) };
    }
    case 'invoice.payment_failed': {
      const parent = o.parent && o.parent.subscription_details ? o.parent.subscription_details : null;
      const subscription = idOf(o.subscription) || (parent ? idOf(parent.subscription) : null);
      if (!subscription) return { ignore: 'not_a_subscription' };
      const meta = (o.subscription_details && o.subscription_details.metadata)
        || (parent && parent.metadata) || null;
      // The invoice's snapshot of the subscription's metadata, or else the
      // subscription itself, read back from Stripe: the bot is told whose.
      let member = memberOf(meta);
      if (!member) {
        const sub = await fetchSub(subscription);
        member = memberOf(sub && sub.metadata);
      }
      if (!member) return { ignore: 'not_ours' };
      return { sync: Object.assign({}, base, {
        member, subscription, customer: idOf(o.customer),
        status: 'payment_failed', until: null, renews: false,
      }) };
    }
    case 'checkout.session.completed': {
      if (o.mode !== 'subscription') return { ignore: 'not_a_subscription' };
      if (o.payment_status !== 'paid' && o.payment_status !== 'no_payment_required') {
        return { ignore: 'unpaid' };
      }
      const subscription = idOf(o.subscription);
      if (!subscription) return { unreadable: 'subscription' };
      const sub = await fetchSub(subscription);
      return fromSubscription(base, sub, memberOf(o.metadata) || memberOf(sub && sub.metadata));
    }
    default:
      return { ignore: 'type' };
  }
}

async function stripeRequest(method, p, form, env) {
  const key = secretKey(env);
  if (!key) throw new StripeNotConfigured('STRIPE_SECRET_KEY is not set');
  const headers = { Authorization: 'Bearer ' + key };
  let body;
  if (form) {
    headers['Content-Type'] = 'application/x-www-form-urlencoded';
    headers['Idempotency-Key'] = crypto.randomBytes(18).toString('base64url');
    body = form.toString();
  }
  let res;
  try {
    res = await fetch(API_BASE + p, { method, headers, body, signal: AbortSignal.timeout(TIMEOUT_MS) });
  } catch (err) {
    throw new StripeUnavailable(err && err.constructor ? err.constructor.name : 'Error');
  }
  let doc;
  try { doc = await res.json(); } catch (err) { throw new StripeUnavailable('unparseable'); }
  if (res.status >= 500) throw new StripeUnavailable('status ' + res.status);
  if (!res.ok) throw new StripeRefused('status ' + res.status);
  if (!doc || typeof doc !== 'object') throw new StripeUnavailable('not an object');
  return doc;
}

/** A subscription as Stripe holds it. Throws when Stripe cannot say. */
async function fetchSubscription(id, env) {
  if (!SUBSCRIPTION_RE.test(String(id))) throw new StripeRefused('not a subscription id');
  return stripeRequest('GET', '/subscriptions/' + id, null, env);
}

/**
 * A Checkout Session for one month of Pro, renewing, for `member`. The member
 * key rides in the session's and the subscription's metadata, which is how
 * every later event finds its member. Returns { id, url }.
 */
async function createCheckoutSession({ member, email, origin }, env) {
  const plan = proPlan(env);
  if (!plan) throw new StripeNotConfigured('the price cannot be read');
  if (!MEMBER_RE.test(String(member))) throw new StripeRefused('not a member key');
  const form = new URLSearchParams();
  form.set('mode', 'subscription');
  form.set('line_items[0][quantity]', '1');
  form.set('line_items[0][price_data][currency]', plan.currency.toLowerCase());
  form.set('line_items[0][price_data][unit_amount]', String(plan.unit_amount));
  form.set('line_items[0][price_data][recurring][interval]', plan.interval);
  form.set('line_items[0][price_data][product_data][name]', 'RUNECLAW ' + plan.name);
  form.set('metadata[member]', member);
  form.set('subscription_data[metadata][member]', member);
  if (typeof email === 'string' && /^[^\s@]+@[^\s@]+$/.test(email)) form.set('customer_email', email);
  form.set('success_url', origin + '/pricing?checkout=done');
  form.set('cancel_url', origin + '/pricing?checkout=cancelled');
  const doc = await stripeRequest('POST', '/checkout/sessions', form, env);
  if (typeof doc.url !== 'string' || !/^https:\/\//.test(doc.url) || typeof doc.id !== 'string') {
    throw new StripeUnavailable('no checkout url');
  }
  return { id: doc.id, url: doc.url };
}

module.exports = {
  FLAG, TOLERANCE_S, DEFAULT_PRO_CENTS, MEMBER_RE,
  flagOn, configured, secretKey, webhookSecret, proPlan,
  verifySignature, syncFromEvent, fetchSubscription, createCheckoutSession,
  StripeNotConfigured, StripeUnavailable, StripeRefused,
};

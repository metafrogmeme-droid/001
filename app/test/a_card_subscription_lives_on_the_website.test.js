'use strict';
/**
 * Pro at €15 a month, paid by card on the website with Stripe Checkout,
 * behind the website's STRIPE_BILLING_ENABLED, off by default.
 *
 *   GET  /api/billing/plan       what is sold: Pro, EUR 1500 cents, monthly
 *   POST /api/billing/checkout   a Checkout Session for the signed-in member
 *   POST /api/billing/webhook    Stripe's events, signature-checked
 *
 * Off, all three are 404 for everyone, the same answer as a path this server
 * does not have, and neither the bot nor Stripe is asked anything.
 *
 * The website keeps no subscription state. The webhook checks Stripe's
 * signature on the raw body, reads what the event says (lib/stripe_billing.js
 * syncFromEvent) and sends it to the bot (POST /gateway/billing/stripe/sync),
 * whose member store records it, idempotent on the event id. A bot that
 * cannot be reached is a 503 to Stripe, so Stripe delivers the event again:
 * a lost event is never answered 2xx. Before a Checkout opens, the bot says
 * whether a subscription would buy anything (GET /gateway/billing/stripe/
 * eligible), so a member is never billed twice for one plan.
 *
 * Stripe stays on the website: the bot's side of this is
 * tests/test_stars_pro_price_and_trial.py (no reply in Telegram names it).
 */
process.env.JWT_SECRET = 'j'.repeat(64);
process.env.WEB_GATEWAY_SECRET = 'g'.repeat(64);
delete process.env.DATABASE_URL;
delete process.env.STRIPE_BILLING_ENABLED;
delete process.env.STRIPE_PRO_EUR_CENTS;
process.env.STRIPE_SECRET_KEY = 'sk_test_' + 'k'.repeat(24);
process.env.STRIPE_WEBHOOK_SECRET = 'whsec_' + 'w'.repeat(32);
process.env.PUBLIC_ORIGIN = 'https://www.example.test';

const test = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const express = require('express');
const jwt = require('jsonwebtoken');

// Stub the gateway BEFORE the route requires it.
const gateway = require('../lib/gateway');
let configured = true;
const asked = [];
let botAnswer = async () => ({ status: 200, data: {} });
gateway.isConfigured = () => configured;
gateway.getGateway = async (p) => { asked.push(['GET', p]); return botAnswer('GET', p); };
gateway.postGateway = async (p, b) => { asked.push(['POST', p, b]); return botAnswer('POST', p, b); };

// Stripe's API, as a recorder: every call this server makes to it.
const stripeCalls = [];
let stripeAnswer = async () => ({ status: 200, body: {} });
const realFetch = globalThis.fetch;
globalThis.fetch = async (url, opts) => {
  stripeCalls.push({ url: String(url), opts });
  const a = await stripeAnswer(String(url), opts);
  return {
    ok: a.status >= 200 && a.status < 300,
    status: a.status,
    json: async () => a.body,
    text: async () => JSON.stringify(a.body),
  };
};

const { pool } = require('../db');
const billing = require('../lib/stripe_billing');
const billingRoutes = require('../routes/billing');

const MEMBER = 61;
const LINKED = 62;
pool.users.push({ id: MEMBER, email: 'sub@example.com', plan: 'free', token_epoch: 0 });
pool.users.push({ id: LINKED, email: 'tg@example.com', plan: 'free', token_epoch: 0,
  telegram_id: '424242', telegram_linked: true });
const TOKEN = jwt.sign({ user_id: MEMBER, email: 'sub@example.com' }, process.env.JWT_SECRET);
const TG_TOKEN = jwt.sign({ user_id: LINKED, email: 'tg@example.com' }, process.env.JWT_SECRET);
const SECRET = process.env.STRIPE_WEBHOOK_SECRET;
const NOW = () => Math.floor(Date.now() / 1000);

/** Stripe's signature, computed here independently of the code under test. */
function sign(raw, secret = SECRET, t = NOW()) {
  const v1 = crypto.createHmac('sha256', secret).update(`${t}.${raw}`, 'utf8').digest('hex');
  return `t=${t},v1=${v1}`;
}

let server;
let base;

test.before(async () => {
  const app = express();
  app.use('/api/billing', billingRoutes);
  // The global parser server.js mounts after the billing router.
  app.use(express.json({ limit: '1mb' }));
  server = http.createServer(app);
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  base = `http://127.0.0.1:${server.address().port}`;
});

test.after(() => {
  globalThis.fetch = realFetch;
  server.close();
});

test.beforeEach(() => {
  asked.length = 0;
  stripeCalls.length = 0;
  configured = true;
  botAnswer = async () => ({ status: 200, data: {} });
  stripeAnswer = async () => ({ status: 200, body: {} });
});

function call(method, p, { token, body, headers } = {}) {
  return new Promise((resolve, reject) => {
    const h = Object.assign({}, headers || {});
    if (token) h.Authorization = `Bearer ${token}`;
    let data = null;
    if (body !== undefined) {
      data = typeof body === 'string' ? body : JSON.stringify(body);
      h['Content-Type'] = h['Content-Type'] || 'application/json';
      h['Content-Length'] = Buffer.byteLength(data);
    }
    const req = http.request(base + p, { method, headers: h }, (res) => {
      let text = '';
      res.on('data', (c) => { text += c; });
      res.on('end', () => resolve({
        status: res.statusCode, body: text, cache: res.headers['cache-control'],
        json: () => JSON.parse(text),
      }));
    });
    req.on('error', reject);
    if (data) req.write(data);
    req.end();
  });
}

function withFlag(value, fn) {
  return async () => {
    const saved = process.env.STRIPE_BILLING_ENABLED;
    if (value === undefined) delete process.env.STRIPE_BILLING_ENABLED;
    else process.env.STRIPE_BILLING_ENABLED = value;
    try { await fn(); } finally {
      if (saved === undefined) delete process.env.STRIPE_BILLING_ENABLED;
      else process.env.STRIPE_BILLING_ENABLED = saved;
    }
  };
}

function event(type, object, id = 'evt_' + crypto.randomBytes(6).toString('hex'), created = NOW()) {
  return { id, type, created, data: { object } };
}

const SUB = {
  id: 'sub_1', object: 'subscription', customer: 'cus_1', status: 'active',
  cancel_at_period_end: false, current_period_end: 1_900_000_000,
  metadata: { member: 'web:61' },
};

// ── the switch ─────────────────────────────────────────────────────────────

test('the switch reads only 1 or true, and is off by default', () => {
  assert.equal(billing.FLAG, 'STRIPE_BILLING_ENABLED');
  assert.equal(billing.flagOn({}), false);
  for (const v of ['1', 'true', ' TRUE ']) assert.equal(billing.flagOn({ STRIPE_BILLING_ENABLED: v }), true, v);
  for (const v of ['yes', 'on', '0', 'false', '']) assert.equal(billing.flagOn({ STRIPE_BILLING_ENABLED: v }), false, v);
});

test('off: all three routes are 404, and neither the bot nor Stripe is asked', withFlag(undefined, async () => {
  for (const token of [undefined, TOKEN]) {
    assert.equal((await call('GET', '/api/billing/plan', { token })).status, 404);
    assert.equal((await call('POST', '/api/billing/checkout', { token, body: {} })).status, 404);
  }
  const raw = JSON.stringify(event('customer.subscription.updated', SUB));
  const hook = await call('POST', '/api/billing/webhook', { body: raw, headers: { 'Stripe-Signature': sign(raw) } });
  assert.equal(hook.status, 404, 'a correctly signed event is still 404 while billing is off');
  assert.deepEqual(asked, []);
  assert.deepEqual(stripeCalls, []);
}));

test('"yes" is not on for the website', withFlag('yes', async () => {
  assert.equal((await call('GET', '/api/billing/plan')).status, 404);
}));

// ── what is sold ───────────────────────────────────────────────────────────

test('the plan is Pro at 1500 euro cents a month unless the operator sets it', () => {
  assert.deepEqual(billing.proPlan({}), {
    tier: 'pro', name: 'Pro', currency: 'EUR', unit_amount: 1500, interval: 'month' });
  assert.equal(billing.proPlan({ STRIPE_PRO_EUR_CENTS: '1800' }).unit_amount, 1800);
  for (const bad of ['15.00', '0', '-1500', 'fifteen', '1e3']) {
    assert.equal(billing.proPlan({ STRIPE_PRO_EUR_CENTS: bad }), null, bad);
  }
});

test('on: the plan is public, carries no account money and says whether checkout is open', withFlag('1', async () => {
  const r = await call('GET', '/api/billing/plan');
  assert.equal(r.status, 200);
  const doc = r.json();
  assert.deepEqual(doc.plan, billing.proPlan({}));
  assert.equal(doc.checkout, true);
  assert.ok(!/usd|balance|pnl|equity/i.test(r.body));
  assert.deepEqual(asked, []);
}));

test('on, with no Stripe keys: the plan says checkout is not open', withFlag('1', async () => {
  const saved = process.env.STRIPE_SECRET_KEY;
  delete process.env.STRIPE_SECRET_KEY;
  try {
    assert.equal((await call('GET', '/api/billing/plan')).json().checkout, false);
    assert.equal((await call('POST', '/api/billing/checkout', { token: TOKEN, body: {} })).status, 503);
  } finally { process.env.STRIPE_SECRET_KEY = saved; }
  assert.deepEqual(stripeCalls, []);
}));

test('on, with a price that cannot be read: nothing is sold', withFlag('1', async () => {
  process.env.STRIPE_PRO_EUR_CENTS = 'fifteen';
  try {
    const r = await call('GET', '/api/billing/plan');
    assert.equal(r.status, 503);
    assert.equal(r.json().error, 'price_unreadable');
    assert.equal((await call('POST', '/api/billing/checkout', { token: TOKEN, body: {} })).status, 503);
  } finally { delete process.env.STRIPE_PRO_EUR_CENTS; }
  assert.deepEqual(stripeCalls, []);
}));

// ── checkout ───────────────────────────────────────────────────────────────

test('checkout needs a signed-in member', withFlag('1', async () => {
  assert.equal((await call('POST', '/api/billing/checkout', { body: {} })).status, 401);
  assert.deepEqual(stripeCalls, []);
}));

test('checkout opens a monthly Pro subscription for the member the bot says may have one', withFlag('1', async () => {
  botAnswer = async () => ({ status: 200, data: { eligible: true, reason: null } });
  stripeAnswer = async () => ({ status: 200, body: { id: 'cs_1', url: 'https://checkout.stripe.com/c/pay/cs_1' } });
  const r = await call('POST', '/api/billing/checkout', { token: TOKEN, body: {} });
  assert.equal(r.status, 200);
  assert.deepEqual(r.json(), { url: 'https://checkout.stripe.com/c/pay/cs_1' });
  assert.equal(r.cache, 'private, no-store');
  assert.deepEqual(asked, [['GET', '/billing/stripe/eligible?member=web%3A61']]);
  assert.equal(stripeCalls.length, 1);
  const { url, opts } = stripeCalls[0];
  assert.equal(url, 'https://api.stripe.com/v1/checkout/sessions');
  assert.equal(opts.method, 'POST');
  assert.equal(opts.headers.Authorization, 'Bearer ' + process.env.STRIPE_SECRET_KEY);
  assert.match(opts.headers['Idempotency-Key'], /^[A-Za-z0-9_-]{16,}$/);
  const form = new URLSearchParams(opts.body);
  assert.equal(form.get('mode'), 'subscription');
  assert.equal(form.get('line_items[0][quantity]'), '1');
  assert.equal(form.get('line_items[0][price_data][currency]'), 'eur');
  assert.equal(form.get('line_items[0][price_data][unit_amount]'), '1500');
  assert.equal(form.get('line_items[0][price_data][recurring][interval]'), 'month');
  assert.equal(form.get('metadata[member]'), 'web:61');
  assert.equal(form.get('subscription_data[metadata][member]'), 'web:61');
  assert.equal(form.get('customer_email'), 'sub@example.com');
  assert.equal(form.get('success_url'), 'https://www.example.test/pricing?checkout=done');
  assert.equal(form.get('cancel_url'), 'https://www.example.test/pricing?checkout=cancelled');
}));

test('a linked account subscribes as its Telegram id, the one the bot reads', withFlag('1', async () => {
  botAnswer = async () => ({ status: 200, data: { eligible: true, reason: null } });
  stripeAnswer = async () => ({ status: 200, body: { id: 'cs_2', url: 'https://checkout.stripe.com/c/pay/cs_2' } });
  await call('POST', '/api/billing/checkout', { token: TG_TOKEN, body: {} });
  assert.deepEqual(asked, [['GET', '/billing/stripe/eligible?member=424242']]);
  assert.equal(new URLSearchParams(stripeCalls[0].opts.body).get('metadata[member]'), '424242');
}));

test('a member who already holds Pro is refused, and Stripe is not asked', withFlag('1', async () => {
  for (const reason of ['subscribed', 'has_plan']) {
    botAnswer = async () => ({ status: 200, data: { eligible: false, reason } });
    const r = await call('POST', '/api/billing/checkout', { token: TOKEN, body: {} });
    assert.equal(r.status, 409, reason);
    assert.equal(r.json().reason, reason);
  }
  assert.deepEqual(stripeCalls, []);
}));

test('a bot that cannot say is not a yes: 503, and Stripe is not asked', withFlag('1', async () => {
  botAnswer = async () => { throw new Error('ECONNREFUSED 10.0.0.1:8080'); };
  let r = await call('POST', '/api/billing/checkout', { token: TOKEN, body: {} });
  assert.equal(r.status, 503);
  assert.ok(!r.body.includes('10.0.0.1'), 'an address is never passed on');
  botAnswer = async () => ({ status: 500, data: { detail: 'boom' } });
  assert.equal((await call('POST', '/api/billing/checkout', { token: TOKEN, body: {} })).status, 503);
  botAnswer = async () => ({ status: 200, data: { eligible: 'yes' } });
  assert.equal((await call('POST', '/api/billing/checkout', { token: TOKEN, body: {} })).status, 503);
  configured = false;
  assert.equal((await call('POST', '/api/billing/checkout', { token: TOKEN, body: {} })).status, 503);
  assert.deepEqual(stripeCalls, []);
}));

test('a Stripe that refuses is a 502 naming no Stripe text', withFlag('1', async () => {
  botAnswer = async () => ({ status: 200, data: { eligible: true, reason: null } });
  stripeAnswer = async () => ({ status: 400, body: { error: { message: 'Invalid API Key provided: sk_test_kkkk' } } });
  const r = await call('POST', '/api/billing/checkout', { token: TOKEN, body: {} });
  assert.equal(r.status, 502);
  assert.ok(!r.body.includes('sk_test'), 'a key-shaped string never reaches the page');
}));

// ── the signature ──────────────────────────────────────────────────────────

test('the signature is Stripe\'s: HMAC-SHA256 of "t.body", within five minutes', () => {
  const raw = '{"id":"evt_1"}';
  const t = 1_800_000_000;
  assert.equal(billing.verifySignature(raw, sign(raw, SECRET, t), SECRET, t), true);
  assert.equal(billing.verifySignature(Buffer.from(raw), sign(raw, SECRET, t), SECRET, t + 299), true);
  assert.equal(billing.verifySignature(raw, sign(raw, SECRET, t), SECRET, t + 301), false, 'replayed late');
  assert.equal(billing.verifySignature(raw + ' ', sign(raw, SECRET, t), SECRET, t), false, 'body changed');
  assert.equal(billing.verifySignature(raw, sign(raw, 'whsec_other', t), SECRET, t), false, 'other secret');
  // Stripe sends one v1 per active secret while a secret rolls.
  const two = `t=${t},v1=${'0'.repeat(64)},v1=${sign(raw, SECRET, t).split('v1=')[1]}`;
  assert.equal(billing.verifySignature(raw, two, SECRET, t), true);
  for (const bad of [undefined, '', 'v1=abc', `t=${t}`, `t=x,v1=${'0'.repeat(64)}`]) {
    assert.equal(billing.verifySignature(raw, bad, SECRET, t), false, String(bad));
  }
  assert.equal(billing.verifySignature(raw, sign(raw, SECRET, t), '', t), false, 'no secret, no event');
});

test('an unsigned or wrongly signed event is 400, and the bot hears nothing', withFlag('1', async () => {
  const raw = JSON.stringify(event('customer.subscription.updated', SUB));
  assert.equal((await call('POST', '/api/billing/webhook', { body: raw })).status, 400);
  const forged = await call('POST', '/api/billing/webhook', {
    body: raw, headers: { 'Stripe-Signature': sign(raw, 'whsec_attacker') } });
  assert.equal(forged.status, 400);
  const tampered = await call('POST', '/api/billing/webhook', {
    body: raw.replace('"active"', '"trialing"'), headers: { 'Stripe-Signature': sign(raw) } });
  assert.equal(tampered.status, 400);
  assert.deepEqual(asked, []);
}));

// ── what each event says ───────────────────────────────────────────────────

test('subscription.updated: the status, the period end, and whether it renews', async () => {
  const e = event('customer.subscription.updated', SUB, 'evt_u', 1_800_000_100);
  assert.deepEqual(await billing.syncFromEvent(e, {}), { sync: {
    member: 'web:61', event_id: 'evt_u', created: 1_800_000_100, subscription: 'sub_1',
    customer: 'cus_1', status: 'active', until: 1_900_000_000, renews: true } });
  const cancelling = Object.assign({}, SUB, { cancel_at_period_end: true });
  assert.equal((await billing.syncFromEvent(event('customer.subscription.updated', cancelling), {})).sync.renews, false);
  // Newer API versions keep the period end on the subscription item.
  const itemised = Object.assign({}, SUB, { current_period_end: undefined,
    items: { data: [{ current_period_end: 1_900_000_500 }] } });
  assert.equal((await billing.syncFromEvent(event('customer.subscription.updated', itemised), {})).sync.until, 1_900_000_500);
});

test('an active subscription whose period end cannot be read is not synced as Pro', async () => {
  const noEnd = Object.assign({}, SUB, { current_period_end: undefined });
  const got = await billing.syncFromEvent(event('customer.subscription.updated', noEnd), {});
  assert.deepEqual(got, { unreadable: 'period_end' });
});

test('subscription.deleted ends it, whatever status it carries', async () => {
  const gone = Object.assign({}, SUB, { status: 'canceled' });
  const got = (await billing.syncFromEvent(event('customer.subscription.deleted', gone), {})).sync;
  assert.equal(got.status, 'canceled');
  assert.equal(got.until, null);
  const odd = Object.assign({}, SUB, { status: 'active' });
  assert.equal((await billing.syncFromEvent(event('customer.subscription.deleted', odd), {})).sync.status, 'canceled');
});

test('invoice.payment_failed ends it, on either API shape, for the member its subscription names', async () => {
  const old = { id: 'in_1', object: 'invoice', subscription: 'sub_1', customer: 'cus_1',
    subscription_details: { metadata: { member: 'web:61' } } };
  const got = (await billing.syncFromEvent(event('invoice.payment_failed', old, 'evt_f', 5), {
    fetchSubscription: async () => { throw new Error('the snapshot names the member'); } })).sync;
  assert.deepEqual(got, { member: 'web:61', event_id: 'evt_f', created: 5, subscription: 'sub_1',
    customer: 'cus_1', status: 'payment_failed', until: null, renews: false });
  // A snapshot without the member: the subscription is read back from Stripe for it.
  const basil = { id: 'in_2', object: 'invoice', customer: 'cus_1',
    parent: { subscription_details: { subscription: 'sub_1', metadata: {} } } };
  const fetched = [];
  const g2 = (await billing.syncFromEvent(event('invoice.payment_failed', basil), {
    fetchSubscription: async (id) => { fetched.push(id); return SUB; } })).sync;
  assert.deepEqual(fetched, ['sub_1']);
  assert.equal(g2.subscription, 'sub_1');
  assert.equal(g2.member, 'web:61');
  // A subscription our checkout did not open names no member of ours: ignored.
  assert.deepEqual(await billing.syncFromEvent(event('invoice.payment_failed', basil), {
    fetchSubscription: async () => Object.assign({}, SUB, { metadata: {} }) }), { ignore: 'not_ours' });
  const oneOff = { id: 'in_3', object: 'invoice', customer: 'cus_1' };
  assert.deepEqual(await billing.syncFromEvent(event('invoice.payment_failed', oneOff), {}),
    { ignore: 'not_a_subscription' });
});

test('checkout.session.completed reads the subscription it opened from Stripe', async () => {
  const session = { id: 'cs_1', object: 'checkout.session', mode: 'subscription', payment_status: 'paid',
    subscription: 'sub_1', customer: 'cus_1', metadata: { member: 'web:61' } };
  const fetched = [];
  const got = (await billing.syncFromEvent(event('checkout.session.completed', session, 'evt_c', 9), {
    fetchSubscription: async (id) => { fetched.push(id); return SUB; } })).sync;
  assert.deepEqual(fetched, ['sub_1']);
  assert.deepEqual(got, { member: 'web:61', event_id: 'evt_c', created: 9, subscription: 'sub_1',
    customer: 'cus_1', status: 'active', until: 1_900_000_000, renews: true });
  for (const [k, v] of [['mode', 'payment'], ['payment_status', 'unpaid']]) {
    const other = Object.assign({}, session, { [k]: v });
    const r = await billing.syncFromEvent(event('checkout.session.completed', other), {
      fetchSubscription: async () => { throw new Error('must not be asked'); } });
    assert.ok(r.ignore, k);
  }
});

test('the session\'s own member wins over the subscription\'s', async () => {
  const session = { id: 'cs_1', mode: 'subscription', payment_status: 'paid', subscription: 'sub_1',
    customer: 'cus_1', metadata: { member: '424242' } };
  const got = (await billing.syncFromEvent(event('checkout.session.completed', session), {
    fetchSubscription: async () => Object.assign({}, SUB, { metadata: {} }) })).sync;
  assert.equal(got.member, '424242');
});

test('a member key that is not one of ours is not passed on: the event is not ours', async () => {
  const forged = Object.assign({}, SUB, { metadata: { member: '../admin' } });
  for (const type of ['customer.subscription.updated', 'customer.subscription.deleted']) {
    assert.deepEqual(await billing.syncFromEvent(event(type, forged), {}), { ignore: 'not_ours' }, type);
    assert.deepEqual(await billing.syncFromEvent(event(type, Object.assign({}, SUB, { metadata: {} })), {}),
      { ignore: 'not_ours' }, type);
  }
  const session = { id: 'cs_1', mode: 'subscription', payment_status: 'paid', subscription: 'sub_1',
    customer: 'cus_1', metadata: {} };
  assert.deepEqual(await billing.syncFromEvent(event('checkout.session.completed', session), {
    fetchSubscription: async () => Object.assign({}, SUB, { metadata: {} }) }), { ignore: 'not_ours' });
});

test('an event type this server does not sell on is ignored', async () => {
  assert.deepEqual(await billing.syncFromEvent(event('charge.refunded', {}), {}), { ignore: 'type' });
});

// ── the webhook ────────────────────────────────────────────────────────────

async function deliver(e) {
  const raw = JSON.stringify(e);
  return call('POST', '/api/billing/webhook', { body: raw, headers: { 'Stripe-Signature': sign(raw) } });
}

test('a verified event reaches the bot as what it says', withFlag('1', async () => {
  botAnswer = async () => ({ status: 200, data: { ok: true, reason: 'applied', tier: 'pro' } });
  const e = event('customer.subscription.updated', SUB, 'evt_ok', 1_800_000_000);
  const r = await deliver(e);
  assert.equal(r.status, 200);
  assert.deepEqual(r.json(), { received: true, reason: 'applied' });
  assert.deepEqual(asked, [['POST', '/billing/stripe/sync', {
    member: 'web:61', event_id: 'evt_ok', created: 1_800_000_000, subscription: 'sub_1',
    customer: 'cus_1', status: 'active', until: 1_900_000_000, renews: true }]]);
}));

test('the same event delivered twice is answered 200 both times and applied once by the bot', withFlag('1', async () => {
  const seen = new Set();
  botAnswer = async (_m, _p, b) => {
    const dup = seen.has(b.event_id);
    seen.add(b.event_id);
    return { status: 200, data: { ok: true, reason: dup ? 'duplicate' : 'applied' } };
  };
  const e = event('customer.subscription.deleted', Object.assign({}, SUB, { status: 'canceled' }), 'evt_twice');
  const first = await deliver(e);
  const second = await deliver(e);
  assert.equal(first.status, 200);
  assert.equal(second.status, 200);
  assert.equal(first.json().reason, 'applied');
  assert.equal(second.json().reason, 'duplicate');
  assert.equal(asked.length, 2, 'the bot, not the website, is where one event applies once');
  assert.equal(asked[0][2].event_id, asked[1][2].event_id);
}));

test('a bot that cannot be reached is a 503, so Stripe delivers again', withFlag('1', async () => {
  for (const answer of [
    async () => { throw new Error('socket hang up'); },
    async () => ({ status: 503, data: { reason: 'unreadable', detail: 'OSError' } }),
  ]) {
    botAnswer = answer;
    assert.equal((await deliver(event('customer.subscription.updated', SUB))).status, 503);
  }
  configured = false;
  assert.equal((await deliver(event('customer.subscription.updated', SUB))).status, 503);
}));

test('a Stripe that cannot be read back is a 503 too', withFlag('1', async () => {
  stripeAnswer = async () => ({ status: 500, body: {} });
  const session = { id: 'cs_1', mode: 'subscription', payment_status: 'paid', subscription: 'sub_1',
    customer: 'cus_1', metadata: { member: 'web:61' } };
  assert.equal((await deliver(event('checkout.session.completed', session))).status, 503);
  assert.deepEqual(asked, [], 'nothing is synced from a subscription nobody could read');
  assert.equal(stripeCalls[0].url, 'https://api.stripe.com/v1/subscriptions/sub_1');
}));

test('an event the bot can never apply is acknowledged, not retried for three days', withFlag('1', async () => {
  for (const [status, reason] of [[404, 'no_member'], [409, 'other_subscription'], [400, 'bad_event']]) {
    botAnswer = async () => ({ status, data: { ok: false, reason } });
    const r = await deliver(event('customer.subscription.updated', SUB));
    assert.equal(r.status, 200, reason);
    assert.deepEqual(r.json(), { received: true, reason });
  }
  // A member the bot no longer authorises (its member guard's 403) is final too.
  botAnswer = async () => ({ status: 403, data: { error: 'not_authorized', detail: 'x' } });
  const refused = await deliver(event('customer.subscription.updated', SUB));
  assert.equal(refused.status, 200);
  assert.deepEqual(refused.json(), { received: true, reason: 'not_authorized' });
  // The other arm: a rate limit is not final, so Stripe delivers again.
  botAnswer = async () => ({ status: 429, data: { error: 'rate_limited' } });
  assert.equal((await deliver(event('customer.subscription.updated', SUB))).status, 503);
}));

test('an ignored type is acknowledged and the bot is not asked', withFlag('1', async () => {
  const r = await deliver(event('charge.refunded', {}));
  assert.equal(r.status, 200);
  assert.deepEqual(r.json(), { received: true, ignored: 'type' });
  assert.deepEqual(asked, []);
}));

test('a signed body that is not JSON is 400', withFlag('1', async () => {
  const raw = 'not json';
  const r = await call('POST', '/api/billing/webhook', { body: raw, headers: { 'Stripe-Signature': sign(raw) } });
  assert.equal(r.status, 400);
}));

// ── where it is mounted ────────────────────────────────────────────────────

test('server.js mounts billing before the global JSON parser, so the webhook reads raw bytes', () => {
  const { codeOnly } = require('./helpers/code_only');
  const src = codeOnly(fs.readFileSync(path.join(__dirname, '..', 'server.js'), 'utf8'));
  const mount = src.indexOf("app.use('/api/billing', require('./routes/billing'))");
  const parser = src.indexOf("app.use(express.json({ limit: '1mb' }))");
  assert.ok(mount > 0, 'the billing router is mounted');
  assert.equal(src.indexOf("app.use('/api/billing'", mount + 1), -1, 'mounted once');
  assert.ok(parser > mount, 'and before the 1mb parser that would consume the webhook body');
});

// ── the card on /pricing ───────────────────────────────────────────────────

const billingModel = require('../public/js/billing-model');
const pricingFlag = require('../lib/pricing_flag');
const PUBLIC = path.join(__dirname, '..', 'public');

test('the card is drawn from the server\'s plan, and an unreadable plan draws nothing', () => {
  const doc = { plan: billing.proPlan({}), checkout: true };
  const view = billingModel.readPlan(doc);
  const html = billingModel.planHtml(view);
  assert.ok(html.includes('€15'), 'the price the server sells');
  assert.ok(html.includes('a month, renews until you cancel'));
  assert.ok(html.includes('id="billing-subscribe"'), 'checkout is open: a button');
  // The other arm: a different server price is the one drawn.
  const other = billingModel.planHtml(billingModel.readPlan({
    plan: billing.proPlan({ STRIPE_PRO_EUR_CENTS: '1850' }), checkout: true }));
  assert.ok(other.includes('€18.50') && !other.includes('€15<'));
  // Checkout not open: the price, no button.
  const shut = billingModel.planHtml(billingModel.readPlan({ plan: billing.proPlan({}), checkout: false }));
  assert.ok(!shut.includes('billing-subscribe'));
  assert.ok(shut.includes('Card payments are not open yet.'));
  for (const bad of [
    null, [], {}, { plan: billing.proPlan({}) },
    { plan: Object.assign({}, billing.proPlan({}), { unit_amount: 0 }), checkout: true },
    { plan: Object.assign({}, billing.proPlan({}), { unit_amount: '1500' }), checkout: true },
    { plan: Object.assign({}, billing.proPlan({}), { currency: 'USD' }), checkout: true },
    { plan: Object.assign({}, billing.proPlan({}), { interval: 'year' }), checkout: true },
    { plan: Object.assign({}, billing.proPlan({}), { tier: 'elite' }), checkout: true },
    { plan: billing.proPlan({}), checkout: 'yes' },
  ]) {
    assert.throws(() => billingModel.readPlan(bad), /plan unreadable/, JSON.stringify(bad));
  }
});

test('what the server sends is escaped before it is drawn', () => {
  const plan = Object.assign({}, billing.proPlan({}), { name: 'Pro<img src=x onerror=alert(1)>' });
  const html = billingModel.planHtml(billingModel.readPlan({ plan, checkout: true }));
  assert.ok(!html.includes('<img src=x'));
  assert.ok(html.includes('&lt;img src=x'));
});

test('each checkout answer has its own sentence, and a failure says nothing was charged', () => {
  assert.match(billingModel.checkoutMessage(401, {}), /Sign in/);
  assert.match(billingModel.checkoutMessage(409, { reason: 'subscribed' }), /already have a card subscription/);
  assert.match(billingModel.checkoutMessage(409, { reason: 'has_plan' }), /already hold Pro or a higher plan/);
  assert.match(billingModel.checkoutMessage(409, { reason: 'something_new' }), /would add nothing/);
  assert.match(billingModel.checkoutMessage(403, {}), /not admitted/);
  for (const s of [0, 502, 503]) assert.match(billingModel.checkoutMessage(s, null), /Nothing was charged/, String(s));
  assert.match(billingModel.returnNotice('?checkout=done'), /as soon as Stripe confirms/);
  assert.match(billingModel.returnNotice('?checkout=cancelled'), /Nothing was charged/);
  assert.equal(billingModel.returnNotice('?checkout=<script>'), '');
  assert.equal(billingModel.returnNotice(''), '');
});

test('the page carries no card price of its own', () => {
  const { codeOnly } = require('./helpers/code_only');
  const PRICE = /€\s?1[0-9]\b|\b1500\b|\b15\.00\b/;
  for (const f of ['pricing.html', 'js/billing-model.js', 'js/pricing-page.js']) {
    const raw = fs.readFileSync(path.join(PUBLIC, f), 'utf8');
    const src = f.endsWith('.js') ? codeOnly(raw) : raw;
    assert.ok(!PRICE.test(src), `${f} writes a card price`);
  }
  // The check can see one: the server's price, drawn, is found.
  assert.ok(PRICE.test(billingModel.planHtml(billingModel.readPlan({ plan: billing.proPlan({}), checkout: true }))));
});

test('/pricing has a place for the card and loads its model, with fresh cache-busters', () => {
  const page = fs.readFileSync(path.join(PUBLIC, 'pricing.html'), 'utf8');
  assert.ok(page.includes('id="billing-out"'));
  assert.match(page, /<script src="\/js\/billing-model\.js\?v=\d+"><\/script>/);
  assert.ok(page.indexOf('/js/billing-model.js') < page.indexOf('/js/pricing-page.js'), 'the model before the page');
  assert.ok(!page.includes('/js/pricing-page.js?v=1"'), 'the changed page script has a new ?v=');
  assert.ok(!page.includes('/js/pricing-model.js?v=1"'), 'the changed model has a new ?v=');
  assert.ok(pricingFlag.GATED_PATHS.has('/js/billing-model.js'), 'the card script is hidden with the page');
});

test('no word "safe" and no token mention in the card or its sentences', () => {
  const BANNED = [/safe/i, /token/i, /rclaw/i, /\bstak(e|ing)\b/i];
  const src = fs.readFileSync(path.join(PUBLIC, 'js', 'billing-model.js'), 'utf8');
  const drawn = [
    billingModel.planHtml(billingModel.readPlan({ plan: billing.proPlan({}), checkout: true })),
    billingModel.planHtml(billingModel.readPlan({ plan: billing.proPlan({}), checkout: false })),
    ...[0, 401, 403, 409, 503].map((s) => billingModel.checkoutMessage(s, { reason: 'subscribed' })),
    billingModel.returnNotice('?checkout=done'), billingModel.returnNotice('?checkout=cancelled'),
  ];
  for (const text of [src, ...drawn]) {
    for (const word of BANNED) assert.ok(!word.test(text), `says ${word}`);
  }
});

// ── the page opens with either switch ─────────────────────────────────────

function pageApp() {
  const app = express();
  app.use(pricingFlag.pageGate);
  app.get('/pricing', (req, res) => { pricingFlag.sendPage(req, res); });
  app.get('/js/billing-model.js', (_req, res) => { res.type('js').send('/* model */'); });
  return new Promise((resolve) => {
    const s = app.listen(0, '127.0.0.1', () => resolve(s));
  });
}

function getFrom(s, p) {
  return new Promise((resolve, reject) => {
    http.get(`http://127.0.0.1:${s.address().port}${p}`, (res) => {
      let d = '';
      res.on('data', (c) => { d += c; });
      res.on('end', () => resolve({ status: res.statusCode, body: d }));
    }).on('error', reject);
  });
}

test('/pricing is public when card billing is on, though Stars payments are off', async () => {
  const savedStars = process.env.STARS_PAYMENTS_ENABLED;
  const savedCard = process.env.STRIPE_BILLING_ENABLED;
  delete process.env.STARS_PAYMENTS_ENABLED;
  const s = await pageApp();
  try {
    delete process.env.STRIPE_BILLING_ENABLED;
    assert.equal((await getFrom(s, '/pricing')).status, 404, 'both off: 404');
    assert.equal((await getFrom(s, '/js/billing-model.js')).status, 404);
    process.env.STRIPE_BILLING_ENABLED = '1';
    const page = await getFrom(s, '/pricing');
    assert.equal(page.status, 200, 'card on: the page is public');
    assert.ok(!page.body.includes('Admin preview'), 'and not a preview');
    assert.equal((await getFrom(s, '/js/billing-model.js')).status, 200);
    process.env.STRIPE_BILLING_ENABLED = 'yes';
    assert.equal((await getFrom(s, '/pricing')).status, 404, '"yes" is off');
  } finally {
    s.close();
    if (savedStars === undefined) delete process.env.STARS_PAYMENTS_ENABLED;
    else process.env.STARS_PAYMENTS_ENABLED = savedStars;
    if (savedCard === undefined) delete process.env.STRIPE_BILLING_ENABLED;
    else process.env.STRIPE_BILLING_ENABLED = savedCard;
  }
});

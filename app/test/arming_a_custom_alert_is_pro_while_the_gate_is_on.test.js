'use strict';
/**
 * Arming a new custom alert is Pro while the ladder is enforced, in the one
 * place both alert doors write: `lib/alerts.js` createAlert. Telegram
 * /price_alert reaches it through the bot's card route (routes/sync.js) and
 * the dashboard panel through POST /api/alerts, so the gate is asked once.
 *
 * The website's own TIER_GATE_ENABLED (web.env), off by default, decides
 * whether it asks at all: off, an alert arms exactly as before and the bot is
 * not asked, so an alert still arms while the bot is down. On, it asks the
 * bot (GET /gateway/tier/check, tier_gate.check_user) for the member the bot
 * keys on: the linked Telegram id, or `web:<uid>`.
 *
 * Free at every tier: listing alerts, deleting them, and every alert already
 * armed, which keeps firing. A plan that cannot be read is said, never sold:
 * "could not be read" is not "upgrade". The refusal is shown in Telegram too,
 * so it names no card payment and no website price.
 */
process.env.JWT_SECRET = 'j'.repeat(64);
process.env.WEB_GATEWAY_SECRET = 'g'.repeat(64);
delete process.env.DATABASE_URL;
delete process.env.TIER_GATE_ENABLED;

const test = require('node:test');
const assert = require('node:assert/strict');

const gateway = require('../lib/gateway');
let configured = true;
const asked = [];
let botAnswer = async () => ({ status: 200, data: { allowed: true, reason: 'ok', tier: 'pro', tier_name: 'Pro' } });
gateway.isConfigured = () => configured;
gateway.getGateway = async (p) => { asked.push(p); return botAnswer(p); };

const { pool } = require('../db');
const alerts = require('../lib/alerts');

alerts.setTickerFetcher(async () => ({ BTCUSDT: { price: 98_000, change: -2.5 } }));

const WEB_ONLY = 71;
const LINKED = 72;
pool.users.push({ id: WEB_ONLY, email: 'a71@example.com', plan: 'free', token_epoch: 0 });
pool.users.push({ id: LINKED, email: 'a72@example.com', plan: 'free', token_epoch: 0,
  telegram_id: '737373', telegram_linked: true });

const ARM = { base: 'BTC', metric: 'price', op: '<', threshold: 90_000 };

async function armedCount(uid) {
  return (await alerts.listAlerts(uid)).filter((a) => Number(a.active)).length;
}

function withGate(value, fn) {
  return async () => {
    const saved = process.env.TIER_GATE_ENABLED;
    if (value === undefined) delete process.env.TIER_GATE_ENABLED;
    else process.env.TIER_GATE_ENABLED = value;
    asked.length = 0;
    configured = true;
    botAnswer = async () => ({ status: 200, data: { allowed: true, reason: 'ok', tier: 'pro', tier_name: 'Pro' } });
    try { await fn(); } finally {
      if (saved === undefined) delete process.env.TIER_GATE_ENABLED;
      else process.env.TIER_GATE_ENABLED = saved;
    }
  };
}

test('the website switch reads only 1 or true, and is off by default', () => {
  assert.equal(alerts.tierGateOn({}), false);
  for (const v of ['1', 'true', ' TRUE ']) assert.equal(alerts.tierGateOn({ TIER_GATE_ENABLED: v }), true, v);
  for (const v of ['yes', 'on', '0', 'false', '']) assert.equal(alerts.tierGateOn({ TIER_GATE_ENABLED: v }), false, v);
});

test('off: an alert arms as before, and the bot is not asked', withGate(undefined, async () => {
  configured = false;   // a bot that is not even configured changes nothing while off
  const before = await armedCount(WEB_ONLY);
  const r = await alerts.createAlert(WEB_ONLY, ARM);
  assert.equal(r.ok, true, r.error);
  assert.equal(await armedCount(WEB_ONLY), before + 1);
  assert.deepEqual(asked, []);
}));

test('on: the bot is asked for custom_alerts, for the member it keys on', withGate('1', async () => {
  assert.equal((await alerts.createAlert(WEB_ONLY, ARM)).ok, true);
  assert.equal((await alerts.createAlert(LINKED, ARM)).ok, true);
  assert.deepEqual(asked, [
    '/tier/check?telegram_id=web%3A71&feature=custom_alerts',
    '/tier/check?telegram_id=737373&feature=custom_alerts',
  ]);
}));

test('on: a member below the tier is refused, told the tier, and nothing is armed', withGate('true', async () => {
  botAnswer = async () => ({ status: 200, data: { allowed: false, reason: 'insufficient', tier: 'pro', tier_name: 'Pro' } });
  const before = await armedCount(WEB_ONLY);
  const r = await alerts.createAlert(WEB_ONLY, ARM);
  assert.equal(r.ok, false);
  assert.match(r.error, /^Arming a new alert is a Pro feature\./);
  assert.match(r.error, /already armed keep working/);
  assert.match(r.error, /list and delete them/);
  assert.equal(await armedCount(WEB_ONLY), before, 'nothing was armed');
  // The tier is the bot's, not a word written here.
  botAnswer = async () => ({ status: 200, data: { allowed: false, reason: 'insufficient', tier: 'elite', tier_name: 'Elite' } });
  assert.match((await alerts.createAlert(WEB_ONLY, ARM)).error, /^Arming a new alert is an Elite feature\./);
}));

test('on: a plan that cannot be read is said, not sold, and nothing is armed', withGate('1', async () => {
  const before = await armedCount(WEB_ONLY);
  const cases = [
    async () => { throw new Error('ECONNREFUSED'); },
    async () => ({ status: 503, data: {} }),
    async () => ({ status: 200, data: {} }),
    async () => ({ status: 200, data: { allowed: 'yes' } }),
    async () => ({ status: 200, data: { allowed: false, reason: 'tier_unreadable', tier: 'pro', tier_name: 'Pro' } }),
    async () => ({ status: 200, data: { allowed: false, reason: 'unavailable', tier: 'pro', tier_name: 'Pro' } }),
    async () => ({ status: 200, data: { allowed: false, reason: 'insufficient', tier: 'pro', tier_name: '<b>Pro' } }),
  ];
  for (const answer of cases) {
    botAnswer = answer;
    const r = await alerts.createAlert(WEB_ONLY, ARM);
    assert.equal(r.ok, false);
    assert.match(r.error, /could not be read just now/);
    assert.ok(!/feature/.test(r.error), 'never an upgrade line for an unread plan');
  }
  configured = false;
  assert.match((await alerts.createAlert(WEB_ONLY, ARM)).error, /could not be read just now/);
  assert.equal(await armedCount(WEB_ONLY), before);
}));

test('on: listing and deleting stay free, and the bot is not asked', withGate('1', async () => {
  botAnswer = async () => ({ status: 200, data: { allowed: false, reason: 'insufficient', tier: 'pro', tier_name: 'Pro' } });
  const rows = await alerts.listAlerts(WEB_ONLY);
  assert.ok(rows.length > 0, 'the fixture holds alerts armed earlier');
  assert.equal(await alerts.deleteAlert(WEB_ONLY, rows[0].id), true);
  const list = await alerts.maybeHandleAlertChat(WEB_ONLY, 'show my alerts', { channel: 'telegram' });
  assert.equal(list.intent, 'alert_list');
  assert.deepEqual(asked, []);
}));

test('on: both doors meet the same refusal, in words fit for Telegram', withGate('1', async () => {
  botAnswer = async () => ({ status: 200, data: { allowed: false, reason: 'insufficient', tier: 'pro', tier_name: 'Pro' } });
  const card = await alerts.maybeHandleAlertChat(LINKED, 'tell me when BTC drops below 90k', { channel: 'telegram' });
  assert.equal(card.intent, 'alert_error');
  assert.match(card.reply_html, /Arming a new alert is a Pro feature\./);
  for (const banned of [/stripe/i, /€/, /eur\b/i, /\/pricing/, /card/i, /humanoid-traders/i, /subscri/i]) {
    assert.ok(!banned.test(card.reply_html), `the refusal says ${banned}`);
  }
}));

test('an alert armed before the gate went on keeps firing', withGate('1', async () => {
  botAnswer = async () => ({ status: 200, data: { allowed: false, reason: 'insufficient', tier: 'pro', tier_name: 'Pro' } });
  const n = await alerts.runOnce(async () => {});
  assert.equal(typeof n, 'number');
  assert.deepEqual(asked, [], 'the engine never asks the gate');
}));

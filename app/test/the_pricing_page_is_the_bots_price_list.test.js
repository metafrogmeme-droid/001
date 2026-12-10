'use strict';
/**
 * /pricing is the bot's price list, behind the website's own
 * STARS_PAYMENTS_ENABLED, off by default.
 *
 * Off, the page, its scripts and GET /api/pricing are 404 for the public,
 * the same answer as a path this server does not have, and the bot is not
 * asked. The operator gets the page with "Admin preview. Not public."
 *
 * The page keeps no price of its own. Every price, every line a plan adds
 * and every "on sale" is the bot's (`stars.price_list`, relayed from
 * GET /gateway/public/pricing). The bot's answer the suite reads is
 * app/test/fixtures/pricing_lists.json, which
 * tests/test_the_price_list_is_what_upgrade_charges.py makes from the bot's
 * own code, so the shapes cannot drift apart.
 *
 * Unreadable is never a price: a list that cannot be read is a 503 and the
 * page's error state, never an empty list and never a default.
 *
 * Whether a price is still the placeholder is the operator's to read: the
 * public reads the price /upgrade charges.
 *
 * And, from the request: no word "safe" and no mention of a token anywhere
 * the page or its payload says something to a reader.
 */
process.env.JWT_SECRET = 'j'.repeat(64);
process.env.WEB_GATEWAY_SECRET = 'g'.repeat(64);
delete process.env.DATABASE_URL;
delete process.env.STARS_PAYMENTS_ENABLED;

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const express = require('express');
const jwt = require('jsonwebtoken');

// Stub the gateway BEFORE the route requires it.
const gateway = require('../lib/gateway');
let configured = true;
let answer = null;
const asked = [];
gateway.isConfigured = () => configured;
gateway.getGateway = async (p) => {
  asked.push(p);
  if (answer instanceof Error) throw answer;
  return answer;
};

const { pool } = require('../db');
const flag = require('../lib/pricing_flag');
const preview = require('../lib/admin_preview');
const model = require('../public/js/pricing-model');
const pricingRoutes = require('../routes/pricing');

const LISTS = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures', 'pricing_lists.json'), 'utf8'));
const PUBLIC = path.join(__dirname, '..', 'public');
const PAGE_FILES = ['pricing.html', 'js/pricing-page.js', 'js/pricing-model.js'];

const OPERATOR = 51;
const STRANGER = 52;
pool.users.push({ id: OPERATOR, email: 'pricing-op@example.com', plan: 'admin', token_epoch: 0 });
pool.users.push({ id: STRANGER, email: 'pricing-free@example.com', plan: 'free', token_epoch: 0 });
const OP = jwt.sign({ user_id: OPERATOR, email: 'pricing-op@example.com' }, process.env.JWT_SECRET);
const FREE = jwt.sign({ user_id: STRANGER, email: 'pricing-free@example.com' }, process.env.JWT_SECRET);
const BANNER = 'Admin preview. Not public.';

function botSays(doc) {
  answer = { status: 200, data: JSON.parse(JSON.stringify(doc)) };
}

let server;
let base;

test.before(async () => {
  const app = express();
  app.use(flag.pageGate);
  app.get('/pricing', (req, res) => { flag.sendPage(req, res); });
  app.get('/js/pricing-page.js', (_req, res) => { res.type('js').send('/* page */'); });
  app.get('/js/pricing-model.js', (_req, res) => { res.type('js').send('/* model */'); });
  app.use('/api/pricing', pricingRoutes);
  await new Promise((resolve) => { server = app.listen(0, '127.0.0.1', resolve); });
  base = `http://127.0.0.1:${server.address().port}`;
});

test.after(() => { if (server) server.close(); });

function call(p, token) {
  return new Promise((resolve, reject) => {
    const req = http.request(`${base}${p}`, {
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    }, (res) => {
      let d = '';
      res.on('data', (c) => { d += c; });
      res.on('end', () => resolve({
        status: res.statusCode,
        type: String(res.headers['content-type'] || ''),
        cache: String(res.headers['cache-control'] || ''),
        body: d,
        json() { return JSON.parse(d); },
      }));
    });
    req.on('error', reject);
    req.end();
  });
}

function withFlag(value, fn) {
  return async () => {
    const saved = process.env.STARS_PAYMENTS_ENABLED;
    if (value === undefined) delete process.env.STARS_PAYMENTS_ENABLED;
    else process.env.STARS_PAYMENTS_ENABLED = value;
    configured = true;
    asked.length = 0;
    try {
      await fn();
    } finally {
      if (saved === undefined) delete process.env.STARS_PAYMENTS_ENABLED;
      else process.env.STARS_PAYMENTS_ENABLED = saved;
    }
  };
}

// ── the flag ───────────────────────────────────────────────────────────────

test('the flag reads only 1 and true, and is registered for the operator preview', () => {
  assert.equal(flag.FLAG, 'STARS_PAYMENTS_ENABLED');
  assert.equal(flag.flagOn({}), false);
  assert.equal(flag.flagOn({ STARS_PAYMENTS_ENABLED: '' }), false);
  assert.equal(flag.flagOn({ STARS_PAYMENTS_ENABLED: '0' }), false);
  assert.equal(flag.flagOn({ STARS_PAYMENTS_ENABLED: 'yes' }), false);
  assert.equal(flag.flagOn({ STARS_PAYMENTS_ENABLED: 'on' }), false);
  assert.equal(flag.flagOn({ STARS_PAYMENTS_ENABLED: '1' }), true);
  assert.equal(flag.flagOn({ STARS_PAYMENTS_ENABLED: ' TRUE ' }), true);
  assert.equal(flag.gate(false, false), 'deny');
  assert.equal(flag.gate(false, true), 'preview');
  assert.equal(flag.gate(true, false), 'open');
  assert.equal(preview.publicOn('STARS_PAYMENTS_ENABLED', {}), false);
  assert.equal(preview.publicOn('STARS_PAYMENTS_ENABLED', { STARS_PAYMENTS_ENABLED: '1' }), true);
});

test('off: 404 for the public, and the bot is not asked', withFlag(undefined, async () => {
  botSays(LISTS.open);
  for (const token of [undefined, FREE]) {
    for (const p of ['/pricing', '/pricing.html', '/js/pricing-page.js', '/js/pricing-model.js']) {
      const r = await call(p, token);
      assert.equal(r.status, 404, p);
      assert.equal(r.body, 'Not found', p);
    }
    const api = await call('/api/pricing', token);
    assert.equal(api.status, 404);
    assert.ok(!api.body.includes('1000'));
  }
  assert.deepEqual(asked, [], 'a 404 asks the bot nothing');
}));

test('"yes" is not on for the website, though the bot reads it', withFlag('yes', async () => {
  assert.equal((await call('/pricing', FREE)).status, 404);
}));

test('off: the operator gets the page and the list, marked as a preview', withFlag(undefined, async () => {
  botSays(LISTS.open);
  const page = await call('/pricing', OP);
  assert.equal(page.status, 200);
  assert.match(page.type, /html/);
  assert.equal(page.cache, 'no-cache');
  assert.ok(page.body.includes('<p class="pricing-banner" role="status">' + BANNER + '</p>'));
  assert.ok(!page.body.includes('<!--PRICING_BANNER-->'));
  assert.equal((await call('/js/pricing-page.js', OP)).status, 200);
  assert.equal((await call('/js/pricing-model.js', OP)).status, 200);

  const api = await call('/api/pricing', OP);
  assert.equal(api.status, 200);
  assert.equal(api.cache, 'private, no-store');
  const doc = api.json();
  assert.equal(doc.banner, BANNER);
  assert.deepEqual(asked, ['/public/pricing']);
  const pro = doc.tiers.find((t) => t.tier === 'pro');
  assert.equal(pro.stars, 1000);
  assert.equal(pro.price_source, 'placeholder', 'the operator reads that this is still the placeholder');
}));

test('on: the page and the list are public, and the placeholder mark is the operator\'s', withFlag('1', async () => {
  botSays(LISTS.open);
  const page = await call('/pricing', FREE);
  assert.equal(page.status, 200);
  assert.ok(!page.body.includes(BANNER));
  assert.ok(!page.body.includes('<!--PRICING_BANNER-->'));
  assert.equal((await call('/pricing')).status, 200, 'no account needed');
  assert.equal((await call('/js/pricing-model.js')).status, 200);

  const anon = (await call('/api/pricing')).json();
  assert.equal(anon.banner, undefined);
  const bot = LISTS.open;
  assert.deepEqual(anon.tiers.map((t) => [t.tier, t.stars, t.on_sale]),
    bot.tiers.map((t) => [t.tier, t.stars, t.on_sale]));
  assert.deepEqual(anon.tiers.map((t) => t.benefits), bot.tiers.map((t) => t.benefits));
  for (const t of anon.tiers) {
    assert.ok(!Object.prototype.hasOwnProperty.call(t, 'price_source'), t.tier);
  }
  const free = (await call('/api/pricing', FREE)).json();
  assert.ok(free.tiers.every((t) => !('price_source' in t)), 'signed in is not the operator');

  const op = (await call('/api/pricing', OP)).json();
  assert.deepEqual(op.tiers.map((t) => t.price_source), bot.tiers.map((t) => t.price_source));
  assert.equal(op.banner, undefined, 'on is not a preview');
}));

// ── unreadable is never a price ────────────────────────────────────────────

test('a list that cannot be read is a 503 naming why, never a default price', withFlag('1', async () => {
  const cases = [
    [() => { configured = false; }, 'gateway_not_configured'],
    [() => { answer = new Error('Gateway timeout'); }, 'bot_unreachable'],
    [() => { answer = { status: 503, data: { error: 'unreadable', detail: 'RuntimeError' } }; }, 'bot_status_503'],
    [() => { answer = { status: 404, data: {} }; }, 'bot_status_404'],
    [() => { botSays(Object.assign({}, LISTS.open, { currency: 'USD' })); }, 'bot_answer_unreadable'],
    [() => { botSays(Object.assign({}, LISTS.open, { tiers: [] })); }, 'bot_answer_unreadable'],
    [() => {
      const bad = JSON.parse(JSON.stringify(LISTS.open));
      bad.tiers[0].stars = null;   // on sale with no price
      botSays(bad);
    }, 'bot_answer_unreadable'],
    [() => {
      const bad = JSON.parse(JSON.stringify(LISTS.open));
      bad.tiers[0].stars = 0;
      bad.tiers[0].on_sale = false;
      bad.tiers[0].not_on_sale = 'payments_off';
      botSays(bad);
    }, 'bot_answer_unreadable'],
  ];
  for (const [arrange, reason] of cases) {
    configured = true;
    arrange();
    const r = await call('/api/pricing');
    assert.equal(r.status, 503, reason);
    const doc = r.json();
    assert.equal(doc.error, 'unreadable');
    assert.equal(doc.reason, reason);
    assert.equal(doc.tiers, undefined, reason);
    assert.ok(!/1000|2000|2500/.test(r.body), reason);
  }
  // The bot's handler names the exception's class, and that is forwarded.
  for (const name of ['RuntimeError', 'StoreUnreadable', 'JSONDecodeError']) {
    answer = { status: 503, data: { error: 'unreadable', detail: name } };
    assert.equal((await call('/api/pricing')).json().detail, name);
  }
  // Nothing else is: the gateway's own door answers before any handler, with
  // a sentence naming its configuration (bot/web/user_gateway.py
  // secret_middleware), and a detail is a person's to read.
  for (const [status, detail] of [
    [403, 'WEB_GATEWAY_SECRET not configured (>=32 chars required).'],
    [403, 'WEB_GATEWAY_SECRET'],
    [500, 'connect ECONNREFUSED 10.0.0.7:8080'],
    [503, 'R'.repeat(65) + 'Error'],
  ]) {
    answer = { status, data: { error: 'gateway_disabled', detail } };
    const r = await call('/api/pricing');
    assert.equal(r.status, 503, detail);
    assert.deepEqual(r.json(), { error: 'unreadable', reason: 'bot_status_' + status }, detail);
  }
}));

test('the page shows an error state, not a price, when the list cannot be read', () => {
  const src = fs.readFileSync(path.join(PUBLIC, 'js', 'pricing-page.js'), 'utf8');
  assert.match(src, /fetch\('\/api\/pricing'/);
  assert.match(src, /AbortSignal\.timeout\(8000\)/);
  assert.match(src, /if \(!res\.ok\) throw/);
  assert.match(src, /PricingModel\.readPriceList\(doc\)/);
  assert.ok(src.indexOf('readPriceList(doc)') < src.indexOf('listHtml(list)'),
    'the answer is read before anything is drawn');
  assert.match(src, /could not be read just now, so no price is shown/);
});

// ── the model ──────────────────────────────────────────────────────────────

test('every list the bot makes is readable, and draws what it says', () => {
  for (const [name, doc] of Object.entries(LISTS)) {
    const list = model.readPriceList(doc);
    const html = model.listHtml(list);
    for (const row of doc.tiers) {
      assert.ok(html.includes('data-tier="' + row.tier + '"'), name);
      if (row.stars !== null) assert.ok(html.includes(model.grouped(row.stars)), name);
      for (const b of row.benefits) assert.ok(html.includes(b.replace(/&/g, '&amp;')), name + ': ' + b);
    }
    assert.ok(html.includes('Never sold: the kill switch, your own positions and risk, '
      + 'why a trade was refused, and live trading.'), name);
  }
});

test('open: the prices, the period and the way to pay', () => {
  const html = model.listHtml(model.readPriceList(LISTS.open));
  assert.ok(html.includes('<span class="pricing-num">1,000</span> Telegram Stars'));
  assert.ok(html.includes('<span class="pricing-num">2,500</span> Telegram Stars'));
  assert.ok(html.includes('for 30 days'));
  assert.ok(html.includes('Payments are open. Pay inside the Telegram bot with /upgrade.'));
  assert.equal((html.match(/On sale in the bot now: send \/upgrade\./g) || []).length, 2);
  assert.ok(!html.includes('Not on sale'));
  assert.ok(html.includes('https://t.me/HTRUNECLAW_bot'));
  // The way in carries /pricing's start payload, like the page's main button.
  assert.ok(html.includes('<a href="' + model.PRICING_BOT_URL + '" rel="noopener"'));
  // The footer names the bot in words; the raw handle stays only in the link's href.
  assert.ok(html.includes('target="_blank">the RUNECLAW bot</a>, send /upgrade)'));
  assert.ok(!html.includes('@HTRUNECLAW_bot'));
});

test('payments off: the prices are shown and nothing is on sale', () => {
  const html = model.listHtml(model.readPriceList(LISTS.payments_off));
  assert.ok(html.includes('Payments are not open yet.'));
  assert.ok(!html.includes('Payments are open.'));
  assert.ok(html.includes('<span class="pricing-num">1,000</span>'));
  assert.ok(html.includes('<span class="pricing-num">2,000</span>'));
  assert.equal((html.match(/Not on sale: payments are not open yet\./g) || []).length, 2);
  assert.ok(!html.includes('On sale in the bot now'));
});

test('an unreadable price is "unreadable", never a number', () => {
  const html = model.listHtml(model.readPriceList(LISTS.price_unreadable));
  const pro = html.slice(html.indexOf('data-tier="pro"'), html.indexOf('data-tier="elite"'));
  assert.ok(pro.includes('Price unreadable'));
  assert.ok(!/pricing-num/.test(pro));
  assert.ok(pro.includes('Not on sale: the price set for this plan cannot be read.'));
  assert.ok(html.includes('<article class="pricing-card tone-muted" data-tier="pro">'),
    'unknown gets a muted colour');
  const elite = html.slice(html.indexOf('data-tier="elite"'));
  assert.ok(elite.includes('On sale in the bot now'));
  assert.ok(html.includes('<article class="pricing-card" data-tier="elite">'),
    'a plan on sale is not muted');
});

test('a plan that adds nothing here says so and is not sold', () => {
  const html = model.listHtml(model.readPriceList(LISTS.adds_nothing));
  assert.ok(html.includes('Not on sale: Pro adds nothing over Basic on this bot right now.'));
  assert.ok(html.includes('Not on sale: Elite adds nothing over Basic on this bot right now.'));
  assert.ok(!html.includes('<ul class="pricing-adds">'), 'no list of benefits that are not there');
});

test('the placeholder note is drawn for the operator only', () => {
  const list = model.readPriceList(LISTS.open);
  const forOperator = model.listHtml(model.readPriceList(model.viewFor(list, { operator: true })));
  const forPublic = model.listHtml(model.readPriceList(model.viewFor(list, { operator: false })));
  assert.ok(forOperator.includes('this is the placeholder price'));
  assert.ok(forOperator.includes('<code>STARS_PRO_PRICE</code>'));
  assert.ok(!forOperator.includes('<code>STARS_ELITE_PRICE</code>'), 'Elite\'s price was set');
  assert.ok(!forPublic.includes('placeholder'));
  assert.ok(!forPublic.includes('STARS_'));
});

test('what the bot sends is escaped before it is drawn', () => {
  const doc = JSON.parse(JSON.stringify(LISTS.open));
  doc.tiers[0].benefits = ['<img src=x onerror=alert(1)>'];
  doc.tiers[0].name = 'Pro<script>';
  const html = model.listHtml(model.readPriceList(doc));
  assert.ok(!html.includes('<img src=x'));
  assert.ok(!html.includes('<script>'));
  assert.ok(html.includes('&lt;img src=x onerror=alert(1)&gt;'));
});

test('the page carries no price of its own', () => {
  const page = fs.readFileSync(path.join(PUBLIC, 'pricing.html'), 'utf8');
  const script = fs.readFileSync(path.join(PUBLIC, 'js', 'pricing-model.js'), 'utf8');
  for (const src of [page, script]) {
    assert.ok(!/\b(1,?000|2,?000|2,?500)\b/.test(src), 'a price written into the page');
  }
  // The other arm: the same page shows the bot's price once it is read.
  assert.ok(model.listHtml(model.readPriceList(LISTS.payments_off)).includes('1,000'));
});

test('the free trial is the bot\'s: named while it is offered, and only then', () => {
  assert.equal(LISTS.open.trial_days, 7, 'the fixture is the bot\'s own list');
  const open = model.listHtml(model.readPriceList(LISTS.open));
  assert.ok(open.includes('Try Pro free for 7 days, once per member: send /upgrade trial in the bot.'));
  for (const name of ['payments_off', 'price_unreadable', 'adds_nothing']) {
    assert.equal(LISTS[name].trial_days, null, name);
    assert.ok(!model.listHtml(model.readPriceList(LISTS[name])).includes('/upgrade trial'), name);
  }
  // An older bot sends no key: no trial, never a default one.
  const older = JSON.parse(JSON.stringify(LISTS.open));
  delete older.trial_days;
  assert.equal(model.readPriceList(older).trial_days, null);
  assert.ok(!model.listHtml(model.readPriceList(older)).includes('/upgrade trial'));
  // A trial beside closed payments, or a length that is not whole days, is not a reading.
  const closed = JSON.parse(JSON.stringify(LISTS.payments_off));
  closed.trial_days = 7;
  assert.throws(() => model.readPriceList(closed), /trial while payments are off/);
  for (const bad of [0, -7, 2.5, '7']) {
    const doc = JSON.parse(JSON.stringify(LISTS.open));
    doc.trial_days = bad;
    assert.throws(() => model.readPriceList(doc), /trial_days/, String(bad));
  }
  assert.equal(model.viewFor(model.readPriceList(LISTS.open), {}).trial_days, 7);
});

// ── words ──────────────────────────────────────────────────────────────────

const BANNED = [/safe/i, /token/i, /rclaw/i, /\bstak(e|ing)\b/i];

test('no word "safe" and no token mention on the page, in its scripts or in its payload', withFlag('1', async () => {
  for (const f of PAGE_FILES) {
    const src = fs.readFileSync(path.join(PUBLIC, f), 'utf8');
    for (const word of BANNED) assert.ok(!word.test(src), `${f} says ${word}`);
  }
  for (const doc of Object.values(LISTS)) {
    const list = model.readPriceList(doc);
    for (const view of [model.viewFor(list, { operator: false }), model.viewFor(list, { operator: true })]) {
      const html = model.listHtml(model.readPriceList(view));
      for (const word of BANNED) {
        assert.ok(!word.test(html), `drawn page says ${word}`);
        assert.ok(!word.test(JSON.stringify(view)), `payload says ${word}`);
      }
    }
  }
  botSays(LISTS.open);
  for (const token of [undefined, OP]) {
    const body = (await call('/api/pricing', token)).body;
    for (const word of BANNED) assert.ok(!word.test(body), `/api/pricing says ${word}`);
  }
  const page = (await call('/pricing')).body;
  for (const word of BANNED) assert.ok(!word.test(page), `/pricing says ${word}`);
  // The check can see a banned word: a planted one is found.
  assert.ok(BANNED[0].test('Unsafe') && BANNED[1].test('$RCLAW token'));
}));

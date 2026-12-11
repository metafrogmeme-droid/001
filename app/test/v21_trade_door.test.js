'use strict';
/**
 * The website's door to the admin v2.1 trading path.
 *
 * What is pinned:
 *
 *   - off by default, and off means 404 for everyone, the operator included,
 *     before the session is read and before the bot is asked anything;
 *   - on: the operator only, and only with a linked Telegram id, because that
 *     id is how the bot knows an admin;
 *   - the id the bot is told is the caller's own, read from the database. A
 *     browser cannot choose it;
 *   - three routes: status, ask for a ticket, throw the kill switch. There is
 *     no confirm, cancel, close or release here. The OK is a tap in Telegram;
 *   - the page prints the bot's words as text and says where the OK is.
 */
process.env.JWT_SECRET = 'j'.repeat(64);
process.env.WEB_GATEWAY_SECRET = 'g'.repeat(40);
delete process.env.DATABASE_URL;
delete process.env.ADMIN_V21_TRADE_ENABLED;

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const express = require('express');
const jwt = require('jsonwebtoken');

const { codeOnly } = require('./helpers/code_only');
const { pool } = require('../db');
const gateway = require('../lib/gateway');
const flag = require('../lib/v21_trade_flag');
const catalog = require('../lib/tools_catalog');
const pageApi = require('../public/js/v21trade.js');

const APP = path.join(__dirname, '..');
const HTML = fs.readFileSync(path.join(APP, 'public', 'v21trade.html'), 'utf8');
const PAGE_JS = fs.readFileSync(path.join(APP, 'public', 'js', 'v21trade.js'), 'utf8');
const ROUTE = fs.readFileSync(path.join(APP, 'routes', 'v21trade.js'), 'utf8');
const SERVER = codeOnly(fs.readFileSync(path.join(APP, 'server.js'), 'utf8'));

const ADMIN = 9401;        // operator, Telegram linked
const UNLINKED = 9402;     // operator, no Telegram link
const STRANGER = 9403;     // signed in, not the operator, Telegram linked
const BORROWER = 9404;     // operator whose row carries a Telegram id marked unlinked
const ADMIN_TG = '77001';
const STRANGER_TG = '77003';

function user(id, plan, extra) {
  const row = Object.assign({
    id, email: `v21-${id}@example.com`, plan, token_epoch: 0,
    telegram_id: null, telegram_linked: false,
  }, extra || {});
  pool.users.push(row);
  return jwt.sign({ user_id: id, email: row.email, epoch: 0 }, process.env.JWT_SECRET);
}

const TOKENS = {
  admin: user(ADMIN, 'admin', { telegram_id: ADMIN_TG, telegram_linked: true }),
  unlinked: user(UNLINKED, 'admin'),
  stranger: user(STRANGER, 'free', { telegram_id: STRANGER_TG, telegram_linked: true }),
  borrower: user(BORROWER, 'admin', { telegram_id: '77004', telegram_linked: false }),
};

// The ticket route allows six asks a minute for one account, so a table of
// asks draws a fresh linked operator for each. One account would measure the
// limiter from the seventh ask on.
let minted = 0;
function freshAdmin() {
  minted += 1;
  const token = user(9500 + minted, 'admin',
    { telegram_id: String(78000 + minted), telegram_linked: true });
  return { token, tg: String(78000 + minted) };
}

const calls = [];
let answer = () => ({ status: 200, data: { state: 'done', text: 'v2.1 admin trading' } });
const realGet = gateway.getGateway;
const realPost = gateway.postGateway;

function app() {
  const server = express();
  server.use(express.json());
  server.use(flag.pageGate);
  server.use(express.static(path.join(APP, 'public')));
  server.get('/v21trade', (req, res, next) => { flag.sendPage(req, res).catch(next); });
  server.use('/api/v21trade', require('../routes/v21trade'));
  return server;
}

function send(method, urlPath, token, body) {
  return new Promise((resolve, reject) => {
    const payload = body === undefined ? null : JSON.stringify(body);
    const headers = {};
    if (token) headers.Authorization = `Bearer ${token}`;
    if (payload) {
      headers['Content-Type'] = 'application/json';
      headers['Content-Length'] = Buffer.byteLength(payload);
    }
    const r = http.request(`${base}${urlPath}`, { method, headers }, (res) => {
      const chunks = [];
      res.on('data', (c) => chunks.push(c));
      res.on('end', () => {
        const text = Buffer.concat(chunks).toString('utf8');
        let json = null;
        try { json = JSON.parse(text); } catch (e) { json = null; }
        resolve({
          status: res.statusCode,
          cache: String(res.headers['cache-control'] || ''),
          text,
          json,
        });
      });
    });
    r.on('error', reject);
    if (payload) r.write(payload);
    r.end();
  });
}

const API = [
  ['GET', '/api/v21trade/status', undefined],
  ['POST', '/api/v21trade/ticket', { market: 'BTC' }],
  ['POST', '/api/v21trade/kill', {}],
];

let server;
let base;

async function withFlag(value, fn) {
  const prev = process.env.ADMIN_V21_TRADE_ENABLED;
  try {
    if (value == null) delete process.env.ADMIN_V21_TRADE_ENABLED;
    else process.env.ADMIN_V21_TRADE_ENABLED = value;
    calls.length = 0;
    return await fn();
  } finally {
    if (prev == null) delete process.env.ADMIN_V21_TRADE_ENABLED;
    else process.env.ADMIN_V21_TRADE_ENABLED = prev;
  }
}

test.before(async () => {
  gateway.getGateway = async (p, t) => { calls.push(['GET', p, undefined, t]); return answer('GET', p); };
  gateway.postGateway = async (p, b, t) => { calls.push(['POST', p, b, t]); return answer('POST', p, b); };
  server = http.createServer(app());
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  base = `http://127.0.0.1:${server.address().port}`;
});

test.after(async () => {
  gateway.getGateway = realGet;
  gateway.postGateway = realPost;
  await new Promise((r) => server.close(r));
});

// ── the switch ───────────────────────────────────────────────────────────

test('the switch is off unless the value is 1 or true', () => {
  assert.equal(flag.FLAG, 'ADMIN_V21_TRADE_ENABLED');
  assert.equal(flag.flagOn({}), false);
  for (const off of ['', '0', 'false', 'yes', 'on', 'enabled', ' ']) {
    assert.equal(flag.flagOn({ ADMIN_V21_TRADE_ENABLED: off }), false, off);
  }
  assert.equal(flag.flagOn({ ADMIN_V21_TRADE_ENABLED: '1' }), true);
  assert.equal(flag.flagOn({ ADMIN_V21_TRADE_ENABLED: '  TRUE ' }), true);
});

test('off is 404 for everyone, the operator included, and the bot is not asked', async () => {
  await withFlag(null, async () => {
    for (const token of [undefined, TOKENS.stranger, TOKENS.admin]) {
      for (const p of ['/v21trade', '/v21trade.html', '/js/v21trade.js']) {
        const page = await send('GET', p, token);
        assert.equal(page.status, 404, p);
        assert.equal(page.text, 'Not found');
      }
      for (const [method, p, body] of API) {
        const res = await send(method, p, token, body);
        assert.equal(res.status, 404, `${method} ${p}`);
        assert.deepEqual(res.json, { error: 'Not found' });
      }
    }
    assert.deepEqual(calls, []);
  });
});

test('there is no admin preview of this page', () => {
  // A preview would show an operator a trading page whose switch is off.
  const preview = require('../lib/admin_preview');
  assert.equal(Object.prototype.hasOwnProperty.call(preview.READERS, flag.FLAG), false);
  const src = codeOnly(fs.readFileSync(path.join(APP, 'lib', 'v21_trade_flag.js'), 'utf8'));
  assert.doesNotMatch(src, /flag_on_for/);
});

// ── who gets in while it is on ───────────────────────────────────────────

test('on: a signed-out caller and a non-operator get nothing', async () => {
  await withFlag('1', async () => {
    for (const p of ['/v21trade', '/v21trade.html', '/js/v21trade.js']) {
      for (const token of [undefined, TOKENS.stranger]) {
        assert.equal((await send('GET', p, token)).status, 404, p);
      }
    }
    for (const [method, p, body] of API) {
      const anon = await send(method, p, undefined, body);
      assert.equal(anon.status, 401, `${method} ${p}`);
      const free = await send(method, p, TOKENS.stranger, body);
      assert.equal(free.status, 404, `${method} ${p}`);
      assert.deepEqual(free.json, { error: 'Not found' });
    }
    assert.deepEqual(calls, []);
  });
});

test('on: the operator gets the page, uncached', async () => {
  await withFlag('true', async () => {
    for (const p of ['/v21trade', '/v21trade.html']) {
      const page = await send('GET', p, TOKENS.admin);
      assert.equal(page.status, 200, p);
      assert.equal(page.cache, 'no-store');
      assert.match(page.text, /v2\.1 trading/);
    }
    const script = await send('GET', '/js/v21trade.js', TOKENS.admin);
    assert.equal(script.status, 200);
  });
});

test('an operator without a linked Telegram id is told so, and the bot is not asked', async () => {
  await withFlag('1', async () => {
    for (const token of [TOKENS.unlinked, TOKENS.borrower]) {
      for (const [method, p, body] of API) {
        const res = await send(method, p, token, body);
        assert.equal(res.status, 403, `${method} ${p}`);
        assert.deepEqual(res.json, { error: 'telegram_link_required' });
      }
    }
    assert.deepEqual(calls, []);
  });
});

test('a Telegram id that sits on two accounts is refused', async () => {
  // The identity is the caller's own row. If the same id is also on another
  // row the two subjects disagree, and the ask is refused, not guessed.
  const DOUBLE = 9405;
  const token = user(DOUBLE, 'admin', { telegram_id: STRANGER_TG, telegram_linked: true });
  await withFlag('1', async () => {
    const res = await send('GET', '/api/v21trade/status', token);
    assert.equal(res.status, 403);
    assert.equal(res.json.error, 'identity_mismatch');
    assert.deepEqual(calls, []);
  });
  pool.users.splice(pool.users.findIndex((u) => u.id === DOUBLE), 1);
});

// ── what the three routes ask the bot ────────────────────────────────────

test('status asks the bot for the caller, whatever the browser says', async () => {
  await withFlag('1', async () => {
    answer = () => ({ status: 200, data: { state: 'done', text: 'Mode: PAPER.' } });
    const res = await send('GET', '/api/v21trade/status?telegram_id=1&id=1', TOKENS.admin);
    assert.equal(res.status, 200);
    assert.equal(res.cache, 'no-store');
    assert.deepEqual(res.json, { state: 'done', text: 'Mode: PAPER.' });
    assert.equal(calls.length, 1);
    assert.deepEqual(calls[0].slice(0, 2), ['GET', `/v21trade/status?telegram_id=${ADMIN_TG}`]);
  });
});

test('a ticket ask carries the market in the body, and a close only on a real true', async () => {
  await withFlag('1', async () => {
    answer = () => ({ status: 200, data: { state: 'needs_ok', ok_in: 'telegram', text: 'Needs your OK: …' } });
    const cases = [
      [{ market: 'BTC' }, { market: 'BTC', close: false }],
      [{ market: '  btc/usdt ' }, { market: 'btc/usdt', close: false }],
      [{ market: 'ETH', close: true }, { market: 'ETH', close: true }],
      [{ market: 'ETH', close: 'true' }, { market: 'ETH', close: false }],
      [{ market: 'ETH', close: 1 }, { market: 'ETH', close: false }],
      [{ market: 'SOL', telegram_id: '1', confirm: true, ticket: 'aaaaaaaa' }, { market: 'SOL', close: false }],
    ];
    for (const [body, sent] of cases) {
      calls.length = 0;
      const who = freshAdmin();
      const res = await send('POST', '/api/v21trade/ticket', who.token, body);
      assert.equal(res.status, 200, JSON.stringify(body));
      assert.equal(res.json.ok_in, 'telegram');
      assert.equal(calls.length, 1);
      assert.deepEqual(calls[0].slice(0, 3),
        ['POST', '/v21trade/ticket', Object.assign({ telegram_id: who.tg }, sent)]);
    }
  });
});

test('a market that is not a short word is refused here and the bot is not asked', async () => {
  await withFlag('1', async () => {
    const bad = [undefined, null, 7, '', '   ', ['BTC'], { a: 1 }, 'B'.repeat(25), 'BTC USDT',
      '<b>BTC</b>', 'BTC;rm', '../BTC', 'BT\nC', 'BTC%2FUSDT'];
    for (const market of bad) {
      const res = await send('POST', '/api/v21trade/ticket', freshAdmin().token, { market });
      assert.equal(res.status, 400, JSON.stringify(market));
      assert.deepEqual(res.json, { error: 'market_required' });
    }
    assert.deepEqual(calls, []);
  });
});

test('the kill route sends the caller and nothing else', async () => {
  await withFlag('1', async () => {
    answer = () => ({ status: 200, data: { state: 'done', text: 'Kill switch engaged.' } });
    const res = await send('POST', '/api/v21trade/kill', TOKENS.admin,
      { release: true, engage: false, telegram_id: '1' });
    assert.equal(res.status, 200);
    assert.deepEqual(res.json, { state: 'done', text: 'Kill switch engaged.' });
    assert.equal(calls.length, 1);
    assert.deepEqual(calls[0].slice(0, 3), ['POST', '/v21trade/kill', { telegram_id: ADMIN_TG }]);
  });
});

test('there is no route here that confirms, cancels, closes or releases', async () => {
  await withFlag('1', async () => {
    for (const name of ['confirm', 'ok', 'cancel', 'discard', 'close', 'release', 'resume', 'unkill']) {
      for (const method of ['GET', 'POST', 'PUT', 'DELETE']) {
        const res = await send(method, `/api/v21trade/${name}`, TOKENS.admin,
          method === 'GET' ? undefined : { ticket: 'aaaaaaaa', ticket_id: 'aaaaaaaa' });
        assert.equal(res.status, 404, `${method} ${name}`);
      }
    }
    assert.deepEqual(calls, []);
  });
  const routes = [...codeOnly(ROUTE).matchAll(/router\.(get|post|put|delete|patch)\(\s*'([^']+)'/g)]
    .map((m) => `${m[1].toUpperCase()} ${m[2]}`);
  assert.deepEqual(routes.sort(), ['GET /status', 'POST /kill', 'POST /ticket']);
  const asked = [...codeOnly(ROUTE).matchAll(/['"`](\/v21trade\/[a-z]+)/g)].map((m) => m[1]);
  assert.deepEqual([...new Set(asked)].sort(),
    ['/v21trade/kill', '/v21trade/status', '/v21trade/ticket']);
});

test('one account asks for six tickets a minute, and the seventh never reaches the bot', async () => {
  await withFlag('1', async () => {
    answer = () => ({ status: 200, data: { state: 'blocked', text: 'x' } });
    const who = freshAdmin();
    const seen = [];
    for (let i = 0; i < 8; i += 1) {
      seen.push((await send('POST', '/api/v21trade/ticket', who.token, { market: 'BTC' })).status);
    }
    assert.deepEqual(seen, [200, 200, 200, 200, 200, 200, 429, 429]);
    assert.equal(calls.length, 6);
    // The kill switch is not what gets throttled at that count.
    const stops = [];
    for (let i = 0; i < 8; i += 1) {
      stops.push((await send('POST', '/api/v21trade/kill', who.token, {})).status);
    }
    assert.deepEqual(stops, Array(8).fill(200));
  });
});

// ── when the bot refuses, fails, or is not there ─────────────────────────

test('a refusal from the bot arrives as it was said', async () => {
  await withFlag('1', async () => {
    for (const [status, data] of [
      [403, { error: 'admin_only' }],
      [403, { error: 'no_permission' }],
      [429, { error: 'rate_limited' }],
    ]) {
      answer = () => ({ status, data });
      const who = freshAdmin();
      for (const [method, p, body] of API) {
        const res = await send(method, p, who.token, body);
        assert.equal(res.status, status, `${method} ${p}`);
        assert.deepEqual(res.json, data);
      }
    }
  });
});

test('a bot that fails or cannot be reached is a 502, never an empty success', async () => {
  await withFlag('1', async () => {
    answer = () => ({ status: 500, data: { error: 'boom', detail: 'a traceback' } });
    let who = freshAdmin();
    for (const [method, p, body] of API) {
      const res = await send(method, p, who.token, body);
      assert.equal(res.status, 502, `${method} ${p}`);
      assert.equal(JSON.stringify(res.json).includes('traceback'), false);
    }
    answer = () => { throw new Error('connect ECONNREFUSED 10.0.0.7:8080 secret=abc'); };
    who = freshAdmin();
    for (const [method, p, body] of API) {
      const res = await send(method, p, who.token, body);
      assert.equal(res.status, 502, `${method} ${p}`);
      assert.deepEqual(res.json, { error: 'bot_unreachable' });
    }
  });
});

test('with no gateway secret the routes say so and ask nothing', async () => {
  await withFlag('1', async () => {
    const real = gateway.isConfigured;
    gateway.isConfigured = () => false;
    try {
      const who = freshAdmin();
      for (const [method, p, body] of API) {
        const res = await send(method, p, who.token, body);
        assert.equal(res.status, 503, `${method} ${p}`);
        assert.deepEqual(res.json, { error: 'gateway_not_configured' });
      }
      assert.deepEqual(calls, []);
    } finally {
      gateway.isConfigured = real;
    }
  });
});

// ── the shape of the route file ──────────────────────────────────────────

test('the switch is asked before the session, and the session before the operator', () => {
  const src = codeOnly(ROUTE);
  const uses = [...src.matchAll(/router\.use\(\s*(\w+)\s*\)/g)].map((m) => m[1]);
  assert.deepEqual(uses, ['flagGate', 'authMiddleware', 'operatorGate']);
  const firstRoute = src.search(/router\.(get|post)\(/);
  assert.ok(src.lastIndexOf('router.use(') < firstRoute, 'every gate is mounted above every route');
  assert.match(src, /require\('\.\.\/auth'\)\.authMiddleware/);
  assert.match(src, /require\('\.\.\/lib\/operator_view'\)/);
  assert.equal((src.match(/rateLimit\(\{/g) || []).length, 3);
});

test('the route file relays words and holds nothing it could sign with', () => {
  const src = codeOnly(ROUTE);
  for (const word of ['creds_crypto', 'privateKey', 'api_secret', 'passphrase', 'apiKey',
    'stepUpBlock', 'totp', 'confirm']) {
    assert.equal(src.includes(word), false, word);
  }
  // An error reaching a person names its class, never its message.
  assert.doesNotMatch(src, /err\.message|e\.message|err\.stack/);
});

// ── the page ─────────────────────────────────────────────────────────────

test('the page prints text, loads api-retry first and says where the OK is', () => {
  assert.match(HTML, /name="robots" content="noindex"/);
  assert.match(HTML, /rel="canonical" href="https:\/\/www\.humanoid-traders\.com\/v21trade"/);
  assert.equal(HTML.match(/property="og:site_name" content="([^"]*)"/)[1], 'Humanoid Traders');
  assert.match(HTML, /styles\.css\?v=55/);
  assert.match(HTML, /role="main"/);
  assert.equal((HTML.match(/<script\b/g) || []).length, 2);
  assert.ok(HTML.indexOf('/js/api-retry.js') < HTML.indexOf('/js/v21trade.js'));
  assert.match(HTML, /src="\/js\/v21trade\.js\?v=1"/);
  assert.match(HTML, /your OK is a tap in your Telegram chat with the bot/);
  assert.match(HTML, /This page cannot confirm an order/);
  assert.match(HTML, /\/v21trade resume/);
  assert.match(HTML, /href="\/dashboard#account\/akeys"/);
  for (const id of ['v21t-status', 'v21t-refresh', 'v21t-market', 'v21t-entry', 'v21t-close',
    'v21t-ticket', 'v21t-kill', 'v21t-kill-out']) {
    assert.match(HTML, new RegExp(`id="${id}"`), id);
  }
  assert.doesNotMatch(HTML, /id="[^"]*confirm[^"]*"/i);
  const js = codeOnly(PAGE_JS);
  assert.doesNotMatch(js, /innerHTML|insertAdjacentHTML|document\.write|outerHTML/);
  assert.match(js, /textContent/);
  assert.match(js, /AbortSignal\.timeout\(/);
  assert.doesNotMatch(js, /parseFloat\([^)]*\)\s*\|\|\s*0/);
  const asked = [...js.matchAll(/'(\/api\/v21trade\/[a-z]+)'/g)].map((m) => m[1]);
  assert.deepEqual([...new Set(asked)].sort(),
    ['/api/v21trade/kill', '/api/v21trade/status', '/api/v21trade/ticket']);
});

test('neither the page nor its script says safe or scam, or writes a verdict of its own', () => {
  for (const text of [HTML, PAGE_JS, ROUTE]) {
    assert.doesNotMatch(text.toLowerCase(), /\bsafe\b|\bscam\b/);
    assert.doesNotMatch(text, /Blocked by your rule|Allowed: within your limits|Needs your OK/);
  }
});

test('an answer of the bot is printed as its own words, or as unread', () => {
  assert.deepEqual(pageApi.answerView({ state: 'done', text: 'Mode: PAPER.' }),
    { text: 'Mode: PAPER.', muted: false });
  assert.deepEqual(pageApi.answerView({ state: 'blocked', text: 'Blocked by your rule: x' }),
    { text: 'Blocked by your rule: x', muted: false });
  assert.deepEqual(pageApi.answerView({ state: 'needs_ok', ok_in: 'telegram', text: 't' }),
    { text: 't', muted: false });
  assert.deepEqual(pageApi.answerView({ state: 'off', text: 'off on this bot.' }),
    { text: 'off on this bot.', muted: true });
  for (const unread of [null, undefined, {}, { state: 'done' }, { state: 'done', text: '' },
    { state: 'done', text: 7 }, { text: 'words with no state' }, { state: 'placed', text: 'x' },
    'a string', []]) {
    assert.deepEqual(pageApi.answerView(unread), { text: pageApi.UNREAD, muted: true },
      JSON.stringify(unread));
  }
  assert.match(pageApi.UNREAD, /could not be read/);
});

test('a ticket the bot did not hand to Telegram is never shown as one waiting there', () => {
  // The words are the bot's. The page adds nothing that says a ticket exists.
  const view = pageApi.answerView({ state: 'needs_ok', text: 'a ticket' });
  assert.equal(view.text, 'a ticket');
  assert.doesNotMatch(PAGE_JS, /ticket is in your Telegram/i);
});

test('a refusal is said in the page\'s own words, by what was asked', () => {
  const line = pageApi.refusalLine;
  assert.match(line(401, null, 'status'), /signed out/);
  assert.match(line(403, { error: 'telegram_link_required' }, 'status'), /Telegram/);
  assert.match(line(403, { error: 'identity_mismatch', detail: 'x' }, 'ticket'), /Link it again/);
  for (const code of ['admin_only', 'no_permission', 'not_authorized', 'not_allowlisted']) {
    assert.match(line(403, { error: code }, 'ticket'), /does not list you as an admin/);
  }
  assert.match(line(403, { error: 'something_new' }, 'kill'), /refused/i);
  assert.match(line(404, null, 'status'), /off, or it is not yours/);
  assert.match(line(429, null, 'ticket'), /Too many/);
  assert.match(line(400, { error: 'market_required' }, 'ticket'), /Type a market/);
  assert.match(line(503, { error: 'gateway_not_configured' }, 'status'), /not connected to the bot/);
  assert.match(line(503, { error: 'auth_unavailable' }, 'status'), /sign-in could not be checked/i);
});

test('no answer is never read as nothing happened', () => {
  const line = pageApi.refusalLine;
  for (const status of [0, 502, 504]) {
    assert.match(line(status, null, 'status'), /did not answer/);
    assert.match(line(status, null, 'ticket'), /If a ticket arrived in your Telegram chat it is real/);
    assert.match(line(status, null, 'kill'), /not known whether the kill switch was thrown/);
    assert.match(line(status, null, 'kill'), /\/v21trade kill/);
  }
  // A status code nobody planned for is not a success either.
  assert.match(line(418, null, 'ticket'), /could not be read/);
  assert.doesNotMatch(line(502, { error: 'x', detail: 'secret words' }, 'kill'), /secret words/);
});

test('what the page sends for a ticket is the market and a real boolean', () => {
  assert.deepEqual(pageApi.ticketPayload(' btc ', false), { market: 'btc', close: false });
  assert.deepEqual(pageApi.ticketPayload('ETH', true), { market: 'ETH', close: true });
  assert.deepEqual(pageApi.ticketPayload('ETH', 'yes'), { market: 'ETH', close: false });
  for (const empty of ['', '   ', null, undefined, 7]) {
    assert.equal(pageApi.ticketPayload(empty, false), null);
  }
});

// ── wiring, and the card on /tools ───────────────────────────────────────

test('the page gate sits ahead of static, and the page is not a public door', () => {
  const gateAt = SERVER.indexOf("require('./lib/v21_trade_flag').pageGate");
  const staticAt = SERVER.indexOf('express.static');
  assert.ok(gateAt > 0 && gateAt < staticAt, 'the gate is mounted before static');
  assert.match(SERVER, /app\.get\('\/v21trade'/);
  assert.match(SERVER, /app\.use\('\/api\/v21trade', require\('\.\/routes\/v21trade'\)\)/);
  const unlinked = JSON.parse(fs.readFileSync(path.join(__dirname, 'unlinked_routes.json'), 'utf8'));
  assert.ok(unlinked.routes['/v21trade'].length >= 40);
  const landing = fs.readFileSync(path.join(APP, 'public', 'index.html'), 'utf8');
  assert.equal(landing.includes('href="/v21trade"'), false);
  const sitemap = fs.readFileSync(path.join(APP, 'lib', 'sitemap.js'), 'utf8');
  assert.equal(sitemap.includes("'/v21trade'"), false);
});

test('the card on /tools is the operator\'s, and only while the switch is on', () => {
  const on = { ADMIN_V21_TRADE_ENABLED: '1' };
  const cardOf = (html) => {
    const at = html.indexOf('data-tool="v21-trade"');
    if (at < 0) return null;
    return html.slice(html.lastIndexOf('<', at), html.indexOf('</a>', at));
  };
  const opened = cardOf(catalog.renderFile(on, { operator: true }));
  assert.ok(opened, 'the operator sees the card while the switch is on');
  assert.equal(opened.startsWith('<a '), true);
  assert.match(opened, /href="\/v21trade"/);
  assert.match(opened, /Open/);
  assert.match(opened, /Telegram/);
  assert.equal(opened.includes('$'), false);
  assert.doesNotMatch(opened.toLowerCase(), /\bsafe\b|\bscam\b|coming soon/);
  // Nobody else, and nobody at all while it is off: there is no "Coming soon"
  // for a page the public will not get.
  for (const [env, view] of [
    [{}, { operator: true }], [{}, { operator: true, preview: true }],
    [on, undefined], [on, {}], [on, { operator: false }], [on, { operator: 'yes' }],
    [{ ADMIN_V21_TRADE_ENABLED: 'yes' }, { operator: true }],
  ]) {
    assert.equal(cardOf(catalog.renderFile(env, view)), null, JSON.stringify([env, view]));
  }
  // The chain catalog and the public list do not carry it.
  assert.equal(catalog.loadCatalog().some((t) => /v21/i.test(t.id)), false);
  const tools = fs.readFileSync(path.join(APP, 'routes', 'tools.js'), 'utf8');
  assert.equal(/v21/i.test(tools), false);
});

test('the card shows under All and under no chain', () => {
  const page = require('../public/js/tools-page');
  const html = catalog.renderFile({ ADMIN_V21_TRADE_ENABLED: '1' }, { operator: true });
  const chains = html.match(/data-tool="v21-trade" data-chains="([^"]*)"/)[1];
  assert.equal(chains, '');
  const card = {
    getAttribute(name) { return name === 'data-tool' ? 'v21-trade' : (name === 'data-chains' ? chains : null); },
  };
  assert.deepEqual([...page.visibleIds([card], 'all')], ['v21-trade']);
  assert.equal(page.visibleIds([card], 'ethereum').size, 0);
});

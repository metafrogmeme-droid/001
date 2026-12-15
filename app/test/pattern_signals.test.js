'use strict';
/**
 * /api/chartpatterns: the website's door to the paper pattern feed.
 *
 * Not /api/patterns: that is Deep Scan's live chart read for one symbol
 * (app/routes/patterns.js), and /api/patterns/feed would be its symbol FEED.
 *
 * While PATTERN_SIGNALS_ENABLED is off (unset, empty, "yes", "on", anything
 * but "1" or "true"), everyone is told "Pattern signals are not on yet" and
 * the bridge is not asked. An admin (users.plan === 'admin', read through
 * isOperator) sees the feed with admin_preview set and the banner
 * "Admin preview. Not public.". With the flag on, anyone who passed
 * optionalAuth sees it. There is no POST, and a failure names a class.
 *
 * Both arms are asserted: a refusal-only test passes against a route that
 * does nothing at all.
 */

process.env.JWT_SECRET = process.env.JWT_SECRET || 'j'.repeat(64);
delete process.env.DATABASE_URL;
delete process.env.PATTERN_SIGNALS_ENABLED;

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const express = require('express');
const jwt = require('jsonwebtoken');

const { pool } = require('../db');
const route = require('../routes/chart_patterns');
const flag = require('../lib/pattern_signals_flag');
const preview = require('../lib/admin_preview');
const { codeOnly } = require('./helpers/code_only');

const ADMIN_ID = 95131;
const USER_ID = 95132;
pool.users.push({ id: ADMIN_ID, email: 'patterns-admin@example.com', plan: 'admin', token_epoch: 0 });
pool.users.push({ id: USER_ID, email: 'patterns-user@example.com', plan: 'free', token_epoch: 0 });

function tokenFor(id, email) {
  return jwt.sign({ user_id: id, email, epoch: 0 }, process.env.JWT_SECRET);
}
const adminToken = tokenFor(ADMIN_ID, 'patterns-admin@example.com');
const userToken = tokenFor(USER_ID, 'patterns-user@example.com');

const FEED = {
  state: 'ok', reason: null, message: null, gate_status: 'pending',
  generated_at: 1797163200000, candle_close_ts: 1797163200000,
  cards: [{ id: 'pat-1', pattern: 'flag', name: 'Bull Flag', direction: 'long' }],
  filters: { patterns: [{ key: 'flag', label: 'Bull Flag' }], symbols: ['BTC/USDT'], directions: ['long', 'short'] },
  trade_refusal: 'Blocked by your rule: pattern signals are paper only.',
};
const BOARD = {
  state: 'absent', reason: null, message: 'no results yet', validated: false,
  label: 'Paper results · not yet validated', min_trades: 30, too_few_text: 'too few trades to judge',
  rows: [], expired: null, summary: null,
};

const calls = [];
function scripted(byPath) {
  return async function (method, p) {
    calls.push([method, p]);
    if (!Object.prototype.hasOwnProperty.call(byPath, p)) return { status: 404, data: { error: 'Not found' } };
    return byPath[p];
  };
}
const HEALTHY = { '/chartpatterns/feed': { status: 200, data: FEED }, '/chartpatterns/scoreboard': { status: 200, data: BOARD } };

function listen(app) {
  return new Promise((resolve) => {
    const server = app.listen(0, '127.0.0.1', () => resolve(server));
  });
}
function close(server) {
  return new Promise((resolve) => server.close(resolve));
}
function app() {
  const server = express();
  // req.ip from X-Forwarded-For when a test sends one: the route's own limit
  // (60 a minute per IP) would otherwise refuse a table of cases from one IP.
  server.set('trust proxy', true);
  server.use(express.json({ limit: '1mb' }));
  server.use('/api/chartpatterns', route);
  return server;
}
let ipSeq = 0;
function freshIp() {
  ipSeq += 1;
  return `10.77.${Math.floor(ipSeq / 250)}.${(ipSeq % 250) + 1}`;
}
async function hit(server, p, { bearer, method, ip } = {}) {
  const headers = {};
  if (bearer) headers.authorization = 'Bearer ' + bearer;
  if (ip) headers['x-forwarded-for'] = ip;
  const res = await fetch(`http://127.0.0.1:${server.address().port}/api/chartpatterns${p}`, { method: method || 'GET', headers });
  const raw = await res.text();
  let body = raw;
  try { body = JSON.parse(raw); } catch (err) { body = raw; }
  return { status: res.status, body, cache: res.headers.get('cache-control') };
}

test('the flag is off unless the value is 1 or true', () => {
  assert.equal(flag.FLAG, 'PATTERN_SIGNALS_ENABLED');
  assert.equal(flag.flagOn({}), false);
  for (const v of ['', 'yes', 'on', '0', 'false', 'enabled', '2']) {
    assert.equal(flag.flagOn({ PATTERN_SIGNALS_ENABLED: v }), false, v);
  }
  assert.equal(flag.flagOn({ PATTERN_SIGNALS_ENABLED: ' 1 ' }), true);
  assert.equal(flag.flagOn({ PATTERN_SIGNALS_ENABLED: 'TRUE' }), true);
  assert.equal(flag.flagOn({ PATTERN_SIGNALS_ENABLED: 'true' }), true);
  // An environment nobody can read is off, not a crash and not on.
  const hostile = new Proxy({}, { get() { throw new Error('unreadable'); } });
  assert.equal(flag.flagOn(hostile), false);
  assert.equal(flag.NOT_ON, 'Pattern signals are not on yet');
});

test('the admin-preview registry reads this flag, and reads it as off by default', () => {
  assert.ok(Object.prototype.hasOwnProperty.call(preview.READERS, 'PATTERN_SIGNALS_ENABLED'));
  assert.equal(preview.publicOn('PATTERN_SIGNALS_ENABLED', {}), false);
  assert.equal(preview.publicOn('PATTERN_SIGNALS_ENABLED', { PATTERN_SIGNALS_ENABLED: 'yes' }), false);
  assert.equal(preview.publicOn('PATTERN_SIGNALS_ENABLED', { PATTERN_SIGNALS_ENABLED: '1' }), true);
  assert.equal(preview.BANNER, 'Admin preview. Not public.');
});

test('flag off: everyone but an admin is told it is not on yet, and the bridge is not asked', async () => {
  calls.length = 0;
  delete process.env.PATTERN_SIGNALS_ENABLED;
  route.setRelayForTests(scripted(HEALTHY));
  const server = await listen(app());
  try {
    for (const bearer of [undefined, userToken, 'not-a-token']) {
      for (const p of ['/feed', '/scoreboard']) {
        const r = await hit(server, p, { bearer });
        assert.equal(r.status, 200, `${p} ${bearer}`);
        assert.equal(r.body.state, 'off');
        assert.equal(r.body.message, 'Pattern signals are not on yet');
        assert.equal(r.body.admin_preview, false);
        assert.equal(r.body.banner, undefined);
        // "Off" is a sentence, not an empty feed: no list that could read as "nothing happened".
        assert.equal(r.body.cards, undefined);
        assert.equal(r.body.rows, undefined);
        assert.equal(r.cache, 'private, no-store');
      }
    }
    assert.deepEqual(calls, []);
    // An admin sees the feed under the banner.
    const feed = await hit(server, '/feed', { bearer: adminToken });
    assert.equal(feed.status, 200);
    assert.equal(feed.body.state, 'ok');
    assert.equal(feed.body.admin_preview, true);
    assert.equal(feed.body.banner, 'Admin preview. Not public.');
    assert.equal(feed.body.cards.length, 1);
    assert.equal(feed.cache, 'private, no-store');
    const board = await hit(server, '/scoreboard', { bearer: adminToken });
    assert.equal(board.body.admin_preview, true);
    assert.equal(board.body.banner, 'Admin preview. Not public.');
    assert.equal(board.body.message, 'no results yet');
    assert.deepEqual(calls, [['GET', '/chartpatterns/feed'], ['GET', '/chartpatterns/scoreboard']]);
  } finally {
    route.setRelayForTests(null);
    await close(server);
  }
});

test('flag on: an anonymous caller sees the feed, and the preview is dropped', async () => {
  calls.length = 0;
  process.env.PATTERN_SIGNALS_ENABLED = '1';
  route.setRelayForTests(scripted(HEALTHY));
  const server = await listen(app());
  try {
    const anon = await hit(server, '/feed');
    assert.equal(anon.status, 200);
    assert.equal(anon.body.state, 'ok');
    assert.equal(anon.body.admin_preview, false);
    assert.equal(anon.body.banner, undefined);
    assert.equal(anon.body.trade_refusal, 'Blocked by your rule: pattern signals are paper only.');
    const board = await hit(server, '/scoreboard', { bearer: userToken });
    assert.equal(board.body.state, 'absent');
    assert.equal(board.body.admin_preview, false);
  } finally {
    delete process.env.PATTERN_SIGNALS_ENABLED;
    route.setRelayForTests(null);
    await close(server);
  }
});

test('there is no POST, PUT, PATCH or DELETE, and no other path', async () => {
  process.env.PATTERN_SIGNALS_ENABLED = '1';
  calls.length = 0;
  route.setRelayForTests(scripted(HEALTHY));
  const server = await listen(app());
  try {
    for (const method of ['POST', 'PUT', 'PATCH', 'DELETE']) {
      for (const p of ['/feed', '/scoreboard', '/trade', '/confirm', '/execute']) {
        const r = await hit(server, p, { method, bearer: adminToken });
        assert.ok(r.status === 404 || r.status === 405, `${method} ${p} answered ${r.status}`);
      }
    }
    for (const p of ['/trade', '/execute', '/copy', '/feed/../trade']) {
      const r = await hit(server, p, { bearer: adminToken });
      assert.equal(r.status, 404, `GET ${p} answered ${r.status}`);
    }
    assert.deepEqual(calls, []);
  } finally {
    delete process.env.PATTERN_SIGNALS_ENABLED;
    route.setRelayForTests(null);
    await close(server);
  }
  const routes = route.stack.filter((l) => l.route).map((l) => [Object.keys(l.route.methods).sort().join(','), l.route.path]);
  assert.deepEqual(routes, [['get', '/feed'], ['get', '/scoreboard']]);
});

test('a bridge that is down or answers garbage is a state with a class name, never an empty feed', async () => {
  process.env.PATTERN_SIGNALS_ENABLED = '1';
  const server = await listen(app());
  try {
    route.setRelayForTests(scripted({ '/chartpatterns/feed': { status: 503, data: { error: 'BridgeOffline' } } }));
    const down = await hit(server, '/feed');
    assert.equal(down.status, 503);
    assert.equal(down.body.state, 'unavailable');
    assert.equal(down.body.error, 'BridgeOffline');
    assert.equal(down.body.cards, undefined);

    route.setRelayForTests(scripted({ '/chartpatterns/feed': { status: 200, data: ['not', 'an', 'object'] } }));
    const junk = await hit(server, '/feed');
    assert.equal(junk.status, 502);
    assert.equal(junk.body.state, 'unavailable');
    assert.equal(junk.body.error, 'BadBridgeResponse');

    route.setRelayForTests(async () => { throw new TypeError('secret detail sk-live-123 at /home/x'); });
    const thrown = await hit(server, '/scoreboard');
    assert.equal(thrown.status, 503);
    assert.equal(thrown.body.error, 'TypeError');
    assert.doesNotMatch(JSON.stringify(thrown.body), /secret detail|sk-live|\/home\//);
  } finally {
    delete process.env.PATTERN_SIGNALS_ENABLED;
    route.setRelayForTests(null);
    await close(server);
  }
});

// A reply that is not 2xx is an answer about the ROUTE, not about the feed's
// body. The tunnel's bridge rule did not name /chartpatterns, so the request
// reached its catch-all, an empty 404, which read as BadBridgeResponse: "the
// bridge sent garbage", sending an admin to the bridge, which was serving the
// feed fine.
test('a reply that is not 2xx is never BadBridgeResponse: 404 is BridgeRouteMissing, any other status BridgeError', async () => {
  process.env.PATTERN_SIGNALS_ENABLED = '1';
  const server = await listen(app());
  try {
    const cases = [
      // relay answer                                     → page status, error, bridge_status
      [{ status: 404, data: undefined },                   502, 'BridgeRouteMissing', 404], // empty: the tunnel's catch-all
      [{ status: 404, data: { detail: 'Not Found' } },     502, 'BridgeRouteMissing', 404], // a bridge without the router
      [{ status: 404, data: { error: 'KeyError' } },       502, 'BridgeRouteMissing', 404],
      [{ status: 500, data: undefined },                   500, 'BridgeError', 500],
      [{ status: 403, data: undefined },                   502, 'BridgeError', 403],
      [{ status: 502, data: { detail: 'Bad Gateway' } },   502, 'BridgeError', 502],
      [{ status: 301, data: undefined },                   502, 'BridgeError', 301],
      // BadBridgeResponse belongs to a 2xx reply alone, whoever spells it.
      [{ status: 500, data: { error: 'BadBridgeResponse' } }, 500, 'BridgeError', 500],
      // A class the bridge (or the relay) named is kept, and no status is claimed for it.
      [{ status: 503, data: { state: 'unavailable', error: 'OSError' } }, 503, 'OSError', undefined],
      [{ status: 504, data: { error: 'BridgeTimeout' } },  504, 'BridgeTimeout', undefined],
      [{ data: undefined },                                502, 'BridgeError', undefined],
    ];
    for (const [answer, status, error, bridgeStatus] of cases) {
      route.setRelayForTests(async () => answer);
      const r = await hit(server, '/feed', { ip: freshIp() });
      const seen = JSON.stringify(answer);
      assert.equal(r.status, status, seen);
      assert.equal(r.body.state, 'unavailable', seen);
      assert.equal(r.body.error, error, seen);
      assert.equal(r.body.bridge_status, bridgeStatus, seen);
      assert.equal(r.body.cards, undefined, seen);
    }
  } finally {
    delete process.env.PATTERN_SIGNALS_ENABLED;
    route.setRelayForTests(null);
    await close(server);
  }
});

test('BadBridgeResponse is kept for a 2xx reply whose body is not a feed, and a 2xx feed is served', async () => {
  process.env.PATTERN_SIGNALS_ENABLED = '1';
  const server = await listen(app());
  try {
    for (const data of [undefined, null, 'not json', ['an', 'array'], 7]) {
      for (const status of [200, 204]) {
        route.setRelayForTests(async () => ({ status, data }));
        const r = await hit(server, '/feed', { ip: freshIp() });
        assert.equal(r.status, 502, `${status} ${JSON.stringify(data)}`);
        assert.equal(r.body.error, 'BadBridgeResponse', `${status} ${JSON.stringify(data)}`);
        assert.equal(r.body.bridge_status, undefined);
      }
    }
    for (const status of [200, 203]) {
      route.setRelayForTests(async () => ({ status, data: FEED }));
      const r = await hit(server, '/feed', { ip: freshIp() });
      assert.equal(r.status, 200, String(status));
      assert.equal(r.body.state, 'ok');
      assert.equal(r.body.error, undefined);
      assert.equal(r.body.cards.length, FEED.cards.length);
    }
  } finally {
    delete process.env.PATTERN_SIGNALS_ENABLED;
    route.setRelayForTests(null);
    await close(server);
  }
});

test('the real relay keeps the status of a reply it cannot parse: the tunnel catch-all\'s empty 404 is BridgeRouteMissing', async () => {
  // A stand-in for what the tunnel reached: its catch-all, http_status:404,
  // an empty body with no content type, for /chartpatterns; an HTML 500; a
  // 200 that is not JSON; and the real feed.
  const upstream = http.createServer((req, res) => {
    const send = (status, type, body) => {
      res.writeHead(status, type ? { 'Content-Type': type } : {});
      res.end(body);
    };
    if (req.url === '/chartpatterns/feed') return send(404, null, '');
    if (req.url === '/chartpatterns/scoreboard') return send(500, 'text/html', '<h1>Internal Server Error</h1>');
    if (req.url === '/text/chartpatterns/feed') return send(200, 'text/plain', 'ok');
    if (req.url === '/ok/chartpatterns/feed') return send(200, 'application/json', JSON.stringify(FEED));
    return send(418, 'text/plain', 'unexpected path ' + req.url);
  });
  await new Promise((resolve) => upstream.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${upstream.address().port}`;
  process.env.PATTERN_SIGNALS_ENABLED = '1';
  const server = await listen(app());
  try {
    route.setRelayForTests(route.relayTo(base));
    const missing = await hit(server, '/feed', { ip: freshIp() });
    assert.equal(missing.status, 502);
    assert.equal(missing.body.error, 'BridgeRouteMissing');
    assert.equal(missing.body.bridge_status, 404);
    const failed = await hit(server, '/scoreboard', { ip: freshIp() });
    assert.equal(failed.status, 500);
    assert.equal(failed.body.error, 'BridgeError');
    assert.equal(failed.body.bridge_status, 500);

    route.setRelayForTests(route.relayTo(base + '/text'));
    const text = await hit(server, '/feed', { ip: freshIp() });
    assert.equal(text.status, 502);
    assert.equal(text.body.error, 'BadBridgeResponse');

    route.setRelayForTests(route.relayTo(base + '/ok'));
    const ok = await hit(server, '/feed', { ip: freshIp() });
    assert.equal(ok.status, 200);
    assert.equal(ok.body.state, 'ok');
    assert.equal(ok.body.cards.length, FEED.cards.length);
  } finally {
    delete process.env.PATTERN_SIGNALS_ENABLED;
    route.setRelayForTests(null);
    await close(server);
    await new Promise((resolve) => upstream.close(resolve));
  }
});

test('the route is mounted under optionalAuth and a rate limit, and reaches only the two bridge paths', () => {
  const src = codeOnly(fs.readFileSync(path.join(__dirname, '..', 'routes', 'chart_patterns.js'), 'utf8'));
  assert.match(src, /router\.use\(optionalAuth\)/);
  assert.match(src, /rateLimit\(\{\s*name:\s*'chartpatterns'/);
  const bridgePaths = [...src.matchAll(/'(\/chartpatterns\/[a-z]+)'/g)].map((m) => m[1]).sort();
  assert.deepEqual([...new Set(bridgePaths)], ['/chartpatterns/feed', '/chartpatterns/scoreboard']);
  assert.doesNotMatch(src, /router\.(post|put|patch|delete|all)\(/);
  assert.doesNotMatch(src, /req\.(query|params|body)/, 'nothing the caller sends is forwarded');
  assert.doesNotMatch(src, /signTransaction|sendRawTransaction|privateKey|PRIVATE_KEY|LIVE_|ADMIN_V21/);
  const server = fs.readFileSync(path.join(__dirname, '..', 'server.js'), 'utf8');
  assert.match(codeOnly(server), /app\.use\('\/api\/chartpatterns', require\('\.\/routes\/chart_patterns'\)\)/);
});

// --- live arming is left alone -------------------------------------------------
//
// Every piece of website code this feature adds, read with comments stripped.
// It names no live switch, no arming door and no key, reads no environment
// variable but its own flag and the bridge's address, requires nothing but
// what a GET relay needs, and the card code asks the network for nothing.

const APP = path.join(__dirname, '..');
const { fnText } = require('./helpers/fn_slice');

function marked(file) {
  const src = fs.readFileSync(path.join(APP, file), 'utf8');
  const a = src.indexOf('// --- Pattern signals begin ---');
  const b = src.indexOf('// --- Pattern signals end ---');
  assert.ok(a >= 0 && b > a, `${file}: the Pattern signals block is not where it was`);
  assert.equal(src.indexOf('// --- Pattern signals begin ---', a + 1), -1, `${file}: two Pattern signals blocks`);
  return src.slice(a, b);
}

function websiteSources() {
  const read = (f) => fs.readFileSync(path.join(APP, f), 'utf8');
  return [
    ['routes/chart_patterns.js', read('routes/chart_patterns.js')],
    ['lib/pattern_signals_flag.js', read('lib/pattern_signals_flag.js')],
    ['public/js/pattern-cards.js', read('public/js/pattern-cards.js')],
    ['dashboard.js renderPatterns', fnText(read('public/js/dashboard.js'), 'renderPatterns')],
    ['admin_preview.js block', marked('lib/admin_preview.js')],
    ['server.js block', marked('server.js')],
  ].map(([name, src]) => [name, codeOnly(src)]);
}

const LIVE_NAMES = /LIVE_ADMIN_ONLY|ADMIN_V21|AUTO_CONFIRM|WEB3_LIVE|LIVE_EXEC|ALLOW_MAINNET|mainnet_guard|eligibility|PRIVATE_KEY|privateKey|HYPERLIQUID|BITGET|signTransaction|sendRawTransaction|\bwallet\b|\bsecret\b/i;
const NETWORK = /\bfetch\(|XMLHttpRequest|WebSocket|sendBeacon|EventSource|\bimport\(/;

/** Every rule a piece of website code breaks, by name. */
function websiteViolations(name, code) {
  const out = [];
  const live = code.match(new RegExp(LIVE_NAMES.source, 'gi')) || [];
  for (const m of live) out.push(`name:${m}`);
  const env = [...code.matchAll(/process\.env\.([A-Za-z0-9_]+)|process\.env\[([^\]]+)\]/g)].map((m) => m[1] || m[2]);
  const envOk = name === 'routes/chart_patterns.js' ? ['BOT_API_URL'] : [];
  for (const e of env) if (!envOk.includes(e)) out.push(`env:${e}`);
  // The tab asks for its data through the page's own fetchJSON (the two GETs
  // above); the card code itself asks the network for nothing.
  if (name === 'public/js/pattern-cards.js' && NETWORK.test(code)) out.push('network');
  if (name === 'routes/chart_patterns.js') {
    const reqs = [...code.matchAll(/require\('([^']+)'\)/g)].map((m) => m[1]).sort();
    const ok = ['../auth', '../lib/admin_preview', '../lib/pattern_signals_flag', '../lib/rate_limit', 'express', 'http', 'https'];
    for (const r of reqs) if (!ok.includes(r)) out.push(`require:${r}`);
  }
  return out;
}

test('the website code names no live switch, reads no env but its own, and the card code asks the network for nothing', () => {
  const sources = websiteSources();
  assert.equal(sources.length, 6);
  for (const [name, code] of sources) {
    assert.ok(code.length > 40, `${name} came out empty`);
    assert.deepEqual(websiteViolations(name, code), [], name);
  }
  // The one flag the website reads is read through the flag module, by name.
  const flagSrc = sources.find(([n]) => n === 'lib/pattern_signals_flag.js')[1];
  assert.match(flagSrc, /const FLAG = 'PATTERN_SIGNALS_ENABLED';/);
  assert.match(flagSrc, /src\[FLAG\]/);
});

test('each website rule catches a planted violation', () => {
  const cases = [
    ['routes/chart_patterns.js', "if (process.env.LIVE_ADMIN_ONLY) {}", 'name:LIVE_ADMIN_ONLY'],
    ['routes/chart_patterns.js', "const k = process.env.JWT_SECRET;", 'env:JWT_SECRET'],
    ['lib/pattern_signals_flag.js', "const u = process.env.BOT_API_URL;", 'env:BOT_API_URL'],
    ['routes/chart_patterns.js', "const v = require('../lib/v21_trade');", 'require:../lib/v21_trade'],
    ['public/js/pattern-cards.js', "fetch('/api/x')", 'network'],
    ['public/js/pattern-cards.js', "new WebSocket(u)", 'network'],
    ['dashboard.js renderPatterns', "if (admin.ADMIN_V21_TRADE_LIVE) {}", 'name:ADMIN_V21'],
    ['admin_preview.js block', "READERS.X = (env) => env.AUTO_CONFIRM_LIVE_ENABLED;", 'name:AUTO_CONFIRM'],
    ['server.js block', "app.use('/x', require('./routes/eligibility'));", 'name:eligibility'],
  ];
  for (const [name, plant, rule] of cases) {
    assert.ok(websiteViolations(name, codeOnly(plant)).includes(rule), `${name}: ${plant} -> ${rule}`);
  }
  assert.deepEqual(websiteViolations('routes/chart_patterns.js', codeOnly('// never reads LIVE_ADMIN_ONLY\nconst a = 1;')), []);
});

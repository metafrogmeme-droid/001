'use strict';
/**
 * ChartReader beta on the website: an unlisted page and one route, behind
 * CHARTREADER_BETA (docs/chartreader-beta.md).
 *
 * What is pinned:
 *
 *   - off by default, and off means 404 for the page, its file, its script
 *     and its route, for everyone, before the session is read and before the
 *     bot is asked anything;
 *   - on: the page is served to whoever has the address, says noindex and
 *     nofollow, and its top line is the Experimental label;
 *   - the route needs a session; the identity the bot is told is read from
 *     the caller's own row, and a browser cannot choose it;
 *   - the reply is the bot's state and lines and nothing else it sent; a bot
 *     that says 404 is a 404 here, and one that fails is a 502, never an
 *     empty result;
 *   - every result the page prints starts with the Experimental label, and
 *     the label is the bot's own string;
 *   - unlisted: robots.txt disallows it, the sitemap and llms.txt do not name
 *     it, the landing-page registry records why, and no other served file
 *     links to it.
 */
process.env.JWT_SECRET = 'j'.repeat(64);
process.env.WEB_GATEWAY_SECRET = 'g'.repeat(40);
delete process.env.DATABASE_URL;
delete process.env.CHARTREADER_BETA;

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
const flag = require('../lib/chartreader_flag');
const sitemap = require('../lib/sitemap');
const page = require('../public/js/chartreader-page.js');

const APP = path.join(__dirname, '..');
const PUB = path.join(APP, 'public');
const HTML = fs.readFileSync(path.join(PUB, 'chartreader.html'), 'utf8');
const SERVER = codeOnly(fs.readFileSync(path.join(APP, 'server.js'), 'utf8'));
const READER_PY = fs.readFileSync(path.join(APP, '..', 'bot', 'chartreader', 'reader.py'), 'utf8');

const LABEL = '🧪 Experimental ChartReader beta, not trading advice';
const PNG_B64 = Buffer.from('89504e470d0a1a0a0000000d49484452', 'hex').toString('base64');
const GOOD = {
  state: 'read',
  lines: [LABEL, 'Pattern: Ascending triangle', 'Confidence: 72% (model score, uncalibrated)',
    'Reason: Higher lows pressing into a flat resistance.'],
};

let minted = 0;
/** A fresh signed-in member, so one test's requests do not count against another's limit. */
function member(extra) {
  minted += 1;
  const id = 9600 + minted;
  pool.users.push(Object.assign({
    id, email: `cr-${id}@example.com`, plan: 'free', token_epoch: 0, telegram_id: null, telegram_linked: false,
  }, extra || {}));
  return { id, token: jwt.sign({ user_id: id, email: `cr-${id}@example.com`, epoch: 0 }, process.env.JWT_SECRET) };
}

const calls = [];
let answer = () => ({ status: 200, data: GOOD });
const realPost = gateway.postGateway;
const realConfigured = gateway.isConfigured;

// The wiring server.js has, in its order: the larger parser for this route,
// then the 1mb one, the page gate ahead of the static files, the page, the route.
function app() {
  const server = express();
  server.use('/api/chartreader', express.json({ limit: '7mb' }));
  server.use(express.json({ limit: '1mb' }));
  server.use(flag.pageGate);
  server.use(express.static(PUB));
  server.get('/chartreader', (req, res) => { flag.sendPage(req, res); });
  server.use('/api/chartreader', require('../routes/chartreader'));
  return server;
}

let server;
let base;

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
        resolve({ status: res.statusCode, cache: String(res.headers['cache-control'] || ''), text, json });
      });
    });
    r.on('error', reject);
    if (payload) r.write(payload);
    r.end();
  });
}

const predict = (token, body) => send('POST', '/api/chartreader/predict', token, body);

async function withFlag(value, fn) {
  const prev = process.env.CHARTREADER_BETA;
  try {
    if (value == null) delete process.env.CHARTREADER_BETA;
    else process.env.CHARTREADER_BETA = value;
    calls.length = 0;
    answer = () => ({ status: 200, data: GOOD });
    return await fn();
  } finally {
    if (prev == null) delete process.env.CHARTREADER_BETA;
    else process.env.CHARTREADER_BETA = prev;
  }
}

test.before(async () => {
  gateway.postGateway = async (p, b, t) => { calls.push([p, b, t]); return answer(p, b); };
  server = http.createServer(app());
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  base = `http://127.0.0.1:${server.address().port}`;
});

test.after(async () => {
  gateway.postGateway = realPost;
  gateway.isConfigured = realConfigured;
  await new Promise((r) => server.close(r));
});

// ── the switch ───────────────────────────────────────────────────────────

test('the switch is off unless the value is 1 or true', () => {
  assert.equal(flag.FLAG, 'CHARTREADER_BETA');
  assert.equal(flag.flagOn({}), false);
  for (const off of ['', '0', 'false', 'yes', 'on', 'enabled', ' ']) {
    assert.equal(flag.flagOn({ CHARTREADER_BETA: off }), false, off);
  }
  assert.equal(flag.flagOn({ CHARTREADER_BETA: '1' }), true);
  assert.equal(flag.flagOn({ CHARTREADER_BETA: '  TRUE ' }), true);
});

test('off is 404 for the page, its file, its script and its route, and the bot is not asked', async () => {
  const signedIn = member({ plan: 'admin', telegram_id: '77100', telegram_linked: true });
  await withFlag(null, async () => {
    for (const token of [undefined, signedIn.token]) {
      for (const p of ['/chartreader', '/chartreader.html', '/js/chartreader-page.js']) {
        const got = await send('GET', p, token);
        assert.equal(got.status, 404, p);
        assert.ok(!got.text.includes('ChartReader'), `${p} leaked the page while off`);
      }
      const api = await predict(token, { image_b64: PNG_B64 });
      assert.equal(api.status, 404);
      assert.deepEqual(api.json, { error: 'not_found' });
    }
    assert.deepEqual(calls, []);
  });
});

test('on: the page is served unlisted, with the Experimental label as its top line', async () => {
  await withFlag('1', async () => {
    for (const p of ['/chartreader', '/chartreader.html']) {
      const got = await send('GET', p);
      assert.equal(got.status, 200, p);
      assert.equal(got.text, HTML);
      assert.match(got.cache, /no-store/);
    }
    const script = await send('GET', '/js/chartreader-page.js');
    assert.equal(script.status, 200);
    assert.match(script.text, /Experimental ChartReader beta/);
  });
  assert.match(HTML, /<meta name="robots" content="noindex, nofollow">/);
  assert.match(HTML, /<script src="\/js\/api-retry\.js\?v=\d+"><\/script>\n<script src="\/js\/chartreader-page\.js\?v=\d+"><\/script>/);
  // The first words inside <main> are the label, ahead of the heading and the form.
  const main = HTML.slice(HTML.indexOf('<main'));
  const firstText = main.replace(/<[^>]+>/g, '\n').split('\n').map((s) => s.trim()).filter(Boolean)[0];
  assert.equal(firstText, LABEL);
  // No inline script: the CSP would not run one.
  assert.doesNotMatch(HTML, /<script(?![^>]*\bsrc=)[^>]*>/);
});

// ── the route ────────────────────────────────────────────────────────────

test('on: the route needs a session, and the bot is not asked without one', async () => {
  await withFlag('1', async () => {
    assert.equal((await predict(undefined, { image_b64: PNG_B64 })).status, 401);
    assert.equal((await predict('not-a-token', { image_b64: PNG_B64 })).status, 401);
    assert.deepEqual(calls, []);
  });
});

test('on: the bot is asked as the caller, and its state and lines are the reply', async () => {
  const linked = member({ telegram_id: '77101', telegram_linked: true });
  await withFlag('true', async () => {
    answer = () => ({ status: 200, data: Object.assign({ engine: 'leak', telegram_id: '77101' }, GOOD) });
    const got = await predict(linked.token, { image_b64: PNG_B64, timeframe: '4h', symbol: 'BTC/USDT' });
    assert.equal(got.status, 200);
    assert.deepEqual(got.json, GOOD);
    assert.match(got.cache, /no-store/);
    assert.deepEqual(calls, [['/chartreader/predict',
      { telegram_id: '77101', image_b64: PNG_B64, timeframe: '4h', symbol: 'BTC/USDT' }, 50000]]);
  });
});

test('a web-only account is web:<id>, and the browser cannot choose who it is', async () => {
  const webOnly = member();
  const unlinked = member({ telegram_id: '77102', telegram_linked: false });
  await withFlag('1', async () => {
    await predict(webOnly.token, { image_b64: PNG_B64, telegram_id: '1', user_id: 1 });
    await predict(unlinked.token, { image_b64: PNG_B64 });
    assert.deepEqual(calls.map((c) => c[1].telegram_id), [`web:${webOnly.id}`, `web:${unlinked.id}`]);
    assert.deepEqual(Object.keys(calls[0][1]).sort(), ['image_b64', 'symbol', 'telegram_id', 'timeframe']);
  });
});

test('a hint that is not a short string is dropped', async () => {
  const who = member();
  await withFlag('1', async () => {
    await predict(who.token, { image_b64: PNG_B64, timeframe: 7, symbol: 'x'.repeat(33) });
    assert.deepEqual([calls[0][1].timeframe, calls[0][1].symbol], ['', '']);
  });
});

test('a body without a picture is a 400 and the bot is not asked', async () => {
  const who = member();
  await withFlag('1', async () => {
    for (const body of [{}, { image_b64: '' }, { image_b64: 7 }, { image_b64: 'not base64!' }, { image: PNG_B64 }]) {
      const got = await predict(who.token, body);
      assert.equal(got.status, 400, JSON.stringify(body));
      assert.deepEqual(got.json, { error: 'image_required' });
    }
    assert.deepEqual(calls, []);
  });
});

test('a picture over 5 MB is a 413, and one of 3 MB passes the body parser', async () => {
  const who = member();
  await withFlag('1', async () => {
    const threeMb = Buffer.alloc(3 * 1024 * 1024, 7).toString('base64');
    assert.equal((await predict(who.token, { image_b64: threeMb })).status, 200);
    assert.equal(calls[0][1].image_b64.length, threeMb.length);
    const overFive = Buffer.alloc(5 * 1024 * 1024 + 3, 7).toString('base64');
    const got = await predict(who.token, { image_b64: overFive });
    assert.equal(got.status, 413);
    assert.deepEqual(got.json, { error: 'image_too_large' });
    assert.equal(calls.length, 1);
  });
});

test('every state the bot answers is relayed with its lines', async () => {
  for (const state of ['read', 'offline', 'rate_limited', 'bad_image', 'backend_error']) {
    const who = member();
    await withFlag('1', async () => {
      answer = () => ({ status: 200, data: { state, lines: [LABEL, 'A sentence.'] } });
      const got = await predict(who.token, { image_b64: PNG_B64 });
      assert.equal(got.status, 200, state);
      assert.deepEqual(got.json, { state, lines: [LABEL, 'A sentence.'] });
    });
  }
});

test('a bot that says 404 is a 404 here: its flag is off, or the caller is outside the allowlist', async () => {
  const who = member();
  await withFlag('1', async () => {
    answer = () => ({ status: 404, data: { error: 'not_found' } });
    const got = await predict(who.token, { image_b64: PNG_B64 });
    assert.equal(got.status, 404);
    assert.deepEqual(got.json, { error: 'not_found' });
  });
});

test('a bot that fails is a 502, never an empty result', async () => {
  const bad = [
    () => ({ status: 500, data: { error: 'boom' } }),
    () => ({ status: 200, data: {} }),
    () => ({ status: 200, data: { state: 'read', lines: [] } }),
    // Two lines, so only the missing label refuses it (one line is refused for its length).
    () => ({ status: 200, data: { state: 'read', lines: ['Pattern: Flag', 'Confidence: 70%'] } }),
    () => ({ status: 200, data: { state: 'read', lines: [LABEL] } }),
    () => ({ status: 200, data: { state: 'made_up', lines: [LABEL, 'x'] } }),
    () => ({ status: 200, data: { state: 'read', lines: [LABEL, 7] } }),
    () => ({ status: 200, data: { state: 'read', lines: [LABEL, 'a', 'b', 'c', 'd'] } }),
    () => ({ status: 200, data: [LABEL] }),
    () => { throw new Error('ECONNREFUSED 10.9.8.7:8080'); },
  ];
  for (const [i, how] of bad.entries()) {
    const who = member();
    await withFlag('1', async () => {
      answer = how;
      const got = await predict(who.token, { image_b64: PNG_B64 });
      assert.equal(got.status, 502, `case ${i}`);
      assert.deepEqual(got.json, { error: 'bot_unreachable' }, `case ${i}`);
    });
  }
});

test('a website with no gateway secret says so and asks nobody', async () => {
  const who = member();
  await withFlag('1', async () => {
    gateway.isConfigured = () => false;
    try {
      const got = await predict(who.token, { image_b64: PNG_B64 });
      assert.equal(got.status, 503);
      assert.deepEqual(got.json, { error: 'gateway_not_configured' });
      assert.deepEqual(calls, []);
    } finally {
      gateway.isConfigured = realConfigured;
    }
  });
});

test('one account is held to six requests a minute here, ahead of the bot\'s own limits', async () => {
  const who = member();
  const other = member();
  await withFlag('1', async () => {
    const statuses = [];
    for (let i = 0; i < 7; i += 1) statuses.push((await predict(who.token, { image_b64: PNG_B64 })).status);
    assert.deepEqual(statuses, [200, 200, 200, 200, 200, 200, 429]);
    assert.equal((await predict(other.token, { image_b64: PNG_B64 })).status, 200);
  });
});

// ── what the page prints ─────────────────────────────────────────────────

test('the label is the bot\'s own string, on the page and in its script', () => {
  const m = /^LABEL = "([^"\n]+)"$/m.exec(READER_PY);
  assert.ok(m, 'LABEL is not a module-level string in bot/chartreader/reader.py');
  assert.equal(m[1], LABEL);
  assert.equal(page.LABEL, LABEL);
  assert.ok(HTML.includes(`>${LABEL}<`));
});

test('every result the page prints starts with the Experimental label', () => {
  const replies = [
    [200, GOOD], [200, { state: 'offline', lines: [LABEL, 'Beta backend offline. Nothing was read.'] }],
    [200, { state: 'read', lines: ['Pattern: no label'] }], [200, null], [200, { lines: 'x' }],
    [400, { error: 'image_required' }], [401, { error: 'x' }], [404, { error: 'not_found' }],
    [413, null], [429, { error: 'Too many requests' }], [502, { error: 'bot_unreachable' }],
    [503, { error: 'gateway_not_configured' }], [500, null], [0, null],
  ];
  for (const [status, body] of replies) {
    const view = page.view(status, body);
    assert.equal(view.lines[0], LABEL, `status ${status}`);
    assert.ok(view.lines.length >= 2 && view.lines.every((l) => typeof l === 'string' && l), `status ${status}`);
  }
});

test('a read prints the bot\'s lines, and anything else prints a sentence in a muted tone', () => {
  assert.deepEqual(page.view(200, GOOD), { lines: GOOD.lines, muted: false });
  const offline = { state: 'offline', lines: [LABEL, 'Beta backend offline. Nothing was read.'] };
  assert.deepEqual(page.view(200, offline), { lines: offline.lines, muted: true });
  assert.deepEqual(page.view(401, null).lines, [LABEL, 'Sign in first, then open this page again.']);
  assert.deepEqual(page.view(404, null).lines, [LABEL, 'ChartReader beta is not open to this account.']);
  assert.deepEqual(page.view(413, null).lines, [LABEL, 'That picture is over the 5 MB limit.']);
  assert.deepEqual(page.view(429, null).lines, [LABEL, 'Too many requests. Wait a minute and try again.']);
  assert.deepEqual(page.view(0, null).lines, [LABEL, 'No answer from the server. Nothing was read. Try again later.']);
  assert.deepEqual(page.view(502, null).lines, [LABEL, 'The bot did not answer. Nothing was read. Try again later.']);
  assert.deepEqual(page.view(503, { error: 'gateway_not_configured' }).lines,
    [LABEL, 'This website is not connected to the trading bot. Nothing was read.']);
  assert.deepEqual(page.view(503, { error: 'starting' }).lines,
    [LABEL, 'The bot did not answer. Nothing was read. Try again later.']);
  // A 200 whose lines do not start with the label is not printed as a reading.
  assert.deepEqual(page.view(200, { state: 'read', lines: ['Pattern: Flag', 'Confidence: 70%'] }).lines,
    [LABEL, 'The answer could not be read. Nothing was read.']);
  assert.deepEqual(page.view(200, { state: 'read', lines: [LABEL] }).lines,
    [LABEL, 'The answer could not be read. Nothing was read.']);
  for (const status of [0, 401, 404, 413, 429, 502]) assert.equal(page.view(status, null).muted, true);
});

test('the page checks the file before it uploads it', () => {
  assert.equal(page.checkFile({ size: 1024, type: 'image/png' }), null);
  assert.equal(page.checkFile({ size: 5 * 1024 * 1024, type: 'image/jpeg' }), null);
  assert.equal(page.checkFile({ size: 1024, type: 'image/webp' }), null);
  assert.equal(page.checkFile({ size: 5 * 1024 * 1024 + 1, type: 'image/png' }), 'That picture is over the 5 MB limit.');
  assert.equal(page.checkFile({ size: 1024, type: 'image/gif' }), 'That file is not a JPG, PNG or WebP picture.');
  assert.equal(page.checkFile({ size: 0, type: 'image/png' }), 'That file is empty.');
  assert.equal(page.checkFile(null), 'Choose a picture first.');
});

test('the page puts text on the screen as text, and has no way to act on a result', () => {
  const js = codeOnly(fs.readFileSync(path.join(PUB, 'js', 'chartreader-page.js'), 'utf8'));
  assert.doesNotMatch(js, /innerHTML|insertAdjacentHTML|document\.write|eval\(/);
  assert.match(js, /textContent/);
  // One request, to its own route. No trade, signal, alert or order door is named.
  const urls = js.match(/['"]\/api\/[^'"]*['"]/g) || [];
  assert.deepEqual(urls, ["'/api/chartreader/predict'"]);
  const buttons = HTML.match(/<button\b[^>]*>[^<]*<\/button>/g) || [];
  assert.equal(buttons.length, 1);
  assert.match(buttons[0], />Read chart</);
});

// ── unlisted ─────────────────────────────────────────────────────────────

test('robots.txt disallows it, and the sitemap and llms.txt do not name it', () => {
  assert.ok(sitemap.DISALLOW.includes('/chartreader'));
  assert.ok(!sitemap.STATIC_PATHS.some((s) => s.path.includes('chartreader')));
  assert.match(sitemap.buildRobots('https://www.humanoid-traders.com'), /^Disallow: \/chartreader$/m);
  assert.ok(!sitemap.buildSitemap('https://www.humanoid-traders.com', []).includes('chartreader'));
  assert.ok(!fs.readFileSync(path.join(PUB, 'llms.txt'), 'utf8').includes('chartreader'));
});

test('the landing-page registry records it as deliberately unlinked', () => {
  const unlinked = JSON.parse(fs.readFileSync(path.join(__dirname, 'unlinked_routes.json'), 'utf8')).routes;
  assert.match(unlinked['/chartreader'], /CHARTREADER_BETA/);
});

test('no other served file links to it', () => {
  const own = new Set(['chartreader.html', path.join('js', 'chartreader-page.js')]);
  const hits = [];
  (function walk(dir) {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) { walk(full); continue; }
      if (!/\.(html|js|json|txt|xml|webmanifest)$/.test(entry.name) || own.has(path.relative(PUB, full))) continue;
      if (/chartreader(?!-page\.js)/.test(fs.readFileSync(full, 'utf8'))) hits.push(path.relative(PUB, full));
    }
  }(PUB));
  assert.deepEqual(hits, []);
});

// ── server.js ────────────────────────────────────────────────────────────

test('server.js has the wiring this file drove, in its order', () => {
  const at = (needle) => {
    const first = SERVER.indexOf(needle);
    assert.ok(first >= 0, `server.js lacks: ${needle}`);
    assert.equal(SERVER.indexOf(needle, first + 1), -1, `server.js has it twice: ${needle}`);
    return first;
  };
  const bigParser = at("app.use('/api/chartreader', express.json({ limit: '7mb' }));");
  const smallParser = at("app.use(express.json({ limit: '1mb' }));");
  const gate = at("app.use(require('./lib/chartreader_flag').pageGate);");
  const statics = SERVER.indexOf('app.use(express.static(');
  const route = at("app.use('/api/chartreader', require('./routes/chartreader'));");
  at("app.get('/chartreader', (req, res) => { require('./lib/chartreader_flag').sendPage(req, res); });");
  assert.ok(bigParser < smallParser, 'the 1mb parser would read the picture first and refuse it');
  assert.ok(statics >= 0 && gate < statics, 'the static files would serve the page while the flag is off');
  assert.ok(route > smallParser);
});

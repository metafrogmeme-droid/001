'use strict';
/**
 * The Strategy Lab's relay names a class when the bridge fails, as the
 * pattern feed's relay does.
 *
 * routes/lab.js answered a bridge it could not read with prose
 * ('Bad bridge response', 'Bridge timeout') and a bridge it could not reach
 * with a code of its own ('lab_bridge_offline'). routes/chart_patterns.js,
 * written in this route's shape, names a class: BadBridgeResponse (502),
 * BridgeTimeout (504), BridgeOffline (503). Two relays to one bridge with two
 * vocabularies is two answers to "what went wrong", and whatever a failing
 * bridge wrote into a 5xx body (a traceback, a path) was passed to the page.
 *
 * What holds now, driven through the real route against real sockets:
 *
 *   - a bridge that refuses the connection is 503 BridgeOffline, one that
 *     does not answer in time is 504 BridgeTimeout, one that answers anything
 *     but a JSON object is 502 BadBridgeResponse;
 *   - a bridge that answers 5xx is that status with the class it named, or
 *     BridgeError when it named none. Nothing else from its body is sent;
 *   - `detail` on a failure is one of this route's own sentences;
 *   - a 2xx object passes whole, and the bridge's own refusal of the caller's
 *     request (400, 404, 409, 429 with a `detail` sentence) still reaches the
 *     caller: the Lab's message line shows it.
 *
 * The last test drives chart_patterns.js's own relay against the same dead
 * and garbage bridges and compares, so the two cannot drift on the classes
 * they share.
 */
process.env.JWT_SECRET = process.env.JWT_SECRET || 'j'.repeat(64);
delete process.env.DATABASE_URL;
delete process.env.PATTERN_SIGNALS_ENABLED;

const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const net = require('node:net');
const express = require('express');
const jwt = require('jsonwebtoken');

const { pool } = require('../db');

// A marker no answer of this route may carry: it stands for whatever a
// failing bridge writes into its body.
const LEAK = 'Traceback /home/mulerun/runeclaw/bot/api/lab.py KeyError sk-leak-0001';

let bridge, bridgeUrl, deadUrl, server, base, token, lab, patterns;
let answer = null;      // what the stub bridge does with the next request
const seen = [];

function listen(srv) {
  return new Promise((resolve) => { srv.listen(0, '127.0.0.1', () => resolve(srv)); });
}

/** A port nothing listens on: bound once, then released. */
async function closedPort() {
  const s = await listen(net.createServer());
  const { port } = s.address();
  await new Promise((resolve) => s.close(resolve));
  return port;
}

function call(method, p, body) {
  return new Promise((resolve, reject) => {
    const payload = body === undefined ? null : JSON.stringify(body);
    const headers = { Authorization: `Bearer ${token}` };
    if (payload) headers['Content-Type'] = 'application/json';
    const r = http.request(`${base}${p}`, { method, headers }, (res) => {
      let d = '';
      res.on('data', (c) => { d += c; });
      res.on('end', () => {
        let data = d;
        try { data = JSON.parse(d); } catch (e) { data = d; }
        resolve({ status: res.statusCode, data, raw: d });
      });
    });
    r.on('error', reject);
    if (payload) r.write(payload);
    r.end();
  });
}

function json(status, body) {
  return (req, res) => {
    res.statusCode = status;
    res.setHeader('Content-Type', 'application/json');
    res.end(JSON.stringify(body));
  };
}

function text(status, body) {
  return (req, res) => { res.statusCode = status; res.end(body); };
}

test.before(async () => {
  bridge = http.createServer((req, res) => {
    let d = '';
    req.on('data', (c) => { d += c; });
    req.on('end', () => {
      seen.push({ method: req.method, url: req.url, body: d });
      answer(req, res);
    });
  });
  await listen(bridge);
  bridgeUrl = `http://127.0.0.1:${bridge.address().port}`;
  deadUrl = `http://127.0.0.1:${await closedPort()}`;
  // Both routes read BOT_API_URL when they are loaded.
  process.env.BOT_API_URL = bridgeUrl;
  lab = require('../routes/lab');
  patterns = require('../routes/chart_patterns');

  await pool.execute('INSERT INTO users (email, password_hash, name) VALUES (?, ?, ?)',
    ['lab-relay@test.io', 'x', 'L']);
  const [rows] = await pool.execute('SELECT id FROM users WHERE email = ?', ['lab-relay@test.io']);
  token = jwt.sign({ user_id: rows[0].id, email: 'lab-relay@test.io' }, process.env.JWT_SECRET);

  const app = express();
  app.use(express.json());
  app.use('/api/lab', lab);
  app.use('/api/chartpatterns', patterns);
  server = await new Promise((resolve) => { const s = app.listen(0, '127.0.0.1', () => resolve(s)); });
  base = `http://127.0.0.1:${server.address().port}`;
});

test.after(() => {
  if (server) { server.closeAllConnections(); server.close(); }
  if (bridge) { bridge.closeAllConnections(); bridge.close(); }
});

test.beforeEach(() => {
  seen.length = 0;
  answer = json(200, {});
  lab.setRelayForTests(null);
});

// The route allows 60 requests a minute per IP, and this file is one IP: the
// tables below are driven at one door and one case at the other two.
const DOORS = [
  ['GET', '/api/lab/meta', undefined],
  ['POST', '/api/lab/run', { dataset: 'majors_1h', symbols: ['BTC/USDT:USDT'] }],
  ['GET', '/api/lab/status/abc123', undefined],
];

/** The failure answer, whole: a class, one of this route's sentences, nothing else. */
function assertFailure(r, status, cls, where) {
  assert.equal(r.status, status, `${where}: ${r.raw}`);
  assert.deepEqual(Object.keys(r.data).sort(), ['detail', 'error'], where);
  assert.equal(r.data.error, cls, where);
  assert.equal(r.data.detail, lab.FAILURE_DETAIL[cls] || lab.FAILURE_DETAIL.BridgeError, where);
  assert.ok(!r.raw.includes('Traceback') && !r.raw.includes('sk-leak') && !r.raw.includes('/home/'), where);
}

test('each failure has its own sentence, and each sentence names the bridge', () => {
  const names = ['BadBridgeResponse', 'BridgeError', 'BridgeOffline', 'BridgeTimeout'];
  assert.deepEqual(Object.keys(lab.FAILURE_DETAIL).sort(), names);
  assert.equal(new Set(Object.values(lab.FAILURE_DETAIL)).size, names.length);
  for (const s of Object.values(lab.FAILURE_DETAIL)) assert.match(s, /analysis bridge/);
});

test('a bridge that refuses the connection is 503 BridgeOffline, at every door', async () => {
  lab.setRelayForTests(lab.makeRelay({ baseUrl: deadUrl }));
  for (const [method, p, body] of DOORS) {
    const r = await call(method, p, body);
    assertFailure(r, 503, 'BridgeOffline', p);
    // Not the errno, not the address it tried.
    assert.ok(!/ECONN|127\.0\.0\.1|:\d{4,5}/.test(r.raw), r.raw);
  }
});

test('a bridge that does not answer in time is 504 BridgeTimeout', async () => {
  answer = () => { /* never answers */ };
  lab.setRelayForTests(lab.makeRelay({ baseUrl: bridgeUrl, timeoutMs: 80 }));
  const started = Date.now();
  for (const [method, p, body] of DOORS) {
    assertFailure(await call(method, p, body), 504, 'BridgeTimeout', p);
  }
  // The clock is the relay's own setting, not a constant behind it.
  assert.ok(Date.now() - started < 5000, 'the relay waited longer than it was told to');
  // The same bridge, given the time, is read: the 504 above was the clock.
  answer = json(200, { datasets: {} });
  assert.equal((await call('GET', '/api/lab/meta')).status, 200);
});

test('an answer that is not a JSON object is 502 BadBridgeResponse, whatever its status', async () => {
  const garbage = [
    text(200, `<html>${LEAK}</html>`),
    text(500, `Internal Server Error ${LEAK}`),
    text(200, ''),
    json(200, [LEAK]),
    json(200, LEAK),
    json(200, null),
    json(500, [{ error: LEAK }]),
    json(400, 7),
  ];
  for (const [i, a] of garbage.entries()) {
    answer = a;
    assertFailure(await call('GET', '/api/lab/meta'), 502, 'BadBridgeResponse', `#${i}`);
  }
  // One relay serves every door: the other two read the same garbage the same way.
  answer = garbage[1];
  for (const [method, p, body] of DOORS.slice(1)) {
    assertFailure(await call(method, p, body), 502, 'BadBridgeResponse', p);
  }
});

test('a bridge that goes away mid-answer is 502 BadBridgeResponse, not a request that never ends', async () => {
  // Headers and half a body, then the socket closes: what a bridge restarted
  // mid-answer looks like. The relay's own clock is set far beyond the test's,
  // so an answer here did not come from the timeout.
  answer = (req, res) => {
    res.writeHead(200, { 'Content-Type': 'application/json', 'Content-Length': '4096' });
    res.write(`{"datasets": {"note": "${LEAK}`);
    setTimeout(() => req.socket.destroy(), 30);
  };
  lab.setRelayForTests(lab.makeRelay({ baseUrl: bridgeUrl, timeoutMs: 60000 }));
  const started = Date.now();
  const r = await Promise.race([
    call('GET', '/api/lab/meta'),
    new Promise((resolve) => { setTimeout(() => resolve(null), 5000).unref(); }),
  ]);
  assert.ok(r, 'the request was still waiting after five seconds');
  assertFailure(r, 502, 'BadBridgeResponse', 'cut off');
  assert.ok(Date.now() - started < 5000);
});

test('a bridge 5xx keeps its status and names a class; nothing else from its body is sent', async () => {
  const cases = [
    [500, { error: 'ValueError', detail: LEAK, trace: [LEAK] }, 500, 'ValueError'],
    [503, { error: 'SnapshotUnreadable', detail: LEAK }, 503, 'SnapshotUnreadable'],
    // Prose, a sentence, an object, nothing: none of them is a class name.
    [500, { error: `failed: ${LEAK}` }, 500, 'BridgeError'],
    [500, { error: { message: LEAK } }, 500, 'BridgeError'],
    [502, { detail: LEAK }, 502, 'BridgeError'],
    [599, {}, 599, 'BridgeError'],
  ];
  for (const [status, body, wantStatus, wantClass] of cases) {
    answer = json(status, body);
    assertFailure(await call('GET', '/api/lab/meta'), wantStatus, wantClass, String(status));
  }
  answer = json(...cases[0].slice(0, 2));
  for (const [method, p, reqBody] of DOORS.slice(1)) {
    assertFailure(await call(method, p, reqBody), 500, 'ValueError', p);
  }
});

test('a status that is neither an answer nor a refusal nor a failure is 502 BridgeError', async () => {
  for (const status of [301, 307, 399]) {
    answer = json(status, { detail: LEAK });
    assertFailure(await call('GET', '/api/lab/meta'), 502, 'BridgeError', String(status));
  }
});

test('a 2xx object passes whole: meta, a started run, a finished job', async () => {
  const META = { datasets: { majors_1h: { symbols: ['BTC/USDT:USDT'], bars: 6000 } }, limits: { max_symbols: 4 } };
  answer = json(200, META);
  const meta = await call('GET', '/api/lab/meta');
  assert.equal(meta.status, 200);
  assert.deepEqual(meta.data, META);
  assert.deepEqual(seen.map((s) => [s.method, s.url]), [['GET', '/lab/meta']]);

  seen.length = 0;
  answer = json(200, { job_id: 'abc123', status: 'running' });
  const run = await call('POST', '/api/lab/run', { dataset: 'majors_1h', symbols: ['BTC/USDT:USDT'], last_bars: 720 });
  assert.equal(run.status, 200);
  assert.deepEqual(run.data, { job_id: 'abc123', status: 'running' });
  assert.equal(seen[0].url, '/lab/run');
  const sent = JSON.parse(seen[0].body);
  assert.equal(sent.dataset, 'majors_1h');
  assert.equal(sent.last_bars, 720);

  seen.length = 0;
  const DONE = { status: 'done', params: { dataset: 'majors_1h' }, result: { trades: 12, error: null, detail: 'kept' } };
  answer = json(200, DONE);
  const st = await call('GET', '/api/lab/status/abc123');
  assert.equal(st.status, 200);
  assert.deepEqual(st.data, DONE);
  assert.equal(seen[0].url, '/lab/status/abc123');

  // A job that ended in an error is a 200 with the job's own account of it.
  answer = json(200, { status: 'error', error: 'Backtest timed out.' });
  assert.deepEqual((await call('GET', '/api/lab/status/abc123')).data, { status: 'error', error: 'Backtest timed out.' });
});

test("the bridge's refusal of the caller's own request still reaches the caller", async () => {
  const refusals = [
    [400, 'Unknown dataset. Available: [\'majors_1h\']'],
    [404, 'Unknown job.'],
    [409, 'A backtest is already running.'],
    [429, 'Slow down — one submission every few seconds.'],
  ];
  for (const [status, detail] of refusals) {
    answer = json(status, { detail });
    const r = await call('POST', '/api/lab/run', { dataset: 'x' });
    assert.equal(r.status, status);
    // The sentence, and only the sentence: no other key of the bridge's body.
    assert.deepEqual(r.data, { detail });
  }
  answer = json(400, { detail: 'Invalid leverage.', debug: LEAK, error: LEAK });
  const extra = await call('POST', '/api/lab/run', { dataset: 'x' });
  assert.deepEqual(extra.data, { detail: 'Invalid leverage.' });
});

test('a refusal that is not one sentence is 4xx BridgeRefused, not the body', async () => {
  const shapes = [
    // FastAPI's own 422: a list that echoes what the caller sent.
    { detail: [{ loc: ['body', 'symbols'], msg: 'value is not a valid list', input: LEAK }] },
    { detail: { message: LEAK } },
    { detail: 'x'.repeat(301) },
    { detail: `line one\n${LEAK}` },
    { detail: '' },
    {},
  ];
  for (const [i, body] of shapes.entries()) {
    answer = json(422, body);
    const r = await call('POST', '/api/lab/run', { dataset: 'x' });
    assert.equal(r.status, 422, String(i));
    assert.deepEqual(r.data, { error: 'BridgeRefused' }, String(i));
  }
});

test('the route keeps its own checks: a bad job id never reaches the bridge, and no session is a 401', async () => {
  const bad = await call('GET', '/api/lab/status/NOT-AN-ID');
  assert.equal(bad.status, 400);
  assert.deepEqual(bad.data, { error: 'Bad job id' });
  assert.deepEqual(seen, []);

  const anon = await fetch(`${base}/api/lab/meta`);
  assert.equal(anon.status, 401);
  assert.deepEqual(seen, []);
});

test('both relays to the bridge name the same class for the same failure', async () => {
  process.env.PATTERN_SIGNALS_ENABLED = '1';
  try {
    const cases = [
      // The stub hangs up without answering: the socket error both relays call offline.
      ['hang up', (req) => { req.socket.destroy(); }, 503, 'BridgeOffline'],
      ['not JSON', text(200, `<html>${LEAK}</html>`), 502, 'BadBridgeResponse'],
      ['a JSON list', json(200, [LEAK]), 502, 'BadBridgeResponse'],
      ['a 5xx with no class', json(500, { error: `failed: ${LEAK}` }), 500, 'BridgeError'],
      ['a 5xx naming a class', json(503, { error: 'StoreUnreadable' }), 503, 'StoreUnreadable'],
    ];
    for (const [what, a, status, cls] of cases) {
      answer = a;
      const fromLab = await call('GET', '/api/lab/meta');
      const fromPatterns = await call('GET', '/api/chartpatterns/feed');
      assert.equal(fromLab.status, status, what);
      assert.equal(fromLab.data.error, cls, what);
      assert.equal(fromPatterns.status, fromLab.status, what);
      assert.equal(fromPatterns.data.error, fromLab.data.error, what);
    }
  } finally {
    delete process.env.PATTERN_SIGNALS_ENABLED;
  }
});

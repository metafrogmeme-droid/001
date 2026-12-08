/**
 * A live web confirm needs a second factor, so an account with none enrolled
 * cannot place one.
 *
 * `POST /api/trade/confirm` asked the bot whether the identity is live-capable
 * (`GET /gateway/trade/live_mode`) only inside `if (urow.totp_enabled)`. An
 * account that never enrolled skipped the probe AND the step-up, and its live
 * confirm went straight to `/trade/confirm`: a stolen session on such an
 * account could place a real-money trade with no code at all. Owner rule since
 * 8 December 2026: ordinary users paper trade, admins may trade live, and a
 * live confirm is a real-money move.
 *
 * The probe now always runs, keeping its fail-closed rule (only a 200 saying
 * `live_allowed: false` counts as paper). A live-capable confirm from an
 * account with no 2FA enrolled is refused before anything is forwarded, with
 * a 403 and its own error code, `two_factor_enrollment_required`. Not the 401
 * `two_factor_required`: `postWithStepUp` in app/public/js/app.js turns that
 * one into a code prompt, and there is no code to type. Paper confirms stay
 * one-tap; enrolled accounts behave exactly as before. Both arms are driven.
 */

process.env.JWT_SECRET = 'j'.repeat(64);
process.env.WEB_GATEWAY_SECRET = 'g'.repeat(40);

const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const path = require('node:path');

const ROOT = path.join(__dirname, '..');
const jwt = require('jsonwebtoken');
const express = require('express');
const { pool } = require(path.join(ROOT, 'db'));
const gateway = require(path.join(ROOT, 'lib', 'gateway'));
const totp = require(path.join(ROOT, 'lib', 'totp'));

const DETAIL = 'Needs your OK: enroll two-factor authentication in your account '
  + 'security settings before confirming a live trade.';

const calls = [];
let probe = null;   // (path) => {status, data} | throws

const realGet = gateway.getGateway;
const realPost = gateway.postGateway;

let server;
let base;
let seq = 0;

// One account per case: the confirm route's limiter allows ten a minute per
// user, and a table of cases against one account would measure the limiter.
async function account({ enrolled }) {
  seq += 1;
  const email = `enrol-live-${seq}@test.io`;
  await pool.execute('INSERT INTO users (email, password_hash, name) VALUES (?, ?, ?)',
    [email, 'x', 'Enrol']);
  const [rows] = await pool.execute('SELECT id FROM users WHERE email = ?', [email]);
  const uid = rows[0].id;
  await pool.execute('UPDATE users SET telegram_id = ? WHERE id = ?', [String(525200 + seq), uid]);
  const [u] = await pool.execute('SELECT * FROM users WHERE id = ?', [uid]);
  const row = u[0];
  row.telegram_linked = true;
  // MemoryDB has no TOTP DDL path; enrol on the row object, as
  // webtrade_stepup_probe_fails_safe.test.js does.
  row.totp_enabled = enrolled ? 1 : 0;
  row.totp_secret = enrolled ? totp.generateSecret() : null;
  return { row, token: jwt.sign({ user_id: uid, email }, process.env.JWT_SECRET) };
}

test.before(async () => {
  gateway.getGateway = async (p) => {
    calls.push(['GET', p]);
    return probe(p);
  };
  gateway.postGateway = async (p, b) => {
    calls.push(['POST', p, b]);
    return { status: 200, data: { result_html: 'placed', placed: true } };
  };
  const app = express();
  app.use(express.json());
  app.use('/api/trade', require(path.join(ROOT, 'routes', 'webtrade')));
  server = http.createServer(app);
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  base = `http://127.0.0.1:${server.address().port}`;
});

test.after(async () => {
  gateway.getGateway = realGet;
  gateway.postGateway = realPost;
  await new Promise((r) => server.close(r));
});

function confirm(token, body) {
  return new Promise((resolve, reject) => {
    const payload = JSON.stringify(body);
    const req = http.request(`${base}/api/trade/confirm`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
    }, (res) => {
      let d = '';
      res.on('data', (c) => { d += c; });
      res.on('end', () => resolve({ status: res.statusCode, data: d ? JSON.parse(d) : {} }));
    });
    req.on('error', reject);
    req.write(payload);
    req.end();
  });
}

const forwarded = () => calls.some((c) => c[0] === 'POST' && c[1] === '/trade/confirm');
const probed = () => calls.some((c) => c[0] === 'GET' && String(c[1]).startsWith('/trade/live_mode'));

// Every probe answer that is NOT the explicit paper word: live-capable, or
// nobody could tell. Each is refused for an account with no second factor.
const LIVE_OR_UNKNOWN = [
  ['a 200 saying live_allowed: true', () => ({ status: 200, data: { mode: 'LIVE', live_allowed: true } })],
  ['a 503', () => ({ status: 503, data: { error: 'unavailable' } })],
  ['a 503 whose body says live_allowed: false', () => ({ status: 503, data: { live_allowed: false } })],
  ["the gateway's own 429", () => ({ status: 429, data: { error: 'rate_limited' } })],
  ['a 200 with no live_allowed field', () => ({ status: 200, data: { mode: 'PAPER' } })],
  ['a 200 whose live_allowed is the STRING "false"', () => ({ status: 200, data: { live_allowed: 'false' } })],
  ['a 200 with no body', () => ({ status: 200, data: null })],
  ['a thrown fetch', () => { throw new Error('ECONNRESET'); }],
];

for (const [name, answer] of LIVE_OR_UNKNOWN) {
  test(`no 2FA enrolled + ${name}: refused before anything is forwarded`, async () => {
    probe = answer;
    calls.length = 0;
    const { token } = await account({ enrolled: false });
    const r = await confirm(token, { trade_id: 'TI-enrol0001' });
    assert.ok(probed(), 'the probe was asked for an account with no 2FA');
    assert.equal(r.status, 403);
    assert.equal(r.data.error, 'two_factor_enrollment_required');
    assert.equal(r.data.detail, DETAIL);
    assert.equal(forwarded(), false, 'THE DEFECT: a live confirm went out with no second factor');
  });
}

test('the refusal is not the code prompt: no 401 two_factor_required for an account with no code', async () => {
  probe = () => ({ status: 200, data: { mode: 'LIVE', live_allowed: true } });
  calls.length = 0;
  const { token } = await account({ enrolled: false });
  const r = await confirm(token, { trade_id: 'TI-enrol0002', totp_code: '123456' });
  assert.notEqual(r.status, 401, 'app.js prompts for a code on a 401 two_factor_required');
  assert.notEqual(r.data.error, 'two_factor_required');
  assert.equal(r.data.error, 'two_factor_enrollment_required');
  assert.equal(forwarded(), false, 'a typed code does not stand in for an enrolled factor');
});

test('no 2FA enrolled + the probe says paper: the confirm goes through, one tap, no code', async () => {
  probe = () => ({ status: 200, data: { mode: 'PAPER', live_allowed: false } });
  calls.length = 0;
  const { token } = await account({ enrolled: false });
  const r = await confirm(token, { trade_id: 'TI-enrol0003' });
  assert.ok(probed());
  assert.equal(r.status, 200);
  assert.ok(forwarded(), 'a paper confirm must stay frictionless');
});

test('2FA enrolled + live-capable: still asks for the code, and a valid code goes through', async () => {
  probe = () => ({ status: 200, data: { mode: 'LIVE', live_allowed: true } });
  calls.length = 0;
  const { token, row } = await account({ enrolled: true });
  let r = await confirm(token, { trade_id: 'TI-enrol0004' });
  assert.equal(r.status, 401);
  assert.equal(r.data.error, 'two_factor_required');
  assert.equal(forwarded(), false);
  const code = totp.hotp(row.totp_secret, Math.floor(Date.now() / 30000));
  r = await confirm(token, { trade_id: 'TI-enrol0004', totp_code: code });
  assert.equal(r.status, 200);
  assert.ok(forwarded());
});

test('2FA enrolled + the probe says paper: no code asked, as before', async () => {
  probe = () => ({ status: 200, data: { mode: 'PAPER', live_allowed: false } });
  calls.length = 0;
  const { token } = await account({ enrolled: true });
  const r = await confirm(token, { trade_id: 'TI-enrol0005' });
  assert.equal(r.status, 200);
  assert.ok(forwarded());
});

/**
 * Every live-trading control on the website is an admin's, decided by the
 * server.
 *
 * Owner rule since 8 December 2026: ordinary users paper trade, admins may
 * trade live. The dashboard says so in fourteen languages, and the bot turns a
 * member's live confirm into a paper fill (LIVE_ADMIN_ONLY). But
 * `POST /api/controls` and `POST /api/controls/venues` queued a member's
 * request to turn live on, change their live margin cap, leave paper, or pick
 * the venues their live orders route to, and nothing on the website asked
 * whose request it was. The bot's control pull was the only door, and it
 * refused only the first of the four.
 *
 * A control is a live-trading control when its only effect is on live orders
 * or on whether an account trades live. Those four are refused for anyone who
 * is not an admin (`plan`, re-read from the database by `isOperator`, the
 * reading every operator-only control on this site uses; a read that fails is
 * not an admin), with a 403 `admin_only`, before any 2FA prompt and before
 * anything is queued. The controls that only de-risk stay open to every
 * member: turning live off, pausing to paper, and the emergency stop. Both
 * arms are driven, for a member and an admin, on the real router.
 */

process.env.JWT_SECRET = 'j'.repeat(64);

const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const path = require('node:path');

const ROOT = path.join(__dirname, '..');
const jwt = require('jsonwebtoken');
const express = require('express');
const { pool } = require(path.join(ROOT, 'db'));
const totp = require(path.join(ROOT, 'lib', 'totp'));

const DETAIL = 'Blocked by your rule: live trading is admin-only. Your account '
  + 'paper trades; turning live off, pausing and the emergency stop stay open to you.';

let server;
let base;
let seq = 0;

// One account per case: the change limiter allows twenty a minute per user,
// and a table of cases against one account would measure the limiter.
async function account({ admin = false, enrolled = false } = {}) {
  seq += 1;
  const email = `live-ctl-${seq}@test.io`;
  await pool.execute('INSERT INTO users (email, password_hash, name) VALUES (?, ?, ?)',
    [email, 'x', 'Ctl']);
  const [rows] = await pool.execute('SELECT id FROM users WHERE email = ?', [email]);
  const uid = rows[0].id;
  await pool.execute('UPDATE users SET telegram_id = ? WHERE id = ?', [String(626200 + seq), uid]);
  const [u] = await pool.execute('SELECT * FROM users WHERE id = ?', [uid]);
  const row = u[0];
  // MemoryDB hands back the stored row: set what the routes read on it, as
  // webtrade_stepup_probe_fails_safe.test.js does.
  row.telegram_linked = true;
  row.plan = admin ? 'admin' : 'free';
  row.totp_enabled = enrolled ? 1 : 0;
  row.totp_secret = enrolled ? totp.generateSecret() : null;
  return { uid, row, token: jwt.sign({ user_id: uid, email }, process.env.JWT_SECRET) };
}

async function queued(uid) {
  const [rows] = await pool.execute(
    'SELECT live_enabled, max_margin, paused, venues FROM pending_controls WHERE user_id = ?', [uid]);
  return rows[0] || null;
}

test.before(async () => {
  const app = express();
  app.use(express.json());
  app.use('/api/controls', require(path.join(ROOT, 'routes', 'controls')));
  server = http.createServer(app);
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  base = `http://127.0.0.1:${server.address().port}`;
});

test.after(async () => {
  await new Promise((r) => server.close(r));
});

function post(token, route, body) {
  return new Promise((resolve, reject) => {
    const payload = JSON.stringify(body || {});
    const req = http.request(`${base}/api/controls${route}`, {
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

// ── a member: every live-trading control is refused, nothing is queued ────

const LIVE_ONLY = [
  ['turning live on', '', { live_enabled: true }],
  ['raising the live margin cap', '', { max_margin: 250 }],
  ['lowering the live margin cap', '', { max_margin: 5 }],
  ['clearing the live margin cap', '', { max_margin: 0 }],
  ['leaving paper (un-pausing)', '', { paused: false }],
  ['live on beside a pause', '', { live_enabled: true, paused: true }],
  ['choosing live venues', '/venues', { venues: ['bitget'] }],
  ['clearing live venues', '/venues', { venues: [] }],
];

for (const [what, route, body] of LIVE_ONLY) {
  test(`a member is refused ${what}, and nothing is queued`, async () => {
    const { uid, token } = await account();
    const r = await post(token, route, body);
    assert.equal(r.status, 403, JSON.stringify(r.data));
    assert.equal(r.data.error, 'admin_only');
    assert.equal(r.data.detail, DETAIL);
    assert.equal(await queued(uid), null, 'a refused live control was queued for the bot');
  });
}

test('a member with 2FA enrolled is refused before any code is asked for', async () => {
  // A prompt for a code the server will then refuse anyway is a door that
  // claims to open. The 401 two_factor_required would make the browser ask.
  const { uid, token } = await account({ enrolled: true });
  const r = await post(token, '', { live_enabled: true });
  assert.equal(r.status, 403);
  assert.equal(r.data.error, 'admin_only');
  assert.equal(await queued(uid), null);
});

test('a plan that cannot be read is not an admin', async () => {
  const { uid, token } = await account({ admin: true });
  const real = pool.execute.bind(pool);
  pool.execute = async (sql, params) => {
    if (/SELECT plan FROM users/.test(sql)) throw new Error('db down');
    return real(sql, params);
  };
  try {
    const r = await post(token, '', { max_margin: 50 });
    assert.equal(r.status, 403);
    assert.equal(r.data.error, 'admin_only');
  } finally { pool.execute = real; }
  assert.equal(await queued(uid), null);
});

// ── a member: the controls that only de-risk stay open ────────────────────

test('a member can still turn live off', async () => {
  const { uid, token } = await account();
  const r = await post(token, '', { live_enabled: false });
  assert.equal(r.status, 200, JSON.stringify(r.data));
  assert.equal(Number((await queued(uid)).live_enabled), 0);
});

test('a member can still pause to paper', async () => {
  const { uid, token } = await account();
  const r = await post(token, '', { paused: true });
  assert.equal(r.status, 200, JSON.stringify(r.data));
  assert.equal(Number((await queued(uid)).paused), 1);
});

test('a member can still press the emergency stop', async () => {
  const { uid, token } = await account();
  const r = await post(token, '/stop', {});
  assert.equal(r.status, 200, JSON.stringify(r.data));
  const row = await queued(uid);
  assert.equal(Number(row.live_enabled), 0);
  assert.equal(Number(row.paused), 1);
});

// ── an admin: the same requests reach the bot ─────────────────────────────

test('an admin can turn live on (the bot pull still decides)', async () => {
  const { uid, token } = await account({ admin: true });
  const r = await post(token, '', { live_enabled: true });
  assert.equal(r.status, 200, JSON.stringify(r.data));
  assert.equal(Number((await queued(uid)).live_enabled), 1);
});

test('an admin can set the live margin cap and leave paper', async () => {
  const { uid, token } = await account({ admin: true });
  const r = await post(token, '', { max_margin: 250, paused: false });
  assert.equal(r.status, 200, JSON.stringify(r.data));
  const row = await queued(uid);
  assert.equal(Number(row.max_margin), 250);
  assert.equal(Number(row.paused), 0);
});

test('an admin can choose live venues', async () => {
  const { uid, token } = await account({ admin: true });
  const r = await post(token, '/venues', { venues: [] });
  assert.equal(r.status, 200, JSON.stringify(r.data));
  assert.notEqual(await queued(uid), null);
});

test('an admin with 2FA enrolled is still asked for a code to turn live on', async () => {
  // The admin gate comes before the step-up, not instead of it.
  const { uid, token } = await account({ admin: true, enrolled: true });
  const r = await post(token, '', { live_enabled: true });
  assert.equal(r.status, 401, JSON.stringify(r.data));
  assert.equal(r.data.error, 'two_factor_required');
  assert.equal(await queued(uid), null);
});

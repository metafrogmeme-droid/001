'use strict';
/**
 * An equity reading of 0 was taken as a measured basis, and the drawdown
 * came out at 100%.
 *
 * `deriveStartEquity` reconstructs the starting balance as
 * `snapshot - realized net`. With a snapshot of 0 and one close of -12.43
 * that is `0 - (-12.43) = 12.43`: the starting balance was DERIVED FROM THE
 * LOSS ITSELF, so the loss was 100% of it by construction, whatever the
 * account really held. A snapshot of 0 (or below) is an account nobody
 * read, the same as no snapshot: the basis is unmeasured, and no percentage
 * is computed against it. The 10,000 default goes the same way.
 *
 * Both arms are driven: the unmeasured account publishes no drawdown % and
 * no return %, and an account with a real reading (629.95 after a -30 close)
 * keeps the figures it had.
 */
process.env.JWT_SECRET = 'j'.repeat(64);
delete process.env.DATABASE_URL;

const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const express = require('express');
const authModule = require('../auth');
const { pool } = require('../db');
const { deriveStartEquity } = require('../lib/equity_basis');
const { computePerformance } = require('../lib/trade_performance');
const { computeReputation } = require('../lib/reputation');
const { coverageNote, isEstimate } = require('../public/js/basis-note');

const close = (pnl) => ({
  symbol: 'BTC/USDT', direction: 'LONG', pnl, size_usd: 200, fees: 0.1,
  opened_at: '2026-12-01T00:00:00Z', closed_at: '2026-12-01T05:00:00Z',
});

// ── the helper ──────────────────────────────────────────────────────────────

test('an equity reading of 0 beside a loss is unmeasured, never a basis of the loss', () => {
  const b = deriveStartEquity([close(-12.43)], 0);
  assert.equal(b.start_equity, null,
    'a starting balance was derived from the loss it is then divided into');
  assert.equal(b.basis_source, 'unmeasured');
  assert.equal(b.basis_is_estimate, true);
  assert.equal(b.scored_trades, 1);
});

test('every reading that is not a positive number is unmeasured', () => {
  for (const snap of [0, '0', '0.00', -5, '-0.01', null, undefined, NaN, '', 'n/a']) {
    const b = deriveStartEquity([close(-12.43)], snap);
    assert.equal(b.start_equity, null, `snapshot ${JSON.stringify(snap)}`);
    assert.equal(b.basis_source, 'unmeasured', `snapshot ${JSON.stringify(snap)}`);
    assert.equal(b.basis_is_estimate, true, `snapshot ${JSON.stringify(snap)}`);
  }
});

test('a positive reading keeps the basis it had', () => {
  const b = deriveStartEquity([close(-30)], 629.95);
  assert.equal(b.start_equity, 659.95);
  assert.equal(b.basis_source, 'equity_snapshot');
  assert.equal(b.basis_is_estimate, false);
});

// ── the readers ─────────────────────────────────────────────────────────────

test('a drawdown over an unmeasured basis has an amount and no percent', () => {
  const p = computePerformance([close(-12.43)], { startEquity: null });
  assert.equal(p.drawdown.max_pct, null);
  assert.equal(p.drawdown.max_abs, 12.43, 'the amount was measured and stays');
  // The other arm: -30 off a 659.95 start is 4.5% of the peak.
  const q = computePerformance([close(-30)], { startEquity: 659.95 });
  assert.equal(q.drawdown.max_pct, 4.5);
});

test('the reputation carries no drawdown percent, and no flag about one, over an unmeasured basis', () => {
  const r = computeReputation([close(-12.43)], { startEquity: null });
  assert.equal(r.metrics.max_drawdown_pct, null);
  assert.equal(r.flags.some((f) => f.key === 'high_drawdown'), false);
  const m = computeReputation([close(-30)], { startEquity: 659.95 });
  assert.equal(m.metrics.max_drawdown_pct, 4.5);
});

test('the card says the percentage is not measured', () => {
  const note = coverageNote({
    basis_source: 'unmeasured', scored_trades: 1, unpriced_trades: 0, basis_is_estimate: true });
  assert.match(note, /not measured/);
  assert.doesNotMatch(note, /default starting balance/,
    'no default is divided into any more, so the card must not say one is');
  assert.equal(isEstimate({ basis_source: 'unmeasured' }), true);
});

test('the readiness axis is unobserved, and its sentence does not say there are no trades', () => {
  const { scoreReadiness } = require('../lib/guardian_readiness');
  const basis = deriveStartEquity([close(-12.43)], 0);
  const perf = computePerformance([close(-12.43)], { startEquity: basis.start_equity });
  const axis = scoreReadiness({ drawdownPct: perf.drawdown.max_pct })
    .subscores.find((a) => a.key === 'drawdown');
  assert.equal(axis.score, null, 'a 100% drawdown nobody measured scored the axis');
  assert.match(axis.note, /no equity reading/);
  const real = scoreReadiness({ drawdownPct: 4.5 }).subscores.find((a) => a.key === 'drawdown');
  assert.equal(typeof real.score, 'number');
  assert.match(real.note, /Max drawdown/);
});

// ── the routes ──────────────────────────────────────────────────────────────

let server, base;

function req(method, p, { token, body } = {}) {
  return new Promise((resolve, reject) => {
    const payload = body ? JSON.stringify(body) : null;
    const r = http.request(`${base}${p}`, {
      method,
      headers: {
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        ...(payload ? { 'Content-Type': 'application/json' } : {}),
      },
    }, (res) => {
      let d = '';
      res.on('data', (c) => { d += c; });
      res.on('end', () => resolve({ status: res.statusCode, data: d ? JSON.parse(d) : {} }));
    });
    r.on('error', reject);
    if (payload) r.write(payload);
    r.end();
  });
}

let n = 0;
async function member(handle, pnl, equity) {
  const r = await req('POST', '/api/auth/register',
    { body: { email: `zerobasis${++n}_${Date.now()}@test.io`, password: 'x'.repeat(12) } });
  const { token, user_id: id } = r.data;
  assert.ok(token, JSON.stringify(r.data));
  const o = await req('POST', '/api/leaderboard/opt-in', { token, body: { handle } });
  assert.equal(o.status, 200, JSON.stringify(o.data));
  await pool.execute(
    "INSERT INTO trades (user_id, symbol, direction, entry_price, exit_price, size_usd, pnl, fees, status, pattern, opened_at, closed_at) VALUES (?,?,?,?,?,?,?,?,'CLOSED',?,?,?)",
    [id, 'BTC/USDT', 'LONG', 60000, 59000, 200, pnl, 0.1, 'x', new Date(Date.now() - 7200e3), new Date(Date.now() - 3600e3)]);
  await pool.execute(
    'INSERT INTO equity_snapshots (user_id, equity, snapshot_at) VALUES (?, ?, ?)',
    [id, equity, new Date()]);
  return { token, id };
}

let zero, real;
test.before(async () => {
  const app = express();
  app.use(express.json());
  app.use('/api/auth', authModule.router);
  app.use('/api/trades', require('../routes/trades'));
  app.use('/api/reputation', require('../routes/reputation'));
  app.use('/api/leaderboard', require('../routes/leaderboard'));
  await new Promise((res) => { server = app.listen(0, '127.0.0.1', res); });
  base = `http://127.0.0.1:${server.address().port}`;
  zero = await member('desk_zero_eq', -12.43, 0);
  real = await member('desk_real_eq', -30, 629.95);
});
test.after(() => { if (server) server.close(); });

test('/api/trades/breakdown: no drawdown percent over a 0 reading, 4.5% over a real one', async () => {
  const z = await req('GET', '/api/trades/breakdown', { token: zero.token });
  assert.equal(z.status, 200, JSON.stringify(z.data));
  assert.equal(z.data.drawdown.max_pct, null,
    `a 0 equity reading published a ${z.data.drawdown.max_pct}% drawdown`);
  assert.equal(z.data.basis.basis_source, 'unmeasured');
  assert.equal(z.data.basis.start_equity, null);
  assert.equal(z.data.basis.basis_is_estimate, true);

  const r = await req('GET', '/api/trades/breakdown', { token: real.token });
  assert.equal(r.data.drawdown.max_pct, 4.5);
  assert.equal(r.data.basis.basis_source, 'equity_snapshot');
  assert.equal(r.data.basis.start_equity, 659.95);
});

test('/api/reputation: no drawdown percent over a 0 reading, 4.5% over a real one', async () => {
  const z = await req('GET', '/api/reputation', { token: zero.token });
  assert.equal(z.status, 200, JSON.stringify(z.data));
  assert.equal(z.data.metrics.max_drawdown_pct, null,
    `a 0 equity reading published a ${z.data.metrics.max_drawdown_pct}% drawdown`);
  assert.equal(z.data.coverage.basis_source, 'unmeasured');
  assert.equal('start_equity' in z.data.coverage, false, 'the reputation payload is dollar-free');

  const r = await req('GET', '/api/reputation', { token: real.token });
  assert.equal(r.data.metrics.max_drawdown_pct, 4.5);
  assert.equal(r.data.coverage.basis_source, 'equity_snapshot');
});

test('/api/leaderboard: no return over a 0 reading, the own-basis return over a real one', async () => {
  const b = (await req('GET', '/api/leaderboard', { token: real.token })).data;
  const z = b.rows.find((x) => x.handle === 'desk_zero_eq');
  const r = b.rows.find((x) => x.handle === 'desk_real_eq');
  assert.ok(z && r, JSON.stringify(b.rows));
  assert.equal(z.return_pct, null);
  assert.equal(z.rank, null, 'a member with no return has no rank by return');
  assert.equal(r.return_pct, -4.55);   // -30 / 659.95
});

'use strict';
/**
 * Every bot sync deleted the agent's equity curve and wrote one point.
 *
 * `POST /api/bot/sync` ran `DELETE FROM equity_snapshots WHERE user_id = ?`
 * before inserting the reading it was sent, so the public track record never
 * held two points from two syncs: `/track` printed "Not enough equity
 * snapshots yet", and the return and the drawdown had nothing to measure. A
 * reading of 0 was stored as a point, too.
 *
 * A sync APPENDS now. A reading is stored only when it is a number above
 * zero, a repeat of the last reading inside five minutes is skipped, and
 * readings older than thirty days thin to one per day, in the transaction
 * that writes the trades. The trades are still replaced, and each row can
 * carry the `record_source` the bot named. `BOT_RECORD_SOURCE` pins the one
 * source this site accepts (409 `stale_source` for any other), and
 * `record_reset` clears the curve only on the sync that changes the source.
 *
 * Driven through the real sync and track routes against the in-memory
 * database, and the page's own script draws the curve the route returns.
 */
process.env.JWT_SECRET = process.env.JWT_SECRET || 'j'.repeat(64);
process.env.BOT_SYNC_SECRET = process.env.BOT_SYNC_SECRET || 's'.repeat(48);
delete process.env.DATABASE_URL;
delete process.env.BOT_RECORD_SOURCE;

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const http = require('node:http');
const express = require('express');
const { pool } = require('../db');
const recordEpoch = require('../lib/record_epoch');
const { surplusSnapshotIds, recordSourceChanged } = require('../lib/bot_record');

const SECRET = process.env.BOT_SYNC_SECRET;
const OPERATOR = parseInt(process.env.BOT_USER_ID) || 1;
const OTHER = OPERATOR + 76;
const MIN = 60e3, DAY = 86400e3;
let server, base;

test.before(async () => {
  const app = express();
  app.use(express.json());
  app.use('/api/bot/sync', require('../routes/sync'));
  app.use('/api/public', require('../routes/track'));
  server = http.createServer(app);
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  base = `http://127.0.0.1:${server.address().port}`;
});
test.after(() => server && server.close());
test.beforeEach(() => {
  pool.trades = [];
  pool.snapshots = [];
  delete process.env.BOT_RECORD_SOURCE;
});

function call(method, p, body) {
  return new Promise((resolve, reject) => {
    const data = body ? JSON.stringify(body) : '';
    const r = http.request(`${base}${p}`, {
      method,
      headers: { 'Content-Type': 'application/json',
                 'Content-Length': Buffer.byteLength(data),
                 'X-Bot-Secret': SECRET },
    }, (res) => {
      let s = '';
      res.on('data', (c) => { s += c; });
      res.on('end', () => resolve({ status: res.statusCode, body: s ? JSON.parse(s) : null }));
    });
    r.on('error', reject);
    r.end(data);
  });
}
const sync = (body) => call('POST', '/api/bot/sync', { positions: [], closed_trades: [], ...body });
const event = (body) => call('POST', '/api/bot/sync/trade-event', body);

const closed = (pnl, at = Date.now() - 30 * MIN) => ({
  symbol: 'SOL/USDT', direction: 'LONG', entry_price: 100, exit_price: 101,
  size_usd: 100, pnl, fees: 0.1, pattern: 'm',
  opened_at: new Date(at - 60 * MIN).toISOString(), closed_at: new Date(at).toISOString(),
});
const open = { symbol: 'ETH/USDT', direction: 'LONG', entry_price: 3000, size_usd: 150 };

async function plant(equity, at, user = OPERATOR) {
  await pool.execute(
    'INSERT INTO equity_snapshots (user_id, equity, snapshot_at) VALUES (?, ?, ?)',
    [user, equity, new Date(at)]);
}
const curveOf = (user = OPERATOR) => pool.snapshots
  .filter((s) => s.user_id === user)
  .sort((a, b) => new Date(a.snapshot_at) - new Date(b.snapshot_at))
  .map((s) => Number(s.equity));
const tradesOf = () => pool.trades.filter((t) => t.user_id === OPERATOR);

// ── append-only ─────────────────────────────────────────────────────────────

test('a second sync adds a point; it does not replace the first', async () => {
  await plant(600, Date.now() - 20 * DAY);
  await plant(610, Date.now() - 60 * MIN);
  const a = await sync({ equity: 629.95 });
  assert.equal(a.status, 200, JSON.stringify(a.body));
  assert.equal(a.body.synced.snapshot, true);
  const b = await sync({ equity: 640.1 });
  assert.equal(b.body.synced.snapshot, true);
  assert.deepEqual(curveOf(), [600, 610, 629.95, 640.1],
    'a sync deleted equity readings it was not sent');
});

test('two readings in one instant: the later one is the last reading', async (t) => {
  // `snapshot_at` is a TIMESTAMP, one second wide, so two pushes inside a
  // second tie on it. "The last reading" was `ORDER BY snapshot_at DESC
  // LIMIT 1` with nothing to break the tie, and the older row could answer:
  // a repeat was then compared with the reading before it and stored again.
  t.mock.timers.enable({ apis: ['Date'], now: Date.now() });
  await sync({ equity: 600 });
  assert.equal((await sync({ equity: 610 })).body.synced.snapshot, true);
  assert.equal((await sync({ equity: 610 })).body.synced.snapshot, false,
    'a repeat was compared with an older reading of the same instant');
  assert.equal((await event({ event: 'open', event_id: 'ev-tie', trade: open, equity: 610 }))
    .status, 200);
  assert.deepEqual(curveOf(), [600, 610]);
});

test('every ordered read of the curve breaks a tie in snapshot_at by id', () => {
  // A scan, because the claim is about every statement: one reader left
  // without the tie-break answers an older reading of the same second.
  const { codeOnly } = require('./helpers/code_only');
  const root = path.join(__dirname, '..');
  const seen = [];
  for (const dir of ['routes', 'lib']) {
    for (const f of fs.readdirSync(path.join(root, dir)).filter((n) => n.endsWith('.js'))) {
      const src = codeOnly(fs.readFileSync(path.join(root, dir, f), 'utf8'));
      for (const m of src.matchAll(/ORDER BY snapshot_at (ASC|DESC)(, id (ASC|DESC))?/g)) {
        seen.push(`${dir}/${f}`);
        assert.equal(m[3], m[1], `${dir}/${f}: ${m[0]} leaves a tie in snapshot_at to chance`);
      }
    }
  }
  assert.ok(seen.length >= 10, `the scan found ${seen.length} ordered reads; it has lost its shape`);
});

test('a reading that is not a number above zero is not a point, and deletes none', async () => {
  await plant(610, Date.now() - 60 * MIN);
  for (const equity of [0, -12.43, null, undefined, '629.95', NaN]) {
    const r = await sync({ equity });
    assert.equal(r.status, 200, JSON.stringify(r.body));
    assert.equal(r.body.synced.snapshot, false, `equity ${JSON.stringify(equity)} was stored`);
  }
  assert.deepEqual(curveOf(), [610]);
});

test('the trades are still replaced by what the sync carries', async () => {
  await sync({ equity: 600, closed_trades: [closed(1), closed(2)], positions: [open] });
  assert.equal(tradesOf().length, 3);
  await sync({ equity: 601, closed_trades: [closed(3)] });
  assert.deepEqual(tradesOf().map((t) => Number(t.pnl)), [3]);
});

// ── dedupe ──────────────────────────────────────────────────────────────────

test('a repeat of the last reading inside five minutes is skipped', async () => {
  await plant(629.95, Date.now() - 1 * MIN);
  assert.equal((await sync({ equity: 629.95 })).body.synced.snapshot, false);
  assert.equal((await sync({ equity: 629.96 })).body.synced.snapshot, false,
    'a reading within 0.01 of the last, a minute later, is the same reading');
  assert.deepEqual(curveOf(), [629.95]);
});

test('a different reading inside five minutes is a point', async () => {
  await plant(629.95, Date.now() - 1 * MIN);
  assert.equal((await sync({ equity: 629.97 })).body.synced.snapshot, true);
  assert.deepEqual(curveOf(), [629.95, 629.97]);
});

test('the same reading after five minutes is a point', async () => {
  await plant(629.95, Date.now() - 6 * MIN);
  assert.equal((await sync({ equity: 629.95 })).body.synced.snapshot, true);
  assert.deepEqual(curveOf(), [629.95, 629.95]);
});

// ── retention ───────────────────────────────────────────────────────────────

const utcDay = (daysAgo, hour) =>
  Math.floor((Date.now() - daysAgo * DAY) / DAY) * DAY + hour * 3600e3;

async function plantHistory() {
  // Two days older than thirty days, several readings each, out of order.
  await plant(405, utcDay(40, 12));
  await plant(420, utcDay(40, 20));     // the last of its day
  await plant(400, utcDay(40, 5));
  await plant(450, utcDay(35, 3));
  await plant(455, utcDay(35, 9));      // the last of its day
  // Inside thirty days: one day, three readings, all kept.
  await plant(500, utcDay(29, 1));
  await plant(505, utcDay(29, 2));
  await plant(510, utcDay(29, 3));
  // Another account's old readings are not this sync's to thin.
  await plant(70, utcDay(40, 5), OTHER);
  await plant(71, utcDay(40, 6), OTHER);
}

test('readings older than thirty days thin to the last of each day; newer ones all stay', async () => {
  await plantHistory();
  const r = await sync({ equity: 520 });
  assert.equal(r.status, 200, JSON.stringify(r.body));
  assert.deepEqual(curveOf(), [420, 455, 500, 505, 510, 520]);
  assert.deepEqual(curveOf(OTHER), [70, 71]);
});

test('a sync that fails thins nothing: the prune is in the transaction', async () => {
  await plantHistory();
  const real = pool.execute;
  pool.execute = async (sql, ...rest) => {
    if (/^\s*INSERT INTO trades/i.test(String(sql))) throw new Error('simulated bad row');
    return real.call(pool, sql, ...rest);
  };
  let r;
  try { r = await sync({ equity: 520, closed_trades: [closed(1)] }); } finally { pool.execute = real; }
  assert.equal(r.status, 500);
  assert.deepEqual(curveOf(), [400, 405, 420, 450, 455, 500, 505, 510],
    'a rolled-back sync kept its deletes or its new reading');
});

test('which readings are surplus: all but the last of each UTC day, and never an undated one', () => {
  const rows = [
    { id: 1, snapshot_at: new Date('2026-10-01T05:00:00Z') },
    { id: 2, snapshot_at: new Date('2026-10-01T23:59:59Z') },
    { id: 3, snapshot_at: new Date('2026-10-02T00:00:00Z') },
    { id: 4, snapshot_at: 'not a date' },
    { id: 5, snapshot_at: new Date('2026-10-01T12:00:00Z') },
    { id: 6, snapshot_at: new Date(NaN) },   // two undated rows: neither is the other's surplus
  ];
  assert.deepEqual(surplusSnapshotIds(rows).sort(), [1, 5]);
  assert.deepEqual(surplusSnapshotIds([]), []);
});

// ── the source pin ──────────────────────────────────────────────────────────

test('each row carries the source the sync named, and none when it named none', async () => {
  await sync({ equity: 600, record_source: 'bitget-main', closed_trades: [closed(1)], positions: [open] });
  assert.deepEqual(tradesOf().map((t) => t.source), ['bitget-main', 'bitget-main']);
  await sync({ equity: 601, closed_trades: [closed(1)] });
  assert.deepEqual(tradesOf().map((t) => t.source), [null]);
});

test('a source that is not a string of 1 to 40 characters is refused, and nothing is written', async () => {
  await sync({ equity: 600, closed_trades: [closed(1)] });
  for (const record_source of ['x'.repeat(41), '', 7, { a: 1 }, true]) {
    const r = await sync({ equity: 700, record_source, closed_trades: [] });
    assert.equal(r.status, 400, `record_source ${JSON.stringify(record_source)}`);
    assert.equal(r.body.error, 'invalid_record_source');
  }
  assert.equal((await sync({ equity: 601, record_source: 'x'.repeat(40) })).status, 200);
  assert.deepEqual(curveOf(), [600, 601]);
});

test('BOT_RECORD_SOURCE set: another source, or none, is 409 stale_source and writes nothing', async () => {
  await sync({ equity: 600, record_source: 'acct-b', closed_trades: [closed(1)] });
  process.env.BOT_RECORD_SOURCE = 'acct-b';
  for (const body of [{ record_source: 'acct-a' }, {}, { record_source: 'acct-a', record_reset: true }]) {
    const r = await sync({ equity: 5, closed_trades: [], ...body });
    assert.equal(r.status, 409, JSON.stringify(body));
    assert.deepEqual(r.body, { ok: false, error: 'stale_source' });
  }
  assert.equal(tradesOf().length, 1, 'a refused sync replaced the trades');
  assert.deepEqual(curveOf(), [600], 'a refused sync touched the curve');
  // The other arm: the pinned source is accepted.
  const ok = await sync({ equity: 612, record_source: 'acct-b', closed_trades: [closed(1), closed(2)] });
  assert.equal(ok.status, 200, JSON.stringify(ok.body));
  assert.equal(tradesOf().length, 2);
  assert.deepEqual(curveOf(), [600, 612]);
});

test('BOT_RECORD_SOURCE unset: any source is accepted', async () => {
  assert.equal((await sync({ equity: 600, record_source: 'acct-a' })).status, 200);
  assert.equal((await sync({ equity: 601 })).status, 200);
});

// ── the one-time reset ──────────────────────────────────────────────────────

test('record_reset clears the curve on the sync that changes the source, and on no later one', async () => {
  // The old account: rows with no source, and its curve.
  await sync({ equity: 12.43, closed_trades: [closed(-12.43)] });
  await plant(3, Date.now() - 10 * DAY);
  assert.deepEqual(curveOf(), [3, 12.43]);

  const cut = await sync({ equity: 629.95, record_source: 'acct-b', record_reset: true,
    closed_trades: [closed(-30)] });
  assert.equal(cut.status, 200, JSON.stringify(cut.body));
  assert.equal(cut.body.synced.record_reset, true);
  assert.deepEqual(curveOf(), [629.95], 'the old account\'s readings were kept under the new source');

  const again = await sync({ equity: 640.1, record_source: 'acct-b', record_reset: true,
    closed_trades: [closed(-30), closed(10.15)] });
  assert.equal(again.body.synced.record_reset, false);
  assert.deepEqual(curveOf(), [629.95, 640.1], 'a repeated record_reset wiped the curve again');
});

test('record_reset does nothing without a change of source', async () => {
  await sync({ equity: 600, record_source: 'acct-b', closed_trades: [closed(1)] });
  // No source named; a flag that is not `true`; no rows to differ from.
  for (const body of [{ record_reset: true }, { record_source: 'acct-c', record_reset: 'true' }]) {
    const r = await sync({ equity: 610, closed_trades: [closed(1)], ...body, });
    assert.equal(r.body.synced.record_reset, false, JSON.stringify(body));
  }
  assert.deepEqual(curveOf(), [600, 610]);
  pool.trades = [];
  const r = await sync({ equity: 620, record_source: 'acct-d', record_reset: true });
  assert.equal(r.body.synced.record_reset, false, 'an empty record has no source to change from');
  assert.deepEqual(curveOf(), [600, 610, 620]);
});

test('a change of source without record_reset keeps the curve', async () => {
  await sync({ equity: 600, record_source: 'acct-a', closed_trades: [closed(1)] });
  const r = await sync({ equity: 610, record_source: 'acct-b', closed_trades: [closed(1)] });
  assert.equal(r.body.synced.record_reset, false);
  assert.deepEqual(curveOf(), [600, 610]);
  assert.deepEqual(tradesOf().map((t) => t.source), ['acct-b']);
});

test('a row a trade event added without a source does not make the record another account', async () => {
  await sync({ equity: 600, record_source: 'acct-b', closed_trades: [closed(1)] });
  const e = await event({ event: 'open', event_id: 'ev-unsourced', trade: open, equity: 600 });
  assert.equal(e.status, 200, JSON.stringify(e.body));
  assert.deepEqual(tradesOf().map((t) => t.source).sort(), ['acct-b', null].sort());
  const r = await sync({ equity: 610, record_source: 'acct-b', record_reset: true, closed_trades: [closed(1)] });
  assert.equal(r.body.synced.record_reset, false);
  assert.deepEqual(curveOf(), [600, 610]);
});

test('what counts as a change of source', () => {
  assert.equal(recordSourceChanged([], 'b'), false, 'no rows: nothing to change from');
  assert.equal(recordSourceChanged([null], 'b'), true, 'rows that never named a source');
  assert.equal(recordSourceChanged(['a'], 'b'), true);
  assert.equal(recordSourceChanged(['a', 'b'], 'b'), true);
  assert.equal(recordSourceChanged(['b'], 'b'), false);
  assert.equal(recordSourceChanged(['b', null], 'b'), false);
  assert.equal(recordSourceChanged(['a'], null), false, 'a sync that names no source changes none');
});

// ── /trade-event ────────────────────────────────────────────────────────────

test('a trade event appends its reading under the same rules, and stores its source', async () => {
  await plant(600, Date.now() - 60 * MIN);
  const a = await event({ event: 'open', event_id: 'ev-1', trade: open, equity: 612.5,
    record_source: 'acct-b' });
  assert.equal(a.status, 200, JSON.stringify(a.body));
  assert.deepEqual(curveOf(), [600, 612.5]);
  assert.deepEqual(tradesOf().map((t) => t.source), ['acct-b']);
  // A repeat inside five minutes, then readings that are not numbers above zero.
  await event({ event: 'open', event_id: 'ev-2', trade: { ...open, symbol: 'BTC/USDT' }, equity: 612.5 });
  await event({ event: 'open', event_id: 'ev-2b', trade: { ...open, symbol: 'XRP/USDT' }, equity: '700.25' });
  const c = await event({ event: 'close', event_id: 'ev-3', record_source: 'acct-b',
    trade: { ...open, exit_price: 3010, pnl: 0.5, closed_at: new Date().toISOString() }, equity: 0 });
  assert.equal(c.status, 200, JSON.stringify(c.body));
  assert.deepEqual(curveOf(), [600, 612.5], 'a trade event stored a repeat, a string or a 0');
  const closedRow = tradesOf().find((t) => t.status === 'CLOSED');
  assert.equal(closedRow.source, 'acct-b', 'the close row does not carry the source the event named');
});

test('a trade event from another source is 409 stale_source when the source is pinned', async () => {
  process.env.BOT_RECORD_SOURCE = 'acct-b';
  for (const record_source of ['acct-a', undefined]) {
    const r = await event({ event: 'open', event_id: `ev-pin-${record_source}`, trade: open,
      equity: 612.5, record_source });
    assert.equal(r.status, 409);
    assert.deepEqual(r.body, { ok: false, error: 'stale_source' });
  }
  assert.equal(tradesOf().length, 0);
  assert.deepEqual(curveOf(), []);
  const ok = await event({ event: 'open', event_id: 'ev-pin-ok', trade: open, equity: 612.5,
    record_source: 'acct-b' });
  assert.equal(ok.status, 200, JSON.stringify(ok.body));
  assert.equal(tradesOf().length, 1);
});

// ── the public record ───────────────────────────────────────────────────────

const record = async () => {
  recordEpoch.bump();     // planted rows did not come through a route that bumps
  const r = await call('GET', '/api/public/track-record');
  assert.equal(r.status, 200, JSON.stringify(r.body));
  return r.body;
};

/** What the page's own script draws into the curve, from `payload`. */
async function trackPage(payload) {
  const html = fs.readFileSync(path.join(__dirname, '..', 'public', 'track.html'), 'utf8');
  const scripts = [...html.matchAll(/<script>\n([\s\S]*?)<\/script>/g)]
    .map((m) => m[1]).filter((s) => s.includes('/api/public/track-record'));
  assert.equal(scripts.length, 1, 'the script that draws /track is not where this test reads it');
  const els = new Map();
  const el = (id) => {
    if (!els.has(id)) {
      els.set(id, { id, textContent: '', innerHTML: '', hidden: false, style: {},
        classList: { add() {}, remove() {} }, setAttribute() {} });
    }
    return els.get(id);
  };
  const ctx = {
    window: {}, document: { getElementById: el },
    fetch: async () => ({ ok: true, status: 200, json: async () => payload }),
  };
  vm.createContext(ctx);
  vm.runInContext(scripts[0], ctx);
  for (let i = 0; i < 5; i += 1) await new Promise((r) => setImmediate(r));
  return { el, tiles: el('tiles').innerHTML };
}
const pointsDrawn = (svg) => {
  const lines = [...svg.matchAll(/<polyline points="([^"]*)" fill="none"/g)];
  return lines.length === 1 ? lines[0][1].trim().split(/\s+/).length : 0;
};

test('/track draws an equity curve from two syncs', async () => {
  await sync({ equity: 629.95, closed_trades: [closed(-30, Date.now() - 20 * MIN)] });
  await sync({ equity: 640.1, closed_trades: [closed(-30, Date.now() - 20 * MIN), closed(10.15, Date.now() - 1000)] });
  const d = await record();
  assert.ok(d.equity_curve_idx.length >= 2,
    `the record holds ${d.equity_curve_idx.length} curve point(s) after two syncs`);
  assert.equal(d.equity_curve_idx[0].idx, 100);
  assert.equal(d.stats.return_pct, 1.61);          // 640.10 / 629.95 - 1
  assert.equal(d.stats.max_drawdown_pct, 0);       // measured, and flat
  assert.equal(d.capital_events, 0);

  const page = await trackPage(d);
  assert.ok(pointsDrawn(page.el('curve').innerHTML) >= 2, page.el('curve').innerHTML);
  assert.equal(page.el('curveEmpty').hidden, false, 'the stub starts every element visible');
  assert.equal(page.el('curve').hidden, false, 'the page hid the curve it was sent');
  assert.match(page.tiles, /\+1\.61%/);
});

test('/track over an equity of 0 and a loss of 12.43: no drawdown, no return, never 100%', async () => {
  // A reading of 0 already in the table (stored before this change), beside the loss.
  await plant(0, Date.now() - 60 * MIN);
  await sync({ equity: 0, closed_trades: [closed(-12.43)] });
  const d = await record();
  assert.equal(d.stats.max_drawdown_pct, null);
  assert.equal(d.stats.return_pct, null);
  assert.deepEqual(d.equity_curve_idx, []);
  const page = await trackPage(d);
  assert.equal(page.el('curve').hidden, true);
  assert.doesNotMatch(page.tiles, /100(\.0+)?%/);
});

test('the dashboard curve ends at the newest reading, however many there are', async () => {
  // `ORDER BY snapshot_at ASC LIMIT 365` served the OLDEST 365: once a curve
  // could grow past that, its newest readings were never drawn.
  const jwt = require('jsonwebtoken');
  const app = express();
  app.use('/api/trades', require('../routes/trades'));
  const s = await new Promise((res) => { const x = app.listen(0, '127.0.0.1', () => res(x)); });
  await pool.execute('INSERT INTO users (email, password_hash, name) VALUES (?, ?, ?)',
    ['curve@test.io', 'x', 'Curve']);
  const [u] = await pool.execute('SELECT id, email FROM users WHERE email = ?', ['curve@test.io']);
  const token = jwt.sign({ user_id: u[0].id, email: u[0].email }, process.env.JWT_SECRET);
  for (let i = 0; i < 400; i += 1) await plant(1000 + i, Date.now() - (400 - i) * MIN, u[0].id);
  const body = await new Promise((resolve, reject) => {
    http.get(`http://127.0.0.1:${s.address().port}/api/trades/equity-curve`,
      { headers: { Authorization: `Bearer ${token}` } }, (res) => {
        let d = ''; res.on('data', (c) => { d += c; });
        res.on('end', () => resolve(JSON.parse(d)));
      }).on('error', reject);
  });
  s.close();
  const eq = body.snapshots.map((p) => p.equity);
  assert.equal(eq.length, 400);
  assert.equal(eq[eq.length - 1], 1399, 'the newest reading is not on the curve');
  assert.equal(eq[0], 1000, 'the readings are not oldest first');
});

test('the record no longer says a sync replaces the curve', async () => {
  await plant(600, Date.now() - 20 * DAY);
  await sync({ equity: 610 });
  const d = await record();
  assert.ok(Date.parse(d.coverage.equity_since) < Date.now() - 19 * DAY,
    'the curve starts at the latest sync again');
});

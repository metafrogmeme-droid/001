'use strict';
/**
 * The v2.1 block on the scan sync: how it arrives, what keeps it, and what it
 * must not disturb.
 *
 * The bot pushes the block two ways. Every 15m reading is posted on its own,
 * `{v21_only: true, v21: <snapshot>}`, and a full scan carries the reading
 * the feed held when the scan was built. Neither may cost the saved scan
 * anything, and nothing else may cost the block:
 *
 * - a reading posted on its own is laid beside the saved scan, cards and all,
 *   and does not move the clock the status line reads for the engine's scan;
 * - a scan, a cycle summary or a heartbeat that carries no block keeps the
 *   one that is held;
 * - a push that lands late (a retry of an older reading) does not put the
 *   older board back;
 * - while the saved row cannot be read, a reading is kept in memory and
 *   written over nothing.
 *
 * And the block never leaves as it arrived: GET /api/bot/sync/scan answers
 * with the board made from it, shaped for the viewer.
 */
process.env.JWT_SECRET = process.env.JWT_SECRET || 'j'.repeat(64);
process.env.BOT_SYNC_SECRET = process.env.BOT_SYNC_SECRET || 's'.repeat(48);

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const express = require('express');
const jwt = require('jsonwebtoken');

const APP = path.join(__dirname, '..');
const TOKEN = jwt.sign({ user_id: 1, email: 'op@test.dev' }, process.env.JWT_SECRET);
const SECRET = process.env.BOT_SYNC_SECRET;

const FIXTURE = JSON.parse(
  fs.readFileSync(path.join(__dirname, 'fixtures', 'v21_snapshot.json'), 'utf8'));
// The reading as the bot would make it now: the fixture's rows, stamped with
// the present so the website's own clock finds it current.
function reading(agoMs = 0) {
  const block = structuredClone(FIXTURE.snapshot);
  const shift = Date.now() - agoMs - block.now_ms;
  for (const k of ['now_ms', 'as_of_ms', 'fresh_until_ms']) block[k] += shift;
  for (const row of block.rows) {
    for (const k of ['entry_open_until_ms', 'flip_first_close_ms']) {
      if (Number.isSafeInteger(row[k])) row[k] += shift;
    }
  }
  return block;
}

// A pool that keeps scan_cache row 1 across fresh requires of sync.js, the
// way the database outlives a website restart. `readFails` makes the load
// raise: the restart whose saved copy this process cannot read.
function makeDb() {
  const db = { scan_json: null, readFails: false, writes: 0 };
  db.pool = {
    execute: async (sql, params) => {
      if (/FROM users WHERE id/.test(sql)) return [[{ plan: 'admin' }]];
      if (/REPLACE INTO scan_cache/.test(sql)) { db.scan_json = params[0]; db.writes += 1; return [{}]; }
      if (/SELECT scan_json(, updated_at)? FROM scan_cache/.test(sql)) {
        if (db.readFails) throw new Error('scan_cache unreadable');
        return [db.scan_json ? [{ scan_json: db.scan_json, updated_at: new Date() }] : []];
      }
      return [[]];
    },
  };
  return db;
}

function freshServer(db) {
  const dbPath = require.resolve(path.join(APP, 'db.js'));
  require.cache[dbPath] = { id: dbPath, filename: dbPath, loaded: true, exports: { pool: db.pool } };
  delete require.cache[require.resolve(path.join(APP, 'routes', 'sync.js'))];
  const router = require(path.join(APP, 'routes', 'sync.js'));
  const app = express();
  app.use(express.json({ limit: '2mb' }));
  app.use('/api/bot/sync', router);
  // The event stream open dashboards listen on, as server.js mounts it.
  app.use('/api/stream', require(path.join(APP, 'routes', 'stream.js')).router);
  return http.createServer(app);
}

function request(port, method, p, { body, token, secret } = {}) {
  return new Promise((resolve, reject) => {
    const data = body ? JSON.stringify(body) : '';
    const r = http.request({
      port, method, path: p,
      headers: {
        ...(body ? { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(data) } : {}),
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        ...(secret ? { 'X-Bot-Secret': secret } : {}),
      },
    }, (res) => {
      let b = '';
      res.on('data', (c) => { b += c; });
      res.on('end', () => resolve({ status: res.statusCode, data: b ? JSON.parse(b) : {} }));
    });
    r.on('error', reject);
    r.end(data);
  });
}

async function withServer(db, fn) {
  const server = freshServer(db);
  await new Promise((res) => server.listen(0, '127.0.0.1', res));
  try { return await fn(server.address().port); } finally { server.close(); }
}

/** An open dashboard's connection to the event stream: what it has been sent. */
function openStream(port) {
  return new Promise((resolve, reject) => {
    const req = http.get({ port, path: '/api/stream' }, (res) => {
      const stream = { text: '', close: () => req.destroy() };
      res.setEncoding('utf8');
      res.on('data', (chunk) => { stream.text += chunk; });
      // The server greets a connection in the same step that registers it.
      const greeted = () => (stream.text.includes(': connected') ? resolve(stream) : setTimeout(greeted, 5));
      greeted();
    });
    req.on('error', (err) => { if (err.code !== 'ECONNRESET') reject(err); });
  });
}
const eventsOn = (stream) => [...stream.text.matchAll(/^event: (\w+)$/gm)].map((m) => m[1]);
async function until(seen, ms = 2000) {
  const end = Date.now() + ms;
  while (!seen() && Date.now() < end) await new Promise((r) => setTimeout(r, 5));
  return seen();
}

const post = (port, body, secret = SECRET) =>
  request(port, 'POST', '/api/bot/sync/scan', { body, secret });
const asMember = (port) => request(port, 'GET', '/api/bot/sync/scan', { token: TOKEN });
const asVisitor = (port) => request(port, 'GET', '/api/bot/sync/scan');
const stored = (db) => JSON.parse(db.scan_json);
const rowOf = (board, symbol) => board.rows.find((r) => r.symbol === symbol);

const A_REAL_SCAN = {
  circuit_breaker: { equity: 141.22, total_trades: 2, live_mode: true },
  regime: { label: 'NEUTRAL', gate: 63000 },
  symbols: { BTCUSDT: { score: 0.7, status: 'setup' } },
  entry_cards: [{ symbol: 'BTC', direction: 'LONG', entry: '62970', stop_loss: '62750',
                  tp1: '63300', rr: '1.5', trigger: 'RSI 55' }],
};
const A_SUMMARY = { circuit_breaker: { equity: 140.5, total_trades: 3, live_mode: true },
                    regime: { label: 'RISK_ON', gate: 64000 } };

// ── a reading posted on its own ─────────────────────────────────────────────

test('a reading posted on its own is laid beside the saved scan and costs it nothing', async () => {
  const db = makeDb();
  await withServer(db, async (port) => {
    await post(port, A_REAL_SCAN);
    const before = stored(db);
    const block = reading();
    const r = await post(port, { v21_only: true, v21: block });
    assert.equal(r.status, 200);
    assert.deepEqual(r.data, { ok: true, v21: true });

    const row = stored(db);
    assert.deepEqual(row.v21, block, 'the block is stored as it was pushed');
    assert.equal(row.entry_cards.length, 1, 'the saved cards are still there');
    assert.deepEqual(row.symbols, A_REAL_SCAN.symbols);
    assert.deepEqual(row.circuit_breaker, A_REAL_SCAN.circuit_breaker);
    // The engine-scan clocks are the scan's own. A signal reading every 15
    // minutes must not make a scan from this morning look fresh.
    assert.equal(row.received_at, before.received_at);
    assert.equal(row.scan_at, before.scan_at);
    assert.equal('heartbeat_at' in row, false);
    assert.equal('v21_only' in row, false, 'the marker is not stored');
  });
});

test('GET /scan answers with the board, shaped for the viewer, never the block as pushed', async () => {
  const db = makeDb();
  await withServer(db, async (port) => {
    await post(port, A_REAL_SCAN);
    const block = reading();
    block.rows[0].size_usd = '250';
    block.account = { equity: 141.22 };
    await post(port, { v21_only: true, v21: block });

    const member = (await asMember(port)).data.scan;
    assert.equal(member.v21_state, 'read');
    assert.equal(member.v21.state, 'read');
    assert.equal(member.v21.rows.length, 26);
    assert.equal(rowOf(member.v21, 'ARBUSDT').side, 'long');
    assert.equal(rowOf(member.v21, 'ARBUSDT').entry_state, 'entry_open');
    assert.equal('size_usd' in member.v21.rows[0], false);
    assert.equal('account' in member.v21, false);
    assert.equal(member.entry_cards.length, 1, 'the rest of the scan is as it was');

    const visitor = (await asVisitor(port)).data.scan;
    assert.equal(visitor.v21_state, 'read');
    assert.equal(visitor.v21.calls_locked, true);
    assert.equal(rowOf(visitor.v21, 'BTCUSDT').teaser, true);
    assert.deepEqual(rowOf(visitor.v21, 'ARBUSDT'),
      { symbol: 'ARBUSDT', base: 'ARB', tier: 'crypto', state: 'read', locked: true });
    assert.equal(visitor.v21.teaser.locked, 22);
  });
});

test('a scan with no block says so; it is not an unreadable one', async () => {
  const db = makeDb();
  await withServer(db, async (port) => {
    await post(port, A_REAL_SCAN);
    const scan = (await asMember(port)).data.scan;
    assert.equal(scan.v21_state, 'absent');
    assert.equal('v21' in scan, false);
  });
});

test('a reading posted on its own needs the bot secret and a block', async () => {
  const db = makeDb();
  await withServer(db, async (port) => {
    await post(port, A_REAL_SCAN);
    const writes = db.writes;
    const noSecret = await post(port, { v21_only: true, v21: reading() }, null);
    assert.ok(noSecret.status === 401 || noSecret.status === 403, `got ${noSecret.status}`);
    for (const nothing of [undefined, null, 'v2.1', 7, [reading()]]) {
      const r = await post(port, { v21_only: true, v21: nothing });
      assert.equal(r.status, 400);
      assert.deepEqual(r.data, { error: 'v21_block_required' });
    }
    assert.equal(db.writes, writes, 'nothing was written');
    assert.equal('v21' in stored(db), false);
    assert.equal((await asMember(port)).data.scan.v21_state, 'absent');
  });
});

// ── what keeps the block ────────────────────────────────────────────────────

test('a scan, a cycle summary and a heartbeat that carry no block keep the one that is held', async () => {
  const db = makeDb();
  await withServer(db, async (port) => {
    const block = reading();
    await post(port, { v21_only: true, v21: block });
    await post(port, A_REAL_SCAN);
    assert.deepEqual(stored(db).v21, block, 'a full scan without a block');
    await post(port, A_SUMMARY);
    assert.deepEqual(stored(db).v21, block, 'a cycle summary');
    await post(port, { heartbeat: true });
    assert.deepEqual(stored(db).v21, block, 'a heartbeat');
    assert.equal(stored(db).entry_cards.length, 1);
    assert.equal((await asMember(port)).data.scan.v21_state, 'read');
  });
});

test('a full scan that carries a newer block replaces the held one', async () => {
  const db = makeDb();
  await withServer(db, async (port) => {
    await post(port, { v21_only: true, v21: reading(120_000) });
    const newer = reading();
    await post(port, { ...A_REAL_SCAN, v21: newer });
    assert.deepEqual(stored(db).v21, newer);
    assert.equal(stored(db).entry_cards.length, 1);
  });
});

test('a push that lands late does not put the older reading back', async () => {
  const db = makeDb();
  await withServer(db, async (port) => {
    const older = reading(120_000);
    const newer = reading();
    await post(port, { v21_only: true, v21: newer });
    // The retry of the earlier reading arrives after the next one.
    const late = await post(port, { v21_only: true, v21: older });
    assert.equal(late.status, 200, 'the bot is not told to retry it again');
    assert.deepEqual(stored(db).v21, newer);
    // And a full scan built before the newer reading, arriving after it.
    await post(port, { ...A_REAL_SCAN, v21: older });
    assert.deepEqual(stored(db).v21, newer);
    assert.equal(stored(db).entry_cards.length, 1, 'the scan itself is still taken');
  });
});

test('a reading that is kept tells open dashboards to look again, and one that is not tells them nothing', async () => {
  const db = makeDb();
  await withServer(db, async (port) => {
    const stream = await openStream(port);
    try {
      await post(port, { v21_only: true, v21: reading(60_000) });
      assert.ok(await until(() => eventsOn(stream).length >= 1), 'a kept reading is announced');
      assert.deepEqual(eventsOn(stream), ['scan']);
      // A retry of an older reading is answered ok and changes nothing, so
      // there is nothing new to look at. The reading after it is announced.
      const late = await post(port, { v21_only: true, v21: reading(180_000) });
      assert.equal(late.status, 200);
      await post(port, { v21_only: true, v21: reading() });
      // A push writes its event before it answers, so everything the three
      // pushes sent is ahead of this marker on the connection.
      require(path.join(APP, 'routes', 'stream.js')).broadcast('checked');
      assert.ok(await until(() => eventsOn(stream).includes('checked')), 'the marker arrived');
      assert.deepEqual(eventsOn(stream), ['scan', 'scan', 'checked'],
        'two readings were kept and two were announced');
      // The event is a bare "look again": it carries no row and no side.
      assert.equal(/long|short|USDT/i.test(stream.text), false);
    } finally {
      stream.close();
    }
  });
});

// ── restarts and a saved row that cannot be read ────────────────────────────

test('a reading that is the first push after a restart keeps the saved scan and is stored with it', async () => {
  const db = makeDb();
  await withServer(db, async (port) => { await post(port, A_REAL_SCAN); });
  await withServer(db, async (port) => {
    const block = reading();
    assert.equal((await post(port, { v21_only: true, v21: block })).status, 200);
    const row = stored(db);
    assert.equal(row.entry_cards.length, 1, 'the saved cards survived');
    assert.deepEqual(row.v21, block);
  });
  // And the block itself survives the next restart.
  await withServer(db, async (port) => {
    const scan = (await asMember(port)).data.scan;
    assert.equal(scan.v21.rows.length, 26);
    assert.equal(scan.entry_cards.length, 1);
  });
});

test('with nothing saved yet, a reading is stored and shown on its own', async () => {
  const db = makeDb();
  await withServer(db, async (port) => {
    const block = reading();
    assert.equal((await post(port, { v21_only: true, v21: block })).status, 200);
    assert.deepEqual(stored(db), { v21: block });
    const g = await asMember(port);
    assert.equal(g.status, 200);
    assert.equal(g.data.scan.v21_state, 'read');
    assert.equal(g.data.scan.v21.rows.length, 26);
    assert.equal('received_at' in g.data.scan, false, 'no scan time is invented for it');
  });
});

test('a reading that arrives while the saved row is unread is kept in memory and written over nothing', async () => {
  const db = makeDb();
  await withServer(db, async (port) => { await post(port, A_REAL_SCAN); });
  const saved = db.scan_json;
  db.readFails = true;
  await withServer(db, async (port) => {
    const block = reading();
    assert.equal((await post(port, { v21_only: true, v21: block })).status, 200);
    assert.equal(db.scan_json, saved, 'no REPLACE of a row this process could not read');
    // The reading is shown from memory meanwhile.
    const during = (await asMember(port)).data.scan;
    assert.equal(during.v21_state, 'read');
    assert.equal(during.v21.rows.length, 26);
    assert.equal('entry_cards' in during, false);
    // The read recovers: the saved cards, and the reading laid over them.
    db.readFails = false;
    const after = (await asMember(port)).data.scan;
    assert.equal(after.entry_cards.length, 1);
    assert.equal(after.v21.rows.length, 26);
    // The next reading is written, with the cards.
    const next = reading();
    next.now_ms += 1;
    await post(port, { v21_only: true, v21: next });
    assert.equal(stored(db).entry_cards.length, 1);
    assert.deepEqual(stored(db).v21, next);
  });
});

test('when the saved row reads again, the newer of its reading and the one in memory is kept', async () => {
  // Memory is not always the newer one: a late retry of an older reading can
  // be all that reached a process whose saved row would not read.
  const older = reading(120_000);
  const newer = reading();
  const savedNewer = makeDb();
  await withServer(savedNewer, async (port) => {
    await post(port, A_REAL_SCAN);
    await post(port, { v21_only: true, v21: newer });
  });
  savedNewer.readFails = true;
  await withServer(savedNewer, async (port) => {
    await post(port, { v21_only: true, v21: older });
    assert.equal((await asMember(port)).data.scan.v21.now_ms, older.now_ms, 'all it has, meanwhile');
    savedNewer.readFails = false;
    const scan = (await asMember(port)).data.scan;
    assert.equal(scan.v21.now_ms, newer.now_ms, 'the saved reading is the newer one');
    assert.equal(scan.entry_cards.length, 1);
  });
  // The other arm: the reading in memory is the newer one, and is kept.
  const savedOlder = makeDb();
  await withServer(savedOlder, async (port) => {
    await post(port, A_REAL_SCAN);
    await post(port, { v21_only: true, v21: older });
  });
  savedOlder.readFails = true;
  await withServer(savedOlder, async (port) => {
    await post(port, { v21_only: true, v21: newer });
    savedOlder.readFails = false;
    const scan = (await asMember(port)).data.scan;
    assert.equal(scan.v21.now_ms, newer.now_ms);
    assert.equal(scan.entry_cards.length, 1);
  });
});

test('a saved scan that cannot be read and holds no reading in memory is unreadable, not absent', async () => {
  const db = makeDb();
  await withServer(db, async (port) => {
    await post(port, A_REAL_SCAN);
    await post(port, { v21_only: true, v21: reading() });
  });
  db.readFails = true;
  await withServer(db, async (port) => {
    // A heartbeat puts something in memory, so GET /scan answers 200.
    await post(port, { heartbeat: true });
    const g = await asMember(port);
    assert.equal(g.status, 200);
    assert.equal(g.data.scan.v21_state, 'unreadable');
    assert.equal('v21' in g.data.scan, false);
  });
});

test('a block this build cannot read is stored and said to be unreadable; the next good one replaces it', async () => {
  const db = makeDb();
  await withServer(db, async (port) => {
    await post(port, A_REAL_SCAN);
    const future = { ...reading(), v: 2 };
    assert.equal((await post(port, { v21_only: true, v21: future })).status, 200);
    const scan = (await asMember(port)).data.scan;
    assert.equal(scan.v21_state, 'unreadable');
    assert.equal('v21' in scan, false, 'it is not passed on raw');
    const good = reading();
    good.now_ms = future.now_ms + 1;
    await post(port, { v21_only: true, v21: good });
    assert.equal((await asMember(port)).data.scan.v21_state, 'read');
  });
});

test('the reading goes stale by this server\'s clock when no newer one arrives', async () => {
  const db = makeDb();
  await withServer(db, async (port) => {
    await post(port, A_REAL_SCAN);
    const old = reading(21 * 60_000);     // made 21 minutes ago: past its deadline
    await post(port, { v21_only: true, v21: old });
    const scan = (await asMember(port)).data.scan;
    assert.equal(scan.v21_state, 'stale');
    assert.equal(scan.v21.state, 'stale');
    assert.equal(scan.v21.rows.length, 26, 'the reading is still shown as the one it is');
  });
});

// ── the accessor the signal routes read through ─────────────────────────────

test('scanReading hands back the held scan and whether the saved row was read', async () => {
  const db = makeDb();
  await withServer(db, async (port) => {
    const sync = require(path.join(APP, 'routes', 'sync.js'));
    assert.deepEqual(await sync.scanReading(), { scan: null, saved_read: true });
    const block = reading();
    await post(port, { v21_only: true, v21: block });
    const held = await sync.scanReading();
    assert.equal(held.saved_read, true);
    assert.deepEqual(held.scan.v21, block);
  });
  db.readFails = true;
  await withServer(db, async () => {
    const sync = require(path.join(APP, 'routes', 'sync.js'));
    assert.deepEqual(await sync.scanReading(), { scan: null, saved_read: false });
  });
});

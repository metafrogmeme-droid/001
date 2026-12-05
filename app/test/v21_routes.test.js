'use strict';
/**
 * The three doors to the v2.1 signals:
 *
 *   GET /api/signals/v21            the board           (anyone; a visitor gets the sample)
 *   GET /api/signal/v21?symbol=BTC  one market          (anyone asks; only a member is shown it)
 *   GET /api/bot-strategy/v21       the recipe that runs (signed in)
 *
 * Driven over HTTP against the real routers, with the block pushed through
 * the real ingest (POST /api/bot/sync/scan), so what is asserted is what a
 * browser gets. Every door reads the same reading (lib/v21_signals.js), and
 * every door tells "no reading yet" (200, absent) from "could not look" (503).
 *
 * Signals only: no door takes a size or a side from the caller, and none
 * answers with an order.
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
const TOKEN = jwt.sign({ user_id: 7, email: 'member@test.dev' }, process.env.JWT_SECRET);
const SECRET = process.env.BOT_SYNC_SECRET;
const Access = require('../lib/signal_access');

const FIXTURE = JSON.parse(
  fs.readFileSync(path.join(__dirname, 'fixtures', 'v21_snapshot.json'), 'utf8'));
// The fixture's reading, stamped with the present so this server's clock
// finds it current (or, `agoMs` back, past its deadline).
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

function makeDb() {
  const db = { scan_json: null, readFails: false };
  db.pool = {
    execute: async (sql, params) => {
      if (/FROM users WHERE id/.test(sql)) return [[{ plan: 'free' }]];
      if (/REPLACE INTO scan_cache/.test(sql)) { db.scan_json = params[0]; return [{}]; }
      if (/SELECT scan_json(, updated_at)? FROM scan_cache/.test(sql)) {
        if (db.readFails) throw new Error('scan_cache unreadable');
        return [db.scan_json ? [{ scan_json: db.scan_json, updated_at: new Date() }] : []];
      }
      // The bot-strategy router's limiter counts a write in the database. A
      // count that lands is the answer it expects; without it the second
      // write of a minute is refused by the stand-in, not by the route.
      if (/UPDATE rate_hits/.test(sql)) return [{ affectedRows: 1 }];
      return [[]];
    },
  };
  return db;
}

const ROUTES = ['sync', 'signals', 'signal_page', 'botstrategy'];

// A fresh website process over the same database.
function freshServer(db) {
  const dbPath = require.resolve(path.join(APP, 'db.js'));
  require.cache[dbPath] = { id: dbPath, filename: dbPath, loaded: true, exports: { pool: db.pool } };
  for (const name of ROUTES) delete require.cache[require.resolve(path.join(APP, 'routes', `${name}.js`))];
  const app = express();
  app.use(express.json({ limit: '2mb' }));
  app.use('/api/bot/sync', require(path.join(APP, 'routes', 'sync.js')));
  app.use('/api/signals', require(path.join(APP, 'routes', 'signals.js')));
  app.use('/api/signal', require(path.join(APP, 'routes', 'signal_page.js')));
  app.use('/api/bot-strategy', require(path.join(APP, 'routes', 'botstrategy.js')));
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
      res.on('end', () => {
        let parsed = {};
        try { parsed = b ? JSON.parse(b) : {}; } catch { parsed = { unparsed: b }; }
        resolve({ status: res.statusCode, data: parsed, headers: res.headers });
      });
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

const push = (port, block) =>
  request(port, 'POST', '/api/bot/sync/scan', { body: { v21_only: true, v21: block }, secret: SECRET });
const get = (port, p, who) => request(port, 'GET', p, who === 'member' ? { token: TOKEN } : {});
const rowOf = (board, symbol) => board.rows.find((r) => r.symbol === symbol);

/** A website holding the pushed reading; `fn(port)` asks it. */
async function withReading(block, fn) {
  const db = makeDb();
  return withServer(db, async (port) => {
    assert.equal((await push(port, block)).status, 200);
    return fn(port, db);
  });
}

/** A website whose saved scan cannot be read. */
async function withUnreadScan(fn) {
  const db = makeDb();
  await withServer(db, async (port) => { await push(port, reading()); });
  db.readFails = true;
  return withServer(db, fn);
}

const DOORS = ['/api/signals/v21', '/api/signal/v21?symbol=BTC', '/api/bot-strategy/v21'];

// ── the board ───────────────────────────────────────────────────────────────

test('the board: a member is shown every row', async () => {
  await withReading(reading(), async (port) => {
    const r = await get(port, '/api/signals/v21', 'member');
    assert.equal(r.status, 200);
    assert.equal(r.data.state, 'read');
    const board = r.data.v21;
    assert.equal(board.state, 'read');
    assert.equal(board.rows.length, 26);
    assert.deepEqual(board.counts, { symbols: 26, read: 24, unread: 2 });
    const arb = rowOf(board, 'ARBUSDT');
    assert.equal(arb.side, 'long');
    assert.equal(arb.entry_state, 'entry_open');
    assert.equal(arb.stop_ref, FIXTURE.snapshot.rows.find((x) => x.symbol === 'ARBUSDT').stop_ref);
    assert.equal(rowOf(board, 'SOLUSDT').reason, 'read_failed');
    assert.equal('calls_locked' in board, false);
    assert.equal(board.recipe.labels.tp_atr, '5');
  });
});

test('the board: a visitor is shown the sample, and every other read row as a market', async () => {
  await withReading(reading(), async (port) => {
    const r = await get(port, '/api/signals/v21', 'visitor');
    assert.equal(r.status, 200);
    assert.equal(r.data.state, 'read');
    const board = r.data.v21;
    assert.equal(rowOf(board, 'BTCUSDT').teaser, true);
    assert.equal(rowOf(board, 'BTCUSDT').side, 'long');
    assert.deepEqual(rowOf(board, 'ARBUSDT'),
      { symbol: 'ARBUSDT', base: 'ARB', tier: 'crypto', state: 'read', locked: true });
    assert.deepEqual(board.teaser,
      { shown: 2, locked: 22, of: Access.TEASER_COUNT, join: Access.JOIN_HREF });
    assert.equal(board.calls_locked, true);
    assert.equal(board.calls_note, Access.V21_LOCK_NOTE);
    // The whole answer names the side of no market outside the sample.
    const sides = board.rows.filter((x) => 'side' in x).map((x) => x.symbol);
    assert.deepEqual(sides, ['BTCUSDT', 'ETHUSDT']);
  });
});

test('the board: a token that does not verify is a visitor, not an error', async () => {
  await withReading(reading(), async (port) => {
    const r = await request(port, 'GET', '/api/signals/v21', { token: 'not-a-token' });
    assert.equal(r.status, 200);
    assert.equal(r.data.v21.calls_locked, true);
  });
});

test('the board depends on the viewer, so no shared cache may keep it', async () => {
  await withReading(reading(), async (port) => {
    for (const who of ['member', 'visitor']) {
      const r = await get(port, '/api/signals/v21', who);
      assert.equal(r.headers['cache-control'], 'private, max-age=0', who);
      assert.match(r.headers.vary, /Cookie/, who);
      assert.match(r.headers.vary, /Authorization/, who);
    }
  });
});

test('the board: a reading past its deadline is served as stale, with its rows', async () => {
  await withReading(reading(21 * 60_000), async (port) => {
    const r = await get(port, '/api/signals/v21', 'member');
    assert.equal(r.status, 200);
    assert.equal(r.data.state, 'stale');
    assert.equal(r.data.v21.state, 'stale');
    assert.equal(r.data.v21.rows.length, 26);
  });
});

// ── absent is not unreadable, at every door ─────────────────────────────────

test('with no reading yet every door says so, and says it with a 200', async () => {
  const db = makeDb();
  await withServer(db, async (port) => {
    const board = await get(port, '/api/signals/v21', 'member');
    assert.equal(board.status, 200);
    assert.deepEqual(board.data, { state: 'absent', v21: null });
    const visitor = await get(port, '/api/signals/v21', 'visitor');
    assert.deepEqual(visitor.data, { state: 'absent', v21: null });

    const one = await get(port, '/api/signal/v21?symbol=BTC', 'member');
    assert.equal(one.status, 200);
    assert.deepEqual(one.data, { state: 'absent', row: null });

    const recipe = await get(port, '/api/bot-strategy/v21', 'member');
    assert.equal(recipe.status, 200);
    assert.deepEqual(recipe.data, { strategy: 'v2.1', state: 'absent', recipe: null });
  });
});

test('a saved scan that cannot be read is a 503 at every door, never an empty board', async () => {
  await withUnreadScan(async (port) => {
    for (const door of DOORS) {
      for (const who of ['member', 'visitor']) {
        const r = await get(port, door, who);
        if (door.startsWith('/api/bot-strategy') && who === 'visitor') {
          assert.equal(r.status, 401);
          continue;
        }
        assert.equal(r.status, 503, `${door} as ${who}`);
        assert.deepEqual(r.data, { error: 'v21_unavailable' }, `${door} as ${who}`);
      }
    }
  });
});

test('a block this build cannot read is a 503 at every door', async () => {
  await withReading({ ...reading(), v: 2 }, async (port) => {
    for (const door of DOORS) {
      const r = await get(port, door, 'member');
      assert.equal(r.status, 503, door);
      assert.deepEqual(r.data, { error: 'v21_unavailable' }, door);
    }
  });
});

// ── one market ──────────────────────────────────────────────────────────────

test('one market: a member is shown its row, however the market is typed', async () => {
  await withReading(reading(), async (port) => {
    for (const typed of ['BTC', 'btc', 'BTCUSDT', 'BTC%2FUSDT', '%24btc']) {
      const r = await get(port, `/api/signal/v21?symbol=${typed}`, 'member');
      assert.equal(r.status, 200, typed);
      assert.equal(r.data.symbol, 'BTCUSDT', typed);
      assert.equal(r.data.state, 'read');
      assert.equal(r.data.row.symbol, 'BTCUSDT');
      assert.equal(r.data.row.side, 'long');
      assert.equal(r.data.row.entry_state, 'close_only_stale_flip');
      assert.equal(typeof r.data.as_of_ms, 'number');
      assert.equal(typeof r.data.fresh_until_ms, 'number');
      assert.equal(r.data.recipe.labels.stop_atr, '3');
      assert.equal('rows' in r.data, false, 'one market, not the board');
    }
    assert.equal((await get(port, '/api/signal/v21?symbol=arb', 'member')).data.row.entry_state,
      'entry_open');
  });
});

test('one market: a row that was not read says why and shows no side', async () => {
  await withReading(reading(), async (port) => {
    const r = await get(port, '/api/signal/v21?symbol=SOL', 'member');
    assert.equal(r.status, 200);
    assert.deepEqual(r.data.row, { symbol: 'SOLUSDT', base: 'SOL', tier: 'crypto',
      state: 'unread', reason: 'read_failed', detail: 'ConnectionError' });
  });
});

test('one market: a visitor is told it is a member\'s, even for a market in the sample', async () => {
  await withReading(reading(), async (port) => {
    for (const typed of ['BTC', 'ARB', 'XAU']) {
      const r = await get(port, `/api/signal/v21?symbol=${typed}`, 'visitor');
      assert.equal(r.status, 200, typed);
      assert.deepEqual(Object.keys(r.data), ['symbol', 'base', 'locked', 'note', 'join'], typed);
      assert.equal(r.data.symbol, `${typed}USDT`);
      assert.equal(r.data.base, typed);
      assert.equal(r.data.locked, true);
      assert.equal(r.data.note, Access.V21_LOCK_NOTE);
      assert.equal(r.data.join, Access.JOIN_HREF);
    }
  });
});

test('one market: a market the recipe does not read is a 404 that lists the ones it does', async () => {
  await withReading(reading(), async (port) => {
    for (const who of ['member', 'visitor']) {
      const r = await get(port, '/api/signal/v21?symbol=dogecoin%3Cscript%3E', who);
      assert.equal(r.status, 404, who);
      assert.equal(r.data.error, 'v21_symbol_unknown');
      assert.equal(r.data.reads.length, 26);
      assert.deepEqual(r.data.reads.slice(0, 3), ['BTC', 'ETH', 'SOL']);
      // What was typed is not sent back.
      assert.equal(JSON.stringify(r.data).toLowerCase().includes('doge'), false);
    }
  });
});

test('one market: the market is a query parameter, and it is required', async () => {
  await withReading(reading(), async (port) => {
    for (const q of ['', '?symbol=', '?symbol=%20', '?symbol=BTC&symbol=ETH', '?market=BTC']) {
      const r = await get(port, `/api/signal/v21${q}`, 'member');
      assert.equal(r.status, 400, q);
      assert.deepEqual(r.data, { error: 'symbol_required' }, q);
    }
    // A symbol in the path is not this door: a slash in a segment does not
    // survive a hop, so the path form is never offered.
    const inPath = await get(port, '/api/signal/v21/BTC', 'member');
    assert.equal(inPath.status, 404);
  });
});

test('one market: the existing thesis door is still the one at /api/signal', async () => {
  await withReading(reading(), async (port) => {
    const r = await get(port, '/api/signal', 'member');
    assert.equal(r.status, 400);
    assert.deepEqual(r.data, { error: 'signal_key_required' });
  });
});

// ── the recipe ──────────────────────────────────────────────────────────────

test('the recipe is for signed-in members and is the one the bot pushed', async () => {
  const block = reading();
  await withReading(block, async (port) => {
    const anonymous = await get(port, '/api/bot-strategy/v21', 'visitor');
    assert.equal(anonymous.status, 401);

    const r = await get(port, '/api/bot-strategy/v21', 'member');
    assert.equal(r.status, 200);
    assert.deepEqual(Object.keys(r.data), ['strategy', 'state', 'as_of_ms', 'recipe']);
    assert.equal(r.data.strategy, 'v2.1');
    assert.equal(r.data.state, 'read');
    assert.equal(r.data.as_of_ms, block.as_of_ms);
    // Every number on it is the bot's: nothing is restated here.
    assert.deepEqual(r.data.recipe, block.recipe);
    assert.equal(r.data.recipe.tp_atr_mult, '5.0');
    assert.equal(r.data.recipe.stop_atr_mult, '3.0');
    assert.equal(r.data.recipe.stale_flip_max_age_minutes, 30);
  });
});

test('the recipe is still the recipe when the reading is stale', async () => {
  await withReading(reading(21 * 60_000), async (port) => {
    const r = await get(port, '/api/bot-strategy/v21', 'member');
    assert.equal(r.status, 200);
    assert.equal(r.data.state, 'stale');
    assert.equal(r.data.recipe.labels.crypto_bar, '4h');
  });
});

test('the recipe door needs no bot gateway: it reads what the bot pushed', async () => {
  const before = { url: process.env.BOT_GATEWAY_URL, secret: process.env.WEB_GATEWAY_SECRET };
  delete process.env.BOT_GATEWAY_URL;
  delete process.env.WEB_GATEWAY_SECRET;
  try {
    await withReading(reading(), async (port) => {
      const r = await get(port, '/api/bot-strategy/v21', 'member');
      assert.equal(r.status, 200);
      assert.equal(r.data.recipe.name, 'v2.1');
    });
  } finally {
    if (before.url !== undefined) process.env.BOT_GATEWAY_URL = before.url;
    if (before.secret !== undefined) process.env.WEB_GATEWAY_SECRET = before.secret;
  }
});

// ── signals only ────────────────────────────────────────────────────────────

test('no door answers with a size, an order or an account figure', async () => {
  const WORDS = ['size', 'qty', 'quantity', 'margin', 'notional', 'leverage', 'order', 'client',
    'oid', 'reduce', 'post_only', 'balance', 'equity', 'pnl', 'usd', 'amount', 'trigger',
    'contracts', 'fee'];
  const keysOf = (value, found = new Set()) => {
    if (Array.isArray(value)) { for (const v of value) keysOf(v, found); return found; }
    if (value && typeof value === 'object') {
      for (const k of Object.keys(value)) { found.add(k); keysOf(value[k], found); }
    }
    return found;
  };
  await withReading(reading(), async (port) => {
    for (const door of DOORS) {
      for (const who of ['member', 'visitor']) {
        const r = await get(port, door, who);
        if (r.status === 401) continue;
        assert.equal(r.status, 200, `${door} as ${who}`);
        const hits = [...keysOf(r.data)].filter((k) => WORDS.some((w) => k.toLowerCase().includes(w)));
        assert.deepEqual(hits, [], `${door} as ${who}`);
      }
    }
  });
});

test('the doors only read: a write to any of them is not a route', async () => {
  await withReading(reading(), async (port) => {
    for (const door of DOORS) {
      for (const method of ['POST', 'PUT', 'DELETE']) {
        const r = await request(port, method, door, { token: TOKEN, body: { side: 'long', size: 1 } });
        assert.equal(r.status, 404, `${method} ${door}`);
      }
    }
  });
});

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
const test = require('node:test');
const assert = require('node:assert/strict');

const Access = require('../lib/signal_access');
const {
  FIXTURE, TOKEN, reading, makeDb, withServer, request, push, get, rowOf, withReading,
  withUnreadScan,
} = require('./helpers/v21_site');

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
    // The label is the bot's own multiple, written as a card writes it.
    const pushed = FIXTURE.snapshot.recipe;
    assert.equal(board.recipe.labels.tp_atr, pushed.labels.tp_atr);
    assert.equal(Number(board.recipe.labels.tp_atr), Number(pushed.tp_atr_mult));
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

test('one market depends on the viewer too, so no shared cache may keep it', async () => {
  const uncached = (r, what) => {
    assert.equal(r.headers['cache-control'], 'private, max-age=0', what);
    assert.match(r.headers.vary, /Cookie/, what);
    assert.match(r.headers.vary, /Authorization/, what);
  };
  await withReading(reading(), async (port) => {
    uncached(await get(port, '/api/signal/v21?symbol=ARB', 'member'), 'a member\'s row');
    uncached(await get(port, '/api/signal/v21?symbol=ARB', 'visitor'), 'a visitor\'s locked answer');
    uncached(await get(port, '/api/signal/v21?symbol=DOGE', 'member'), 'a market that is not read');
  });
  await withServer(makeDb(), async (port) => {
    uncached(await get(port, '/api/signal/v21?symbol=ARB', 'member'), 'no reading yet');
  });
});

test('one market: a reading past its deadline is served as stale, with the row as it was read', async () => {
  await withReading(reading(21 * 60_000), async (port) => {
    const r = await get(port, '/api/signal/v21?symbol=ARB', 'member');
    assert.equal(r.status, 200);
    assert.equal(r.data.state, 'stale');
    assert.ok(r.data.fresh_until_ms < r.data.served_at_ms, 'its deadline is behind this server\'s clock');
    assert.equal(r.data.row.symbol, 'ARBUSDT');
    assert.equal(r.data.row.side, 'long');
  });
});

test('a fault inside a door is a 503 with the door\'s own code, and never the fault\'s words', async () => {
  const V21 = require('../lib/v21_signals');
  const real = { currentBoard: V21.currentBoard, error: console.error };
  const logged = [];
  await withReading(reading(), async (port) => {
    V21.currentBoard = async () => {
      throw new TypeError('connect ECONNREFUSED db.internal:3306 password=hunter2');
    };
    console.error = (...args) => { logged.push(args); };
    try {
      for (const door of DOORS) {
        const r = await get(port, door, 'member');
        assert.equal(r.status, 503, door);
        assert.deepEqual(r.data, { error: 'v21_unavailable' }, door);
      }
    } finally {
      V21.currentBoard = real.currentBoard;
      console.error = real.error;
    }
    // The control: the same doors, with the reader back, answer.
    for (const door of DOORS) assert.equal((await get(port, door, 'member')).status, 200, door);
  });
  // The log names the door and the fault's class. Its message stays out.
  assert.equal(logged.length, DOORS.length);
  for (const args of logged) {
    assert.match(String(args[0]), /^v2\.1 /);
    assert.equal(args[args.length - 1], 'TypeError');
    assert.equal(JSON.stringify(args).includes('hunter2'), false);
  }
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

test('the board door\'s 503 is one the dashboard\'s panel can say, with a way to try again', async () => {
  // A 503 with no code the panels know is read as "this site is not connected
  // to the trading bot", with no Retry. That is another fault, and here it
  // would be said about a website that simply could not read its saved scan.
  const PanelErrors = require('../public/js/panel-error-model.js');
  await withUnreadScan(async (port) => {
    const r = await get(port, '/api/signals/v21', 'member');
    assert.equal(r.status, 503);
    const said = PanelErrors.panelFailure({ status: r.status, code: PanelErrors.codeOf(r.data) });
    assert.equal(said.action, 'retry');
    assert.notEqual(said.key, PanelErrors.BY_STATUS[503].key);
    // The control: the same status with no code is the other sentence.
    assert.equal(PanelErrors.panelFailure({ status: 503 }).action, 'none');
  });
});

test('the saved-scan door\'s 503 carries a code, so its panels say it with Retry', async () => {
  // GET /api/bot/sync/scan reads the same saved scan. It answered with a
  // sentence in `error` and no code, so every panel that reads it strictly
  // (the home view, the engine view) said "This site is not connected to the
  // trading bot" about a website that could not read its own saved scan.
  const PanelErrors = require('../public/js/panel-error-model.js');
  await withUnreadScan(async (port) => {
    for (const who of ['member', 'visitor']) {
      const r = await get(port, '/api/bot/sync/scan', who);
      assert.equal(r.status, 503, who);
      assert.deepEqual(r.data, { error: 'saved_scan_unreadable' }, who);
      const said = PanelErrors.panelFailure({ status: r.status, code: PanelErrors.codeOf(r.data) });
      assert.notEqual(said.key, 'dd.err_bot_unlinked', who);
      assert.equal(said.action, 'retry', who);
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
    assert.equal(Number(r.data.recipe.tp_atr_mult), Number(r.data.recipe.labels.tp_atr),
      'the multiple and the label a card prints are one number');
    assert.ok(Number(r.data.recipe.tp_atr_mult) > Number(r.data.recipe.stop_atr_mult));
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

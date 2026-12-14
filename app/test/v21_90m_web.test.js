'use strict';
/**
 * The v2.1 90m view on the website: a read-only door, behind its own flag.
 *
 *   POST /api/bot/sync/v21-90m          the bot's push (shared secret)
 *   GET  /api/v21-90m/board             the board   (a visitor gets the sample)
 *   GET  /api/v21-90m/symbol?symbol=    one market  (a member's)
 *   GET  /api/v21-90m/stats             the shadow record
 *   GET  /api/v21-90m/recipe            the recipe that runs
 *
 * V21_90M_VIEW_ENABLED is off unless it is "1" or "true". Off, every door
 * answers 404 "The 90m view is not on yet." to everyone but the operator,
 * who gets the view with the banner "Admin preview. Not public."
 *
 * Driven over HTTP against the real routers, with the block the bot's own
 * feed made (tests/fixtures/v21_90m/web_snapshot.json) pushed through the
 * real ingest. No door takes a side or a size from the caller, and none
 * answers with an order.
 */
const test = require('node:test');
const assert = require('node:assert/strict');

const Site = require('./helpers/v21_90m_site');
const { FIXTURE, FLAG, reading, makeDb, withServer, withFlag, push, get, request, rowOf, withReading } = Site;

const Flag = require('../lib/v21_90m_flag');
const Board = require('../lib/v21_90m_board');
const AdminPreview = require('../lib/admin_preview');
const Access = require('../lib/signal_access');

const DOORS = ['/api/v21-90m/board', '/api/v21-90m/symbol?symbol=SOL', '/api/v21-90m/stats',
  '/api/v21-90m/recipe'];
const OFF = { code: 'v21_90m_off', note: 'The 90m view is not on yet.' };
const BANNER = 'Admin preview. Not public.';

function keysDeep(value, out = new Set()) {
  if (Array.isArray(value)) { for (const v of value) keysDeep(v, out); return out; }
  if (value && typeof value === 'object') {
    for (const [k, v] of Object.entries(value)) { out.add(k); keysDeep(v, out); }
  }
  return out;
}

// ── the flag ────────────────────────────────────────────────────────────────

test('the flag is on only for "1" or "true"', () => {
  for (const v of ['1', 'true', 'TRUE', ' True ']) {
    assert.equal(Flag.flagOn({ [FLAG]: v }), true, JSON.stringify(v));
  }
  for (const v of [undefined, null, '', '0', 'false', 'yes', 'on', 'enabled', '2', 'true!', 1, true]) {
    assert.equal(Flag.flagOn({ [FLAG]: v }), false, JSON.stringify(v));
  }
  assert.equal(Flag.flagOn({}), false);
});

test('a flag that cannot be read is off', () => {
  const unreadable = new Proxy({}, { get() { throw new Error('no environment'); } });
  assert.equal(Flag.flagOn(unreadable), false);
});

test('the flag reads the process environment on each call', async () => {
  await withFlag('1', () => assert.equal(Flag.flagOn(), true));
  await withFlag(undefined, () => assert.equal(Flag.flagOn(), false));
});

test('the admin preview knows the flag, through its public reader', () => {
  assert.equal(typeof AdminPreview.READERS[FLAG], 'function');
  assert.equal(AdminPreview.publicOn(FLAG, { [FLAG]: 'true' }), true);
  assert.equal(AdminPreview.publicOn(FLAG, { [FLAG]: 'yes' }), false);
  assert.equal(AdminPreview.publicOn(FLAG, {}), false);
  assert.equal(Flag.OFF_NOTE, OFF.note);
  assert.equal(AdminPreview.BANNER, BANNER);
});

// ── the board's own readers agree with the bot's ────────────────────────────

test('"is it current" is the bot\'s answer, case by case', () => {
  const block = FIXTURE.snapshot;
  for (const c of FIXTURE.judgements.current) {
    assert.equal(Board.isCurrentAt({ ...block, fresh_until_ms: c.fresh_until_ms }, c.at_ms),
      c.current, c.name);
  }
});

test('"which state is this row in" is the bot\'s answer, case by case', () => {
  const rows = Object.fromEntries(FIXTURE.snapshot.rows.map((r) => [r.symbol, r]));
  const answers = new Set();
  for (const c of FIXTURE.judgements.rows) {
    const got = Board.rowStateAt({ ...rows[c.symbol], ...c.patch }, c.at_ms);
    assert.equal(got, c.state, c.name);
    answers.add(got);
  }
  assert.deepEqual([...answers].sort(), [null, 'fresh', 'held_by_chop_gate', 'stale', 'waits_next_bar']
    .sort((a, b) => String(a).localeCompare(String(b))));
});

// ── what the website republishes ────────────────────────────────────────────

test('the board is made from the block, keys by allow-list, counts from its rows', () => {
  const block = reading();
  block.rows[0].price = '64000';
  block.rows[0].size_usd = 100;
  block.recipe.extra = 'not published';
  block.record.windows[0].pnl_usd = 5;
  block.extra = 'not published';
  const made = Board.readingOf(block, block.now_ms);
  assert.ok(made);
  const { board, charts } = made;
  assert.equal(board.state, 'read');
  assert.equal(board.rows.length, 18);
  assert.deepEqual(board.counts, { symbols: 18, read: 17, unread: 1 });
  assert.deepEqual(Object.keys(board.rows[0]), [...Board.READ_ROW_KEYS, 'state_now']);
  assert.equal('extra' in board, false);
  assert.equal('extra' in board.recipe, false);
  assert.equal('pnl_usd' in board.record.windows[0], false);
  assert.equal('charts' in board, false, 'the charts are held apart from the board');
  assert.deepEqual(Object.keys(charts).sort(),
    FIXTURE.snapshot.rows.filter((r) => r.state === 'read').map((r) => r.symbol).sort());
  assert.equal(rowOf(board, 'BNBUSDT').reason, 'read_failed');
});

test('a block this build cannot read is not a board', () => {
  const cases = {
    'another schema': (b) => { b.v = 2; },
    'no rows': (b) => { delete b.rows; },
    'no time': (b) => { b.as_of_ms = 'soon'; },
    'no recipe': (b) => { b.recipe = null; },
    'a row with no symbol': (b) => { delete b.rows[3].symbol; },
    'two rows for one market': (b) => { b.rows[1] = { ...b.rows[0] }; },
    'a row state this build does not know': (b) => { b.rows[0].state = 'maybe'; },
  };
  for (const [name, change] of Object.entries(cases)) {
    const block = reading();
    change(block);
    assert.equal(Board.readingOf(block, Date.now()), null, name);
  }
  assert.equal(Board.readingOf(null, Date.now()), null);
  assert.equal(Board.readingOf([], Date.now()), null);
});

test('a record that is not the stats reader\'s is said to be unreadable, and the board stays', () => {
  for (const bad of [null, 'read', { status: 'great' }, { ...FIXTURE.snapshot.record, windows: 'many' },
    { ...FIXTURE.snapshot.record, shown: ['not_a_window', 'gate_window'] }]) {
    const block = reading();
    block.record = bad;
    const made = Board.readingOf(block, block.now_ms);
    assert.ok(made, JSON.stringify(bad));
    assert.equal(made.board.record.status, 'unreadable');
    assert.deepEqual(made.board.record.windows, []);
    assert.equal(made.board.rows.length, 18);
  }
});

test('a chart that is not the snapshot\'s is left out, and the row stays', () => {
  const block = reading();
  block.charts.SOLUSDT.closed = 'yes';
  block.charts.BTCUSDT.bars_r[0] = ['when', '1'];
  block.charts.BNBUSDT = structuredClone(block.charts.ETHUSDT);   // BNB was not read
  const { board, charts } = Board.readingOf(block, block.now_ms);
  assert.equal('SOLUSDT' in charts, false);
  assert.equal('BTCUSDT' in charts, false);
  assert.equal('BNBUSDT' in charts, false);
  assert.ok(charts.ETHUSDT);
  assert.equal(rowOf(board, 'SOLUSDT').state, 'read');
});

test('a retry that lands after the next reading does not put the older one back', () => {
  const now = Date.now();
  const older = { ...reading(), now_ms: now - 15 * 60_000 };
  const newer = { ...reading(), now_ms: now };
  assert.equal(Board.newestBlock(older, newer, now), newer);
  assert.equal(Board.newestBlock(newer, older, now), newer);
  // A held reading stamped hours ahead came from a clock that was wrong.
  const ahead = { ...reading(), now_ms: now + 6 * 3600_000 };
  assert.equal(Board.newestBlock(older, ahead, now), older);
  assert.equal(Board.newestBlock(null, newer, now), newer);
});

test('a market is named the board\'s way however it is typed, and never echoed', () => {
  const { board } = Board.readingOf(reading(), Date.now());
  for (const typed of ['SOL', 'sol', 'SOLUSDT', 'SOL/USDT', '$sol', 'SOL-USDT']) {
    assert.equal(Board.resolveSymbol(board, typed), 'SOLUSDT', typed);
  }
  for (const typed of ['', 'XAU', 'DOGE', '<script>', null, 5]) {
    assert.equal(Board.resolveSymbol(board, typed), null, String(typed));
  }
});

// ── the ingest ──────────────────────────────────────────────────────────────

test('the push needs the bot\'s secret', async () => {
  await withServer(makeDb(), async (port) => {
    assert.equal((await push(port, reading(), '')).status, 403);
    assert.equal((await push(port, reading(), 'x'.repeat(48))).status, 403);
  });
});

test('a push with no block is refused, and a good one is kept', async () => {
  await withServer(makeDb(), async (port) => {
    for (const body of [{}, { v21_90m: null }, { v21_90m: [] }, { v21_90m: 'board' }]) {
      const r = await request(port, 'POST', '/api/bot/sync/v21-90m', { body, secret: Site.SECRET });
      assert.equal(r.status, 400, JSON.stringify(body));
      assert.deepEqual(r.data, { error: 'v21_90m_block_required' });
    }
    const r = await push(port, reading());
    assert.equal(r.status, 200);
    assert.deepEqual(r.data, { ok: true, v21_90m: true });
  });
});

test('the push is accepted whatever the website\'s flag says', async () => {
  for (const value of [undefined, '1']) {
    await withFlag(value, () => withServer(makeDb(), async (port) => {
      assert.equal((await push(port, reading())).status, 200, String(value));
    }));
  }
});

// ── flag off ────────────────────────────────────────────────────────────────

test('flag off: every door says the view is not on yet, to a visitor and to a member', async () => {
  for (const value of [undefined, '', '0', 'yes', 'on']) {
    await withFlag(value, () => withReading(reading(), async (port) => {
      for (const door of DOORS) {
        for (const who of ['visitor', 'member']) {
          const r = await get(port, door, who);
          assert.equal(r.status, 404, `${door} as ${who} with ${value}`);
          assert.deepEqual(r.data, OFF, `${door} as ${who}`);
          assert.equal(r.text.includes('long') || r.text.includes('short'), false);
        }
      }
    }));
  }
});

test('flag off: the operator sees the view, with the banner', async () => {
  await withFlag(undefined, () => withReading(reading(), async (port) => {
    for (const door of DOORS) {
      const r = await get(port, door, 'admin');
      assert.equal(r.status, 200, door);
      assert.equal(r.data.admin_preview, true, door);
      assert.equal(r.data.banner, BANNER, door);
    }
    const board = (await get(port, '/api/v21-90m/board', 'admin')).data.v21_90m;
    assert.equal(board.rows.length, 18);
    assert.equal('calls_locked' in board, false);
  }));
});

test('flag off: an operator check that cannot be read is not an operator', async () => {
  await withFlag(undefined, async () => {
    const db = makeDb();
    await withServer(db, async (port) => {
      await push(port, reading());
      db.planFails = true;
      const r = await get(port, '/api/v21-90m/board', 'admin');
      assert.equal(r.status, 404);
      assert.deepEqual(r.data, OFF);
    });
  });
});

test('flag on: no banner, for anyone', async () => {
  await withFlag('true', () => withReading(reading(), async (port) => {
    for (const who of ['visitor', 'member', 'admin']) {
      const r = await get(port, '/api/v21-90m/board', who);
      assert.equal(r.status, 200, who);
      assert.equal('admin_preview' in r.data, false, who);
      assert.equal('banner' in r.data, false, who);
    }
  }));
});

test('every answer depends on the viewer, so no shared cache may keep it', async () => {
  for (const value of [undefined, '1']) {
    await withFlag(value, () => withReading(reading(), async (port) => {
      for (const door of DOORS) {
        for (const who of ['visitor', 'member', 'admin']) {
          const r = await get(port, door, who);
          assert.equal(r.headers['cache-control'], 'private, max-age=0', `${door} ${who}`);
          assert.match(r.headers.vary, /Cookie/);
          assert.match(r.headers.vary, /Authorization/);
        }
      }
    }));
  }
});

// ── flag on: the board ──────────────────────────────────────────────────────

test('the board: a member is shown every row, and no chart', async () => {
  await withFlag('1', () => withReading(reading(), async (port) => {
    const r = await get(port, '/api/v21-90m/board', 'member');
    assert.equal(r.status, 200);
    assert.equal(r.data.state, 'read');
    const board = r.data.v21_90m;
    assert.equal(board.strategy, 'v2.1 90m');
    assert.equal(board.rows.length, 18);
    assert.equal(rowOf(board, 'SOLUSDT').state_now, 'fresh');
    assert.equal(rowOf(board, 'ETHUSDT').state_now, 'held_by_chop_gate');
    assert.equal(rowOf(board, 'DOTUSDT').state_now, 'waits_next_bar');
    assert.equal(rowOf(board, 'BTCUSDT').state_now, 'stale');
    assert.equal('charts' in board, false);
    assert.equal('record' in board, false, 'the record has its own door');
    assert.equal(board.recipe.labels.tp1_r, FIXTURE.snapshot.recipe.labels.tp1_r);
  }));
});

test('the board: a visitor is shown the sample, and every other read row as a market', async () => {
  await withFlag('1', () => withReading(reading(), async (port) => {
    const r = await get(port, '/api/v21-90m/board', 'visitor');
    assert.equal(r.status, 200);
    const board = r.data.v21_90m;
    assert.deepEqual(board.teaser, { shown: 3, locked: 14, of: Access.TEASER_COUNT, join: Access.JOIN_HREF });
    assert.equal(board.calls_locked, true);
    assert.equal(board.calls_note, Access.V21_LOCK_NOTE);
    const sides = board.rows.filter((x) => 'side' in x).map((x) => x.symbol);
    assert.deepEqual(sides, ['BTCUSDT', 'ETHUSDT', 'SOLUSDT']);
    assert.deepEqual(rowOf(board, 'ARBUSDT'),
      { symbol: 'ARBUSDT', base: 'ARB', state: 'read', locked: true });
    assert.equal(rowOf(board, 'BNBUSDT').reason, 'read_failed');
  }));
});

test('the board: a reading past its deadline is served as stale, with its rows', async () => {
  await withFlag('1', () => withReading(reading(21 * 60_000), async (port) => {
    const r = await get(port, '/api/v21-90m/board', 'member');
    assert.equal(r.status, 200);
    assert.equal(r.data.state, 'stale');
    assert.equal(r.data.v21_90m.rows.length, 18);
  }));
});

test('with no reading yet every door says so, with a 200 and no numbers', async () => {
  await withFlag('1', () => withServer(makeDb(), async (port) => {
    assert.deepEqual((await get(port, '/api/v21-90m/board', 'member')).data,
      { state: 'absent', v21_90m: null });
    assert.deepEqual((await get(port, '/api/v21-90m/symbol?symbol=BTC', 'member')).data,
      { state: 'absent', row: null });
    assert.deepEqual((await get(port, '/api/v21-90m/stats', 'visitor')).data,
      { state: 'absent', record: null });
    assert.deepEqual((await get(port, '/api/v21-90m/recipe', 'visitor')).data,
      { state: 'absent', recipe: null });
  }));
});

test('a block this build cannot read is a 503 at every door, never an empty board', async () => {
  await withFlag('1', () => withReading({ ...reading(), v: 2 }, async (port) => {
    for (const door of DOORS) {
      const r = await get(port, door, 'member');
      assert.equal(r.status, 503, door);
      assert.deepEqual(r.data, { error: 'v21_90m_unavailable' }, door);
    }
  }));
});

test('every door\'s 503 is one the dashboard\'s panel can say, with a way to try again', async () => {
  // A 503 with no code the panels know is read as "this site is not connected
  // to the trading bot", with no Retry. Here the website holds the reading the
  // bot pushed and could not read it, which is another fault. Read from the
  // door's own answer, so a renamed code fails here.
  const PanelErrors = require('../public/js/panel-error-model.js');
  await withFlag('1', () => withReading({ ...reading(), v: 2 }, async (port) => {
    for (const door of DOORS) {
      const r = await get(port, door, 'member');
      assert.equal(r.status, 503, door);
      const said = PanelErrors.panelFailure({ status: r.status, code: PanelErrors.codeOf(r.data) });
      assert.equal(said.action, 'retry', door);
      assert.notEqual(said.key, PanelErrors.BY_STATUS[503].key, door);
    }
  }));
  // The control: the same status with no code is the other sentence.
  assert.equal(PanelErrors.panelFailure({ status: 503 }).key, PanelErrors.BY_STATUS[503].key);
  assert.equal(PanelErrors.panelFailure({ status: 503 }).action, 'none');
});

test('a fault inside a door is a 503 with the door\'s own code, and never the fault\'s words', async () => {
  const real = { current: Board.current, error: console.error };
  const logged = [];
  await withFlag('1', () => withReading(reading(), async (port) => {
    const Held = require('../lib/v21_90m_board');
    const before = Held.current;
    Held.current = () => { throw new TypeError('password=hunter2 at db.internal'); };
    console.error = (...args) => { logged.push(args); };
    try {
      for (const door of DOORS) {
        const r = await get(port, door, 'member');
        assert.equal(r.status, 503, door);
        assert.deepEqual(r.data, { error: 'v21_90m_unavailable' });
      }
    } finally {
      Held.current = before;
      console.error = real.error;
    }
    for (const door of DOORS) assert.equal((await get(port, door, 'member')).status, 200, door);
  }));
  assert.equal(logged.length, DOORS.length);
  for (const args of logged) {
    assert.equal(args[args.length - 1], 'TypeError');
    assert.equal(JSON.stringify(args).includes('hunter2'), false);
  }
});

// ── flag on: one market ─────────────────────────────────────────────────────

test('one market: a member is shown its row, its chart, the record and the recipe', async () => {
  await withFlag('1', () => withReading(reading(), async (port) => {
    const r = await get(port, '/api/v21-90m/symbol?symbol=sol', 'member');
    assert.equal(r.status, 200);
    assert.deepEqual(Object.keys(r.data),
      ['state', 'symbol', 'as_of_ms', 'fresh_until_ms', 'served_at_ms', 'row', 'chart', 'record', 'recipe']);
    assert.equal(r.data.symbol, 'SOLUSDT');
    assert.equal(r.data.row.side, 'long');
    assert.equal(r.data.row.state_now, 'fresh');
    assert.equal(r.data.chart.unit, 'R');
    assert.equal(r.data.chart.bars_r.length, r.data.chart.closed.length);
    assert.equal(r.data.record.status, 'read');
  }));
});

test('one market: a row that was not read says why, with no side and no chart', async () => {
  await withFlag('1', () => withReading(reading(), async (port) => {
    const r = await get(port, '/api/v21-90m/symbol?symbol=BNB', 'member');
    assert.equal(r.status, 200);
    assert.deepEqual(r.data.row, { symbol: 'BNBUSDT', base: 'BNB', state: 'unread',
      reason: 'read_failed', detail: 'ConnectionError' });
    assert.equal(r.data.chart, null);
  }));
});

test('one market: a visitor is told it is a member\'s, even for a market in the sample', async () => {
  await withFlag('1', () => withReading(reading(), async (port) => {
    for (const typed of ['BTC', 'SOL', 'ARB']) {
      const r = await get(port, `/api/v21-90m/symbol?symbol=${typed}`, 'visitor');
      assert.equal(r.status, 200, typed);
      assert.deepEqual(r.data, { symbol: `${typed}USDT`, base: typed, locked: true,
        note: Access.V21_LOCK_NOTE, join: Access.JOIN_HREF });
    }
  }));
});

test('one market: the market is a query parameter, required, and never echoed', async () => {
  await withFlag('1', () => withReading(reading(), async (port) => {
    for (const q of ['', '?symbol=', '?symbol=%20', '?symbol=BTC&symbol=ETH', '?market=BTC']) {
      const r = await get(port, `/api/v21-90m/symbol${q}`, 'member');
      assert.equal(r.status, 400, q);
      assert.deepEqual(r.data, { error: 'symbol_required' });
    }
    const r = await get(port, '/api/v21-90m/symbol?symbol=XAU%3Cscript%3E', 'member');
    assert.equal(r.status, 404);
    assert.equal(r.data.error, 'v21_90m_symbol_unknown');
    assert.deepEqual(r.data.reads, FIXTURE.snapshot.recipe.symbols);
    assert.equal(r.text.toLowerCase().includes('xau'), false);
  }));
});

// ── flag on: the record and the recipe ──────────────────────────────────────

test('the record is the stats reader\'s, with both shown windows and their dates', async () => {
  await withFlag('1', () => withReading(reading(), async (port) => {
    const r = await get(port, '/api/v21-90m/stats', 'visitor');
    assert.equal(r.status, 200);
    assert.deepEqual(Object.keys(r.data), ['state', 'as_of_ms', 'record']);
    const record = r.data.record;
    assert.deepEqual(record, FIXTURE.snapshot.record);
    assert.equal(record.shown.length, 2);
    for (const id of record.shown) {
      const w = record.windows.find((x) => x.id === id);
      assert.ok(Number.isSafeInteger(w.from_ms) && Number.isSafeInteger(w.to_ms), id);
      assert.equal(typeof w.closed_trades, 'number', id);
    }
  }));
});

test('a record still pending crosses as pending, with no numbers', async () => {
  const block = reading();
  block.record = { status: 'pending', reason: null, as_of_ms: null, sleeve: null,
    differences: [], windows: [], shown: [] };
  await withFlag('1', () => withReading(block, async (port) => {
    const r = await get(port, '/api/v21-90m/stats', 'visitor');
    assert.equal(r.data.record.status, 'pending');
    assert.deepEqual(r.data.record.windows, []);
    assert.equal(/\d/.test(JSON.stringify(r.data.record)), false);
  }));
});

test('the recipe is the one the bot pushed: nothing is restated here', async () => {
  const block = reading();
  await withFlag('1', () => withReading(block, async (port) => {
    const r = await get(port, '/api/v21-90m/recipe', 'visitor');
    assert.equal(r.status, 200);
    assert.deepEqual(r.data, { state: 'read', as_of_ms: block.as_of_ms, recipe: block.recipe });
  }));
});

// ── a read-only door ────────────────────────────────────────────────────────

test('every door answers GET only: anything else is 405, flag on or off', async () => {
  for (const value of [undefined, '1']) {
    await withFlag(value, () => withReading(reading(), async (port) => {
      for (const method of ['POST', 'PUT', 'PATCH', 'DELETE']) {
        for (const door of ['/api/v21-90m/board', '/api/v21-90m/symbol?symbol=BTC']) {
          const r = await request(port, method, door,
            { token: Site.TOKENS.admin, body: { side: 'long', size: 1 } });
          assert.equal(r.status, 405, `${method} ${door}`);
          assert.equal(r.headers.allow, 'GET, HEAD');
        }
      }
    }));
  }
});

test('no answer carries an order, an account or a dollar figure', async () => {
  const forbidden = /size|qty|quantity|margin|notional|leverage|order|balance|equity|pnl|usd|amount|price|fee|trigger|confirm|copy|follow|trade/i;
  // The stats contract's count of a window's closed shadow trades: a count,
  // the one key here that names a trade.
  const counted = new Set(['closed_trades']);
  await withFlag('1', () => withReading(reading(), async (port) => {
    for (const door of DOORS) {
      for (const who of ['visitor', 'member']) {
        const r = await get(port, door, who);
        const bad = [...keysDeep(r.data)].filter((k) => !/^[A-Z0-9]+USDT$/.test(k)
          && !counted.has(k) && forbidden.test(k));
        assert.deepEqual(bad, [], `${door} as ${who}`);
        assert.equal(/\$\s*\d/.test(r.text), false, `${door} as ${who}`);
      }
    }
  }));
});

test('the door\'s requests are counted under a limit of its own', () => {
  // Once per name across the route files is every_request_limit_has_its_own_bucket's
  // check; this file loads the router many times, so here it is only named.
  require('./helpers/public_routes').routes();
  assert.ok(require('../lib/rate_limit')._names().has('v21_90m'));
});

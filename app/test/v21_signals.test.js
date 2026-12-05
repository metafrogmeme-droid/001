'use strict';
/**
 * The v2.1 board as the website reads it (lib/v21_signals.js), and who sees
 * which rows of it (lib/signal_access.js).
 *
 * The block these tests read is `fixtures/v21_snapshot.json`: a snapshot the
 * bot's own feed made (tests/test_v21_website_contract.py regenerates it and
 * fails when the feed stops making it). Nothing here is a hand-written shape
 * of what the bot "probably" sends.
 *
 * Four states, never fewer: a current reading, a reading that is no longer
 * current, no reading at all, and a reading this process could not read.
 * The last two are different sentences, and neither is a board of zeros.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const V21 = require('../lib/v21_signals');
const Access = require('../lib/signal_access');

const FIXTURE = JSON.parse(
  fs.readFileSync(path.join(__dirname, 'fixtures', 'v21_snapshot.json'), 'utf8'));
const pushed = () => structuredClone(FIXTURE.snapshot);
const NOW = FIXTURE.snapshot.now_ms;
const FRESH_UNTIL = FIXTURE.snapshot.fresh_until_ms;
const MIN = 60_000;

const boardAt = (nowMs, block = pushed()) => V21.readBoard({ v21: block }, true, nowMs);
const rowOf = (board, symbol) => board.rows.find((r) => r.symbol === symbol);

// Fragments of a key that would make the board an order, a balance or a
// dollar figure: the list tests/test_v21_snapshot_and_flips.py holds the
// bot's snapshot to, applied to what the website republishes.
const ORDER_WORDS = ['size', 'qty', 'quantity', 'margin', 'notional', 'leverage', 'order',
  'client', 'oid', 'reduce', 'post_only', 'balance', 'equity', 'pnl', 'usd', 'amount',
  'trigger', 'contracts', 'fee'];

function keysAtEveryDepth(value, found = new Set()) {
  if (Array.isArray(value)) { for (const v of value) keysAtEveryDepth(v, found); return found; }
  if (value && typeof value === 'object') {
    for (const k of Object.keys(value)) { found.add(k); keysAtEveryDepth(value[k], found); }
  }
  return found;
}

// ── the keys ────────────────────────────────────────────────────────────────

test('the key lists are the keys the bot publishes', () => {
  const snapshot = FIXTURE.snapshot;
  assert.deepEqual(Object.keys(snapshot), V21.BLOCK_KEYS);
  assert.deepEqual(Object.keys(snapshot.recipe), V21.RECIPE_KEYS);
  const read = snapshot.rows.filter((r) => r.state === 'read');
  const unread = snapshot.rows.filter((r) => r.state === 'unread');
  assert.ok(read.length > 0 && unread.length > 0, 'the fixture holds both kinds of row');
  for (const row of read) assert.deepEqual(Object.keys(row), V21.READ_ROW_KEYS);
  for (const row of unread) assert.deepEqual(Object.keys(row), V21.UNREAD_ROW_KEYS);
});

// ── the three questions, answered as the bot answers them ───────────────────

test('whether a reading is current is answered as the bot answers it', () => {
  const cases = FIXTURE.judgements.current;
  assert.ok(cases.some((c) => c.current === true) && cases.some((c) => c.current === false));
  for (const c of cases) {
    assert.equal(V21.isCurrentAt({ fresh_until_ms: c.fresh_until_ms }, c.at_ms), c.current, c.name);
  }
  assert.equal(V21.isCurrentAt(null, NOW), false);
  assert.equal(V21.isCurrentAt({}, NOW), false);
});

test('whether a flip is an entry, and whether a change is held, are answered as the bot answers them', () => {
  const rows = new Map(FIXTURE.snapshot.rows.map((r) => [r.symbol, r]));
  const cases = FIXTURE.judgements.rows;
  const answers = new Set(cases.map((c) => String(c.entry)));
  assert.deepEqual([...answers].sort(), ['close_only_non_crypto', 'close_only_stale_flip',
    'entry_open', 'entry_open_age_unknown', 'null'], 'the table holds every answer');
  assert.ok(cases.some((c) => c.waits === true) && cases.some((c) => c.waits === false));
  for (const c of cases) {
    const row = { ...rows.get(c.symbol), ...c.patch };
    assert.equal(V21.entryStateAt(row, c.at_ms), c.entry, `entry: ${c.name}`);
    assert.equal(V21.waitsForNextBar(row), c.waits, `held: ${c.name}`);
  }
  for (const nothing of [null, undefined, 'BTCUSDT', 7]) {
    assert.equal(V21.entryStateAt(nothing, NOW), null);
    assert.equal(V21.waitsForNextBar(nothing), false);
  }
});

// ── the four states ─────────────────────────────────────────────────────────

test('a reading inside its deadline is read, and one millisecond after it is stale', () => {
  const now = boardAt(NOW);
  assert.equal(now.state, 'read');
  assert.equal(now.board.state, 'read');
  assert.equal(now.board.rows.length, 26);
  assert.equal(now.board.served_at_ms, NOW);

  assert.equal(boardAt(FRESH_UNTIL).state, 'read', 'through the deadline');
  const late = boardAt(FRESH_UNTIL + 1);
  assert.equal(late.state, 'stale');
  assert.equal(late.board.state, 'stale');
  // A stale reading keeps its rows and its own times: the page says which
  // close it is the reading of. It is not turned into "nothing".
  assert.equal(late.board.rows.length, 26);
  assert.equal(late.board.as_of_ms, FIXTURE.snapshot.as_of_ms);
  assert.equal(rowOf(late.board, 'BTCUSDT').side, 'long');
});

test('a scan that was read and holds no block is absent, not unreadable', () => {
  for (const scan of [null, {}, { regime: { label: 'NEUTRAL' } }, { v21: null }]) {
    assert.deepEqual(V21.readBoard(scan, true, NOW), { state: 'absent', board: null });
  }
});

test('a saved scan this process could not read is unreadable, not absent', () => {
  for (const scan of [null, {}, { heartbeat_at: '2026-12-05T10:00:00Z' }]) {
    const r = V21.readBoard(scan, false, NOW);
    assert.equal(r.state, 'unreadable');
    assert.equal(r.board, null);
  }
  // Only the read's own answer counts as read: a truthy stand-in does not.
  assert.equal(V21.readBoard(null, 1, NOW).state, 'unreadable');
  assert.equal(V21.readBoard(null, 'yes', NOW).state, 'unreadable');
});

test('a block that arrived while the saved scan was unread is still the reading', () => {
  const r = V21.readBoard({ v21: pushed() }, false, NOW);
  assert.equal(r.state, 'read');
  assert.equal(r.board.rows.length, 26);
});

test('a block this build cannot read is unreadable, whichever way it is wrong', () => {
  const wrong = {
    'a newer schema': (b) => { b.v = 2; },
    'no schema version': (b) => { delete b.v; },
    'rows that are not a list': (b) => { b.rows = { BTCUSDT: {} }; },
    'no rows': (b) => { delete b.rows; },
    'a row that is not an object': (b) => { b.rows[4] = 'AVAXUSDT'; },
    'a row with no symbol': (b) => { delete b.rows[0].symbol; },
    'a row whose symbol is not text': (b) => { b.rows[0].symbol = 7; },
    'a row state this build does not know': (b) => { b.rows[0].state = 'half_read'; },
    'two rows for one symbol': (b) => { b.rows[1] = structuredClone(b.rows[0]); },
    'a close time that is not a time': (b) => { b.as_of_ms = 'just now'; },
    'no recipe': (b) => { delete b.recipe; },
    'a recipe that is a sentence': (b) => { b.recipe = 'UT Bot on 4h'; },
  };
  for (const [name, breakIt] of Object.entries(wrong)) {
    const block = pushed();
    breakIt(block);
    const r = V21.readBoard({ v21: block }, true, NOW);
    assert.equal(r.state, 'unreadable', name);
    assert.equal(r.board, null, name);
  }
  for (const notABlock of ['v2.1', 7, true, [pushed()]]) {
    assert.equal(V21.readBoard({ v21: notABlock }, true, NOW).state, 'unreadable');
  }
});

test('a deadline that is not a time is not current, and the reading is still shown as one', () => {
  const block = pushed();
  block.fresh_until_ms = null;
  const r = V21.readBoard({ v21: block }, true, NOW);
  assert.equal(r.state, 'stale');
  assert.equal(r.board.rows.length, 26);
});

// ── what is republished ─────────────────────────────────────────────────────

test('the board republishes the keys it lists and nothing the bot adds beside them', () => {
  const block = pushed();
  block.account = { equity: 141.22 };
  block.rows[0].size_usd = '250';
  block.rows[0].order = { type: 'limit', qty: '0.01' };
  block.rows[2].leverage = 5;            // an unread row
  block.recipe.margin_mode = 'cross';
  const { board } = V21.readBoard({ v21: block }, true, NOW);

  assert.deepEqual(Object.keys(board).sort(),
    [...V21.BLOCK_KEYS, 'state', 'served_at_ms'].sort());
  assert.deepEqual(Object.keys(board.recipe), V21.RECIPE_KEYS);
  for (const row of board.rows) {
    const allowed = row.state === 'read'
      ? [...V21.READ_ROW_KEYS, ...V21.DERIVED_ROW_KEYS] : V21.UNREAD_ROW_KEYS;
    assert.deepEqual(Object.keys(row), allowed, row.symbol);
  }
});

test('the board carries no size, order or dollar key at any depth', () => {
  const member = boardAt(NOW).board;
  const visitor = Access.v21BoardFor(false, member);
  for (const [who, board] of [['member', member], ['visitor', visitor]]) {
    const hits = [...keysAtEveryDepth(board)]
      .filter((k) => ORDER_WORDS.some((w) => k.toLowerCase().includes(w)));
    assert.deepEqual(hits, [], who);
  }
});

test('what a row was not sent stays missing: it is not filled in', () => {
  const block = pushed();
  delete block.rows[0].stop_ref;
  const row = rowOf(V21.readBoard({ v21: block }, true, NOW).board, 'BTCUSDT');
  assert.equal(Object.prototype.hasOwnProperty.call(row, 'stop_ref'), false);
  assert.equal(row.take_profit_ref, FIXTURE.snapshot.rows[0].take_profit_ref);
});

test('the counts are the counts of the rows on the board', () => {
  const block = pushed();
  block.counts = { symbols: 999, read: 999, unread: 0 };
  const { board } = V21.readBoard({ v21: block }, true, NOW);
  assert.deepEqual(board.counts, { symbols: 26, read: 24, unread: 2 });
});

test('each read row says whether its entry is open and whether its change is held, on the reader\'s clock', () => {
  const now = boardAt(NOW).board;
  assert.equal(rowOf(now, 'ARBUSDT').entry_state, 'entry_open');
  assert.equal(rowOf(now, 'BTCUSDT').entry_state, 'close_only_stale_flip');
  assert.equal(rowOf(now, 'XAUUSDT').entry_state, 'close_only_non_crypto');
  assert.equal(rowOf(now, 'ARBUSDT').waits_next_bar, false);

  const deadline = FIXTURE.snapshot.rows.find((r) => r.symbol === 'ARBUSDT').entry_open_until_ms;
  assert.ok(deadline > FRESH_UNTIL, 'the window outlives the reading: both clocks matter');
  assert.equal(rowOf(boardAt(deadline).board, 'ARBUSDT').entry_state, 'entry_open');
  assert.equal(rowOf(boardAt(deadline + 1).board, 'ARBUSDT').entry_state, 'close_only_stale_flip');

  const held = pushed();
  held.rows.find((r) => r.symbol === 'ARBUSDT').acted_side = 'short';
  assert.equal(rowOf(boardAt(NOW, held).board, 'ARBUSDT').waits_next_bar, true);

  // An unread row has no entry and no side to hold.
  const sol = rowOf(now, 'SOLUSDT');
  assert.equal('entry_state' in sol, false);
  assert.equal('side' in sol, false);
});

// ── naming a market ─────────────────────────────────────────────────────────

test('a market is named the ways a person types it, and only the board\'s own names come back', () => {
  const { board } = boardAt(NOW);
  for (const typed of ['btc', 'BTC', 'BTCUSDT', 'btc/usdt', 'BTC/USDT:USDT', '$btc', ' Btc ', 'BTC-USDT']) {
    assert.equal(V21.resolveSymbol(board, typed), 'BTCUSDT', typed);
  }
  assert.equal(V21.resolveSymbol(board, 'xau'), 'XAUUSDT');
  for (const typed of ['doge', '', '   ', 'USDT', 'BTCUSDTUSDT', null, undefined, 7, ['BTC'], { symbol: 'BTC' }]) {
    assert.equal(V21.resolveSymbol(board, typed), null, String(typed));
  }
  assert.equal(V21.resolveSymbol(null, 'btc'), null);
});

// ── which of two readings is kept ───────────────────────────────────────────

test('the newer of two readings is kept, and a late retry does not replace it', () => {
  const older = pushed();
  const newer = pushed();
  newer.now_ms = older.now_ms + 40_000;
  assert.equal(V21.newestBlock(newer, older, newer.now_ms), newer);
  assert.equal(V21.newestBlock(older, newer, newer.now_ms + 5_000), newer, 'the late retry loses');
  const again = structuredClone(newer);
  assert.equal(V21.newestBlock(again, newer, newer.now_ms), again, 'the same reading sent twice');
  assert.equal(V21.newestBlock(newer, null, NOW), newer);
  assert.equal(V21.newestBlock(newer, undefined, NOW), newer);
});

test('a push that carries no block keeps the one that is held', () => {
  const held = pushed();
  for (const nothing of [undefined, null, 'v2.1', 7, true, [pushed()]]) {
    assert.equal(V21.newestBlock(nothing, held, NOW), held);
    assert.equal(V21.newestBlock(nothing, null, NOW), null);
  }
});

test('a held reading whose clock cannot be believed does not block the next one', () => {
  const incoming = pushed();
  // No readable time on the held block: nothing says it is newer.
  const undated = pushed();
  undated.now_ms = 'later';
  assert.equal(V21.newestBlock(incoming, undated, NOW), incoming);
  // A held block stamped far ahead of this server's clock: a bot clock that
  // was wrong once must not hold every later reading out.
  const ahead = pushed();
  ahead.now_ms = NOW + 6 * 60 * MIN;
  assert.equal(V21.newestBlock(incoming, ahead, NOW), incoming);
  // Inside the tolerance it is an ordinary newer reading.
  const slightly = pushed();
  slightly.now_ms = NOW + V21.CLOCK_TOLERANCE_MS;
  assert.equal(V21.newestBlock(incoming, slightly, NOW), slightly);
  const justOver = pushed();
  justOver.now_ms = NOW + V21.CLOCK_TOLERANCE_MS + 1;
  assert.equal(V21.newestBlock(incoming, justOver, NOW), incoming);
});

// ── the scan payload ────────────────────────────────────────────────────────

test('the scan payload carries the board and never the block as it was pushed', () => {
  const block = pushed();
  block.rows[0].size_usd = '250';
  const scan = { regime: { label: 'NEUTRAL' }, v21: block };
  const out = V21.scanWithBoard(scan, true, NOW);
  assert.equal(out.v21_state, 'read');
  assert.equal(out.v21.state, 'read');
  assert.equal('size_usd' in out.v21.rows[0], false);
  assert.deepEqual(out.regime, scan.regime);
  assert.equal(scan.v21, block, 'the held scan is not changed');

  const late = V21.scanWithBoard(scan, true, FRESH_UNTIL + 1);
  assert.equal(late.v21_state, 'stale');
  assert.equal(late.v21.state, 'stale');
});

test('the scan payload says absent and unreadable apart, and carries no block for either', () => {
  const absent = V21.scanWithBoard({ regime: {} }, true, NOW);
  assert.equal(absent.v21_state, 'absent');
  assert.equal('v21' in absent, false);

  const unread = V21.scanWithBoard({ heartbeat_at: 'x' }, false, NOW);
  assert.equal(unread.v21_state, 'unreadable');
  assert.equal('v21' in unread, false);

  const broken = V21.scanWithBoard({ v21: { v: 2, rows: [] } }, true, NOW);
  assert.equal(broken.v21_state, 'unreadable');
  assert.equal('v21' in broken, false, 'a block nobody could read is not passed on raw');

  assert.equal(V21.scanWithBoard(null, true, NOW), null, 'no scan stays no scan');
});

// ── who sees what ───────────────────────────────────────────────────────────

test('a member sees the whole board', () => {
  const { board } = boardAt(NOW);
  assert.deepEqual(Access.v21BoardFor(true, board), board);
});

test('a visitor sees the first rows in full and the rest as a market and nothing else', () => {
  const { board } = boardAt(NOW);
  const seen = Access.v21BoardFor(false, board);

  // The sample is the first rows of the board, the same for every visitor.
  assert.deepEqual(seen.rows[0], { ...rowOf(board, 'BTCUSDT'), teaser: true });
  assert.deepEqual(seen.rows[1], { ...rowOf(board, 'ETHUSDT'), teaser: true });
  // The third row was not read. It carries no call, so it is shown as it is
  // and is not counted as part of the sample.
  assert.deepEqual(seen.rows[2], rowOf(board, 'SOLUSDT'));

  const locked = seen.rows.filter((r) => r.locked === true);
  assert.equal(locked.length, 22);
  for (const row of locked) {
    assert.deepEqual(Object.keys(row), ['symbol', 'base', 'tier', 'state', 'locked']);
    assert.equal(row.state, 'read');
  }
  assert.deepEqual(rowOf(seen, 'ARBUSDT'),
    { symbol: 'ARBUSDT', base: 'ARB', tier: 'crypto', state: 'read', locked: true });
  // An unread row past the sample says why it was not read: that is no call.
  assert.deepEqual(rowOf(seen, 'DOTUSDT'), rowOf(board, 'DOTUSDT'));

  assert.deepEqual(seen.teaser,
    { shown: 2, locked: 22, of: Access.TEASER_COUNT, join: Access.JOIN_HREF });
  assert.equal(seen.calls_locked, true);
  assert.equal(seen.calls_note, Access.V21_LOCK_NOTE);
  // The frame stays: which close, how many were read, and the rules.
  assert.equal(seen.as_of_ms, board.as_of_ms);
  assert.deepEqual(seen.counts, board.counts);
  assert.deepEqual(seen.recipe, board.recipe);
  assert.equal(seen.state, 'read');
});

test('a locked row names no side, level, trend or window, anywhere in it', () => {
  const { board } = boardAt(NOW);
  const seen = Access.v21BoardFor(false, board);
  const full = rowOf(board, 'ARBUSDT');
  const text = JSON.stringify(rowOf(seen, 'ARBUSDT'));
  for (const key of ['side', 'prev_side', 'close', 'atr', 'ut_trail', 'trend', 'trend_multiplier',
    'stop_ref', 'take_profit_ref', 'entry_state', 'entry_open_until_ms', 'acted_side']) {
    assert.equal(text.includes(`"${key}"`), false, key);
  }
  for (const value of [full.close, full.stop_ref, full.take_profit_ref, full.ut_trail]) {
    assert.equal(text.includes(value), false, `the level ${value}`);
  }
});

test('a visitor\'s board is built from lists, so nothing a board gains later rides along', () => {
  // The reader strips what it does not list before this module sees a board.
  // This module does not lean on that: handed more, it still passes on only
  // what it lists.
  const { board } = boardAt(NOW);
  const odd = structuredClone(board);
  odd.account = { equity: '140.5' };
  for (const symbol of ['SOLUSDT', 'DOTUSDT']) {      // unread: one inside the sample, one past it
    Object.assign(rowOf(odd, symbol), { side: 'long', close: '7.01', entry_state: 'entry_open' });
  }
  odd.rows.push('ZZZUSDT long from 1.25');           // two rows that are not rows
  odd.rows.push(null);
  const seen = Access.v21BoardFor(false, odd);

  assert.equal('account' in seen, false, 'a frame key that is not on the list');
  for (const symbol of ['SOLUSDT', 'DOTUSDT']) {
    assert.deepEqual(rowOf(seen, symbol), rowOf(board, symbol), `${symbol} keeps its reason and nothing else`);
  }
  assert.deepEqual(seen.rows.slice(-2), [{ locked: true }, { locked: true }]);
  assert.equal(JSON.stringify(seen).includes('1.25'), false, 'what a row that is not a row said');
  assert.deepEqual(seen.teaser,
    { shown: 2, locked: 24, of: Access.TEASER_COUNT, join: Access.JOIN_HREF });
  // A member is handed the board as it came.
  assert.equal(Access.v21BoardFor(true, odd), odd);
});

test('only the viewer check\'s own yes opens the board', () => {
  const { board } = boardAt(NOW);
  for (const habit of [{ user: { id: 1 } }, 1, 'true', {}, [], undefined, null]) {
    const seen = Access.v21BoardFor(habit, board);
    assert.equal(seen.calls_locked, true);
    assert.equal(rowOf(seen, 'ARBUSDT').locked, true);
  }
});

test('the note on a locked v2.1 row promises nothing the ledger does not keep', () => {
  // The confluence note says a call is published once it resolves. A v2.1
  // signal is not written to the outcome ledger, so that sentence would be a
  // promise nobody keeps.
  assert.equal(/resolve/i.test(Access.V21_LOCK_NOTE), false);
  assert.match(Access.V21_LOCK_NOTE, /signed-in members/);
  assert.notEqual(Access.V21_LOCK_NOTE, Access.LOCK_NOTE);
});

test('a board with fewer rows than the sample locks nothing and says so', () => {
  const block = pushed();
  block.rows = block.rows.slice(0, 2);
  const { board } = V21.readBoard({ v21: block }, true, NOW);
  const seen = Access.v21BoardFor(false, board);
  assert.deepEqual(seen.teaser, { shown: 2, locked: 0, of: Access.TEASER_COUNT, join: Access.JOIN_HREF });
  assert.equal(seen.rows.every((r) => r.teaser === true), true);
});

test('nothing to shape is passed back as it came', () => {
  for (const nothing of [null, undefined, 'board', 7]) {
    assert.equal(Access.v21BoardFor(false, nothing), nothing);
  }
});

test('the scan payload\'s board is locked for a visitor by the scan\'s own access reading', () => {
  const scan = V21.scanWithBoard({ entry_cards: [], v21: pushed() }, true, NOW);
  const member = Access.scanCallsFor(true, scan);
  assert.equal(member, scan);
  const visitor = Access.scanCallsFor(false, scan);
  assert.equal(visitor.v21.calls_locked, true);
  assert.equal(rowOf(visitor.v21, 'ARBUSDT').locked, true);
  assert.equal(rowOf(visitor.v21, 'BTCUSDT').teaser, true);
  assert.equal(visitor.v21_state, 'read');
  assert.equal(rowOf(scan.v21, 'ARBUSDT').side, 'long', 'the member\'s scan is not changed');
});

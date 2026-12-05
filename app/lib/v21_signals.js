'use strict';
/**
 * The v2.1 signal board, as the website reads it.
 *
 * The bot's signal feed (bot/core/v21/feed.py) reads public candles once per
 * closed 15m candle, makes one snapshot, and pushes it on the scan sync (the
 * `v21` block of POST /api/bot/sync/scan). This module is the one reader of
 * that block. Every route and every page asks it, so there is one answer to
 * "is there a reading", "is it the current one" and "is this entry open".
 *
 * FOUR STATES, and none of them is a board of blanks.
 *
 *   read        a reading, and it is the current one
 *   stale       a reading; the 15m closes after it have not been read
 *   absent      the saved scan was read and holds no v2.1 block
 *   unreadable  the saved scan could not be read and no block arrived since,
 *               or the block is not one this build can read
 *
 * NOT AN ECHO. The block's shape is defined in the bot, and a route that
 * republished whatever arrived could not be audited by reading it. The lists
 * below are what is republished; a key the bot adds later stays off the
 * website until it is added here. tests/test_v21_website_contract.py holds
 * the lists to the bot's own.
 *
 * THREE QUESTIONS ARE ASKED WITH A CLOCK, and the answer depends on whose.
 * `isCurrentAt`, `entryStateAt` and `waitsForNextBar` are this runtime's copy
 * of the three readers at the end of bot/core/v21/snapshot.py. The copy is
 * held to the original by a table of the bot's answers
 * (app/test/fixtures/v21_snapshot.json, `judgements`), so a Telegram card and
 * a page cannot disagree about whether an entry is open.
 *
 * SIGNALS ONLY. A row is a side, prices, a ratio and times. There is no size,
 * no order and no account on it, and nothing here places anything.
 *
 * Who sees which rows is lib/signal_access.js (`v21BoardFor`).
 */

// The keys the bot's snapshot publishes (bot/core/v21/snapshot.py), in its
// order. Each list is written once, as `const NAME = [ ... ];`: the contract
// test reads them from this file.
const READ_ROW_KEYS = [
  'symbol', 'base', 'tier', 'state',
  'side', 'prev_side', 'bar_ts',
  'close', 'atr', 'atr_pct', 'ut_trail',
  'trend', 'trend_multiplier',
  'stop_ref', 'take_profit_ref',
  'flip_first_close_ms', 'flip_age_floor',
  'entry_rule', 'entry_open_until_ms',
  'acted_side',
];
const UNREAD_ROW_KEYS = ['symbol', 'base', 'tier', 'state', 'reason', 'detail'];
const BLOCK_KEYS = [
  'v', 'strategy', 'now_ms', 'as_of_ms', 'fresh_until_ms', 'rows', 'counts', 'recipe',
];
const RECIPE_KEYS = [
  'name', 'signal', 'check_minutes', 'crypto', 'non_crypto', 'trend',
  'stop_atr_mult', 'tp_atr_mult', 'tp_fraction', 'stale_flip_max_age_minutes',
  'labels', 'lines',
];

// What this module adds to a read row: its answers to the two per-row
// questions, at the time the board was served.
const DERIVED_ROW_KEYS = ['entry_state', 'waits_next_bar'];

/** The snapshot schema this build reads. Another one is unreadable here, not empty. */
const SCHEMA_VERSION = 1;

const STATE_READ = 'read';
const STATE_UNREAD = 'unread';
const SIDES = ['long', 'short'];

/**
 * How far ahead of this server's clock a held reading may be stamped and
 * still be believed when a later push is compared with it. Two servers'
 * clocks differ by seconds; a reading stamped hours ahead came from a clock
 * that was wrong, and must not hold every later reading out.
 */
const CLOCK_TOLERANCE_MS = 5 * 60 * 1000;

const isObject = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
// A time on the wire is a whole number of milliseconds. `true`, a word and a
// fraction are not times, as in the bot's own readers.
const isTime = (v) => Number.isSafeInteger(v);

/** Whether `block` is still the current reading at `nowMs`: through its deadline, not after. */
function isCurrentAt(block, nowMs) {
  const until = isObject(block) ? block.fresh_until_ms : undefined;
  return isTime(until) && nowMs <= until;
}

/**
 * Whether the row's flip is an entry at `nowMs`. `null` when the row cannot
 * say: an unread row, an entry rule this build does not know, a deadline that
 * is not a time. Unreadable is never "open".
 */
function entryStateAt(row, nowMs) {
  if (!isObject(row) || row.state !== STATE_READ) return null;
  if (row.entry_rule === 'non_crypto_close_only') return 'close_only_non_crypto';
  if (row.entry_rule === 'age_unknown') return 'entry_open_age_unknown';
  if (row.entry_rule !== 'window') return null;
  if (!isTime(row.entry_open_until_ms)) return null;
  return nowMs <= row.entry_open_until_ms ? 'entry_open' : 'close_only_stale_flip';
}

/**
 * Whether the side changed and live has not acted on it: live acts on one
 * flip per signal bar. True only for a read row whose flip record holds the
 * other side.
 */
function waitsForNextBar(row) {
  if (!isObject(row) || row.state !== STATE_READ) return false;
  return SIDES.includes(row.side) && SIDES.includes(row.acted_side)
    && row.acted_side !== row.side;
}

function pick(source, keys) {
  const out = {};
  for (const k of keys) {
    if (Object.prototype.hasOwnProperty.call(source, k)) out[k] = source[k];
  }
  return out;
}

/**
 * The board made from a pushed block, or `null` when the block is not one
 * this build can read. All or nothing: a block with one row nobody can place
 * is not half a board.
 */
function boardOf(block, nowMs) {
  if (!isObject(block) || block.v !== SCHEMA_VERSION) return null;
  if (!Array.isArray(block.rows) || !isTime(block.as_of_ms) || !isObject(block.recipe)) return null;
  const seen = new Set();
  const rows = [];
  for (const row of block.rows) {
    if (!isObject(row) || typeof row.symbol !== 'string' || !row.symbol) return null;
    if (seen.has(row.symbol)) return null;
    seen.add(row.symbol);
    if (row.state === STATE_READ) {
      const kept = pick(row, READ_ROW_KEYS);
      kept.entry_state = entryStateAt(row, nowMs);
      kept.waits_next_bar = waitsForNextBar(row);
      rows.push(kept);
    } else if (row.state === STATE_UNREAD) {
      rows.push(pick(row, UNREAD_ROW_KEYS));
    } else {
      return null;
    }
  }
  const read = rows.filter((r) => r.state === STATE_READ).length;
  return {
    ...pick(block, BLOCK_KEYS),
    rows,
    // Counted from the rows that are on the board, not carried over.
    counts: { symbols: rows.length, read, unread: rows.length - read },
    recipe: pick(block.recipe, RECIPE_KEYS),
    state: isCurrentAt(block, nowMs) ? 'read' : 'stale',
    served_at_ms: nowMs,
  };
}

/**
 * The board this website can show at `nowMs`: `{state, board}`.
 *
 * `scan` is the scan this process holds and `savedRead` whether it has read
 * the saved scan row (only `true` counts). A block held in memory is the
 * reading whether or not the row was read: it arrived after the row was
 * written. With no block, a row that was read says there is none, and a row
 * that was not says nothing.
 */
function readBoard(scan, savedRead, nowMs) {
  const block = isObject(scan) ? scan.v21 : undefined;
  if (block === undefined || block === null) {
    return { state: savedRead === true ? 'absent' : 'unreadable', board: null };
  }
  const board = boardOf(block, nowMs);
  if (!board) return { state: 'unreadable', board: null };
  return { state: board.state, board };
}

/**
 * `scan` for a response: the pushed block replaced by the board made from it,
 * or left out, and `v21_state` saying which of the four states it is in. The
 * held scan is not changed.
 */
function scanWithBoard(scan, savedRead, nowMs) {
  if (!isObject(scan)) return scan;
  const reading = readBoard(scan, savedRead, nowMs);
  const out = { ...scan };
  delete out.v21;
  if (reading.board) out.v21 = reading.board;
  out.v21_state = reading.state;
  return out;
}

/**
 * Which block to keep when `incoming` arrives and `held` is the one in hand.
 *
 * A push that carries no block keeps the held one. Otherwise the incoming
 * block is kept, unless the held one is provably the newer reading: both say
 * when they were made, the held one later, and the held one's clock is not
 * ahead of this server's by more than the tolerance. A push is retried for
 * tens of seconds, and a retry that lands after the next reading must not
 * put the older board back.
 */
function newestBlock(incoming, held, nowMs) {
  const kept = isObject(held) ? held : null;
  if (!isObject(incoming)) return kept;
  if (kept && isTime(kept.now_ms) && isTime(incoming.now_ms)
      && incoming.now_ms < kept.now_ms
      && kept.now_ms <= nowMs + CLOCK_TOLERANCE_MS) {
    return kept;
  }
  return incoming;
}

/**
 * The board's own name for the market a person typed (`btc`, `BTC/USDT`,
 * `BTCUSDT`), or `null`. The answer is always one of the board's symbols, so
 * what was typed never reaches a response. The same reading as the Telegram
 * card's (`cards.resolve_symbol`).
 */
function resolveSymbol(board, text) {
  if (!isObject(board) || !Array.isArray(board.rows) || typeof text !== 'string') return null;
  const name = text.trim().toUpperCase().replace(/^\$+/, '').split(':')[0]
    .replace(/\//g, '').replace(/-/g, '');
  if (!name) return null;
  for (const candidate of [name, `${name}USDT`]) {
    if (board.rows.some((r) => r.symbol === candidate)) return candidate;
  }
  return null;
}

/**
 * The reading for a request, from the scan the sync route holds. Lazy
 * require: routes/sync.js owns the scan and requires the database layer.
 */
async function currentBoard(nowMs) {
  const held = await require('../routes/sync').scanReading();
  return readBoard(held.scan, held.saved_read, nowMs);
}

module.exports = {
  READ_ROW_KEYS, UNREAD_ROW_KEYS, BLOCK_KEYS, RECIPE_KEYS, DERIVED_ROW_KEYS,
  SCHEMA_VERSION, CLOCK_TOLERANCE_MS,
  isCurrentAt, entryStateAt, waitsForNextBar,
  readBoard, scanWithBoard, newestBlock, resolveSymbol, currentBoard,
};

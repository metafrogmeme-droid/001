'use strict';
/**
 * The v2.1 90m reading, as the website holds and reads it.
 *
 * The bot's 90m feed (bot/core/v21_90m/feed.py) reads public candles once per
 * closed 15m candle, makes one snapshot, and pushes it to
 * POST /api/bot/sync/v21-90m (bot/utils/website_sync.py, `sync_v21_90m`).
 * This module holds the newest block and is its one reader: every 90m door
 * (routes/v21_90m.js) asks it, so there is one answer to "is there a
 * reading", "is it the current one" and "is this flip still fresh".
 *
 * HELD IN MEMORY ONLY. A website restart has no 90m reading until the next
 * push, at most one 15m close later, and says so ("absent"), never a board
 * of blanks.
 *
 * FOUR STATES:
 *
 *   read        a reading, and it is the current one
 *   stale       a reading; the 15m closes after it have not arrived
 *   absent      no reading has arrived since this process started
 *   unreadable  the newest block is not one this build can read
 *
 * NOT AN ECHO. The block's shape is the bot's (bot/core/v21_90m/snapshot.py
 * and stats.py). The lists below are what is republished; a key the bot adds
 * later stays off the website until it is added here.
 * tests/test_v21_90m_website_contract.py holds the lists to the bot's own.
 *
 * ALL OR NOTHING FOR THE ROWS; ONE PART AT A TIME FOR THE REST. A row nobody
 * can place makes the block unreadable, as for the 4h board. A chart that is
 * not the snapshot's is left out and its row stays; a record that is not the
 * stats reader's is said to be unreadable and the board stays. One dead part
 * does not blank the others, and none is shown as something it is not.
 *
 * NO PRICES. The rows carry sides, states and times; the chart is in R units
 * around the latest close. Nothing here places anything.
 */

// The keys the bot's snapshot publishes, in its order. Each list is written
// once, as `const NAME = [ ... ];`: the contract test reads them from here.
const READ_ROW_KEYS = [
  'symbol', 'base', 'state',
  'ut_side', 'side', 'signal_state', 'pending',
  'bar_ts', 'bar_closed',
  'flip_at_ms', 'first_seen_ms', 'fresh_until_ms', 'since_ms',
  'trend', 'trend_multiplier',
  'slope', 'gate_holds',
];
const UNREAD_ROW_KEYS = ['symbol', 'base', 'state', 'reason', 'detail'];
const BLOCK_KEYS = [
  'v', 'strategy', 'now_ms', 'as_of_ms', 'fresh_until_ms', 'rows', 'counts', 'recipe', 'charts',
  'record',
];
const CHART_KEYS = ['unit', 'bars_r', 'closed', 'trail_r'];
const RECORD_KEYS = ['status', 'reason', 'as_of_ms', 'sleeve', 'differences', 'windows', 'shown'];
const WINDOW_KEYS = [
  'id', 'label', 'from_ms', 'to_ms', 'basis', 'closed_trades', 'profit_factor',
  'net_return_pct', 'max_drawdown_pct', 'verdict', 'source',
];
const RECIPE_KEYS = [
  'name', 'signal', 'bar_minutes', 'check_minutes', 'window_quarters', 'symbols', 'trend',
  'chop_gate', 'stop_atr_mult', 'tp_atr_mult', 'tp_fraction', 'tp_r',
  'stale_flip_max_age_minutes', 'replay_checks', 'live_since_ms', 'labels', 'lines',
];
const SIGNAL_STATES = ['fresh', 'stale', 'held_by_chop_gate', 'waits_next_bar'];
const RECORD_STATUSES = ['pending', 'unreadable', 'stale', 'read'];

/** What this module adds to a read row: its state for a reader at the time it was served. */
const DERIVED_ROW_KEYS = ['state_now'];
// The parts of the block the board carries as they came, after the checks below.
const FRAME_KEYS = ['v', 'strategy', 'now_ms', 'as_of_ms', 'fresh_until_ms'];

const SCHEMA_VERSION = 1;
const STATE_READ = 'read';
const STATE_UNREAD = 'unread';
const FRESH = 'fresh';
const STALE = 'stale';

/** How far ahead of this server's clock a held reading may be stamped (see v21_signals.js). */
const CLOCK_TOLERANCE_MS = 5 * 60 * 1000;

/** A number as the snapshot writes one in R: plain decimal text, four places. */
const R_TEXT = /^-?\d+\.\d{4}$/;

const isObject = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
const isTime = (v) => Number.isSafeInteger(v);

function pick(source, keys) {
  const out = {};
  for (const k of keys) {
    if (Object.prototype.hasOwnProperty.call(source, k)) out[k] = source[k];
  }
  return out;
}

/** Whether `block` is still the current reading at `nowMs`: through its deadline, not after. */
function isCurrentAt(block, nowMs) {
  const until = isObject(block) ? block.fresh_until_ms : undefined;
  return isTime(until) && nowMs <= until;
}

/**
 * The row's signal state for a reader at `nowMs`: a fresh flip turns stale
 * after its window. `null` when the row cannot say: an unread row, a state
 * this build does not know, a fresh row whose deadline is not a time.
 * Unreadable is never "fresh". The website's copy of `row_state_at`.
 */
function rowStateAt(row, nowMs) {
  if (!isObject(row) || row.state !== STATE_READ) return null;
  const state = row.signal_state;
  if (typeof state !== 'string' || !SIGNAL_STATES.includes(state)) return null;
  if (state !== FRESH) return state;
  if (!isTime(row.fresh_until_ms)) return null;
  return nowMs <= row.fresh_until_ms ? FRESH : STALE;
}

function chartOf(raw) {
  if (!isObject(raw) || raw.unit !== 'R') return null;
  const bars = raw.bars_r;
  const closed = raw.closed;
  const trail = raw.trail_r;
  if (!Array.isArray(bars) || !Array.isArray(closed) || !Array.isArray(trail)) return null;
  if (!bars.length || closed.length !== bars.length || trail.length !== bars.length) return null;
  for (let i = 0; i < bars.length; i += 1) {
    const bar = bars[i];
    if (!Array.isArray(bar) || bar.length !== 5 || !isTime(bar[0])) return null;
    if (!bar.slice(1).every((v) => typeof v === 'string' && R_TEXT.test(v))) return null;
    if (typeof closed[i] !== 'boolean') return null;
    if (trail[i] !== null && !(typeof trail[i] === 'string' && R_TEXT.test(trail[i]))) return null;
  }
  return pick(raw, CHART_KEYS);
}

function unreadableRecord() {
  return { status: 'unreadable', reason: 'record_shape', as_of_ms: null, sleeve: null,
    differences: [], windows: [], shown: [] };
}

/**
 * The shadow record as the stats reader (bot/core/v21_90m/stats.py) makes it,
 * or the unreadable record. Figures only on a record that was read, and then
 * two windows shown side by side, each one on the record: a record that
 * shows one window is the favourable-only rendering the contract forbids.
 */
function recordOf(raw) {
  if (!isObject(raw) || !RECORD_STATUSES.includes(raw.status)) return unreadableRecord();
  const { windows, shown, differences } = raw;
  if (!Array.isArray(windows) || !Array.isArray(shown) || !Array.isArray(differences)) {
    return unreadableRecord();
  }
  if (!differences.every((d) => typeof d === 'string')) return unreadableRecord();
  if (!windows.every((w) => isObject(w) && typeof w.id === 'string' && w.id)) return unreadableRecord();
  const ids = windows.map((w) => w.id);
  if (new Set(ids).size !== ids.length) return unreadableRecord();
  if (raw.status === 'read') {
    if (shown.length !== 2 || new Set(shown).size !== 2) return unreadableRecord();
    if (!shown.every((id) => ids.includes(id))) return unreadableRecord();
  } else if (windows.length || shown.length) {
    return unreadableRecord();
  }
  return { ...pick(raw, RECORD_KEYS), windows: windows.map((w) => pick(w, WINDOW_KEYS)) };
}

/**
 * The board and the charts made from a pushed block, or `null` when the
 * block is not one this build can read. The board carries no chart and no
 * record: each has its own door.
 */
function readingOf(block, nowMs) {
  if (!isObject(block) || block.v !== SCHEMA_VERSION) return null;
  if (!Array.isArray(block.rows) || !isTime(block.as_of_ms) || !isObject(block.recipe)) return null;
  const seen = new Set();
  const rows = [];
  for (const row of block.rows) {
    if (!isObject(row) || typeof row.symbol !== 'string' || !row.symbol) return null;
    if (seen.has(row.symbol)) return null;
    seen.add(row.symbol);
    if (row.state === STATE_READ) {
      rows.push({ ...pick(row, READ_ROW_KEYS), state_now: rowStateAt(row, nowMs) });
    } else if (row.state === STATE_UNREAD) {
      rows.push(pick(row, UNREAD_ROW_KEYS));
    } else {
      return null;
    }
  }
  const readSymbols = new Set(rows.filter((r) => r.state === STATE_READ).map((r) => r.symbol));
  const charts = {};
  if (isObject(block.charts)) {
    for (const [symbol, raw] of Object.entries(block.charts)) {
      if (!readSymbols.has(symbol)) continue;
      const chart = chartOf(raw);
      if (chart) charts[symbol] = chart;
    }
  }
  const board = {
    ...pick(block, FRAME_KEYS),
    rows,
    // Counted from the rows that are on the board, not carried over.
    counts: { symbols: rows.length, read: readSymbols.size, unread: rows.length - readSymbols.size },
    recipe: pick(block.recipe, RECIPE_KEYS),
    record: recordOf(block.record),
    state: isCurrentAt(block, nowMs) ? 'read' : 'stale',
    served_at_ms: nowMs,
  };
  return { board, charts };
}

/**
 * Which block to keep when `incoming` arrives and `held` is in hand: the
 * incoming one, unless the held one is provably the newer reading and its
 * clock is not ahead of this server's by more than the tolerance. The same
 * rule as the 4h board's (lib/v21_signals.js `newestBlock`).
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
 * The board's own name for the market a person typed (`sol`, `SOL/USDT`,
 * `SOLUSDT`), or `null`. The answer is always one of the board's symbols, so
 * what was typed never reaches a response.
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

// The newest block this process was handed, as it came. Read only through
// `current`, which checks it on every read.
let held = null;

/** Keep `block` if it is the newest reading. True when it was kept. */
function ingest(block, nowMs) {
  const kept = newestBlock(block, held, nowMs);
  held = kept;
  return kept === block;
}

/** The reading at `nowMs`: `{state, board, charts}`, board and charts `null` unless read or stale. */
function current(nowMs) {
  if (held === null) return { state: 'absent', board: null, charts: null };
  const made = readingOf(held, nowMs);
  if (!made) return { state: 'unreadable', board: null, charts: null };
  return { state: made.board.state, board: made.board, charts: made.charts };
}

module.exports = {
  READ_ROW_KEYS, UNREAD_ROW_KEYS, BLOCK_KEYS, CHART_KEYS, RECORD_KEYS, WINDOW_KEYS, RECIPE_KEYS,
  SIGNAL_STATES, RECORD_STATUSES, DERIVED_ROW_KEYS, SCHEMA_VERSION, CLOCK_TOLERANCE_MS,
  isCurrentAt, rowStateAt, readingOf, newestBlock, resolveSymbol, ingest, current,
};

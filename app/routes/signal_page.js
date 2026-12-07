/**
 * One signal's thesis and its counter-case.
 *
 * Public, like the stream. The stored column is the model's reasoning with
 * the provenance tag the bot stamps in front of it, and the counter-case is
 * the "Against:" the thesis prompt asks the model to write last. Both are
 * read through ThesisModel, the same split the cards use
 * (bot/formatters/thesis_text.py). This route does not invent either sentence.
 *
 * The id is a query parameter. A slash in a path segment does not survive a
 * hop, and a signal id is allowed to carry one.
 *
 * A live call's side and thesis are a member's: a visitor reads which market
 * it is on, and the rest once it resolves (lib/signal_access.js).
 *
 * GET /v21?symbol= is one market of the live v2.1 board (lib/v21_signals.js).
 * The market is a query parameter for the same reason the id is. It is a
 * single-call door, so it is a member's, including for a market a visitor
 * sees in the board's sample. A v2.1 signal is not written to the outcome
 * ledger, so there is no resolved form of it to publish later.
 */

'use strict';

const express = require('express');
const { pool } = require('../db');
const { storedThesis } = require('../public/js/thesis-model');
const {
  signedIn, signalResolved, LOCK_NOTE, V21_LOCK_NOTE, JOIN_HREF, viewerCacheControl,
} = require('../lib/signal_access');
const V21 = require('../lib/v21_signals');
const { withLiveExecution } = require('../lib/v21_live_note');

// Identifies, never refuses. Lazy, as routes/sync.js requires it.
const optionalAuth = (req, res, next) => require('../auth').optionalAuth(req, res, next);

const router = express.Router();

// The column is VARCHAR(128). A longer id cannot be that row, and trimming
// it to 128 would show a different signal.
const KEY_MAX = 128;

function requestedKey(query) {
  if (!query || typeof query !== 'object' || !Object.prototype.hasOwnProperty.call(query, 'key')) {
    return { status: 400, error: 'signal_key_required' };
  }
  const raw = query.key;
  if (Array.isArray(raw) || raw == null) return { status: 400, error: 'signal_key_required' };
  const key = String(raw).trim();
  if (!key) return { status: 400, error: 'signal_key_required' };
  if (key.length > KEY_MAX) return { status: 404, error: 'signal_not_found' };
  return { key };
}

// GET /api/signal?key=
router.get('/', optionalAuth, async (req, res) => {
  const asked = requestedKey(req.query);
  if (!asked.key) return res.status(asked.status).json({ error: asked.error });
  try {
    const [rows] = await pool.execute(
      'SELECT signal_key, symbol, direction, thesis, status FROM signals WHERE signal_key = ?',
      [asked.key]
    );
    const row = rows && rows[0];
    if (!row) return res.status(404).json({ error: 'signal_not_found' });
    viewerCacheControl(res, 0);
    // Resolved by its word alone: this read selects no outcome, and a row
    // whose word this build does not know stays a member's.
    if (!signedIn(req) && !signalResolved({ status: row.status })) {
      return res.json({
        signal_key: row.signal_key,
        symbol: row.symbol == null ? null : String(row.symbol),
        locked: true,
        note: LOCK_NOTE,
      });
    }
    const read = storedThesis(row.thesis);
    // Allowlist. Prices, R, the seal and the outcome are other sentences.
    // A signal's pnl is not on this payload.
    res.json({
      signal_key: row.signal_key,
      symbol: row.symbol == null ? null : String(row.symbol),
      direction: row.direction == null ? null : String(row.direction),
      thesis: read.thesis,
      counter_case: read.counter_case,
    });
  } catch (err) {
    // The class, never the message: a driver detail is not a sentence for
    // the page, and the page does not read this log.
    console.error('Signal page error:', err && err.name ? err.name : 'Error');
    res.status(503).json({ error: 'signal_unavailable' });
  }
});

// No recipe symbol is this long. The text is only ever compared with the
// board's own names, and never sent back.
const SYMBOL_MAX = 40;

function requestedSymbol(query) {
  if (!query || typeof query !== 'object' || !Object.prototype.hasOwnProperty.call(query, 'symbol')) {
    return null;
  }
  const raw = query.symbol;
  if (typeof raw !== 'string') return null;
  const text = raw.trim();
  return text ? text.slice(0, SYMBOL_MAX) : null;
}

// GET /api/signal/v21?symbol=
router.get('/v21', optionalAuth, async (req, res) => {
  const asked = requestedSymbol(req.query);
  if (!asked) return res.status(400).json({ error: 'symbol_required' });
  try {
    const reading = await V21.currentBoard(Date.now());
    if (reading.state === 'unreadable') return res.status(503).json({ error: 'v21_unavailable' });
    viewerCacheControl(res, 0);
    // No reading is not "no such market": there is no board to look it up on.
    if (reading.state === 'absent') return res.json({ state: 'absent', row: null });
    const board = reading.board;
    const symbol = V21.resolveSymbol(board, asked);
    if (!symbol) {
      // The markets the recipe reads are public; what was typed is not echoed.
      return res.status(404).json({
        error: 'v21_symbol_unknown',
        reads: board.rows.map((r) => (typeof r.base === 'string' ? r.base : r.symbol)),
      });
    }
    const row = board.rows.find((r) => r.symbol === symbol);
    if (!signedIn(req)) {
      return res.json({
        symbol,
        base: typeof row.base === 'string' ? row.base : null,
        locked: true,
        note: V21_LOCK_NOTE,
        join: JOIN_HREF,
      });
    }
    // The card draws the recipe block too, so it carries the same note
    // beside the recipe (lib/v21_live_note.js). A locked answer draws none.
    res.json(withLiveExecution({
      state: board.state,
      symbol,
      as_of_ms: board.as_of_ms,
      fresh_until_ms: board.fresh_until_ms,
      served_at_ms: board.served_at_ms,
      row,
      recipe: board.recipe,
    }));
  } catch (err) {
    console.error('v2.1 signal page error:', err && err.name ? err.name : 'Error');
    res.status(503).json({ error: 'v21_unavailable' });
  }
});

module.exports = router;
module.exports.requestedKey = requestedKey;
module.exports.requestedSymbol = requestedSymbol;

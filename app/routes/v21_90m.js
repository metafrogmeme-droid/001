'use strict';
/**
 * The v2.1 90m view: read-only doors to the live strategy's 90m signal.
 *
 *   GET /api/v21-90m/board            the board. A member sees every row; a
 *                                     visitor sees the sample, as on the 4h
 *                                     board (lib/signal_access.js v21BoardFor).
 *   GET /api/v21-90m/symbol?symbol=   one market: its row, its chart in R, the
 *                                     shadow record and the recipe. A member's.
 *   GET /api/v21-90m/stats            the shadow record, as the bot read it.
 *   GET /api/v21-90m/recipe           the recipe the bot pushed.
 *
 * BEHIND V21_90M_VIEW_ENABLED (lib/v21_90m_flag.js). Off, every door answers
 * 404 "The 90m view is not on yet." to everyone but the operator, who gets
 * the view with `admin_preview` and the banner. The flag is asked through
 * flag_on_for (lib/admin_preview.js), whose operator check is the database's.
 *
 * READ ONLY. GET and HEAD; anything else is 405, whatever the flag says. No
 * door takes a side, a size or an account from the caller, and none answers
 * with an order: these are the strategy's signals, not an account's trades.
 * The reading is what the bot pushed (lib/v21_90m_board.js); nothing here
 * asks a market or the bot.
 *
 * Every answer depends on the viewer (member or visitor, operator or not), so
 * every answer is `private, max-age=0` and varies on the credential.
 */

const express = require('express');
const { optionalAuth } = require('../auth');
const { rateLimit, ipKey } = require('../lib/rate_limit');
const { BANNER, flag_on_for, publicOn } = require('../lib/admin_preview');
const Flag = require('../lib/v21_90m_flag');
const Board = require('../lib/v21_90m_board');
const {
  signedIn, v21BoardFor, viewerCacheControl, V21_LOCK_NOTE, JOIN_HREF,
} = require('../lib/signal_access');

const router = express.Router();
router.use(rateLimit({ name: 'v21_90m', windowMs: 60000, max: 30, key: ipKey }));
router.use(optionalAuth);

router.use(function readOnly(req, res, next) {
  if (req.method === 'GET' || req.method === 'HEAD') return next();
  res.set('Allow', 'GET, HEAD');
  return res.status(405).json({ error: 'method_not_allowed' });
});

router.use(async function viewFlag(req, res, next) {
  viewerCacheControl(res, 0);
  let on = false;
  try {
    on = (await flag_on_for(req, Flag.FLAG)) === true;
  } catch (e) {
    on = false;
  }
  if (!on) return res.status(404).json({ code: Flag.OFF_CODE, note: Flag.OFF_NOTE });
  req.v21_90m_preview = publicOn(Flag.FLAG) !== true;
  return next();
});

/** The answer, with the banner when it is shown only because the caller is the operator. */
function framed(req, body) {
  return req.v21_90m_preview === true ? { ...body, admin_preview: true, banner: BANNER } : body;
}

/**
 * The held reading for one door. Unreadable is a 503 with the door's code;
 * no reading yet is a 200 that says so with `absent` and no numbers; a fault
 * is a 503 whose log names the class, never the message.
 */
function serve(req, res, door, absent, build) {
  try {
    const reading = Board.current(Date.now());
    if (reading.state === 'unreadable') return res.status(503).json({ error: 'v21_90m_unavailable' });
    if (reading.state === 'absent') return res.json(framed(req, { state: 'absent', ...absent }));
    return build(reading);
  } catch (err) {
    console.error(`v2.1 90m ${door} error:`, err && err.name ? err.name : 'Error');
    return res.status(503).json({ error: 'v21_90m_unavailable' });
  }
}

router.get('/board', (req, res) => serve(req, res, 'board', { v21_90m: null }, (reading) => {
  const { record, ...board } = reading.board;
  res.json(framed(req, { state: reading.state, v21_90m: v21BoardFor(signedIn(req), board) }));
}));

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

router.get('/symbol', (req, res) => {
  const asked = requestedSymbol(req.query);
  if (!asked) return res.status(400).json({ error: 'symbol_required' });
  return serve(req, res, 'symbol', { row: null }, (reading) => {
    const board = reading.board;
    const symbol = Board.resolveSymbol(board, asked);
    if (!symbol) {
      // The pairs the recipe reads are public; what was typed is not echoed.
      return res.status(404).json(framed(req, {
        error: 'v21_90m_symbol_unknown',
        reads: board.rows.map((r) => (typeof r.base === 'string' ? r.base : r.symbol)),
      }));
    }
    const row = board.rows.find((r) => r.symbol === symbol);
    if (!signedIn(req)) {
      return res.json(framed(req, {
        symbol,
        base: typeof row.base === 'string' ? row.base : null,
        locked: true,
        note: V21_LOCK_NOTE,
        join: JOIN_HREF,
      }));
    }
    return res.json(framed(req, {
      state: board.state,
      symbol,
      as_of_ms: board.as_of_ms,
      fresh_until_ms: board.fresh_until_ms,
      served_at_ms: board.served_at_ms,
      row,
      chart: Object.prototype.hasOwnProperty.call(reading.charts, symbol) ? reading.charts[symbol] : null,
      record: board.record,
      recipe: board.recipe,
    }));
  });
});

router.get('/stats', (req, res) => serve(req, res, 'stats', { record: null }, (reading) => {
  res.json(framed(req, { state: reading.state, as_of_ms: reading.board.as_of_ms, record: reading.board.record }));
}));

router.get('/recipe', (req, res) => serve(req, res, 'recipe', { recipe: null }, (reading) => {
  res.json(framed(req, { state: reading.state, as_of_ms: reading.board.as_of_ms, recipe: reading.board.recipe }));
}));

module.exports = router;

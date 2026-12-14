'use strict';
/**
 * The v2.1 90m doors' answers, made from one reading at one time, for tests
 * that draw them without a server.
 *
 * Each builder is the body routes/v21_90m.js sends: the reading goes through
 * the website's own reader (lib/v21_90m_board.js `readingOf`) and the board
 * through the same viewer cut the door uses (lib/signal_access.js
 * `v21BoardFor`). The shaping the door adds around them is copied here once.
 * app/test/v21_90m_view.test.js asks the real doors and holds these shapes to
 * theirs, so the view test and the dashboard smoke's fixture
 * (fixtures/dashboard_smoke_fixtures.js) draw what a browser would be sent.
 *
 * The reading is the bot's contract fixture (tests/fixtures/v21_90m/
 * web_snapshot.json, the one helpers/v21_90m_site.js pushes), and the default
 * time is that reading's own, so every answer is the same on every run.
 *
 * No side effects: requiring this sets no environment and starts nothing.
 */
const fs = require('node:fs');
const path = require('node:path');

const Board = require('../../lib/v21_90m_board');
const Flag = require('../../lib/v21_90m_flag');
const { v21BoardFor } = require('../../lib/signal_access');

const SNAPSHOT = JSON.parse(fs.readFileSync(
  path.join(__dirname, '..', '..', '..', 'tests', 'fixtures', 'v21_90m', 'web_snapshot.json'), 'utf8')).snapshot;

/** The reading's own time: the bot made it then, and its fresh flips are fresh then. */
const AT = SNAPSHOT.now_ms;

/** GET /board: the board a member (true) or a visitor (false) is sent, without its record. */
function boardAnswer(member, at = AT, block = SNAPSHOT) {
  const { board } = Board.readingOf(block, at);
  const { record, ...rest } = board;
  return { state: board.state, v21_90m: v21BoardFor(member, rest) };
}

/** GET /symbol?symbol=: one pair, as a member is sent it. */
function symbolAnswer(symbol, at = AT, block = SNAPSHOT) {
  const { board, charts } = Board.readingOf(block, at);
  return {
    state: board.state,
    symbol,
    as_of_ms: board.as_of_ms,
    fresh_until_ms: board.fresh_until_ms,
    served_at_ms: board.served_at_ms,
    row: board.rows.find((r) => r.symbol === symbol),
    chart: Object.prototype.hasOwnProperty.call(charts, symbol) ? charts[symbol] : null,
    record: board.record,
    recipe: board.recipe,
  };
}

/** GET /stats: the shadow record, as the bot read it. */
function statsAnswer(at = AT, block = SNAPSHOT) {
  const { board } = Board.readingOf(block, at);
  return { state: board.state, as_of_ms: board.as_of_ms, record: board.record };
}

/** Every door's answer while the view is off, to all but the operator. Sent with a 404. */
function offAnswer() {
  return { code: Flag.OFF_CODE, note: Flag.OFF_NOTE };
}

module.exports = { SNAPSHOT, AT, boardAnswer, symbolAnswer, statsAnswer, offAnswer };

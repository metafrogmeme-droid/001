'use strict';
/**
 * The website's "Scan now" board for the Limit Entry Scanner names the
 * markets its 4h trend filter passed over and why, and the markets whose 4h
 * trend could not be read, as the bot's own card does
 * (`bot/core/strategy_scan.py::render_text`). A board without them says
 * neither. A visitor's board is its frame alone (`lib/signal_access.js`), and
 * a market's 4h side is part of the reading, so a visitor sees neither.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const Scan = require(path.join(__dirname, '..', 'public', 'js', 'strategy-scan.js'));
const { strategyScanFor } = require('../lib/signal_access');

const CLASS = {
  name: 'crypto', leader: 'BTC', side: 'LONG', size_factor: 1, regime: 'BTC up on the day',
  board: [{ symbol: 'ETH', side: 'LONG', points: 85, out_of: 80, skip: null }],
  plan: { symbol: 'SOL', side: 'LONG', limit: 100, stop: 97, target: 105, points: 80, size_factor: 1 },
  reason: '',
  held_back: [{ symbol: 'ETH', why: 'its 4h trend is short' },
    { symbol: '<b>X</b>', why: 'its 4h trend names no side' }],
};
const BOARD = {
  preset: 'limit scanner', label: 'Limit Entry Scanner', command: '/limitscan',
  rule: 'limit_entry', bar_close: '20 Jan 10:00 UTC', places: false, rows: [],
  read: ['BTC', 'ETH', 'SOL', 'XRP'], classes: [CLASS],
  verdict: 'crypto: it would rest a buy limit on SOL at 100, stop 97, first target 105, '
    + 'after passing over ETH (its 4h trend is short).',
  unread: [], trend_unread: [{ symbol: 'XRP', why: 'TimeoutError' }],
};

test('each market the filter passed over is named with why, before the plan', () => {
  const html = Scan.boardHtml(BOARD);
  assert.ok(html.includes('Passed over ETH: its 4h trend is short'), html);
  assert.ok(html.includes('Passed over &lt;b&gt;X&lt;/b&gt;: its 4h trend names no side'), html);
  assert.ok(html.indexOf('Passed over ETH') < html.indexOf('Would rest a buy limit on <b>SOL</b>'));
});

test('markets whose 4h trend could not be read are listed apart', () => {
  assert.ok(Scan.boardHtml(BOARD).includes('4h trend unread, so not planned: XRP (TimeoutError).'));
});

test('a board without them says neither', () => {
  for (const [held, unread] of [[undefined, undefined], [[], []]]) {
    const html = Scan.boardHtml({ ...BOARD, trend_unread: unread,
      classes: [{ ...CLASS, held_back: held }] });
    assert.ok(!html.includes('Passed over') && !html.includes('4h trend unread'), html);
    assert.ok(html.includes('Would rest a buy limit on <b>SOL</b>'));
  }
});

test("a visitor's board carries neither", () => {
  const { board } = strategyScanFor(false, { public: true, board: BOARD });
  assert.equal(board.locked, true);
  assert.equal(Object.prototype.hasOwnProperty.call(board, 'classes'), false);
  assert.equal(Object.prototype.hasOwnProperty.call(board, 'trend_unread'), false);
  const html = Scan.boardHtml(board);
  assert.ok(!html.includes('Passed over') && !html.includes('4h trend'), html);
  // A member's is the whole board.
  assert.deepEqual(strategyScanFor(true, { board: BOARD }).board, BOARD);
});

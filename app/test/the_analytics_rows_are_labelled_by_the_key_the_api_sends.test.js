'use strict';
/**
 * BY PATTERN and BY SYMBOL printed "(none)" on every row, on the live site,
 * from the first version of the panel (64aa1a6f, 15 Jul 2026) to 13 Dec 2026.
 *
 * Nothing was missing. `lib/signal_analytics.js` (`_add`, `_finalise`) names
 * each group under `key` -- `{"key":"Double Top, Wyckoff Accumulation","n":134,
 * ...}` on /api/signals/analytics -- and the dashboard asked
 * `RCWinRate.buildRows` for `g.pattern` and `g.symbol`, which no row carries.
 * `classify` reads an absent label as "(none)", so every row said the signal
 * had no pattern.
 *
 * Each side had a test and neither could see the other:
 * `winrate_sample_floor.test.js` builds its rows by hand WITH a `pattern`
 * field, and `signal_analytics_absence.test.js` reads the API's rows by
 * `.key`. This file joins the two: the API's own output, handed to the
 * renderer under the key the dashboard passes, read out of dashboard.js
 * itself so the test reads the call the browser runs.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const { computeAnalytics } = require('../lib/signal_analytics');
const WR = require('../public/js/winrate-bar');
const { codeOnly } = require('./helpers/code_only');

const DASHBOARD = codeOnly(fs.readFileSync(
  path.join(__dirname, '..', 'public', 'js', 'dashboard.js'), 'utf8'));

/** The key dashboard.js hands buildRows for one analytics column. */
function keyDashboardPasses(column) {
  const re = new RegExp(`bars\\(\\s*a\\.${column}\\s*,\\s*'([^']*)'\\s*\\)`, 'g');
  const hits = [...DASHBOARD.matchAll(re)].map((m) => m[1]);
  assert.equal(hits.length, 1, `expected one bars(a.${column}, '…') call in dashboard.js, found ${hits.length}`);
  return hits[0];
}

// Resolved signals, as the analytics route reads them: a pnl in R, a pattern
// (a detector's name, sometimes two joined), a symbol. The last has no
// pattern recorded, so "(none)" is the true reading for that one group.
const SIGNALS = [
  { pnl: 1.5, pattern: 'Double Top, Wyckoff Accumulation', symbol: 'BTC/USDT', direction: 'SHORT', confidence: 0.7 },
  { pnl: -1, pattern: 'Double Top, Wyckoff Accumulation', symbol: 'BTC/USDT', direction: 'SHORT', confidence: 0.6 },
  { pnl: 2, pattern: 'Bull Flag', symbol: 'ETH/USDT', direction: 'LONG', confidence: 0.8 },
  { pnl: 0, pattern: 'Bull Flag', symbol: 'LINK/USDT', direction: 'LONG', confidence: 0.5 },
  { pnl: -1, pattern: null, symbol: 'SOL/USDT', direction: 'LONG', confidence: 0.5 },
];

test('the API names every group under `key`, which is the contract the panel reads', () => {
  const a = computeAnalytics(SIGNALS);
  for (const row of [...a.by_pattern, ...a.by_symbol]) {
    assert.ok(Object.prototype.hasOwnProperty.call(row, 'key'), JSON.stringify(row));
    assert.equal(row.pattern, undefined, 'a row now carries `pattern`: the contract changed, re-read this test');
    assert.equal(row.symbol, undefined, 'a row now carries `symbol`: the contract changed, re-read this test');
  }
});

test('BY PATTERN prints each pattern the signals carried, and "(none)" only for the one without', () => {
  const a = computeAnalytics(SIGNALS);
  const html = WR.buildRows(a.by_pattern, keyDashboardPasses('by_pattern'));
  assert.ok(html, 'the column rendered nothing');
  assert.match(html, /Double Top, Wyckoff Accumulation/, 'a recorded pattern was not printed');
  assert.match(html, /Bull Flag/, 'a recorded pattern was not printed');
  assert.equal(html.split('(none)').length - 1, 1,
    'exactly one group (the signal with no pattern) reads "(none)"');
});

test('BY SYMBOL prints each symbol, and never "(none)"', () => {
  const a = computeAnalytics(SIGNALS);
  const html = WR.buildRows(a.by_symbol, keyDashboardPasses('by_symbol'));
  assert.ok(html, 'the column rendered nothing');
  for (const sym of ['BTC/USDT', 'ETH/USDT', 'LINK/USDT', 'SOL/USDT']) {
    assert.ok(html.includes(sym), `${sym} was not printed`);
  }
  assert.doesNotMatch(html, /\(none\)/, 'every signal had a symbol');
});

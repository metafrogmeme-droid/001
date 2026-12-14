'use strict';
/**
 * The Markets chart's S/R levels draw one axis label per cluster, and none on
 * the last price.
 *
 * The chart draws the engine's top three levels from /api/insight as price
 * lines (dashboard.js drawChart). Each carried the library's default axis
 * label, so `swing`, `poc` and `pdl` a few ticks apart printed their labels
 * on top of one another and on the series' last-price label (site check,
 * 13 Dec 2026). RCTVChart.spreadLevels keeps every LINE and decides which
 * LABELS are drawn; it is pure, so it is driven here directly.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const TVC = require('../public/js/tv-chart');
const { codeOnly } = require('./helpers/code_only');
const { fnText } = require('./helpers/fn_slice');

const spread = TVC.spreadLevels;
const shown = (rows) => rows.filter((r) => r.axisLabelVisible).map((r) => [r.price, r.title]);

test('levels closer than the gap share one label, on the lowest, with both titles', () => {
  // Window 90..120: the default gap is 5% of 30 = 1.5.
  const rows = spread({
    levels: [{ price: 110, title: 'pdl' }, { price: 100.5, title: 'poc' }, { price: 100, title: 'swing' }],
    lastPrice: 115, low: 90, high: 120,
  });
  assert.deepEqual(rows.map((r) => r.price), [100, 100.5, 110], 'every line is kept, by price');
  assert.deepEqual(shown(rows), [[100, 'swing · poc'], [110, 'pdl']]);
  assert.equal(rows[1].axisLabelVisible, false, 'the clustered level drew a second label');
});

test('a cluster is measured from its labelled level, so labels are never closer than the gap', () => {
  // 100 -> 101 -> 102: a chain of 1.0 steps. 102 is 2.0 from the label at 100,
  // so it starts a label of its own; 101 does not.
  const rows = spread({
    levels: [{ price: 100, title: 'a' }, { price: 101, title: 'b' }, { price: 102, title: 'c' }],
    low: 90, high: 120,
  });
  assert.deepEqual(shown(rows), [[100, 'a · b'], [102, 'c']]);
});

test('a level within the gap of the last price draws no label, and starts no cluster', () => {
  const rows = spread({
    levels: [{ price: 110, title: 'near' }, { price: 111.2, title: 'next' }, { price: 100, title: 'far' }],
    lastPrice: 109.5, low: 90, high: 120,
  });
  assert.deepEqual(shown(rows), [[100, 'far'], [111.2, 'next']],
    'the level beside the last price kept its label, or swallowed the one above it');
  assert.equal(rows.length, 3, 'the line beside the last price was dropped; only its label goes');
  const exact = spread({ levels: [{ price: 110, title: 'x' }], lastPrice: 110 });
  assert.deepEqual(shown(exact), [], 'a level AT the last price labelled itself over it');
});

test('equal prices are one label, with each title once', () => {
  const rows = spread({
    levels: [{ price: 100, title: 'swing' }, { price: 100, title: 'poc' }, { price: 100, title: 'swing' }],
  });
  assert.equal(rows.length, 3);
  assert.deepEqual(shown(rows), [[100, 'swing · poc']]);
});

test('a price that is not a positive finite number is not a level', () => {
  const rows = spread({
    levels: [{ price: NaN, title: 'a' }, { price: 'abc', title: 'b' }, { price: Infinity, title: 'c' },
      { price: null, title: 'd' }, { price: 0, title: 'e' }, { price: -5, title: 'f' }, { title: 'g' },
      null, { price: '101.5', title: 'ok' }],
    low: 90, high: 120,
  });
  assert.deepEqual(rows, [{ price: 101.5, title: 'ok', axisLabelVisible: true }]);
});

test('no levels, no rows', () => {
  assert.deepEqual(spread({ levels: [], low: 1, high: 2 }), []);
  assert.deepEqual(spread({ levels: null }), []);
  assert.deepEqual(spread({}), []);
  assert.deepEqual(spread(), []);
});

test('the default gap is 5% of the window, and a caller may set another', () => {
  const pair = (b, frac) => shown(spread({
    levels: [{ price: 100, title: 'a' }, { price: b, title: 'b' }], low: 50, high: 150, minGapFrac: frac,
  }));
  // Window 100: the default gap is 5.
  assert.deepEqual(pair(104.9), [[100, 'a · b']]);
  assert.deepEqual(pair(105.1), [[100, 'a'], [105.1, 'b']]);
  assert.deepEqual(pair(105.1, 0.1), [[100, 'a · b']], 'minGapFrac was ignored');
});

test('a window that cannot be read spreads only exact duplicates', () => {
  // No range is invented: without one there is no "close", only "equal".
  for (const w of [{}, { low: 120, high: 90 }, { low: 100, high: 100 }, { low: 'x', high: 120 }]) {
    const rows = spread({ levels: [{ price: 100, title: 'a' }, { price: 100.01, title: 'b' }], ...w });
    assert.deepEqual(shown(rows), [[100, 'a'], [100.01, 'b']], JSON.stringify(w));
  }
  const rows = spread({ levels: [{ price: 100, title: 'a' }], lastPrice: 'n/a', low: 90, high: 120 });
  assert.deepEqual(shown(rows), [[100, 'a']], 'an unreadable last price hid a label');
});

test('a level with no title lends nothing to the label it joins', () => {
  const rows = spread({
    levels: [{ price: 100, title: 'swing' }, { price: 100.2 }, { price: 100.4, title: '' }],
    low: 90, high: 120,
  });
  assert.deepEqual(shown(rows), [[100, 'swing']]);
});

test('the Markets chart draws its levels through spreadLevels, label flag included', () => {
  // The helper protects nothing unless the chart reads it. Bounded by the
  // drawChart declaration, comments blanked.
  const src = codeOnly(fs.readFileSync(path.join(__dirname, '..', 'public', 'js', 'dashboard.js'), 'utf8'));
  const draw = fnText(src, 'drawChart');
  const at = draw.indexOf('.spreadLevels(');
  assert.ok(at > 0, 'drawChart no longer spreads the level labels');
  const after = draw.slice(at);
  const loop = after.match(/for \(const (\w+) of lines\) \{[\s\S]*?createPriceLine\(\{([^}]*)\}/);
  assert.ok(loop, 'the level lines are not drawn from what spreadLevels returned');
  const [, v, opts] = loop;
  assert.match(opts, new RegExp(`axisLabelVisible:\\s*${v}\\.axisLabelVisible`),
    'the level lines are drawn without the label flag spreadLevels decided');
  assert.match(opts, new RegExp(`title:\\s*${v}\\.title`), 'the merged title is not the one drawn');
});

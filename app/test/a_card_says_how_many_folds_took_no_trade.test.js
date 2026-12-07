'use strict';
// A card's walk-forward line says how many folds took no trade.
//
// "0 of 6 profitable" over six folds that never traded reads as six losing
// folds. The generator now records `traded` beside `run` and `profitable`
// (scripts/gen_agent_scorecards.py), and the one fold reading every page
// uses says how many folds took no trade. A card without the count, or with
// one that is not a count of these folds, says nothing about it. Its run and
// profitable counts still stand.

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const Score = require(path.join(__dirname, '..', 'public', 'js', 'agent-scorecard.js'));

test('folds that took no trade are named beside the profitable count', () => {
  const read = Score.foldReading({ requested: 6, run: 6, profitable: 1, traded: 2 });
  assert.equal(read.text, '1 of 6 profitable, 4 took no trade');
  assert.equal(read.measured, true);
  assert.equal(read.traded, 2);
  assert.equal(Score.foldReading({ run: 6, profitable: 0, traded: 5 }).text,
    '0 of 6 profitable, 1 took no trade');
  assert.equal(Score.foldReading({ run: 6, profitable: 0, traded: 0 }).text,
    '0 of 6 profitable, 6 took no trade');
});

test('every fold traded: nothing more to say', () => {
  assert.equal(Score.foldReading({ run: 6, profitable: 3, traded: 6 }).text, '3 of 6 profitable');
});

test('a traded count that is not one of these folds says nothing', () => {
  for (const traded of [undefined, null, '2', 2.5, -1, 7, true]) {
    const read = Score.foldReading({ run: 6, profitable: 1, traded });
    assert.equal(read.text, '1 of 6 profitable', String(traded));
    assert.equal(read.measured, true);
    assert.equal(read.traded, null);
  }
  // Fewer folds traded than were profitable cannot be a count of these folds.
  assert.equal(Score.foldReading({ run: 6, profitable: 3, traded: 2 }).text, '3 of 6 profitable');
});

test('the card line carries it on every page that prints folds', () => {
  const html = Score.foldHtml({ run: 6, profitable: 1, traded: 2 });
  assert.match(html, /data-folds="measured"/);
  assert.match(html, />Folds 1 of 6 profitable, 4 took no trade</);
  assert.match(Score.foldHtml(null), />Folds unmeasured</);
});

'use strict';
/**
 * The Agents tab has one order (Patrick, 7 Dec 2026: "We need the v2.1 on it
 * also and order this").
 *
 *   1. the live v2.1 card;
 *   2. the agents offered for follow;
 *   3. the rest.
 *
 * Inside each group: a measured profit factor, highest first; then a card
 * whose record has no profit factor (a flat book, or a ratio the card prints
 * as a dash); then a card with no track record. Ties go by name, case folded
 * and then as written, and then by id: the same order on every load and in
 * every browser, whatever order the catalogue arrived in.
 *
 * The profit factor the order reads is the one the card prints, and "no track
 * record" is the card's own test: the score block paints six tiles for
 * exactly the cards the order calls recorded. Both are driven here, the
 * score block lifted out of dashboard.js between its markers.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const APP = path.join(__dirname, '..');
const DASH = fs.readFileSync(path.join(APP, 'public', 'js', 'dashboard.js'), 'utf8');
const APP_JS = fs.readFileSync(path.join(APP, 'public', 'js', 'app.js'), 'utf8');
const Lineup = require('../public/js/agent-lineup.js');
const Score = require('../public/js/agent-scorecard.js');
const Theatre = require('../public/js/equity-theatre-model.js');
const { blockBetween } = require('./helpers/block');

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"]/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;',
  }[c]));
}

/** The dashboard's score block, with app.js's colour helper and the drawdown caption. */
function dashboardScoreBlock() {
  const ctx = { window: { AgentScorecard: Score }, esc, String, Number, Error, Array, Object, isFinite, Math };
  vm.runInNewContext(blockBetween(APP_JS, '  function pnlClass(n) {', '  function fmtAgo(iso) {', { min: 40 })
    + '\nglobalThis.pnlClass = pnlClass;', ctx);
  ctx.ddLabel = (kind) => `<span class="muted small">${esc(Theatre.kind(kind).short.en)}</span>`;
  vm.runInNewContext(blockBetween(DASH, '// ── agent scorecard: six readings, one grid',
    '// ── agent scorecard: renderer end', { min: 400 }) + '\nglobalThis.scoreBlock = scoreBlock;', ctx);
  return ctx.scoreBlock;
}

const metrics = (pf, trades = 20) => ({
  total_return_pct: 4.2, profit_factor: pf, win_rate: 0.55,
  max_drawdown_pct: 6.1, sharpe_ratio: 1.1, total_trades: trades,
});

/** A catalogue card as the gateway sends one: `offer` is copy_follow, left out when undefined. */
function card(id, name, { offer, pf, trades, scorecard } = {}) {
  const a = { id, name };
  if (offer !== undefined) a.copy_follow = offer;
  if (scorecard !== undefined) a.scorecard = scorecard;
  else if (pf !== undefined) a.scorecard = { metrics: metrics(pf, trades) };
  return a;
}

// The live card with no board read: it is first all the same.
const LIVE = Lineup.liveV21Agent(null);

const CATALOGUE = [
  card('momentum-hunter', 'Momentum Hunter', { offer: true, pf: 1.4 }),
  card('zed-2', 'Zed', { offer: false, pf: 3.0 }),
  card('aardvark', 'Aardvark', { offer: false }),
  card('dip-sniper', 'Dip Sniper', { offer: true, pf: 2.1 }),
  // A numeric string is not a measurement: the card prints a dash.
  card('gamma', 'Gamma', { offer: false, pf: '2.5' }),
  // Ties Momentum Hunter on 1.4. Folded, "alpha" comes first; as written it
  // would not ('M' sorts before 'a').
  card('alpha', 'alpha', { offer: true, pf: 1.4 }),
  // A flat book has no ratios, whatever the backtester wrote.
  card('flat-offer', 'Flat Offer', { offer: true, pf: 1.9, trades: 0 }),
  card('omega', 'Omega', { offer: false, scorecard: { omitted: 'No frozen run for this preset.' } }),
  card('beta', 'Beta', { offer: false, pf: 0.8 }),
  // The same profit factor and name as zed-2: the id decides.
  card('zed-1', 'Zed', { offer: false, pf: 3.0 }),
  // Not finite: the card prints a dash.
  card('inf', 'Inf', { offer: false, pf: Infinity }),
  // No follow flag at all: absent is not an offer.
  card('delta', 'Delta', { pf: 1.2 }),
  // A scorecard with no metrics: no track record.
  card('no-metrics', 'Kappa', { offer: false, scorecard: { dataset: 'frozen-x' } }),
];

const EXPECTED = [
  Lineup.V21_ID,
  // offered: measured profit factor, highest first, then the flat book
  'dip-sniper', 'alpha', 'momentum-hunter', 'flat-offer',
  // the rest: measured, then no profit factor, then no track record
  'zed-1', 'zed-2', 'delta', 'beta',
  'gamma', 'inf',
  'aardvark', 'no-metrics', 'omega',
];

const ids = (list) => list.map((a) => a.id);

/** A fixed shuffle, so a failure names the same order every run. */
function shuffled(list, seed) {
  const out = list.slice();
  let s = seed >>> 0;
  for (let i = out.length - 1; i > 0; i -= 1) {
    s = (Math.imul(s, 1664525) + 1013904223) >>> 0;
    const j = s % (i + 1);
    [out[i], out[j]] = [out[j], out[i]];
  }
  return out;
}

test('the live card first, then the agents offered for follow, then the rest', () => {
  assert.deepEqual(ids(Lineup.orderLineup([...CATALOGUE, LIVE])), EXPECTED);
});

test('whatever order the catalogue arrives in, the lineup is the same', () => {
  const all = [LIVE, ...CATALOGUE];
  const arrivals = [all, all.slice().reverse()];
  for (let k = 1; k < all.length; k += 1) arrivals.push([...all.slice(k), ...all.slice(0, k)]);
  for (let seed = 1; seed <= 60; seed += 1) arrivals.push(shuffled(all, seed));
  for (const arrival of arrivals) {
    assert.deepEqual(ids(Lineup.orderLineup(arrival)), EXPECTED, `arrived as ${ids(arrival).join(', ')}`);
  }
});

test('a tie on profit factor goes by name, case folded, then as written, then by id', () => {
  const tied = [
    card('b', 'Bravo', { offer: true, pf: 1.5 }),
    card('a2', 'alpha', { offer: true, pf: 1.5 }),
    card('a1', 'Alpha', { offer: true, pf: 1.5 }),
    card('a0', 'Alpha', { offer: true, pf: 1.5 }),
  ];
  assert.deepEqual(ids(Lineup.orderLineup(tied)), ['a0', 'a1', 'a2', 'b']);
  assert.deepEqual(ids(Lineup.orderLineup(tied.slice().reverse())), ['a0', 'a1', 'a2', 'b']);
  // The tie is on the number, not on its first two decimals: 1.501 is higher.
  const close = [card('x', 'Xi', { offer: true, pf: 1.5 }), card('y', 'Yo', { offer: true, pf: 1.501 })];
  assert.deepEqual(ids(Lineup.orderLineup(close)), ['y', 'x']);
});

test('a missing profit factor comes after the measured ones and before no track record', () => {
  const group = [
    card('none', 'A none', { offer: false }),
    card('nul', 'B null', { offer: false, pf: null }),
    card('und', 'C undefined', { offer: false, scorecard: { metrics: { total_trades: 12 } } }),
    card('nan', 'D nan', { offer: false, pf: NaN }),
    card('flat', 'E flat', { offer: false, pf: 4.0, trades: 0 }),
    card('low', 'F low', { offer: false, pf: 0.2 }),
    card('zero', 'G zero', { offer: false, pf: 0 }),
  ];
  // A measured 0 is a loss and a measurement: it sorts with the measured,
  // below 0.2, and never with the missing.
  assert.deepEqual(ids(Lineup.orderLineup(group)), ['low', 'zero', 'nul', 'und', 'nan', 'flat', 'none']);
});

test('an offer is the follow rule\'s own: copy_follow true and nothing else', () => {
  const list = [
    card('str', 'A string true', { offer: 'true', pf: 9 }),
    card('one', 'B one', { offer: 1, pf: 8 }),
    card('yes', 'C offered', { offer: true, pf: 0.5 }),
  ];
  assert.deepEqual(ids(Lineup.orderLineup(list)), ['yes', 'str', 'one']);
  for (const a of list) {
    assert.equal(Score.followOffer(a) === 'offered', a.id === 'yes', a.id);
  }
});

test('a catalogue agent that says live is not the live card', () => {
  const pretender = { ...card('pretender', 'Pretender', { offer: false, pf: 2 }), live: true };
  const list = [card('real', 'Real', { offer: true, pf: 1.1 }), pretender, LIVE];
  assert.deepEqual(ids(Lineup.orderLineup(list)), [Lineup.V21_ID, 'real', 'pretender']);
  assert.equal(Lineup.isLive(pretender), false);
  assert.equal(Lineup.isLive(LIVE), true);
});

test('the lineup is a new list, and the catalogue is left as it arrived', () => {
  const arrival = [CATALOGUE[3], CATALOGUE[0], LIVE];
  const before = ids(arrival);
  const out = Lineup.orderLineup(arrival);
  assert.notEqual(out, arrival);
  assert.deepEqual(ids(arrival), before);
  assert.deepEqual(ids(out), [Lineup.V21_ID, 'dip-sniper', 'momentum-hunter']);
  assert.deepEqual(Lineup.orderLineup([]), []);
});

test('the order reads the profit factor the card prints', () => {
  const shapes = [
    metrics(1.4), metrics(0), metrics(0.19, 14), metrics(2.5, 0), metrics('2.5'), metrics(Infinity),
    metrics(NaN), metrics(null), { total_trades: 3 }, { profit_factor: 1.7 }, {},
  ];
  for (const m of shapes) {
    const pf = Score.profitFactor(m);
    const cell = Score.readings(m, () => '').cells.find((c) => c.key === 'profit-factor');
    assert.equal(cell.read, pf !== null, JSON.stringify(m));
    assert.equal(cell.text, pf === null ? '—' : pf.toFixed(2), JSON.stringify(m));
  }
  // A flat book prints a dash, so it sorts as missing, whatever it carries.
  assert.equal(Score.profitFactor(metrics(2.5, 0)), null);
  assert.equal(Score.profitFactor(metrics(0)), 0);
});

test('no track record is the card\'s own test: six tiles for exactly the recorded cards', () => {
  const scoreBlock = dashboardScoreBlock();
  const scorecards = [
    undefined, null, {}, { dataset: 'x' }, { metrics: null }, { metrics: metrics(1.2) },
    { omitted: 'Left out: no frozen run.' }, { omitted: 'Left out.', metrics: metrics(1.2) },
    { omitted: '', metrics: metrics(1.2) }, { metrics: {} },
  ];
  for (const sc of scorecards) {
    const agent = sc === undefined ? { id: 'a', name: 'A' } : { id: 'a', name: 'A', scorecard: sc };
    const painted = scoreBlock(sc).includes('<div class="agent-metrics"');
    assert.equal(Lineup.hasRecord(agent), painted, JSON.stringify(sc));
  }
  assert.equal(Lineup.hasRecord(LIVE), false, 'the live card has no record on this website');
});

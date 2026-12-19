'use strict';
/**
 * The public scan sends a card's levels and a deep-scan hit's reading, and
 * never a size.
 *
 * GET /api/bot/sync/scan echoes what the bot posted. The account block was
 * already scrubbed for anyone who is not the operator; a setup card and a
 * deep-scan hit were sent as they arrived, so a key the bot added to either
 * reached every reader. A card has carried `margin` (a placeholder amount)
 * since the cards were first published.
 *
 * Both lists are now sent through an allowlist (app/lib/scan_public.js): the
 * fields a page draws, named one by one. The fields this change adds are on
 * it (how the entry, stop and target were placed, the paper gate's six
 * badges, a deep-scan hit's direction, consensus and levels). A size is not,
 * under any spelling, and a field nobody listed is not either.
 */
process.env.JWT_SECRET = 'j'.repeat(64);
process.env.BOT_SYNC_SECRET = 's'.repeat(48);
delete process.env.DATABASE_URL;

const test = require('node:test');
const assert = require('node:assert/strict');

const P = require('../lib/scan_public');
const { scanFor } = require('../routes/sync');
const { scanCallsFor } = require('../lib/signal_access');

const GATES = [
  { gate: 'LIQUIDITY', state: 'unread', note: 'read when the card is tapped' },
  { gate: 'MTF_ALIGNMENT', state: 'pass', note: '4h trend agrees' },
  { gate: 'TAKER_3BAR', state: 'soft', note: 'the last three taker bars do not confirm' },
  { gate: 'BID_DOMINANCE', state: 'unread', note: 'read when the card is tapped' },
  { gate: 'CONFIDENCE', state: 'pass', note: '0.62 against a floor of 0.5' },
  { gate: 'RISK_REWARD', state: 'fail', note: '1.10 against a minimum of 1.5' },
];

const CARD = {
  symbol: 'SOL', direction: 'LONG', score: 0.62, entry: '171.2', stop_loss: '167.8',
  tp1: '177.4', tp2: '180.1', rr: '1.82', net_rr: 1.71, rr_fee_losing: false,
  book_ratio: 1.4, trigger: 'Bull Flag', thesis: 'LONG bias | RSI 55',
  entry_offset_atr: 0.15, sl_basis: 'swing', tp_basis: 'structure', sl_pct: 1.986,
  rsi: 55.2, limit_rests_until: '2026-12-19T16:00:00+00:00', expiry_basis: 'bar_tied',
  gates: GATES,
};

// The same card as the bot might post it tomorrow: every spelling of a size
// this repo has used, and one field nobody has heard of.
const PLANTED = {
  margin: '5.0', size_usd: 100, notional: 100, contracts: 0.58, quantity: 0.58,
  filled_qty: 0.58, position_usd: 100, leverage_usd: 20, account_equity: 141.22,
  something_new: 'x',
};

const HIT = {
  symbol: 'ETH/USDT', price: 1582.5, chg: -0.4, rsi: 44.1, vol_spike: true, score: 0.8824,
  tf: '90m+4h',
  chart_patterns: [{ name: 'Double Top', signal: 'bearish', confidence: 0.74 }],
  candle_patterns: { shooting_star: 'bearish' },
  direction: 'SHORT', consensus: -0.71, raw_score: 4, score_norm: 0.8824, vol_ratio: 1.63,
  entry: '1586.1', stop_loss: '1612.0', tp1: '1540.2', tp2: '1520.0', rr: '1.77',
  entry_offset_atr: 0.15, sl_pct: 1.633, sl_basis: 'cap_pct', tp_basis: 'r_multiple',
};

const scanOf = (cards, hits) => ({
  regime: 'CHOP', symbols: { SOLUSDT: { price: 171.9, dir: 'LONG' } },
  entry_cards: cards,
  deepscan: { hits, count: hits.length, tf: '90m+4h', generated_at: '2026-12-19 12:00 UTC' },
});

test('a card keeps every field a page draws, the new ones included', () => {
  const out = scanFor(false, scanOf([CARD], [HIT]));
  assert.deepEqual(out.entry_cards[0], CARD);
});

test('a card loses its size under every spelling, and a field nobody listed', () => {
  const out = scanFor(false, scanOf([{ ...CARD, ...PLANTED }], [HIT]));
  assert.deepEqual(out.entry_cards[0], CARD, 'only the listed fields are sent');
  for (const k of Object.keys(PLANTED)) {
    assert.ok(!(k in out.entry_cards[0]), `${k} reached the public card`);
  }
});

test('a deep-scan hit keeps its reading and its levels, and loses a size', () => {
  const out = scanFor(false, scanOf([CARD], [{ ...HIT, ...PLANTED }]));
  assert.deepEqual(out.deepscan.hits[0], HIT);
  // The block's own fields are the block's: count, timeframe, time.
  assert.equal(out.deepscan.tf, '90m+4h');
  assert.equal(out.deepscan.count, 1);
  assert.equal(out.deepscan.generated_at, '2026-12-19 12:00 UTC');
});

test('a hit with no levels says why, and carries none', () => {
  const mixed = { symbol: 'ADA/USDT', price: 0.4, chg: 0.1, rsi: 50, vol_spike: false,
    score: 0.2, tf: '4h', chart_patterns: [], candle_patterns: {}, direction: null,
    consensus: 0.05, raw_score: 2, score_norm: 0.2, vol_ratio: null, no_levels: 'mixed' };
  const out = scanFor(false, scanOf([], [mixed]));
  assert.deepEqual(out.deepscan.hits[0], mixed);
  assert.equal(out.deepscan.hits[0].direction, null, 'no side is a reading, and it travels');
  assert.ok(!('entry' in out.deepscan.hits[0]));
});

test('a badge is three known fields; an unknown gate or state is not sent', () => {
  const list = P.publicGates([
    ...GATES,
    { gate: 'LIQUIDITY', state: 'pass', note: 'x', size_usd: 100, equity: 141.22 },
    { gate: 'SOMETHING_ELSE', state: 'pass', note: 'x' },
    { gate: 'CONFIDENCE', state: 'safe', note: 'x' },
    { gate: 'CONFIDENCE', state: 'pass', note: { nested: true } },
    'TAKER_3BAR', null,
  ]);
  assert.deepEqual(list.slice(0, 6), GATES);
  assert.deepEqual(list[6], { gate: 'LIQUIDITY', state: 'pass', note: 'x' },
    'a badge carries its three fields and nothing that rode beside them');
  assert.deepEqual(list[7], { gate: 'CONFIDENCE', state: 'pass', note: '' },
    'a note that is not a string is not a note');
  assert.equal(list.length, 8);
  // Not a list at all: no badges, which the card draws as no row.
  for (const v of [undefined, null, 'pass', {}, 7]) assert.deepEqual(P.publicGates(v), []);
});

test('a badge note is bounded, so a card cannot carry a page of text', () => {
  const [b] = P.publicGates([{ gate: 'LIQUIDITY', state: 'fail', note: 'x'.repeat(5000) }]);
  assert.equal(b.note.length, P.GATE_NOTE_MAX);
});

test('a card with no badges (an older bot) is sent with none, not with an empty row', () => {
  const { gates, ...older } = CARD;
  void gates;
  const out = scanFor(false, scanOf([older], []));
  assert.ok(!('gates' in out.entry_cards[0]));
  assert.deepEqual(out.entry_cards[0], older);
});

test('the operator is sent the payload as it arrived', () => {
  const raw = scanOf([{ ...CARD, ...PLANTED }], [{ ...HIT, ...PLANTED }]);
  assert.equal(scanFor(true, raw), raw);
});

test('only the operator check\'s own answer opens it', () => {
  const raw = scanOf([{ ...CARD, ...PLANTED }], [{ ...HIT, ...PLANTED }]);
  for (const habit of [{ user: { id: 1 } }, 1, 'true', undefined, null]) {
    const out = scanFor(habit, raw);
    assert.ok(!('margin' in out.entry_cards[0]), `${String(habit)} opened the card`);
    assert.ok(!('margin' in out.deepscan.hits[0]), `${String(habit)} opened the hit`);
  }
});

test('a visitor\'s sample is the listed fields too, and the rest stay locked', () => {
  const cards = ['AAA', 'BBB', 'CCC', 'DDD'].map((s) => ({ ...CARD, ...PLANTED, symbol: s }));
  const hits = ['A/USDT', 'B/USDT', 'C/USDT', 'D/USDT'].map((s) => ({ ...HIT, ...PLANTED, symbol: s }));
  const out = scanCallsFor(false, scanFor(false, scanOf(cards, hits)));
  assert.deepEqual(out.entry_cards[0], { ...CARD, symbol: 'AAA', teaser: true });
  assert.deepEqual(out.entry_cards[3], { symbol: 'DDD', locked: true });
  assert.deepEqual(out.deepscan.hits[0], { ...HIT, symbol: 'A/USDT', teaser: true });
  assert.deepEqual(out.deepscan.hits[3], { symbol: 'D/USDT', locked: true });
});

test('a row that is not an object is passed over, never drawn as a card', () => {
  const out = scanFor(false, scanOf([CARD, null, 'x', 7, [1]], [HIT, null, 'y']));
  assert.equal(out.entry_cards.length, 1);
  assert.equal(out.deepscan.hits.length, 1);
});

test('a scan that carries neither list is sent with neither', () => {
  const out = scanFor(false, { regime: 'CHOP', symbols: {} });
  assert.ok(!('entry_cards' in out));
  assert.ok(!('deepscan' in out));
  // An empty list is a scan that found nothing, and stays an empty list.
  const empty = scanFor(false, { regime: 'CHOP', entry_cards: [] });
  assert.deepEqual(empty.entry_cards, []);
});

test('neither list names a size, a dollar amount or a secret-shaped key', () => {
  const BAD = /(contracts|quantity|qty|size|usd|equity|balance|notional|margin|collateral|pnl|key|secret|token)/i;
  for (const k of [...P.SCAN_CARD_FIELDS, ...P.DEEPSCAN_HIT_FIELDS]) {
    assert.ok(!BAD.test(k), `${k} is on a public list`);
  }
});

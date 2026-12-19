'use strict';
/**
 * The dashboard's two scan renderers, driven with the view module in place.
 *
 * `scan_levels_view.test.js` drives the module on its own. This drives the
 * renderers that call it, sliced out of dashboard.js: the setups table
 * (`ecPanelHtml`) and the deep-scan card (`deepScanCard`). A module that
 * words everything correctly and is never called draws nothing.
 *
 * Both arms each time: the card the scan sends now, and the card an older
 * bot sent, which must draw exactly what it drew before.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const RAW = fs.readFileSync(path.join(__dirname, '..', 'public', 'js', 'dashboard.js'), 'utf8');
const EC = require('../public/js/entry-cards-model.js');
const SL = require('../public/js/scan-levels-view.js');
const CS = require('../public/js/confidence-score.js');

const esc = (v) => String(v == null ? '' : v)
  .replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
const text = (html) => String(html).replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim();

function between(a, b) {
  const i = RAW.indexOf(a);
  const j = RAW.indexOf(b, i);
  assert.ok(i > 0 && j > i, `dashboard.js lost a marker: ${a}`);
  assert.equal(RAW.indexOf(a, i + 1), -1, `marker matches twice: ${a}`);
  return RAW.slice(i, j + b.length);
}

/** `ecPanelHtml`, with or without the view module on the page. */
function panel({ withModule }) {
  const ctx = {
    window: { EntryCardsModel: EC, ...(withModule ? { RCScanLevels: SL } : {}) },
    esc, T: (k, en) => en,
    dirChip: (d) => `<span class="chip">${d || '?'}</span>`,
    fmtPrice: (n) => (isFinite(n) ? String(n) : '—'),
    teaserCta: () => '', lockChip: () => '', lockNoteText: () => '', lockCta: () => '',
    out: null,
  };
  vm.runInNewContext(
    between('// ── the entry cards: renderer start ─', '// ── the entry cards: renderer end ─')
      + '\nout = { ecPanelHtml: ecPanelHtml };', ctx, { timeout: 5000 });
  return ctx.out.ecPanelHtml;
}

/** `deepScanCard`, with or without the view module on the page. */
function dsCard({ withModule }) {
  const END = '${mini}\n    </div>`;\n  }';
  const ctx = vm.createContext({
    self: { RCConfidenceScore: CS, ...(withModule ? { RCScanLevels: SL } : {}) },
    esc, T: (k, en) => en, fmt: (v) => String(v), fmtPrice: (v) => String(v),
    _dsSigCol: () => 'var(--x)', _dsArrow: () => '',
    dsBase: (s) => String(s || '').toUpperCase().replace('/USDT', '').replace(/USDT$/, ''),
    // The card also carries the paper door (open_paper_trade_buttons.test.js
    // drives the real one). A marker here, never a <button>: these tests
    // count the card's buttons, and the door is not theirs to count.
    paperDoorButton: (m) => `<i data-own-door="${m.symbol}|${m.side}"></i>`,
  });
  vm.runInContext(`${between('function deepScanCard(h) {', END)}\nthis.deepScanCard = deepScanCard;`, ctx);
  return ctx.deepScanCard;
}

const AT = '2026-12-19T12:00:00.000Z';
const NOW = Date.parse('2026-12-19T12:30:00.000Z');
const READ = { results: 40, above_floor: 1, considered: 1, cards: 1, no_atr: 0, no_direction: 0,
  floor: 0.55, shown_max: 8 };

const GATES = [
  { gate: 'LIQUIDITY', state: 'unread', note: 'read when the card is tapped' },
  { gate: 'MTF_ALIGNMENT', state: 'pass', note: '4h trend agrees' },
  { gate: 'TAKER_3BAR', state: 'pass', note: 'three taker bars confirm' },
  { gate: 'BID_DOMINANCE', state: 'unread', note: 'read when the card is tapped' },
  { gate: 'CONFIDENCE', state: 'pass', note: '0.62 against a floor of 0.5' },
  { gate: 'RISK_REWARD', state: 'pass', note: '1.82 against a minimum of 1.5' },
];
const OLD_CARD = { symbol: 'BTC', direction: 'LONG', entry: '62970', stop_loss: '62750',
  tp1: '63300', rr: '1.5', trigger: 'RSI 55' };
const CARD = { ...OLD_CARD, symbol: 'SOL', entry: '171.2', stop_loss: '167.8', tp1: '177.4',
  rr: '1.82', entry_offset_atr: 0.15, sl_basis: 'cap_pct', tp_basis: 'structure', sl_pct: 1.986,
  limit_rests_until: '2026-12-19T16:00:00+00:00', expiry_basis: 'bar_tied', gates: GATES };
const scanOf = (card) => ({ scan_at: AT, entry_cards: [card], entry_cards_read: READ });

// ── the setups table ──────────────────────────────────────────────────────

test('a setup card says its entry is a limit 0.15×ATR back, and how its stop was capped', () => {
  const t = text(panel({ withModule: true })(scanOf(CARD), NOW));
  assert.match(t, /171\.2 Limit, 0\.15×ATR back/);
  assert.match(t, /167\.8 \/ 177\.4 Percent-capped stop, 1\.99% away/);
  assert.match(t, /A paper limit rests until /);
});

test('a setup card prints the ratio its own levels make, not a constant', () => {
  const draw = panel({ withModule: true });
  assert.match(text(draw(scanOf(CARD), NOW)), /1\.82/);
  assert.match(text(draw(scanOf({ ...CARD, rr: '2.37' }), NOW)), /2\.37/);
});

test('a setup card draws six badges and one of the three verdict sentences', () => {
  const html = panel({ withModule: true })(scanOf(CARD), NOW);
  for (const g of SL.GATES) assert.ok(html.includes('>' + g + ' '), g);
  // Two gates the scan cannot read: not "Allowed".
  assert.match(text(html), /Needs your OK: LIQUIDITY \(not read yet\), BID_DOMINANCE \(not read yet\)/);
  assert.ok(!/Allowed: within your limits/.test(text(html)));
  const pass = GATES.map((b) => ({ ...b, state: 'pass' }));
  assert.match(text(panel({ withModule: true })(scanOf({ ...CARD, gates: pass }), NOW)),
    /Allowed: within your limits/);
  const fail = GATES.map((b) => (b.gate === 'RISK_REWARD' ? { ...b, state: 'fail' } : b));
  assert.match(text(panel({ withModule: true })(scanOf({ ...CARD, gates: fail }), NOW)),
    /Blocked by your rule: RISK_REWARD/);
});

test('the badge row is its own table row, one per card that has badges', () => {
  const html = panel({ withModule: true })({ scan_at: AT, entry_cards: [CARD, OLD_CARD],
    entry_cards_read: { ...READ, above_floor: 2, considered: 2, cards: 2 } }, NOW);
  assert.equal((html.match(/data-label="Setup"/g) || []).length, 2, 'two cards');
  assert.equal((html.match(/class="ec-gate-row"/g) || []).length, 1, 'one of them has badges');
  assert.match(html, /<tr class="ec-gate-row"><td colspan="5">/);
});

test('an older bot\'s card draws what it always drew: levels, ratio, no gate sentence', () => {
  const withMod = panel({ withModule: true })(scanOf(OLD_CARD), NOW);
  const without = panel({ withModule: false })(scanOf(OLD_CARD), NOW);
  assert.equal(withMod, without, 'the module adds nothing to a card that carries none of its fields');
  assert.ok(!/ec-gate-row|Limit,|away|Allowed|Blocked|Needs your OK/.test(withMod), text(withMod));
  assert.match(text(withMod), /62970/);
});

test('without the module the new card still shows its levels, and claims nothing of a gate', () => {
  const html = panel({ withModule: false })(scanOf(CARD), NOW);
  assert.match(text(html), /171\.2/);
  assert.match(text(html), /167\.8 \/ 177\.4/);
  assert.ok(!/Allowed|Blocked|Needs your OK|LIQUIDITY/.test(text(html)));
});

test('no sentence on a setup card calls it safe, or anything a scam', () => {
  for (const state of SL.STATES) {
    const gates = GATES.map((b) => ({ ...b, state }));
    const t = text(panel({ withModule: true })(scanOf({ ...CARD, gates }), NOW));
    assert.ok(!/\b(safe|scam)/i.test(t), t);
  }
});

// ── the deep-scan card ────────────────────────────────────────────────────

const HIT = {
  symbol: 'ETH/USDT', price: 1582.5, chg: -0.4, rsi: 44.1, vol_spike: true, score: 0.8824,
  tf: '90m+4h', chart_patterns: [{ name: 'Double Top', signal: 'bearish', confidence: 0.74 }],
  candle_patterns: { shooting_star: 'bearish' },
  direction: 'SHORT', consensus: -0.71, raw_score: 4, score_norm: 0.8824, vol_ratio: 1.63,
  entry: '1586.1', stop_loss: '1612.0', tp1: '1540.2', tp2: '1520.0', rr: '1.77',
  entry_offset_atr: 0.15, sl_pct: 1.633, sl_basis: 'cap_pct', tp_basis: 'r_multiple',
};
const OLD_HIT = { symbol: 'BTC/USDT', price: 65000, chg: -0.3, rsi: 35, vol_spike: false,
  chart_patterns: [{ name: 'Double Top', signal: 'bearish', confidence: 0.74 }],
  candle_patterns: { doji: 'neutral' } };

test('the deep-scan card shows consensus, side, timeframe badge and levels', () => {
  const html = dsCard({ withModule: true })(HIT);
  const t = text(html);
  assert.match(html, /chip--down">SHORT</);
  assert.match(t, /Consensus -0\.71/);
  assert.match(html, /<span class="chip">90m\+4h<\/span>/);
  assert.match(t, /Entry 1586\.1/);
  assert.match(t, /Stop 1612/);
  assert.match(t, /Target 1540\.2/);
  assert.match(t, /R:R 1\.77/);
  // The patterns the card always drew are still there, above the reading.
  assert.ok(html.indexOf('Double Top') < html.indexOf('ds-read'));
});

test('Open Trade on the card carries the hit\'s levels to the ticket', () => {
  const html = dsCard({ withModule: true })(HIT);
  const m = /<button[^>]*data-ptrade='([^']*)'/.exec(html);
  assert.ok(m, html);
  assert.deepEqual(JSON.parse(m[1].replace(/&quot;/g, '"')),
    { d: 'SHORT', sy: 'ETH', e: 1586.1, sl: 1612, tp: 1540.2, ot: 'limit' });
  // It is a real button, so the card's own click (open the detail) skips it.
  assert.match(m[0], /type="button"/);
});

test('the page hands that payload to the ticket, and to nothing that places an order', () => {
  // The one consumer of `data-ptrade`: it stores the levels and shows the
  // trade view. Bounded by its own `if` block.
  const a = RAW.indexOf("const pbtn = e.target.closest('[data-ptrade]');");
  assert.ok(a > 0);
  assert.equal(RAW.split("closest('[data-ptrade]')").length - 1, 1, 'a second consumer');
  const block = RAW.slice(a, RAW.indexOf("const el = e.target.closest('[data-sym]');", a));
  assert.match(block, /tradePrefill = JSON\.parse\(pbtn\.getAttribute\('data-ptrade'\)\)/);
  assert.match(block, /showView\('trade'\)|location\.hash = '#trade'/);
  assert.ok(!/fetch|fetchJSON|\/api\//.test(block), 'the click itself must call no route');
  // And it comes before the card's own handler, with a return between.
  assert.match(block, /return;\s*\}\s*$/);
});

test('the paper door sits beside the levels button, under the reading, and replaces neither', () => {
  // Two doors on one ranked card: Open Trade carries the sweep's own levels
  // to the ticket, and the paper door opens the paper-only ticket for the
  // same market. Neither is drawn in place of the other.
  const html = dsCard({ withModule: true })(HIT);
  assert.match(html, /<button[^>]*data-ptrade=/);
  assert.match(html, /data-own-door="[^"|]+\|(LONG|SHORT|null)"/);
  assert.ok(html.indexOf('ds-read') < html.indexOf('data-own-door'), html);
  // ...and a hit nobody ranked still gets the paper door.
  assert.match(dsCard({ withModule: true })(OLD_HIT), /data-own-door="BTC\/USDT\|/);
  assert.match(dsCard({ withModule: false })(HIT), /data-own-door=/);
});

test('a hit with mixed patterns shows no side, no levels and no button', () => {
  const html = dsCard({ withModule: true })({ ...OLD_HIT, tf: '4h', direction: null,
    consensus: 0.05, raw_score: 2, score_norm: 0.2, vol_ratio: 0.9, no_levels: 'mixed' });
  const t = text(html);
  assert.match(t, /Mixed, no side/);
  assert.match(t, /No levels: the patterns do not agree on a side\./);
  assert.ok(!/data-ptrade|Entry/.test(html));
});

test('an older bot\'s hit draws what it always drew', () => {
  const withMod = dsCard({ withModule: true })(OLD_HIT);
  const without = dsCard({ withModule: false })(OLD_HIT);
  assert.equal(withMod.replace(/\s+/g, ' '), without.replace(/\s+/g, ' '));
  assert.ok(!/ds-read|data-ptrade|Consensus/.test(withMod));
});

test('the Deep Scan view no longer says a card with levels carries no signal', () => {
  const a = RAW.indexOf('async function renderDeepScan() {');
  const view = RAW.slice(a, RAW.indexOf('async function lookup() {', a));
  assert.ok(!/Patterns are observations, not signals\./.test(view));
  assert.match(view, /a plan to review, not an order/);
});

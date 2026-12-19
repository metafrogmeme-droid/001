'use strict';
/**
 * A paper ticket that still holds a Deep Scan sweep's levels says so to the
 * bot, and the confirm card says how long its limit rests.
 *
 * The scanner's limit entry was measured on a bar-tied window (the close of
 * the first full 4h bar after the order is placed). A paper limit opened
 * from the website ticket is a typed ticket, which rested 24 hours: the same
 * plan, on a clock the replay never measured. The bot now rests it bar-tied
 * when the proposal says `levels_from: "deepscan"`, and reads that word only
 * on a paper-only ticket.
 *
 * What the page owes that word:
 *
 *   - IT IS SAID ONLY WHILE IT IS TRUE. The ticket remembers the levels the
 *     door put on it, and the proposal carries the word only when every one
 *     of them is still there, on a paper-only limit. An edited entry is the
 *     member's own level, and a typed ticket again.
 *   - THE ROUTE FORWARDS IT ONLY BESIDE `paper_only: true`, so the ordinary
 *     ticket, which an operator may confirm live, never carries it.
 *   - THE CARD NAMES THE CLOCK ONLY WHEN THE BOT DID (`limit_clock`), so a
 *     bot with the flag off, or an older bot, draws the card it always drew.
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const PT = require('../public/js/paper-ticket-model.js');
const { blockBetween } = require('./helpers/block');

const DASH = fs.readFileSync(path.join(__dirname, '..', 'public', 'js', 'dashboard.js'), 'utf8');
const esc = (v) => String(v == null ? '' : v)
  .replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
const text = (html) => String(html).replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim();

const DOOR = { symbol: 'ETH/USDT', side: 'SHORT', entry: 1586.1, stop: 1612, target: 1540.2,
  orderType: 'limit', placement: { entry_offset_atr: 0.15, sl_basis: 'cap_pct', sl_pct: 1.633 }, src: 'deepscan' };

/** The prefill a button built from `input` hands the ticket. */
function prefill(input, mode = 'PAPER') {
  const html = PT.buttonHtml(input, { loggedIn: true, mode, esc });
  const m = /data-ppaper="([^"]*)"/.exec(html);
  assert.ok(m, html);
  return PT.prefillOf(m[1].replace(/&quot;/g, '"'));
}

const BODY = { direction: 'SHORT', symbol: 'ETH', entry: 1586.1, sl: 1612, tp: 1540.2,
  order_type: 'limit', paper_only: true };

// ── what the ticket remembers ─────────────────────────────────────────────

test('a priced Deep Scan door leaves the ticket its levels to remember', () => {
  assert.deepEqual(PT.scanLevelsOf(prefill(DOOR)), { sy: 'ETH', d: 'SHORT', e: 1586.1, sl: 1612, tp: 1540.2 });
});

test('nothing is remembered for a door that carried no scan levels', () => {
  // A hit the sweep did not price: the ticket drafts its own levels.
  assert.equal(PT.scanLevelsOf(prefill({ symbol: 'ETH/USDT', side: 'SHORT', price: 1582.5, src: 'deepscan' })), null);
  // Levels from another surface are a call's, not the scan's.
  for (const src of ['stream', 'pattern', 'v21', 'v21-90m', 'lookup']) {
    assert.equal(PT.scanLevelsOf(prefill({ ...DOOR, src })), null, src);
  }
  // A market order has no limit to rest.
  assert.equal(PT.scanLevelsOf(prefill({ ...DOOR, orderType: 'market' })), null);
  assert.equal(PT.scanLevelsOf(prefill({ ...DOOR, orderType: undefined })), null);
  // An account read as LIVE gets the ordinary ticket: no paper book to rest on.
  assert.equal(PT.scanLevelsOf(prefill(DOOR, 'LIVE')), null);
  for (const junk of [null, undefined, 'x', 7, [], {}]) assert.equal(PT.scanLevelsOf(junk), null);
});

// ── what the proposal says ────────────────────────────────────────────────

test('the proposal names the scan while the ticket still holds every one of its levels', () => {
  const scan = PT.scanLevelsOf(prefill(DOOR));
  assert.equal(PT.levelsFromOf(scan, BODY), 'deepscan');
  // A margin is the member's to set; it is not one of the scan's levels.
  assert.equal(PT.levelsFromOf(scan, { ...BODY, margin: 50 }), 'deepscan');
});

test('an edited level, side, market or order type is the member\'s own ticket', () => {
  const scan = PT.scanLevelsOf(prefill(DOOR));
  const edits = { entry: 1586.2, sl: 1611.9, tp: 1540, direction: 'LONG', symbol: 'ETC', order_type: 'market' };
  for (const [k, v] of Object.entries(edits)) {
    assert.equal(PT.levelsFromOf(scan, { ...BODY, [k]: v }), null, k);
  }
  // A level the form could not read is not "the same".
  for (const k of ['entry', 'sl', 'tp']) {
    assert.equal(PT.levelsFromOf(scan, { ...BODY, [k]: NaN }), null, k);
    assert.equal(PT.levelsFromOf(scan, { ...BODY, [k]: '1586.1' }), null, `${k} as a string`);
  }
});

test('the word is said only on a paper-only proposal', () => {
  const scan = PT.scanLevelsOf(prefill(DOOR));
  const plain = { ...BODY }; delete plain.paper_only;
  assert.equal(PT.levelsFromOf(scan, plain), null);
  for (const notTrue of [false, 'true', 1, null]) {
    assert.equal(PT.levelsFromOf(scan, { ...BODY, paper_only: notTrue }), null, String(notTrue));
  }
  // And never with nothing remembered.
  for (const none of [null, undefined, {}, 'deepscan']) assert.equal(PT.levelsFromOf(none, BODY), null);
  assert.equal(PT.levelsFromOf(scan, null), null);
});

// ── what the confirm card says ────────────────────────────────────────────

const CARD = { trade_id: 'T1', symbol: 'ETH', direction: 'SHORT', entry: 1586.1, sl: 1612, tp: 1540.2,
  sl_pct: 1.63, tp_pct: 2.89, rr: 1.77, order_type: 'limit', mode: 'PAPER', paper_only: true,
  limit_clock: 'bar_tied' };

test('the clock row is drawn only for a paper limit the bot said rests bar-tied', () => {
  const row = PT.clockRowHtml(CARD, esc);
  assert.match(text(row), /^Limit rests until the close of the first full 4h bar after you confirm \(4 to 8 hours\)$/);
  assert.match(row, /^<div class="kv-row">/);
  for (const [k, v] of [['limit_clock', null], ['limit_clock', undefined], ['limit_clock', 'wall_clock'],
    ['limit_clock', true], ['order_type', 'market'], ['mode', 'LIVE'], ['paper_only', false], ['paper_only', undefined]]) {
    assert.equal(PT.clockRowHtml({ ...CARD, [k]: v }, esc), '', `${k}=${v}`);
  }
  for (const junk of [null, undefined, 'x', []]) assert.equal(PT.clockRowHtml(junk, esc), '');
  assert.throws(() => PT.clockRowHtml(CARD), /escaper/);
});

function el() {
  return { innerHTML: '', textContent: '', classes: new Set(['hidden']), onclick: null, disabled: false,
    classList: { add() {}, remove() {} } };
}

/** The dashboard's confirm card, as written, for a pending trade. */
function modalBody(pt, { withModel = true } = {}) {
  const nodes = {};
  const ctx = {
    esc, fmt: (v, d) => (v == null ? '—' : Number(v).toFixed(d || 2)), fmtMoney: (v) => '$' + Number(v).toFixed(2),
    copilotReviewHtml: () => '', sanitizeBotHtml: (s) => String(s), T: (_k, en) => en, toast: () => {},
    cache: {}, fetchJSON: async () => ({ ok: true, data: {} }), CustomEvent: function () {},
    document: { getElementById: (id) => nodes[id] || (nodes[id] = el()), addEventListener() {}, removeEventListener() {}, dispatchEvent() {} },
    window: { RC: { modalA11y: () => ({ open() {}, close() {} }), postWithStepUp: async () => ({}) },
      ...(withModel ? { PaperTicketModel: PT } : {}) },
  };
  ctx.RC = ctx.window.RC;
  vm.createContext(ctx);
  const block = blockBetween(DASH, '// ── trade confirm modal ─', '// ── trade confirm modal end ─',
    { label: 'the dashboard confirm modal' });
  vm.runInContext(block + '\n;globalThis.__open = openTradeModal;', ctx);
  ctx.__open(pt, () => {});
  return nodes.tradeModalBody.innerHTML;
}

test('the confirm card names the bar-tied clock under the order type, and only then', () => {
  const said = modalBody(CARD);
  const t = text(said);
  assert.match(t, /Limit — rest at entry Limit rests until the close of the first full 4h bar after you confirm \(4 to 8 hours\) Entry \(limit\)/);
  // Every other ticket's card is the card it was.
  const plain = modalBody({ ...CARD, limit_clock: null });
  assert.doesNotMatch(text(plain), /Limit rests until/);
  assert.equal(said.replace(PT.clockRowHtml(CARD, esc), ''), plain, 'the row is the only difference');
  assert.doesNotMatch(text(modalBody({ ...CARD, mode: 'LIVE' })), /Limit rests until/);
  assert.doesNotMatch(text(modalBody({ ...CARD, order_type: 'market' })), /Limit rests until/);
  // A page whose model did not load draws the old card, and does not throw.
  assert.equal(modalBody(CARD, { withModel: false }), plain);
});

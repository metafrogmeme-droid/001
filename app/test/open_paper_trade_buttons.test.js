'use strict';
/**
 * "Open paper trade" on every surface that shows a market, and the paper
 * book's own card (public/js/paper-ticket-model.js, wired in dashboard.js).
 *
 * The owner's report of 19 December 2026: a regular user looking at the
 * Live v2.1 board, the 90m board, a pattern card, a Deep Scan card or a
 * symbol lookup had no way to paper trade what they were looking at, and the
 * signal stream's two buttons left with each call's five-minute window.
 *
 * What is held here, each with its other arm:
 *
 *   - the button is drawn for a signed-in member and for nobody else, and
 *     only for a market it can name;
 *   - THE WORD ON THE BUTTON IS KEPT: "paper" always carries `p: 1` (the
 *     ticket is paper-only, enforced by the bot), and only a mode READ as
 *     LIVE turns it into the ordinary ticket's door. An unread mode is not
 *     LIVE;
 *   - what the ticket reads back is strict: levels ride only as a complete,
 *     correctly ordered set, and a payload nobody can read opens nothing;
 *   - both boards draw the door only beside a side they READ on a reading
 *     that is CURRENT, and a board given no door is the board it always was;
 *   - the stream offers the member's own paper trade once a call's window
 *     has closed, never beside a live call (which has its own two buttons),
 *     an ended call or a locked one;
 *   - a pattern card leans the way its top pattern leans, and stays a card
 *     that opens the symbol detail;
 *   - the paper book card never draws an unread figure as a number, and
 *     offers the re-baseline only when the bot said it can be done.
 *
 * The dashboard's own functions are lifted and run as written, with the real
 * model; a browser drives the whole path in open_paper_trade.smoke.test.js.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const M = require('../public/js/paper-ticket-model');
const SS = require('../public/js/signal-status-model');
const CS = require('../public/js/confidence-score');
const Board = require('../public/js/v21-board-model');
const View90 = require('../public/js/v21-90m-view');
const V21 = require('../lib/v21_signals');
const Access = require('../lib/signal_access');
const site = require('./helpers/v21_site');
const Answers90 = require('./helpers/v21_90m_answers');
const { codeOnly } = require('./helpers/code_only');
const { blockBetween } = require('./helpers/block');

const read = (...p) => fs.readFileSync(path.join(__dirname, '..', ...p), 'utf8');
const RAW = read('public', 'js', 'dashboard.js');
const DASH = codeOnly(RAW);

const esc = (s) => String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
  .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
const unesc = (s) => s.replace(/&quot;/g, '"').replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
const MEMBER = { loggedIn: true, mode: 'PAPER', esc };

/** Every paper-door payload in a piece of markup, parsed. */
function doors(html) {
  return [...html.matchAll(/<button[^>]*data-ppaper="([^"]*)"[^>]*>([^<]*)<\/button>/g)]
    .map((m) => ({ spec: JSON.parse(unesc(m[1])), label: m[2], tag: m[0] }));
}

// ── the model: what a button carries ────────────────────────────────────────

test('a market is named the way the ticket names it, or not at all', () => {
  for (const [given, want] of [['BTC/USDT:USDT', 'BTC'], ['BTC/USDT', 'BTC'], ['BTCUSDT', 'BTC'],
    ['btc', 'BTC'], [' eth ', 'ETH'], ['1000PEPEUSDT', '1000PEPE'], ['USDT', 'USDT'], ['XAUUSDT', 'XAU']]) {
    assert.equal(M.baseOf(given), want, given);
  }
  for (const bad of ['', '   ', 'BTC-USD', 'BTC USDT', '<img>', 'A'.repeat(16), null, undefined, 7, {}, ['BTC']]) {
    assert.equal(M.baseOf(bad), '', JSON.stringify(bad));
  }
});

test('a side is LONG or SHORT, and anything else is no side', () => {
  assert.equal(M.directionOf('long'), 'LONG');
  assert.equal(M.directionOf('SHORT'), 'SHORT');
  assert.equal(M.directionOf(' Buy '), 'LONG');
  assert.equal(M.directionOf('sell'), 'SHORT');
  for (const none of ['', 'flat', 'neutral', 'bullish', null, undefined, 1, true]) {
    assert.equal(M.directionOf(none), null, JSON.stringify(none));
  }
  assert.equal(M.biasDirection([{ signal: 'bullish' }, { signal: 'bearish' }]), 'LONG', 'the TOP pattern');
  assert.equal(M.biasDirection([{ signal: 'bearish' }]), 'SHORT');
  for (const none of [[{ signal: 'neutral' }], [{}], [], null, undefined, 'bullish', [null]]) {
    assert.equal(M.biasDirection(none), null, JSON.stringify(none));
  }
});

test('levels ride only as a complete, correctly ordered set', () => {
  assert.deepEqual(M.levelsOf('LONG', 100, 95, 110), { e: 100, sl: 95, tp: 110 });
  assert.deepEqual(M.levelsOf('SHORT', '100', '105', '90'), { e: 100, sl: 105, tp: 90 });
  // a long whose stop is over its entry, a short whose target is; the boundary
  assert.equal(M.levelsOf('LONG', 100, 105, 110), null);
  assert.equal(M.levelsOf('SHORT', 100, 105, 110), null);
  assert.equal(M.levelsOf('LONG', 100, 100, 110), null, 'a stop AT the entry is not under it');
  assert.equal(M.levelsOf('LONG', 100, 95, 100), null);
  // one missing, unreadable or zero; no side
  for (const [e, sl, tp] of [[100, 95, null], [100, undefined, 110], ['', 95, 110], [0, 95, 110],
    [100, 0, 110], [NaN, 95, 110], [100, 95, Infinity], [true, 95, 110], [100, 95, 'abc']]) {
    assert.equal(M.levelsOf('LONG', e, sl, tp), null, JSON.stringify([e, sl, tp]));
  }
  assert.equal(M.levelsOf(null, 100, 95, 110), null);
});

test('an order type and a placement ride only with a whole set of levels', () => {
  const LEVELS = { symbol: 'ETH/USDT', side: 'SHORT', entry: 1586.1, stop: 1612, target: 1540.2, src: 'deepscan' };
  const ROW = { entry_offset_atr: 0.15, sl_basis: 'cap_pct', sl_pct: 1.633, tp_basis: 'r_multiple', rr: '1.77', symbol: 'x' };
  assert.deepEqual(M.specOf({ ...LEVELS, orderType: 'limit', placement: ROW }),
    { sy: 'ETH', d: 'SHORT', e: 1586.1, sl: 1612, tp: 1540.2, ot: 'limit',
      how: { entry_offset_atr: 0.15, sl_basis: 'cap_pct', sl_pct: 1.633 }, src: 'deepscan' });
  assert.equal(M.specOf({ ...LEVELS, orderType: 'market' }).ot, 'market');
  // A word that is not an order type is not carried, and neither is guessed.
  for (const ot of ['stop', 'LIMIT', '', null, undefined, 1, true]) {
    assert.equal('ot' in M.specOf({ ...LEVELS, orderType: ot }), false, JSON.stringify(ot));
  }
  // No levels on the button (no side, or a stop on the wrong side): the
  // ticket drafts its own, so nothing describing the scan's levels rides.
  for (const input of [{ ...LEVELS, side: null }, { ...LEVELS, stop: 1500 }, { ...LEVELS, target: undefined }]) {
    const spec = M.specOf({ ...input, orderType: 'limit', placement: ROW });
    assert.equal('ot' in spec, false, JSON.stringify(input));
    assert.equal('how' in spec, false, JSON.stringify(input));
    assert.equal('e' in spec, false, JSON.stringify(input));
  }
});

test('a placement is only what was measured: a numeric string, a negative, or an unknown basis is not', () => {
  assert.deepEqual(M.placementOf({ entry_offset_atr: 0.15, sl_basis: 'swing', sl_pct: 1.2 }),
    { entry_offset_atr: 0.15, sl_basis: 'swing', sl_pct: 1.2 });
  // Zero is a measurement (an entry at the scan price), not an absence.
  assert.deepEqual(M.placementOf({ entry_offset_atr: 0, sl_pct: 0 }), { entry_offset_atr: 0, sl_pct: 0 });
  for (const basis of ['swing', 'cap_atr', 'cap_pct']) assert.deepEqual(M.placementOf({ sl_basis: basis }), { sl_basis: basis });
  // Each field stands or falls alone.
  assert.deepEqual(M.placementOf({ entry_offset_atr: '0.15', sl_basis: 'cap_atr', sl_pct: -1 }), { sl_basis: 'cap_atr' });
  assert.deepEqual(M.placementOf({ entry_offset_atr: 0.3, sl_basis: '<b>', sl_pct: NaN }), { entry_offset_atr: 0.3 });
  for (const none of [null, undefined, 'x', [], {}, { sl_basis: 'structure' }, { entry_offset_atr: Infinity },
    { entry_offset_atr: -0.1 }, { sl_pct: '2' }, { sl_pct: true }]) {
    assert.equal(M.placementOf(none), null, JSON.stringify(none));
  }
});

test('signed out, or with no market it can name, there is no button', () => {
  assert.equal(M.buttonHtml({ symbol: 'BTCUSDT', side: 'long' }, { loggedIn: false, mode: 'PAPER', esc }), '');
  for (const notTrue of [undefined, null, 1, 'yes', {}]) {
    assert.equal(M.buttonHtml({ symbol: 'BTCUSDT' }, { loggedIn: notTrue, mode: 'PAPER', esc }), '');
  }
  assert.equal(M.buttonHtml({ symbol: '' }, MEMBER), '');
  assert.equal(M.buttonHtml({ symbol: 'BTC USD' }, MEMBER), '');
  assert.equal(M.buttonHtml(null, MEMBER), '');
  // ...and the other arm: the same call, signed in, draws one.
  assert.equal(doors(M.buttonHtml({ symbol: 'BTCUSDT', side: 'long' }, MEMBER)).length, 1);
  assert.throws(() => M.buttonHtml({ symbol: 'BTC' }, { loggedIn: true }), /escaper/);
});

test('the word on the button is kept: paper carries p:1, and only a mode READ as LIVE is the ordinary ticket', () => {
  for (const mode of ['PAPER', null, undefined, '', 'MIXED', 'live', 'UNKNOWN', 0]) {
    const [door] = doors(M.buttonHtml({ symbol: 'ETHUSDT', side: 'short', src: 'v21' }, { loggedIn: true, mode, esc }));
    assert.equal(door.label, 'Open paper trade', JSON.stringify(mode));
    assert.equal(door.spec.p, 1, JSON.stringify(mode));
    assert.match(door.tag, /can never place a live order/);
  }
  const [live] = doors(M.buttonHtml({ symbol: 'ETHUSDT', side: 'short', src: 'v21' }, { loggedIn: true, mode: 'LIVE', esc }));
  assert.equal(live.label, 'Open trade ticket');
  assert.equal(live.spec.p, 0);
  // The attribute's own name holds the word, so read what a person reads: the
  // label and the tooltip.
  const liveTitle = /title="([^"]*)"/.exec(live.tag)[1];
  assert.doesNotMatch(live.label + ' ' + liveTitle, /paper/i, 'a ticket that may place live does not say paper');
  assert.match(liveTitle, /LIVE mode/);
  assert.deepEqual(live.spec, { sy: 'ETH', d: 'SHORT', src: 'v21', p: 0 });
});

test('the payload is the market, the side, and only what the surface really had', () => {
  const spec = (input) => doors(M.buttonHtml(input, MEMBER))[0].spec;
  assert.deepEqual(spec({ symbol: 'BTCUSDT', side: 'long', src: 'v21' }), { sy: 'BTC', d: 'LONG', src: 'v21', p: 1 });
  // a card's printed price is a reference, kept only when there are no levels
  assert.deepEqual(spec({ symbol: 'SOL/USDT', price: 71.4, src: 'deepscan' }),
    { sy: 'SOL', px: 71.4, src: 'deepscan', p: 1 });
  assert.deepEqual(spec({ symbol: 'SOL/USDT', side: 'LONG', entry: 71, stop: 70, target: 76, price: 71.4, src: 'stream' }),
    { sy: 'SOL', d: 'LONG', e: 71, sl: 70, tp: 76, src: 'stream', p: 1 });
  // half a set of levels is none, and a price nobody read is not a zero
  assert.deepEqual(spec({ symbol: 'SOL', side: 'LONG', entry: 71, stop: 70, price: null }), { sy: 'SOL', d: 'LONG', p: 1 });
  assert.deepEqual(spec({ symbol: 'SOL', price: 0 }), { sy: 'SOL', p: 1 });
  // a source this page does not have is dropped, not echoed
  assert.deepEqual(spec({ symbol: 'SOL', src: '"><script>' }), { sy: 'SOL', p: 1 });
});

test('the markup cannot be broken out of by what it carries', () => {
  const html = M.buttonHtml({ symbol: 'BTC', side: 'long' }, { ...MEMBER, cls: 'x" onclick="alert(1)' });
  assert.doesNotMatch(html, /onclick/);
  assert.match(html, /class="btn btn--sm"/, 'a class it cannot read is the default one');
  assert.match(M.buttonHtml({ symbol: 'BTC' }, { ...MEMBER, cls: 'rc90-view' }), /class="rc90-view"/);
  assert.match(html, /^<button type="button" /, 'a button, which the card\'s click-to-open ignores');
  assert.doesNotMatch(html, /data-live-until/, 'it does not expire with a call\'s window');
});

// ── the model: what the ticket reads back ───────────────────────────────────

test('a button\'s payload reads back as the ticket\'s prefill', () => {
  const round = (input, opts = MEMBER) => M.prefillOf(JSON.stringify(doors(M.buttonHtml(input, opts))[0].spec));
  assert.deepEqual(round({ symbol: 'BTCUSDT', side: 'long', src: 'v21' }),
    { sy: 'BTC', d: 'LONG', paper: true, src: 'v21', draft: true, px: null });
  assert.deepEqual(round({ symbol: 'SOL/USDT', price: 71.4, src: 'deepscan' }),
    { sy: 'SOL', d: null, paper: true, src: 'deepscan', draft: true, px: 71.4 });
  assert.deepEqual(round({ symbol: 'SOL', side: 'SHORT', entry: 71, stop: 73, target: 66, src: 'stream' }),
    { sy: 'SOL', d: 'SHORT', paper: true, src: 'stream', draft: false, px: null, e: 71, sl: 73, tp: 66 });
  assert.equal(round({ symbol: 'BTC', side: 'long' }, { loggedIn: true, mode: 'LIVE', esc }).paper, false);
});

test('it is paper unless the payload says a literal p:0, and unreadable opens nothing', () => {
  for (const p of [1, undefined, null, '0', false, true, 2, 'no']) {
    assert.equal(M.prefillOf(JSON.stringify({ sy: 'BTC', p })).paper, true, JSON.stringify(p));
  }
  assert.equal(M.prefillOf(JSON.stringify({ sy: 'BTC', p: 0 })).paper, false);
  for (const bad of ['', '{', 'null', '[]', '"BTC"', '7', '{}', '{"sy":""}', '{"sy":"BTC USD"}', '{"sy":7}', null, undefined]) {
    assert.equal(M.prefillOf(bad), null, String(bad));
  }
  // forged levels in the wrong order are dropped and the ticket drafts its own
  const forged = M.prefillOf(JSON.stringify({ sy: 'BTC', d: 'LONG', e: 100, sl: 120, tp: 130 }));
  assert.equal(forged.draft, true);
  assert.equal('e' in forged, false);
});

test('an order type and a placement read back with the levels they describe, and never without', () => {
  const wire = (o) => JSON.parse(JSON.stringify(M.prefillOf(JSON.stringify(o))));
  const base = { sy: 'ETH', d: 'SHORT', e: 1586.1, sl: 1612, tp: 1540.2, src: 'deepscan', p: 1 };
  const how = { entry_offset_atr: 0.15, sl_basis: 'cap_pct', sl_pct: 1.633 };
  assert.deepEqual(wire({ ...base, ot: 'limit', how }),
    { sy: 'ETH', d: 'SHORT', paper: true, src: 'deepscan', draft: false, px: null,
      e: 1586.1, sl: 1612, tp: 1540.2, ot: 'limit', how });
  // A payload that says neither carries neither: the form keeps its own order type.
  const plain = wire(base);
  assert.equal('ot' in plain, false);
  assert.equal('how' in plain, false);
  // Forged or unreadable words are dropped one by one, and the levels stay.
  const forged = wire({ ...base, ot: 'stop-market', how: { entry_offset_atr: '9', sl_basis: '"><script>', sl_pct: 2 } });
  assert.equal('ot' in forged, false);
  assert.deepEqual(forged.how, { sl_pct: 2 });
  assert.equal(forged.e, 1586.1);
  assert.equal('how' in wire({ ...base, how: 'swing' }), false);
  // Levels in the wrong order are dropped, and what described them goes too.
  const drafted = wire({ ...base, sl: 1500, ot: 'limit', how });
  assert.equal(drafted.draft, true);
  assert.equal('ot' in drafted, false);
  assert.equal('how' in drafted, false);
  // p:0 (an account read as LIVE) carries the same levels to the ordinary ticket.
  assert.deepEqual(wire({ ...base, p: 0, ot: 'limit', how }),
    { sy: 'ETH', d: 'SHORT', paper: false, src: 'deepscan', draft: false, px: null,
      e: 1586.1, sl: 1612, tp: 1540.2, ot: 'limit', how });
});

test('the ticket says what it did with the prefill, and that nothing is placed', () => {
  const p = { sy: 'ETH', d: 'SHORT', paper: true, draft: true };
  assert.match(M.prefillMessage(p, 'live'), /^ETH SHORT drafted at the live price\..*paper trade\. Nothing is placed yet\.$/);
  assert.match(M.prefillMessage(p, 'reference'), /price on the card: no live price could be read/);
  assert.match(M.prefillMessage(p, 'none'), /No live price could be read: set entry, stop and target/);
  assert.match(M.prefillMessage({ ...p, draft: false }, 'levels'), /filled in from the call/);
  // A call's levels read exactly as before, whatever else is handed in.
  assert.equal(M.prefillMessage({ ...p, draft: false, src: 'stream' }, 'levels'),
    'ETH SHORT filled in from the call. Review, then place your paper trade. Nothing is placed yet.');
  // A scan's levels say they are the scan's, the order type they came with,
  // and how they were placed when the page has the words.
  const scan = { ...p, draft: false, src: 'deepscan', ot: 'limit' };
  assert.equal(M.prefillMessage(scan, 'levels', 'Limit, 0.15×ATR back · Swing stop, 1.20% away'),
    'ETH SHORT filled in from the scan\'s levels as a limit order (Limit, 0.15×ATR back · Swing stop, 1.20% away). '
    + 'Review, then place your paper trade. Nothing is placed yet.');
  assert.equal(M.prefillMessage(scan, 'levels', ''),
    'ETH SHORT filled in from the scan\'s levels as a limit order. Review, then place your paper trade. Nothing is placed yet.');
  assert.equal(M.prefillMessage({ ...scan, ot: undefined, paper: false }, 'levels'),
    'ETH SHORT filled in from the scan\'s levels. Review, then place your trade. Nothing is placed yet.');
  // A drafted ticket has no scan levels to describe, so it says nothing of them.
  assert.ok(!/ATR/.test(M.prefillMessage({ ...p, src: 'deepscan' }, 'live', 'Limit, 0.15×ATR back')));
  assert.match(M.prefillMessage({ sy: 'ETH', d: null, paper: false, draft: true }, 'live'), /^ETH drafted.*review your trade\./);
  assert.match(M.TICKET_NOTE, /can only fill your own paper book/);
});

// ── the v2.1 board ──────────────────────────────────────────────────────────

const SNAP = site.FIXTURE.snapshot;
const wire = (x) => JSON.parse(JSON.stringify(x));
function v21Answer(who, nowMs = SNAP.now_ms) {
  const reading = V21.readBoard({ v21: SNAP }, true, nowMs);
  assert.notEqual(reading.state, 'unreadable');
  return wire({ state: reading.state, v21: Access.v21BoardFor(who === 'member', reading.board) });
}
const paperButton = (m) => M.buttonHtml({ symbol: m.symbol, side: m.side, src: 'v21' }, MEMBER);
const rowOf = (html, symbol) => html.split('<tr data-v21="' + symbol + '">')[1].split('</tr>')[0];

test('the v2.1 board draws the door beside every side it read, and only there', () => {
  const answer = v21Answer('member');
  const html = Board.boardHtml(answer, { paperButton });
  const read = answer.v21.rows.filter((r) => r.state === 'read' && (r.side === 'long' || r.side === 'short'));
  const unread = answer.v21.rows.filter((r) => r.state !== 'read');
  assert.ok(read.length >= 3 && unread.length >= 1, 'the fixture holds read rows and rows that were not');
  for (const r of read) {
    const [door] = doors(rowOf(html, r.symbol));
    assert.ok(door, r.symbol);
    assert.deepEqual(door.spec, { sy: r.base, d: r.side === 'long' ? 'LONG' : 'SHORT', src: 'v21', p: 1 }, r.symbol);
  }
  for (const r of unread) assert.deepEqual(doors(rowOf(html, r.symbol)), [], r.symbol);
  assert.equal(doors(html).length, read.length);
  // the table stays a table: every row has the seventh cell, and the header one
  assert.match(html, /<th>Entry<\/th><th class="r"><\/th><\/tr>/);
  assert.match(html, /<td colspan="7" class="muted small">/);
  assert.doesNotMatch(html, /colspan="6"/);
});

test('a v2.1 board that is not current, or could not be refreshed, offers no door', () => {
  const stale = v21Answer('member', SNAP.fresh_until_ms + 1);
  assert.notEqual(stale.state, 'read', 'the fixture produces a reading that is not current');
  assert.deepEqual(doors(Board.boardHtml(stale, { paperButton })), []);
  assert.deepEqual(doors(Board.boardHtml(v21Answer('member'), { paperButton, refreshFailed: true })), []);
});

test('a board given no door is the board it always was', () => {
  const answer = v21Answer('member');
  assert.equal(Board.boardHtml(answer, {}), Board.boardHtml(answer));
  assert.equal(Board.boardHtml(answer, { paperButton: 'yes' }), Board.boardHtml(answer));
  assert.doesNotMatch(Board.boardHtml(answer), /data-ppaper|colspan="7"/);
  // a door that answers nothing (a visitor's page) leaves an empty cell, no button
  assert.deepEqual(doors(Board.boardHtml(answer, { paperButton: () => '' })), []);
  assert.deepEqual(doors(Board.boardHtml(answer, { paperButton: () => null })), []);
});

test('the board\'s loader hands the door through, and withholds it on a failed refresh', async () => {
  const answer = v21Answer('member');
  const load = Board.panelLoader({ paperButton });
  const first = await load(async () => answer);
  assert.equal(first, Board.boardHtml(answer, { paperButton }));
  assert.ok(doors(first).length > 0);
  const failed = await load(async () => { throw new Error('no network'); });
  assert.match(failed, /Not refreshed/);
  assert.deepEqual(doors(failed), []);
  // and a loader given nothing is the loader it always was
  assert.equal(await Board.panelLoader()(async () => answer), Board.boardHtml(answer));
});

// ── the 90m board ───────────────────────────────────────────────────────────

const FIX90 = path.join(__dirname, '..', '..', 'tests', 'fixtures', 'v21_90m');
const SNAP90 = JSON.parse(fs.readFileSync(path.join(FIX90, 'web_snapshot.json'), 'utf8')).snapshot;
const WORDS90 = JSON.parse(fs.readFileSync(path.join(FIX90, 'web_words.json'), 'utf8'));
const stats90 = (at) => ({ ok: true, status: 200, unreadable: false, data: Answers90.statsAnswer(at, SNAP90) });
const button90 = (m) => M.buttonHtml({ symbol: m.symbol, side: m.side, src: 'v21-90m' }, { ...MEMBER, cls: 'rc90-view' });

test('the 90m board draws the door beside every side a member reads, and nowhere else', () => {
  const at = WORDS90.at_ms;
  const answer = Answers90.boardAnswer(true, at, SNAP90);
  assert.equal(answer.v21_90m.state, 'read', 'the fixture is a current reading');
  const html = View90.boardHtml(answer, stats90(at), { paperButton: button90 });
  const read = answer.v21_90m.rows.filter((r) => r.state === 'read' && (r.side === 'long' || r.side === 'short'));
  assert.ok(read.length >= 2 && read.length < answer.v21_90m.rows.length, 'read rows and at least one that was not');
  const drawn = doors(html);
  assert.deepEqual(drawn.map((d) => d.spec.sy).sort(), read.map((r) => M.baseOf(r.symbol)).sort());
  for (const d of drawn) {
    assert.equal(d.spec.src, 'v21-90m');
    assert.equal(d.spec.p, 1);
    assert.match(d.tag, /class="rc90-view"/);
  }
  // given no door, the view is the view it always was
  assert.equal(View90.boardHtml(answer, stats90(at)), View90.boardHtml(answer, stats90(at), {}));
  assert.doesNotMatch(View90.boardHtml(answer, stats90(at)), /data-ppaper/);
});

test('a 90m board that is not current, or is a visitor\'s, offers no door', () => {
  const late = SNAP90.fresh_until_ms + 1;
  const stale = Answers90.boardAnswer(true, late, SNAP90);
  assert.notEqual(stale.v21_90m.state, 'read');
  assert.deepEqual(doors(View90.boardHtml(stale, stats90(late), { paperButton: button90 })), []);
  const visitor = Answers90.boardAnswer(false, WORDS90.at_ms, SNAP90);
  assert.deepEqual(doors(View90.boardHtml(visitor, stats90(WORDS90.at_ms), { paperButton: button90 })), [],
    'a locked row names no side to trade');
});

// ── the dashboard's own functions, as written ───────────────────────────────

const DOOR_BLOCK = blockBetween(RAW, '// ── the "Open paper trade" door: start',
  '// ── the "Open paper trade" door: end', { label: 'the paper door' });
const READ_MODE = blockBetween(RAW, 'function readMode(pf) {', "if (pf.mode === 'PAPER') return 'PAPER';\n    return null;\n  }",
  { pad: "if (pf.mode === 'PAPER') return 'PAPER';\n    return null;\n  }".length, label: 'readMode' });

function page({ loggedIn = true, portfolio = null, model = M } = {}) {
  const ctx = {
    self: model ? { PaperTicketModel: model } : {},
    LOGGED_IN: loggedIn, cache: { portfolio }, esc,
    toasts: [], closed: 0, shown: [], asked: 0,
    location: { hash: '#signals' },
  };
  ctx.toast = (m) => ctx.toasts.push(m);
  // The page's translator, answering its English fallback.
  ctx.T = (key, fallback) => fallback;
  ctx.closeSymModal = () => { ctx.closed += 1; };
  ctx.showView = (v) => ctx.shown.push(v);
  ctx.getPortfolio = () => { ctx.asked += 1; return Promise.resolve(null); };
  vm.createContext(ctx);
  vm.runInContext(`${READ_MODE}\n${DOOR_BLOCK}\nthis.paperDoorButton = paperDoorButton;`
    + 'this.openPaperTicket = openPaperTicket; this.warmPaperDoorMode = warmPaperDoorMode;', ctx);
  return ctx;
}
const LIVE_PF = { mode: 'LIVE' };
const PAPER_PF = { mode: 'PAPER' };

test('the page draws the door from this account\'s own mode, as last read', () => {
  const input = { symbol: 'BTCUSDT', side: 'long', src: 'v21' };
  assert.equal(doors(page({ portfolio: PAPER_PF }).paperDoorButton(input))[0].label, 'Open paper trade');
  assert.equal(doors(page({ portfolio: null }).paperDoorButton(input))[0].label, 'Open paper trade', 'unread is not LIVE');
  // a portfolio the bot never answered for is unread too
  assert.equal(doors(page({ portfolio: { mode: 'LIVE', stale: true } }).paperDoorButton(input))[0].spec.p, 1);
  const live = doors(page({ portfolio: LIVE_PF }).paperDoorButton(input))[0];
  assert.equal(live.label, 'Open trade ticket');
  assert.equal(live.spec.p, 0);
  assert.equal(page({ loggedIn: false, portfolio: PAPER_PF }).paperDoorButton(input), '', 'a visitor');
  assert.equal(page({ model: null }).paperDoorButton(input), '', 'a model that did not load names no door');
});

test('a click opens the Trade view with the prefill, and an unreadable payload opens nothing', () => {
  const button = (value) => ({ getAttribute: (k) => (k === 'data-ppaper' ? value : null) });
  const ctx = page();
  const [door] = doors(ctx.paperDoorButton({ symbol: 'ETH/USDT', side: 'SHORT', price: 2400, src: 'deepscan' }));
  ctx.openPaperTicket(button(JSON.stringify(door.spec)));
  assert.deepEqual(wire(ctx.tradePrefill), { sy: 'ETH', d: 'SHORT', paper: true, src: 'deepscan', draft: true, px: 2400 });
  assert.equal(ctx.location.hash, '#trade');
  assert.equal(ctx.closed, 1, 'the symbol modal, if it was open, is closed');
  assert.deepEqual(ctx.toasts, []);

  // already on the Trade view: the view is drawn again so the prefill lands
  const there = page();
  there.location.hash = '#trade';
  there.openPaperTicket(button(JSON.stringify({ sy: 'BTC', p: 1 })));
  assert.deepEqual(there.shown, ['trade']);

  for (const bad of ['{', '{}', '{"sy":"B T C"}', null]) {
    const none = page();
    none.openPaperTicket(button(bad));
    assert.equal(none.tradePrefill, undefined, String(bad));
    assert.equal(none.location.hash, '#signals', 'nothing opened');
    assert.equal(none.toasts.length, 1);
  }
});

test('the mode is warmed once for a member and never for a visitor', () => {
  const member = page({ portfolio: null });
  member.warmPaperDoorMode();
  assert.equal(member.asked, 1);
  const held = page({ portfolio: PAPER_PF });
  held.warmPaperDoorMode();
  assert.equal(held.asked, 0, 'already read');
  const visitor = page({ loggedIn: false });
  visitor.warmPaperDoorMode();
  assert.equal(visitor.asked, 0);
});

/** A function or arrow body, by brace depth from its head. */
function lift(src, head) {
  const a = src.indexOf(head);
  assert.ok(a >= 0, `${head} moved`);
  assert.equal(src.indexOf(head, a + 1), -1, `${head} matches twice`);
  let depth = 0; let i = src.indexOf('{', a);
  for (; i < src.length; i++) {
    if (src[i] === '{') depth += 1;
    else if (src[i] === '}') { depth -= 1; if (depth === 0) break; }
  }
  return src.slice(a, i + 1);
}

async function streamRows(rows, ctx) {
  const body = lift(DASH, "renderPanel(C('stream'), async () =>").replace(/^renderPanel\(C\('stream'\), /, '');
  Object.assign(ctx, {
    JSON, Date, T: (k, d) => d, fetchJSON: async () => ({ ok: true, data: { signals: rows } }), mustRead: () => {},
    dirChip: (d) => `[${d}]`, fmtPrice: (p) => String(p), fmtAgo: () => 'now', rrCell: () => '',
    dsBase: (s) => String(s), dsContract: (s) => String(s),
    lockedStreamRow: (s) => `<tr data-locked="${s.symbol}"></tr>`, teaserCta: () => '',
  });
  ctx.self.SignalStatusModel = SS;
  ctx.self.RCConfidenceScore = { text: () => '70' };
  vm.runInContext(lift(DASH, 'function liveLeft(s)'), ctx);
  return vm.runInContext(`(${body})`, ctx)();
}
const call = (over) => Object.assign({ signal_key: 'k', symbol: 'BTC/USDT', direction: 'LONG', status: 'NEW',
  entry_price: 100, stop_loss: 95, take_profit: 110, created_at: new Date().toISOString(),
  expires_at: new Date(Date.now() + 4 * 60000).toISOString() }, over);
const PAST = new Date(Date.now() - 60000).toISOString();
const STREAM = [
  call({ signal_key: 'live', symbol: 'AAA/USDT' }),
  call({ signal_key: 'closed', symbol: 'BBB/USDT', direction: 'SHORT', expires_at: PAST }),
  call({ signal_key: 'nowin', symbol: 'CCC/USDT', expires_at: null }),
  call({ signal_key: 'filled', symbol: 'DDD/USDT', status: 'OPEN', expires_at: PAST }),
  call({ signal_key: 'ended', symbol: 'EEE/USDT', status: 'STOP', expires_at: PAST }),
  call({ signal_key: 'scored', symbol: 'FFF/USDT', outcome: 'WIN', expires_at: PAST }),
  call({ signal_key: 'locked', symbol: 'GGG/USDT', locked: true, expires_at: PAST }),
];

test('past its window an open signal keeps one clear door, and no other row gains one', async () => {
  const html = await streamRows(STREAM, page({ portfolio: PAPER_PF }));
  const drawn = doors(html);
  assert.deepEqual(drawn.map((d) => d.spec.sy), ['BBB', 'CCC', 'DDD'],
    'the calls still open with no window left: not the live one, the ended ones or the locked one');
  assert.deepEqual(drawn[0].spec, { sy: 'BBB', d: 'SHORT', src: 'stream', p: 1 },
    'the market and the side; the call\'s own levels are no longer the bot\'s to confirm');
  for (const d of drawn) {
    assert.equal(d.label, 'Open paper trade');
    assert.doesNotMatch(d.tag, /data-live-until/);
  }
  // the live call keeps its own two buttons and nothing else
  const trades = [...html.matchAll(/data-ptrade='([^']*)'/g)].map((m) => JSON.parse(m[1].replace(/&quot;/g, '"')).sy);
  assert.deepEqual(trades, ['AAA/USDT']);
  assert.match(html, /data-locked="GGG\/USDT"/);
});

test('a visitor\'s stream gains nothing, and an operator in LIVE mode gets the ordinary ticket', async () => {
  assert.deepEqual(doors(await streamRows(STREAM, page({ loggedIn: false }))), []);
  const live = doors(await streamRows(STREAM, page({ portfolio: LIVE_PF })));
  assert.deepEqual(live.map((d) => [d.label, d.spec.p]), [['Open trade ticket', 0], ['Open trade ticket', 0], ['Open trade ticket', 0]]);
});

function card(hit, ctx) {
  const END = '${mini}\n    </div>`;\n  }';
  const block = blockBetween(RAW, 'function deepScanCard(h) {', END, { pad: END.length, label: 'deepScanCard' });
  Object.assign(ctx, { fmt: (v) => String(v), fmtPrice: (v) => String(v), _dsSigCol: () => 'var(--x)',
    _dsArrow: () => '', dsBase: (s) => String(s).replace(/\/?USDT.*/, '') });
  ctx.self.RCConfidenceScore = CS;
  vm.runInContext(`${block}\nthis.deepScanCard = deepScanCard;`, ctx);
  return ctx.deepScanCard(hit);
}
const HIT = { symbol: 'ETH/USDT', price: 2400.5, chg: 1.2, rsi: 55, candle_patterns: {},
  chart_patterns: [{ name: 'Bull Flag', signal: 'bullish', confidence: 70 }, { name: 'Wedge', signal: 'bearish', confidence: 40 }] };

test('a pattern card leans the way its top pattern leans, and carries the price it printed', () => {
  const lean = (patterns) => doors(card({ ...HIT, chart_patterns: patterns }, page({ portfolio: PAPER_PF })))[0].spec;
  assert.deepEqual(lean(HIT.chart_patterns), { sy: 'ETH', d: 'LONG', px: 2400.5, src: 'deepscan', p: 1 });
  assert.deepEqual(lean([{ name: 'Head', signal: 'bearish', confidence: 60 }]),
    { sy: 'ETH', d: 'SHORT', px: 2400.5, src: 'deepscan', p: 1 });
  assert.deepEqual(lean([{ name: 'Range', signal: 'neutral', confidence: 60 }]), { sy: 'ETH', px: 2400.5, src: 'deepscan', p: 1 });
  assert.deepEqual(lean([]), { sy: 'ETH', px: 2400.5, src: 'deepscan', p: 1 });
  // a card with no price printed carries none: absent is not zero
  const bare = doors(card({ symbol: 'ETH/USDT', chart_patterns: [], candle_patterns: {} }, page({ portfolio: PAPER_PF })))[0].spec;
  assert.deepEqual(bare, { sy: 'ETH', src: 'deepscan', p: 1 });
});

test('the card is still the card: it opens the symbol detail, and the door is a button inside it', () => {
  const html = card(HIT, page({ portfolio: PAPER_PF }));
  assert.match(html, /^<div class="ds-card" data-sym="ETH\/USDT" role="button" tabindex="0"/);
  assert.equal(doors(html).length, 1);
  assert.equal(card(HIT, page({ loggedIn: false })).includes('data-ppaper'), false, 'a visitor\'s card has no door');
  // The card's click-to-open ignores buttons, so the two do not collide; and
  // the door is asked first, before the symbol modal swallows the click of a
  // card drawn inside it.
  const handler = lift(DASH, "document.body.addEventListener('click', (e) => {");
  const door = handler.indexOf("const ppaper = e.target.closest('[data-ppaper]');");
  const modal = handler.indexOf("if (e.target.closest('#symModal .modal-card')) return;");
  assert.ok(door > 0 && modal > door, 'the paper door is read before the modal\'s early return');
  assert.match(handler.slice(door, modal), /if \(ppaper\) \{ openPaperTicket\(ppaper\); return; \}/);
  assert.match(handler, /if \(el && !e\.target\.closest\('a, button'\)\) openSymbol\(/);
  // Enter on the card opens the detail only when the CARD is the target.
  assert.match(DASH, /e\.target\.matches\('\[data-sym\]\[role="button"\]'\)/);
});

test('the symbol lookup keeps the door when it found no pattern', () => {
  const lookup = lift(DASH, 'async function lookup() {');
  assert.match(lookup, /const lookDoor = empty \? paperDoorButton\(\{ symbol: hit\.symbol, price: hit\.price, src: 'lookup' \}\) : '';/);
  assert.match(lookup, /: deepScanCard\(hit\);/, 'and a lookup that found patterns draws the card, which carries it');
});

// ── the ticket ──────────────────────────────────────────────────────────────

test('a paper-only ticket says so, proposes as one, and falls back when the bot refuses it', () => {
  const submit = lift(DASH, "document.getElementById('ticketForm').addEventListener('submit', async (e) => {");
  assert.match(submit, /if \(ticketPaperOnly\) body\.paper_only = true;/);
  const flag = submit.indexOf('body.paper_only = true');
  const post = submit.indexOf("fetchJSON('/api/trade/propose'");
  assert.ok(flag > 0 && post > flag, 'the flag is on the body before it is sent');
  assert.match(submit, /if \(!r\.ok && r\.data\?\.error === 'paper_only_not_paper'\) \{[\s\S]*?setPaperOnly\(false\);[\s\S]*?return;\s*\}/);
  // nothing else sets the flag: only a prefill that came from the paper door
  const sets = [...DASH.matchAll(/setPaperOnly\(([^)]*)\)/g)].map((m) => m[1]);
  assert.deepEqual(sets.sort(), ['false', 'false', 'on', "p.paper === true"].sort());
  assert.match(DASH, /if \(typeof p\.paper === 'boolean'\) applyPaperDoor\(p\);/);
  assert.match(DASH, /let ticketPaperOnly = false;/);
  // the page itself: the note is in the form, hidden until the flag is set
  assert.match(RAW, /<p id="tPaperNote" class="small" role="note" hidden>/);
});

test('no door on this page is an inline handler, and the model is loaded before the dashboard', () => {
  assert.doesNotMatch(read('public', 'js', 'paper-ticket-model.js'), /\son[a-z]+=/);
  const html = read('public', 'dashboard.html');
  const model = html.indexOf('/js/paper-ticket-model.js?v=');
  const dash = html.indexOf('/js/dashboard.js?v=');
  assert.ok(model > 0 && dash > model, 'paper-ticket-model.js is on the page, before dashboard.js');
});

// ── the paper book card ─────────────────────────────────────────────────────

const money = (v) => '$' + Number(v).toFixed(2);
const LOCKED = { readable: true, open_positions: 0, resting_limits: 0, balance_usd: 9342.59,
  peak_equity_usd: 10777.4, drawdown_pct: 13.31, limit_pct: 10, breaker_active: true, breaker_cause: 'drawdown',
  error: '', flat: true, drawdown_locked: true, can_rebaseline: true };
const bookHtml = (book) => M.bookHtml({ paper_book: book }, esc, money);
const text = (html) => html.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim();

test('the production lock is drawn as a lock, with the way out', () => {
  const html = bookHtml(LOCKED);
  assert.match(html, /<span class="chip chip--warn">LOCKED<\/span>/);
  assert.match(text(html), /Paper balance \$9342\.59/);
  assert.match(text(html), /Drawdown mark \(the high it is measured from\) \$10777\.40/);
  assert.match(text(html), /Drawdown 13\.3% of a 10\.0% limit/);
  assert.match(text(html), /Open paper positions 0/);
  assert.match(html, /<button class="btn btn--sm btn--primary" type="button" data-paper-reset="1">Re-baseline paper book<\/button>/);
  assert.match(text(html), /Paper only: nothing live is touched/);
});

test('with a position open the card says to close it, and offers no button', () => {
  const html = bookHtml({ ...LOCKED, open_positions: 2, flat: false, can_rebaseline: false });
  assert.match(text(html), /once it is flat: close your open paper positions first/);
  assert.doesNotMatch(html, /data-paper-reset/);
  assert.match(text(html), /Open paper positions 2/);
});

test('a clear book is not coloured, and offers the button only when there is a mark to move', () => {
  const clear = bookHtml({ ...LOCKED, breaker_active: false, breaker_cause: '', drawdown_pct: 0, peak_equity_usd: 9342.59, drawdown_locked: false });
  assert.match(clear, /<span class="chip ">CLEAR<\/span>/);
  assert.doesNotMatch(clear, /data-paper-reset/, 'nothing to re-baseline at a measured 0%');
  const under = bookHtml({ ...LOCKED, breaker_active: false, breaker_cause: '', drawdown_pct: 4.2, drawdown_locked: false });
  assert.match(under, /data-paper-reset/, 'flat and under an old high, inside the limit');
  const paused = bookHtml({ ...LOCKED, breaker_cause: 'manual', drawdown_pct: 1, drawdown_locked: false });
  assert.match(paused, /PAUSED/);
  assert.match(text(paused), /a reason a re-baseline does not clear \(manual\)/);
});

test('a figure the bot did not send is "not read", never a zero, and the chip is not coloured', () => {
  const html = bookHtml({ readable: true, open_positions: null, resting_limits: null, balance_usd: null,
    peak_equity_usd: undefined, drawdown_pct: null, limit_pct: null, breaker_active: null, flat: null,
    drawdown_locked: null, can_rebaseline: false });
  assert.match(html, /<span class="chip ">NOT READ<\/span>/);
  // Five figures now: balance, mark, drawdown, open positions and the
  // resting paper limit count (paper_rows_beside_positions.test.js).
  assert.equal((text(html).match(/not read/g) || []).length, 5, text(html));
  assert.doesNotMatch(text(html), /\$0|0\.0%| 0 /);
  assert.doesNotMatch(html, /data-paper-reset/);
});

test('an answer that is not a read book is thrown, so the panel paints its error', () => {
  for (const bad of [null, undefined, {}, { paper_book: null }, { paper_book: { readable: false, error: 'OSError' } },
    { error: 'paper_book_unreadable' }, { paper_book: [] }, 'ok']) {
    assert.throws(() => M.bookHtml(bad, esc, money), /paper book unreadable/, JSON.stringify(bad));
  }
  assert.throws(() => M.bookHtml({ paper_book: LOCKED }), /escaper/);
});

test('only the bot\'s own "rebaselined" is a success', () => {
  const ok = (data, status = 200) => ({ ok: status < 300, status, data });
  assert.deepEqual(M.resetNotice(ok({ paper_reset: { status: 'rebaselined', breaker: 'cleared' } })),
    [true, 'Paper book re-baselined to your current paper balance. The paper drawdown lock is cleared.']);
  assert.match(M.resetNotice(ok({ paper_reset: { status: 'rebaselined', breaker: 'kept:manual' } }))[1], /still on for another reason \(manual\)/);
  assert.match(M.resetNotice(ok({ paper_reset: { status: 'rebaselined', breaker: 'unread' } }))[1], /could not be read: try a paper trade/);
  assert.equal(M.resetNotice(ok({ paper_reset: { status: 'rebaselined', breaker: 'not_tripped' } }))[1],
    'Paper book re-baselined to your current paper balance.');
  const notFlat = M.resetNotice(ok({ paper_reset: { status: 'not_flat', open_positions: 1 } }, 409));
  assert.deepEqual(notFlat, [false, 'Not re-baselined: your paper book has 1 open position. Close them first. Nothing was changed.']);
  for (const [answer, word] of [
    [ok({ paper_reset: { status: 'unreadable' } }, 502), /could not be read/],
    [ok({ error: 'rate limited' }, 429), /Too many tries/],
    [ok({ error: 'forbidden' }, 403), /cannot re-baseline/],
    [ok({ error: 'Bot gateway error' }, 502), /could not be confirmed, so treat it as not done/],
    [ok({}, 200), /could not be confirmed/],
    [ok({ paper_reset: { status: 'done' } }, 200), /could not be confirmed/],
    [null, /could not be confirmed/],
  ]) {
    const [good, said] = M.resetNotice(answer);
    assert.equal(good, false, JSON.stringify(answer));
    assert.match(said, word, JSON.stringify(answer));
  }
});

test('the paper book panel guards its one read, and the reset is the caller\'s own route', () => {
  const draw = lift(DASH, 'function drawPaperBook(notice) {');
  assert.match(draw, /if \(!M\) throw new Error\('paper-ticket-model\.js did not load'\);/);
  assert.match(draw, /const r = await fetchJSON\('\/api\/trade\/paper-book', \{ timeoutMs: 7000 \}\);\s*mustRead\(r\);/);
  assert.match(draw, /return M\.bookHtml\(r\.data, esc, fmtMoney\);/);
  assert.match(DASH, /fetchJSON\('\/api\/trade\/paper-reset', \{ method: 'POST', body: \{\}, timeoutMs: 15000 \}\)/,
    'the body names nobody: the server resolves whose book');
});

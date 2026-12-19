'use strict';
/**
 * The website's positions panels list the caller's [PAPER] rows.
 *
 * `GET /api/positions` answered one book: the caller's live book when they
 * resolve to an executor, else their practice book. A live-capable caller's
 * practice positions were left out, and nobody's resting paper limit orders
 * were listed anywhere on the site (the owner's report of 19 December 2026,
 * on the Telegram side: `/orders` and `/positions` said "none" over a resting
 * paper limit). The bot now sends `paper_positions`, `paper_pending`,
 * `paper_read` and `venue_not_asked` beside `positions`
 * (`handle_positions`, tests/test_paper_books_are_never_hidden.py).
 *
 * This file is the website's half: the section the model draws from that
 * body, driven directly, and the two panels that print it, lifted out of
 * dashboard.js and run. Three values, not two: an unread practice book is
 * said, a body with none of the fields draws nothing, and an empty book that
 * was read draws nothing either.
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const M = require('../public/js/paper-ticket-model.js');

const DASH = fs.readFileSync(path.join(__dirname, '..', 'public', 'js', 'dashboard.js'), 'utf8');

const esc = (s) => String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
  .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
const price = (v) => `$${Number(v).toFixed(2)}`;
const money = (v) => `$${Math.round(Number(v))}`;
const beside = (d) => M.paperBesideHtml(d, esc, price, money);

const PAPER_POS = {
  symbol: 'ETH/USDT', pair: 'ETH', direction: 'LONG', entry_price: 2000, stop_loss: 1960,
  take_profit: 2120, leverage: 2, size_usd: 50, paper: true,
};
const RESTING = {
  pair: 'BTCUSDT', asset: 'BTC/USDT', direction: 'LONG', entry: 100, current: 101, sl: 98, tp: 106,
  size_usd: 100, leverage: 2, trade_id: 'TI-15b817c9', status: 'pending_fill', paper: true,
};
const LIVE_POS = {
  symbol: 'SOL/USDT:USDT', pair: 'SOL', direction: 'LONG', entry_price: 150, stop_loss: 145,
  take_profit: 165, leverage: 5, size_usd: 30, sl_order: 'exchange', sl_protected: true,
  unprotected: false,
};

test('both lists are drawn under [PAPER], each with its own count', () => {
  const html = beside({ live: true, positions: [LIVE_POS], paper_positions: [PAPER_POS],
    paper_pending: [RESTING], paper_read: true });
  assert.match(html, /\[PAPER\] Paper positions \(1\)/);
  assert.match(html, /\[PAPER\] Resting paper limit orders \(1\)/);
  assert.match(html, /<b>ETH<\/b>/);
  assert.match(html, /Entry \$2000\.00 · SL \$1960\.00 · TP \$2120\.00 · \$50/);
  assert.match(html, /<b>BTCUSDT<\/b>/);
  assert.match(html, /Limit \$100\.00 · SL \$98\.00 · TP \$106\.00 · \$100 · now \$101\.00/);
  assert.match(html, /TI-15b817c9/);
  assert.match(html, /on your practice book, not on the exchange/);
  // The live row is not this section's to draw.
  assert.doesNotMatch(html, /SOL/);
});

test('a resting limit alone is drawn: it is not an open position, and it is not nothing', () => {
  const html = beside({ live: false, positions: [], paper_positions: [], paper_pending: [RESTING],
    paper_read: true });
  assert.match(html, /\[PAPER\] Resting paper limit orders \(1\)/);
  assert.doesNotMatch(html, /Paper positions \(/);
});

test('an unread practice book is said, and is never an empty section', () => {
  const html = beside({ live: true, positions: [LIVE_POS], paper_positions: [], paper_pending: [],
    paper_read: false });
  assert.match(html, /\[PAPER\] Your practice book could not be read/);
  assert.match(html, /This is not &quot;none&quot;/);
  assert.match(html, /lpos-alert--bad/);
  assert.doesNotMatch(html, /Resting paper limit orders \(/);
});

test('the other arms: a read book that is empty, and a bot that sends none of the fields', () => {
  assert.strictEqual(beside({ live: true, positions: [LIVE_POS], paper_positions: [],
    paper_pending: [], paper_read: true }), '');
  assert.strictEqual(beside({ live: true, positions: [LIVE_POS] }), '');
  for (const bad of [null, undefined, 'x', [], 7]) assert.strictEqual(beside(bad), '', String(bad));
});

test('a caller whose exchange was not asked is told so', () => {
  const html = beside({ live: false, venue_not_asked: true, positions: [{ ...PAPER_POS }],
    paper_positions: [], paper_pending: [], paper_read: true });
  assert.match(html, /\[PAPER\] Your confirms are paper/);
  assert.match(html, /the exchange was not asked/);
  // ...and only `true` says it: a missing or stringly flag is not the claim.
  for (const v of [false, undefined, 'true', 1]) {
    assert.doesNotMatch(beside({ venue_not_asked: v, paper_read: true }), /was not asked/, String(v));
  }
});

test('a mark that was not read is words, and a level not on record is a dash', () => {
  const html = beside({ paper_read: true, paper_positions: [],
    paper_pending: [{ ...RESTING, current: null, sl: 0, tp: null, size_usd: null }] });
  assert.match(html, /current price not read/);
  assert.match(html, /Limit \$100\.00 · SL — · TP —/);
  assert.doesNotMatch(html, /\$0\.00/);
  assert.doesNotMatch(html, /NaN/);
});

test('what the bot sent is escaped, and rows that are not objects are dropped', () => {
  const html = beside({ paper_read: true, paper_positions: [null, 'x'],
    paper_pending: [{ ...RESTING, pair: '<img src=x onerror=alert(1)>', trade_id: '"><script>' }] });
  assert.doesNotMatch(html, /<img|<script/);
  assert.match(html, /&lt;img/);
  assert.match(html, /Resting paper limit orders \(1\)/);
  assert.doesNotMatch(html, /Paper positions \(/);
});

test('the section refuses to draw without its formatters', () => {
  assert.throws(() => M.paperBesideHtml({ paper_read: true }, esc, price), /formatter/);
  assert.throws(() => M.paperBesideHtml({ paper_read: true }, null, price, money), /escaper/);
});

test('the Trade view\'s paper book counts its resting limits, and says when the count was not sent', () => {
  const book = { readable: true, open_positions: 0, resting_limits: 1, balance_usd: 10000,
    peak_equity_usd: 10000, drawdown_pct: 0, limit_pct: 10, breaker_active: false, breaker_cause: '',
    flat: false, drawdown_locked: false, can_rebaseline: false };
  const row = (b) => {
    const html = M.bookHtml({ paper_book: b }, esc, money);
    const m = /\[PAPER\] Resting paper limit orders<\/span><b class="num">([^<]*)</.exec(html);
    assert.ok(m, html);
    return m[1];
  };
  assert.strictEqual(row(book), '1');
  assert.strictEqual(row({ ...book, resting_limits: 0 }), '0');
  const { resting_limits: _dropped, ...older } = book;
  assert.strictEqual(row(older), 'not read');
});

// ── the panels, lifted out of dashboard.js and run ─────────────────────────

function sliceFn(name) {
  const start = DASH.indexOf(`function ${name}(`);
  assert.notStrictEqual(start, -1, `${name} not found in dashboard.js`);
  assert.strictEqual(DASH.indexOf(`function ${name}(`, start + 1), -1, `${name} defined twice`);
  let depth = 0;
  for (let j = DASH.indexOf('{', start); j < DASH.length; j++) {
    if (DASH[j] === '{') depth++;
    else if (DASH[j] === '}' && --depth === 0) return DASH.slice(start, j + 1);
  }
  throw new Error(`unbalanced braces slicing ${name}`);
}

/** The async loader handed to `renderPanel(C('<id>'), …)`. */
function loader(id) {
  const head = `renderPanel(C('${id}'), async () =>`;
  const a = DASH.indexOf(head);
  assert.ok(a >= 0, `${head} moved`);
  assert.strictEqual(DASH.indexOf(head, a + 1), -1, `${head} matches twice`);
  let depth = 0; let i = DASH.indexOf('{', a);
  for (; i < DASH.length; i++) {
    if (DASH[i] === '{') depth += 1;
    else if (DASH[i] === '}') { depth -= 1; if (depth === 0) break; }
  }
  return DASH.slice(a + `renderPanel(C('${id}'), `.length, i + 1);
}

function panel(id, body, { model = M } = {}) {
  const ctx = {
    esc, fmtPrice: price, fmtMoney: money, T: (_k, d) => d, LOGGED_IN: true,
    dirChip: (d) => `<span class="chip">${d}</span>`, scaleOutText: () => '',
    mustRead: (r) => { if (!r || !r.ok) throw new Error('unreadable'); },
    loginGate: (t) => t, JSON, String, Error,
    positionsRead: Promise.resolve(body === undefined ? null : { ok: true, data: body }),
    self: { PaperTicketModel: model },
  };
  vm.createContext(ctx);
  vm.runInContext(`${sliceFn('paperBesideHtml')}\n${sliceFn('slPositionsHtml')}\nrun = ${loader(id)};`, ctx);
  return ctx.run();
}

for (const id of ['hpos', 'lpos']) {
  test(`#c-${id}: a live book and the [PAPER] section, the live rows first`, async () => {
    const html = await panel(id, { live: true, positions: [LIVE_POS], protected_count: 1,
      unprotected_count: 0, unknown_count: 0, paper_positions: [PAPER_POS], paper_pending: [RESTING],
      paper_read: true });
    assert.match(html, /<b>SOL<\/b>/);
    assert.match(html, /\[PAPER\] Paper positions \(1\)/);
    assert.match(html, /TI-15b817c9/);
    assert.ok(html.indexOf('<b>SOL</b>') < html.indexOf('[PAPER] Paper positions'), html);
    // The all-clear above the live rows counts the live rows only.
    assert.match(html, /All 1 live position have/);
  });

  test(`#c-${id}: a resting paper limit is listed when there is no open position at all`, async () => {
    const html = await panel(id, { live: false, positions: [], paper_positions: [],
      paper_pending: [RESTING], paper_read: true });
    assert.ok(html, 'the panel fell to its empty state over a resting paper limit');
    assert.match(html, /\[PAPER\] Resting paper limit orders \(1\)/);
  });

  test(`#c-${id}: a model that did not load is the error state, not a missing section`, async () => {
    await assert.rejects(panel(id, { live: true, positions: [LIVE_POS], paper_pending: [RESTING],
      paper_read: true }, { model: null }), /paper-ticket-model\.js did not load/);
  });

  test(`#c-${id}: an unreadable positions read still throws for the error state`, async () => {
    await assert.rejects(panel(id, undefined), /unreadable/);
  });
}

test('#c-hpos keeps its empty state when neither book holds anything', async () => {
  assert.strictEqual(await panel('hpos', { live: true, positions: [], paper_positions: [],
    paper_pending: [], paper_read: true }), null);
});

test('#c-lpos says the live book is flat above a [PAPER] section, and plain "none" without one', async () => {
  const both = await panel('lpos', { live: true, positions: [], paper_positions: [PAPER_POS],
    paper_pending: [], paper_read: true });
  assert.match(both, /No open live positions right now\./);
  assert.ok(both.indexOf('No open live positions') < both.indexOf('[PAPER] Paper positions'), both);
  const none = await panel('lpos', { live: true, positions: [], paper_positions: [],
    paper_pending: [], paper_read: true });
  assert.match(none, /No open positions right now\./);
  assert.doesNotMatch(none, /\[PAPER\]/);
});

test('a practice row in the main list carries the [PAPER] chip, and a live row never does', async () => {
  const paper = await panel('lpos', { live: false, positions: [{ ...PAPER_POS, sl_order: 'manual',
    unprotected: false }], paper_positions: [], paper_pending: [], paper_read: true });
  assert.match(paper, /<span class="chip">\[PAPER\]<\/span>/);
  const live = await panel('lpos', { live: true, positions: [{ ...LIVE_POS, paper: 'true' }],
    protected_count: 1, paper_positions: [], paper_pending: [], paper_read: true });
  assert.doesNotMatch(live, /\[PAPER\]/);
});

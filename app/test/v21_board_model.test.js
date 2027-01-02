'use strict';
/**
 * The v2.1 board and the one-market card, as the website draws them
 * (public/js/v21-board-model.js).
 *
 * Three things are held here.
 *
 * THE WORDS ARE THE TELEGRAM CARD'S. A price, a time, a percent, the reason a
 * market was not read and the entry sentence are printed by the bot's cards
 * too. The fixture carries what the bot prints (`judgements.words`, made by
 * tests/test_v21_website_contract.py), and the page model must print the
 * same, so one row cannot read two ways on two surfaces.
 *
 * A ROW THAT WAS NOT READ SHOWS NO SIDE, and a reading that is not current
 * offers no entry and carries no colour. Unreadable is never a blank board:
 * an answer the page cannot read is thrown, never drawn empty.
 *
 * THE PAGE DRAWS WHAT THE DOORS SEND. The answers are built by the website's
 * own reader and access shaping, and the last tests ask the mounted routes.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { execFileSync } = require('node:child_process');

const V21 = require('../lib/v21_signals');
const Access = require('../lib/signal_access');
const M = require('../public/js/v21-board-model');
const SP = require('../public/js/signal-page');
const { codeOnly } = require('./helpers/code_only');
const { loaderBodies } = require('./helpers/loaders');
const { blockBetween } = require('./helpers/block');
const site = require('./helpers/v21_site');

const FIXTURE = site.FIXTURE;
const SNAP = FIXTURE.snapshot;
const WORDS = FIXTURE.judgements.words;
const AT = SNAP.now_ms;
const DASH = '\u2014';

const OPEN = 'ARBUSDT';        // long from short, against the trend, window open
const OPEN_TOO = 'UNIUSDT';    // short, window open
const CLOSED = 'BTCUSDT';      // long with the trend, window closed
const NON_CRYPTO = 'XAUUSDT';
const FAILED = 'SOLUSDT';      // candles could not be read
const LAGGING = 'DOTUSDT';     // newest candle missing

// ── answers, built the way the routes build them ────────────────────────────
const wire = (x) => JSON.parse(JSON.stringify(x));
const altered = (fn) => { const block = structuredClone(SNAP); fn(block); return block; };
const rowIn = (block, symbol) => block.rows.find((r) => r.symbol === symbol);

/** What GET /api/signals/v21 answers (routes/signals.js). */
function boardAnswer(who, { nowMs = AT, block = SNAP } = {}) {
  const reading = V21.readBoard({ v21: block }, true, nowMs);
  assert.notEqual(reading.state, 'unreadable');
  return wire({ state: reading.state, v21: Access.v21BoardFor(who === 'member', reading.board) });
}

/** What GET /api/signal/v21?symbol= answers a member (routes/signal_page.js). */
function cardAnswer(asked, { nowMs = AT, block = SNAP } = {}) {
  const { board } = V21.readBoard({ v21: block }, true, nowMs);
  const symbol = V21.resolveSymbol(board, asked);
  assert.ok(symbol, `${asked} is on the board`);
  return wire({
    state: board.state,
    symbol,
    as_of_ms: board.as_of_ms,
    fresh_until_ms: board.fresh_until_ms,
    served_at_ms: board.served_at_ms,
    row: board.rows.find((r) => r.symbol === symbol),
    recipe: board.recipe,
  });
}

const STALE_AT = SNAP.fresh_until_ms + 1;

// ── reading the markup ──────────────────────────────────────────────────────
const plain = (html) => html.replace(/<[^>]*>/g, ' ')
  .replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"')
  .replace(/&#39;/g, "'").replace(/&amp;/g, '&')
  .replace(/\s+/g, ' ').trim();

/** One market's row of the board: its own `<tr>`, and there is exactly one. */
function tr(html, symbol) {
  const open = `<tr data-v21="${symbol}"`;
  const i = html.indexOf(open);
  assert.ok(i >= 0, `${symbol} has a row`);
  assert.equal(html.indexOf(open, i + 1), -1, `${symbol} has one row`);
  return html.slice(i, html.indexOf('</tr>', i) + 5);
}
const hasRow = (html, symbol) => html.includes(`<tr data-v21="${symbol}"`);

/** The text of one cell of a board row, by its column. */
function cell(rowHtml, label) {
  const m = new RegExp(`<td data-label="${label}"[^>]*>([\\s\\S]*?)</td>`).exec(rowHtml);
  assert.ok(m, `the row has a ${label} cell`);
  return plain(m[1]);
}

/** The text of one line of the card, by its name. */
function line(html, name) {
  const open = `data-v21-line="${name}"`;
  const i = html.indexOf(open);
  assert.ok(i >= 0, `the card has a ${name} line`);
  assert.equal(html.indexOf(open, i + 1), -1, `the card has one ${name} line`);
  const from = html.lastIndexOf('<div', i);
  return plain(html.slice(from, html.indexOf('</div>', i) + 6));
}
const hasLine = (html, name) => html.includes(`data-v21-line="${name}"`);

const priceOf = (value) => {
  const found = WORDS.price.find((c) => c.value === value);
  assert.ok(found, `the bot's table has a price for ${value}`);
  return found.text;
};
const COLOURED = /chip--up|chip--down/;

// ════════════════════════════════════════════════════════════════════════════
// the words are the Telegram card's
// ════════════════════════════════════════════════════════════════════════════

test('a price is printed as the Telegram card prints it', () => {
  assert.ok(WORDS.price.length > 100);
  for (const c of WORDS.price) {
    assert.equal(M.priceText(c.value), c.text, `price of ${JSON.stringify(c.value)}`);
  }
  // A number is the same price as its text.
  for (const c of WORDS.price) {
    if (typeof c.value !== 'string' || !/^-?\d/.test(c.value) || c.value === '-0') continue;
    assert.equal(M.priceText(Number(c.value)), c.text, `price of the number ${c.value}`);
  }
});

test('a value exactly half way between two digits goes to the even one, as the card does', () => {
  // The cases a plain toFixed gets wrong: it rounds these up.
  const table = Object.fromEntries(WORDS.price.map((c) => [c.value, c.text]));
  assert.equal((100.125).toFixed(2), '100.13', 'the engine rounds half way up');
  assert.equal(table['100.125'], '$100.12');
  assert.equal(M.priceText('100.125'), '$100.12');
  assert.equal(M.priceText('100.375'), '$100.38');
  assert.equal(M.priceText('2.03125'), '$2.0312');
  assert.equal(M.priceText('0.015625'), '$0.01562');
  assert.equal(M.priceText('0.0078125'), '$0.007812');
  assert.equal(M.percentText('0.125'), '0.12%');
});

test('what is not a price is a dash, never a zero', () => {
  for (const junk of [undefined, null, '', ' ', 'abc', 'nan', 'NaN', 'Infinity', '-Infinity',
    '1e999', '0x10', '1_000', '12,5', '$5', true, false, {}, [], [5], NaN, Infinity, -Infinity]) {
    assert.equal(M.priceText(junk), DASH, `price of ${String(junk)}`);
    assert.equal(M.percentText(junk), DASH, `percent of ${String(junk)}`);
  }
  // And zero is a number: it is printed, not dashed.
  assert.equal(M.priceText('0'), '$0.000000');
  assert.equal(M.priceText(0), '$0.000000');
  assert.equal(M.percentText('0'), '0.00%');
});

test('a number too large to be a price is a dash, never an exponent', () => {
  // From 1e21 up this engine prints a number with an exponent. That is not a
  // price, and it is not what the Telegram card would print, so the page
  // prints neither: a dash.
  for (const value of [1e21, '1e21', '1000000000000000000000', -1e21, '-1e21', 1e300,
    Infinity, -Infinity, '1e999']) {
    assert.equal(M.priceText(value), DASH, `price ${String(value)}`);
    assert.equal(M.percentText(value), DASH, `percent ${String(value)}`);
  }
  // Just under it the digits are the bot's own.
  const big = WORDS.price.find((c) => c.value === '990000000000000000000');
  assert.ok(big, 'the table holds a price just under the bound');
  assert.equal(big.text, '$990,000,000,000,000,000,000.00');
  assert.equal(M.priceText(big.value), big.text);
});

test('a percent is printed as the card prints it', () => {
  assert.ok(WORDS.percent.length > 20);
  for (const c of WORDS.percent) {
    assert.equal(M.percentText(c.value), c.text, `percent of ${JSON.stringify(c.value)}`);
  }
});

test('a time is printed as the card prints it, in UTC', () => {
  for (const c of WORDS.clock) {
    assert.equal(M.clockText(c.ms), c.clock, `clock of ${c.ms}`);
    assert.equal(M.dayClockText(c.ms), c.day_clock, `day clock of ${c.ms}`);
  }
  // Not a time: a dash, never the epoch.
  for (const junk of [undefined, null, '', '1703816100000', true, 1.5, NaN, Infinity, 9e15, {}]) {
    assert.equal(M.clockText(junk), DASH, `clock of ${String(junk)}`);
    assert.equal(M.dayClockText(junk), DASH, `day clock of ${String(junk)}`);
  }
});

test('the clock is UTC whatever time zone the reader sits in', () => {
  // This suite runs in UTC, where a local-time clock prints the same digits.
  // A browser does not. Asked again in a zone hours away from UTC.
  const script = `
    const M = require(${JSON.stringify(path.join(__dirname, '..', 'public', 'js', 'v21-board-model.js'))});
    const ms = ${JSON.stringify(WORDS.clock.map((c) => c.ms))};
    process.stdout.write(JSON.stringify({
      offset: new Date(1765030500000).getTimezoneOffset(),
      said: ms.map((t) => [M.clockText(t), M.dayClockText(t)]),
    }));`;
  for (const zone of ['Asia/Kolkata', 'America/Los_Angeles']) {
    const out = JSON.parse(execFileSync(process.execPath, ['-e', script],
      { env: { ...process.env, TZ: zone }, encoding: 'utf8' }));
    assert.notEqual(out.offset, 0, `${zone} is not UTC in the child process`);
    assert.deepEqual(out.said, WORDS.clock.map((c) => [c.clock, c.day_clock]), zone);
  }
});

test('the reason a market was not read, and the trend, in the card\'s words', () => {
  for (const c of WORDS.unread) {
    assert.equal(M.unreadReason(c.row), c.text, `reason of ${JSON.stringify(c.row)}`);
  }
  for (const c of WORDS.trend) {
    assert.equal(M.trendWord(c.row), c.text, `trend of ${JSON.stringify(c.row)}`);
  }
  for (const junk of [null, undefined, 'row', 5]) {
    assert.equal(M.unreadReason(junk), 'no reason on record');
    assert.equal(M.trendWord(junk), 'unread');
  }
});

test('the entry sentence is the card\'s, for every row and time the bot was asked about', () => {
  const rows = Object.fromEntries(SNAP.rows.map((r) => [r.symbol, r]));
  assert.ok(WORDS.entry.length > 80);
  for (const c of WORDS.entry) {
    // The website's row carries the reader's answer; the page does not ask a clock.
    const row = { ...rows[c.symbol], ...c.patch, entry_state: c.entry };
    assert.equal(M.entryLine(row, c.current, c.minutes), c.text, c.name);
  }
});

test('the entry sentence is the answer the website\'s own reader gives, not only the bot\'s', () => {
  // The table hands the page the bot's entry state. On the website the state
  // comes from lib/v21_signals.js; the sentence must follow from that one too.
  const rows = Object.fromEntries(SNAP.rows.map((r) => [r.symbol, r]));
  for (const c of WORDS.entry) {
    const raw = { ...rows[c.symbol], ...c.patch };
    const row = { ...raw, entry_state: V21.entryStateAt(raw, c.at_ms) };
    assert.equal(M.entryLine(row, c.current, c.minutes), c.text, c.name);
  }
});

test('only a reading that is current offers an open window, and only `true` says it is', () => {
  const open = { ...rowIn(SNAP, OPEN), entry_state: 'entry_open' };
  assert.match(M.entryLine(open, true, 30), /^open until 02:45 UTC /);
  for (const current of [false, undefined, null, 1, 'yes', 'true', {}]) {
    assert.equal(M.entryLine(open, current, 30), 'not offered on a reading that is not current.',
      `current ${String(current)}`);
  }
});

test('the entry window is the recipe\'s number, not one written on the page', () => {
  const closed = { ...rowIn(SNAP, CLOSED), entry_state: 'close_only_stale_flip',
    flip_first_close_ms: null };
  assert.equal(M.entryLine(closed, true, 45), 'closed. A flip older than 45 minutes is close-only.');
  const open = { ...rowIn(SNAP, OPEN), entry_state: 'entry_open' };
  assert.match(M.entryLine(open, true, 45), /\(45 minutes from the first 15m close of this side\)\.$/);
});

test('the sentences both surfaces carry are the same sentences', () => {
  assert.equal(M.PLACES_NOTHING, WORDS.sentences.places_nothing);
  assert.equal(M.REFERENCE_LEVELS, WORDS.sentences.reference_levels);
  assert.equal(M.CONFLUENCE_LABEL, WORDS.sentences.confluence_label);
  const banner = WORDS.sentences.not_current;
  assert.equal(M.notCurrentText(banner.as_of_ms), banner.text);
});

// ════════════════════════════════════════════════════════════════════════════
// the board
// ════════════════════════════════════════════════════════════════════════════

test('a member\'s board draws every market once, crypto first, in the board\'s order', () => {
  const html = M.boardHtml(boardAnswer('member'));
  const drawn = [...html.matchAll(/<tr data-v21="([^"]+)"/g)].map((m) => m[1]);
  assert.deepEqual(drawn, SNAP.rows.map((r) => r.symbol), 'the snapshot\'s own order: crypto, then the rest');
  assert.equal(drawn.length, 26);

  const said = plain(html);
  assert.match(said, /Reading of the 15m close on 29 Dec 02:15 UTC\./);
  assert.match(said, /Read 24 of 26\. Not read: SOL, DOT\./);
  // The captions are the recipe's own labels, not numbers written here.
  assert.match(said, /Crypto · 4h bars, read on every 15m close/);
  assert.match(said, /Non-crypto · closed 120m bars, close-only/);
  assert.ok(html.indexOf('Crypto ·') < html.indexOf('data-v21="BTCUSDT"'));
  assert.ok(html.indexOf('data-v21="ZECUSDT"') < html.indexOf('Non-crypto ·'));
  assert.ok(html.indexOf('Non-crypto ·') < html.indexOf(`data-v21="${NON_CRYPTO}"`));
  assert.ok(said.endsWith(M.PLACES_NOTHING), 'and it ends by saying nothing is placed');
  assert.doesNotMatch(said, /Not current|could not be refreshed/);
});

test('a row that was read shows its side, close, trend, multiplier and entry', () => {
  const html = M.boardHtml(boardAnswer('member'));

  const arb = tr(html, OPEN);
  assert.match(arb, /chip--up/, 'a long on a current reading is drawn as one');
  assert.equal(cell(arb, 'Market'), 'ARB');
  assert.equal(cell(arb, 'Side'), '▲ LONG');
  assert.equal(cell(arb, 'Close'), priceOf(rowIn(SNAP, OPEN).close));
  assert.equal(cell(arb, 'Close'), '$59.0210');
  assert.equal(cell(arb, 'Trend'), 'down');
  assert.equal(cell(arb, 'Multiplier'), '×0.5');
  assert.equal(cell(arb, 'Entry'), 'until 02:45 UTC');

  const uni = tr(html, OPEN_TOO);
  assert.match(uni, /chip--down/);
  assert.equal(cell(uni, 'Side'), '▼ SHORT');
  assert.equal(cell(uni, 'Entry'), `until ${M.clockText(rowIn(SNAP, OPEN_TOO).entry_open_until_ms)}`);

  const btc = tr(html, CLOSED);
  assert.equal(cell(btc, 'Side'), '▲ LONG');
  assert.equal(cell(btc, 'Trend'), 'up');
  assert.equal(cell(btc, 'Multiplier'), '×1.0');
  assert.equal(cell(btc, 'Entry'), 'close-only (flip older than 30 minutes)');
});

test('a non-crypto row is close-only: no multiplier and no entry window', () => {
  const xau = tr(M.boardHtml(boardAnswer('member')), NON_CRYPTO);
  assert.equal(cell(xau, 'Side'), '▲ LONG');
  assert.equal(cell(xau, 'Close'), priceOf(rowIn(SNAP, NON_CRYPTO).close));
  assert.equal(cell(xau, 'Trend'), 'up');
  assert.equal(cell(xau, 'Multiplier'), 'n/a');
  assert.equal(cell(xau, 'Entry'), 'close-only');

  // It is the tier that makes it close-only. A non-crypto row that arrived
  // with an open window on it is still not offered one.
  const block = altered((b) => {
    Object.assign(rowIn(b, NON_CRYPTO), {
      entry_rule: 'window', entry_open_until_ms: SNAP.now_ms + 20 * 60 * 1000 });
  });
  const answer = boardAnswer('member', { block });
  assert.equal(answer.v21.rows.find((r) => r.symbol === NON_CRYPTO).entry_state, 'entry_open');
  const odd = tr(M.boardHtml(answer), NON_CRYPTO);
  assert.equal(cell(odd, 'Entry'), 'close-only');
  assert.equal(cell(odd, 'Multiplier'), 'n/a');
});

test('the entry window and the bar names on the board are the recipe\'s', () => {
  const block = altered((b) => {
    b.recipe.stale_flip_max_age_minutes = 45;
    b.recipe.labels.trend_bar = '6h';
    b.recipe.labels.crypto_bar = '6h';
    b.recipe.labels.check = '5m';
    b.recipe.labels.non_crypto_bar = '90m';
  });
  const html = M.boardHtml(boardAnswer('member', { block }));
  assert.equal(cell(tr(html, CLOSED), 'Entry'), 'close-only (flip older than 45 minutes)');
  const said = plain(html);
  assert.match(said, /Crypto · 6h bars, read on every 5m close/);
  assert.match(said, /Non-crypto · closed 90m bars, close-only/);
  assert.match(html, /<th>6h trend<\/th>/);
});

test('a market that was not read shows why, and no side, no price and no colour', () => {
  const html = M.boardHtml(boardAnswer('member'));
  const sol = tr(html, FAILED);
  assert.equal(cell(sol, 'Market'), 'SOL');
  assert.equal(plain(sol), 'SOL not read: the candles could not be read (ConnectionError)');
  const dot = tr(html, LAGGING);
  assert.equal(plain(dot), 'DOT not read: its newest closed candle is missing');
  for (const row of [sol, dot]) {
    assert.doesNotMatch(row, COLOURED);
    assert.doesNotMatch(row, /LONG|SHORT|\$|×|until/);
  }
});

test('a row marked unread is drawn as not read even if a side came with it', () => {
  // The website's reader strips an unread row to its reason. The page does
  // not lean on that: handed a side on a row that was not read, it draws none.
  const answer = boardAnswer('member');
  const sol = answer.v21.rows.find((r) => r.symbol === FAILED);
  Object.assign(sol, { side: 'long', close: '101.5', trend: 'long', trend_multiplier: '1.0',
    entry_state: 'entry_open', entry_open_until_ms: SNAP.now_ms + 60000, tier: 'crypto' });
  const row = tr(M.boardHtml(answer), FAILED);
  assert.equal(plain(row), 'SOL not read: the candles could not be read (ConnectionError)');
  assert.doesNotMatch(row, COLOURED);
  assert.doesNotMatch(row, /LONG|\$|until/);

  const card = cardAnswer('SOL');
  Object.assign(card.row, { side: 'long', close: '101.5', stop_ref: '99', entry_state: 'entry_open' });
  const said = plain(M.cardHtml(card));
  assert.ok(said.includes('Not read: the candles could not be read (ConnectionError).'));
  assert.doesNotMatch(said, /LONG|\$/);
});

test('a row marked read whose side is not one is drawn as not read, never as a side', () => {
  for (const side of [null, 'flat', 'LONG', true, undefined]) {
    const block = altered((b) => { rowIn(b, CLOSED).side = side; });
    const btc = tr(M.boardHtml(boardAnswer('member', { block })), CLOSED);
    assert.equal(plain(btc), 'BTC not read: no reason on record', `side ${String(side)}`);
    assert.doesNotMatch(btc, COLOURED);
  }
});

test('a reading that is not current says so, offers no entry and carries no colour', () => {
  const answer = boardAnswer('member', { nowMs: STALE_AT });
  assert.equal(answer.state, 'stale');
  const html = M.boardHtml(answer);
  const said = plain(html);
  assert.ok(said.includes(WORDS.sentences.not_current.text), 'the card\'s own sentence');
  assert.doesNotMatch(html, COLOURED, 'no row of a stale board is coloured');
  assert.equal(html.match(/<tr data-v21=/g).length, 26, 'the rows are still drawn');

  const arb = tr(html, OPEN);
  assert.equal(cell(arb, 'Side'), '▲ LONG', 'the side it read is still named');
  assert.equal(cell(arb, 'Close'), '$59.0210');
  assert.equal(cell(arb, 'Entry'), 'not offered: reading not current');
  assert.doesNotMatch(said, /until \d\d:\d\d UTC/, 'no entry window is offered anywhere');

  // One millisecond earlier it is the current reading, and the window is offered.
  const before = M.boardHtml(boardAnswer('member', { nowMs: SNAP.fresh_until_ms }));
  assert.match(before, COLOURED);
  assert.equal(cell(tr(before, OPEN), 'Entry'), 'until 02:45 UTC');
  assert.doesNotMatch(plain(before), /Not current/);
});

test('a window that closed before the reading went stale is drawn as closed on both', () => {
  // 02:45 has passed and the reading (good until 02:35) is stale: the row is
  // closed by its own clock and the board is not current.
  const late = boardAnswer('member', { nowMs: rowIn(SNAP, OPEN).entry_open_until_ms + 1 });
  assert.equal(late.state, 'stale');
  assert.equal(cell(tr(M.boardHtml(late), OPEN), 'Entry'), 'close-only (flip older than 30 minutes)');
});

test('a change live has not acted on waits for the next bar, and is not offered as an entry', () => {
  const block = altered((b) => { rowIn(b, OPEN).acted_side = 'short'; });
  const answer = boardAnswer('member', { block });
  const row = answer.v21.rows.find((r) => r.symbol === OPEN);
  assert.equal(row.entry_state, 'entry_open', 'its window is open');
  assert.equal(row.waits_next_bar, true, 'and the change is held');
  const arb = tr(M.boardHtml(answer), OPEN);
  assert.equal(cell(arb, 'Entry'), 'waits for the next bar');
  // The same row with nothing held is offered.
  assert.equal(cell(tr(M.boardHtml(boardAnswer('member')), OPEN), 'Entry'), 'until 02:45 UTC');
});

test('an entry the row cannot state is said to be that', () => {
  const dateless = altered((b) => {
    Object.assign(rowIn(b, OPEN), {
      entry_rule: 'age_unknown', entry_open_until_ms: null, flip_first_close_ms: null });
  });
  assert.equal(cell(tr(M.boardHtml(boardAnswer('member', { block: dateless })), OPEN), 'Entry'),
    'flip not dated');

  for (const patch of [{ entry_rule: 'anything' }, { entry_open_until_ms: null },
    { entry_open_until_ms: 'soon' }]) {
    const block = altered((b) => { Object.assign(rowIn(b, OPEN), patch); });
    const answer = boardAnswer('member', { block });
    assert.equal(answer.v21.rows.find((r) => r.symbol === OPEN).entry_state, null);
    assert.equal(cell(tr(M.boardHtml(answer), OPEN), 'Entry'), 'not on record',
      JSON.stringify(patch));
  }
});

test('a multiplier or a trend the row does not carry is a dash or "unread", not a number', () => {
  const block = altered((b) => {
    delete rowIn(b, CLOSED).trend_multiplier;
    rowIn(b, CLOSED).trend = null;
    rowIn(b, OPEN).trend_multiplier = { v: 1 };
    delete rowIn(b, OPEN).close;
  });
  const html = M.boardHtml(boardAnswer('member', { block }));
  assert.equal(cell(tr(html, CLOSED), 'Multiplier'), DASH);
  assert.equal(cell(tr(html, CLOSED), 'Trend'), 'unread');
  assert.equal(cell(tr(html, OPEN), 'Multiplier'), DASH);
  assert.equal(cell(tr(html, OPEN), 'Close'), DASH);
});

test('a member\'s board links each market to its own page, by query parameter', () => {
  const html = M.boardHtml(boardAnswer('member'));
  const board = V21.readBoard({ v21: SNAP }, true, AT).board;
  for (const row of SNAP.rows) {
    const link = `<a href="/signal?v21=${row.base}">`;
    assert.ok(tr(html, row.symbol).includes(link), `${row.base} links to its page`);
    // The door the link names answers for it: the text resolves to this row.
    const asked = M.askedFrom(new URL(M.href(row.base), 'http://site.test').search);
    assert.equal(V21.resolveSymbol(board, asked.symbol), row.symbol);
  }
});

// ── the visitor's board ─────────────────────────────────────────────────────

test('a visitor is drawn the sample and the unread rows, and one line for what is locked', () => {
  const answer = boardAnswer('visitor');
  assert.equal(answer.v21.calls_locked, true);
  assert.deepEqual(answer.v21.teaser, { shown: 2, locked: 22, of: 3, join: '/#join' });
  const html = M.boardHtml(answer);

  const drawn = [...html.matchAll(/<tr data-v21="([^"]+)"/g)].map((m) => m[1]);
  assert.deepEqual(drawn, ['BTCUSDT', 'ETHUSDT', FAILED, LAGGING],
    'the two sampled rows and the two that were not read');
  assert.equal(cell(tr(html, CLOSED), 'Side'), '▲ LONG', 'a sampled row is whole');
  assert.equal(cell(tr(html, CLOSED), 'Close'), priceOf(rowIn(SNAP, CLOSED).close));
  assert.equal(plain(tr(html, FAILED)),
    'SOL not read: the candles could not be read (ConnectionError)');

  const said = plain(html);
  const lockedNames = SNAP.rows
    .filter((r) => !drawn.includes(r.symbol)).map((r) => r.base);
  assert.equal(lockedNames.length, 22);
  assert.ok(said.includes(`+22 more on the board: ${lockedNames.join(' · ')}`),
    'the locked markets are named, in the board\'s order');
  assert.ok(said.includes(Access.V21_LOCK_NOTE), 'with the note the server sent');
  assert.match(html, /<a class="btn btn--sm btn--primary" href="\/#join">/);
  // The count is of the whole board, which a visitor may know.
  assert.match(said, /Read 24 of 26\. Not read: SOL, DOT\./);
  // The one-market door is a member's: a visitor is not sent to it.
  assert.doesNotMatch(html, /\/signal\?v21=/);
  // No section is headed for rows that are all locked.
  assert.doesNotMatch(said, /Non-crypto ·/);
  assert.match(said, /Crypto ·/);
});

test('a locked row gives the page nothing to draw but its name', () => {
  const answer = boardAnswer('visitor');
  const locked = answer.v21.rows.filter((r) => r.locked === true);
  assert.equal(locked.length, 22);
  for (const row of locked) {
    assert.deepEqual(Object.keys(row).sort(), ['base', 'locked', 'state', 'symbol', 'tier']);
  }
  // And if a locked row did carry a side, the page would still not draw it.
  const leaky = structuredClone(answer);
  for (const row of leaky.v21.rows) {
    if (row.locked === true) Object.assign(row, { side: 'long', close: '1.5', stop_ref: '1.4' });
  }
  assert.equal(M.boardHtml(leaky), M.boardHtml(answer));
});

test('the sign-up link is a path on this site, whatever the answer carries', () => {
  for (const join of ['javascript:alert(1)', '//evil.test/x', 'https://evil.test/', 'evil', '', null,
    5, '/\\evil.test', '/ok"onclick="x']) {
    const answer = boardAnswer('visitor');
    answer.v21.teaser.join = join;
    const html = M.boardHtml(answer);
    assert.match(html, /<a class="btn btn--sm btn--primary" href="\/#join">/, `join ${String(join)}`);
  }
  const answer = boardAnswer('visitor');
  answer.v21.teaser.join = '/register?from=v21';
  assert.match(M.boardHtml(answer), /href="\/register\?from=v21"/);
});

test('a visitor\'s stale board is as muted as a member\'s', () => {
  const html = M.boardHtml(boardAnswer('visitor', { nowMs: STALE_AT }));
  assert.doesNotMatch(html, COLOURED);
  assert.ok(plain(html).includes(WORDS.sentences.not_current.text));
});

// ── absent, and answers that cannot be read ─────────────────────────────────

test('no reading yet is said as that: a sentence, not a table and not an error', () => {
  const html = M.boardHtml({ state: 'absent', v21: null });
  assert.equal(plain(html), M.ABSENT_TEXT);
  assert.match(M.ABSENT_TEXT, /^No v2\.1 reading has reached the website/);
  assert.doesNotMatch(html, /<table|<tr/);
});

test('an answer the page cannot read is thrown, never drawn as an empty board', () => {
  const good = boardAnswer('member');
  const broken = (fn) => { const a = structuredClone(good); fn(a); return a; };
  const cases = {
    'nothing': null,
    'a 404 read as empty': undefined,
    'a word': 'board',
    'a list': [],
    'no state': {},
    'a state this page does not know': { state: 'unreadable', v21: null },
    'a state this page does not know, with a board': broken((a) => { a.state = 'fresh'; }),
    'no state, with a board': broken((a) => { delete a.state; }),
    'a reading with no board': { state: 'read', v21: null },
    'a stale reading with no board': { state: 'stale' },
    'a board with no rows': broken((a) => { delete a.v21.rows; }),
    'rows that are not a list': broken((a) => { a.v21.rows = {}; }),
    'a row that is not a row': broken((a) => { a.v21.rows[3] = 'BTC'; }),
    'a row with no name': broken((a) => { delete a.v21.rows[3].base; }),
    'a row with no symbol': broken((a) => { a.v21.rows[3].symbol = ''; }),
    'no reading time': broken((a) => { a.v21.as_of_ms = null; }),
    'a reading time that is a word': broken((a) => { a.v21.as_of_ms = 'now'; }),
    'no recipe': broken((a) => { delete a.v21.recipe; }),
    'a recipe with no labels': broken((a) => { delete a.v21.recipe.labels; }),
    'a recipe missing one label': broken((a) => { delete a.v21.recipe.labels.crypto_bar; }),
    'a recipe with no entry window': broken((a) => { a.v21.recipe.stale_flip_max_age_minutes = null; }),
    'a recipe with no lines': broken((a) => { a.v21.recipe.lines = []; }),
    'a recipe whose lines are not text': broken((a) => { a.v21.recipe.lines = [1, 2]; }),
    'a recipe with no markets': broken((a) => { delete a.v21.recipe.crypto; }),
    'a recipe with no ATR period': broken((a) => { delete a.v21.recipe.signal.atr_period; }),
    'a recipe whose ATR period is a word': broken((a) => { a.v21.recipe.signal.atr_period = '14'; }),
    'a recipe that names no crypto market': broken((a) => { a.v21.recipe.crypto.symbols = []; }),
    'a recipe with no non-crypto markets': broken((a) => { delete a.v21.recipe.non_crypto.symbols; }),
    'a recipe whose markets are not names': broken((a) => { a.v21.recipe.non_crypto.symbols = [1, 2]; }),
  };
  for (const [name, answer] of Object.entries(cases)) {
    assert.throws(() => M.boardHtml(answer), /v2\.1 board/, name);
  }
  // The control: the same answer, unbroken, draws.
  assert.match(M.boardHtml(broken(() => {})), /<table/);
});

test('what the bot wrote is text on the page, never markup', () => {
  const block = altered((b) => {
    rowIn(b, CLOSED).base = '<img src=x onerror=1>';
    rowIn(b, FAILED).detail = '<script>x</script>';
    rowIn(b, OPEN).trend_multiplier = '"><b>9</b>';
    b.recipe.lines[0] = '<i>line</i> & more';
    b.recipe.labels.crypto_bar = '<u>4h</u>';
  });
  const html = M.boardHtml(boardAnswer('member', { block }));
  assert.doesNotMatch(html, /<img|<script|<u>|<i>line/);
  assert.ok(html.includes('&lt;img src=x onerror=1&gt;'));
  assert.ok(html.includes('&lt;script&gt;x&lt;/script&gt;'));
  assert.ok(html.includes('&lt;i&gt;line&lt;/i&gt; &amp; more'));
  assert.equal(cell(tr(html, OPEN), 'Multiplier'), '×"><b>9</b>');
  // The link carries the name as a query value, encoded.
  assert.ok(html.includes('href="/signal?v21=%3Cimg%20src%3Dx%20onerror%3D1%3E"'));
});

test('the recipe under the board is the bot\'s own lines and markets', () => {
  const html = M.boardHtml(boardAnswer('member'));
  const said = plain(html);
  for (const sentence of SNAP.recipe.lines) assert.ok(said.includes(sentence), sentence);
  assert.ok(said.includes(`Crypto (18): ${SNAP.recipe.crypto.symbols.join(', ')}`));
  assert.ok(said.includes(`Non-crypto (8): ${SNAP.recipe.non_crypto.symbols.join(', ')}`));
  assert.match(html, /<details/);
  // A number the bot changes is the number the page prints.
  const block = altered((b) => { b.recipe.lines[2] = 'Stop on the mark price 7 ATR from the entry.'; });
  assert.ok(plain(M.boardHtml(boardAnswer('member', { block })))
    .includes('Stop on the mark price 7 ATR from the entry.'));
});

// ── a refresh that fails ────────────────────────────────────────────────────

test('a board that could not be refreshed is drawn as that: no colour and no entry', () => {
  const answer = boardAnswer('member');
  assert.equal(answer.state, 'read');
  const html = M.boardHtml(answer, { refreshFailed: true });
  const said = plain(html);
  assert.match(said, /could not be refreshed/);
  assert.match(said, /the 15m close on 29 Dec 02:15 UTC/);
  assert.doesNotMatch(html, COLOURED);
  assert.equal(cell(tr(html, OPEN), 'Entry'), 'not offered: reading not current');
  assert.doesNotMatch(said, /until \d\d:\d\d UTC/);
  // Only `true` asks for it.
  for (const flag of [undefined, false, 1, 'yes']) {
    assert.match(M.boardHtml(answer, { refreshFailed: flag }), COLOURED);
  }
});

test('the panel loader: a first read that fails is a failure, not a board', async () => {
  const load = M.panelLoader();
  const boom = Object.assign(new Error('panel read failed: HTTP 503'), { status: 503 });
  await assert.rejects(() => load(async () => { throw boom; }), (e) => e === boom,
    'the read\'s own error reaches the panel, status and all');
  // A door that is not there answers "nothing" to the dashboard's reader.
  await assert.rejects(() => load(async () => null), /v2\.1 board/);
  await assert.rejects(() => load(async () => ({ state: 'read' })), /v2\.1 board/);
});

test('the panel loader: a refresh that fails keeps the last board and says so', async () => {
  const load = M.panelLoader();
  const answer = boardAnswer('member');
  const first = await load(async () => answer);
  assert.equal(first, M.boardHtml(answer));
  assert.match(first, COLOURED);

  for (const failing of [async () => { throw new Error('HTTP 503'); }, async () => null,
    async () => ({ state: 'unreadable' })]) {
    const kept = await load(failing);
    assert.equal(kept, M.boardHtml(answer, { refreshFailed: true }));
    assert.doesNotMatch(kept, COLOURED);
  }

  // The next good read is drawn as it is.
  const stale = boardAnswer('member', { nowMs: STALE_AT });
  assert.equal(await load(async () => stale), M.boardHtml(stale));
  const again = await load(async () => answer);
  assert.equal(again, first);
});

test('the panel loader: after "no reading yet" there is no board to keep', async () => {
  const load = M.panelLoader();
  await load(async () => boardAnswer('member'));
  assert.equal(plain(await load(async () => ({ state: 'absent', v21: null }))), M.ABSENT_TEXT);
  await assert.rejects(() => load(async () => { throw new Error('HTTP 503'); }), /HTTP 503/);
});

test('two panels do not share a held board', async () => {
  const one = M.panelLoader();
  const two = M.panelLoader();
  await one(async () => boardAnswer('member'));
  await assert.rejects(() => two(async () => { throw new Error('HTTP 503'); }), /HTTP 503/);
});

// ════════════════════════════════════════════════════════════════════════════
// one market
// ════════════════════════════════════════════════════════════════════════════

test('one market, read: every line the Telegram card has', () => {
  const html = M.cardHtml(cardAnswer('ARB'));
  const row = rowIn(SNAP, OPEN);
  assert.match(plain(html), /^v2\.1 · ARB · crypto/);
  assert.equal(line(html, 'side'), 'Side ▲ LONG · the bar before: short');
  assert.match(html, /chip--up/);
  assert.equal(line(html, 'read'),
    'Read 15m close 02:15 UTC, on 4h bars, the bar still forming included');
  assert.equal(line(html, 'close'), `Signal close ${priceOf(row.close)}`);
  assert.equal(line(html, 'atr'), `ATR(14) ${priceOf(row.atr)} (0.36% of the close)`);
  assert.equal(line(html, 'trail'), `UT trail ${priceOf(row.ut_trail)}`);
  assert.equal(line(html, 'trend'), '4h trend down · multiplier 0.5 (against the trend)');
  assert.equal(line(html, 'stop'), `Stop ref ${priceOf(row.stop_ref)} (3 ATR, on the mark price)`);
  assert.equal(line(html, 'take_profit'),
    `Take-profit ref ${priceOf(row.take_profit_ref)} ` +
    `(${SNAP.recipe.labels.tp_atr} ATR, 50% of the position, post-only)`);
  // The level beside those words is that many ATR from the signal's close.
  const reach = (Number(row.take_profit_ref) - Number(row.close)) / Number(row.atr);
  assert.ok(Math.abs(reach - Number(SNAP.recipe.tp_atr_mult)) < 1e-6, `${reach} ATR`);
  assert.equal(line(html, 'entry'),
    'Entry Open until 02:45 UTC (30 minutes from the first 15m close of this side).');
  assert.equal(hasLine(html, 'acted'), false, 'nothing is held');
  const said = plain(html);
  assert.ok(said.includes(M.REFERENCE_LEVELS));
  assert.ok(said.endsWith(M.PLACES_NOTHING));
  assert.doesNotMatch(said, /Not current/);
});

test('one market: the multiplier says which way it stands to the trend', () => {
  assert.equal(line(M.cardHtml(cardAnswer('BTC')), 'trend'),
    '4h trend up · multiplier 1.0 (with the trend)');
  assert.equal(line(M.cardHtml(cardAnswer('ARB')), 'trend'),
    '4h trend down · multiplier 0.5 (against the trend)');
  const unread = altered((b) => { rowIn(b, OPEN).trend = null; });
  assert.equal(line(M.cardHtml(cardAnswer('ARB', { block: unread })), 'trend'),
    '4h trend unread · multiplier 0.5 (no readable trend, counted as against it)');
});

test('one market: the numbers on the card are the recipe\'s', () => {
  const block = altered((b) => {
    b.recipe.stale_flip_max_age_minutes = 45;
    Object.assign(b.recipe.labels, {
      stop_atr: '7', tp_atr: '9', tp_percent: '25', trend_bar: '6h', crypto_bar: '6h' });
    b.recipe.signal.atr_period = 21;
  });
  const html = M.cardHtml(cardAnswer('ARB', { block }));
  const row = rowIn(SNAP, OPEN);
  assert.equal(line(html, 'stop'), `Stop ref ${priceOf(row.stop_ref)} (7 ATR, on the mark price)`);
  assert.equal(line(html, 'take_profit'),
    `Take-profit ref ${priceOf(row.take_profit_ref)} (9 ATR, 25% of the position, post-only)`);
  assert.equal(line(html, 'atr'), `ATR(21) ${priceOf(row.atr)} (0.36% of the close)`);
  assert.equal(line(html, 'trend'), '6h trend down · multiplier 0.5 (against the trend)');
  assert.equal(line(html, 'read'),
    'Read 15m close 02:15 UTC, on 6h bars, the bar still forming included');
  assert.equal(line(html, 'entry'),
    'Entry Open until 02:45 UTC (45 minutes from the first 15m close of this side).');
  const held = altered((b) => {
    b.recipe.labels.crypto_bar = '6h';
    rowIn(b, OPEN).acted_side = 'short';
  });
  assert.equal(line(M.cardHtml(cardAnswer('ARB', { block: held })), 'acted'),
    'Acted side ▼ SHORT. Live acts on one flip per 6h bar: this change waits for the next bar.');

  const other = altered((b) => {
    Object.assign(b.recipe.labels, { non_crypto_bar: '90m', trend_bar: '6h' });
  });
  const xau = M.cardHtml(cardAnswer('XAU', { block: other }));
  assert.equal(line(xau, 'read'), 'Read 15m close 02:15 UTC, on closed 90m bars');
  assert.equal(line(xau, 'trend'), '6h trend up');
});

test('one market: a closed window says when the side first showed', () => {
  const html = M.cardHtml(cardAnswer('BTC'));
  const expected = WORDS.entry.find((c) => c.name === 'BTCUSDT at the reading, current').text;
  assert.match(expected, /^closed\. A flip older than 30 minutes is close-only\. This side has shown since /);
  assert.equal(line(html, 'entry'), `Entry C${expected.slice(1)}`);
});

test('one market, non-crypto: close-only, with no multiplier, stop or take-profit', () => {
  const html = M.cardHtml(cardAnswer('XAU'));
  assert.match(plain(html), /^v2\.1 · XAU · non-crypto/);
  assert.equal(line(html, 'side'), 'Side ▲ LONG · the bar before: long');
  assert.equal(line(html, 'read'), 'Read 15m close 02:15 UTC, on closed 120m bars');
  assert.equal(line(html, 'trend'), '4h trend up');
  assert.equal(line(html, 'entry'),
    'Entry None. Non-crypto is close-only, so no multiplier, stop or take-profit applies.');
  for (const absent of ['stop', 'take_profit', 'acted']) assert.equal(hasLine(html, absent), false, absent);
  assert.ok(!plain(html).includes(M.REFERENCE_LEVELS), 'no levels, so no note about them');
  assert.ok(plain(html).endsWith(M.PLACES_NOTHING));
});

test('one market, not read: why, and no side', () => {
  const html = M.cardHtml(cardAnswer('SOL'));
  const said = plain(html);
  assert.match(said, /^v2\.1 · SOL · crypto/);
  assert.ok(said.includes('Not read: the candles could not be read (ConnectionError).'));
  assert.ok(said.includes('No side is shown for a market that was not read.'));
  assert.doesNotMatch(html, COLOURED);
  assert.doesNotMatch(said, /LONG|SHORT|\$/);
  for (const absent of ['side', 'close', 'stop', 'entry']) assert.equal(hasLine(html, absent), false);
  assert.ok(said.endsWith(M.PLACES_NOTHING));
});

test('one market on a reading that is not current: said so, no colour, no entry offered', () => {
  const html = M.cardHtml(cardAnswer('ARB', { nowMs: STALE_AT }));
  const said = plain(html);
  assert.ok(said.includes(WORDS.sentences.not_current.text));
  assert.doesNotMatch(html, COLOURED);
  assert.equal(line(html, 'side'), 'Side ▲ LONG · the bar before: short');
  assert.equal(line(html, 'entry'), 'Entry Not offered on a reading that is not current.');
});

test('one market whose change is held: the acted side, and that it waits', () => {
  const block = altered((b) => { rowIn(b, OPEN).acted_side = 'short'; });
  const html = M.cardHtml(cardAnswer('ARB', { block }));
  assert.equal(line(html, 'acted'),
    'Acted side ▼ SHORT. Live acts on one flip per 4h bar: this change waits for the next bar.');
});

test('one market: a value the row does not carry is a dash on its line', () => {
  const block = altered((b) => {
    const row = rowIn(b, OPEN);
    delete row.stop_ref;
    row.atr = 'abc';
    row.atr_pct = null;
    row.prev_side = 'flat';
  });
  const html = M.cardHtml(cardAnswer('ARB', { block }));
  assert.equal(line(html, 'stop'), `Stop ref ${DASH} (3 ATR, on the mark price)`);
  assert.equal(line(html, 'atr'), `ATR(14) ${DASH} (${DASH} of the close)`);
  assert.equal(line(html, 'side'), 'Side ▲ LONG', 'no "bar before" without a side to name');
});

test('one market, to a visitor: locked, with the server\'s note and a way in', () => {
  const html = M.cardHtml({ symbol: OPEN, base: 'ARB', locked: true,
    note: Access.V21_LOCK_NOTE, join: '/#join' });
  const said = plain(html);
  assert.match(said, /^v2\.1 · ARB/);
  assert.ok(said.includes(Access.V21_LOCK_NOTE));
  assert.match(html, /<a class="btn" href="\/#join">/);
  assert.doesNotMatch(html, COLOURED);
  assert.doesNotMatch(said, /LONG|SHORT|\$/);
  // A locked answer that still carried a row would not have it drawn.
  const leaky = M.cardHtml({ symbol: OPEN, base: 'ARB', locked: true, note: 'n', join: '/#join',
    row: cardAnswer('ARB').row, recipe: SNAP.recipe, state: 'read', as_of_ms: SNAP.as_of_ms });
  assert.doesNotMatch(plain(leaky), /LONG|SHORT|\$/);
});

test('one market, to a visitor: the way in is a path on this site, whatever the answer carries', () => {
  const locked = (join) => M.cardHtml({ symbol: OPEN, base: 'ARB', locked: true, note: 'n', join });
  for (const join of ['javascript:alert(1)', '//evil.test/x', 'https://evil.test/', 'evil', '', null,
    5, undefined, '/\\evil.test', '/ok"onclick="x']) {
    assert.match(locked(join), /<a class="btn" href="\/#join">/, `join ${String(join)}`);
  }
  assert.match(locked('/register?from=v21'), /<a class="btn" href="\/register\?from=v21">/);
});

test('one market when no reading has reached the website', () => {
  assert.equal(plain(M.cardHtml({ state: 'absent', row: null })), M.ABSENT_TEXT);
});

test('one market: an answer the page cannot read is "unavailable", never an empty card', () => {
  const good = cardAnswer('ARB');
  const broken = (fn) => { const a = structuredClone(good); fn(a); return a; };
  const unavailable = M.cardFault('unavailable');
  assert.match(plain(unavailable), /could not be read/);
  for (const [name, answer] of Object.entries({
    'nothing': null,
    'a word': 'card',
    'no state': {},
    'no row': broken((a) => { delete a.row; }),
    'a row that is not a row': broken((a) => { a.row = 'ARB'; }),
    'a row with no name': broken((a) => { delete a.row.base; }),
    'no recipe': broken((a) => { delete a.recipe; }),
    'a recipe with no labels': broken((a) => { delete a.recipe.labels; }),
    'no reading time': broken((a) => { delete a.as_of_ms; }),
    'a state this page does not know': broken((a) => { a.state = 'fresh'; }),
    'a recipe with no signal': broken((a) => { delete a.recipe.signal; }),
    'a recipe with no ATR period': broken((a) => { delete a.recipe.signal.atr_period; }),
    'a recipe that names no crypto market': broken((a) => { a.recipe.crypto.symbols = []; }),
    'a recipe with no non-crypto markets': broken((a) => { delete a.recipe.non_crypto.symbols; }),
    'a recipe with no entry window': broken((a) => { delete a.recipe.stale_flip_max_age_minutes; }),
    'a recipe missing one label': broken((a) => { delete a.recipe.labels.tp_percent; }),
    'a recipe with no lines': broken((a) => { a.recipe.lines = []; }),
  })) {
    assert.equal(M.cardHtml(answer), unavailable, name);
  }
  assert.notEqual(M.cardHtml(good), unavailable);
});

// ── the page: which answer is which sentence ────────────────────────────────

test('the page reads the door\'s status: found, not on the board, no market named, unavailable', () => {
  const good = cardAnswer('ARB');
  assert.equal(M.cardPage(200, good), M.cardHtml(good));

  const unknown = M.cardPage(404, { error: 'v21_symbol_unknown', reads: ['BTC', 'ETH', 'SOL'] });
  assert.equal(plain(unknown), 'v2.1 does not read that market. It reads: BTC, ETH, SOL.');
  // A 404 that is not this door's own answer is not "no such market": it is
  // a website that has no such door, or a proxy.
  for (const body of [null, {}, { error: 'not_found' }, '<html>']) {
    assert.equal(M.cardPage(404, body), M.cardFault('unavailable'), JSON.stringify(body));
  }
  // The list is the door's; a list that is not one is left out, not printed.
  assert.equal(plain(M.cardPage(404, { error: 'v21_symbol_unknown', reads: 'BTC' })),
    'v2.1 does not read that market.');
  assert.equal(plain(M.cardPage(404, { error: 'v21_symbol_unknown', reads: [] })),
    'v2.1 does not read that market.');

  assert.equal(plain(M.cardPage(400, { error: 'symbol_required' })), 'This link names no market.');
  // A 400 that is not this door's own is not a statement about the link.
  for (const body of [null, {}, { error: 'bad_request' }]) {
    assert.equal(M.cardPage(400, body), M.cardFault('unavailable'), JSON.stringify(body));
  }
  for (const status of [503, 500, 502, 401, 403, 0, 204, 301, undefined]) {
    assert.equal(M.cardPage(status, good), M.cardFault('unavailable'), `HTTP ${status}`);
  }
  assert.equal(M.cardPage(200, null), M.cardFault('unavailable'));
});

test('the market in the page\'s address is a query value', () => {
  assert.deepEqual(M.askedFrom('?v21=BTC'), { symbol: 'BTC' });
  assert.deepEqual(M.askedFrom('?v21=BTC%2FUSDT'), { symbol: 'BTC/USDT' });
  assert.deepEqual(M.askedFrom('?v21=%24btc&x=1'), { symbol: '$btc' });
  assert.deepEqual(M.askedFrom('?v21='), { missing: true });
  assert.deepEqual(M.askedFrom('?v21=%20%20'), { missing: true });
  for (const none of ['', '?', '?key=abc', '?v2=BTC', null, undefined]) {
    assert.deepEqual(M.askedFrom(none), { none: true }, String(none));
  }
  assert.equal(M.href('ARB'), '/signal?v21=ARB');
  assert.equal(M.href('BTC/USDT'), '/signal?v21=BTC%2FUSDT');
  assert.equal(M.apiHref('BTC/USDT'), '/api/signal/v21?symbol=BTC%2FUSDT');
  assert.equal(M.apiHref('ARB'), '/api/signal/v21?symbol=ARB');
  for (const none of [null, undefined, '', '  ', 5, {}]) {
    assert.equal(M.href(none), null);
    assert.equal(M.apiHref(none), null);
  }
});

// ── no sentence the page can print uses a word it must not ──────────────────

test('nothing the page prints calls anything "safe" or a "scam"', () => {
  const pages = [
    M.boardHtml(boardAnswer('member')),
    M.boardHtml(boardAnswer('member', { nowMs: STALE_AT })),
    M.boardHtml(boardAnswer('visitor')),
    M.boardHtml(boardAnswer('member'), { refreshFailed: true }),
    M.boardHtml({ state: 'absent', v21: null }),
    ...['ARB', 'BTC', 'XAU', 'SOL', 'DOT'].map((s) => M.cardHtml(cardAnswer(s))),
    M.cardHtml(cardAnswer('ARB', { nowMs: STALE_AT })),
    M.cardHtml({ symbol: OPEN, base: 'ARB', locked: true, note: Access.V21_LOCK_NOTE, join: '/#join' }),
    M.cardFault('unavailable'), M.cardFault('no_symbol'),
    M.cardPage(404, { error: 'v21_symbol_unknown', reads: ['BTC'] }),
  ];
  for (const html of pages) {
    assert.doesNotMatch(plain(html), /\b(safe|scam)\b/i);
  }
  assert.ok(pages.every((html) => typeof html === 'string' && html.length > 0));
});

// ════════════════════════════════════════════════════════════════════════════
// the page draws what the doors send
// ════════════════════════════════════════════════════════════════════════════

test('the board door\'s own answers draw: member, visitor, stale and absent', async () => {
  await site.withReading(site.reading(), async (port) => {
    const member = await site.get(port, '/api/signals/v21', 'member');
    assert.equal(member.status, 200);
    const html = M.boardHtml(member.data);
    assert.equal(html.match(/<tr data-v21=/g).length, 26);
    assert.match(html, COLOURED);
    assert.match(cell(tr(html, OPEN), 'Entry'), /^until \d\d:\d\d UTC$/);

    const visitor = await site.get(port, '/api/signals/v21');
    const seen = M.boardHtml(visitor.data);
    assert.equal(seen.match(/<tr data-v21=/g).length, 4);
    assert.match(plain(seen), /\+22 more on the board: /);
  });
  await site.withReading(site.reading(60 * 60 * 1000), async (port) => {
    const stale = await site.get(port, '/api/signals/v21', 'member');
    assert.equal(stale.data.state, 'stale');
    const html = M.boardHtml(stale.data);
    assert.doesNotMatch(html, COLOURED);
    assert.match(plain(html), /Not current\./);
  });
  await site.withServer(site.makeDb(), async (port) => {
    const absent = await site.get(port, '/api/signals/v21', 'member');
    assert.equal(absent.status, 200);
    assert.equal(plain(M.boardHtml(absent.data)), M.ABSENT_TEXT);
  });
});

test('the board door when it cannot look: the dashboard\'s reader throws, the page draws nothing', async () => {
  await site.withUnreadScan(async (port) => {
    const r = await site.get(port, '/api/signals/v21', 'member');
    assert.equal(r.status, 503);
    // What the dashboard's mustRead does with a 503 is throw; the loader
    // passes that on when it holds no board.
    const load = M.panelLoader();
    await assert.rejects(() => load(async () => { throw new Error(`HTTP ${r.status}`); }));
    // And the 503's body is not a reading either.
    assert.throws(() => M.boardHtml(r.data), /v2\.1 board/);
  });
});

test('the one-market door\'s own answers draw: member, visitor, unknown, unnamed, absent', async () => {
  await site.withReading(site.reading(), async (port) => {
    const page = async (search, who) => {
      const asked = M.askedFrom(search);
      const r = await site.get(port, M.apiHref(asked.symbol), who);
      return { r, html: M.cardPage(r.status, r.data) };
    };
    const member = await page('?v21=ARB', 'member');
    assert.equal(member.r.status, 200);
    assert.match(line(member.html, 'entry'), /^Entry Open until \d\d:\d\d UTC \(30 minutes from/);
    assert.match(line(member.html, 'stop'), /^Stop ref \$[\d.,]+ \(3 ATR, on the mark price\)$/);

    // Typed three ways, one market: the slash survives because it is a query value.
    for (const typed of ['?v21=BTC%2FUSDT', '?v21=btc', '?v21=%24BTC']) {
      const card = await page(typed, 'member');
      assert.equal(card.r.status, 200, typed);
      assert.match(plain(card.html), /^v2\.1 · BTC · crypto/, typed);
    }

    const visitor = await page('?v21=ARB');
    assert.equal(visitor.r.status, 200);
    assert.ok(plain(visitor.html).includes(Access.V21_LOCK_NOTE));
    assert.doesNotMatch(plain(visitor.html), /LONG|SHORT|\$/);

    const unknown = await page('?v21=DOGE', 'member');
    assert.equal(unknown.r.status, 404);
    assert.match(plain(unknown.html), /^v2\.1 does not read that market\. It reads: BTC, ETH, SOL, /);
    assert.doesNotMatch(plain(unknown.html), /DOGE/, 'what was typed is not printed back');

    const unnamed = await site.get(port, '/api/signal/v21?symbol=', 'member');
    assert.equal(unnamed.status, 400);
    assert.equal(plain(M.cardPage(unnamed.status, unnamed.data)), 'This link names no market.');
  });
  await site.withServer(site.makeDb(), async (port) => {
    const r = await site.get(port, '/api/signal/v21?symbol=BTC', 'member');
    assert.equal(plain(M.cardPage(r.status, r.data)), M.ABSENT_TEXT);
  });
  await site.withUnreadScan(async (port) => {
    const r = await site.get(port, '/api/signal/v21?symbol=BTC', 'member');
    assert.equal(M.cardPage(r.status, r.data), M.cardFault('unavailable'));
  });
});

// ════════════════════════════════════════════════════════════════════════════
// the signal page opens a v2.1 market
// ════════════════════════════════════════════════════════════════════════════

/** Run the page's boot with a stand-in address and network; the markup it left. */
async function booted(search, respond) {
  const el = { innerHTML: '' };
  const calls = [];
  const before = { location: global.location, fetch: global.fetch };
  global.location = { search, pathname: '/signal' };
  global.fetch = async (url, opts) => {
    calls.push({ url, opts });
    return respond(url);
  };
  try {
    SP.boot(el);
    // The page writes when its request settles.
    for (let i = 0; i < 20 && !el.innerHTML; i += 1) await new Promise((r) => setImmediate(r));
  } finally {
    global.location = before.location;
    global.fetch = before.fetch;
  }
  return { html: el.innerHTML, calls };
}
const answering = (status, body) => async () => ({
  status,
  json: async () => { if (body === undefined) throw new Error('not json'); return body; },
});

test('/signal?v21=ARB asks the one-market door, by query, and draws its card', async () => {
  const good = cardAnswer('ARB');
  const { html, calls } = await booted('?v21=ARB', answering(200, good));
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, '/api/signal/v21?symbol=ARB');
  assert.ok(calls[0].opts.signal, 'the request has a deadline');
  assert.equal(html, M.cardHtml(good));

  const slashed = await booted('?v21=BTC%2FUSDT', answering(200, cardAnswer('BTC')));
  assert.equal(slashed.calls[0].url, '/api/signal/v21?symbol=BTC%2FUSDT');
});

test('/signal?v21= draws each failure as what it is', async () => {
  const unknown = await booted('?v21=DOGE',
    answering(404, { error: 'v21_symbol_unknown', reads: ['BTC', 'ETH'] }));
  assert.equal(plain(unknown.html), 'v2.1 does not read that market. It reads: BTC, ETH.');

  const down = await booted('?v21=ARB', answering(503, { error: 'v21_unavailable' }));
  assert.equal(down.html, M.cardFault('unavailable'));

  const garbled = await booted('?v21=ARB', answering(200, undefined));
  assert.equal(garbled.html, M.cardFault('unavailable'), 'a body that did not parse is not a card');

  const offline = await booted('?v21=ARB', async () => { throw new Error('network'); });
  assert.equal(offline.html, M.cardFault('unavailable'));

  const unnamed = await booted('?v21=', answering(200, {}));
  assert.equal(plain(unnamed.html), 'This link names no market.');
  assert.equal(unnamed.calls.length, 0, 'nothing is asked for a link that names nothing');
});

test('/signal?v21= on a page whose model did not load says unavailable and asks nothing', async () => {
  // The model is a second script. A page that got one and not the other has
  // nothing to draw a card with, and must not sit on its skeleton.
  const file = require.resolve('../public/js/v21-board-model.js');
  const kept = require.cache[file];
  assert.ok(kept, 'the model is loaded in this process');
  require.cache[file] = { id: file, filename: file, loaded: true, exports: null };
  try {
    const { html, calls } = await booted('?v21=ARB', answering(200, cardAnswer('ARB')));
    assert.equal(html, SP.fault('unavailable'));
    assert.match(plain(html), /could not be read|unavailable|try again/i);
    assert.equal(calls.length, 0);
  } finally {
    require.cache[file] = kept;
  }
  // The control: with the model back, the same address draws the card.
  const again = await booted('?v21=ARB', answering(200, cardAnswer('ARB')));
  assert.equal(again.html, M.cardHtml(cardAnswer('ARB')));
});

test('a signal link without ?v21 still opens the signal it names', async () => {
  const { html, calls } = await booted('?key=abc', answering(200, {
    signal_key: 'abc', symbol: 'BTC/USDT', direction: 'LONG', thesis: 'T', counter_case: 'C' }));
  assert.equal(calls[0].url, '/api/signal?key=abc');
  assert.equal(html, SP.render({ symbol: 'BTC/USDT', direction: 'LONG', thesis: 'T', counter_case: 'C' }));
});

// ════════════════════════════════════════════════════════════════════════════
// the pages load it, and the dashboard asks the door honestly
// ════════════════════════════════════════════════════════════════════════════

const PUB = path.join(__dirname, '..', 'public');
const DASH_HTML = fs.readFileSync(path.join(PUB, 'dashboard.html'), 'utf8');
const SIGNAL_HTML = fs.readFileSync(path.join(PUB, 'signal.html'), 'utf8');
const DASH_RAW = fs.readFileSync(path.join(PUB, 'js', 'dashboard.js'), 'utf8');
// Comments blanked in place, so a position in one is the same position in the other.
const DASH_JS = codeOnly(DASH_RAW);
const APP_JS = fs.readFileSync(path.join(PUB, 'js', 'app.js'), 'utf8');
// The dashboard's wiring of the board panel (`mountV21Board`).
const PANEL_RAW = blockBetween(DASH_RAW,
  '// ── the v2.1 board panel: start', '// ── the v2.1 board panel: end', { min: 400 });
// How long a panel waits for its loader (app.js renderPanel).
const PANEL_WAIT_MS = Number(/const \{ timeoutMs = (\d+), empty = \{\} \} = opts;/.exec(APP_JS)[1]);

test('both pages load the model before the script that uses it', () => {
  for (const [name, html, user] of [
    ['dashboard.html', DASH_HTML, '/js/dashboard.js?v='],
    ['signal.html', SIGNAL_HTML, '/js/signal-page.js?v='],
  ]) {
    const model = html.indexOf('<script src="/js/v21-board-model.js?v=');
    assert.ok(model > 0, `${name} loads the model`);
    assert.ok(model < html.indexOf(user), `${name} loads it before ${user}`);
  }
});

test('the dashboard\'s v2.1 panel guards its read and gives up no later than the panel does', () => {
  const panels = loaderBodies(codeOnly(PANEL_RAW));
  assert.equal(panels.length, 1, 'one v2.1 panel');
  // Every panel that reads the board door, by name. The v2.1 panel draws the
  // board. The Agents panel reads the same answer for the live v2.1 card (the
  // owner, 7 Dec 2026: the card uses the data the board already uses), draws
  // no board, and is driven in the_agents_tab_shows_the_live_v21_bot.test.js.
  // A third reader fails here, and so does a named one that stops reading.
  const readers = loaderBodies(DASH_JS).filter((p) => /signals\/v21/.test(p.body));
  assert.deepEqual(readers.map((p) => (p.body === panels[0].body ? 'the v2.1 panel' : p.target)),
    ['the v2.1 panel', "C('agents')"], 'and no other panel reads the board door');
  assert.doesNotMatch(readers[1].body, /boardHtml|panelLoader|V21BoardModel/,
    'the Agents panel draws no board');
  const body = panels[0].body;
  assert.match(body, /mustRead\(await fetchJSON\('\/api\/signals\/v21'/, 'the board door, read strictly');
  assert.match(codeOnly(PANEL_RAW), /V21BoardModel/, 'drawn by the page model');
  assert.match(body, /throw new Error\(/, 'a model that did not load is a failure, not an empty board');
  // The fetch must end before the panel's own timer, or a failed refresh
  // lands after the panel stopped listening and the old board stays as it was.
  const budget = Number(/fetchJSON\('\/api\/signals\/v21', \{ timeoutMs: (\d+) \}/.exec(body)[1]);
  assert.ok(budget < PANEL_WAIT_MS,
    `the read (${budget}ms) ends before the panel gives up (${PANEL_WAIT_MS}ms)`);
  // And it must outlast the longest a starting website holds a call, or the
  // answer that hold was for arrives after the page stopped waiting.
  const { MAX_HOLD_MS } = require('../lib/not_ready_gate');
  assert.ok(Number.isInteger(MAX_HOLD_MS) && MAX_HOLD_MS > 0);
  assert.ok(budget > MAX_HOLD_MS, `the read (${budget}ms) outlasts a held call (${MAX_HOLD_MS}ms)`);
  assert.doesNotMatch(body, /auth: false/, 'the member\'s session is sent');
});

/**
 * The dashboard's own wiring of the board panel, run as it is written: with
 * the real page model and app.js's real strict read. Only the network, the
 * panel frame and the view's timer are stand-ins, and each records what it
 * was handed. `answers` is what the network gives next: a result as
 * fetchJSON shapes it, or an error to throw (a timeout, no network).
 */
function mountedBoard({ model = M } = {}) {
  const from = APP_JS.indexOf('function mustRead(r) {');
  assert.ok(from > 0, 'app.js still has mustRead');
  const mustRead = APP_JS.slice(from, APP_JS.indexOf('\n  }\n', from) + 4);
  const PanelErrorModel = require('../public/js/panel-error-model.js');
  const page = {
    self: model ? { V21BoardModel: model } : {},
    window: { PanelErrorModel },
    PanelErrorModel,
    answers: [],
    asked: [],
    panels: [],
    timers: [],
    // A visitor's page: the board is the model's own, with no paper-trade
    // door. The signed-in arm, with the real door, is driven in
    // open_paper_trade_buttons.test.js.
    LOGGED_IN: false,
  };
  page.fetchJSON = async (url, opts) => {
    page.asked.push({ url, opts: wire(opts === undefined ? null : opts) });
    assert.ok(page.answers.length > 0, 'the test gave the network nothing to answer');
    const next = page.answers.shift();
    if (next instanceof Error) throw next;
    return next;
  };
  page.renderPanel = (el, loader, opts) => { page.panels.push({ el, loader, opts }); };
  page.every = (ms, fn) => { page.timers.push({ ms, fn }); };
  vm.runInNewContext(`${mustRead}\n${PANEL_RAW}\nthis.mount = mountV21Board;`, page);
  return page;
}
const answered = (status, data) => ({ ok: status >= 200 && status < 300, status, data, unreadable: false });

test('the dashboard draws the board at once, and again on the view\'s timer', async () => {
  const page = mountedBoard();
  const el = { id: 'c-v21' };
  page.mount(el);
  assert.equal(page.panels.length, 1, 'drawn at once');
  assert.equal(page.panels[0].el, el, 'in the element it was given');
  assert.equal(page.panels[0].opts, undefined, 'with the panel\'s own wait');
  assert.equal(page.asked.length, 0, 'the read belongs to the panel\'s loader');

  const member = boardAnswer('member');
  page.answers.push(answered(200, member));
  assert.equal(await page.panels[0].loader(), M.boardHtml(member));
  assert.deepEqual(page.asked, [{ url: '/api/signals/v21', opts: { timeoutMs: 7000 } }]);

  assert.equal(page.timers.length, 1, 'one timer');
  page.timers[0].fn();
  assert.equal(page.panels.length, 2, 'the timer draws the panel again');
  assert.equal(page.panels[1].el, el);
  // A refresh never starts while the draw before it can still be waiting,
  // and a board that says "until 02:45 UTC" is never more than a minute old.
  assert.ok(page.timers[0].ms > PANEL_WAIT_MS, `every ${page.timers[0].ms}ms`);
  assert.ok(page.timers[0].ms <= 60000, `every ${page.timers[0].ms}ms`);
});

test('the dashboard: a refresh that fails redraws the board it holds as not refreshed', async () => {
  const member = boardAnswer('member');
  const failures = {
    'a 503': answered(503, { error: 'v21_unavailable' }),
    'a timeout': Object.assign(new Error('The operation was aborted'), { name: 'AbortError' }),
    'a body that did not parse': { ok: true, status: 200, data: null, unreadable: true },
    'an answer that is not a board': answered(200, { signals: [] }),
    'a website without the door': answered(404, { error: 'not_found' }),
  };
  for (const [name, failure] of Object.entries(failures)) {
    const page = mountedBoard();
    page.mount({});
    page.answers.push(answered(200, member));
    await page.panels[0].loader();
    // The view's timer draws again, and this time the door cannot be read.
    page.timers[0].fn();
    page.answers.push(failure);
    const html = await page.panels[1].loader();
    assert.equal(html, M.boardHtml(member, { refreshFailed: true }), name);
    assert.match(html, /Not refreshed/, name);
    assert.doesNotMatch(html, COLOURED, name);
    // And the next good read is drawn as it is.
    page.timers[0].fn();
    page.answers.push(answered(200, member));
    assert.equal(await page.panels[2].loader(), M.boardHtml(member), name);
  }
});

test('the dashboard: a first read that fails is the panel\'s failure, never an empty board', async () => {
  const strict = {
    'a 503': answered(503, { error: 'v21_unavailable' }),
    'a body that did not parse': { ok: true, status: 200, data: null, unreadable: true },
  };
  for (const [name, failure] of Object.entries(strict)) {
    const page = mountedBoard();
    page.mount({});
    page.answers.push(failure);
    await assert.rejects(page.panels[0].loader(), /panel read failed/, name);
  }
  // The strict read lets a 404 through as "nothing there". For this door
  // that is a website without the door, and it is not "no reading yet".
  const missing = mountedBoard();
  missing.mount({});
  missing.answers.push(answered(404, { error: 'not_found' }));
  await assert.rejects(missing.panels[0].loader(), /v2\.1 board/);

  const offline = mountedBoard();
  offline.mount({});
  offline.answers.push(new Error('network'));
  await assert.rejects(offline.panels[0].loader(), /network/);

  // The control: "no reading yet" is an answer, and is drawn as its sentence.
  const absent = mountedBoard();
  absent.mount({});
  absent.answers.push(answered(200, { state: 'absent', v21: null }));
  assert.equal(plain(await absent.panels[0].loader()), M.ABSENT_TEXT);
});

test('the dashboard: a page model that did not load is a failure, and nothing is asked', async () => {
  const page = mountedBoard({ model: null });
  page.mount({});
  assert.equal(page.panels.length, 1, 'the panel is still drawn, so it can say so');
  await assert.rejects(page.panels[0].loader(), /v21-board-model\.js did not load/);
  assert.equal(page.asked.length, 0);
});

test('the Signals view holds the board\'s container and mounts the board in it', () => {
  const container = '<div id="c-v21">';
  const mount = "mountV21Board(C('v21'))";
  assert.equal(DASH_RAW.split(container).length - 1, 1, 'one container');
  assert.equal(DASH_JS.split(mount).length - 1, 1, 'mounted once');
  assert.match(DASH_JS, /const C = id => document\.getElementById\('c-' \+ id\);/,
    'C(\'v21\') is the element with the id c-v21');
  const at = DASH_RAW.indexOf(container);
  // The container is in the Signals view's markup, and the mount follows it
  // inside the same view.
  const head = DASH_RAW.lastIndexOf('viewHead(', at);
  assert.ok(DASH_RAW.slice(head).startsWith("viewHead('Signals'"), 'the container is in the Signals view');
  const next = DASH_RAW.indexOf('viewHead(', at);
  const mounted = DASH_JS.indexOf(mount);
  assert.ok(at < mounted && mounted < next, 'and the board is mounted in that view');
});

test('the dashboard names the confluence panels with the bot\'s own label', () => {
  // The words are the model's constant, which is held to the bot's above.
  const uses = DASH_JS.match(/confluenceLabel\(\)/g) || [];
  assert.ok(uses.length >= 3, `the label is defined and printed on two panels, found ${uses.length}`);
  assert.match(DASH_JS, /V21BoardModel\.CONFLUENCE_LABEL/);
  assert.ok(!DASH_JS.includes(`'${M.CONFLUENCE_LABEL}'`), 'and is not written out a second time');
  // Which two: the signal stream and the engine's setups, each in its title.
  for (const title of ['<span data-i18n="dp.stream">Signal stream</span>',
    '<span data-i18n="dp.ecards">Engine\'s current setups</span>']) {
    const at = DASH_RAW.indexOf(title);
    assert.ok(at > 0, title);
    const heading = DASH_RAW.slice(at, DASH_RAW.indexOf('</h2>', at));
    assert.match(heading, /\$\{esc\(confluenceLabel\(\)\)\}/, title);
  }
});

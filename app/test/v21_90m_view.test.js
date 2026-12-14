'use strict';
/**
 * The v2.1 90m view on the website (public/js/v21-90m-view.js) says what the
 * bot says, shows no control that acts, and shows nothing it did not read.
 *
 * The bot's words for the same reading are tests/fixtures/v21_90m/web_words.json,
 * made by tests/test_v21_90m_web_words.py from web_snapshot.json. Here the
 * same snapshot goes through the website's own reader (lib/v21_90m_board.js)
 * and doors' shapes, and the model must print the bot's strings.
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');

const View = require('../public/js/v21-90m-view');
const Board = require('../lib/v21_90m_board');
const { codeOnly } = require('./helpers/code_only');
const Site = require('./helpers/v21_90m_site');
const Answers = require('./helpers/v21_90m_answers');

const REPO = path.join(__dirname, '..', '..');
const FIX = path.join(REPO, 'tests', 'fixtures', 'v21_90m');
const SNAP = JSON.parse(fs.readFileSync(path.join(FIX, 'web_snapshot.json'), 'utf8')).snapshot;
const WORDS = JSON.parse(fs.readFileSync(path.join(FIX, 'web_words.json'), 'utf8'));
const VIEW_SRC = fs.readFileSync(path.join(__dirname, '..', 'public', 'js', 'v21-90m-view.js'), 'utf8');
const CSS_SRC = fs.readFileSync(path.join(__dirname, '..', 'public', 'v21-90m.css'), 'utf8');
const DASH = fs.readFileSync(path.join(__dirname, '..', 'public', 'js', 'dashboard.js'), 'utf8');
const PAGE = fs.readFileSync(path.join(__dirname, '..', 'public', 'dashboard.html'), 'utf8');

// The doors' answers as routes/v21_90m.js builds them (helpers/v21_90m_answers.js,
// held to the real doors by the last tests in this file), at the words' time.
/** The /symbol answer a member gets at `at`. */
const symbolAnswer = (symbol, at = WORDS.at_ms, block = SNAP) => Answers.symbolAnswer(symbol, at, block);
/** The /board answer at `at` for a member (true) or a visitor (false). */
const boardAnswer = (member, at = WORDS.at_ms, block = SNAP) => Answers.boardAnswer(member, at, block);
/** The fetch result of the /stats door, as fetchJSON hands it over. */
function statsResult(at = WORDS.at_ms, block = SNAP) {
  return { ok: true, status: 200, unreadable: false, data: Answers.statsAnswer(at, block) };
}

const FIXTURE_FIGURES = (() => {
  // Every figure the measured fixture record holds, as it is printed.
  const out = new Set();
  for (const w of SNAP.record.windows) {
    for (const k of ['profit_factor', 'net_return_pct', 'max_drawdown_pct']) {
      if (w[k] !== null && w[k] !== undefined) out.add(String(w[k]));
    }
  }
  return [...out];
})();

/** Text as the view writes it into HTML: escaped, quotes included. */
const asWritten = (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;').replace(/'/g, '&#39;');

/** Every control in an HTML string: its tag, its attributes and its text. */
function controls(html) {
  const out = [];
  const re = /<(button|a|input|select|textarea|form|summary)\b([^>]*)>([\s\S]*?)(?:<\/\1>|$)/gi;
  let m;
  while ((m = re.exec(html)) !== null) out.push({ tag: m[1].toLowerCase(), attrs: m[2], text: m[3].replace(/<[^>]+>/g, '') });
  return out;
}
const ACTING = /\b(order|confirm|open|trade|copy|follow|buy|sell)\w*/i;

// ── the words are the bot's ──

test('the constants are the bot\'s', () => {
  for (const [name, value] of Object.entries(WORDS.constants)) {
    assert.strictEqual(View[name], value, name);
  }
});

test('every pair\'s card says what the bot\'s card says', () => {
  assert.ok(WORDS.cards.length >= 5, 'the fixture holds the pairs');
  for (const want of WORDS.cards) {
    assert.deepStrictEqual(View.cardWords(symbolAnswer(want.symbol)), want, want.symbol);
  }
});

test('a fresh flip on a reading past its deadline reads as stale, as on Telegram', () => {
  const late = WORDS.late;
  const got = View.cardWords(symbolAnswer(late.card.symbol, late.at_ms));
  assert.deepStrictEqual(got, late.card);
  assert.strictEqual(got.state, 'stale');
  assert.deepStrictEqual(got.levels, []);
});

test('the shadow record reads as the bot reads it, in every state', () => {
  const read = Board.readingOf(SNAP, WORDS.at_ms).board.record;
  const blank = { reason: null, sleeve: null, differences: [], windows: [], shown: [] };
  const cases = {
    read,
    pending: { ...blank, status: 'pending', as_of_ms: null },
    unreadable: { ...blank, status: 'unreadable', reason: 'record_shape', as_of_ms: null },
    stale: { ...blank, status: 'stale', as_of_ms: read.as_of_ms },
    one_window_shown: { ...read, shown: read.shown.slice(0, 1) },
  };
  for (const [name, record] of Object.entries(cases)) {
    assert.deepStrictEqual(View.recordView(record), WORDS.records[name], name);
  }
});

// ── what is never drawn ──

test('a pair that was not read shows no side, on the board and as a card', () => {
  const unread = WORDS.cards.filter((c) => !c.read);
  assert.ok(unread.length, 'the fixture has a pair that was not read');
  const html = View.boardHtml(boardAnswer(true), statsResult());
  for (const c of unread) {
    const row = html.split('<tr').find((r) => r.includes(`<td>${SNAP.rows.find((x) => x.symbol === c.symbol).base}</td>`));
    assert.ok(row, c.symbol);
    assert.ok(row.includes(c.unread), 'says why');
    assert.doesNotMatch(row, /LONG|SHORT|data-rc90-symbol/);
    const card = View.cardHtml(symbolAnswer(c.symbol));
    assert.doesNotMatch(card, /LONG|SHORT|rc90-card/);
    assert.match(card, /No side is shown for a pair that was not read/);
  }
});

test('only a fresh card draws an entry, levels and zones; the others never look like one', () => {
  for (const want of WORDS.cards.filter((c) => c.read)) {
    const html = View.cardHtml(symbolAnswer(want.symbol));
    const fresh = want.state === 'fresh';
    for (const mark of ['rc90-eline', 'rc90-zone-tp', 'rc90-zone-stop', 'rc90-e-ring', 'rc90-chip-e']) {
      assert.strictEqual(html.includes(mark), fresh, `${want.symbol} ${mark}`);
    }
    assert.strictEqual(/rc90-lv-entry rc90-on/.test(html), fresh, want.symbol);
    assert.ok(html.includes(View.SHADOW_FOOTER) && html.includes(View.BADGE) && html.includes(View.SIGNAL_NAME));
    assert.ok(html.includes(asWritten(View.NOT_A_TRADE)));
    assert.ok(html.includes(want.state_chip) && html.includes(want.entry) && html.includes(want.footer_left));
  }
});

test('the card draws no price: its chart is in R, and a missing chart says so', () => {
  const sol = symbolAnswer('SOLUSDT');
  const html = View.cardHtml(sol);
  assert.doesNotMatch(html, /\$|USD\s?\d/);
  assert.match(html, /R UNITS/);
  const none = View.cardHtml({ ...sol, chart: null });
  assert.ok(none.includes(View.NO_CHART));
  assert.doesNotMatch(none, /<svg/);
});

test('a trail point the bot could not place is left out, never drawn at zero', () => {
  const sol = symbolAnswer('SOLUSDT');
  const chart = { ...sol.chart, trail_r: sol.chart.trail_r.map((v, i) => (i < 3 ? null : v)) };
  const svg = View.chartSvg({ ...sol, chart }, View.cardWords(sol));
  const path_ = /<path d="([^"]+)" class="rc90-trail"/.exec(svg);
  assert.ok(path_, 'the rest of the trail is drawn');
  assert.strictEqual((path_[1].match(/M/g) || []).length, 1, 'one run, starting after the gap');
  const all = View.chartSvg({ ...sol, chart: { ...sol.chart, trail_r: sol.chart.trail_r.map(() => null) } }, View.cardWords(sol));
  assert.doesNotMatch(all, /rc90-trail/);
});

test('a pending, stale or unreadable record prints no figure, on the board and on a card', () => {
  const blank = { reason: null, sleeve: null, differences: [], windows: [], shown: [] };
  for (const record of [
    { ...blank, status: 'pending', as_of_ms: null },
    { ...blank, status: 'stale', as_of_ms: SNAP.record.as_of_ms },
    { ...blank, status: 'unreadable', reason: 'record_shape', as_of_ms: null },
  ]) {
    const block = { ...SNAP, record };
    const html = View.boardHtml(boardAnswer(true, WORDS.at_ms, block), statsResult(WORDS.at_ms, block))
      + View.cardHtml(symbolAnswer('SOLUSDT', WORDS.at_ms, block));
    assert.doesNotMatch(html, /PF \d|[+-]\d+(\.\d+)?%|\bn \d|max DD/, record.status);
    assert.doesNotMatch(html, /\b0(\.0+)?%/, 'never 0%');
    for (const figure of FIXTURE_FIGURES) assert.ok(!html.includes(figure), `${record.status}: ${figure}`);
    const said = WORDS.records[record.status];
    assert.ok(html.includes(asWritten(said.heading)) && html.includes(asWritten(said.note)), `${record.status} says why`);
  }
});

test('a read record shows both windows side by side, each with n and dates, and nothing hidden', () => {
  const html = View.boardHtml(boardAnswer(true), statsResult());
  const view = WORDS.records.read;
  assert.strictEqual(view.shown.length, 2);
  for (const w of view.shown) {
    assert.ok(html.includes(w.figures) && html.includes(w.facts), w.label);
  }
  const hidden = SNAP.record.windows.filter((w) => !SNAP.record.shown.includes(w.id));
  assert.ok(hidden.length, 'the fixture holds a window that is not shown');
  for (const w of hidden) assert.ok(!html.includes(w.label), w.id);
  assert.match(html, /1 more window\(s\) on record/);
});

test('a record that could not be fetched is said, not drawn as empty', () => {
  const html = View.boardHtml(boardAnswer(true), { ok: false, status: 503, data: { error: 'v21_90m_unavailable' } });
  assert.match(html, /could not be read right now/);
  const unparsed = View.boardHtml(boardAnswer(true), { ok: true, status: 200, unreadable: true, data: null });
  assert.match(unparsed, /could not be read right now/);
});

test('an answer the model cannot read throws, so the panel paints its error', () => {
  for (const bad of [null, 'x', [], { state: 'read' }, { state: 'read', v21_90m: { rows: 'x' } },
    { state: 'read', v21_90m: { rows: [], recipe: { labels: {} } } }]) {
    assert.throws(() => View.boardHtml(bad, statsResult()), /unreadable/, JSON.stringify(bad));
  }
  for (const bad of [null, { state: 'read', row: {} }]) {
    assert.throws(() => View.cardHtml(bad), /unreadable/);
  }
});

test('no reading yet says so, with no rows and no figure', () => {
  const html = View.boardHtml({ state: 'absent', v21_90m: null }, { ok: true, status: 200, data: { state: 'absent', record: null } });
  assert.ok(html.includes(View.ABSENT_TEXT));
  assert.match(html, /Shadow record: pending/);
  assert.doesNotMatch(html, /<table|LONG|SHORT/);
  assert.ok(View.cardHtml({ state: 'absent', row: null }).includes(View.ABSENT_TEXT));
});

test('a reading that is no longer current says so above the board', () => {
  const late = WORDS.late.at_ms;
  const html = View.boardHtml(boardAnswer(true, late), statsResult(late));
  assert.match(html, /Not current\. This is the reading of the 15m close on/);
  assert.doesNotMatch(html, /FRESH until/);
  assert.doesNotMatch(View.boardHtml(boardAnswer(true), statsResult()), /Not current/);
});

// ── no control that acts ──

test('the only controls are a pair\'s card button, the recipe and a sign-in link', () => {
  const pages = [
    View.boardHtml(boardAnswer(true), statsResult()),
    View.boardHtml(boardAnswer(false), statsResult()),
    ...WORDS.cards.map((c) => View.cardHtml(symbolAnswer(c.symbol))),
    View.cardHtml({ symbol: 'SOLUSDT', base: 'SOL', locked: true, note: 'x', join: '/#join' }),
  ];
  for (const html of pages) {
    for (const c of controls(html)) {
      const allowed = (c.tag === 'button' && /class="rc90-view"/.test(c.attrs) && c.text === 'Card')
        || (c.tag === 'summary' && c.text === 'The recipe')
        || (c.tag === 'a' && /href="\/#join"/.test(c.attrs) && c.text === 'Sign in');
      assert.ok(allowed, `a control the view must not have: <${c.tag}${c.attrs}>${c.text}`);
      assert.doesNotMatch(`${c.attrs} ${c.text}`, ACTING);
    }
  }
});

test('the view\'s source holds no acting control and asks no door but its own', () => {
  const code = codeOnly(VIEW_SRC);
  assert.doesNotMatch(code, /<(form|input|select|textarea)\b/);
  assert.doesNotMatch(code, /fetch\(|XMLHttpRequest|\bon[a-z]+=/i, 'the model fetches nothing and binds nothing');
  assert.doesNotMatch(code, /data-ptrade|data-trade|data-order|data-copy|data-follow/);
});

test('a visitor sees the sample, the locked rows and the sign-in, and no card button', () => {
  const html = View.boardHtml(boardAnswer(false), statsResult());
  assert.doesNotMatch(html, /data-rc90-symbol/);
  assert.match(html, /Sign in to see this pair/);
  assert.match(html, /href="\/#join">Sign in<\/a>/);
  const member = View.boardHtml(boardAnswer(true), statsResult());
  const read = WORDS.cards.filter((c) => c.read).length;
  assert.strictEqual((member.match(/data-rc90-symbol=/g) || []).length, read, 'a member gets a button per read pair');
});

test('the fresh flips sort first, and the rest keep the board\'s order', () => {
  const html = View.boardHtml(boardAnswer(true), statsResult());
  const order = [...html.matchAll(/data-rc90-symbol="([A-Z]+)"/g)].map((m) => m[1]);
  const fresh = WORDS.cards.filter((c) => c.read && c.state === 'fresh').map((c) => c.symbol);
  assert.deepStrictEqual(order.slice(0, fresh.length), fresh);
});

test('text from the wire is escaped, never markup', () => {
  const evil = '<img src=x onerror=alert(1)>';
  const answer = boardAnswer(true);
  answer.v21_90m.rows = answer.v21_90m.rows.map((r, i) => (i === 0 ? { ...r, base: evil } : r));
  answer.v21_90m.recipe = { ...answer.v21_90m.recipe, lines: [evil] };
  const html = View.boardHtml({ ...answer, admin_preview: true, banner: evil }, statsResult());
  assert.ok(!html.includes(evil));
  assert.ok(html.includes('&lt;img src=x onerror=alert(1)&gt;'));
});

// ── off, and the admin preview ──

test('off is the 404 with the off code, and nothing else', () => {
  assert.strictEqual(View.isOff({ ok: false, status: 404, data: { code: 'v21_90m_off', note: 'x' } }), true);
  assert.strictEqual(View.isOff({ ok: false, status: 404, data: { error: 'v21_90m_symbol_unknown' } }), false);
  assert.strictEqual(View.isOff({ ok: true, status: 200, data: { code: 'v21_90m_off' } }), false);
  assert.strictEqual(View.isOff({ ok: false, status: 503, data: null }), false);
  assert.strictEqual(View.isOff(null), false);
  assert.strictEqual(View.OFF_CODE, require('../lib/v21_90m_flag').OFF_CODE);
});

test('the operator\'s preview carries the banner on the board and the card', () => {
  const banner = require('../lib/admin_preview').BANNER;
  assert.strictEqual(banner, 'Admin preview. Not public.');
  const board = View.boardHtml({ ...boardAnswer(true), admin_preview: true, banner }, statsResult());
  const card = View.cardHtml({ ...symbolAnswer('SOLUSDT'), admin_preview: true, banner });
  for (const html of [board, card]) assert.ok(html.includes(`<p class="rc90-banner">${banner}</p>`));
  assert.doesNotMatch(View.boardHtml(boardAnswer(true), statsResult()), /rc90-banner/);
});

// ── wording ──

test('the view says no forbidden word and no AI label, and every card carries the shadow footer', () => {
  for (const [name, src] of [['v21-90m-view.js', codeOnly(VIEW_SRC)], ['v21-90m.css', CSS_SRC]]) {
    assert.doesNotMatch(src, /\bsafe\b|\bsafely\b|\bscam/i, name);
    assert.doesNotMatch(src, /AI[- ]generated|AI signal/i, name);
  }
  const html = WORDS.cards.filter((c) => c.read).map((c) => View.cardHtml(symbolAnswer(c.symbol)));
  for (const h of html) assert.ok(h.includes('Shadow paper results · not financial advice'));
});

test('no stat-looking figure is written into the view, its styles or the panel', () => {
  const panel = DASH.slice(DASH.indexOf('// ── the v2.1 90m panel: start'), DASH.indexOf('// ── the v2.1 90m panel: end'));
  assert.ok(panel.length > 100, 'the panel block is found');
  for (const [name, src] of [['v21-90m-view.js', codeOnly(VIEW_SRC)], ['v21-90m.css', CSS_SRC], ['panel', codeOnly(panel)]]) {
    assert.doesNotMatch(src, /PF\s*[:=]?\s*\d|profit.?factor\s*[:=]\s*\d|\bn\s*=\s*\d{2,}|[+-]\d+\.\d+%|drawdown\s*[:=]\s*-?\d/i, name);
    for (const figure of FIXTURE_FIGURES) assert.ok(!src.includes(figure), `${name}: ${figure}`);
  }
});

// ── the dashboard ──

test('the dashboard loads the model and its styles, and the panel starts hidden', () => {
  assert.match(PAGE, /<script src="\/js\/v21-90m-view\.js\?v=\d+" defer><\/script>/);
  assert.match(PAGE, /<link rel="stylesheet" href="\/v21-90m\.css\?v=\d+">/);
  assert.match(DASH, /<section class="panel" id="p-live90m" hidden>/);
  assert.match(DASH, /<div id="c-live90m"><\/div><div id="c-live90m-card"><\/div>/);
  assert.match(DASH, /mountLive90m\(document\.getElementById\('p-live90m'\), C\('live90m'\), C\('live90m-card'\)\)/);
});

test('the panel shows only on an answer that is not off, guards its reads, and asks by query', () => {
  const start = DASH.indexOf('function mountLive90m(');
  const body = DASH.slice(start, DASH.indexOf('// ── the v2.1 90m panel: end'));
  assert.ok(start > 0);
  assert.match(body, /View\.isOff\(board\)[\s\S]*?section\.hidden = true;[\s\S]*?return null;[\s\S]*?section\.hidden = false;/);
  assert.match(body, /mustRead\(board\)/);
  assert.match(body, /\/api\/v21-90m\/symbol\?symbol=\$\{encodeURIComponent\(symbol\)\}/);
  assert.doesNotMatch(body, /signals\/v21/);
  assert.doesNotMatch(codeOnly(body), /method:\s*'(POST|PUT|DELETE|PATCH)'/);
});

// ── the dashboard smoke's fixture ──

// The browser smokes run only where there is a Chromium, and CI's web job has
// none, so this is the part of their fixture CI can see. Without the 90m
// doors in it, the smoke's catch-all answered the board with a 200 that is
// not a board: only a 404 hides the panel, so it showed, and the loader threw
// (dashboard_views_render.smoke.test.js failed on c-live90m).
test('the dashboard smoke serves a member\'s 90m board and record, so the browser draws the populated panel', () => {
  const FX = require('./fixtures/dashboard_smoke_fixtures.js');
  const served = (p) => {
    const row = FX.find(([prefix]) => prefix === p);
    assert.ok(row, `the smoke serves ${p}`);
    return row[1];
  };
  const board = served('/api/v21-90m/board');
  const stats = served('/api/v21-90m/stats');
  assert.deepStrictEqual(board, boardAnswer(true), 'a member\'s board, at the reading\'s own time');
  assert.deepStrictEqual(stats, statsResult().data, 'the record, at the same time');
  assert.strictEqual(View.isOff({ ok: true, status: 200, data: board }), false, 'an answer that shows the panel');
  const html = View.boardHtml(board, { ok: true, status: 200, unreadable: false, data: stats });
  const read = SNAP.rows.filter((r) => r.state === 'read').length;
  assert.ok(read > 0 && read < SNAP.rows.length, 'the reading has pairs read and a pair not read');
  assert.strictEqual((html.match(/<tr\b/g) || []).length, SNAP.rows.length + 1, 'a row per pair, under the header');
  assert.strictEqual((html.match(/data-rc90-symbol=/g) || []).length, read, 'a card button per read pair');
  assert.strictEqual((html.match(/class="rc90-win"/g) || []).length, 2, 'the record\'s two windows');
});

// ── the real doors' answers are the shapes the tests above build ──

test('the doors answer in the shapes these tests draw, and the model reads them', async () => {
  await Site.withFlag('true', () => Site.withReading(Site.reading(), async (port) => {
    const board = await Site.get(port, '/api/v21-90m/board', 'member');
    const symbol = await Site.get(port, '/api/v21-90m/symbol?symbol=SOLUSDT', 'member');
    const stats = await Site.get(port, '/api/v21-90m/stats', 'member');
    assert.deepStrictEqual(Object.keys(board.data).sort(), Object.keys(boardAnswer(true)).sort());
    assert.deepStrictEqual(Object.keys(board.data.v21_90m).sort(), Object.keys(boardAnswer(true).v21_90m).sort());
    assert.deepStrictEqual(Object.keys(symbol.data).sort(), Object.keys(symbolAnswer('SOLUSDT')).sort());
    assert.deepStrictEqual(Object.keys(stats.data).sort(), Object.keys(statsResult().data).sort());
    assert.deepStrictEqual(Object.keys(stats.data.record).sort(), Object.keys(statsResult().data.record).sort());
    const html = View.boardHtml(board.data, { ok: true, status: 200, unreadable: false, data: stats.data });
    assert.ok(html.includes(WORDS.records.read.shown[0].facts));
    const card = View.cardHtml(symbol.data);
    assert.ok(card.includes('FRESH until') && card.includes(View.SHADOW_FOOTER));
  }));
});

test('off, a member\'s answer is the off answer and the operator\'s carries the banner', async () => {
  await Site.withFlag(undefined, () => Site.withReading(Site.reading(), async (port) => {
    const member = await Site.get(port, '/api/v21-90m/board', 'member');
    const visitor = await Site.get(port, '/api/v21-90m/board', 'visitor');
    for (const r of [member, visitor]) {
      assert.strictEqual(View.isOff({ ok: false, ...r }), true);
      assert.deepStrictEqual([r.status, r.data], [404, Answers.offAnswer()], 'the off answer the smoke serves is the door\'s');
    }
    const admin = await Site.get(port, '/api/v21-90m/board', 'admin');
    assert.strictEqual(View.isOff({ ok: true, ...admin }), false);
    assert.match(View.boardHtml(admin.data, { ok: false, status: 0, data: null }), /<p class="rc90-banner">Admin preview\. Not public\.<\/p>/);
  }));
});

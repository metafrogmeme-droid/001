'use strict';
/**
 * The Patterns tab's markup (public/js/pattern-cards.js), rendered under Node
 * from the bridge's own answers for the fixture store
 * (tests/fixtures/patterns/web_feed.json, web_scoreboard.json; the Python
 * parity test asserts those files are still the bridge's answers).
 *
 * What it proves:
 *   - PAPER ONLY: no button, link, form or input on a card or the scoreboard;
 *     the only controls are the three filters, and no visible string offers
 *     to trade, execute, confirm, copy or follow.
 *   - three values, not two: "off", "no signals yet", "feed stale",
 *     "unreadable" and an unavailable bridge are each a sentence, and none of
 *     them is an empty card grid.
 *   - every figure on the scoreboard is a string the payload carried: a
 *     planted number is printed, a different planted number replaces it, and
 *     the source holds no result-shaped literal.
 */

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const PC = require('../public/js/pattern-cards.js');
const { codeOnly } = require('./helpers/code_only');
const { fnText } = require('./helpers/fn_slice');

const FIX = path.join(__dirname, '..', '..', 'tests', 'fixtures', 'patterns');
const FEED = JSON.parse(fs.readFileSync(path.join(FIX, 'web_feed.json'), 'utf8'));
const BOARD = JSON.parse(fs.readFileSync(path.join(FIX, 'web_scoreboard.json'), 'utf8'));
const clone = (o) => JSON.parse(JSON.stringify(o));

// The text of every data-pc-text element, nested tags (the footer's <b>) included.
function texts(html) {
  const out = [];
  const re = /<([a-zA-Z][\w-]*)\b([^>]*)>/g;
  let m;
  while ((m = re.exec(html))) {
    if (!/\bdata-pc-text\b/.test(m[2])) continue;
    const tag = m[1];
    let depth = 1;
    let i = re.lastIndex;
    const open = new RegExp(`<${tag}\\b[^>]*>|</${tag}>`, 'g');
    open.lastIndex = i;
    let n;
    while (depth && (n = open.exec(html))) {
      depth += n[0][1] === '/' ? -1 : 1;
      if (!depth) out.push(html.slice(i, n.index).replace(/<[^>]+>/g, '').replace(/&amp;/g, '&').replace(/&#39;/g, "'").replace(/&quot;/g, '"').replace(/&lt;/g, '<').replace(/&gt;/g, '>'));
    }
  }
  return out;
}

const DOORS = /\b(trade (it|this|now)|take (it|this)|execute|confirm|copy|follow|mirror|buy|sell|place (an? )?order|go live|live trade)\b/i;

test('the fixture feed renders every card in both layouts', () => {
  for (const layout of ['A', 'B']) {
    const html = PC.feedHtml(FEED, layout);
    const cards = html.match(/data-pc-card\b/g) || [];
    assert.equal(cards.length, FEED.cards.length, layout);
    assert.equal((html.match(new RegExp(`class="pc pc--${layout} `, 'g')) || []).length, FEED.cards.length);
    for (const c of FEED.cards) {
      assert.ok(html.includes(`data-pattern="${c.pattern}"`));
      assert.ok(texts(html).includes(c.badge), 'every card carries the paper badge');
      assert.ok(texts(html).includes(c.footer_right), 'and the paper footer');
    }
    assert.equal(PC.layoutFor(719), 'A');
    assert.equal(PC.layoutFor(720), 'B');
  }
});

test('no order, confirm, execute or copy door: the only controls are the three filters', () => {
  const surfaces = [PC.feedHtml(FEED, 'A'), PC.feedHtml(FEED, 'B'), PC.scoreboardHtml(BOARD)];
  const preview = clone(FEED); preview.admin_preview = true;
  surfaces.push(PC.feedHtml(preview, 'B'));
  for (const html of surfaces) {
    assert.doesNotMatch(html, /<button\b|<a\b|<form\b|<input\b|<textarea\b/i, 'an actionable element');
    assert.doesNotMatch(html, /\bon[a-z]+\s*=/i, 'an inline handler');
    assert.doesNotMatch(html, /data-action|data-confirm|data-execute|data-copy|role="button"/i);
    assert.doesNotMatch(html, /\/api\/(trades|confirm|execute|orders?|copy)/i, 'a path to an order route');
    for (const s of texts(html)) assert.doesNotMatch(s, DOORS, `a visible string offers a trade: ${s}`);
  }
  const selects = [...PC.feedHtml(FEED, 'B').matchAll(/<select\b[^>]*>/g)].map((m) => m[0]);
  assert.equal(selects.length, 3);
  for (const s of selects) assert.match(s, /data-pc-filter="(pattern|pair|direction)"/);
});

test('the door test can fail: a planted button and a planted offer are both caught', () => {
  const planted = PC.feedHtml(FEED, 'B').replace('</div>', '<button>Execute</button></div>');
  assert.match(planted, /<button\b/i);
  assert.ok(texts('<p data-pc-text>Copy this trade</p>').some((s) => DOORS.test(s)));
});

test('flag off: the sentence, no cards, no scoreboard rows', () => {
  const off = { state: 'off', message: 'Pattern signals are not on yet', admin_preview: false };
  for (const html of [PC.feedHtml(off, 'A'), PC.feedHtml(off, 'B'), PC.scoreboardHtml(off)]) {
    assert.deepEqual(texts(html), ['Pattern signals are not on yet']);
    assert.doesNotMatch(html, /data-pc-card|<table/);
  }
});

test('an admin preview says so above everything it shows', () => {
  const preview = clone(FEED); preview.admin_preview = true; preview.banner = PC.BANNER;
  const html = PC.feedHtml(preview, 'B');
  assert.equal(PC.BANNER, 'Admin preview. Not public.');
  assert.equal(texts(html)[0], 'Admin preview. Not public.');
  assert.ok(html.indexOf('Admin preview. Not public.') < html.indexOf('data-pc-card'));
  const board = clone(BOARD); board.admin_preview = true;
  assert.equal(texts(PC.scoreboardHtml(board))[0], 'Admin preview. Not public.');
  // And without the preview there is no banner.
  assert.ok(!texts(PC.feedHtml(FEED, 'B')).includes('Admin preview. Not public.'));
});

test('absent, stale and refused feeds are sentences with no cards', () => {
  const cases = [
    [{ state: 'absent', message: 'no signals yet' }, 'Pattern feed: no signals yet.'],
    [{ state: 'stale', message: 'feed stale: the newest file is more than nine hours old, so no cards are shown' }, /^Pattern feed: feed stale/],
    [{ state: 'invalid', reason: 'no_prices', message: 'feed unreadable (no_prices), so no cards are shown' }, /^Pattern feed: feed unreadable \(no_prices\)/],
    [{ state: 'ok', cards: [], message: 'no open signals right now' }, 'Pattern feed: no open signals right now.'],
  ];
  for (const [feed, want] of cases) {
    const html = PC.feedHtml(feed, 'B');
    const t = texts(html);
    assert.equal(t.length, 1, JSON.stringify(t));
    if (want instanceof RegExp) assert.match(t[0], want); else assert.equal(t[0], want);
    assert.doesNotMatch(html, /data-pc-card/);
  }
});

test('an unreadable answer is said to be unreadable, never shown as "no signals"', () => {
  for (const bad of [null, undefined, [], 'x', {}, { state: 'ok' }, { state: 'ok', cards: 'x' }, { state: 'stale' }, { state: 'mystery', cards: [] }]) {
    const html = PC.feedHtml(bad, 'B');
    const t = texts(html).join(' ');
    assert.match(t, /does not read/, JSON.stringify(bad));
    assert.doesNotMatch(t, /no signals|no open signals/);
    assert.doesNotMatch(html, /data-pc-card/);
  }
  for (const bad of [null, [], {}, { state: 'ok' }, { state: 'ok', rows: 'x' }]) {
    const t = texts(PC.scoreboardHtml(bad)).join(' ');
    assert.match(t, /does not read/, JSON.stringify(bad));
    assert.doesNotMatch(t, /no results yet/);
  }
});

test('an unavailable bridge is named by its class, and its message never reaches the page', () => {
  const html = PC.unavailableHtml({ state: 'unavailable', error: 'BridgeOffline', detail: 'ECONNREFUSED 10.0.0.5:8000' }, 'pattern feed');
  assert.match(texts(html)[0], /^The pattern feed is unavailable right now \(BridgeOffline\)\./);
  assert.doesNotMatch(html, /ECONNREFUSED|10\.0\.0\.5/);
  const odd = PC.unavailableHtml({ state: 'unavailable', error: 'not a class <script>' }, 'pattern feed');
  assert.match(texts(odd)[0], /\(Error\)/);
  assert.doesNotMatch(odd, /<script>/);
  assert.equal(PC.isUnavailable({ ok: false, status: 503, data: { state: 'unavailable', error: 'X' } }), true);
  assert.equal(PC.isUnavailable({ ok: false, status: 503, data: null, unreadable: true }), false);
  assert.equal(PC.isUnavailable({ ok: true, status: 200, data: FEED }), false);
});

test('a missing route, an error status and an unreadable 2xx each say which, so an admin knows where to look', () => {
  const say = (payload, what) => texts(PC.unavailableHtml(Object.assign({ state: 'unavailable' }, payload), what || 'pattern feed'))[0];
  const TAIL = ' Nothing is shown rather than an empty list.';

  assert.equal(say({ error: 'BridgeRouteMissing', bridge_status: 404 }),
    'The pattern feed is unavailable right now (BridgeRouteMissing). The server that answered has no /chartpatterns route (HTTP 404): either /chartpatterns is not routed to the bot\'s bridge, or the bridge is a build without it.' + TAIL);
  assert.equal(say({ error: 'BridgeRouteMissing', bridge_status: 404 }, 'paper scoreboard'),
    'The paper scoreboard is unavailable right now (BridgeRouteMissing). The server that answered has no /chartpatterns route (HTTP 404): either /chartpatterns is not routed to the bot\'s bridge, or the bridge is a build without it.' + TAIL);
  assert.equal(say({ error: 'BridgeError', bridge_status: 500 }),
    'The pattern feed is unavailable right now (BridgeError). The server that answered returned an error status (HTTP 500) instead of the feed.' + TAIL);
  assert.equal(say({ error: 'BadBridgeResponse' }),
    'The pattern feed is unavailable right now (BadBridgeResponse). The bridge answered, but not with a feed this page can read.' + TAIL);

  // A status is printed only when it is one; anything else is left out, not guessed.
  for (const odd of [undefined, null, '500', 99, 600, 404.5, '<b>500</b>']) {
    const t = say({ error: 'BridgeError', bridge_status: odd });
    assert.equal(t, 'The pattern feed is unavailable right now (BridgeError). The server that answered returned an error status instead of the feed.' + TAIL, String(odd));
  }
  assert.match(say({ error: 'BridgeRouteMissing' }), /has no \/chartpatterns route: either/);

  // The codes that were already there keep their sentence.
  for (const name of ['BridgeOffline', 'BridgeTimeout', 'OSError']) {
    assert.equal(say({ error: name, bridge_status: 503 }), `The pattern feed is unavailable right now (${name}).` + TAIL, name);
  }
});

test('the scoreboard prints the payload\'s figures, with n beside each, and labels itself unvalidated', () => {
  const html = PC.scoreboardHtml(BOARD);
  const t = texts(html);
  assert.equal(t[0], 'Paper results · not yet validated');
  for (const r of BOARD.rows) {
    assert.ok(t.includes(r.group) && t.includes(r.n) && t.includes(r.hits), r.group);
    assert.ok(t.includes('too few trades to judge'));
  }
  assert.ok(t.includes('1 expired without a fill, counted apart.'));
  // A planted board's numbers are the ones printed; another plant replaces them.
  for (const [rate, mean, n] of [['61%', '+0.37R', 'n=43'], ['44%', '−0.12R', 'n=51']]) {
    const board = { state: 'ok', validated: true, label: null, min_trades: 30, too_few_text: 'too few trades to judge',
      rows: [{ group: 'All patterns', n, hits: 'x of y reached TP1', hit_rate: rate, mean }], expired: 0 };
    const got = texts(PC.scoreboardHtml(board));
    assert.ok(got.includes(rate) && got.includes(mean) && got.includes(n), JSON.stringify(got));
    assert.equal(got[0], 'Paper results', 'a validated board drops the not-validated label');
  }
  const empty = { state: 'absent', message: 'no results yet', label: 'Paper results · not yet validated', rows: [] };
  assert.deepEqual(texts(PC.scoreboardHtml(empty)), ['Paper results · not yet validated', 'Paper scoreboard: no results yet.']);
});

test('no result figure is written into the page code', () => {
  const src = codeOnly(fs.readFileSync(path.join(__dirname, '..', 'public', 'js', 'pattern-cards.js'), 'utf8'));
  const dash = codeOnly(fs.readFileSync(path.join(__dirname, '..', 'public', 'js', 'dashboard.js'), 'utf8'));
  const body = fnText(dash, 'renderPatterns');
  assert.ok(body.includes('RCPatternCards'), 'the slice is the tab renderer');
  // A percentage, an R multiple, an n= count, or "x of y": the four shapes a result takes.
  const RESULT = /\d+(\.\d+)?\s*%|[+\u2212-]\d+(\.\d+)?R\b|\bn=\d|\b\d+ of \d+\b/;
  for (const [name, code] of [['pattern-cards.js', src], ['renderPatterns', body]]) {
    const strs = [...code.matchAll(/'([^'\n]*)'|`([^`]*)`|"([^"\n]*)"/g)].map((m) => m[1] || m[2] || m[3] || '');
    const hits = strs.filter((s) => RESULT.test(s));
    assert.deepEqual(hits, [], `${name} writes a result figure into the page: ${hits.join(' | ')}`);
  }
  assert.ok(RESULT.test('57%') && RESULT.test('+1.2R') && RESULT.test('n=30') && RESULT.test('17 of 30'), 'the scan can fail');
});

// --- a pivot label is never drawn across the volume caption -------------------
// The same rule as the Telegram card (clear_of in bot/formatters/pattern_card.py).
// The web cannot measure text under Node, so widths are the renderer's own
// approximation, the one it decides with.

test('clearOf moves a label only when it overlaps, and keeps it in the plot', () => {
  const box = [100, 90, 200, 102];
  assert.equal(PC.clearOf(150, 40, 70, 14, box, 0, 600), 150);
  assert.equal(PC.clearOf(260, 40, 100, 14, box, 0, 600), 260);
  assert.ok(PC.clearOf(120, 40, 100, 14, box, 0, 600) + 20 <= 94 + 1e-9);
  assert.ok(PC.clearOf(190, 40, 100, 14, box, 0, 600) - 20 >= 206 - 1e-9);
  assert.equal(PC.clearOf(120, 40, 100, 14, box, 90, 600), 110);
});

function chartTexts(svg) {
  return [...svg.matchAll(/<text x="([\d.-]+)" y="([\d.-]+)"([^>]*)>([^<]*)<\/text>/g)].map((m) => {
    const size = Number((/font-size="([\d.]+)"/.exec(m[3]) || [])[1]);
    const ls = Number((/letter-spacing="([\d.]+)"/.exec(m[3]) || [0, 0])[1]);
    const anchor = (/text-anchor="(\w+)"/.exec(m[3]) || [])[1] || 'start';
    const text = m[4].replace(/&amp;/g, '&').replace(/&#39;/g, "'").replace(/&quot;/g, '"');
    return { x: Number(m[1]), y: Number(m[2]), size, ls, anchor, text };
  });
}

test('no pivot label crosses the volume caption, on any fixture card, in either layout', () => {
  for (const card of FEED.cards) {
    for (const layout of ['A', 'B']) {
      const texts = chartTexts(PC.chartSvg(card, layout));
      const cap = texts.find((t) => t.text === card.volume.chart_text);
      assert.ok(cap && cap.anchor === 'end', `${card.id} ${layout}: no caption`);
      const capW = cap.text.length * (cap.size * 0.62 + cap.ls);
      const pivots = card.chart.pivots.map((p) => p.label);
      const labels = texts.filter((t) => pivots.includes(t.text) && t.anchor === 'middle');
      assert.equal(labels.length, pivots.length, `${card.id} ${layout}: a pivot label is missing`);
      for (const l of labels) {
        const w = l.text.length * (l.size * 0.62 + l.ls);
        const apart = l.x + w / 2 < cap.x - capW || l.x - w / 2 > cap.x
          || l.y + 2 < cap.y - cap.size * 0.8 || l.y - l.size * 0.8 > cap.y + 2;
        assert.ok(apart, `${card.id} ${layout}: "${l.text}" crosses "${cap.text}"`);
      }
    }
  }
});

'use strict';
/**
 * One real sealed call in the hero, and every way it could become a lie.
 *
 * The day-root strip proves a SET: every call sealed on a finished day folds
 * into one hash. This proves a single DECISION (symbol, direction, three
 * prices) with a hash fixed at the moment the call was made. That is the
 * sentence the headline makes, and the card is how a visitor checks it.
 *
 * Which is exactly why a fabricated-looking hash here is worse than no card.
 * A visitor who copies it, checks it, and finds it does not verify does not
 * conclude "one card is broken": they conclude the whole page is theatre.
 *
 * THREE STATES, THREE SENTENCES (9 December 2026 redesign). The card used to
 * be "real or nothing": every failure hid it. In the hero, an absent card
 * reads as "nothing is sealed", which a failed read has no right to say. So:
 *
 *   call        a complete receipt arrived: the receipt, its seal, Verify
 *   none        the server answered 404 ("No sealed call yet"): said so
 *   unreadable  anything else (a dead feed, a 5xx, a body that is not a
 *               complete receipt): said to be unreadable, never "none"
 *
 * In none and unreadable nothing receipt-shaped is written: no seal, no
 * symbol, the body stays hidden. The planted red herring is still the
 * important case: a body that looks like a receipt in every respect except
 * that its seal is not a sha256.
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const html = fs.readFileSync(
  path.join(__dirname, '..', 'public', 'index.html'), 'utf8');

const START = "(function () {\n  var box = document.getElementById('latestCall');";

function source() {
  const i = html.indexOf(START);
  assert.ok(i > 0, 'latest-call IIFE not found — did the block move?');
  // Bounded by the IIFE's own close, not by the next tag: the tape block
  // shares this <script>.
  return html.slice(i, html.indexOf('\n})();\n', i) + 6);
}

function el(extra) {
  const attrs = {};
  return Object.assign({
    hidden: false,
    textContent: '',
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
  }, extra);
}

async function run(payload, { ok = true, status, reject = false, score = true } = {}) {
  const els = {
    latestCall: el(),
    lcStatus: el(),
    lcBody: el({ hidden: true }),
    lcSym: { textContent: '' },
    lcDir: { textContent: '', className: '' },
    lcLevels: { textContent: '' },
    lcSeal: { textContent: '' },
    lcAgo: { textContent: '' },
    lcVerify: { href: '/provable' },
  };
  const ctx = {
    document: { getElementById: (id) => els[id] || null },
    window: {},
    Date,
    Math,
    Number,
    isFinite,
    encodeURIComponent,
    AbortSignal: { timeout: () => null },
    fetch: () => (reject
      ? Promise.reject(new Error('network down'))
      : Promise.resolve({
        ok, status: status != null ? status : (ok ? 200 : 503),
        json: () => (payload instanceof Error ? Promise.reject(payload) : Promise.resolve(payload)),
      })),
  };
  // The page loads confidence-score.js before this block; `score: false`
  // drives the page where it did not load.
  if (score) ctx.window.RCConfidenceScore = require('../public/js/confidence-score');
  vm.createContext(ctx);
  vm.runInContext(source(), ctx);
  for (let i = 0; i < 8; i++) await Promise.resolve();
  els.state = els.latestCall.getAttribute('data-state');
  return els;
}

// Nothing receipt-shaped was written, and the sentence is the one for `state`.
function saidOnly(e, state, key, why = '') {
  const at = why ? ` (${why})` : '';
  assert.strictEqual(e.state, state, `state${at}`);
  assert.strictEqual(e.lcBody.hidden, true, `the receipt body stays hidden${at}`);
  assert.strictEqual(e.lcStatus.hidden, false, `a sentence is shown instead${at}`);
  assert.strictEqual(e.lcStatus.getAttribute('data-i18n'), key, `the sentence${at}`);
  assert.strictEqual(e.lcSeal.textContent, '', `no seal was written${at}`);
  assert.strictEqual(e.lcSym.textContent, '', `no symbol was written${at}`);
}
const unreadable = (e, why) => saidOnly(e, 'unreadable', 'home.lc_unread', why);

const SEAL = 'a3f'.repeat(21) + 'b';           // 64 hex
const GOOD = {
  kind: 'signal',
  seal: SEAL,
  seal_payload: '{"v":1}',
  current: {
    signal_key: 'sig:btc:1234', symbol: 'BTC/USDT', direction: 'LONG',
    entry_price: 64210, stop_loss: 63400, take_profit: 65900,
    // The signal row's own scale: the bot sends 0-1, and this fixture said
    // 72, which is how the card's `Math.round(conf) + '%'` printed a real
    // 0.72 as "1%" with every test green.
    confidence: 0.72, created_at: new Date(Date.now() - 3 * 60000).toISOString(),
  },
};

// ── the happy path ────────────────────────────────────────────────────────

test('a live call shown to a visitor: its market and its seal, never a side or a level', async () => {
  // app/lib/signal_access.js withholds the side and levels of a live call
  // from a visitor and keeps the seal public. The card shows what it got.
  const locked = { kind: 'signal', locked: true, seal: SEAL,
    current: { signal_key: 'sig:btc:9', symbol: 'BTC/USDT', created_at: GOOD.current.created_at } };
  const e = await run(locked);
  assert.strictEqual(e.state, 'call');
  assert.strictEqual(e.lcBody.hidden, false);
  assert.strictEqual(e.lcSym.textContent, 'BTC/USDT');
  assert.strictEqual(e.lcDir.textContent, '🔒');
  assert.strictEqual(e.lcSeal.textContent, SEAL);
  assert.match(e.lcLevels.textContent, /sign in to see the side and levels/);
  assert.strictEqual(e.lcVerify.href, '/call/sig%3Abtc%3A9');
  assert.doesNotMatch(e.lcLevels.textContent + e.lcDir.textContent, /LONG|SHORT|entry|stop|target/);
  // The other arm: "locked" with no market to show is not a receipt.
  unreadable(await run({ ...locked, current: { signal_key: 'sig:btc:9' } }), 'locked, no symbol');
});


test('a real receipt renders, and the sentence gives way to it', async () => {
  const e = await run(GOOD);
  assert.strictEqual(e.state, 'call');
  assert.strictEqual(e.lcBody.hidden, false);
  assert.strictEqual(e.lcStatus.hidden, true);
  assert.strictEqual(e.lcSym.textContent, 'BTC/USDT');
  assert.strictEqual(e.lcDir.textContent, 'LONG');
  assert.strictEqual(e.lcSeal.textContent, SEAL);
  assert.match(e.lcLevels.textContent, /64210/);
  assert.match(e.lcLevels.textContent, /confidence score 72 \(uncalibrated\)/);
  assert.doesNotMatch(e.lcLevels.textContent, /%/);
});

test('the confidence is a score, and without its wording it is left out', async () => {
  // A probability's spelling is never printed; the page that could not load
  // the wording omits the part like any other unread one.
  const e = await run(GOOD, { score: false });
  assert.strictEqual(e.state, 'call');
  assert.match(e.lcLevels.textContent, /64210/);
  assert.doesNotMatch(e.lcLevels.textContent, /confidence/);
  assert.doesNotMatch(e.lcLevels.textContent, /%/);
});

test('the verify link points at the call, key-escaped', async () => {
  const e = await run(GOOD);
  assert.strictEqual(e.lcVerify.href, '/call/sig%3Abtc%3A1234');
});

test('direction is never coloured as profit', async () => {
  // LONG is not "winning". The outcome does not exist yet — that is the
  // entire claim — so a green LONG would assert the one thing this card
  // exists to prove nobody knows.
  const e = await run(GOOD);
  assert.strictEqual(e.lcDir.className, 'muted');
  assert.ok(!/up|pos|green|win/i.test(e.lcDir.className));
});

// ── read, absent, unreadable ──────────────────────────────────────────────

test('a dead feed is said to be unreadable', async () => {
  unreadable(await run(null, { reject: true }));
});

test('a 5xx is unreadable, not "no call"', async () => {
  for (const status of [500, 502, 503]) unreadable(await run(GOOD, { ok: false, status }));
});

test('a 200 whose body does not parse is unreadable', async () => {
  unreadable(await run(new SyntaxError('Unexpected token <')));
});

test('a 404 "no sealed call yet" says so, and writes no empty receipt', async () => {
  const e = await run({ error: 'No sealed call yet' }, { ok: false, status: 404 });
  saidOnly(e, 'none', 'home.lc_none');
  assert.match(e.lcStatus.textContent, /No sealed call has been published yet/);
});

test('the three sentences are three different sentences', async () => {
  const none = await run({ error: 'No sealed call yet' }, { ok: false, status: 404 });
  const dead = await run(null, { reject: true });
  assert.notStrictEqual(none.lcStatus.textContent, dead.lcStatus.textContent);
  assert.match(dead.lcStatus.textContent, /could not be read/);
  assert.doesNotMatch(dead.lcStatus.textContent, /No sealed call/, 'a failed read never says nothing was sealed');
});

test('THE RED HERRING: a receipt-shaped body whose seal is not a sha256', async () => {
  // Everything else is present and plausible — symbol, direction, prices, a
  // key. Only the hash is wrong. This is the shape that would ship a
  // confident, checkable, FALSE claim, and the only defence is refusing to
  // believe a seal that is not 64 hex characters.
  for (const seal of ['', null, undefined, 'pending', 'A'.repeat(64),
    'a'.repeat(63), 'a'.repeat(65), 'z'.repeat(64), 0, SEAL + ' ']) {
    const e = await run({ ...GOOD, seal });
    unreadable(e, `seal=${JSON.stringify(seal)}`);
  }
});

test('a receipt with no key cannot be offered for verification', async () => {
  // The card's whole promise is "check this yourself". Without a key the
  // verify link goes nowhere, so no receipt is shown.
  for (const k of [undefined, null, '']) {
    unreadable(await run({ ...GOOD, current: { ...GOOD.current, signal_key: k } }), String(k));
  }
});

test('a receipt missing its symbol or direction is refused', async () => {
  for (const patch of [{ symbol: '' }, { symbol: null }, { direction: '' },
    { direction: null }]) {
    unreadable(await run({ ...GOOD, current: { ...GOOD.current, ...patch } }), JSON.stringify(patch));
  }
});

test('a body with no current block is refused', async () => {
  for (const bad of [{ seal: SEAL }, { seal: SEAL, current: null }, {}, null]) {
    unreadable(await run(bad), JSON.stringify(bad));
  }
});

// ── absent levels are omitted, never printed as zero ──────────────────────

test('an unreadable level is left out, and does not blank the others', async () => {
  // Omit, not guard: one missing price must not cost the card, and must not
  // print as `stop 0` — which reads as a stop at zero, the most dangerous
  // number on the row.
  const e = await run({
    ...GOOD, current: { ...GOOD.current, stop_loss: null, take_profit: 0 },
  });
  assert.strictEqual(e.state, 'call', 'the card survives');
  assert.match(e.lcLevels.textContent, /64210/, 'entry still shown');
  assert.ok(!/stop/.test(e.lcLevels.textContent), 'absent stop is omitted');
  assert.ok(!/\b0\b/.test(e.lcLevels.textContent), 'and never rendered as 0');
});

test('an absent confidence is omitted rather than shown as 0%', async () => {
  for (const c of [null, undefined, 0, 'n/a', NaN]) {
    const e = await run({ ...GOOD, current: { ...GOOD.current, confidence: c } });
    assert.ok(!/%/.test(e.lcLevels.textContent), `confidence=${String(c)}`);
  }
});

test('an undateable call shows no age rather than "0m"', async () => {
  for (const t of [null, undefined, 'soon', '']) {
    const e = await run({ ...GOOD, current: { ...GOOD.current, created_at: t } });
    assert.strictEqual(e.lcAgo.textContent, '', String(t));
    assert.strictEqual(e.state, 'call', 'but the receipt still shows');
  }
});

// ── the markup ────────────────────────────────────────────────────────────

function cardMarkup() {
  const i = html.indexOf('<div class="sealed-call" id="latestCall"');
  assert.ok(i > 0, 'the card is in the markup');
  return html.slice(i, html.indexOf('</figure>', i));
}

test('the card ships saying it is reading, with the receipt body hidden', () => {
  const markup = cardMarkup();
  assert.match(markup, /data-state="loading"/);
  assert.match(markup, /<div class="sc-body" id="lcBody" hidden>/);
  assert.ok(!/[0-9a-f]{64}/.test(markup), 'no placeholder hash in the markup');
  assert.ok(!/—/.test(markup), 'no em-dash placeholder row');
});

test('the card sits in the hero, links the full record and verifies the call', () => {
  const hero = html.slice(html.indexOf('<header class="hero'), html.indexOf('</header>'));
  assert.ok(hero.includes('id="latestCall"'), 'the sealed call is in the hero');
  assert.match(cardMarkup(), /<a class="sc-record small" href="\/track" data-i18n="home\.lc_record">See the full record<\/a>/);
  assert.match(cardMarkup(), /id="lcVerify"[^>]*data-i18n="home\.lc_verify">Verify this call</);
  assert.match(cardMarkup(), /data-i18n="lp\.tb_sealed">Sealed before the outcome</);
});

test('no dollar figure reaches this public surface', () => {
  assert.ok(!/\$\s?\d/.test(cardMarkup()));
  assert.ok(!/\$\s?\d/.test(source()));
});

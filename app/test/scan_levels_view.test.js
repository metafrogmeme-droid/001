'use strict';
/**
 * What a setup card and a deep-scan hit say about their levels and gates.
 *
 * `scan-levels-view.js` words three things the scan now sends: how a card's
 * entry and stop were placed, what the paper gate would say of the card as it
 * stands (six badges and one verdict line), and a deep-scan hit's side,
 * consensus, timeframe and levels with a button that fills the trade ticket.
 *
 * THE VERDICT HAS THREE SENTENCES and no others: "Blocked by your rule: …",
 * "Allowed: within your limits", "Needs your OK: …". A gate nobody read is
 * not a gate that passed, so a card with an unread gate is never "Allowed".
 * No sentence here calls a setup safe, or anything a scam.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const V = require('../public/js/scan-levels-view.js');

const T = (key, en) => en;
const text = (html) => String(html).replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim();

const badge = (gate, state, note = '') => ({ gate, state, note });
const ALL_PASS = V.GATES.map((g) => badge(g, 'pass', 'ok'));
const withState = (gate, state) => ALL_PASS.map((b) => (b.gate === gate ? badge(gate, state, 'n') : b));

const CARD = {
  symbol: 'SOL', direction: 'LONG', entry: '171.2', stop_loss: '167.8', tp1: '177.4',
  rr: '1.82', entry_offset_atr: 0.15, sl_basis: 'swing', tp_basis: 'structure', sl_pct: 1.986,
  limit_rests_until: '2026-12-19T16:00:00+00:00', expiry_basis: 'bar_tied', gates: ALL_PASS,
};

const HIT = {
  symbol: 'ETH/USDT', price: 1582.5, tf: '90m+4h', direction: 'SHORT', consensus: -0.71,
  raw_score: 4, score_norm: 0.8824, vol_ratio: 1.63,
  entry: '1586.1', stop_loss: '1612.0', tp1: '1540.2', tp2: '1520.0', rr: '1.77',
  entry_offset_atr: 0.15, sl_pct: 1.633, sl_basis: 'cap_pct', tp_basis: 'r_multiple',
};
const OPTS = { T, fmtPrice: (n) => String(n), base: (s) => String(s).replace('/USDT', '') };

// ── the verdict: three sentences ──────────────────────────────────────────

test('every gate passing is "Allowed: within your limits"', () => {
  const v = V.verdict({ gates: ALL_PASS });
  assert.equal(v.kind, 'allowed');
  assert.equal(V.say(T, v.w, v.params), 'Allowed: within your limits');
});

test('one failing gate is "Blocked by your rule", and names the gate', () => {
  const v = V.verdict({ gates: withState('RISK_REWARD', 'fail') });
  assert.equal(v.kind, 'blocked');
  assert.equal(V.say(T, v.w, v.params), 'Blocked by your rule: RISK_REWARD');
  // Two failing gates are both named, in the card's own order.
  const two = V.verdict({ gates: withState('RISK_REWARD', 'fail')
    .map((b) => (b.gate === 'LIQUIDITY' ? badge('LIQUIDITY', 'fail') : b)) });
  assert.equal(V.say(T, two.w, two.params), 'Blocked by your rule: LIQUIDITY, RISK_REWARD');
});

test('a soft gate is "Needs your OK", and a failing one beside it still blocks', () => {
  const soft = V.verdict({ gates: withState('TAKER_3BAR', 'soft') });
  assert.equal(soft.kind, 'needs_ok');
  assert.equal(V.say(T, soft.w, soft.params), 'Needs your OK: TAKER_3BAR (soft)');
  const both = V.verdict({ gates: withState('TAKER_3BAR', 'soft')
    .map((b) => (b.gate === 'CONFIDENCE' ? badge('CONFIDENCE', 'fail') : b)) });
  assert.equal(both.kind, 'blocked');
  assert.equal(V.say(T, both.w, both.params), 'Blocked by your rule: CONFIDENCE');
});

test('a gate nobody read is not a gate that passed', () => {
  // The scan takes no order-book reading, so two of the six badges are
  // usually unread on a card. Five passes and one unread is not "Allowed".
  const v = V.verdict({ gates: withState('LIQUIDITY', 'unread') });
  assert.equal(v.kind, 'needs_ok');
  assert.equal(V.say(T, v.w, v.params), 'Needs your OK: LIQUIDITY (not read yet)');
  assert.notEqual(V.verdict({ gates: withState('BID_DOMINANCE', 'unread') }).kind, 'allowed');
});

test('a gate that is switched off is neither a pass nor a refusal', () => {
  // Off beside passes: the passes are what was judged.
  assert.equal(V.verdict({ gates: withState('BID_DOMINANCE', 'off') }).kind, 'allowed');
  // Every gate off: nothing was judged, and the card says nothing.
  assert.equal(V.verdict({ gates: V.GATES.map((g) => badge(g, 'off')) }), null);
});

test('no badges is no verdict: an older bot\'s card is not called allowed', () => {
  for (const gates of [undefined, null, [], 'pass', {}, [{ gate: 'NOPE', state: 'pass' }],
    [{ gate: 'LIQUIDITY', state: 'great' }]]) {
    assert.equal(V.verdict({ gates }), null, JSON.stringify(gates));
    assert.equal(V.gateRowHtml({ gates }, T), '', JSON.stringify(gates));
  }
  assert.equal(V.verdict(null), null);
});

test('the verdict has three sentences, and none calls anything safe or a scam', () => {
  const sentences = [V.W.blocked.en, V.W.allowed.en, V.W.needsOk.en];
  assert.deepEqual(sentences, [
    'Blocked by your rule: {gates}', 'Allowed: within your limits', 'Needs your OK: {gates}']);
  for (const name of Object.keys(V.W)) {
    assert.ok(!/\b(safe|scam)/i.test(V.W[name].en), `${name}: ${V.W[name].en}`);
  }
  // And every card a gate can produce, drawn.
  for (const state of V.STATES) {
    for (const gate of V.GATES) {
      const html = V.gateRowHtml({ gates: withState(gate, state) }, T);
      assert.ok(!/\b(safe|scam)/i.test(text(html)), text(html));
      assert.match(text(html), /(Blocked by your rule: |Allowed: within your limits|Needs your OK: )/);
    }
  }
});

// ── the badges ────────────────────────────────────────────────────────────

test('six badges in the card\'s order, each with its state in words', () => {
  const gates = [badge('LIQUIDITY', 'unread', 'read when the card is tapped'),
    badge('MTF_ALIGNMENT', 'pass', '4h trend agrees'),
    badge('TAKER_3BAR', 'soft', 'does not confirm'),
    badge('BID_DOMINANCE', 'off', ''),
    badge('CONFIDENCE', 'pass', '0.62 against a floor of 0.5'),
    badge('RISK_REWARD', 'fail', '1.10 against a minimum of 1.5')];
  const html = V.gateRowHtml({ gates }, T);
  const order = V.GATES.map((g) => html.indexOf('>' + g + ' '));
  assert.ok(order.every((i) => i >= 0), html);
  assert.deepEqual([...order].sort((a, b) => a - b), order, 'the badges are in the card\'s order');
  // The state is written, not only coloured.
  assert.match(text(html), /LIQUIDITY not read yet/);
  assert.match(text(html), /MTF_ALIGNMENT pass/);
  assert.match(text(html), /TAKER_3BAR soft/);
  assert.match(text(html), /BID_DOMINANCE off/);
  assert.match(text(html), /RISK_REWARD fail/);
  // The gate's own note is the badge's title.
  assert.match(html, /title="1\.10 against a minimum of 1\.5"/);
});

test('only a measured state carries a colour', () => {
  const cls = (state) => {
    const html = V.gateRowHtml({ gates: [badge('LIQUIDITY', state)] }, T);
    return /<span class="(chip[^"]*)"/.exec(html)[1];
  };
  assert.equal(cls('pass'), 'chip chip--up');
  assert.equal(cls('soft'), 'chip chip--warn');
  assert.equal(cls('fail'), 'chip chip--down');
  // Unread and off are muted: green would say a gate passed that nobody asked.
  assert.equal(cls('unread'), 'chip muted');
  assert.equal(cls('off'), 'chip muted');
});

test('what the bot sent is escaped, note and all', () => {
  const html = V.gateRowHtml({ gates: [badge('LIQUIDITY', 'fail', '"><img src=x onerror=1>')] }, T);
  assert.ok(!/<img/.test(html), html);
  assert.match(html, /&lt;img/);
});

// ── how a card's levels were placed ───────────────────────────────────────

test('the entry says it is a limit, and how far back in ATRs', () => {
  assert.equal(V.entryNote(CARD, T), 'Limit, 0.15×ATR back');
  assert.equal(V.entryNote({ ...CARD, entry_offset_atr: 0.3 }, T), 'Limit, 0.3×ATR back');
  // Unread is not zero: no figure, no sentence.
  for (const v of [undefined, null, '', '0.15', NaN, true, -0.1]) {
    assert.equal(V.entryNote({ ...CARD, entry_offset_atr: v }, T), '', String(v));
  }
  // A measured zero is a limit at the scan price, and says so.
  assert.equal(V.entryNote({ ...CARD, entry_offset_atr: 0 }, T), 'Limit, 0×ATR back');
});

test('the stop says what it came from and how far it is', () => {
  assert.equal(V.stopNote(CARD, T), 'Swing stop, 1.99% away');
  assert.equal(V.stopNote({ ...CARD, sl_basis: 'cap_atr' }, T), 'ATR-capped stop, 1.99% away');
  assert.equal(V.stopNote({ ...CARD, sl_basis: 'cap_pct', sl_pct: 2 }, T), 'Percent-capped stop, 2.00% away');
  // A basis this build does not know: the distance alone.
  assert.equal(V.stopNote({ ...CARD, sl_basis: 'something' }, T), 'Stop 1.99% away');
  // No distance on record: nothing, never "0.00% away".
  for (const v of [undefined, null, '', '1.9', NaN]) {
    assert.equal(V.stopNote({ ...CARD, sl_pct: v }, T), '', String(v));
  }
});

test('a paper limit\'s deadline is named only when the card carries one', () => {
  const at = (iso) => `[${iso}]`;
  assert.equal(V.restsNote(CARD, T, at), 'A paper limit rests until [2026-12-19T16:00:00+00:00]');
  assert.equal(V.restsNote({ ...CARD, limit_rests_until: undefined }, T, at), '');
  assert.equal(V.restsNote({ ...CARD, limit_rests_until: 'soon' }, T, at), '', 'not a time');
  // The card's own word for the rule: a deadline under another rule is not
  // described as a bar close.
  assert.equal(V.restsNote({ ...CARD, expiry_basis: 'wall_clock' }, T, at), '');
});

test('an older bot\'s card gets no notes and no badge row', () => {
  const older = { symbol: 'BTC', direction: 'LONG', entry: '62970', stop_loss: '62750',
    tp1: '63300', rr: '1.5', trigger: 'RSI 55' };
  assert.equal(V.entryNote(older, T), '');
  assert.equal(V.stopNote(older, T), '');
  assert.equal(V.restsNote(older, T), '');
  assert.equal(V.gateRowHtml(older, T), '');
});

// ── the deep-scan hit ─────────────────────────────────────────────────────

test('a hit shows its side, how far the patterns agree, and its timeframes', () => {
  const html = V.deepScanReadHtml(HIT, OPTS);
  assert.match(html, /chip--down[^>]*>SHORT</);
  assert.match(text(html), /Consensus -0\.71/);
  assert.match(html, /<span class="chip"[^>]*>90m\+4h<\/span>/, 'the timeframe badge');
  const long = V.deepScanReadHtml({ ...HIT, direction: 'LONG', consensus: 0.6 }, OPTS);
  assert.match(long, /chip--up[^>]*>LONG</);
  assert.match(text(long), /Consensus \+0\.60/);
});

test('a hit shows entry, stop, target and ratio, and how they were placed', () => {
  const t = text(V.deepScanReadHtml(HIT, OPTS));
  assert.match(t, /Entry 1586\.1/);
  assert.match(t, /Stop 1612/);
  assert.match(t, /Target 1540\.2/);
  assert.match(t, /R:R 1\.77/);
  assert.match(t, /Limit, 0\.15×ATR back/);
  assert.match(t, /Percent-capped stop, 1\.63% away/);
});

test('Open Trade fills the ticket with the hit\'s own levels, as a limit', () => {
  const html = V.deepScanReadHtml(HIT, OPTS);
  const m = /<button[^>]*data-ptrade='([^']*)'[^>]*>([^<]*)<\/button>/.exec(html);
  assert.ok(m, html);
  assert.equal(m[2], 'Open Trade');
  const payload = JSON.parse(m[1].replace(/&quot;/g, '"'));
  assert.deepEqual(payload, { d: 'SHORT', sy: 'ETH', e: 1586.1, sl: 1612, tp: 1540.2, ot: 'limit' });
  assert.deepEqual(V.ticket(HIT, OPTS.base), payload);
  // What the button does, in words beside it. It places nothing.
  assert.match(text(html), /Opens the trade ticket with these levels\. Nothing is placed until you review and confirm there\./);
});

test('the button is offered only for a whole set of levels on a known side', () => {
  const none = (hit, why) => {
    assert.equal(V.ticket(hit, OPTS.base), null, why);
    assert.ok(!/data-ptrade/.test(V.deepScanReadHtml(hit, OPTS)), why);
  };
  none({ ...HIT, direction: null }, 'no side');
  none({ ...HIT, direction: 'BUY' }, 'a word that is not a side');
  none({ ...HIT, stop_loss: undefined }, 'no stop');
  none({ ...HIT, entry: '0' }, 'an entry of zero is no entry on record');
  none({ ...HIT, tp1: 'abc' }, 'a target that is not a number');
  none({ ...HIT, no_levels: 'rsi' }, 'the sweep said it placed no levels');
  none({ ...HIT, stop_loss: '1500' }, 'a SHORT with its stop below the entry');
  none({ ...HIT, tp1: '1700' }, 'a SHORT with its target above the entry');
  none({ ...HIT, symbol: '' }, 'no market');
  // A visitor's sample shows the levels and offers no ticket: there is none
  // to open without an account.
  const sample = V.deepScanReadHtml({ ...HIT, teaser: true }, OPTS);
  assert.ok(!/data-ptrade/.test(sample));
  assert.match(text(sample), /Entry 1586\.1/);
});

test('the page may hand in its own door, and it is drawn in place of the button', () => {
  const calls = [];
  const door = (pt, hit) => { calls.push([pt, hit]); return '<button type="button" data-own="1">Own door</button>'; };
  const html = V.deepScanReadHtml(HIT, { ...OPTS, door });
  // Handed the ticket this module would have put on its own button, and the hit.
  assert.equal(calls.length, 1);
  assert.deepEqual(calls[0][0], { d: 'SHORT', sy: 'ETH', e: 1586.1, sl: 1612, tp: 1540.2, ot: 'limit' });
  assert.equal(calls[0][1], HIT);
  // Its markup is used as given, beside the same sentence; the module's own
  // button is not drawn as a second one.
  assert.match(html, /<button type="button" data-own="1">Own door<\/button><span class="muted small">Opens the trade ticket/);
  assert.ok(!/data-ptrade/.test(html));
  assert.equal((html.match(/<button/g) || []).length, 1);
  // Everything above the button is what it was without a door.
  const plain = V.deepScanReadHtml(HIT, OPTS);
  assert.equal(html.slice(0, html.indexOf('<div class="mt-2" style="display:flex;gap:8px')),
    plain.slice(0, plain.indexOf('<div class="mt-2" style="display:flex;gap:8px')));
});

test('a door that answers nothing draws no button and no sentence about one', () => {
  for (const nothing of ['', null, undefined]) {
    const html = V.deepScanReadHtml(HIT, { ...OPTS, door: () => nothing });
    assert.ok(!/<button|data-ptrade/.test(html), String(nothing));
    assert.ok(!/Opens the trade ticket/.test(text(html)), String(nothing));
    assert.match(text(html), /Entry 1586\.1/, 'the reading is still there');
  }
  // Something that is not a function is no door: the module's button stays.
  assert.match(V.deepScanReadHtml(HIT, { ...OPTS, door: 'x' }), /data-ptrade=/);
});

test('the door is asked only where the module would have offered its own button', () => {
  let asked = 0;
  const door = () => { asked += 1; return '<button type="button">x</button>'; };
  for (const hit of [{ ...HIT, direction: null }, { ...HIT, no_levels: 'rsi' }, { ...HIT, stop_loss: '1500' },
    { ...HIT, teaser: true }, { ...HIT, symbol: '' }]) {
    assert.ok(!/<button/.test(V.deepScanReadHtml(hit, { ...OPTS, door })), JSON.stringify(hit));
  }
  assert.equal(asked, 0);
});

test('a ranked hit is one the sweep gave a direction key, and an offer is never a sample\'s', () => {
  assert.equal(V.ranked(HIT), true);
  assert.equal(V.ranked({ ...HIT, direction: null }), true, 'ranked, with no side');
  const { direction, ...older } = HIT;
  assert.equal(direction, 'SHORT');
  assert.equal(V.ranked(older), false);
  for (const junk of [null, undefined, 'x', []]) assert.equal(V.ranked(junk), false);
  assert.deepEqual(V.offer(HIT, OPTS.base), V.ticket(HIT, OPTS.base));
  assert.notEqual(V.offer(HIT, OPTS.base), null);
  assert.equal(V.offer({ ...HIT, teaser: true }, OPTS.base), null);
  assert.notEqual(V.ticket({ ...HIT, teaser: true }, OPTS.base), null, 'the levels themselves are a ticket');
  assert.equal(V.offer({ ...HIT, no_levels: 'rsi' }, OPTS.base), null);
  assert.equal(V.offer(null, OPTS.base), null);
});

test('a hit with no levels says why, in the sweep\'s own four reasons', () => {
  const say = (why) => text(V.deepScanReadHtml({ symbol: 'ADA/USDT', tf: '4h', direction: null,
    consensus: 0.05, no_levels: why }, OPTS));
  assert.match(say('mixed'), /Mixed, no side/);
  assert.match(say('mixed'), /No levels: the patterns do not agree on a side\./);
  assert.match(say('rsi'), /No levels: RSI is past the limit for this side\./);
  assert.match(say('volume'), /No levels: volume is below the filter\./);
  assert.match(say('atr'), /No levels: volatility could not be read\./);
  // A reason this build does not know is an incomplete reading, not a guess.
  assert.match(say('something'), /No levels: the reading was incomplete\./);
  assert.ok(!/Entry/.test(say('mixed')));
});

test('a consensus nobody read is left out, never drawn as zero', () => {
  const html = V.deepScanReadHtml({ ...HIT, consensus: null }, OPTS);
  assert.ok(!/Consensus/.test(text(html)), text(html));
  // A measured zero is a reading: the patterns cancel exactly.
  assert.match(text(V.deepScanReadHtml({ symbol: 'X', direction: null, consensus: 0,
    no_levels: 'mixed' }, OPTS)), /Consensus 0\.00/);
});

test('two timeframes that disagree say so', () => {
  const t = text(V.deepScanReadHtml({ ...HIT, tf: '4h', tf_conflict: true }, OPTS));
  assert.match(t, /90m and 4h disagree\. The 4h read is shown\./);
  assert.ok(!/disagree/.test(text(V.deepScanReadHtml(HIT, OPTS))));
});

test('a hit from an older bot, or the live lookup, draws nothing new', () => {
  const older = { symbol: 'BTC/USDT', price: 65000, chg: -0.3, rsi: 35, vol_spike: false,
    chart_patterns: [], candle_patterns: {} };
  assert.equal(V.deepScanReadHtml(older, OPTS), '');
  assert.equal(V.deepScanReadHtml(null, OPTS), '');
});

test('everything a hit carries is escaped', () => {
  const html = V.deepScanReadHtml({ ...HIT, tf: '<b>4h</b>', symbol: 'E"TH/USDT' },
    { ...OPTS, base: (s) => String(s).replace('/USDT', '') });
  assert.ok(!/<b>4h/.test(html), html);
  assert.ok(!/sy":"E"TH/.test(html), 'a quote in a symbol must not close the attribute');
});

// ── the dictionary ────────────────────────────────────────────────────────

test('every key the module can emit resolves in all fourteen languages', () => {
  const i18n = require(path.join(__dirname, '..', 'public', 'js', 'i18n.js'));
  const LANGS = i18n.LANGS.map((l) => l.code);
  assert.ok(LANGS.length >= 14, `expected fourteen languages, saw ${LANGS.length}`);
  assert.deepEqual(V.KEYS, Object.keys(V.W).map((k) => V.W[k].key));
  for (const name of Object.keys(V.W)) {
    const { key, en } = V.W[name];
    assert.match(key, /^dd\.sl_/, `${key} is not this module's to spell`);
    const row = i18n.STRINGS[key];
    assert.ok(row, `${key} is in no dictionary`);
    // The dictionary's English is the module's English: one sentence, not two.
    assert.equal(row.en, en, key);
    for (const lang of LANGS) {
      // STRINGS directly: `translate()` falls back to English, so a guard
      // that resolves through it cannot see a missing translation.
      assert.ok(typeof row[lang] === 'string' && row[lang].trim(), `${key} has no ${lang}`);
      for (const slot of en.match(/\{[a-z]+\}/g) || []) {
        assert.ok(row[lang].includes(slot), `${key} [${lang}] lost ${slot}`);
      }
      assert.ok(!/\b(safe|scam)\b/i.test(row[lang]), `${key} [${lang}]: ${row[lang]}`);
    }
  }
});

test('the three verdict sentences keep their opening words in English', () => {
  const i18n = require(path.join(__dirname, '..', 'public', 'js', 'i18n.js'));
  assert.equal(i18n.STRINGS['dd.sl_blocked'].en, 'Blocked by your rule: {gates}');
  assert.equal(i18n.STRINGS['dd.sl_allowed'].en, 'Allowed: within your limits');
  assert.equal(i18n.STRINGS['dd.sl_needs_ok'].en, 'Needs your OK: {gates}');
});

test('the dashboard loads the module before the script that draws with it', () => {
  const html = fs.readFileSync(path.join(__dirname, '..', 'public', 'dashboard.html'), 'utf8');
  const mod = html.indexOf('<script src="/js/scan-levels-view.js?v=');
  const dash = html.indexOf('<script src="/js/dashboard.js?v=');
  assert.ok(mod > 0, 'dashboard.html does not load scan-levels-view.js');
  assert.ok(dash > 0, 'dashboard.html does not load dashboard.js');
  assert.ok(mod < dash, 'the module must be defined before dashboard.js runs');
});

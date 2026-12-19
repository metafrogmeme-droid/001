/**
 * SCAN LEVELS — what a setup card and a deep-scan hit say about their levels
 * and about the paper gate.
 *
 * The scan sends three things this page had no words for:
 *
 *   - how a card's levels were placed: the entry is a limit a stated number
 *     of ATRs back from the scan price, and the stop is either the last
 *     swing or one of two caps (`entry_offset_atr`, `sl_basis`, `sl_pct`);
 *   - what the paper gate would say of the card as it stands: six badges,
 *     each `{ gate, state, note }` (bot/risk/scan_gate_scope.py);
 *   - a deep-scan hit's reading: the side its patterns agree on, how far
 *     they agree, the timeframe(s) that read it, and levels from the same
 *     helper that prices a card.
 *
 * THE VERDICT IS ONE OF THREE SENTENCES. "Blocked by your rule: …" when a
 * gate failed, "Needs your OK: …" when one is soft or was not read,
 * "Allowed: within your limits" when every gate that was asked passed. A
 * card with no badges gets no sentence: an older bot sent none, and silence
 * about the gate is the only true thing to say of it.
 *
 * UNREAD IS NOT A PASS. The scan takes no order-book reading, so LIQUIDITY
 * and BID_DOMINANCE are normally `unread` on a card and are read when the
 * card is tapped. A green badge, or "Allowed", over a gate nobody asked
 * would be the gate's answer made up. Only a measured state has a colour.
 *
 * OPEN TRADE FILLS THE TICKET AND PLACES NOTHING. The button carries the
 * hit's levels to the trade ticket this page already has (`data-ptrade`);
 * the ticket's own review and confirm decide what happens next. It is drawn
 * only for a whole set of levels on the right sides of the entry, and not on
 * a visitor's sample, who has no ticket.
 *
 * THE PAGE MAY HAND IN ITS OWN DOOR. `deepScanReadHtml` takes `opts.door`, a
 * function of the ticket and the hit that answers the button's markup. The
 * dashboard passes the "Open paper trade" door (js/paper-ticket-model.js), so
 * a member's button carries the same levels to a ticket that can only fill
 * their paper book, and there is one button on the card, not two. A door that
 * answers nothing draws no button and no sentence about one. With no door
 * handed in, the `data-ptrade` button is drawn as before.
 *
 * A pure module: it reads a row and returns words or markup, and reaches for
 * no document, clock or network, so every sentence here can be driven.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.RCScanLevels = api;
}(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  /** The six gates a card is badged for, in the card's order. */
  const GATES = ['LIQUIDITY', 'MTF_ALIGNMENT', 'TAKER_3BAR', 'BID_DOMINANCE',
    'CONFIDENCE', 'RISK_REWARD'];

  /** What a gate said. */
  const STATES = ['pass', 'soft', 'fail', 'unread', 'off'];

  const W = {
    // — how a card's levels were placed —
    entryLimit:  { key: 'dd.sl_entry_limit',  en: 'Limit, {n}×ATR back' },
    stopSwing:   { key: 'dd.sl_stop_swing',   en: 'Swing stop, {pct}% away' },
    stopCapAtr:  { key: 'dd.sl_stop_cap_atr', en: 'ATR-capped stop, {pct}% away' },
    stopCapPct:  { key: 'dd.sl_stop_cap_pct', en: 'Percent-capped stop, {pct}% away' },
    stopPlain:   { key: 'dd.sl_stop_plain',   en: 'Stop {pct}% away' },
    restsUntil:  { key: 'dd.sl_rests_until',  en: 'A paper limit rests until {at}' },
    // — the paper gate —
    gateHead:    { key: 'dd.sl_gate_head',    en: 'Paper gate' },
    blocked:     { key: 'dd.sl_blocked',      en: 'Blocked by your rule: {gates}' },
    allowed:     { key: 'dd.sl_allowed',      en: 'Allowed: within your limits' },
    needsOk:     { key: 'dd.sl_needs_ok',     en: 'Needs your OK: {gates}' },
    stPass:      { key: 'dd.sl_st_pass',      en: 'pass' },
    stSoft:      { key: 'dd.sl_st_soft',      en: 'soft' },
    stFail:      { key: 'dd.sl_st_fail',      en: 'fail' },
    stUnread:    { key: 'dd.sl_st_unread',    en: 'not read yet' },
    stOff:       { key: 'dd.sl_st_off',       en: 'off' },
    // — a deep-scan hit —
    consensus:   { key: 'dd.sl_consensus',    en: 'Consensus {n}' },
    mixed:       { key: 'dd.sl_mixed',        en: 'Mixed, no side' },
    tfConflict:  { key: 'dd.sl_tf_conflict',  en: '90m and 4h disagree. The 4h read is shown.' },
    nlMixed:     { key: 'dd.sl_nl_mixed',     en: 'No levels: the patterns do not agree on a side.' },
    nlRsi:       { key: 'dd.sl_nl_rsi',       en: 'No levels: RSI is past the limit for this side.' },
    nlVolume:    { key: 'dd.sl_nl_volume',    en: 'No levels: volume is below the filter.' },
    nlAtr:       { key: 'dd.sl_nl_atr',       en: 'No levels: volatility could not be read.' },
    nlUnread:    { key: 'dd.sl_nl_unread',    en: 'No levels: the reading was incomplete.' },
    lEntry:      { key: 'dd.sl_l_entry',      en: 'Entry' },
    lStop:       { key: 'dd.sl_l_stop',       en: 'Stop' },
    lTarget:     { key: 'dd.sl_l_target',     en: 'Target' },
    openTrade:   { key: 'dd.sl_open_trade',   en: 'Open Trade' },
    openNote:    { key: 'dd.sl_open_note',    en: 'Opens the trade ticket with these levels. Nothing is placed until you review and confirm there.' },
  };

  const KEYS = Object.keys(W).map(function (k) { return W[k].key; });

  const STATE_WORD = { pass: W.stPass, soft: W.stSoft, fail: W.stFail,
    unread: W.stUnread, off: W.stOff };

  // Only a measured state has a colour. Unread and off are muted.
  const STATE_CLASS = { pass: 'chip chip--up', soft: 'chip chip--warn',
    fail: 'chip chip--down', unread: 'chip muted', off: 'chip muted' };

  const STOP_WORD = { swing: W.stopSwing, cap_atr: W.stopCapAtr, cap_pct: W.stopCapPct };

  const NO_LEVELS_WORD = { mixed: W.nlMixed, rsi: W.nlRsi, volume: W.nlVolume, atr: W.nlAtr };

  const VERDICT_CLASS = { blocked: 'neg', needs_ok: 'warn', allowed: 'pos' };

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function isRow(v) {
    return Boolean(v) && typeof v === 'object' && !Array.isArray(v);
  }

  /** A finite number, or null. A numeric STRING is not a reading here. */
  function num(v) {
    return (typeof v === 'number' && isFinite(v)) ? v : null;
  }

  /** A price as the bot writes it (a number, or a number in a string):
   *  positive and finite, or null. Zero is "no level on record". */
  function price(v) {
    if (typeof v === 'string' && v.trim() !== '') v = Number(v);
    return (typeof v === 'number' && isFinite(v) && v > 0) ? v : null;
  }

  function word(T, w) {
    return typeof T === 'function' ? String(T(w.key, w.en)) : w.en;
  }

  /** One sentence: the word, with its slots filled. `gates` is a list of
   *  `{ gate, state }`; a failing gate is its name, any other its name and
   *  its state in words. */
  function say(T, w, params) {
    if (!w) return '';
    let s = word(T, w);
    const p = params || {};
    for (const k of Object.keys(p)) {
      let v = p[k];
      if (k === 'gates' && Array.isArray(v)) {
        v = v.map(function (g) {
          return g.state === 'fail' ? g.gate : g.gate + ' (' + word(T, STATE_WORD[g.state]) + ')';
        }).join(', ');
      }
      s = s.split('{' + k + '}').join(String(v));
    }
    return s;
  }

  /** A card's badges: known gates in known states, in the card's order. */
  function gates(card) {
    const list = isRow(card) && Array.isArray(card.gates) ? card.gates : [];
    return list.filter(function (b) {
      return isRow(b) && GATES.indexOf(b.gate) >= 0 && STATES.indexOf(b.state) >= 0;
    }).map(function (b) {
      return { gate: b.gate, state: b.state, note: typeof b.note === 'string' ? b.note : '' };
    });
  }

  /**
   * What the badges add up to: `{ kind, w, params }`, or null when nothing
   * was judged (no badges, or every gate off).
   */
  function verdict(card) {
    const list = gates(card);
    const of = function (state) { return list.filter(function (b) { return b.state === state; }); };
    const failed = of('fail');
    if (failed.length) return { kind: 'blocked', w: W.blocked, params: { gates: failed } };
    const open = list.filter(function (b) { return b.state === 'soft' || b.state === 'unread'; });
    if (open.length) return { kind: 'needs_ok', w: W.needsOk, params: { gates: open } };
    if (of('pass').length) return { kind: 'allowed', w: W.allowed, params: {} };
    return null;
  }

  /** The badge row and its verdict line, or '' for a card with no badges. */
  function gateRowHtml(card, T) {
    const list = gates(card);
    if (!list.length) return '';
    const chips = list.map(function (b) {
      return '<span class="' + STATE_CLASS[b.state] + '"'
        + (b.note ? ' title="' + esc(b.note) + '"' : '') + '>'
        + esc(b.gate) + ' <span class="small">' + esc(word(T, STATE_WORD[b.state])) + '</span></span>';
    }).join(' ');
    const v = verdict(card);
    return '<div class="ec-gates" style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">'
      + '<b class="muted small">' + esc(word(T, W.gateHead)) + '</b> ' + chips + '</div>'
      + (v ? '<div class="small mt-1 ' + VERDICT_CLASS[v.kind] + '">' + esc(say(T, v.w, v.params)) + '</div>' : '');
  }

  /** "Limit, 0.15×ATR back", or '' when the card carries no offset. */
  function entryNote(row, T) {
    const n = isRow(row) ? num(row.entry_offset_atr) : null;
    if (n === null || n < 0) return '';
    return say(T, W.entryLimit, { n: n });
  }

  /** What the stop came from and how far it is, or '' with no distance. */
  function stopNote(row, T) {
    const pct = isRow(row) ? num(row.sl_pct) : null;
    if (pct === null || pct < 0) return '';
    return say(T, STOP_WORD[row.sl_basis] || W.stopPlain, { pct: pct.toFixed(2) });
  }

  function clock(iso) {
    return new Date(iso).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  }

  /** When a paper limit placed now stops resting, for a bar-tied card. */
  function restsNote(row, T, fmtAt) {
    if (!isRow(row) || row.expiry_basis !== 'bar_tied') return '';
    const iso = row.limit_rests_until;
    if (typeof iso !== 'string' || !isFinite(Date.parse(iso))) return '';
    return say(T, W.restsUntil, { at: (fmtAt || clock)(iso) });
  }

  /** The lines under a card's levels, as one muted line of markup. */
  function cardNotesHtml(row, T, fmtAt) {
    const notes = [entryNote(row, T), stopNote(row, T), restsNote(row, T, fmtAt)].filter(Boolean);
    return notes.length ? '<div class="muted small">' + esc(notes.join(' · ')) + '</div>' : '';
  }

  /** A hit's levels as numbers, or null unless all three are on record. */
  function levels(hit) {
    if (!isRow(hit) || hit.no_levels) return null;
    const e = price(hit.entry), sl = price(hit.stop_loss), tp = price(hit.tp1);
    if (e === null || sl === null || tp === null) return null;
    return { e: e, sl: sl, tp: tp, rr: price(hit.rr) };
  }

  /**
   * What Open Trade hands the ticket: `{ d, sy, e, sl, tp, ot }`, or null.
   * Offered only for a known side with the stop and the target on the right
   * sides of the entry; a plan with its stop on the wrong side is not one.
   */
  function ticket(hit, base) {
    const lv = levels(hit);
    if (!lv) return null;
    const d = hit.direction;
    if (d !== 'LONG' && d !== 'SHORT') return null;
    const ok = d === 'LONG' ? (lv.sl < lv.e && lv.e < lv.tp) : (lv.tp < lv.e && lv.e < lv.sl);
    if (!ok) return null;
    const sy = String(typeof base === 'function' ? base(hit.symbol) : (hit.symbol || ''));
    if (!sy) return null;
    return { d: d, sy: sy, e: lv.e, sl: lv.sl, tp: lv.tp, ot: 'limit' };
  }

  /** Was this hit ranked by the sweep? An older bot, and the live lookup,
   *  send no `direction` key at all; a ranked hit with no side sends null. */
  function ranked(hit) {
    return isRow(hit) && Object.prototype.hasOwnProperty.call(hit, 'direction');
  }

  /** The ticket a card may OFFER: `ticket`, and never on a visitor's sample. */
  function offer(hit, base) {
    return isRow(hit) && hit.teaser !== true ? ticket(hit, base) : null;
  }

  function signed(n) {
    return (n > 0 ? '+' : '') + n.toFixed(2);
  }

  /**
   * A ranked hit's reading, as markup for its card: side, consensus,
   * timeframe, then the levels and the ticket button, or why there are none.
   * '' for a hit nobody ranked (an older bot, or the live lookup).
   */
  function deepScanReadHtml(hit, opts) {
    if (!ranked(hit)) return '';
    const o = opts || {};
    const T = o.T;
    const fmt = typeof o.fmtPrice === 'function' ? o.fmtPrice : String;
    const d = hit.direction;
    const side = d === 'LONG' ? '<span class="chip chip--up">LONG</span>'
      : d === 'SHORT' ? '<span class="chip chip--down">SHORT</span>'
        : '<span class="chip muted">' + esc(word(T, W.mixed)) + '</span>';
    const tf = hit.tf ? ' <span class="chip">' + esc(hit.tf) + '</span>' : '';
    const c = num(hit.consensus);
    const cons = c === null ? ''
      : ' <span class="num muted small">' + esc(say(T, W.consensus, { n: signed(c) })) + '</span>';
    let html = '<div class="ds-read mt-2" style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">'
      + side + tf + cons + '</div>';
    if (hit.tf_conflict === true) {
      html += '<p class="warn small mt-1">' + esc(word(T, W.tfConflict)) + '</p>';
    }
    const lv = levels(hit);
    if (!lv) {
      const why = NO_LEVELS_WORD[hit.no_levels] || W.nlUnread;
      return html + '<p class="muted small mt-1">' + esc(word(T, why)) + '</p>';
    }
    const cell = function (label, value) {
      return '<span><span class="muted">' + esc(label) + '</span> <b class="num">' + esc(value) + '</b></span>';
    };
    html += '<div class="ds-levels small mt-2" style="display:flex;gap:12px;flex-wrap:wrap">'
      + cell(word(T, W.lEntry), fmt(lv.e)) + cell(word(T, W.lStop), fmt(lv.sl))
      + cell(word(T, W.lTarget), fmt(lv.tp))
      + (lv.rr === null ? '' : cell('R:R', lv.rr.toFixed(2))) + '</div>';
    const notes = [entryNote(hit, T), stopNote(hit, T)].filter(Boolean);
    if (notes.length) html += '<div class="muted small">' + esc(notes.join(' · ')) + '</div>';
    const pt = offer(hit, o.base);
    if (pt) {
      // The page's own door when it handed one in (markup it built and
      // escaped itself), else the ticket button this module always drew.
      const button = typeof o.door === 'function' ? String(o.door(pt, hit) || '')
        : '<button class="btn btn--sm btn--primary" type="button" data-ptrade=\'' + esc(JSON.stringify(pt)) + '\'>'
          + esc(word(T, W.openTrade)) + '</button>';
      if (button) {
        html += '<div class="mt-2" style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">'
          + button + '<span class="muted small">' + esc(word(T, W.openNote)) + '</span></div>';
      }
    }
    return html;
  }

  return {
    W: W, KEYS: KEYS, GATES: GATES, STATES: STATES,
    say: say, gates: gates, verdict: verdict, gateRowHtml: gateRowHtml,
    entryNote: entryNote, stopNote: stopNote, restsNote: restsNote,
    cardNotesHtml: cardNotesHtml, levels: levels, ticket: ticket,
    ranked: ranked, offer: offer,
    deepScanReadHtml: deepScanReadHtml,
  };
}));

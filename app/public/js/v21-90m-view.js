/**
 * The v2.1 90m view on the website: the board, one pair's card, the shadow
 * record and the recipe, drawn from the /api/v21-90m doors.
 *
 * READ ONLY. The view has no order, confirm, open, trade, copy or follow
 * control. Its only buttons show a pair's card; its only link is the sign-in
 * a visitor is offered. These are the strategy's signals, not an account's
 * trades, and the panel says so under every board and every card.
 *
 * THE WORDS ARE THE BOT'S. Every string a card shows is the one the bot's
 * card shows for the same reading (bot/core/v21_90m/cards.py and
 * bot/formatters/v21_strategy_card.py). tests/fixtures/v21_90m/web_words.json
 * holds the bot's words and app/test/v21_90m_view.test.js holds this model to
 * them.
 *
 * WHAT IS NEVER DRAWN.
 *   - A side for a pair that was not read. The row says why.
 *   - An entry, a level line or a zone for a flip that is not fresh, or for a
 *     fresh flip on a reading that is no longer current.
 *   - A record figure for a record that is pending, unreadable or stale, or
 *     one window of a record without the other it is shown beside.
 *   - A price. The chart is in R around the latest 15m close.
 *   - An empty board for an answer that could not be read: `boardHtml`
 *     throws, and the dashboard paints its error state.
 *
 * OFF. While V21_90M_VIEW_ENABLED is off the doors answer 404 with
 * `v21_90m_off`, `isOff` says so, and the dashboard leaves the panel hidden.
 *
 * Dual export: browser (self.V2190mView) + Node (require).
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.V2190mView = api;
}(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  // The bot's own strings (tests/test_v21_90m_web_words.py checks each one).
  const SHADOW_FOOTER = 'Shadow paper results · not financial advice';
  const NOT_A_TRADE = 'This is the strategy\'s signal, not an account\'s trade.';
  const BADGE = 'STRATEGY SIGNAL — not a trade call';
  const SIGNAL_NAME = 'UT BOT • 90M FLIP';
  const SUB_LINE = 'V2.1 STRATEGY VIEW';
  const KICKER = 'ACTIVE SIGNAL';
  const NO_CHART = 'Chart not handed in with this reading';

  const OFF_CODE = 'v21_90m_off';
  const ABSENT_TEXT = 'No 90m reading yet. One lands after the next 15m close.';
  const UNREADABLE_RECORD = 'The shadow record could not be read right now.';
  const SIGNAL_STATES = ['fresh', 'stale', 'held_by_chop_gate', 'waits_next_bar'];
  const SIDE_WORD = { long: 'LONG', short: 'SHORT' };
  const TREND_WORD = { long: 'up', short: 'down' };
  const UNREAD_WORDS = {
    stale_data: 'the newest closed 15m candle is missing',
    not_read: 'not read on this close',
    read_failed: 'the candles could not be fetched',
  };
  const BASIS_WORDS = { mark_to_market: 'mark-to-market', realized: 'realized' };
  const ENTRY_NONE = {
    stale: 'none · close-only',
    held_by_chop_gate: 'none · gate holds',
    waits_next_bar: 'none · next bar',
  };
  const STATE_TONE = { fresh: 'cyan', stale: 'muted', held_by_chop_gate: 'amber', waits_next_bar: 'amber' };
  const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const OWL = '/mascot/runeclaw_owl_round.webp';

  function esc(t) {
    return String(t).replace(/[&<>"']/g, (c) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', '\'': '&#39;',
    }[c]));
  }
  function isObject(v) { return v !== null && typeof v === 'object' && !Array.isArray(v); }
  function isTime(v) { return typeof v === 'number' && Number.isInteger(v); }
  function two(n) { return String(n).padStart(2, '0'); }

  // ── time, as the bot writes it ──
  function clockText(ms) {
    const d = new Date(ms);
    return `${two(d.getUTCHours())}:${two(d.getUTCMinutes())} UTC`;
  }
  function dayText(ms) {
    const d = new Date(ms);
    return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]} ${d.getUTCFullYear()}`;
  }
  function dayClockText(ms) {
    const d = new Date(ms);
    return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]} ${clockText(ms)}`;
  }
  function spanText(fromMs, toMs) {
    const a = new Date(fromMs);
    const b = new Date(toMs);
    let head = `${a.getUTCDate()} ${MONTHS[a.getUTCMonth()]}`;
    if (a.getUTCFullYear() !== b.getUTCFullYear()) head += ` ${a.getUTCFullYear()}`;
    return `${head} – ${b.getUTCDate()} ${MONTHS[b.getUTCMonth()]} ${b.getUTCFullYear()}`;
  }

  // ── one row ──
  function pairText(row) {
    const base = String(row.base);
    return `${base}/${String(row.symbol).slice(base.length)}`;
  }
  function unreadReason(row) {
    let words = UNREAD_WORDS[row && row.reason] || 'not read';
    if (row && typeof row.detail === 'string' && row.detail) words += ` (${row.detail})`;
    return words;
  }
  /** The row's state for this reading: a fresh flip on a reading that is not current is stale. */
  function stateOf(row, boardState) {
    if (!isObject(row) || row.state !== 'read') return null;
    const s = row.state_now;
    if (!SIGNAL_STATES.includes(s)) return null;
    if (s === 'fresh' && boardState !== 'read') return 'stale';
    return s;
  }
  function stateChip(row, state, labels) {
    if (state === 'fresh') return `FRESH until ${clockText(row.fresh_until_ms)}`;
    if (state === 'stale') return 'STALE · close-only';
    if (state === 'held_by_chop_gate') return 'HELD · chop gate';
    if (state === 'waits_next_bar') return `WAITS · next ${labels.bar} bar`;
    return 'NOT READ';
  }
  function entryValue(state) {
    if (state === 'fresh') return 'E · 15m close';
    return ENTRY_NONE[state] || 'none';
  }
  function stopValue(labels) { return `${labels.stop_r} · ${labels.stop_atr} ATR`; }
  function tpValue(labels) { return `${labels.tp1_r} · ${labels.tp_percent}%`; }
  function trendText(row) { return `4h trend ${TREND_WORD[row.trend] || 'not read'}`; }
  function multiplierText(row) {
    const v = row.trend_multiplier;
    return typeof v === 'string' && v ? `x${v}` : '—';
  }
  /** The chop gate in words, and whether it passed: true, false (it holds) or null (not read). */
  function gateLine(row, labels) {
    if (typeof row.slope !== 'string') return { text: 'Chop gate not read: too few closed 90m bars', pass: null };
    if (row.gate_holds === true) return { text: `Chop gate holds · slope ${row.slope} < ${labels.gate}`, pass: false };
    return { text: `Chop gate passed · slope ${row.slope} ≥ ${labels.gate}`, pass: true };
  }
  function gateTone(pass) {
    if (pass === true) return 'teal';
    return pass === false ? 'amber' : 'muted';
  }
  function levelChips(state, labels) {
    return state === 'fresh' ? ['E', labels.stop_r, labels.tp1_r] : [];
  }
  function footerLeft(labels, asOfMs) {
    return `RUNECLAW · V2.1 ${String(labels.bar).toUpperCase()} · 15M CLOSE ${clockText(asOfMs)}`;
  }

  /** Every string one pair's card shows, from a /symbol answer. */
  function cardWords(answer) {
    const row = answer.row;
    if (!isObject(row) || row.state !== 'read' || !(row.side in SIDE_WORD)) {
      return { symbol: answer.symbol, pair: isObject(row) ? pairText(row) : answer.symbol,
        read: false, unread: unreadReason(row) };
    }
    const labels = answer.recipe.labels;
    const state = stateOf(row, answer.state);
    const gate = gateLine(row, labels);
    return {
      symbol: row.symbol,
      pair: pairText(row),
      read: true,
      side_word: SIDE_WORD[row.side],
      state,
      state_chip: stateChip(row, state, labels),
      state_tone: STATE_TONE[state] || 'muted',
      entry: entryValue(state),
      stop: stopValue(labels),
      tp: tpValue(labels),
      size: multiplierText(row),
      trend: trendText(row),
      gate: gate.text,
      gate_tone: gateTone(gate.pass),
      levels: levelChips(state, labels),
      footer_left: footerLeft(labels, answer.as_of_ms),
    };
  }

  // ── the shadow record, as the bot words it ──
  function windowFigures(w) {
    let ret = String(w.net_return_pct);
    if (!ret.startsWith('-')) ret = '+' + ret;
    const parts = [`PF ${w.profit_factor}`, `${ret}%`];
    if (w.max_drawdown_pct !== null && w.max_drawdown_pct !== undefined) parts.push(`max DD ${w.max_drawdown_pct}%`);
    return parts.join(' · ');
  }
  function windowFacts(w) {
    const parts = [`n ${w.closed_trades}`, spanText(w.from_ms, w.to_ms), BASIS_WORDS[w.basis] || String(w.basis)];
    if (w.verdict !== null && w.verdict !== undefined) parts.push(`gate ${w.verdict}`);
    return parts.join(' · ');
  }
  function blankView(status, heading, note) {
    return { status, heading, sleeve: null, shown: [], others: 0, differences: [], note };
  }
  /** The record as a surface draws it: figures only when read, and then two windows. */
  function recordView(record) {
    let status = isObject(record) ? record.status : null;
    if (status === 'read') {
      const windows = Array.isArray(record.windows) ? record.windows : [];
      const shownIds = Array.isArray(record.shown) ? record.shown : [];
      const byId = new Map(windows.map((w) => [w.id, w]));
      const shown = shownIds.filter((id) => byId.has(id)).map((id) => byId.get(id));
      if (shown.length === shownIds.length && shown.length >= 2) {
        return {
          status: 'read',
          heading: `Shadow record · as of ${dayText(record.as_of_ms)}`,
          sleeve: record.sleeve === undefined ? null : record.sleeve,
          shown: shown.map((w) => ({ label: w.label, figures: windowFigures(w), facts: windowFacts(w), source: w.source })),
          others: byId.size - shown.length,
          differences: Array.isArray(record.differences) ? record.differences.slice() : [],
          note: null,
        };
      }
      status = 'unreadable';
    }
    if (status === 'stale') {
      const when = isTime(record.as_of_ms) ? `It was made on ${dayText(record.as_of_ms)}` : 'It';
      return blankView('stale', 'Shadow record: stale',
        `${when} and is older than seven days, so no figure is shown.`);
    }
    if (status === 'unreadable') {
      return blankView('unreadable', 'Shadow record: pending', 'The record file could not be read, so no figure is shown.');
    }
    return blankView('pending', 'Shadow record: pending', 'No record has been delivered yet, so no figure is shown.');
  }
  /** The /stats answer's record, or null when that answer could not be read. */
  function recordFromAnswer(r) {
    if (!isObject(r) || r.ok !== true || r.unreadable === true || !isObject(r.data)) return null;
    return r.data.state === 'absent' ? { status: 'pending' } : r.data.record;
  }

  /** Whether a door answered that the view is off for this viewer. */
  function isOff(r) {
    return isObject(r) && r.status === 404 && isObject(r.data) && r.data.code === OFF_CODE;
  }

  // ── HTML ──
  function bannerHtml(answer) {
    return answer && answer.admin_preview === true && typeof answer.banner === 'string'
      ? `<p class="rc90-banner">${esc(answer.banner)}</p>` : '';
  }
  function footHtml() {
    return `<p class="rc90-note">${esc(NOT_A_TRADE)}</p><p class="rc90-note rc90-foot-note">${esc(SHADOW_FOOTER)}</p>`;
  }
  function recordHtml(record, { compact = false } = {}) {
    if (record === null) {
      return `<div class="rc90-record"><div class="rc90-k">SHADOW PAPER RECORD</div><p class="rc90-muted">${esc(UNREADABLE_RECORD)}</p></div>`;
    }
    const view = recordView(record);
    if (!view.shown.length) {
      return `<div class="rc90-record"><div class="rc90-k">SHADOW PAPER RECORD</div>`
        + `<div class="rc90-rhead">${esc(view.heading)}</div><p class="rc90-muted">${esc(view.note)}</p></div>`;
    }
    const cols = view.shown.map((w) => `<div class="rc90-win"><div class="rc90-wl">${esc(w.label)}</div>`
      + `<div class="rc90-wf">${esc(w.figures)}</div><div class="rc90-wx">${esc(w.facts)}</div>`
      + (compact ? '' : `<div class="rc90-ws">source: ${esc(w.source)}</div>`) + '</div>').join('');
    let extra = '';
    if (!compact) {
      if (view.sleeve) extra += `<p class="rc90-muted">Sleeve: ${esc(view.sleeve)}</p>`;
      if (view.others) extra += `<p class="rc90-muted">${view.others} more window(s) on record.</p>`;
      if (view.differences.length) {
        extra += '<p class="rc90-muted">How the shadow sleeve differs from live:</p><ul class="rc90-diff">'
          + view.differences.map((d) => `<li>${esc(d)}</li>`).join('') + '</ul>';
      }
    }
    return `<div class="rc90-record"><div class="rc90-k">SHADOW PAPER RECORD <span class="rc90-asof">${esc(view.heading)}</span></div>`
      + `<div class="rc90-wins">${cols}</div>${extra}</div>`;
  }

  /**
   * The page's own paper-trade door for a row, when the page gave one
   * (`opts.paperButton`, a function of `{ symbol, side }` answering markup).
   * Only beside a side that was read on a board that is current: this view
   * is read-only and places nothing, and a side on a stale reading is not a
   * claim about now.
   */
  function paperDoor(row, boardState, paperButton) {
    if (typeof paperButton !== 'function' || boardState !== 'read') return '';
    const drawn = paperButton({ symbol: row.symbol, side: row.side });
    return typeof drawn === 'string' ? drawn : '';
  }

  function boardRowHtml(row, boardState, labels, cards, paperButton) {
    if (!isObject(row)) return '';
    const name = esc(typeof row.base === 'string' ? row.base : row.symbol);
    if (row.locked === true) {
      return `<tr class="rc90-locked"><td>${name}</td><td colspan="5" class="rc90-muted">Sign in to see this pair.</td></tr>`;
    }
    if (row.state !== 'read' || !(row.side in SIDE_WORD)) {
      return `<tr class="rc90-unread"><td>${name}</td><td colspan="5" class="rc90-muted">not read: ${esc(unreadReason(row))}</td></tr>`;
    }
    const state = stateOf(row, boardState);
    const gate = gateLine(row, labels);
    return `<tr><td><b>${name}</b></td>`
      + `<td><span class="rc90-side rc90-side-${row.side === 'long' ? 'long' : 'short'}">${SIDE_WORD[row.side]}</span></td>`
      + `<td><span class="rc90-tag rc90-tone-${STATE_TONE[state] || 'muted'}">${esc(stateChip(row, state, labels))}</span></td>`
      + `<td>${esc(trendText(row))} ${esc(multiplierText(row))}</td>`
      + `<td><span class="rc90-tag rc90-tone-${gateTone(gate.pass)}">${esc(gate.text)}</span></td>`
      + (cards ? `<td><button type="button" class="rc90-view" data-rc90-symbol="${esc(row.symbol)}">Card</button>${paperDoor(row, boardState, paperButton)}</td>` : '<td></td>')
      + '</tr>';
  }

  /**
   * The board panel from the /board answer and the /stats fetch result.
   * Throws for a board answer it cannot read, so the panel paints its error.
   */
  function boardHtml(answer, statsResult, opts) {
    if (!isObject(answer)) throw new Error('v2.1 90m board answer unreadable');
    const paperButton = isObject(opts) && typeof opts.paperButton === 'function' ? opts.paperButton : null;
    if (answer.code === OFF_CODE) return `<p class="rc90-muted">${esc(answer.note || '')}</p>`;
    const record = recordFromAnswer(statsResult);
    if (answer.state === 'absent') {
      return bannerHtml(answer) + `<p class="rc90-muted">${esc(ABSENT_TEXT)}</p>` + recordHtml(record) + footHtml();
    }
    const board = answer.v21_90m;
    if (!isObject(board) || !Array.isArray(board.rows) || !isObject(board.recipe) || !isObject(board.recipe.labels)
        || !isTime(board.as_of_ms)) {
      throw new Error('v2.1 90m board unreadable');
    }
    const labels = board.recipe.labels;
    const boardState = board.state;
    let html = bannerHtml(answer);
    html += `<p class="rc90-lede">UT Bot on ${esc(labels.bar)} bars, read on every ${esc(labels.check)} close · `
      + `15m close ${esc(clockText(board.as_of_ms))} · live from ${esc(labels.live_since)}.</p>`;
    if (boardState !== 'read') {
      html += `<p class="rc90-warn">Not current. This is the reading of the 15m close on ${esc(dayClockText(board.as_of_ms))}. `
        + 'The closes after it have not been read.</p>';
    }
    const fresh = board.rows.filter((r) => stateOf(r, boardState) === 'fresh');
    const rest = board.rows.filter((r) => !fresh.includes(r));
    html += '<div class="rc90-scroll"><table class="rc90-board"><thead><tr><th>Pair</th><th>Side</th><th>State</th>'
      + '<th>Trend</th><th>Chop gate</th><th></th></tr></thead><tbody>'
      + fresh.concat(rest).map((r) => boardRowHtml(r, boardState, labels, board.calls_locked !== true, paperButton)).join('')
      + '</tbody></table></div>';
    if (isObject(board.counts)) {
      html += `<p class="rc90-muted">Read ${esc(board.counts.read)} of ${esc(board.counts.symbols)}.</p>`;
    }
    if (board.calls_locked === true && isObject(board.teaser)) {
      html += `<p class="rc90-muted">${esc(board.calls_note || '')} <a href="${esc(board.teaser.join || '/#join')}">Sign in</a></p>`;
    }
    html += recordHtml(record);
    if (Array.isArray(board.recipe.lines)) {
      html += '<details class="rc90-recipe"><summary>The recipe</summary><ul>'
        + board.recipe.lines.map((l) => `<li>${esc(l)}</li>`).join('') + '</ul></details>';
    }
    return html + footHtml();
  }

  // ── the chart, in R ──
  function chartValues(chart) {
    if (!isObject(chart) || !Array.isArray(chart.bars_r) || !Array.isArray(chart.trail_r) || !Array.isArray(chart.closed)) {
      return null;
    }
    const bars = chart.bars_r.map((b) => (Array.isArray(b) ? b.slice(1, 5).map((v) => (typeof v === 'string' ? Number(v) : NaN)) : [NaN]));
    // A trail point the bot could not place (too few bars for the ATR) is null: no line there, never a line at zero.
    const trail = chart.trail_r.map((v) => (typeof v === 'string' ? Number(v) : null));
    if (!bars.length || bars.some((b) => b.length !== 4 || b.some((v) => !Number.isFinite(v)))) return null;
    if (trail.length !== bars.length || trail.some((v) => v !== null && !Number.isFinite(v))) return null;
    if (chart.closed.length !== bars.length) return null;
    return { bars, trail, closed: chart.closed.map((c) => c === true) };
  }
  function chartSvg(answer, words) {
    const W = 480;
    const H = 258;
    const values = chartValues(answer.chart);
    if (!values) return `<div class="rc90-nochart">${esc(NO_CHART)}</div>`;
    const fresh = words.state === 'fresh';
    const labels = answer.recipe.labels;
    const up = answer.row.side === 'long' ? 1 : -1;
    const stop = -up;
    const target = up * Number(answer.recipe.tp_r);
    const span = values.bars.flat().concat(values.trail.filter((v) => v !== null), fresh ? [stop, target, 0] : []);
    const lo = Math.min(...span);
    const hi = Math.max(...span);
    const pad = (hi - lo) * 0.08 || 0.1;
    const count = values.bars.length + (fresh ? 6 : 0);
    const left = 12;
    const right = W - (fresh ? 62 : 14);
    const top = 30;
    const bottom = H - 14;
    const y = (v) => bottom - (v - (lo - pad)) / ((hi + pad) - (lo - pad)) * (bottom - top);
    const step = (right - left) / count;
    const x = (i) => left + (i + 0.5) * step;
    const body = Math.max(1.5, step * 0.62);
    const n = (v) => v.toFixed(2);
    const out = [`<svg class="rc90-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(answer.row.base)} on 90m bars, in R">`];
    const last = x(values.bars.length - 1);
    if (fresh) {
      out.push(`<rect x="${n(last)}" y="${n(Math.min(y(0), y(target)))}" width="${n(right - last)}" height="${n(Math.abs(y(target) - y(0)))}" class="rc90-zone-tp"/>`);
      out.push(`<rect x="${n(last)}" y="${n(Math.min(y(0), y(stop)))}" width="${n(right - last)}" height="${n(Math.abs(y(stop) - y(0)))}" class="rc90-zone-stop"/>`);
      out.push(`<line x1="${n(last - 7)}" x2="${n(right)}" y1="${n(y(target))}" y2="${n(y(target))}" class="rc90-lv-tp"/>`);
      out.push(`<line x1="${n(last - 7)}" x2="${n(right)}" y1="${n(y(stop))}" y2="${n(y(stop))}" class="rc90-lv-stop"/>`);
    }
    let trail = '';
    values.trail.forEach((v, i) => {
      if (v === null) return;
      const joined = i > 0 && values.trail[i - 1] !== null;
      trail += `${joined ? 'L' : 'M'}${n(x(i) - step / 2)},${n(y(v))}L${n(x(i) + step / 2)},${n(y(v))}`;
    });
    if (trail) out.push(`<path d="${trail}" class="rc90-trail"/>`);
    values.bars.forEach(([o, h, l, c], i) => {
      const cls = `${c >= o ? 'rc90-up' : 'rc90-down'}${values.closed[i] ? '' : ' rc90-forming'}`;
      const t = y(Math.max(o, c));
      const b = Math.max(y(Math.min(o, c)), t + 1);
      out.push(`<g class="${cls}"><line x1="${n(x(i))}" x2="${n(x(i))}" y1="${n(y(h))}" y2="${n(y(l))}"/>`
        + `<rect x="${n(x(i) - body / 2)}" y="${n(t)}" width="${n(body)}" height="${n(b - t)}"/></g>`);
    });
    if (fresh) {
      out.push(`<line x1="${left}" x2="${n(right)}" y1="${n(y(0))}" y2="${n(y(0))}" class="rc90-eline"/>`);
      out.push(`<circle cx="${n(last)}" cy="${n(y(0))}" r="6.5" class="rc90-e-ring"/><circle cx="${n(last)}" cy="${n(y(0))}" r="2.5" class="rc90-e-dot"/>`);
      const chips = [[0, 'E', 'e'], [stop, labels.stop_r, 'stop'], [target, labels.tp1_r, 'tp']]
        .map(([v, t, k]) => ({ y: y(v), t, k })).sort((a, b) => a.y - b.y);
      let prev = -Infinity;
      chips.forEach((c) => {
        const cy = Math.max(c.y, prev + 18, top + 8);
        prev = cy;
        out.push(`<g class="rc90-chip rc90-chip-${c.k}"><rect x="${n(right + 6)}" y="${n(cy - 8)}" width="48" height="16" rx="4"/>`
          + `<text x="${n(right + 30)}" y="${n(cy + 4)}" text-anchor="middle">${esc(c.t)}</text></g>`);
      });
    }
    out.push('</svg>');
    return out.join('');
  }

  /** One pair's card from a /symbol answer. Throws for an answer it cannot read. */
  function cardHtml(answer) {
    if (!isObject(answer)) throw new Error('v2.1 90m card answer unreadable');
    if (answer.error === 'v21_90m_symbol_unknown') {
      const reads = Array.isArray(answer.reads) ? answer.reads.join(', ') : '';
      return `<p class="rc90-muted">The 90m view does not read that pair. It reads: ${esc(reads)}.</p>`;
    }
    if (answer.locked === true) {
      return `<p class="rc90-muted">${esc(answer.note || '')} <a href="${esc(answer.join || '/#join')}">Sign in</a></p>`;
    }
    if (answer.state === 'absent') return `<p class="rc90-muted">${esc(ABSENT_TEXT)}</p>`;
    if (!isObject(answer.recipe) || !isObject(answer.recipe.labels) || !isTime(answer.as_of_ms)) {
      throw new Error('v2.1 90m card unreadable');
    }
    const w = cardWords(answer);
    if (!w.read) {
      return bannerHtml(answer) + `<p class="rc90-muted">${esc(w.pair)} not read: ${esc(w.unread)}. No side is shown for a pair that was not read.</p>`;
    }
    const fresh = w.state === 'fresh';
    const side = answer.row.side === 'long' ? 'long' : 'short';
    const tile = (cls, label, value, on) => `<div class="rc90-lv rc90-lv-${cls}${on ? ' rc90-on' : ''}"><span class="rc90-l"><i></i>${label}</span><span class="rc90-v">${esc(value)}</span></div>`;
    return bannerHtml(answer)
      + `<article class="rc90-card rc90-${side}">`
      + '<header class="rc90-hdr"><div class="rc90-brand">'
      + `<img class="rc90-owl" src="${OWL}" alt="RUNECLAW owl" width="52" height="52">`
      + `<div><div class="rc90-bname">RUNECLAW</div><div class="rc90-bsub">${esc(SUB_LINE)}</div></div></div>`
      + `<span class="rc90-badge rc90-paper">${esc(BADGE)}</span></header>`
      + '<div class="rc90-main"><div class="rc90-left">'
      + `<div class="rc90-chart"><div class="rc90-cap"><span>READING · UT BOT ${esc(String(answer.recipe.labels.bar).toUpperCase())} · ${esc(w.pair)}</span>`
      + `<span class="rc90-unit">R UNITS · 1R = ${esc(answer.recipe.labels.stop_atr)} ATR</span></div>${chartSvg(answer, w)}</div>`
      + recordHtml(answer.record, { compact: true })
      + '</div><div class="rc90-panel">'
      + `<div class="rc90-phead"><div class="rc90-kicker">${esc(KICKER)}</div><div class="rc90-pname">${esc(SIGNAL_NAME)}</div>`
      + `<div class="rc90-prow"><span class="rc90-pair">${esc(w.pair)}</span>`
      + `<span class="rc90-dir"><span class="rc90-arrow" aria-hidden="true"></span>${esc(w.side_word)}</span></div></div>`
      + tile('entry', 'ENTRY', w.entry, fresh)
      + tile('stop', 'STOP', w.stop, fresh)
      + '<div class="rc90-sec">EXITS · R MULTIPLE</div>'
      + tile('tp', 'TP', w.tp, fresh)
      + tile('rest', 'REST', 'next flip', fresh)
      + tile('size', 'SIZE', w.size, true)
      + `<div class="rc90-tag rc90-tone-${w.state_tone}">${esc(w.state_chip)}</div>`
      + `<div class="rc90-tag rc90-tone-${w.gate_tone}">${esc(w.gate)}</div>`
      + `<p class="rc90-muted">${esc(w.trend)}</p>`
      + '</div></div>'
      + `<footer class="rc90-foot"><span>${esc(w.footer_left)}</span><span>${esc(SHADOW_FOOTER)}</span></footer>`
      + '</article>'
      + `<p class="rc90-note">${esc(NOT_A_TRADE)}</p>`;
  }

  return {
    SHADOW_FOOTER, NOT_A_TRADE, BADGE, SIGNAL_NAME, SUB_LINE, KICKER, NO_CHART, OFF_CODE, ABSENT_TEXT,
    clockText, dayText, spanText, stateOf, cardWords, recordView, recordFromAnswer, isOff,
    boardHtml, cardHtml, chartSvg,
  };
}));

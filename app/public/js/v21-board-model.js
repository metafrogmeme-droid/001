/**
 * The v2.1 signal board and the one-market card, as markup.
 *
 * The website's doors (routes/signals.js, routes/signal_page.js) answer with
 * the board lib/v21_signals.js made from the reading the bot pushed. This
 * file draws that answer. It asks no clock and judges nothing about the
 * market: whether the reading is current and whether an entry is open are
 * the server's answers, carried on the board (`state`, `entry_state`,
 * `waits_next_bar`).
 *
 * THE WORDS ARE THE TELEGRAM CARD'S. A price, a time, a percent, the reason
 * a market was not read and the entry sentence are printed by
 * bot/core/v21/cards.py too. The functions here print the same text, and a
 * table of what the bot prints (app/test/fixtures/v21_snapshot.json,
 * `judgements.words`) holds them to it, so one row cannot read two ways on
 * two surfaces.
 *
 * WHAT IS NEVER DRAWN.
 *   - A side, a price or a colour for a market that was not read. The row
 *     says why it was not read.
 *   - An entry window, or a coloured side, on a reading that is not current,
 *     or on one this page could not refresh.
 *   - An empty board for an answer that could not be read. `boardHtml`
 *     throws, and the dashboard paints its error state.
 *   - A size, a margin or an order. These are signals.
 *
 * Dual export: browser (window.V21BoardModel) + Node (require).
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.V21BoardModel = api;
}(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  const DASH = '—';

  // The sentences the Telegram cards carry too (bot/core/v21/cards.py), and
  // the label every surface gives the confluence scan
  // (bot/core/signal_sources.py).
  const PLACES_NOTHING = 'Signals only: no order is placed from this.';
  const REFERENCE_LEVELS = "Reference levels from the signal's close. Live prices its stop and "
    + "take-profit from its own fill and rounds them to the venue's tick.";
  const CONFLUENCE_LABEL = 'Deep scan (confluence)';

  // This page's own sentences.
  const ABSENT_TEXT = 'No v2.1 reading has reached the website. The bot sends one after each '
    + '15m close while its signal feed is running.';
  const UNAVAILABLE = 'The v2.1 reading could not be read. Nothing is shown in its place.';
  const NO_SYMBOL = 'This link names no market.';
  const UNKNOWN_MARKET = 'v2.1 does not read that market.';
  const LOCKED_NOTE = 'This signal is shown to signed-in members.';
  const JOIN_HREF = '/#join';
  const JOIN_LABEL = 'Register free to see all';

  const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const SIDE_TEXT = { long: '▲ LONG', short: '▼ SHORT' };
  const TREND_WORD = { long: 'up', short: 'down' };
  const TIER_CRYPTO = 'crypto';

  const isObject = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
  // A time on the wire is a whole number of milliseconds.
  const isTime = (v) => Number.isSafeInteger(v);
  const isText = (v) => typeof v === 'string' && v.trim() !== '';
  const isNames = (v) => Array.isArray(v) && v.length > 0 && v.every(isText);
  const isSide = (v) => v === 'long' || v === 'short';

  function esc(t) {
    return String(t == null ? '' : t).replace(/[&<>"']/g, function (c) {
      return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
    });
  }

  // ── text, as the Telegram cards print it ──────────────────────────────────

  function two(n) { return (n < 10 ? '0' : '') + n; }

  function dateOf(ms) {
    if (!isTime(ms)) return null;
    const at = new Date(ms);
    return Number.isNaN(at.getTime()) ? null : at;
  }

  /** `14:15 UTC`. A dash for what is not a time, never the epoch. */
  function clockText(ms) {
    const at = dateOf(ms);
    return at ? two(at.getUTCHours()) + ':' + two(at.getUTCMinutes()) + ' UTC' : DASH;
  }

  /** `5 Dec 14:15 UTC`. */
  function dayClockText(ms) {
    const at = dateOf(ms);
    return at ? at.getUTCDate() + ' ' + MONTHS[at.getUTCMonth()] + ' ' + clockText(ms) : DASH;
  }

  // The snapshot writes a number as plain decimal text. A number is taken
  // too. Anything else is not a number, and is never read as zero.
  const DECIMAL = /^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$/;

  function numberOf(value) {
    let n = null;
    if (typeof value === 'number') n = value;
    else if (typeof value === 'string' && DECIMAL.test(value.trim())) n = Number(value.trim());
    // Past this size the engine prints an exponent, which is not a price.
    return (n !== null && Number.isFinite(n) && Math.abs(n) < 1e21) ? n : null;
  }

  /**
   * `x` to `places` decimals, the way the bot's formatter prints a float:
   * the stored value rounded to the nearest, and to the even digit when it
   * sits exactly half way between two. `toFixed` agrees everywhere except
   * exactly half way, where it rounds up (100.125 would print 100.13 here
   * and 100.12 in Telegram).
   */
  function fixed(x, places) {
    const negative = x < 0 || Object.is(x, -0);
    const size = Math.abs(x);
    let text = size.toFixed(places);
    let exact = null;
    // A hundred digits is the stored value's whole expansion for anything a
    // price or a percent can be. An engine that refuses the request keeps
    // the plain rounding.
    try { exact = size.toFixed(100); } catch (e) { exact = null; }
    if (exact !== null) {
      const cut = exact.indexOf('.') + 1 + places;
      if (/^50*$/.test(exact.slice(cut))) {
        const kept = exact.slice(0, cut);
        if ((kept.charCodeAt(kept.length - 1) - 48) % 2 === 0) text = kept;
      }
    }
    return (negative ? '-' : '') + text;
  }

  function grouped(text) {
    const m = /^(-?)(\d+)(\.\d+)?$/.exec(text);
    if (!m) return text;
    return m[1] + m[2].replace(/\B(?=(\d{3})+(?!\d))/g, ',') + (m[3] || '');
  }

  /**
   * A price, with fewer decimals the larger it is: the same digits as the
   * bot's `fmt_price`. A dash for a value that is missing or not a number.
   */
  function priceText(value) {
    const p = numberOf(value);
    if (p === null) return DASH;
    let places = 6;
    if (p >= 100) places = 2;
    else if (p >= 1) places = 4;
    else if (p >= 0.01) places = 5;
    else if (p > 0 && p < 0.0001) places = 8;
    return '$' + grouped(fixed(p, places));
  }

  /** `1.79%`. A dash when it is not a number. */
  function percentText(value) {
    const n = numberOf(value);
    return n === null ? DASH : fixed(n, 2) + '%';
  }

  /** `up`, `down`, or `unread` for a trend nobody could read. */
  function trendWord(row) {
    const trend = isObject(row) ? row.trend : null;
    return (typeof trend === 'string' && Object.prototype.hasOwnProperty.call(TREND_WORD, trend))
      ? TREND_WORD[trend] : 'unread';
  }

  /** Why a row was not read, as a sentence fragment. Plain text. */
  function unreadReason(row) {
    const reason = isObject(row) ? row.reason : null;
    if (reason === 'stale_data') return 'its newest closed candle is missing';
    if (reason === 'insufficient_history') return 'not enough history for the signal';
    if (reason === 'no_signal') return 'the UT Bot has no side on these bars';
    if (reason === 'read_failed') {
      return (typeof row.detail === 'string' && row.detail)
        ? 'the candles could not be read (' + row.detail + ')'
        : 'the candles could not be read';
    }
    if (reason === 'not_read') return 'it was not in this reading';
    return 'no reason on record';
  }

  /**
   * One market's entry sentence. `row.entry_state` is the reader's answer
   * (lib/v21_signals.js); `current` is whether the reading is still the
   * current one, and only `true` offers an open window. `minutes` is the
   * recipe's entry window.
   */
  function entryLine(row, current, minutes) {
    const state = isObject(row) ? row.entry_state : null;
    if (state === 'close_only_non_crypto') {
      return 'none. Non-crypto is close-only, so no multiplier, stop or take-profit applies.';
    }
    if (state === 'entry_open_age_unknown') {
      return 'the flip could not be dated. Live does not hold an open back for that.';
    }
    if (state === 'close_only_stale_flip') {
      let seen = '';
      if (isTime(row.flip_first_close_ms)) {
        seen = ' This side has shown since ' + dayClockText(row.flip_first_close_ms)
          + (row.flip_age_floor === true ? ' or earlier.' : '.');
      }
      return 'closed. A flip older than ' + minutes + ' minutes is close-only.' + seen;
    }
    if (state === 'entry_open') {
      if (current !== true) return 'not offered on a reading that is not current.';
      return 'open until ' + clockText(row.entry_open_until_ms) + ' (' + minutes
        + ' minutes from the first 15m close of this side).';
    }
    return 'not on record.';
  }

  /** The banner of a reading that is no longer the current one. */
  function notCurrentText(asOfMs) {
    return 'Not current. This is the reading of the 15m close on ' + dayClockText(asOfMs)
      + '. The closes after it have not been read.';
  }

  // ── the recipe ────────────────────────────────────────────────────────────

  const LABELS = ['crypto_bar', 'non_crypto_bar', 'trend_bar', 'check', 'stop_atr', 'tp_atr',
    'tp_percent'];

  /**
   * What the page prints from the bot's recipe, or `null` when any of it is
   * missing. The numbers of the recipe are the bot's: a page that could not
   * read one does not print the sentence around a blank.
   */
  function factsOf(recipe) {
    if (!isObject(recipe) || !isObject(recipe.labels)) return null;
    for (let i = 0; i < LABELS.length; i += 1) {
      if (!isText(recipe.labels[LABELS[i]])) return null;
    }
    if (!Number.isSafeInteger(recipe.stale_flip_max_age_minutes)) return null;
    if (!isObject(recipe.signal) || !Number.isSafeInteger(recipe.signal.atr_period)) return null;
    if (!isNames(recipe.lines)) return null;
    if (!isObject(recipe.crypto) || !isNames(recipe.crypto.symbols)) return null;
    if (!isObject(recipe.non_crypto) || !isNames(recipe.non_crypto.symbols)) return null;
    return {
      labels: recipe.labels,
      minutes: recipe.stale_flip_max_age_minutes,
      atrPeriod: recipe.signal.atr_period,
      lines: recipe.lines,
      crypto: recipe.crypto.symbols,
      nonCrypto: recipe.non_crypto.symbols,
    };
  }

  /**
   * What the website's own settings say the live execution bot may do
   * differently from this recipe (lib/v21_live_note.js), as one sentence, or
   * `null` when there is nothing to say. The multiple and the check are the
   * recipe's own words, never a copy. A window that is not wider than the
   * recipe's is not called wider, and a value this page cannot read is left
   * out rather than drawn.
   */
  function liveExecutionText(note, facts) {
    if (!isObject(note) || !facts) return null;
    const minutes = note.late_entry_minutes;
    const cap = note.stop_cap_pct;
    const lateText = Number.isSafeInteger(minutes) && minutes > facts.minutes
      ? 'up to ' + minutes + ' minutes from the first ' + facts.labels.check + ' close of the new side'
      : null;
    const stopText = typeof cap === 'number' && Number.isFinite(cap) && cap > 0
      ? 'the nearer of ' + facts.labels.stop_atr + ' ATR and ' + cap + '% from the entry'
      : null;
    if (lateText && stopText) {
      return 'The live execution bot may use a wider late-entry window (' + lateText
        + ') and, on its real-size tier, a capped stop (' + stopText + ').';
    }
    if (lateText) return 'The live execution bot may use a wider late-entry window (' + lateText + ').';
    if (stopText) {
      return 'On its real-size tier, the live execution bot may use a capped stop (' + stopText + ').';
    }
    return null;
  }

  function recipeHtml(facts, live) {
    return '<details class="mt-2"><summary class="muted small">The recipe that runs live</summary>'
      + '<ul class="small">' + facts.lines.map(function (l) { return '<li>' + esc(l) + '</li>'; }).join('')
      + '</ul>'
      + (live ? '<p class="small" data-v21-note="live">' + esc(live) + '</p>' : '')
      + '<p class="muted small">Crypto (' + facts.crypto.length + '): ' + esc(facts.crypto.join(', ')) + '</p>'
      + '<p class="muted small">Non-crypto (' + facts.nonCrypto.length + '): '
      + esc(facts.nonCrypto.join(', ')) + '</p></details>';
  }

  // ── shared pieces ─────────────────────────────────────────────────────────

  /** A row whose side the page may draw: read, and one of the two sides. */
  function isReadRow(row) {
    return row.state === 'read' && isSide(row.side);
  }

  // Colour is a claim. A side is coloured only on a reading that is current.
  function sideChip(side, live) {
    if (!live) return '<span class="chip muted">' + SIDE_TEXT[side] + '</span>';
    return '<span class="chip ' + (side === 'long' ? 'chip--up' : 'chip--down') + '">'
      + SIDE_TEXT[side] + '</span>';
  }

  function multiplierOf(row) {
    const m = row.trend_multiplier;
    if (isText(m)) return m;
    if (typeof m === 'number' && Number.isFinite(m)) return String(m);
    return null;
  }

  // Only a path on this site is used as a link. Anything else falls back.
  function sitePath(value) {
    return (typeof value === 'string' && /^\/(?![/\\])[A-Za-z0-9\-._~/?#=&%]*$/.test(value))
      ? value : JOIN_HREF;
  }

  function absentHtml() {
    return '<p class="muted sig-absent" role="status">' + esc(ABSENT_TEXT) + '</p>';
  }

  function notCurrentHtml(asOfMs) {
    const text = notCurrentText(asOfMs);
    const lead = 'Not current.';
    return '<p class="small mt-2" role="status"><span class="chip chip--warn">' + lead + '</span> '
      + esc(text.slice(lead.length + 1)) + '</p>';
  }

  /**
   * The page URL of one market. A query value, never a path segment:
   * `BTC/USDT` must survive the hop. `null` when there is nothing to name.
   */
  function href(name) {
    return isText(name) ? '/signal?v21=' + encodeURIComponent(name.trim()) : null;
  }

  /** The door that page asks. */
  function apiHref(name) {
    return isText(name) ? '/api/signal/v21?symbol=' + encodeURIComponent(name.trim()) : null;
  }

  /**
   * The market a page address asks for: `{symbol}`, `{missing: true}` when
   * `?v21=` is there and names nothing, `{none: true}` when the address does
   * not ask for a v2.1 market at all.
   */
  function askedFrom(search) {
    let params;
    try {
      params = new URLSearchParams(search == null ? '' : String(search));
    } catch (e) {
      return { unreadable: true };
    }
    if (!params.has('v21')) return { none: true };
    const text = String(params.get('v21') || '').trim();
    return text ? { symbol: text } : { missing: true };
  }

  // ── the board ─────────────────────────────────────────────────────────────

  function unreadable() {
    return new Error('v2.1 board: the answer could not be read');
  }

  /**
   * The answer of the board door, checked: `{state, board, facts}`. Throws
   * for anything that is not one of the door's three answers, so a body this
   * page cannot read is a failed read and never an empty board.
   */
  function readingOf(payload) {
    if (!isObject(payload)) throw unreadable();
    if (payload.state === 'absent') return { state: 'absent', board: null, facts: null };
    if (payload.state !== 'read' && payload.state !== 'stale') throw unreadable();
    const board = payload.v21;
    if (!isObject(board) || !Array.isArray(board.rows) || !isTime(board.as_of_ms)) throw unreadable();
    const facts = factsOf(board.recipe);
    if (!facts) throw unreadable();
    for (let i = 0; i < board.rows.length; i += 1) {
      const row = board.rows[i];
      if (!isObject(row) || !isText(row.symbol) || !isText(row.base)) throw unreadable();
    }
    return { state: payload.state, board: board, facts: facts };
  }

  function boardEntry(row, live, minutes) {
    if (row.tier !== TIER_CRYPTO) return 'close-only';
    // Live acts on one flip per signal bar: a change it has not acted on is
    // not an entry, whatever the window says.
    if (row.waits_next_bar === true) return 'waits for the next bar';
    const state = row.entry_state;
    if (state === 'entry_open') {
      return live ? 'until ' + clockText(row.entry_open_until_ms) : 'not offered: reading not current';
    }
    if (state === 'close_only_stale_flip') return 'close-only (flip older than ' + minutes + ' minutes)';
    if (state === 'entry_open_age_unknown') return 'flip not dated';
    if (state === 'close_only_non_crypto') return 'close-only';
    return 'not on record';
  }

  /**
   * The cell a page's own paper-trade door sits in, when the page gave one
   * (`opts.paperButton`, a function of `{ symbol, side }` that answers the
   * button's markup, or '' for a visitor it offers nothing). The board itself
   * places nothing and knows nothing of the ticket: it hands over the market
   * and the side it printed, and only for a row it READ on a board that is
   * CURRENT. A side on a reading that is not current is not a claim about
   * now, so no door is drawn beside it.
   */
  function paperCell(row, ctx) {
    if (typeof ctx.paperButton !== 'function') return '';
    let button = '';
    if (ctx.live && isReadRow(row) && (row.side === 'long' || row.side === 'short')) {
      const drawn = ctx.paperButton({ symbol: row.symbol, side: row.side });
      button = typeof drawn === 'string' ? drawn : '';
    }
    return '<td data-label="" class="r">' + button + '</td>';
  }

  function boardRow(row, ctx) {
    const name = '<b>' + esc(row.base) + '</b>';
    // The one-market door is a member's, so only a member is sent to it.
    const market = ctx.member ? '<a href="' + esc(href(row.base)) + '">' + name + '</a>' : name;
    const open = '<tr data-v21="' + esc(row.symbol) + '"><td data-label="Market">' + market + '</td>';
    if (!isReadRow(row)) {
      return open + '<td colspan="5" class="muted">not read: ' + esc(unreadReason(row)) + '</td>'
        + paperCell(row, ctx) + '</tr>';
    }
    const crypto = row.tier === TIER_CRYPTO;
    const factor = multiplierOf(row);
    const multiplier = !crypto ? '<span class="muted">n/a</span>'
      : (factor === null ? DASH : '×' + esc(factor));
    return open
      + '<td data-label="Side">' + sideChip(row.side, ctx.live) + '</td>'
      + '<td data-label="Close" class="r num">' + esc(priceText(row.close)) + '</td>'
      + '<td data-label="Trend">' + esc(trendWord(row)) + '</td>'
      + '<td data-label="Multiplier" class="r num">' + multiplier + '</td>'
      + '<td data-label="Entry" class="small">' + esc(boardEntry(row, ctx.live, ctx.facts.minutes)) + '</td>'
      + paperCell(row, ctx)
      + '</tr>';
  }

  function lockedHtml(board, locked) {
    if (!locked.length) return '';
    const names = locked.map(function (r) { return esc(r.base); }).join(' · ');
    const join = sitePath(isObject(board.teaser) ? board.teaser.join : null);
    const note = isText(board.calls_note) ? board.calls_note : LOCKED_NOTE;
    return '<div class="row mt-2" style="gap:8px;align-items:center;flex-wrap:wrap;padding:10px 12px;'
      + 'border:1px dashed var(--line);border-radius:10px">'
      + '<span><span class="chip muted">🔒</span> <b class="num">+' + locked.length + '</b> '
      + '<span class="muted">more on the board: ' + names + '</span></span>'
      + '<span class="right"><a class="btn btn--sm btn--primary" href="' + esc(join) + '">'
      + esc(JOIN_LABEL) + '</a></span></div>'
      + '<p class="muted small mt-2">' + esc(note) + '</p>';
  }

  /**
   * The board panel for the answer of GET /api/signals/v21.
   *
   * `opts.refreshFailed === true` draws a board this page holds from an
   * earlier read after a refresh failed: it is the last reading the page
   * received, so it is drawn as one that is not current.
   *
   * Throws when the answer is not one the door gives.
   */
  /**
   * The line the door adds while the 90m view is public: this board is the
   * previous recipe. Nothing when the answer carries none.
   */
  function recipeNoteHtml(note) {
    if (typeof note !== 'string' || !note) return '';
    return '<p class="small mb-2" role="note"><span class="chip chip--warn">Previous recipe</span> '
      + esc(note) + '</p>';
  }

  function boardHtml(payload, opts) {
    const reading = readingOf(payload);
    if (reading.state === 'absent') return absentHtml();
    const board = reading.board;
    const facts = reading.facts;
    const refreshFailed = isObject(opts) && opts.refreshFailed === true;
    const ctx = {
      live: reading.state === 'read' && !refreshFailed,
      member: board.calls_locked !== true,
      facts: facts,
      paperButton: isObject(opts) && typeof opts.paperButton === 'function' ? opts.paperButton : null,
    };
    const columns = ctx.paperButton ? 7 : 6;
    const rows = board.rows;
    const drawn = rows.filter(function (r) { return r.locked !== true; });
    const locked = rows.filter(function (r) { return r.locked === true; });
    const unread = rows.filter(function (r) { return r.state !== 'read'; });

    let counted = 'Read ' + (rows.length - unread.length) + ' of ' + rows.length + '.';
    if (unread.length) {
      counted += ' Not read: ' + unread.map(function (r) { return r.base; }).join(', ') + '.';
    }
    const when = dayClockText(board.as_of_ms);
    let html = recipeNoteHtml(payload.recipe_note)
      + '<p class="muted small">Reading of the 15m close on ' + esc(when) + '. '
      + esc(counted) + '</p>';
    if (refreshFailed) {
      html += '<p class="small mt-2" role="status"><span class="chip chip--warn">Not refreshed</span> '
        + 'The board could not be refreshed just now. This is the last reading this page received: '
        + 'the 15m close on ' + esc(when) + '.</p>';
    } else if (reading.state !== 'read') {
      html += notCurrentHtml(board.as_of_ms);
    }

    const labels = facts.labels;
    const groups = [
      [drawn.filter(function (r) { return r.tier === TIER_CRYPTO; }),
        'Crypto · ' + labels.crypto_bar + ' bars, read on every ' + labels.check + ' close'],
      [drawn.filter(function (r) { return r.tier !== TIER_CRYPTO; }),
        'Non-crypto · closed ' + labels.non_crypto_bar + ' bars, close-only'],
    ];
    let body = '';
    groups.forEach(function (group) {
      if (!group[0].length) return;
      body += '<tr><td colspan="' + columns + '" class="muted small">' + esc(group[1]) + '</td></tr>';
      body += group[0].map(function (r) { return boardRow(r, ctx); }).join('');
    });
    if (body) {
      html += '<div class="tbl-wrap"><table class="tbl tbl--collapse"><thead><tr>'
        + '<th>Market</th><th>Side</th><th class="r">Close</th>'
        + '<th>' + esc(labels.trend_bar) + ' trend</th><th class="r">Multiplier</th><th>Entry</th>'
        + (ctx.paperButton ? '<th class="r"></th>' : '')
        + '</tr></thead><tbody>' + body + '</tbody></table></div>';
    }
    return html + lockedHtml(board, locked)
      + recipeHtml(facts, liveExecutionText(payload.live_execution, facts))
      + '<p class="muted small mt-2">' + esc(PLACES_NOTHING) + '</p>';
  }

  /**
   * The loader of the dashboard's board panel.
   *
   * `load(read)` awaits the page's own strict read of the door (`read`
   * throws when the door could not be read) and returns the panel's markup.
   * It keeps the last board it read. When a later read fails, that board is
   * drawn as one that could not be refreshed, instead of staying on screen
   * as it was: a coloured side and an entry window are claims about now.
   * With no board held, the failure is the caller's to show.
   */
  function panelLoader(doors) {
    let held = null;
    // The page's paper-trade door, drawn on a current board only (paperCell).
    const paperButton = isObject(doors) && typeof doors.paperButton === 'function'
      ? doors.paperButton : null;
    return async function load(read) {
      let payload;
      let reading;
      try {
        payload = await read();
        reading = readingOf(payload);
      } catch (err) {
        if (held === null) throw err;
        return boardHtml(held, { refreshFailed: true, paperButton: paperButton });
      }
      held = reading.state === 'absent' ? null : payload;
      return boardHtml(payload, { paperButton: paperButton });
    };
  }

  // ── one market ────────────────────────────────────────────────────────────

  function cardFault(kind, body) {
    let text = UNAVAILABLE;
    if (kind === 'no_symbol') text = NO_SYMBOL;
    if (kind === 'unknown') {
      // The markets are the door's list. What was typed is never printed back.
      const reads = (isObject(body) && isNames(body.reads)) ? body.reads : null;
      text = reads ? UNKNOWN_MARKET + ' It reads: ' + reads.join(', ') + '.' : UNKNOWN_MARKET;
    }
    return '<p class="muted sig-absent" role="status">' + esc(text) + '</p>';
  }

  function titleHtml(parts) {
    return '<p class="sig-id">' + esc(parts.join(' · ')) + '</p>';
  }

  function lockedCard(payload) {
    const name = isText(payload.base) ? payload.base : (isText(payload.symbol) ? payload.symbol : null);
    return titleHtml(name ? ['v2.1', name] : ['v2.1'])
      + '<p><span class="chip muted">🔒</span> '
      + esc(isText(payload.note) ? payload.note : LOCKED_NOTE) + '</p>'
      + '<p><a class="btn" href="' + esc(sitePath(payload.join)) + '">' + esc(JOIN_LABEL) + '</a></p>';
  }

  function cardLine(name, label, valueHtml) {
    return '<div class="kv-row" data-v21-line="' + name + '"><span class="muted">' + esc(label)
      + '</span><span>' + valueHtml + '</span></div>';
  }

  const capital = (text) => text.charAt(0).toUpperCase() + text.slice(1);

  /**
   * The card for a 200 answer of GET /api/signal/v21?symbol=. An answer this
   * page cannot read is drawn as unavailable, never as a card of blanks.
   */
  function cardHtml(payload) {
    if (!isObject(payload)) return cardFault('unavailable');
    // To a visitor the door names the market and withholds the row. Nothing
    // else on a locked answer is drawn, whatever it carries.
    if (payload.locked === true) return lockedCard(payload);
    if (payload.state === 'absent') return absentHtml();
    if (payload.state !== 'read' && payload.state !== 'stale') return cardFault('unavailable');
    const row = payload.row;
    const facts = factsOf(payload.recipe);
    if (!isObject(row) || !isText(row.base) || !facts || !isTime(payload.as_of_ms)) {
      return cardFault('unavailable');
    }
    const live = payload.state === 'read';
    const labels = facts.labels;
    const crypto = row.tier === TIER_CRYPTO;
    const tail = recipeHtml(facts, liveExecutionText(payload.live_execution, facts))
      + '<p class="muted small mt-2">' + esc(PLACES_NOTHING) + '</p>';

    let html = titleHtml(['v2.1', row.base, crypto ? 'crypto' : 'non-crypto']);
    if (!live) html += notCurrentHtml(payload.as_of_ms);
    if (!isReadRow(row)) {
      return html + '<p>Not read: ' + esc(unreadReason(row)) + '.</p>'
        + '<p class="muted">No side is shown for a market that was not read.</p>' + tail;
    }

    const bars = crypto ? labels.crypto_bar + ' bars, the bar still forming included'
      : 'closed ' + labels.non_crypto_bar + ' bars';
    const before = isSide(row.prev_side) ? ' · the bar before: ' + row.prev_side : '';
    const num = (text) => '<span class="num">' + esc(text) + '</span>';
    let lines = cardLine('side', 'Side', sideChip(row.side, live) + esc(before))
      + cardLine('read', 'Read', esc('15m close ' + clockText(payload.as_of_ms) + ', on ' + bars))
      + cardLine('close', 'Signal close', num(priceText(row.close)))
      + cardLine('atr', 'ATR(' + facts.atrPeriod + ')',
        num(priceText(row.atr) + ' (' + percentText(row.atr_pct) + ' of the close)'))
      + cardLine('trail', 'UT trail', num(priceText(row.ut_trail)));
    const trendLabel = labels.trend_bar + ' trend';
    if (!crypto) {
      // Close-only: there is no entry for a multiplier or a level to belong to.
      lines += cardLine('trend', trendLabel, esc(trendWord(row)))
        + cardLine('entry', 'Entry', esc(capital(entryLine(row, live, facts.minutes))));
      return html + '<div class="v21-card">' + lines + '</div>' + tail;
    }
    let standing = 'against the trend';
    if (!isSide(row.trend)) standing = 'no readable trend, counted as against it';
    else if (row.trend === row.side) standing = 'with the trend';
    const factor = multiplierOf(row);
    lines += cardLine('trend', trendLabel,
      esc(trendWord(row) + ' · multiplier ' + (factor === null ? DASH : factor) + ' (' + standing + ')'))
      + cardLine('stop', 'Stop ref',
        num(priceText(row.stop_ref)) + esc(' (' + labels.stop_atr + ' ATR, on the mark price)'))
      + cardLine('take_profit', 'Take-profit ref',
        num(priceText(row.take_profit_ref)) + esc(' (' + labels.tp_atr + ' ATR, ' + labels.tp_percent
          + '% of the position, post-only)'))
      + cardLine('entry', 'Entry', esc(capital(entryLine(row, live, facts.minutes))));
    if (row.waits_next_bar === true && isSide(row.acted_side)) {
      lines += cardLine('acted', 'Acted side', esc(SIDE_TEXT[row.acted_side] + '. Live acts on one flip per '
        + labels.crypto_bar + ' bar: this change waits for the next bar.'));
    }
    return html + '<div class="v21-card">' + lines + '</div>'
      + '<p class="muted small mt-2">' + esc(REFERENCE_LEVELS) + '</p>' + tail;
  }

  /**
   * The one-market page for the door's answer. A 404 or a 400 is this door's
   * own only when it says so: any other is a website without the door, or
   * something in between, and that is "unavailable", not "no such market".
   */
  function cardPage(status, body) {
    if (status === 200) return cardHtml(body);
    const error = isObject(body) ? body.error : null;
    if (status === 404 && error === 'v21_symbol_unknown') return cardFault('unknown', body);
    if (status === 400 && error === 'symbol_required') return cardFault('no_symbol');
    return cardFault('unavailable');
  }

  return {
    // text, as the Telegram cards print it
    priceText, percentText, clockText, dayClockText, trendWord, unreadReason, entryLine,
    notCurrentText, PLACES_NOTHING, REFERENCE_LEVELS, CONFLUENCE_LABEL,
    // the board, and the door's answer checked (the Agents tab's live card reads it)
    boardHtml, panelLoader, readingOf, ABSENT_TEXT,
    // one market
    cardHtml, cardPage, cardFault, askedFrom, href, apiHref,
  };
}));

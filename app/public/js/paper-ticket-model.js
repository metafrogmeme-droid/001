/**
 * THE "OPEN PAPER TRADE" DOOR, and the paper book's own card.
 *
 * Two things regular users could not do from the website (owner's report,
 * 19 December 2026):
 *
 *   1. Open a paper trade from a signal they were looking at. The v2.1 board,
 *      the 90m board and the pattern cards had no door at all, and the signal
 *      stream's Trade / Paper buttons left with the call's five-minute
 *      window, so they were gone almost as soon as a call was posted.
 *   2. Get out of a paper drawdown lock: a flat paper book measured against a
 *      high it left behind refused every paper trade, with no reset a member
 *      could reach.
 *
 * This module is the one place the page decides what such a button carries
 * and what the ticket does with it:
 *
 *   - `buttonHtml` draws the button for a market (and a side, and levels, when
 *     the surface has them). Signed out, or with no market it can name, it
 *     draws nothing. Its label and tooltip are said in the reader's language
 *     (`WORDS`, through the page's translator); what it carries is not.
 *   - THE WORD ON THE BUTTON IS KEPT. A button that says "paper" opens a
 *     PAPER-ONLY ticket (`p: 1`): the page sends `paper_only: true` with the
 *     proposal and the bot refuses to stage or confirm it for anyone whose
 *     confirm would be live. Only when this account's mode was READ as LIVE
 *     does the button say "Open trade ticket" and open the ordinary ticket,
 *     whose confirm card names its own mode and asks for the second factor.
 *     An unread mode is not LIVE: it gets the paper button.
 *   - `prefillOf` reads a button's payload back. It is strict: a payload it
 *     cannot read opens nothing, and levels ride along only as a complete,
 *     correctly ordered set (a long's stop under its entry under its target).
 *     Anything less and the ticket drafts its levels from the live price.
 *   - `bookHtml` / `resetNotice` draw the caller's own paper book and what a
 *     re-baseline did. Three values, not two: a figure the bot did not send
 *     is "not read", never a zero, and the lock chip is coloured only when
 *     the lock was read.
 *
 * A module rather than closures in dashboard.js, for the reason
 * `dashboard_helpers_are_in_scope.test.js` exists: a renderer reachable only
 * through a DOM event is one no test can drive.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.PaperTicketModel = api;
}(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  const ATTR = 'data-ppaper';
  const LABEL_PAPER = 'Open paper trade';
  const LABEL_TICKET = 'Open trade ticket';
  const TITLE_PAPER = 'Opens the paper trade ticket with this market filled in. '
    + 'Paper only: it fills your own paper book and can never place a live order. '
    + 'Nothing is placed until you review and confirm.';
  const TITLE_TICKET = 'Opens the trade ticket with this market filled in. Your account is in LIVE '
    + 'mode: the confirm card says which mode it places in. Nothing is placed until you confirm.';
  // The button's four words, each with its i18n key. The page hands its
  // translator to `buttonHtml`; the English here is what it falls back to.
  const WORDS = {
    paper: { key: 'dd.pd_open_paper', en: LABEL_PAPER },
    ticket: { key: 'dd.pd_open_ticket', en: LABEL_TICKET },
    titlePaper: { key: 'dd.pd_title_paper', en: TITLE_PAPER },
    titleTicket: { key: 'dd.pd_title_ticket', en: TITLE_TICKET },
  };

  /**
   * One of the button's words in the reader's language. The English when
   * there is no translator, when it throws, and when it answers anything but
   * a string with something in it: a row nobody wrote is not an empty button.
   */
  function word(T, w) {
    if (typeof T !== 'function') return w.en;
    let said = null;
    try { said = T(w.key, w.en); } catch (_) { return w.en; }
    return typeof said === 'string' && said.trim() !== '' ? said : w.en;
  }

  // The website's own symbol rule (routes/webtrade.js SYMBOL_RE).
  const SYMBOL_RE = /^[A-Z0-9]{1,15}$/;
  const SOURCES = ['v21', 'v21-90m', 'pattern', 'stream', 'deepscan', 'lookup'];

  function isObject(v) { return v !== null && typeof v === 'object' && !Array.isArray(v); }

  /** `BTC/USDT:USDT`, `BTCUSDT`, `btc` -> `BTC`. '' for a market it cannot name. */
  function baseOf(symbol) {
    if (typeof symbol !== 'string') return '';
    let s = symbol.trim().toUpperCase();
    s = s.replace(/:USDT$/, '').replace(/\/USDT$/, '');
    if (/[^A-Z0-9]/.test(s)) return '';
    if (s.length > 4 && /USDT$/.test(s)) s = s.slice(0, -4);
    return SYMBOL_RE.test(s) ? s : '';
  }

  /** `long` / `LONG` / `BUY` -> `LONG`; the short words -> `SHORT`; else null. */
  function directionOf(side) {
    if (typeof side !== 'string') return null;
    const w = side.trim().toUpperCase();
    if (w === 'LONG' || w === 'BUY') return 'LONG';
    if (w === 'SHORT' || w === 'SELL') return 'SHORT';
    return null;
  }

  /**
   * The side a pattern card leans, from its TOP chart pattern, which is the
   * one the card's own mini chart is labelled with. A neutral or absent
   * pattern leans nowhere: the ticket then opens with the market only.
   */
  function biasDirection(patterns) {
    if (!Array.isArray(patterns) || !isObject(patterns[0])) return null;
    const signal = String(patterns[0].signal || '').toLowerCase();
    if (signal === 'bullish') return 'LONG';
    if (signal === 'bearish') return 'SHORT';
    return null;
  }

  /** A finite number above zero, or null. Never a zero for "not there". */
  function positive(v) {
    if (v === null || v === undefined || v === '' || typeof v === 'boolean') return null;
    const n = typeof v === 'number' ? v : Number(v);
    return Number.isFinite(n) && n > 0 ? n : null;
  }

  /** Entry, stop and target as a complete, correctly ordered set, or null. */
  function levelsOf(direction, entry, stop, target) {
    const e = positive(entry);
    const sl = positive(stop);
    const tp = positive(target);
    if (direction === null || e === null || sl === null || tp === null) return null;
    const ordered = direction === 'LONG' ? (sl < e && e < tp) : (tp < e && e < sl);
    return ordered ? { e: e, sl: sl, tp: tp } : null;
  }

  /** `limit` or `market`, or null for a word that is neither. */
  function orderTypeOf(v) {
    return v === 'limit' || v === 'market' ? v : null;
  }

  // How the scan placed a stop (bot/core/scan_levels.py `sl_basis`).
  const STOP_BASES = ['swing', 'cap_atr', 'cap_pct'];

  /** A measured figure at or above zero, or null. A numeric STRING is not a
   *  reading here, the same rule the scan's own view applies. */
  function measured(v) {
    return typeof v === 'number' && Number.isFinite(v) && v >= 0 ? v : null;
  }

  /**
   * How a scan placed the levels a button carries, from the scan's own row:
   * `{ entry_offset_atr?, sl_basis?, sl_pct? }` with only the fields that
   * read, or null when none does. The ticket prints these beside the levels
   * (scan-levels-view.js words them), so what the card said of an entry and a
   * stop is still said where they are reviewed.
   */
  function placementOf(row) {
    if (!isObject(row)) return null;
    const out = {};
    const off = measured(row.entry_offset_atr);
    if (off !== null) out.entry_offset_atr = off;
    if (STOP_BASES.indexOf(row.sl_basis) !== -1) out.sl_basis = row.sl_basis;
    const pct = measured(row.sl_pct);
    if (pct !== null) out.sl_pct = pct;
    return Object.keys(out).length ? out : null;
  }

  /**
   * What a button carries, from what a surface knows about a market.
   * `input`: { symbol, side?, entry?, stop?, target?, orderType?, placement?,
   * price?, src }. null when the market cannot be named. The order type and
   * the placement describe the levels, so they ride only with a whole set.
   */
  function specOf(input) {
    if (!isObject(input)) return null;
    const sy = baseOf(input.symbol);
    if (!sy) return null;
    const spec = { sy: sy };
    const d = directionOf(input.side);
    if (d !== null) spec.d = d;
    const levels = levelsOf(d, input.entry, input.stop, input.target);
    if (levels !== null) {
      spec.e = levels.e; spec.sl = levels.sl; spec.tp = levels.tp;
      const ot = orderTypeOf(input.orderType);
      if (ot !== null) spec.ot = ot;
      const how = placementOf(input.placement);
      if (how !== null) spec.how = how;
    }
    // A reference price the surface printed (a scan's last price). The ticket
    // uses it only when no live price can be read, and says so.
    const px = positive(input.price);
    if (px !== null && levels === null) spec.px = px;
    if (SOURCES.indexOf(input.src) !== -1) spec.src = input.src;
    return spec;
  }

  /** PAPER unless this account's mode was read as LIVE. */
  function paperFor(mode) { return mode !== 'LIVE'; }

  /**
   * The button. `opts`: { loggedIn, mode, esc, cls?, T? }.
   * '' for a visitor who is not signed in, and for a market with no name.
   * `T` is the page's translator, `(key, english) => words`. It changes the
   * label and the tooltip and nothing the button carries; which pair of rows
   * it is asked for is decided by the mode, never by the language.
   */
  function buttonHtml(input, opts) {
    if (!isObject(opts) || opts.loggedIn !== true) return '';
    if (typeof opts.esc !== 'function') throw new Error('buttonHtml needs an escaper');
    const spec = specOf(input);
    if (spec === null) return '';
    const paper = paperFor(opts.mode);
    spec.p = paper ? 1 : 0;
    const cls = typeof opts.cls === 'string' && /^[a-z0-9 _-]*$/i.test(opts.cls) ? opts.cls : 'btn btn--sm';
    return '<button type="button" class="' + cls + '" ' + ATTR + '="' + opts.esc(JSON.stringify(spec)) + '"'
      + ' title="' + opts.esc(word(opts.T, paper ? WORDS.titlePaper : WORDS.titleTicket)) + '">'
      + opts.esc(word(opts.T, paper ? WORDS.paper : WORDS.ticket)) + '</button>';
  }

  /**
   * A button's payload, read back for the ticket. null when it cannot be read
   * (then nothing opens). `paper` is false ONLY for a literal `p: 0`; a
   * payload with no word on it is a paper ticket.
   */
  function prefillOf(text) {
    let raw = null;
    try { raw = JSON.parse(String(text)); } catch (_) { return null; }
    if (!isObject(raw)) return null;
    const sy = baseOf(raw.sy);
    if (!sy) return null;
    const d = directionOf(raw.d);
    const levels = levelsOf(d, raw.e, raw.sl, raw.tp);
    const out = {
      sy: sy,
      d: d,
      paper: raw.p !== 0,
      src: SOURCES.indexOf(raw.src) !== -1 ? raw.src : '',
      // No levels on the button: the ticket drafts them from the live price.
      draft: levels === null,
      px: levels === null ? positive(raw.px) : null,
    };
    if (levels !== null) {
      out.e = levels.e; out.sl = levels.sl; out.tp = levels.tp;
      const ot = orderTypeOf(raw.ot);
      if (ot !== null) out.ot = ot;
      const how = placementOf(raw.how);
      if (how !== null) out.how = how;
    }
    return out;
  }

  // ── a Deep Scan sweep's levels, and the clock their paper limit rests on ──
  //
  // The scanner's limit entry was measured on a bar-tied window. The bot
  // rests a paper limit on that clock when the proposal says its levels are
  // a Deep Scan sweep's (`levels_from`), and reads the word only on a
  // paper-only ticket. The page says it only while it is true.

  const LEVELS_FROM_DEEPSCAN = 'deepscan';

  /**
   * The levels a priced Deep Scan door put on a PAPER ticket, for the form to
   * remember: `{ sy, d, e, sl, tp }`, or null for a prefill that carried no
   * scan levels (a hit the sweep did not price, another surface's call, a
   * market order, or the ordinary ticket of an account read as LIVE).
   */
  function scanLevelsOf(prefill) {
    if (!isObject(prefill) || prefill.src !== 'deepscan') return null;
    if (prefill.paper !== true || prefill.draft !== false || prefill.ot !== 'limit') return null;
    const levels = levelsOf(prefill.d, prefill.e, prefill.sl, prefill.tp);
    if (levels === null || !baseOf(prefill.sy)) return null;
    return { sy: prefill.sy, d: prefill.d, e: levels.e, sl: levels.sl, tp: levels.tp };
  }

  /**
   * The `levels_from` word for a proposal `body`, or null. Said only on a
   * paper-only limit that still holds every level `scan` remembers; an edited
   * entry, stop, target, side or market is the member's own ticket.
   */
  function levelsFromOf(scan, body) {
    if (!isObject(scan) || !isObject(body)) return null;
    if (body.paper_only !== true || body.order_type !== 'limit') return null;
    const same = body.symbol === scan.sy && body.direction === scan.d
      && body.entry === scan.e && body.sl === scan.sl && body.tp === scan.tp;
    return same && positive(scan.e) !== null ? LEVELS_FROM_DEEPSCAN : null;
  }

  /**
   * The confirm card's row for a limit that rests on the scanner's clock, or
   * ''. Drawn only when the BOT said so (`limit_clock: "bar_tied"`), on a
   * paper-only limit: a bot with the switch off, an older bot and every
   * other ticket get the card they always got.
   */
  function clockRowHtml(pt, esc) {
    if (typeof esc !== 'function') throw new Error('clockRowHtml needs an escaper');
    if (!isObject(pt) || pt.limit_clock !== 'bar_tied') return '';
    if (pt.paper_only !== true || pt.mode !== 'PAPER' || pt.order_type !== 'limit') return '';
    return '<div class="kv-row"><span>' + esc('Limit rests until') + '</span><b>'
      + esc('the close of the first full 4h bar after you confirm (4 to 8 hours)') + '</b></div>';
  }

  /** The line under the ticket while it is a paper-only one. */
  const TICKET_NOTE = 'Paper trade ticket: this ticket can only fill your own paper book. '
    + 'If your account would place it live, the bot refuses it and nothing is placed.';

  /**
   * What the ticket says once a prefill landed. `placed` is how the scan
   * placed the levels, already in words (the page asks scan-levels-view.js),
   * or nothing.
   */
  function prefillMessage(prefill, drafted, placed) {
    const what = prefill.d ? prefill.sy + ' ' + prefill.d : prefill.sy;
    const kind = prefill.paper ? 'paper trade' : 'trade';
    if (!prefill.draft) {
      const scan = prefill.src === 'deepscan';
      const as = prefill.ot ? ' as a ' + prefill.ot + ' order' : '';
      const how = typeof placed === 'string' && placed !== '' ? ' (' + placed + ')' : '';
      return what + ' filled in from the ' + (scan ? 'scan\'s levels' : 'call') + as + how
        + '. Review, then place your ' + kind + '. Nothing is placed yet.';
    }
    if (drafted === 'live') {
      return what + ' drafted at the live price. Edit the stop and target, then review your '
        + kind + '. Nothing is placed yet.';
    }
    if (drafted === 'reference') {
      return what + ' drafted from the price on the card: no live price could be read just now. '
        + 'Check the levels before you review. Nothing is placed yet.';
    }
    return what + ' loaded. No live price could be read: set entry, stop and target, then review.';
  }

  // ── the paper book card ───────────────────────────────────────────────────

  const NOT_READ = 'not read';

  function moneyText(v, fmtMoney) {
    return typeof v === 'number' && Number.isFinite(v) ? fmtMoney(v) : NOT_READ;
  }

  function pctText(v) {
    return typeof v === 'number' && Number.isFinite(v) ? v.toFixed(1) + '%' : NOT_READ;
  }

  /**
   * [chip class, word, sentence] for the book's drawdown gate. The chip is
   * coloured only for a lock that was read; "not read" and "clear" are muted,
   * because colour is a claim.
   */
  function lockState(book) {
    if (book.drawdown_locked === true) {
      if (book.flat === true) {
        return ['chip--warn', 'LOCKED',
          'Your paper book is flat and its drawdown is over the limit, measured from an old '
          + 'high, so every paper trade is refused. Re-baseline it to trade again.'];
      }
      return ['chip--warn', 'LOCKED',
        'Your paper book is over its drawdown limit, so new paper trades are refused. '
        + 'It can be re-baselined once it is flat: close your open paper positions first.'];
    }
    if (book.drawdown_locked === false) {
      if (book.breaker_active === true) {
        return ['chip--warn', 'PAUSED',
          'Your paper breaker is on for a reason a re-baseline does not clear'
          + (book.breaker_cause ? ' (' + String(book.breaker_cause) + ').' : '.')];
      }
      return ['', 'CLEAR', 'The paper drawdown gate is not refusing your paper trades.'];
    }
    return ['', 'NOT READ', 'The paper drawdown gate could not be read just now.'];
  }

  /** Whether the card offers the re-baseline button. */
  function canReset(book) {
    if (!isObject(book) || book.can_rebaseline !== true) return false;
    if (book.drawdown_locked === true) return true;
    // Flat and under an old high but inside the limit: still theirs to move.
    return typeof book.drawdown_pct === 'number' && book.drawdown_pct > 0;
  }

  /**
   * The card for GET /api/trade/paper-book. Throws for an answer that is not
   * a read book, so the panel paints its error state instead of a flat book.
   */
  function bookHtml(payload, esc, fmtMoney) {
    if (typeof esc !== 'function' || typeof fmtMoney !== 'function') {
      throw new Error('bookHtml needs an escaper and a money formatter');
    }
    const book = isObject(payload) ? payload.paper_book : null;
    if (!isObject(book) || book.readable !== true) throw new Error('paper book unreadable');
    const lock = lockState(book);
    const open = Number.isInteger(book.open_positions) ? String(book.open_positions) : NOT_READ;
    const limit = typeof book.limit_pct === 'number' && Number.isFinite(book.limit_pct)
      ? ' of a ' + book.limit_pct.toFixed(1) + '% limit' : '';
    let html = '<div class="kv-row"><span>Paper drawdown gate</span><span class="chip ' + lock[0] + '">'
      + esc(lock[1]) + '</span></div>'
      + '<div class="kv-row"><span>Paper balance</span><b class="num">' + esc(moneyText(book.balance_usd, fmtMoney)) + '</b></div>'
      + '<div class="kv-row"><span>Drawdown mark (the high it is measured from)</span><b class="num">'
      + esc(moneyText(book.peak_equity_usd, fmtMoney)) + '</b></div>'
      + '<div class="kv-row"><span>Drawdown</span><b class="num">' + esc(pctText(book.drawdown_pct) + limit) + '</b></div>'
      + '<div class="kv-row"><span>Open paper positions</span><b class="num">' + esc(open) + '</b></div>'
      + '<div class="kv-row"><span>' + esc(PAPER_TAG) + ' Resting paper limit orders</span><b class="num">'
      + esc(Number.isInteger(book.resting_limits) ? String(book.resting_limits) : NOT_READ) + '</b></div>'
      + '<p class="small muted mt-2">' + esc(lock[2]) + '</p>';
    if (canReset(book)) {
      html += '<div class="row mt-2" style="gap:var(--s2);flex-wrap:wrap;align-items:center">'
        + '<button class="btn btn--sm btn--primary" type="button" data-paper-reset="1">Re-baseline paper book</button>'
        + '<span class="small muted">Moves the drawdown mark to your current paper balance. '
        + 'Your balance and trade history are kept. Paper only: nothing live is touched.</span></div>';
    }
    return html + '<p class="small muted mt-2" id="paperResetMsg" aria-live="polite"></p>';
  }

  const PAPER_TAG = '[PAPER]';

  function levelText(v, fmtPrice) {
    return typeof v === 'number' && Number.isFinite(v) && v > 0 ? fmtPrice(v) : '\u2014';
  }

  function paperRowHtml(p, esc, fmtPrice, fmtMoney, resting) {
    const pair = esc(String(p.pair || String(p.symbol || p.asset || '').split('/')[0] || '?'));
    const dir = esc(String(p.direction || '').toUpperCase() || '?');
    const lev = typeof p.leverage === 'number' && p.leverage > 0 ? ' \u00b7 ' + esc(String(p.leverage)) + '\u00d7' : '';
    const entry = resting ? p.entry : p.entry_price;
    const sl = resting ? p.sl : p.stop_loss;
    const tp = resting ? p.tp : p.take_profit;
    const size = typeof p.size_usd === 'number' && Number.isFinite(p.size_usd)
      ? ' \u00b7 ' + esc(fmtMoney(p.size_usd, 0)) : '';
    let now = '';
    if (resting) {
      now = typeof p.current === 'number' && Number.isFinite(p.current) && p.current > 0
        ? ' \u00b7 now ' + esc(fmtPrice(p.current)) : ' \u00b7 current price ' + NOT_READ;
    }
    const id = resting && p.trade_id ? ' \u00b7 <span class="mono">' + esc(String(p.trade_id)) + '</span>' : '';
    return '<div class="lpos-item">'
      + '<div class="row" style="justify-content:space-between;gap:var(--s2);flex-wrap:wrap">'
      + '<div><b>' + pair + '</b> <span class="chip">' + dir + '</span>' + lev + '</div>'
      + '<span class="chip">' + esc(PAPER_TAG) + (resting ? ' resting limit' : ' paper position') + '</span></div>'
      + '<div class="small muted">' + (resting ? 'Limit ' : 'Entry ') + esc(levelText(entry, fmtPrice))
      + ' \u00b7 SL ' + esc(levelText(sl, fmtPrice)) + ' \u00b7 TP ' + esc(levelText(tp, fmtPrice))
      + size + now + id + '</div></div>';
  }

  /**
   * The `[PAPER]` section beside a positions list, from the body of
   * GET /api/positions. The bot sends the caller's practice positions when
   * the main list is their LIVE book (`paper_positions`), their resting paper
   * limits always (`paper_pending`), `paper_read: false` when that practice
   * read failed, and `venue_not_asked` when their confirms are paper and the
   * exchange was not read. '' when there is nothing of the kind to say.
   *
   * Three values, not two: an unread practice book is said, never drawn as
   * an empty one, and a body from a bot that sends none of these fields
   * draws nothing rather than "no paper orders".
   */
  function paperBesideHtml(d, esc, fmtPrice, fmtMoney) {
    if (typeof esc !== 'function' || typeof fmtPrice !== 'function' || typeof fmtMoney !== 'function') {
      throw new Error('paperBesideHtml needs an escaper, a price formatter and a money formatter');
    }
    if (!isObject(d)) return '';
    let html = '';
    if (d.venue_not_asked === true) {
      html += '<div class="lpos-alert">' + esc(PAPER_TAG + ' Your confirms are paper, so this is your practice '
        + 'book. The bot tracks no live order or position for you, and the exchange was not asked.') + '</div>';
    }
    if (d.paper_read === false) {
      return html + '<div class="lpos-alert lpos-alert--bad">' + esc(PAPER_TAG + ' Your practice book could not be '
        + 'read, so whether you hold a paper position or a resting paper limit order is not known. '
        + 'This is not "none".') + '</div>';
    }
    const pos = Array.isArray(d.paper_positions) ? d.paper_positions.filter(isObject) : [];
    const pend = Array.isArray(d.paper_pending) ? d.paper_pending.filter(isObject) : [];
    if (pos.length) {
      html += '<div class="small mt-2"><b>' + esc(PAPER_TAG + ' Paper positions (' + pos.length + ')') + '</b></div>'
        + pos.map((p) => paperRowHtml(p, esc, fmtPrice, fmtMoney, false)).join('');
    }
    if (pend.length) {
      html += '<div class="small mt-2"><b>' + esc(PAPER_TAG + ' Resting paper limit orders (' + pend.length + ')')
        + '</b></div>' + pend.map((p) => paperRowHtml(p, esc, fmtPrice, fmtMoney, true)).join('');
    }
    if (pos.length || pend.length) {
      html += '<p class="small muted mt-2">' + esc(PAPER_TAG + ' rows are on your practice book, not on the '
        + 'exchange. A resting limit fills when the market reaches its price.') + '</p>';
    }
    return html;
  }

  /**
   * [ok, sentence] for the answer of POST /api/trade/paper-reset, given the
   * fetch result `{ ok, status, data }`. Only the bot's own "rebaselined" is
   * a success; an answer nobody could read says so.
   */
  function resetNotice(result) {
    const body = isObject(result) && isObject(result.data) ? result.data.paper_reset : null;
    if (isObject(body) && body.status === 'rebaselined') {
      let text = 'Paper book re-baselined to your current paper balance.';
      if (body.breaker === 'cleared') text += ' The paper drawdown lock is cleared.';
      else if (typeof body.breaker === 'string' && body.breaker.indexOf('kept:') === 0) {
        text += ' Your paper breaker is still on for another reason (' + body.breaker.slice(5)
          + '), which this does not clear.';
      } else if (body.breaker !== 'not_tripped') {
        text += ' Whether the paper breaker is clear could not be read: try a paper trade.';
      }
      return [true, text];
    }
    if (isObject(body) && body.status === 'not_flat') {
      const n = Number.isInteger(body.open_positions) ? body.open_positions : null;
      return [false, 'Not re-baselined: your paper book has '
        + (n === null ? 'open positions' : n + ' open position' + (n === 1 ? '' : 's'))
        + '. Close them first. Nothing was changed.'];
    }
    if (isObject(body) && body.status === 'unreadable') {
      return [false, 'Your paper book could not be read, so nothing was changed. Try again shortly.'];
    }
    if (isObject(result) && result.status === 429) {
      return [false, 'Too many tries just now. Wait a minute and try again.'];
    }
    if (isObject(result) && result.status === 403) {
      return [false, 'This account cannot re-baseline a paper book. Nothing was changed.'];
    }
    return [false, 'The re-baseline could not be confirmed, so treat it as not done. Try again shortly.'];
  }

  return {
    ATTR: ATTR, LABEL_PAPER: LABEL_PAPER, LABEL_TICKET: LABEL_TICKET, TICKET_NOTE: TICKET_NOTE,
    WORDS: WORDS,
    SOURCES: SOURCES,
    baseOf: baseOf, directionOf: directionOf, biasDirection: biasDirection,
    levelsOf: levelsOf, specOf: specOf, paperFor: paperFor,
    buttonHtml: buttonHtml, prefillOf: prefillOf, prefillMessage: prefillMessage,
    placementOf: placementOf,
    scanLevelsOf: scanLevelsOf, levelsFromOf: levelsFromOf, clockRowHtml: clockRowHtml,
    lockState: lockState, canReset: canReset, bookHtml: bookHtml, resetNotice: resetNotice,
    PAPER_TAG: PAPER_TAG, paperBesideHtml: paperBesideHtml,
  };
}));

/*
 * RCWinRate — the "what works" rows, where a percentage is a claim about edge.
 *
 *   buildRows(groups, key, opts) -> html
 *
 * The panel this replaces already got the hard half right: a group with nothing
 * resolved shows a muted dash rather than a red 0%, and its own comment records
 * why. What it did not do was distinguish a rate from a SAMPLE.
 *
 *     const cls = wr === null ? 'muted' : (wr >= 50 ? 'pos' : 'neg');
 *
 * One resolved trade that won is `100%`, in green, ranked above a pattern with
 * 47 trades at 61%. That is the same defect one axis over: `null` was handled
 * and `n = 1` was not, because both the colour and — once bars exist — the bar
 * LENGTH assert a confidence the sample cannot carry.
 *
 * THE FLOOR IS NOT INVENTED HERE. `MIN_RATED = 10` is the threshold
 * `bot/learning/setup_expectancy.py` already uses to decide a setup has been
 * learned at all, ratified in this codebase before this file existed. Reusing
 * it keeps one number meaning one thing; picking a fresh one would mean the
 * dashboard and the learner disagreed about what counts as evidence.
 *
 * Below the floor: the percentage is still SHOWN — hiding a real measurement is
 * its own dishonesty — but it carries no colour, no bar, and says how many
 * trades it rests on. Above it: colour and a bar proportional to the rate.
 *
 * A setup cell is the exception to that colour. Under MIN_RATED it
 * reads "too thin to say", with no colour and no bar. At the floor and
 * above it, the word is "exploratory" unless the cell was pre-registered
 * and replicated prospectively, in which case the word is "survives".
 * The colour and the bar stay off on those cells too: they are the claim
 * that the rate is established, and neither a clear interval nor a
 * q-value under 0.05 establishes it. An unreadable n reads "unavailable"
 * and is not painted as 0%. The word is decided by setup-cell-reading.js,
 * not copied off a planted field. The percentage, n, and the interval
 * stay when they were measured. A pattern column is not a setup cell
 * and keeps the sample-floor colour.
 *
 * Exposed as window.RCWinRate; module.exports in node so it can be tested.
 */
(function (root, factory) {
  var api = factory(root);
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.RCWinRate = api;
}(typeof self !== 'undefined' ? self : this, function (root) {
  'use strict';

  // One decision, shared with the analytics route. In node this file is
  // required; in the browser the script before this one sets the global.
  // A missing gate stays exploratory: the word "survives" is not guessed.
  var SetupReading = null;
  if (typeof module === 'object' && module.exports) {
    SetupReading = require('./setup-cell-reading');
  } else if (root && root.RCSetupReading) {
    SetupReading = root.RCSetupReading;
  }

  /** Resolved outcomes below which a rate is reported but never ranked.
   *  Same value as SetupExpectancy(min_samples=10). */
  var MIN_RATED = 10;

  /** Rows rendered per column. */
  var MAX_ROWS = 6;

  /**
   * The display family rejects at this q. It is the complement of the 95%
   * interval (Student's t at n - 1, `app/lib/inference.js`), not a second
   * bar. Agreement with it used to be
   * the established colour. A setup cell stays muted either way.
   */
  var Q_DISPLAY = 0.05;

  /** A setup cell: the board marked it, or it carries the interval fields. */
  function exploratoryCell(g) {
    return !!(g && (g._setupCell || Object.prototype.hasOwnProperty.call(g, 'mean_r_lo')));
  }

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function num(v) {
    if (v === null || v === undefined || v === '') return null;
    var n = typeof v === 'number' ? v : Number(v);
    return (typeof n === 'number' && isFinite(n)) ? n : null;
  }

  /**
   * Classify one group into what may honestly be said about it.
   *
   * Returns `{ rate, n, rated, reason }`:
   *   rate   the measured percentage, or null when nothing resolved
   *   rated  whether it may carry colour and a bar
   *   reason why not, when it may not
   *
   * `is None`, not falsiness, on both fields: a rate of exactly 0 is a real
   * measurement of a pattern that lost every time, and `n` of 0 is a real count
   * of nothing. Treating either as absent would erase the worst result on the
   * board or invent a sample.
   */
  function classify(group, key) {
    var g = group || {};
    var rate = num(g.win_rate);
    var n = num(g.n);
    var label = g[key];
    var setup = exploratoryCell(g);
    var out = {
      label: (label === null || label === undefined || label === '') ? '(none)' : String(label),
      rate: rate,
      n: n === null ? null : Math.max(0, Math.round(n)),
      rated: false,
      // At or over the sample floor, with a readable count. Position on the
      // board is decided by this, not by colour: a setup cell is never
      // coloured, and its sample still decides where it stands.
      floored: false,
      reason: null,
      detail: typeof g.detail === 'string' ? g.detail : '',
      // The gate's word. A planted "survives" on the payload is not copied:
      // the registration list is what the gate reads, and a cell with none
      // stays exploratory.
      reading: setup ? cellWord(g) : '',
    };
    // An unreadable count is not a 0% rate. Blank the percentage before
    // the row is painted; the word is already "unavailable".
    if (setup && SetupReading && out.reading === SetupReading.UNAVAILABLE) {
      out.rate = null;
      out.n = null;
      out.rated = false;
      out.reason = 'sample size unknown';
      return out;
    }
    if (rate === null) {
      out.reason = 'nothing resolved yet';
      return out;
    }
    if (out.n === null) {
      // A rate with no sample count attached cannot be ranked: the number is
      // real but there is no way to know what it rests on.
      out.reason = 'sample size unknown';
      return out;
    }
    if (out.n < MIN_RATED) {
      out.reason = out.n + ' resolved, under ' + MIN_RATED;
      return out;
    }
    out.rated = true;
    out.floored = true;
    // Colour is the established verdict. A setup cell does not carry it,
    // whether the word is exploratory or survives. A pattern column has
    // neither mark and keeps the sample-floor colour.
    if (!evidenceAgrees(g, rate >= 50)) {
      out.rated = false;
      out.reason = '';
    }
    // The gate's thin word withholds colour even if this count and the
    // floor were ever read differently. A thin cell is not established.
    if (setup && SetupReading && out.reading === SetupReading.TOO_THIN) {
      out.rated = false;
      out.floored = false;
    }
    return out;
  }

  /**
   * Does the published interval and q-value support the win-rate colour?
   *
   * A pattern column has no `mean_r_lo` and was not marked by the setup
   * board. The sample floor is its whole rule, and this returns true.
   *
   * A setup cell returns false on both arms. The interval and q are still
   * read: q below `Q_DISPLAY` and an interval strictly clear of zero
   * (`lo > 0` or `hi < 0`; touching zero is not clear) is the pair that
   * used to paint the established colour. That pair does not paint it.
   * A missing interval, a missing q, or a q that does not clear does not
   * paint it either.
   */
  function evidenceAgrees(g, positive) {
    if (!g || (!g._setupCell && !Object.prototype.hasOwnProperty.call(g, 'mean_r_lo'))) {
      return true;
    }
    var lo = num(g.mean_r_lo);
    var hi = num(g.mean_r_hi);
    var q = num(g.q_value);
    var established = lo !== null && hi !== null && q !== null && q < Q_DISPLAY
      && (positive ? lo > 0 : hi < 0);
    if (established) return false;
    return false;
  }

  /**
   * The word for a setup cell, from the registration gate.
   *
   * `g.reading` is not an input. The list the analytics route attached is,
   * and the floor is this file's MIN_RATED, passed through rather than
   * copied. No list, or a gate that failed to load, stays exploratory.
   */
  function cellWord(g) {
    if (!SetupReading || typeof SetupReading.readingForCell !== 'function') {
      return 'exploratory';
    }
    var regs = (g && Array.isArray(g.registrations)) ? g.registrations : [];
    return SetupReading.readingForCell(g, regs, MIN_RATED);
  }

  /** A status the gate actually returns. Anything else is not shown. */
  function shownReading(word) {
    if (!SetupReading) return word === 'exploratory' ? word : '';
    if (word === SetupReading.EXPLORATORY || word === SetupReading.SURVIVES
        || word === SetupReading.TOO_THIN || word === SetupReading.UNAVAILABLE) {
      return word;
    }
    return '';
  }

  /** One row. Colour and bar only when `rated`. */
  function rowHtml(c) {
    var pct = c.rate === null ? null : Math.round(c.rate);
    var cls = !c.rated ? 'wr-unrated' : (pct >= 50 ? 'wr-pos' : 'wr-neg');
    var count = c.n === null ? '' : '<span class="wr-n">×' + c.n + '</span>';
    var value = pct === null ? '—' : pct + '%';

    // The bar is drawn ONLY for a rated group. A 0-width bar for an unmeasured
    // one reads as 0%, and a full-width one for n=1 reads as certainty.
    var bar = c.rated
      ? '<div class="wr-track"><div class="wr-fill ' + cls + '" style="width:'
        + Math.max(0, Math.min(100, pct)) + '%"></div></div>'
      : '';

    var note = (!c.rated && c.reason)
      ? '<span class="wr-why">' + esc(c.reason) + '</span>' : '';
    // The interval, the hit rate and the q-value. Muted on purpose: a green
    // mean would be a second verdict beside the win-rate bar.
    var detail = c.detail
      ? '<span class="wr-why">' + esc(c.detail) + '</span>' : '';
    // The gate's word, muted. Only a word it returns: a different status
    // is not shown, and none of them is a colour.
    var readingWord = shownReading(c.reading);
    var reading = readingWord
      ? '<span class="wr-why">' + esc(readingWord) + '</span>' : '';

    return '<div class="wr-row' + (c.rated ? '' : ' wr-row--unrated') + '">'
      + '<div class="wr-head"><span class="wr-label">' + esc(c.label) + '</span>'
      + count
      + '<b class="wr-val ' + cls + '">' + value + '</b></div>'
      + reading + bar + note + detail
      + '</div>';
  }

  /**
   * Build the rows for one column.
   *
   * GROUPS AT THE SAMPLE FLOOR SORT FIRST, and this is a claim too: a list
   * ordered by percentage alone puts `100% ×1` at the top, which is exactly
   * the ranking the sample floor exists to refuse. The band was "rated"
   * (coloured), and #513 took the colour off every setup cell, so the setup
   * board became one band ordered by win rate: six one-trade 100% cells
   * filled the six rows and every cell with a sample was cut. The floor
   * decides the band; colour orders within it; over the floor the order is
   * by rate. Under it a rate is not a ranking, so the order is by sample,
   * then rate.
   */
  function buildRows(groups, key, opts) {
    opts = opts || {};
    var list = Array.isArray(groups) ? groups : [];
    if (!list.length) return '';
    var rows = list.map(function (g) { return classify(g, key); });
    rows.sort(function (a, b) {
      if (a.floored !== b.floored) return a.floored ? -1 : 1;
      if (a.rated !== b.rated) return a.rated ? -1 : 1;
      if (!a.floored) {
        var an = a.n === null ? -1 : a.n;
        var bn = b.n === null ? -1 : b.n;
        if (an !== bn) return bn - an;
      }
      var ar = a.rate === null ? -1 : a.rate;
      var br = b.rate === null ? -1 : b.rate;
      return br - ar;
    });
    return rows.slice(0, opts.max || MAX_ROWS).map(rowHtml).join('');
  }

  /**
   * The label of one setup cell, or null when a dimension was not stored.
   *
   * Five words, in the scoreboard's order. A missing one is omitted — the
   * function returns null and the caller paints nothing — rather than
   * "(none)" or a 0R. `mean_r == null` is checked before `Number`, because
   * `Number(null)` is 0 and would print a measured flat book.
   */
  function setupCellLabel(g) {
    if (!g || typeof g !== 'object') return null;
    var dims = [g.setup, g.regime, g.timeframe, g.source, g.direction];
    for (var i = 0; i < dims.length; i++) {
      if (dims[i] == null || typeof dims[i] !== 'string' || dims[i].trim() === '') return null;
    }
    var label = dims.map(function (p) { return p.trim(); }).join(' · ');
    if (g.mean_r == null) return label;
    var mean = Number(g.mean_r);
    if (!Number.isFinite(mean)) return label;
    return label + ' · ' + shown(mean) + 'R';
  }

  /**
   * A measured figure for the eye: four decimal places with the trailing
   * zeros dropped, and two significant figures under a thousandth, so a
   * small q-value is not printed as 0. It printed `String(n)`, so a hit rate
   * of 8 in 12 read "0.6666666666666666" and its Wilson bound and q-value
   * the same sixteen digits. The payload keeps every digit; this is only
   * what the row shows.
   */
  function shown(n) {
    if (n === 0) return '0';
    var a = Math.abs(n);
    var text = a >= 0.001 ? a.toFixed(4).replace(/\.?0+$/, '') : a.toPrecision(2);
    return (n < 0 ? '-' : '') + text;
  }

  /** A ratio for the row, or null when the field was not a measurement. */
  function ratioText(v) {
    var n = num(v);
    if (n === null) return null;
    return shown(n);
  }

  /**
   * The numbers the scoreboard shows under one cell.
   *
   * Read from the payload. This function does not recompute a hit rate, an
   * interval or a q-value — a second copy would be a second answer, and a
   * null rendered as 0.
   */
  function setupDetail(g) {
    var cell = g || {};
    // The gate's count, so a boolean or a word is "n unavailable" and not
    // a sample of 1 or of 0. Pattern rows do not come through here.
    var n = (SetupReading && typeof SetupReading.measuredCount === 'function')
      ? SetupReading.measuredCount(cell.n)
      : num(cell.n);
    var hit = ratioText(cell.hit_rate);
    var wlo = ratioText(cell.wilson_lo);
    var whi = ratioText(cell.wilson_hi);
    var mean = ratioText(cell.mean_r);
    var lo = ratioText(cell.mean_r_lo);
    var hi = ratioText(cell.mean_r_hi);
    var q = ratioText(cell.q_value);
    return [
      'n ' + (n === null ? 'unavailable' : String(Math.round(n))),
      hit === null ? 'hit unavailable' : 'hit ' + hit,
      (wlo === null || whi === null) ? 'Wilson unavailable' : 'Wilson ' + wlo + ' to ' + whi,
      mean === null ? 'mean unavailable' : 'mean ' + mean + 'R',
      (lo === null || hi === null) ? 'interval unavailable' : 'interval ' + lo + ' to ' + hi,
      q === null ? 'q unavailable' : 'q ' + q,
    ].join(' · ');
  }

  /**
   * The setup scoreboard, or '' when there is no cell to show.
   *
 * A missing group, an empty list, and a cell that lacks a dimension all
 * omit. They do not become a 0% row and they are not labelled thin. A
 * cell under the sample floor reads "too thin to say", with no colour
 * and no bar. At the floor and above, the cell reads exploratory, or
 * survives when its registration was replicated prospectively. The
 * established colour stays off on those too. An unreadable n reads
 * "unavailable" and is not a 0%. The R in the label is a number, not a
 * second colour claim.
 */
  function setupScoreboard(cells) {
    if (!Array.isArray(cells) || !cells.length) return '';
    var prepared = [];
    for (var i = 0; i < cells.length; i++) {
      var label = setupCellLabel(cells[i]);
      if (label == null) continue;
      var row = {};
      for (var k in cells[i]) {
        if (Object.prototype.hasOwnProperty.call(cells[i], k)) row[k] = cells[i][k];
      }
      row.label = label;
      row.detail = setupDetail(cells[i]);
      // Marks the row for classify. A cell with no interval fields is still
      // a setup cell, and a payload status is not consulted.
      row._setupCell = true;
      prepared.push(row);
    }
    if (!prepared.length) return '';
    return buildRows(prepared, 'label');
  }

  /** How many of these groups may honestly be ranked. For a caption. */
  function ratedCount(groups, key) {
    return (Array.isArray(groups) ? groups : [])
      .map(function (g) { return classify(g, key); })
      .filter(function (c) { return c.rated; }).length;
  }

  return { buildRows: buildRows, classify: classify, ratedCount: ratedCount,
           setupScoreboard: setupScoreboard, setupDetail: setupDetail,
           MIN_RATED: MIN_RATED, MAX_ROWS: MAX_ROWS, Q_DISPLAY: Q_DISPLAY };
}));

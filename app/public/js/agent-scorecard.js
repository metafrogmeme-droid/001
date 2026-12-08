/**
 * The six frozen-benchmark readings on a strategy-agent card.
 *
 * One reading of the scorecard metrics, painted by whatever page hosts the
 * card. Colour is NOT decided here. The caller passes `pnlClass` — the helper
 * in app.js — and this file only chooses WHICH number that helper sees:
 *
 *   return          signed percent, break-even 0
 *   profit factor   break-even 1, so the helper sees (pf - 1). A measured 0
 *                   (no gross profit) is a loss, not a missing ratio.
 *   sharpe          signed, break-even 0
 *   max drawdown    a magnitude, percent below peak. Not a signed return, so
 *                   it gets no class: a small drawdown is not "this lost".
 *   win rate        a rate. No verdict colour.
 *   trades          a count. No verdict colour.
 *
 * Unreadable (absent, non-number, non-finite) is an em dash and class ''.
 * A numeric string is not a measurement — the catalogue sends JSON numbers.
 * `PF_UNDEFINED` is not rewritten here: a sentinel that is not on these
 * committed cards stays a number the helper will call a gain, and hiding it
 * would be a second definition of the sentinel.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.AgentScorecard = api;
}(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  const DASH = '—';

  /** Finite number, or null. `Number('')` is 0, so a string never qualifies. */
  function finite(v) {
    return (typeof v === 'number' && Number.isFinite(v)) ? v : null;
  }

  function signedPct(n) {
    return `${n < 0 ? '' : '+'}${n.toFixed(2)}%`;
  }

  /**
   * The profit factor the card prints, or null where it prints the dash:
   * absent, not a finite number, or a flat book (no trades, so no ratios).
   * `readings` prints this number, and the Agents tab orders its lineup by
   * it (agent-lineup.js), so a card is never placed by a figure it does not
   * show.
   */
  function profitFactor(metrics) {
    const m = metrics || {};
    return finite(m.total_trades) === 0 ? null : finite(m.profit_factor);
  }

  /**
   * @param {object} metrics scorecard.metrics
   * @param {function} pnlClass app.js pnlClass: '' unreadable, 'pos' at or
   *   above its zero, 'neg' below. Called only with a finite number.
   */
  function readings(metrics, pnlClass) {
    const m = metrics || {};
    const tr = finite(m.total_trades);
    // No trades: the run measured a flat book, not a break-even result. Its
    // 0.00% is not painted as a gain, and it has no ratios: the backtester
    // writes 0.0 for each, which would read as a losing profit factor, a 0%
    // win rate and a break-even Sharpe. The catalogue already sends them as
    // null; a Lab run's raw metrics do not pass through it.
    const flat = tr === 0;
    const ratio = (v) => (flat ? null : finite(v));
    const ret = finite(m.total_return_pct);
    const pf = profitFactor(m);
    const wr = ratio(m.win_rate);
    const dd = finite(m.max_drawdown_pct);
    const sh = ratio(m.sharpe_ratio);
    const tone = (n) => (flat ? '' : pnlClass(n));
    return {
      // A count below 10 is a thin sample. null means the count was not read,
      // which is not "few trades".
      lowSample: (tr !== null && tr < 10) ? tr : null,
      // `read` is false for the dash, so a host that prints its own blank
      // asks the reading, not the dash's spelling.
      cells: [
        { key: 'return', label: 'Return', read: ret !== null,
          text: ret === null ? DASH : signedPct(ret),
          cls: ret === null ? '' : tone(ret) },
        { key: 'profit-factor', label: 'Profit factor', read: pf !== null,
          text: pf === null ? DASH : pf.toFixed(2),
          cls: pf === null ? '' : tone(pf - 1) },
        { key: 'win-rate', label: 'Win rate', read: wr !== null,
          text: wr === null ? DASH : `${(wr * 100).toFixed(0)}%`,
          cls: '' },
        { key: 'max-dd', label: 'Max DD', read: dd !== null,
          text: dd === null ? DASH : `${dd.toFixed(2)}%`,
          cls: '' },
        { key: 'sharpe', label: 'Sharpe', read: sh !== null,
          text: sh === null ? DASH : sh.toFixed(2),
          cls: sh === null ? '' : tone(sh) },
        { key: 'trades', label: 'Trades', read: tr !== null,
          text: tr === null ? DASH : String(tr),
          cls: '' },
      ],
    };
  }

  /** An integer count, or null. `true` and `1.5` and `''` are not counts. */
  function count(v) {
    return (typeof v === 'number' && Number.isInteger(v)) ? v : null;
  }

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"]/g, (c) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;',
    }[c]));
  }

  /**
   * Walk-forward folds. Absent, or a block that is not two integer counts,
   * is unmeasured — not zero folds and not zero profitable.
   * A measured 0 profitable is a real count.
   *
   * `traded` is how many folds took a trade. A fold that never traded is
   * not a losing fold, so the line says how many took none. A `traded` that
   * is not a count of these folds (above `run`, or below `profitable`) is
   * left out, and the line says nothing about it.
   */
  function foldReading(folds) {
    const empty = {
      text: 'unmeasured', measured: false,
      requested: null, run: null, profitable: null, traded: null,
    };
    if (folds == null || typeof folds !== 'object') return empty;
    const run = count(folds.run);
    const profitable = count(folds.profitable);
    if (run === null || profitable === null) return empty;
    let traded = count(folds.traded);
    if (traded !== null && !(traded >= profitable && traded <= run)) traded = null;
    const idle = traded === null ? 0 : run - traded;
    return {
      text: `${profitable} of ${run} profitable` + (idle > 0 ? `, ${idle} took no trade` : ''),
      measured: true,
      requested: count(folds.requested),
      run: run,
      profitable: profitable,
      traded: traded,
    };
  }

  function foldHtml(folds) {
    const read = foldReading(folds);
    const state = read.measured ? 'measured' : 'unmeasured';
    return '<span data-folds="' + state + '">Folds ' + esc(read.text) + '</span>';
  }

  /**
   * The circuit breaker the card's run modelled: how many times it opened and
   * the reset the run assumed. Absent, or a block that is not two integer
   * counts, is null and prints nothing: a card recorded before the block is
   * not "never tripped". A measured 0 is a real count.
   */
  function breakerReading(breaker) {
    if (breaker == null || typeof breaker !== 'object') return null;
    const reset = count(breaker.reset_bars);
    const trips = count(breaker.trips);
    if (reset === null || trips === null) return null;
    let text;
    let short;
    if (trips === 0) {
      text = 'Breaker never tripped';
      short = text;
    } else {
      text = 'Breaker tripped ' + (trips === 1 ? 'once' : trips + ' times')
        + (reset > 0 ? ', reset after ' + reset + ' bars as an operator would' : ', no reset modelled');
      short = 'Breaker ' + trips + '× · ' + (reset > 0 ? 'reset ' + reset + ' bars' : 'no reset');
    }
    return { text: text, short: short, reset_bars: reset, trips: trips };
  }

  /** The sentence for a provenance line, or with `compact` the chip a tile row carries. */
  function breakerHtml(breaker, compact) {
    const read = breakerReading(breaker);
    if (!read) return '';
    return '<span' + (compact ? ' class="chip"' : '') + ' data-breaker-trips="' + read.trips + '">'
      + esc(compact ? read.short : read.text) + '</span>';
  }

  function discoveryHtml(mark) {
    if (mark !== 'discovery') return '';
    return '<span class="chip" data-mark="discovery">discovery data</span>';
  }

  function tradesText(scorecard) {
    const m = scorecard && scorecard.metrics;
    const n = count(m && m.total_trades);
    return n === null ? DASH : String(n);
  }

  /**
   * `true` is an offer, `false` is withheld, anything else is absent.
   * Absent is not a grant and it is not "profit factor below 1".
   */
  function followOffer(agent) {
    if (!agent || typeof agent !== 'object') return 'absent';
    if (agent.copy_follow === true) return 'offered';
    if (agent.copy_follow === false) return 'withheld';
    return 'absent';
  }

  function withheldText(reason) {
    if (reason === 'below_one') {
      return 'Not offered for follow. Profit factor is below 1, and no eligibility record says this preset survives.';
    }
    if (reason === 'no_trades') {
      return 'Not offered for follow. It took no trades in its benchmark window, so there is no verdict.';
    }
    if (reason === 'no_verdict') {
      return 'Not offered for follow. No measured verdict is on this preset.';
    }
    if (reason === 'eligibility_unreadable') {
      return 'Not offered for follow. The eligibility record could not be read.';
    }
    if (reason === 'eligibility_refused') {
      return 'Not offered for follow. The eligibility record filed for this preset was refused: '
        + 'it names another preset, or carries a field this build does not read.';
    }
    return 'Not offered for follow.';
  }

  /** The picks panel's line for a followed agent that is now withheld. */
  function withheldPicksText(reason) {
    return withheldText(reason) + ' Its picks are no longer shown or pushed. Unfollow to remove it.';
  }

  function followButtonHtml(agent, loggedIn, following) {
    const offer = followOffer(agent);
    if (offer === 'withheld') {
      const reason = agent && agent.copy_follow_reason;
      const chip = '<span class="chip" data-follow="withheld">' + esc(withheldText(reason)) + '</span>';
      // Still followed from before the withholding: say so, and offer only
      // the unfollow (a follow would be refused). The chip alone hid that
      // the user was subscribed.
      if (loggedIn && following) {
        const wid = agent && agent.id != null ? String(agent.id) : '';
        return chip + ' <button class="btn btn--sm btn--ghost" data-agentunfollow="' + esc(wid)
          + '" data-withheld-following="' + esc(wid) + '" type="button">✓ Following · Unfollow</button>';
      }
      return chip;
    }
    if (offer !== 'offered' || !loggedIn) return '';
    const id = agent && agent.id != null ? String(agent.id) : '';
    const on = !!following;
    return '<button class="btn btn--sm' + (on ? ' btn--ghost' : '')
      + '" data-agentfollow="' + esc(id) + '" type="button">'
      + (on ? '✓ Following' : '+ Follow') + '</button>';
  }

  /**
   * The Lab request that re-runs this card's backtest, or null without one.
   *
   * The card's gate block is the generator's (`scorecard_gates`), so its
   * names are read here as the generator writes them. This lived in
   * dashboard.js and read `ma_target_weight`, `ma_max_gross_leverage` and
   * `ma_utilization`, names no card carries, and no exit multiple at all:
   * ETH MA trend reproduced with no sizing (a book that opens nothing) and
   * Safe Scalper without the ATR stop and target it was measured with. An
   * absent gate is left out of the request, never sent as a zero. That
   * includes the confidence threshold: the Lab reads an absent one as the
   * runner's own default, 0.0, which is what the generator ran.
   */
  function labBody(name, sc) {
    if (!sc || typeof sc !== 'object' || !sc.dataset || !sc.gates || typeof sc.gates !== 'object') return null;
    var g = sc.gates;
    var pick = function (a, b) { return g[a] != null ? g[a] : g[b]; };
    return {
      _agent: name,
      body: {
        dataset: sc.dataset,
        symbols: sc.symbols || [],
        last_bars: sc.bars || 1500,
        confidence_threshold: g.confidence_threshold,
        volume_spike_min: g.volume_spike_min,
        regime_filter: g.regime_filter || '',
        rsi_max: g.rsi_max,
        rsi_min: g.rsi_min,
        direction: g.direction || '',
        ma_fast: g.ma_fast,
        ma_slow: g.ma_slow,
        ma_timeframe: g.ma_timeframe || '',
        ma_symbols: g.ma_symbols || '',
        ma_target_weight: pick('target_weight', 'ma_target_weight'),
        ma_max_gross_leverage: pick('max_gross_leverage', 'ma_max_gross_leverage'),
        ma_utilization: pick('utilization', 'ma_utilization'),
        leverage: g.leverage,
        signal_confidence: g.signal_confidence,
        sl_atr_mult: g.sl_atr_mult,
        tp_atr_mult: g.tp_atr_mult,
        // The Limit Entry Scanner's own run: its name and its numbers, as
        // the card carries them. Absent on every other card, and left out.
        scanner: g.scanner || '',
        scanner_config: g.scanner_config,
        // The 4h trend filter, as the card carries it, and left out when it
        // carries none. The Lab takes a JSON true as the switch and refuses
        // anything but a boolean, so a corrupt gate is refused rather than
        // run without the filter under the card's name.
        trend_4h: g.trend_4h != null ? g.trend_4h : undefined,
        // How the card's run was measured, not a gate: the breaker reset it
        // modelled. Absent on a card recorded before it, and left out then,
        // so the Lab runs its default (0), which is what that card ran.
        breaker_reset_bars: breakerReading(sc.breaker) ? sc.breaker.reset_bars : undefined,
      },
    };
  }

  function followLinkHtml(agent) {
    const offer = followOffer(agent);
    if (offer === 'offered') {
      return '<a class="btn btn--sm" data-follow="offered" href="/dashboard#agents">Follow in the app</a>';
    }
    if (offer === 'withheld') {
      const reason = agent && agent.copy_follow_reason;
      return '<span class="chip" data-follow="withheld">' + esc(withheldText(reason)) + '</span>';
    }
    return '';
  }

  return {
    finite: finite,
    profitFactor: profitFactor,
    readings: readings,
    count: count,
    foldReading: foldReading,
    foldHtml: foldHtml,
    breakerReading: breakerReading,
    breakerHtml: breakerHtml,
    discoveryHtml: discoveryHtml,
    tradesText: tradesText,
    followOffer: followOffer,
    withheldText: withheldText,
    withheldPicksText: withheldPicksText,
    followButtonHtml: followButtonHtml,
    followLinkHtml: followLinkHtml,
    labBody: labBody,
  };
}));

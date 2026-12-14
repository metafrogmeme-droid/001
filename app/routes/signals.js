/**
 * Signal stream (read).
 * Serves the global signal stream the bot pushes via /api/bot/sync/signals.
 * No sign-in required to read it, and a live call is a member's: a visitor
 * reads which market and when, and the whole call once it resolves
 * (lib/signal_access.js), except the sample: the newest live calls overall,
 * shown in full and marked `teaser`, with a `teaser` block saying how many
 * more are locked. The statistics below carry no call and stay public.
 *
 * GET /v21 is the live v2.1 board: the strategy that runs live, read from
 * public candles by the bot's signal feed and pushed on the scan sync. It is
 * a second list of live calls with the same rule (a member sees it whole, a
 * visitor the sample) and its own reader, lib/v21_signals.js. Signals only:
 * a row is a side, prices and times, and nothing here places an order.
 */

const express = require('express');
const { pool } = require('../db');
const { computeAnalytics } = require('../lib/signal_analytics');
const { loadCellRegistrations } = require('../lib/cell_registrations');
const { readCalibrationCurve } = require('../lib/calibration_curve');
const { unavailableReading } = require('../public/js/calibration-chart');
const { publicAnalytics } = require('../lib/public_signal');
const {
  signedIn, signalFor, signalResolved, teaserKeys, viewerCacheControl, TEASER_COUNT, JOIN_HREF,
  v21BoardFor,
} = require('../lib/signal_access');
const V21 = require('../lib/v21_signals');
const { withLiveExecution } = require('../lib/v21_live_note');
const { withPreviousRecipe } = require('../lib/v21_90m_flag');
const Board90 = require('../lib/v21_90m_board');

// How far back a visitor's sample looks for live calls: the newest rows,
// resolved ones included, so a run of resolved calls cannot hide the sample.
const TEASER_SCAN_ROWS = 50;

// Identifies, never refuses. Lazy, as routes/sync.js requires it.
const optionalAuth = (req, res, next) => require('../auth').optionalAuth(req, res, next);
const SignalStatus = require('../public/js/signal-status-model.js');

const router = express.Router();

// GET /api/signals?limit=&status=&symbol=&direction=&min_confidence=
// Recent global signals, newest first. Optional filters.
//
// A FILTER ON A HIDDEN FIELD ANSWERS OVER RESOLVED CALLS ONLY, for a visitor.
// `?direction=LONG` returning a locked row would say the row is a long, and
// `?min_confidence=` the same about its confidence, through the row's mere
// presence. So for a visitor a live call is left out of any answer filtered
// on its side or confidence, whichever way the filter points, and its
// absence from one says nothing it would not say from the other.
const HIDDEN_FILTERS = ['direction', 'min_confidence'];

router.get('/', optionalAuth, async (req, res) => {
  try {
    const limit = Math.min(parseInt(req.query.limit) || 50, 200);
    const where = [];
    const params = [];
    if (req.query.status) { where.push('status = ?'); params.push(String(req.query.status).slice(0, 16)); }
    if (req.query.symbol) { where.push('symbol = ?'); params.push(String(req.query.symbol).slice(0, 32)); }
    if (req.query.direction) { where.push('direction = ?'); params.push(String(req.query.direction).slice(0, 8).toUpperCase()); }
    if (req.query.min_confidence) {
      const mc = Number(req.query.min_confidence);
      if (Number.isFinite(mc)) { where.push('confidence >= ?'); params.push(mc); }
    }
    const clause = where.length ? `WHERE ${where.join(' AND ')}` : '';
    const signalSelect = (withFeeFields) =>
      `SELECT signal_key, symbol, direction, confidence, score, pattern, regime,
              entry_price, stop_loss, take_profit, rr,
              ${withFeeFields ? 'net_rr, rr_fee_losing' : 'NULL AS net_rr, NULL AS rr_fee_losing'},
              thesis, status, pnl, created_at, resolved_at, seal, expires_at
       FROM signals ${clause}
       ORDER BY created_at DESC LIMIT ${limit}`;
    let rows;
    try {
      [rows] = await pool.execute(signalSelect(true), params);
    } catch (err) {
      // The after-fees fields are additive. During a rolling schema upgrade a
      // pre-existing database can serve before they exist, just as the writer
      // and analytics readers already allow. Preserve the stream and state the
      // fields as unread instead of turning one absent optional column into a
      // false claim that the bot is disconnected.
      if (!err || (err.code !== 'ER_BAD_FIELD_ERROR' && Number(err.errno) !== 1054)) throw err;
      [rows] = await pool.execute(signalSelect(false), params);
    }
    const member = signedIn(req);
    const hiddenFilter = HIDDEN_FILTERS.some((k) => req.query[k] !== undefined && req.query[k] !== '');
    const seen = member || !hiddenFilter ? rows : rows.filter(signalResolved);
    // The visitor's sample: the newest live calls overall, read with no
    // filter, so it is the same whatever this query asked for.
    let teased = null;
    if (!member) {
      const [recent] = await pool.execute(
        `SELECT signal_key, status, pnl, created_at FROM signals
         ORDER BY created_at DESC LIMIT ${TEASER_SCAN_ROWS}`);
      teased = teaserKeys(recent);
    }
    viewerCacheControl(res, 0);
    const out = seen.map((r) => signalFor(member, r, teased));
    // A member's rows carry the remembered smart-money line for their symbol
    // (lib/smart_money.js): a peek, never a lookup, so a feed of fifty rows
    // opens no lookups. A visitor's rows carry none: Nansen's data is shown
    // to members, not republished.
    if (member) await attachSmartMoneyLines(out);
    const body = { signals: out };
    if (!member) {
      const locked = out.filter((r) => r && r.locked === true).length;
      body.teaser = { shown: out.filter((r) => r && r.teaser === true).length, locked,
        of: TEASER_COUNT, join: JOIN_HREF };
    }
    res.json(body);
  } catch (err) {
    console.error('Signals fetch error:', err.stack || err.message);
    // "Fail soft — an empty stream is better than a dashboard error" was the
    // comment here, and it is the honesty rule stated backwards: `{signals:[]}`
    // renders as "No signals yet. They stream in as the engine scans the
    // market" — a confident claim that the engine has found nothing,
    // manufactured by a DB outage. /stats one screen down already returns 503
    // for exactly this reason. The dashboard's loader calls mustRead(), so the
    // panel paints an unreadable state the moment we stop lying to it.
    res.status(503).json({ error: 'signal_stream_unavailable' });
  }
});

// GET /api/signals/v21
// The v2.1 board for this viewer: `{state, v21}`.
//
// FOUR ANSWERS. `read` and `stale` carry the board (a stale one is still the
// reading of the close it names, and the page says which). `absent` is a 200
// with no board: the bot has pushed no reading, which is a fact. A reading
// this process could not read is a 503, never a board of blanks: the panel's
// loader calls mustRead() and paints the unreadable state.
router.get('/v21', optionalAuth, async (req, res) => {
  try {
    const reading = await V21.currentBoard(Date.now());
    if (reading.state === 'unreadable') return res.status(503).json({ error: 'v21_unavailable' });
    viewerCacheControl(res, 0);
    if (reading.state === 'absent') return res.json({ state: 'absent', v21: null });
    // Beside the board, never inside the bot's recipe: what the website's own
    // settings say the live execution bot may do differently (lib/v21_live_note.js).
    // And, while the 90m view is public, one line saying this is the previous
    // recipe (lib/v21_90m_flag.js). Off, the answer is the one it was.
    res.json(withPreviousRecipe(withLiveExecution({
      state: reading.state, v21: v21BoardFor(signedIn(req), reading.board),
    }), liveSince90));
  } catch (err) {
    console.error('v2.1 board error:', err && err.name ? err.name : 'Error');
    res.status(503).json({ error: 'v21_unavailable' });
  }
});

/** When the 90m recipe went live, from the 90m reading the bot pushed; null with none. */
function liveSince90() {
  const reading = Board90.current(Date.now());
  const labels = reading.board && reading.board.recipe && reading.board.recipe.labels;
  return labels && typeof labels.live_since === 'string' ? labels.live_since : null;
}

/** The remembered smart-money line on each row that has one: ONE read for the whole page. */
async function attachSmartMoneyLines(rows) {
  const { peekSmartMoneyMany, tickerOf } = require('../lib/smart_money');
  const shown = rows.filter((r) => r && typeof r === 'object' && r.locked !== true && r.symbol);
  if (!shown.length) return rows;
  const byTicker = await peekSmartMoneyMany(shown.map((r) => r.symbol));
  for (const r of shown) {
    const line = byTicker.get(tickerOf(r.symbol));
    if (line) r.smart_money = line;
  }
  return rows;
}

/**
 * The words a signal can carry, as the bot's outcome walk writes them. Read
 * off the dashboard's model rather than spelled here: the Arena's open route
 * refuses a call by the same model's reading, and a second list is a second
 * answer about which words exist.
 */
const SIGNAL_STATUSES = [...SignalStatus.PENDING, ...SignalStatus.TERMINAL];

/**
 * How many signals carry each word. A word this build does not know is
 * counted under `other` rather than dropped, and a read that fails answers
 * null, never a map of zeros: "no signal expired" and "nobody counted" are
 * different sentences.
 */
async function statusCounts() {
  try {
    const [rows] = await pool.execute(
      'SELECT status, COUNT(*) AS n FROM signals GROUP BY status');
    const out = { other: 0 };
    for (const w of SIGNAL_STATUSES) out[w] = 0;
    for (const row of rows || []) {
      const w = String(row.status || 'NEW').toUpperCase();
      const n = parseInt(row.n || 0) || 0;
      if (Object.prototype.hasOwnProperty.call(out, w) && w !== 'other') out[w] += n;
      else out.other += n;
    }
    return out;
  } catch (e) {
    console.error('Signal status counts unreadable:', e.message);
    return null;
  }
}

// GET /api/signals/stats - aggregate signal performance (resolved signals only).
router.get('/stats', async (req, res) => {
  try {
    // `losses: resolved - wins` filed every break-even signal as a defeat:
    // the WHERE already excludes unresolved rows, so the leftover after wins
    // is losses PLUS pnl = 0.00, which is a real outcome and not a loss.
    // Counted here instead, so wins + losses + flat === resolved.
    const [rows] = await pool.execute(
      `SELECT COUNT(*) AS resolved,
              SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS wins,
              SUM(CASE WHEN pnl < 0 THEN 1 ELSE 0 END) AS losses,
              SUM(pnl) AS net_r
       FROM signals WHERE pnl IS NOT NULL`
    );
    const r = rows[0] || {};
    const resolved = parseInt(r.resolved || 0);
    const wins = parseInt(r.wins || 0);
    const losses = parseInt(r.losses || 0);
    // A signal's `pnl` is the R its own levels realized, written by the bot's
    // outcome walk (bot/core/signal_outcomes.py): +reward/risk at the target,
    // -1 at the stop. A signal is a call, not a position, so it has no size
    // and no dollar figure, and a mean R is a ratio §4 allows on this
    // unauthenticated route. It is GROSS: nothing can charge fees to a call.
    const netR = Number(r.net_r);
    // Every word a signal can end in, counted. The win rate is over TARGET
    // and STOP alone, and an expired entry, an ambiguous bar or a call with
    // no exit in a week is none of those: dropped silently, they would make
    // the resolved rows read as the whole record.
    const byStatus = await statusCounts();
    res.json({
      resolved,
      wins,
      losses,
      flat: Math.max(0, resolved - wins - losses),
      // null over an empty set, never 0. "0% of nothing" and "0% of forty"
      // are different sentences and the dashboard prints them identically.
      win_rate: resolved > 0 ? Math.round((wins / resolved) * 1000) / 10 : null,
      avg_r: resolved > 0 && Number.isFinite(netR) ? Math.round((netR / resolved) * 100) / 100 : null,
      r_basis: 'gross',
      // Every resolved row. /analytics publishes a mean R too, over a window;
      // each says which rows it covers.
      coverage: { basis: 'all_resolved', rows: resolved },
      by_status: byStatus,
    });
  } catch (err) {
    console.error('Signal stats error:', err.stack || err.message);
    // A database failure is not a record of zero signals. This returned
    // HTTP 200 with `{resolved:0, wins:0, losses:0, win_rate:0, net_pnl:0}`,
    // so the panel's `mustRead` passed and it rendered "No resolved signals
    // yet — outcomes appear once signals hit target or stop": a confident
    // claim about the signal record, manufactured by an outage. 503 is the
    // honest answer; the caller paints an error state.
    res.status(503).json({ error: 'signal_stats_unavailable' });
  }
});

// GET /api/signals/analytics - win rate and realized R (net_r, mean_r) broken
// down by pattern, symbol, direction and confidence bucket, and by the setup
// cell (signal_type × regime × timeframe × source × direction). Resolved
// signals only. Aggregation runs in-process over a bounded window so it
// behaves the same on MySQL and the in-memory mock. The mock projects this
// SELECT: a dimension the query does not name never reaches a cell.
// The window /analytics reads: the newest resolved signals. /stats reads
// every resolved row, and both publish a mean R under the same `r_basis`
// (#510 named this one "the same way /stats rounds avg_r"). Past this many
// rows the two answer differently about one quantity, so this route says
// which rows it covers, the way the public track record does.
const ANALYTICS_WINDOW = 2000;

async function analyticsCoverage(rowsRead) {
  // How many resolved signals there are in all. Unread is not "all of them":
  // `complete` is then null, not true.
  let total = null;
  try {
    const [r] = await pool.execute('SELECT COUNT(*) AS resolved FROM signals WHERE pnl IS NOT NULL');
    // A number, a bigint or a digit string (a driver's BIGINT) is a count.
    // `Number(null)` is 0, so a NULL is read as nothing, never as zero.
    const v = r && r[0] ? r[0].resolved : undefined;
    const n = (typeof v === 'number' || typeof v === 'bigint'
      || (typeof v === 'string' && /^\d+$/.test(v))) ? Number(v) : NaN;
    total = Number.isInteger(n) && n >= 0 ? n : null;
  } catch (err) {
    console.error('Signal analytics coverage:', err && err.name ? err.name : 'Error');
  }
  const complete = total === null ? null : rowsRead >= total;
  let note;
  if (total === null) {
    note = `Covers the newest ${rowsRead} resolved signals, at most ${ANALYTICS_WINDOW}. `
      + 'How many resolved signals there are in all could not be read.';
  } else if (complete) {
    note = `Covers every resolved signal (${rowsRead}).`;
  } else {
    note = `Covers the newest ${rowsRead} of ${total} resolved signals. `
      + `/api/signals/stats covers all ${total}.`;
  }
  return { basis: 'newest_resolved', rows: rowsRead, window: ANALYTICS_WINDOW,
           resolved_total: total, complete, note };
}

router.get('/analytics', async (req, res) => {
  try {
    let rows;
    try {
      [rows] = await pool.execute(
        `SELECT symbol, direction, confidence, pattern, regime, signal_type,
                timeframe, source, pnl
         FROM signals WHERE pnl IS NOT NULL
         ORDER BY resolved_at DESC LIMIT ${ANALYTICS_WINDOW}`
      );
    } catch (err) {
      // The setup-cell dimensions are additive and exploratory. During a
      // rolling schema upgrade the long-standing analytics must remain
      // readable even if those optional columns are not present yet.
      if (!err || (err.code !== 'ER_BAD_FIELD_ERROR' && Number(err.errno) !== 1054)) throw err;
      [rows] = await pool.execute(
        `SELECT symbol, direction, confidence, pattern, regime, pnl
         FROM signals WHERE pnl IS NOT NULL
         ORDER BY resolved_at DESC LIMIT ${ANALYTICS_WINDOW}`
      );
    }
    // The column is realized R. computeAnalytics names the sum `net_r` and
    // the mean `mean_r` (null when nothing resolved). publicAnalytics keeps
    // those ratios and drops a dollar-named key if one is ever added beside
    // them. This surface is anonymous.
    // Registrations are the committed records, not a field on the signal
    // row. None of those records names a cell today, so every cell stays
    // exploratory. An unreadable record is no registration, not a 503:
    // the scoreboard's measurements do not depend on it.
    // The calibration chart is the curve already saved, not a second fit.
    // A curve that cannot be read is omitted from the claim: the
    // scoreboard's own rows still return.
    const analytics = computeAnalytics(rows, {
      registrations: loadCellRegistrations(),
    });
    analytics.coverage = await analyticsCoverage(rows.length);
    try {
      analytics.calibration = readCalibrationCurve();
    } catch (err) {
      console.error('calibration curve:', err && err.name ? err.name : 'Error');
      analytics.calibration = unavailableReading();
    }
    res.json(publicAnalytics(analytics));
  } catch (err) {
    console.error('Signal analytics error:', err.stack || err.message);
    // The deleted EMPTY_ANALYTICS was `{resolved:0, wins:0, losses:0,
    // win_rate:0, net_pnl:0}` served as HTTP 200 — an outage rendering as a
    // measured 0% win rate over a measured zero signals. Every group panel
    // downstream read it as data. 503; the caller paints the error.
    res.status(503).json({ error: 'signal_analytics_unavailable' });
  }
});

module.exports = router;
module.exports.SIGNAL_STATUSES = SIGNAL_STATUSES;

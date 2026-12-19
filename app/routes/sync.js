/**
 * Bot -> Website data sync endpoint.
 * The Telegram bot calls this to push real portfolio & trade data.
 * Authenticated via a shared secret (BOT_SYNC_SECRET).
 */

const express = require('express');
const crypto = require('crypto');
const { pool, withTransaction } = require('../db');
// LAZY on purpose. `require('../auth')` at module load makes this file fatally
// depend on the WEB session secret — auth.js exits the process when JWT_SECRET
// is unset — and sync.js is the BOT channel, authenticated by BOT_SYNC_SECRET.
// The eager version broke test/status_scan_rehydrate.test.js, which exercises
// scan rehydration and has no business needing a JWT secret. Node caches the
// require, so this costs one map lookup per request and keeps the coupling
// where it belongs: on the one route that actually reads a web session.
const optionalAuth = (req, res, next) => require('../auth').optionalAuth(req, res, next);
const { scrub, DOLLAR_KEY } = require('../lib/flight');
const { publicFeedEvent } = require('../lib/public_feed');
const { publicScanCalls } = require('../lib/scan_public');
const { signedIn, scanCallsFor, feedEventFor, viewerCacheControl } = require('../lib/signal_access');
const V21 = require('../lib/v21_signals');
const V21_90M = require('../lib/v21_90m_board');
const { isOperator } = require('../lib/operator_view');
const { readLiveMode, modeWord } = require('../lib/live_mode');
const { winStats, realizedTotal, aggregateStats } = require('../public/js/trade-stats');
const { broadcast } = require('./stream');
const recordEpoch = require('../lib/record_epoch');
const { recordEquityReading, readRecordSource, isStaleSource, recordSourceChanged } =
  require('../lib/bot_record');

/**
 * The summary anyone but the OPERATOR may see: the same object with every
 * dollar amount removed, via the SAME scrubber the public flight feed uses.
 * Reusing it rather than hand-listing keys is the point — a field added to the
 * summary later is redacted by default instead of needing someone to remember.
 *
 * `operator`, not `req.user`: registration is open, so "signed in" handed any
 * free signup the operator's equity and net P&L (`lib/operator_view.js`).
 */
function summaryFor(operator, summary) {
  if (!summary) return summary;
  return operator === true ? summary : { ...scrub(summary), disclosure: 'Public view — '
    + 'counts and rates only, no dollar amounts. The operator\'s equity and P&L '
    + 'are shown to the operator only.' };
}

const { isVenue } = require('../lib/venues');
const accountMail = require('../lib/account_mail');
const planFeatures = require('../lib/plan_features');

/**
 * The venue a synced trade happened on, or the default.
 *
 * VALIDATED, not trusted. This is the bot-secret channel, so the sender is
 * authenticated — but the value lands in a NOT NULL column that group-bys and
 * a public payload read, and an unrecognised string would show up on the
 * dashboard as a venue that does not exist. `isVenue` is the same check the
 * credential route uses, so the two cannot disagree about what a venue is.
 *
 * An older bot sends no venue at all. That is not "unknown" — every trade it
 * has ever placed went to Bitget — so the default is a back-fill of a fact and
 * the column stays NOT NULL.
 */
function venueOf(t) {
  const v = String((t && t.venue) || '').toLowerCase().trim();
  return isVenue(v) ? v : 'bitget';
}

/**
 * Which book a synced trade was on: 'paper', 'live', or null.
 *
 * Three values, like the column. The bot sends the word when its record
 * carries the flag (`website_sync._book_of`), and nothing when it does not.
 * Nothing, and anything that is not one of the two words, is stored as NULL:
 * "the bot did not say", which the share card renders as no chip at all.
 * There is no default to back-fill here — the agent's record has carried
 * both books — so a guess would put PAPER on a real-money card or LIVE on a
 * practice one.
 */
function bookOf(t) {
  const b = String((t && t.book) || '').toLowerCase().trim();
  return b === 'paper' || b === 'live' ? b : null;
}

const router = express.Router();

// Best-effort nudge to connected dashboards -- never let a broadcast issue
// affect the actual sync response (the bot's write already succeeded).
function nudge(type, data, opts) {
  try { broadcast(type, data, opts); } catch (e) { /* non-fatal */ }
}

// Dedupe key for the most recently notified closed trade. The full-replace
// POST / sync fires on every portfolio sync, not just on a fresh close, so
// without this a "trade" SSE event (and therefore a browser notification)
// would re-fire for the same already-seen close every time the bot re-syncs.
let lastNotifiedClose = null;

// CRITICAL: No fallback secret. Refuse to serve sync if unset.
const SYNC_SECRET = process.env.BOT_SYNC_SECRET;
if (!SYNC_SECRET || SYNC_SECRET.length < 32) {
  console.error('WARNING: BOT_SYNC_SECRET must be set (>=32 chars) for sync endpoints to work.');
  console.error('Generate one: node -e "console.log(require(\'crypto\').randomBytes(48).toString(\'hex\'))"');
  // Don't crash the server — sync routes will just reject all requests
}

// Authorized bot user ID: only this user's data can be written via sync.
// In a single-operator deployment, the bot always syncs as user 1.
const AUTHORIZED_BOT_USER_ID = parseInt(process.env.BOT_USER_ID) || 1;

// -- In-memory stores (persist within same cold start) --
let latestScan = null;
// Whether this process has READ the saved scan row (found one or found none)
// or written its own over it. Until then `latestScan` may hold only what
// arrived in memory while the row could not be read (a heartbeat, a cycle
// summary), which is not the saved scan, and `getLatestScan` tries again.
// Testing `latestScan` for that made one heartbeat during a failed read
// mask the saved scan for the life of the process: the cards stayed off the
// dashboard after the database recovered, and the next cycle summary
// replaced the row without them.
let savedScanRead = false;
// Said once per process: a heartbeat that found no saved scan to stamp.
let heartbeatUnstoredSaid = false;
let latestPortfolio = null; // { equity, open_count, net_pnl, total_trades, win_rate, updated_at }
// Guardian Flight Recorder: recent joined decision records + engine-verified
// chain status. { records: [...], chain: {ok,length,tip_hash,problems}, updated_at }
let latestFlight = null;

// The deep-scan pattern block only rides /deepscan syncs; a regular /scan (or
// the autonomous cycle's empty push) must NOT wipe the last readout. We carry
// the previous block forward until a fresh one arrives or it ages past this TTL.
const DEEPSCAN_TTL_MS = 6 * 60 * 60 * 1000; // 6h

/**
 * GET /api/bot/sync/scan
 *
 * DOLLARS ARE AUTHENTICATED — the same rule, and the same mechanism, as
 * /portfolio-summary below.
 *
 * This used to say "no auth required — data is public market info". Most of
 * the payload is: regime, symbols, entry cards, macro, the deep-scan block.
 * But the handler returns `{...incoming}`, a verbatim echo of whatever the bot
 * posted, and `_build_scan_payload`'s `circuit_breaker` section carries
 * `equity` — the operator's live account balance — and `net_pnl`, cumulative
 * dollar P&L.
 *
 * So the redaction /portfolio-summary was given was reachable around: the same
 * two numbers, from the same source object, served unauthenticated under a
 * different key. `curl /api/bot/sync/scan | jq .scan.circuit_breaker.equity`
 * needed no session at all.
 *
 * The echo is the deeper half. An endpoint that republishes an ingested blob
 * cannot be audited by reading it, because its shape is defined in another
 * repo and changes without review here. So the top level also drops anything
 * `DOLLAR_KEY` names — a no-op against today's keys (regime, symbols,
 * entry_cards, key_call, features, macro, deepscan, timestamp), and the point
 * is precisely that: a money field the engine adds later is redacted by
 * default rather than leaking until somebody remembers.
 *
 * WHY NOT `scrub(scan)` WHOLESALE. It was written that way first. `DOLLAR_KEY`
 * matches /usd/i against the KEY, and `symbols` is keyed by TICKER — so it
 * deleted BTCUSDT, ETHUSDT and every other pair, which is the entire market
 * payload. `deepscan.test.js` caught it. The rule is built for field names and
 * cannot be pointed at a map whose keys are instruments.
 *
 * It also blanks `$` inside free text, which would have turned `key_call`'s
 * "BTC RSI: 52 | Price: $63,500.00" into "Price: ⋯" — a public market fact
 * redacted only for sharing a format with an account figure. `key_call` is
 * built from bias, ticker names, BTC RSI/price and a timestamp; it carries no
 * account figure, so it is left whole.
 *
 * NOT A GATE. `optionalAuth` never 401s. Anonymous readers keep the scan and
 * the connection chip keeps working — the standing test that /scan must stay
 * reachable is honoured, because breaking the panel was never the fix.
 */
// A key naming a position's SIZE. The scrub drops every key naming an
// amount (`notional`, `margin`, `unrealized_pnl`), and each position row kept
// `contracts` beside `entry_price` and `leverage`: contracts x entry is the
// notional and notional / leverage the margin, so the two figures the scrub
// dropped were one multiplication away, to the cent. The entry, the side and
// the leverage stay; they say nothing about the account's size on their own.
// `quantity` and `qty` are the executor's and the Guardian's names for the
// same field, so a row built from either is covered by default. Unanchored,
// as `DOLLAR_KEY` is, because the executor spells a size a dozen more ways
// (`filled_qty`, `remaining_qty`, `closed_qty`) and a row that carries one
// tomorrow should lose it without anybody editing this line.
const POSITION_SIZE_KEY = /(contracts|quantity|qty)/;

function dropSizes(value) {
  if (Array.isArray(value)) return value.map(dropSizes);
  if (!value || typeof value !== 'object') return value;
  const out = {};
  for (const k of Object.keys(value)) {
    if (POSITION_SIZE_KEY.test(k)) continue;
    out[k] = dropSizes(value[k]);
  }
  return out;
}

function scanFor(operator, scan) {
  // `=== true`: a request object passed here by habit is truthy, and would
  // have served the raw payload. Only the operator check's own answer opens it.
  if (!scan || operator === true) return scan;
  const out = {};
  for (const k of Object.keys(scan)) {
    if (DOLLAR_KEY.test(k)) continue;
    out[k] = scan[k];
  }
  // The one section that is an ACCOUNT read rather than a market read.
  if (scan.circuit_breaker) out.circuit_breaker = dropSizes(scrub(scan.circuit_breaker));
  // The two lists of calls: a setup card and a deep-scan hit are each sent
  // as their listed fields (lib/scan_public.js). The rule above reads the top
  // level only, and a card's `margin` rode under it.
  const calls = publicScanCalls(out);
  if ('entry_cards' in calls) out.entry_cards = calls.entry_cards;
  if ('deepscan' in calls) out.deepscan = calls.deepscan;
  out.disclosure = 'Public view — market data, counts and rates. Account '
    + 'equity, dollar P&L and position sizes are shown to the operator only.';
  return out;
}

router.get('/scan', optionalAuth, async (req, res) => {
  const operator = await isOperator(req);
  await getLatestScan();
  if (latestScan) {
    // Two questions, two readings: the operator's account figures
    // (`scanFor`), and the engine's calls, which are any member's
    // (`scanCallsFor`). The answer depends on the viewer, so no shared cache
    // may keep it.
    //
    // And a third, first: the v2.1 block is never echoed as it was pushed.
    // `scanWithBoard` replaces it with the board lib/v21_signals.js makes
    // from it (or leaves it out) and says which of its four states it is in.
    viewerCacheControl(res, 0);
    const held = V21.scanWithBoard(latestScan, savedScanRead, Date.now());
    return res.json({ scan: scanCallsFor(signedIn(req), scanFor(operator, held)) });
  }
  // A saved scan this process could not read is not "no scan yet". It is
  // answered with a code, not a sentence: the dashboard's panels read this door
  // strictly, and a 503 that carries no code is the one the panel model reads
  // as "this site is not connected to the trading bot" (js/panel-error-model.js).
  if (!savedScanRead) {
    return res.status(503).json({ error: 'saved_scan_unreadable' });
  }
  return res.json({ scan: null, message: 'No scan data yet. Run /scan in Telegram.' });
});

/**
 * GET /api/bot/sync/portfolio-summary
 *
 * DOLLARS ARE AUTHENTICATED. This used to say "no auth required — shows synced
 * data", which describes where the numbers came from, not whether they are safe
 * to publish. The payload carries `equity` — the operator's account balance —
 * and `net_pnl`, cumulative dollar P&L; the DB fallback below reads
 * `equity_snapshots` and `SUM(pnl) FROM trades` with no user scoping at all.
 * Both routes above `router.use(botAuth)` (line ~160), so neither ever saw it.
 *
 * That is the §4 line this repo draws everywhere else: `sanitizeRecord`'s
 * dollar-key list names `equity` explicitly, public_flight.js "strips every
 * dollar figure", /api/guardian/incidents promises "percent/flags only", and
 * public_letter.js publishes equity as a PERCENT change. One endpoint served
 * the raw figure, and nothing in app/ or bot/ calls it — so it was exposure
 * with no consumer.
 *
 * Kept reachable and redacted rather than moved below botAuth, because "no
 * caller in this repo" is not "no caller": an external dashboard could be
 * reading it, and a 401 would break it silently where a redaction degrades it
 * honestly. Anonymous callers get the counts and rates — open positions, total
 * trades, win rate, mode — which is what a summary is for.
 */
router.get('/portfolio-summary', optionalAuth, async (req, res) => {
  const operator = await isOperator(req);
  // Return cached in-memory summary if available
  if (latestPortfolio) {
    return res.json({ portfolio: summaryFor(operator, latestPortfolio) });
  }
  // Try to build from persisted scan data (circuit_breaker has live exchange data)
  await getLatestScan();
  const cb = latestScan?.circuit_breaker;
  if (cb && (cb.equity != null || cb.total_trades != null || cb.live_unavailable)) {
    latestPortfolio = {
      // Preserve null when the bot flagged the live account UNAVAILABLE — never
      // coerce it to 0 or a paper baseline (the dashboard renders "—" +
      // "live account unavailable" instead of a fake balance).
      // `|| 0` HERE, `?? null` ON THE THREE LINES BELOW, in the same object.
      // The guard admits `cb` whenever `total_trades` is readable, so a payload
      // with trades and no equity reading reaches this line with
      // `live_unavailable` false — and published $0.00 as the account balance,
      // the one figure the comment above swears never to coerce. Same rule,
      // same object, one line short of applied.
      // `open_count` was left as `|| 0` here under a comment saying the producer
      // "only ever raises it from a real read". It did not: a positions fetch
      // that failed, and every scan whose venue readout failed or was skipped,
      // sent 0 for a book nobody had looked at. The producer sends null for
      // those now, and `?? null` keeps it null; a counted 0 still arrives as 0.
      equity: cb.live_unavailable ? null : (cb.equity ?? null),
      open_count: cb.open_count ?? null,
      // The equity null was honoured here and the two figures beside it were
      // not — `?? null` rather than `|| 0`, so a bot that says "we could not
      // price this record" is not overruled by the ingest. `|| 0` also ate a
      // genuine 0.0, which is a real break-even and a real 0% win rate.
      net_pnl: cb.net_pnl ?? null,
      total_trades: cb.total_trades ?? null,
      win_rate: cb.win_rate ?? null,
      record_unreadable: !!cb.record_unreadable,
      // Three-valued through lib/live_mode: a payload with no live_mode
      // in it is not PAPER, it is unread. Same reading as the operator path.
      mode: modeWord(readLiveMode(cb)),
      live_unavailable: !!cb.live_unavailable,
      updated_at: latestScan.received_at || latestScan.timestamp || new Date().toISOString()
    };
    return res.json({ portfolio: summaryFor(operator, latestPortfolio) });
  }
  // Final fallback: read from DB. The OPERATOR's rows: this is the agent's
  // summary, and unscoped it answered the newest snapshot of whichever account
  // wrote last beside a P&L summed across every account -- then cached that
  // as `latestPortfolio` for every later reader.
  try {
    const [snapRows] = await pool.execute(
      'SELECT equity, snapshot_at FROM equity_snapshots WHERE user_id = ? '
      + 'ORDER BY snapshot_at DESC, id DESC LIMIT 1', [AUTHORIZED_BOT_USER_ID]
    );
    // `trades.pnl` is `DECIMAL(14,2)` — NULLABLE — so a CLOSED row with no
    // recorded P&L is reachable, and the previous three queries handled it
    // twice wrongly: `COALESCE(SUM(pnl),0)` printed an unpriceable book as a
    // measured $0.00, and `wins / COUNT(*)` put unpriced rows in the
    // denominator only, so each one pushed the win rate DOWN. Count the
    // priced rows explicitly and let them be the denominator.
    const [tradeRows] = await pool.execute(
      "SELECT COUNT(*) AS total, " +
      "SUM(CASE WHEN pnl IS NOT NULL THEN 1 ELSE 0 END) AS scored, " +
      "SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS wins, " +
      "SUM(pnl) AS net_pnl " +
      "FROM trades WHERE status = 'CLOSED' AND user_id = ?", [AUTHORIZED_BOT_USER_ID]
    );
    const [openRows] = await pool.execute(
      "SELECT COUNT(*) as open_count FROM trades WHERE status = 'OPEN' AND user_id = ?",
      [AUTHORIZED_BOT_USER_ID]
    );
    const closed = aggregateStats(tradeRows[0]);
    // No invented balances: with no snapshot and no trades there is simply no
    // portfolio yet — the UI renders a real empty state, not a phantom number.
    if (snapRows.length === 0 && closed.total === 0) {
      return res.json({ portfolio: null });
    }
    const equity = snapRows.length > 0 ? parseFloat(snapRows[0].equity) : null;
    const openCount = openRows[0]?.open_count || 0;

    latestPortfolio = {
      equity, open_count: openCount, net_pnl: closed.net_pnl,
      total_trades: closed.total, win_rate: closed.win_rate,
      scored_trades: closed.scored, unpriced_trades: closed.unpriced,
      updated_at: snapRows[0]?.snapshot_at || new Date().toISOString()
    };
    res.json({ portfolio: summaryFor(operator, latestPortfolio) });
  } catch (err) {
    // This was a bare `res.json({ portfolio: null })` with no logging —
    // byte-identical to the genuine cold-start empty state twelve lines up,
    // which is the one thing it must never be confused with. A DB outage
    // rendered as "no portfolio yet", and left no trace to find it by: every
    // other catch in this file logs err.stack, this one swallowed.
    console.error('Portfolio summary error:', err.stack || err.message);
    res.status(503).json({ error: 'portfolio_summary_unavailable' });
  }
});

// Auth middleware for bot sync — constant-time comparison
function botAuth(req, res, next) {
  if (!SYNC_SECRET) {
    return res.status(503).json({ error: 'Sync not configured (BOT_SYNC_SECRET unset)' });
  }
  const secret = req.headers['x-bot-secret'];
  const a = Buffer.from(secret || '');
  const b = Buffer.from(SYNC_SECRET);
  // timingSafeEqual THROWS on unequal-length buffers — length-check first so a
  // wrong-length secret returns a clean 403 instead of crashing to a 500.
  if (a.length !== b.length || !crypto.timingSafeEqual(a, b)) {
    return res.status(403).json({ error: 'Invalid bot secret' });
  }
  next();
}

router.use(botAuth);

/**
 * The account a bot push NAMES, when it names one other than the operator's.
 *
 * `/` and `/trade-event` write the OPERATOR's rows -- the agent's record, the
 * one the public track record and the portfolio summary publish -- and the id
 * is server-enforced. That enforcement IGNORED the id a payload carried
 * rather than refusing it, so a push that was about somebody else was applied
 * to the agent's record anyway. Driven: the bot's /link sent
 * `{user_id: 77, equity: 10000, positions: [], closed_trades: []}` for a
 * freshly linked user, and this route deleted the operator's three closes and
 * whole equity curve and stamped $10,000 as the agent's equity.
 *
 * A payload naming NO account is the agent's record: the bot sends none for
 * it and leaves the operator's id to this file. One naming the operator, as a
 * number or a numeric string, is accepted too: older bot builds named `1` for
 * the agent's own push, which is this file's default operator id. A
 * deployment that set BOT_USER_ID to another id refuses those older pushes
 * until the bot is redeployed, which is the safe direction. Anything else --
 * another id, `true`, an object -- is not the operator, and is refused.
 */
function namesAnotherAccount(body) {
  const named = body ? body.user_id : undefined;
  if (named === undefined || named === null) return null;
  const numeric = typeof named === 'number' || typeof named === 'string';
  return numeric && Number(named) === AUTHORIZED_BOT_USER_ID ? null : String(named);
}

function refuseAnotherAccount(req, res) {
  const named = namesAnotherAccount(req.body);
  if (named === null) return false;
  console.warn(`Bot sync refused: the payload names account ${JSON.stringify(named.slice(0, 40))}, and this `
    + 'route writes only the agent\'s record. Nothing was written.');
  res.status(409).json({ ok: false, error: 'not_the_agent_record' });
  return true;
}

/**
 * The `record_source` a push names, or null when it names none; `undefined`
 * when the push was refused and answered here (lib/bot_record.js).
 *
 * 400 for a source that is not a string of 1 to 40 characters. 409
 * `stale_source` when BOT_RECORD_SOURCE is set and the push names another
 * source or none: a bot still reading an old account must not rewrite the
 * record of the one this site is pinned to. Nothing is written either way.
 */
function recordSourceOrRefuse(req, res) {
  const named = readRecordSource(req.body);
  if (named.invalid) {
    res.status(400).json({ ok: false, error: 'invalid_record_source' });
    return undefined;
  }
  if (isStaleSource(named.source)) {
    console.warn('Bot sync refused: the payload does not name the record source this site is '
      + 'pinned to (BOT_RECORD_SOURCE). Nothing was written.');
    res.status(409).json({ ok: false, error: 'stale_source' });
    return undefined;
  }
  return named.source;
}

/**
 * POST /api/bot/sync
 * Body: {
 *   equity: number,
 *   positions: [{ symbol, direction, entry_price, size_usd, fees, pattern, stop_loss, take_profit, opened_at, venue?, book? }],
 *   closed_trades: [{ symbol, direction, entry_price, exit_price, size_usd, pnl, fees, pattern, opened_at, closed_at, venue?, book? }],
 *   record_source?: string (1 to 40 chars), record_reset?: true
 * }
 *
 * `book` is 'paper' or 'live' when the bot's record says, absent otherwise
 * (`bookOf`); `venue` defaults when absent (`venueOf`).
 *
 * Replaces the agent's record: the authorized bot user's trades. That id is
 * server-enforced, and a payload naming any OTHER account is refused
 * (`refuseAnotherAccount`), never applied to the agent's rows.
 *
 * The equity curve is NOT replaced: a reading above zero is appended
 * (`recordEquityReading`). `record_source` is stored on every row written and
 * checked against BOT_RECORD_SOURCE (`recordSourceOrRefuse`); `record_reset`
 * clears the curve only on the sync whose source differs from the rows it
 * replaces.
 */
router.post('/', async (req, res) => {
  try {
    if (refuseAnotherAccount(req, res)) return;
    const source = recordSourceOrRefuse(req, res);
    if (source === undefined) return;
    const user_id = AUTHORIZED_BOT_USER_ID; // Server-enforced; a payload naming another account is refused above
    const { equity, positions, closed_trades, record_reset } = req.body;
    // Truthful equity: the bot sends a real number, or null/absent when the
    // LIVE balance can't be read (bot-side resolve_display_equity ->
    // (None,"unavailable")). NEVER coerce that to 0 or a paper baseline — a
    // fake number under a LIVE header is exactly the bug we're killing.
    const eq = Number.isFinite(equity) ? Number(equity) : null;

    // ATOMIC, because the alternative destroyed the account's history.
    //
    // This ran the DELETE below under autocommit and then replaced the rows
    // with a loop of individual INSERTs. Any throw in that loop — a malformed
    // row from the bot, a dropped connection, a deadlock — left the DELETE
    // committed and every trade and equity snapshot for this user gone,
    // permanently, behind a response that said only "Sync failed". On a
    // Restart=always bot syncing on a schedule, one persistently bad row would
    // destroy the history on every attempt and never restore it.
    //
    // `withTransaction` throws rather than silently running without one, so a
    // backend that cannot do transactions fails loudly here instead of
    // quietly reproducing the bug this comment describes.
    const wrote = await withTransaction(async (conn) => {
    // The one-time cutover from an old account: the curve is cleared only
    // when the flag is `true` AND the rows about to be replaced carry another
    // source. A bot that keeps sending the flag clears nothing after that.
    let reset = false;
    if (record_reset === true) {
      const [prior] = await conn.execute(
        'SELECT DISTINCT source FROM trades WHERE user_id = ?', [user_id]);
      reset = recordSourceChanged(prior.map((r) => r.source), source);
    }
    if (reset) {
      await conn.execute('DELETE FROM equity_snapshots WHERE user_id = ?', [user_id]);
    }
    // Clear existing trades for this user. Their equity snapshots stay: this
    // deleted the whole curve on every sync that carried a reading, so the
    // record never held two points.
    await conn.execute('DELETE FROM trades WHERE user_id = ?', [user_id]);

    // Insert closed trades
    if (closed_trades && closed_trades.length > 0) {
      for (const t of closed_trades) {
        await conn.execute(
          `INSERT INTO trades (user_id, symbol, direction, entry_price, exit_price, size_usd, pnl, fees, status, pattern, opened_at, closed_at, venue, book, source)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'CLOSED', ?, ?, ?, ?, ?, ?)`,
          [user_id, t.symbol, t.direction, t.entry_price, t.exit_price,
           t.size_usd, t.pnl, t.fees || 0, t.pattern || null,
           t.opened_at ? new Date(t.opened_at) : new Date(),
           t.closed_at ? new Date(t.closed_at) : new Date(),
           venueOf(t), bookOf(t), source]
        );
      }
    }

    // Insert open positions
    if (positions && positions.length > 0) {
      for (const p of positions) {
        await conn.execute(
          `INSERT INTO trades (user_id, symbol, direction, entry_price, size_usd, fees, status, pattern, stop_loss, take_profit, opened_at, venue, book, source)
           VALUES (?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, ?)`,
          [user_id, p.symbol, p.direction, p.entry_price,
           p.size_usd, p.fees || 0, p.pattern || null,
           p.stop_loss || null, p.take_profit || null,
           p.opened_at ? new Date(p.opened_at) : new Date(),
           venueOf(p), bookOf(p), source]
        );
      }
    }

    // Append the reading to the curve: above zero only, a repeat skipped,
    // old readings thinned, all inside this transaction (lib/bot_record.js).
    const snapshot = await recordEquityReading(conn, user_id, eq);
    return { snapshot, reset };
    });   // ── end withTransaction: every write above lands, or none does ──
    // After the commit, never before: a read between a bump and the commit
    // would copy the old rows under the new count and keep them five minutes.
    recordEpoch.bump();

    // In-memory state is updated only AFTER the commit. Stamping it before
    // would leave `latestPortfolio` describing rows a rollback then discarded
    // — the API reporting a sync the database does not have.
    // Update in-memory portfolio summary
    const closedCount = (closed_trades || []).length;
    const openCount = (positions || []).length;
    // `parseFloat(t.pnl) || 0` summed every unpriced close as a break-even and
    // `wins / closedCount` scored it as a loss — the two banned shapes from
    // CLAUDE.md's table, on the same two lines. Same reader as the GET path
    // above and as bot/utils/win_rate.py, so the three cannot disagree.
    const ws = winStats(closed_trades);
    latestPortfolio = {
      equity: eq, open_count: openCount,
      net_pnl: realizedTotal(closed_trades),
      total_trades: closedCount,
      win_rate: ws.rate === null ? null : ws.rate * 100,
      scored_trades: ws.scored, unpriced_trades: ws.unscored,
      updated_at: new Date().toISOString()
    };

    // Notify about a genuinely NEW closed trade, deduped against the last one
    // we already surfaced (this endpoint replaces the whole trade list on
    // every sync, not just when a fresh close happens).
    const lastClosed = (closed_trades && closed_trades.length) ? closed_trades[closed_trades.length - 1] : null;
    if (lastClosed) {
      const key = `${lastClosed.symbol}|${lastClosed.closed_at}|${lastClosed.pnl}`;
      if (key !== lastNotifiedClose) {
        lastNotifiedClose = key;
        // No P&L on the nudge: /api/stream is mounted with no auth, and a
        // dollar figure on it reached every anonymous listener on every close.
        // The page only toasts; the figures are read through the gated routes.
        nudge('trade', { symbol: lastClosed.symbol, direction: lastClosed.direction });
      }
    }
    nudge('portfolio');
    // `snapshot`: whether this reading joined the curve. `record_reset`:
    // whether the curve was cleared, so a cutover can see that it happened.
    res.json({ ok: true, synced: { closed: closedCount, open: openCount, equity: eq,
      snapshot: wrote.snapshot, record_reset: wrote.reset } });
  } catch (err) {
    console.error('Sync error:', err.stack || err.message);
    res.status(500).json({ error: 'Sync failed' });
  }
});

/**
 * POST /api/bot/trade-event
 * Called by the bot when a single trade opens or closes.
 * Body: { event: "open"|"close", trade: {...}, equity, record_source? }
 *
 * `record_source` and `equity` are read as `/` reads them: the source is
 * stored on the row and refused when it is not the pinned one, and the
 * reading is appended to the curve. This route never clears the curve.
 */
// Event ids seen recently, so a RETRY of a delivery whose response was lost
// does not append a second trade. This endpoint inserts unconditionally: a
// replayed `open` would create a phantom position, and a replayed `close`
// would delete another OPEN row and fabricate a closed trade to sit beside
// it -- corrupting the P&L history with a trade that never happened. Until
// this guard existed the bot could not retry a trade sync at all, so a single
// 503 dropped the event permanently.
//
// Deliberately in-process and bounded. It covers the RETRY WINDOW -- seconds,
// per _RETRY_BACKOFF on the bot side -- not a cross-restart replay, and it is
// per-container. That is the honest scope: it makes retrying safe, and it is
// not a durable idempotency ledger. A restart between the original and its
// retry can still double-insert; that window is milliseconds wide and is the
// price of not adding a schema migration to a hot path.
const SEEN_EVENTS = new Map();          // event_id -> ms timestamp
const SEEN_EVENT_TTL_MS = 10 * 60 * 1000;
const SEEN_EVENT_MAX = 2000;

// mysql2 reports a unique-constraint violation as ER_DUP_ENTRY / errno 1062.
// Matched on both because the code is the stable API and the errno is the one
// that survives a driver that forgets to set it. Anything else re-throws --
// swallowing an unknown database error as "duplicate" would report success for
// a trade that was never written, which is the failure this whole path exists
// to prevent.
function _isDuplicateKey(err) {
  if (!err) return false;
  return err.code === 'ER_DUP_ENTRY' || err.errno === 1062;
}

function _seenEvent(id) {
  if (!id) return false;                // no id supplied: cannot dedupe
  const now = Date.now();
  const at = SEEN_EVENTS.get(id);
  if (at !== undefined && now - at < SEEN_EVENT_TTL_MS) return true;
  SEEN_EVENTS.set(id, now);
  if (SEEN_EVENTS.size > SEEN_EVENT_MAX) {
    // Oldest-first eviction; Map preserves insertion order.
    for (const k of SEEN_EVENTS.keys()) {
      SEEN_EVENTS.delete(k);
      if (SEEN_EVENTS.size <= SEEN_EVENT_MAX) break;
    }
  }
  return false;
}

router.post('/trade-event', async (req, res) => {
  try {
    if (refuseAnotherAccount(req, res)) return;
    const source = recordSourceOrRefuse(req, res);
    if (source === undefined) return;
    const user_id = AUTHORIZED_BOT_USER_ID; // Server-enforced
    const { event, trade, equity, event_id } = req.body;
    if (!event || !trade) {
      return res.status(400).json({ error: 'event and trade required' });
    }

    // ok:true, because from the bot's side this delivery DID succeed -- the
    // event is recorded. Reporting a failure here would send a correct client
    // into a retry loop over work that is already done.
    if (_seenEvent(event_id)) {
      return res.json({ ok: true, duplicate: true });
    }

    const eid = event_id ? String(event_id).slice(0, 64) : null;
    try {
      if (event === 'open') {
        await pool.execute(
          `INSERT INTO trades (user_id, symbol, direction, entry_price, size_usd, fees, status, pattern, stop_loss, take_profit, book, source, event_id)
           VALUES (?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?)`,
          [user_id, trade.symbol, trade.direction, trade.entry_price,
           trade.size_usd, trade.fees || 0, trade.pattern || null,
           trade.stop_loss || null, trade.take_profit || null, bookOf(trade), source, eid]
        );
      } else if (event === 'close') {
        // ATOMIC. The comment this replaces declined a transaction because the
        // in-memory pool had none, and "a safety property that only holds on
        // one of two backends is not one" -- right, and stale once MemoryDB
        // learned begin/commit/rollback. withTransaction holds on both and
        // refuses, rather than degrading, on any backend that cannot.
        //
        // INSERT stays before DELETE inside it: a duplicate-key rejection of
        // the INSERT is answered by the catch below as "already recorded",
        // and with the INSERT first there is no DELETE to undo on that path.
        // What the transaction buys is the window where an open row lingered
        // beside its close until the next replace-all sync -- a phantom
        // position on /positions, on a money surface.
        await withTransaction(async (conn) => {
          await conn.execute(
            `INSERT INTO trades (user_id, symbol, direction, entry_price, exit_price, size_usd, pnl, fees, status, pattern, opened_at, closed_at, book, source, event_id)
             VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'CLOSED', ?, ?, ?, ?, ?, ?)`,
            [user_id, trade.symbol, trade.direction, trade.entry_price, trade.exit_price,
             trade.size_usd, trade.pnl, trade.fees || 0, trade.pattern || null,
             trade.opened_at ? new Date(trade.opened_at) : new Date(),
             trade.closed_at ? new Date(trade.closed_at) : new Date(), bookOf(trade), source, eid]
          );
          // CLOSE THIS POSITION, NOT AN ARBITRARY ONE. Symbol-only LIMIT 1
          // closed whichever same-symbol row came first, and two opens on one
          // symbol is a real state (website_sync.py and
          // dedupe_duplicate_positions both exist because of it). Match on
          // direction + entry_price; fall back to symbol-only ONLY when the
          // tight key hit nothing, so a differently-rounded entry_price still
          // closes something rather than stranding the row.
          const dir = trade.direction == null ? null : String(trade.direction);
          const entry = Number(trade.entry_price);
          let matched = 0;
          if (dir && Number.isFinite(entry)) {
            const [r] = await conn.execute(
              "DELETE FROM trades WHERE user_id = ? AND symbol = ? AND status = 'OPEN' "
              + "AND direction = ? AND entry_price = ? LIMIT 1",
              [user_id, trade.symbol, dir, entry]
            );
            matched = Number(r && r.affectedRows) || 0;
          }
          if (!matched) {
            await conn.execute(
              "DELETE FROM trades WHERE user_id = ? AND symbol = ? AND status = 'OPEN' LIMIT 1",
              [user_id, trade.symbol]
            );
          }
        });
      }
    } catch (err) {
      // The database recognised this delivery. Same answer as the in-process
      // guard above, for the same reason: from the client's side the event IS
      // recorded, and reporting a failure would send a correct client into a
      // retry loop over work already done.
      if (_isDuplicateKey(err)) {
        return res.json({ ok: true, duplicate: true, durable: true });
      }
      throw err;
    }
    // The public copies of the record predate this write (lib/record_epoch.js).
    recordEpoch.bump();

    // Append the reading under the rules `/` applies: above zero only, a
    // repeat skipped, old readings thinned in one transaction.
    if (await withTransaction((conn) => recordEquityReading(conn, user_id, equity))) {
      recordEpoch.bump();
    }

    nudge('trade');
    res.json({ ok: true });
  } catch (err) {
    console.error('Trade event error:', err.stack || err.message);
    res.status(500).json({ error: 'Trade event failed' });
  }
});

// -- In-memory scan data store is declared above (before botAuth) --

/**
 * POST /api/bot/sync/tiers
 * Bot mirrors its membership tiers ({telegram_id, tier} rows) so users.plan
 * follows the bot's tier authority — /set_tier in Telegram is the ONLY way
 * a tier changes; this endpoint just reflects it. (X-Bot-Secret authed.)
 *
 * Two kinds of key, because the bot keys two kinds of member:
 *   - a Telegram id, matched on users.telegram_id;
 *   - "web:<id>", a website-only member, matched on users.id, and only while
 *     the account is NOT linked: once linked the bot reads the member by
 *     their Telegram id, so the web key's row is an old grant and must not
 *     overwrite the current one. It never writes 'admin': the site reads
 *     plan 'admin' as the operator (lib/operator_view.js), and an operator is
 *     a vouched Telegram identity, not a sign-up.
 * Web keys were dropped here before (no row has telegram_id "web:12"), so a
 * website-only member could not hold a tier at all.
 *
 * At most TIER_ROWS_PER_REQUEST rows per request; the bot sends pages
 * (bot/utils/website_sync.py TIER_ROWS_PER_POST). A longer body is refused
 * whole rather than cut: a cut list answered ok and the members past the cut
 * never got their tier.
 */
const VALID_TIERS = new Set(['basic', 'pro', 'elite', 'admin']);
const TIER_ROWS_PER_REQUEST = 500;
const WEB_MEMBER_KEY = /^web:([1-9][0-9]{0,18})$/;
router.post('/tiers', async (req, res) => {
  try {
    const rows = Array.isArray(req.body?.tiers) ? req.body.tiers : [];
    if (rows.length > TIER_ROWS_PER_REQUEST) {
      return res.status(413).json({
        error: 'too_many_rows', max: TIER_ROWS_PER_REQUEST, received: rows.length });
    }
    let updated = 0;
    let skipped = 0;
    for (const r of rows) {
      const key = String(r?.telegram_id || '').trim();
      const tier = String(r?.tier || '').toLowerCase();
      if (!key || !VALID_TIERS.has(tier)) { skipped += 1; continue; }
      const web = WEB_MEMBER_KEY.exec(key);
      let result;
      if (web) {
        if (tier === 'admin') { skipped += 1; continue; }
        [result] = await pool.execute(
          'UPDATE users SET plan = ? WHERE id = ? AND (telegram_linked IS NULL OR telegram_linked = FALSE)',
          [tier, Number(web[1])]);
      } else if (/^-?[0-9]{1,20}$/.test(key)) {
        [result] = await pool.execute(
          'UPDATE users SET plan = ? WHERE telegram_id = ?', [tier, key]);
      } else {
        skipped += 1;
        continue;
      }
      updated += (result && result.affectedRows) || 0;
    }
    res.json({ ok: true, received: rows.length, updated, skipped });
  } catch (err) {
    console.error('Tier sync error:', err.stack || err.message);
    res.status(500).json({ error: 'Tier sync failed' });
  }
});

/**
 * POST /api/bot/sync/tier-notice
 * Body: { member: 'web:<site user id>', tier, from? }
 *
 * Email a website-only member that the operator's /set_tier changed their
 * plan. A Telegram member is told in Telegram; a website-only member has no
 * chat, and the bot asks for this explicitly, once per /set_tier. It is never
 * inferred from /tiers: that route reconciles the whole book, and "this row's
 * plan differs" is also true of every row the first push after a deploy
 * corrects, which would mail the membership. (X-Bot-Secret authed.)
 *
 * Answers what happened, not ok: { sent, reason }. A linked account is not
 * mailed: its tier follows the Telegram id, which the bot tells in Telegram.
 *
 * `from`, optional, is the plan before the change. With it, a move down gets
 * the downgrade wording; without it (the bot leaves it out when the member's
 * record held no tier, and an older bot never sent it), or when it is not a
 * plan this site names, the upgrade wording, which never
 * says "upgraded" (lib/account_mail.js tierTemplate). The users row cannot
 * stand in for it: the plan mirror runs separately and may already hold the
 * new value.
 *
 * What the plan includes is read from the bot's plan ladder at send time
 * (lib/plan_features.js), and only once the member is known to want the
 * mail. The plan notice is not a security notice: it carries an unsubscribe
 * link and is not sent to a member who opted out (reason: opted_out).
 */
router.post('/tier-notice', async (req, res) => {
  try {
    const web = WEB_MEMBER_KEY.exec(String(req.body?.member || '').trim());
    const tier = String(req.body?.tier || '').toLowerCase();
    if (!web) return res.status(400).json({ sent: false, reason: 'not_a_website_member' });
    if (!Object.prototype.hasOwnProperty.call(accountMail.PLAN_NAMES, tier)) {
      return res.status(400).json({ sent: false, reason: 'no_such_plan' });
    }
    const fromRaw = typeof req.body?.from === 'string' ? req.body.from.toLowerCase() : null;
    const from = fromRaw && Object.prototype.hasOwnProperty.call(accountMail.PLAN_NAMES, fromRaw) ? fromRaw : null;
    const [rows] = await pool.execute(
      'SELECT id, email, telegram_linked FROM users WHERE id = ?', [Number(web[1])]);
    const u = rows && rows[0];
    if (!u) return res.status(404).json({ sent: false, reason: 'no_such_member' });
    if (u.telegram_linked) return res.json({ sent: false, reason: 'linked' });
    const userId = Number(u.id);
    const r = await accountMail.notify(accountMail.tierTemplate(tier, from), u.email, new Date(), {
      tier,
      userId,
      loadFeatures: async () => (await planFeatures.linesFor(`web:${userId}`, tier)).lines,
    });
    res.json(r);
  } catch (err) {
    console.error('Tier notice error:', err.stack || err.message);
    res.status(500).json({ sent: false, reason: 'failed' });
  }
});

/**
 * POST /api/bot/sync/telegram-unlink
 * Body: { user_id, chat_id }
 *
 * The other half of the bot's /unlink. It used to be a one-sided operation:
 * the bot deleted its local user_telegram row and told the person "Unlinked
 * from you@example.com. Your data is preserved." — while this database still
 * held telegram_linked = TRUE and their telegram_id. Every consumer of the
 * link (routes/credentials.js, routes/controls.js) gates on exactly that pair,
 * so a user who had disconnected their Telegram could still have exchange-key
 * submissions and live-trading controls routed to that chat. The message
 * asserted a disconnection that had happened on one side only.
 *
 * It clears the FLAG and NOT telegram_id, deliberately. That column does double
 * duty as the Telegram OAuth identity (_PROVIDER_ID_COLUMN in auth.js): a user
 * who signed in with the Telegram widget would be locked out of their own
 * account by a "tidier" unlink that nulled it. Since every consumer requires
 * `telegram_linked && telegram_id`, dropping the flag is sufficient and is the
 * whole job.
 *
 * chat_id must match the stored telegram_id. The bot supplies both from its
 * own record; requiring agreement means a stale or wrong user_id unlinks
 * nothing rather than unlinking somebody else. (X-Bot-Secret authed.)
 */
router.post('/telegram-unlink', async (req, res) => {
  try {
    const userId = Number(req.body?.user_id);
    const chatId = String(req.body?.chat_id || '').trim();
    if (!Number.isInteger(userId) || userId <= 0 || !chatId) {
      return res.status(400).json({ error: 'user_id and chat_id required' });
    }
    const [rows] = await pool.execute(
      'SELECT id, telegram_id, telegram_linked FROM users WHERE id = ?', [userId]);
    const u = rows && rows[0];
    if (!u) return res.status(404).json({ error: 'No such user' });
    if (String(u.telegram_id || '') !== chatId) {
      // Not an error the user can fix, and not something to paper over: say
      // which way it disagreed so the bot can report honestly instead of
      // claiming a disconnection it did not make.
      return res.status(409).json({ error: 'chat_id does not match this account',
                                    linked: !!u.telegram_linked });
    }
    await pool.execute('UPDATE users SET telegram_linked = ? WHERE id = ?',
                       [false, userId]);
    res.json({ ok: true, unlinked: true, user_id: userId });
  } catch (err) {
    console.error('Telegram unlink error:', err.stack || err.message);
    res.status(500).json({ error: 'Unlink failed' });
  }
});

/**
 * POST /api/bot/sync/reports
 * Bot pushes the hourly intelligence reports payload (funding scan, arb
 * paper tracker, parity headline, yield radar) built by bot/core/web_reports.
 * Single-row cache like scan_cache. The yield section is operator-sensitive —
 * the read side (routes/reports.js) only serves it to admin-plan users.
 */
let latestReports = null;
router.post('/reports', async (req, res) => {
  try {
    latestReports = { ...req.body, received_at: new Date().toISOString() };
    try {
      await pool.execute(
        'REPLACE INTO reports_cache (id, reports_json) VALUES (1, ?)',
        [JSON.stringify(latestReports)]);
    } catch (dbErr) {
      console.error('Reports cache write error:', dbErr.message);
    }
    nudge('reports');
    res.json({ ok: true });
  } catch (err) {
    console.error('Reports sync error:', err.stack || err.message);
    res.status(500).json({ error: 'Reports sync failed' });
  }
});
// Read-side accessor for routes/reports.js: in-memory first, DB on cold start.
/**
 * The reports blob — THROWS when the cache could not be read.
 *
 * "Cold-start miss is fine" conflated two states that are not the same: the
 * cache holding no row yet (genuinely no reports pushed) and the read failing
 * (we have no idea). Swallowing both returned null for both, and routes/reports.js
 * served that null as its honest-empty branch — so a DB outage rendered as an
 * hourly intelligence scan that found nothing, and the catch written to prevent
 * exactly that was unreachable, because nothing below it could ever throw.
 *
 * Stale still beats blind: an in-memory blob is a real prior read and is
 * returned without touching the DB at all.
 */
async function readReports() {
  if (latestReports) return latestReports;
  const [rows] = await pool.execute(
    'SELECT reports_json FROM reports_cache WHERE id = 1');
  if (rows.length > 0 && rows[0].reports_json) {
    latestReports = JSON.parse(rows[0].reports_json);
  }
  return latestReports;   // null here means genuinely none yet
}

/**
 * The same read for callers that prefer a miss to a throw — lib/status.js
 * probes this as one signal among several and must not fail the whole health
 * read because one cache is unreachable.
 */
async function getLatestReports() {
  try {
    return await readReports();
  } catch (err) { return latestReports; }
}

/**
 * GET /api/bot/sync/stance/pending + POST /api/bot/sync/stance/ack
 * Round trip for the admin-queued GLOBAL stance change (routes/controls.js
 * queues it; the bot pulls, re-verifies the requester's tier is 'admin'
 * against its own UserStore, applies, then acks — which clears the row
 * whether applied or rejected, so a bad request can't retry forever).
 */
router.get('/stance/pending', async (req, res) => {
  try {
    const [rows] = await pool.execute(
      'SELECT mode, requested_by, telegram_id FROM pending_stance WHERE id = 1');
    res.json({ pending: rows[0] || null });
  } catch (err) {
    console.error('Stance pending error:', err.stack || err.message);
    res.status(500).json({ error: 'Failed to read pending stance' });
  }
});
router.post('/stance/ack', async (req, res) => {
  try {
    await pool.execute('DELETE FROM pending_stance WHERE id = 1');
    res.json({ ok: true });
  } catch (err) {
    console.error('Stance ack error:', err.stack || err.message);
    res.status(500).json({ error: 'Failed to ack stance' });
  }
});

/**
 * POST /api/bot/sync/events
 * Bot pushes public agent mind-stream events (bot/core/agent_feed.py):
 * scan cycles, trade theses, opens/closes, trailing-stop moves, alerts,
 * stance changes. Stored in a bounded ring (agent_events) and re-broadcast
 * live to connected clients as SSE 'activity' events. (X-Bot-Secret authed.)
 *
 * Body: { events: [{ event_type, severity, symbol, title, body, data, ts }] }
 */
const FEED_TYPES = new Set(['scan', 'thesis', 'trade_open', 'trade_close',
  'sl_move', 'alert', 'stance', 'info']);
const FEED_SEVERITIES = new Set(['info', 'success', 'warning', 'critical']);
const FEED_KEEP = 500;           // ring size: newest N rows survive pruning
let feedInsertsSincePrune = 0;
router.post('/events', async (req, res) => {
  try {
    const events = Array.isArray(req.body?.events) ? req.body.events.slice(0, 50) : [];
    if (events.length === 0) {
      return res.status(400).json({ error: 'events array required' });
    }
    let inserted = 0;
    for (const raw of events) {
      if (!raw || typeof raw !== 'object') continue;
      const type = FEED_TYPES.has(raw.event_type) ? raw.event_type : 'info';
      // EVERY READER OF THIS FEED IS PUBLIC (the landing page, the
      // unauthenticated /api/stream, a web push to every subscriber, the MCP
      // tool), so the event is made public HERE, before it is stored,
      // streamed or pushed. The bot's close event used to carry the
      // operator's dollar P&L in its title and data, and this route stored
      // and rebroadcast it verbatim. `publicFeedEvent` is the one reading;
      // the read routes apply it too, for rows stored before it existed.
      const ev = publicFeedEvent({
        event_type: type,
        title: String(raw.title || ''),
        body: String(raw.body || ''),
        data: raw.data,
      });
      if (ev.title !== String(raw.title || '') || ev.body !== String(raw.body || '')
          || JSON.stringify(ev.data) !== JSON.stringify(raw.data)) {
        // A producer composed private text for a public feed. The scrub keeps
        // the feed working; this line is how the producer gets found.
        console.warn(`agent feed: removed a dollar amount from a ${type} event`
          + ' before publishing it');
      }
      const title = ev.title.slice(0, 300);
      if (!title) continue;
      const severity = FEED_SEVERITIES.has(raw.severity) ? raw.severity : 'info';
      const symbol = String(raw.symbol || '').slice(0, 32);
      const body = ev.body.slice(0, 600);
      let dataJson = null;
      try {
        dataJson = ev.data && typeof ev.data === 'object'
          ? JSON.stringify(ev.data).slice(0, 2000) : null;
      } catch (e) { dataJson = null; }
      const ts = raw.ts ? new Date(raw.ts) : new Date();
      const at = isNaN(ts.getTime()) ? new Date() : ts;
      // Per-event fail-soft WITH the real driver error logged: one bad row
      // must not abort the batch, and a silent 500 to the bot's
      // fire-and-forget push left the feed empty with no trace of why.
      try {
        await pool.execute(
          `INSERT INTO agent_events (event_type, severity, symbol, title, body, data_json, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)`,
          [type, severity, symbol || null, title, body || null, dataJson, at]);
      } catch (insErr) {
        console.error('agent_events insert failed:', insErr.message,
          `(type=${type} at=${at.toISOString()})`);
        continue;
      }
      inserted++;
      const streamed = {
        event_type: type, severity, symbol, title, body,
        data: (ev.data && typeof ev.data === 'object') ? ev.data : {},
        created_at: at.toISOString(),
      };
      // A live call's side and levels are a member's; a visitor's
      // connection gets the event's locked form (lib/signal_access.js).
      nudge('activity', streamed, { forVisitors: feedEventFor(false, streamed) });
      // Web push for the moments users actually want on their phone: trades
      // and alerts (scans/theses would be spam). Fire-and-forget — a push
      // service hiccup must never slow the bot's ingest.
      //
      // An open's push carries no side and no levels: a subscription is a
      // member's when it is made and outlives a sign-out (nothing deletes it
      // at logout), and a lock screen is read by whoever holds the phone. It
      // says which market opened; the levels are one tap away, behind the
      // sign-in (lib/signal_access.js).
      if (type === 'trade_open' || type === 'trade_close'
          || (type === 'alert' && severity !== 'info')) {
        try {
          const { notifySubscribers } = require('../lib/push');
          const pushed = feedEventFor(false, streamed);
          const pushBody = pushed.locked === true
            ? 'Open the live feed to see the levels.' : (body || 'Open the live feed for details.');
          setImmediate(() => notifySubscribers({
            title: `RUNECLAW — ${pushed.title}`,
            body: pushBody,
            url: '/dashboard#feed',
          }).catch(() => {}));
        } catch (e) { /* push is optional */ }
      }
    }
    // Ring-buffer prune, amortized (LIMIT/OFFSET inlined — placeholder
    // LIMITs break on some MySQL backends, see the markets-panel fix).
    feedInsertsSincePrune += inserted;
    if (feedInsertsSincePrune >= 50) {
      feedInsertsSincePrune = 0;
      try {
        const [old] = await pool.execute(
          `SELECT id FROM agent_events ORDER BY id DESC LIMIT 1 OFFSET ${FEED_KEEP}`);
        if (old.length > 0) {
          await pool.execute('DELETE FROM agent_events WHERE id <= ?', [old[0].id]);
        }
      } catch (pruneErr) { /* prune is best-effort */ }
    }
    res.json({ ok: true, inserted });
  } catch (err) {
    console.error('Agent feed sync error:', err.stack || err.message);
    res.status(500).json({ error: 'Feed sync failed' });
  }
});

/**
 * POST /api/bot/sync/scan
 * Bot pushes GetClaw scan results after each scan cycle.
 * (authenticated — requires X-Bot-Secret)
 */
router.post('/scan', async (req, res) => {
  try {
    const incoming = req.body || {};
    // After a website restart `latestScan` is empty until a reader loads it,
    // and both branches below read it: the first push would otherwise carry
    // nothing and REPLACE the saved scan in the DB, cards and all. The saved
    // copy is loaded first; a read that fails leaves it empty (getLatestScan
    // never throws), and the heartbeat branch then writes nothing.
    //
    // THIS LOAD SITS ABOVE THE HEARTBEAT BRANCH. It used to sit below it,
    // so on a fresh process the heartbeat -- which the bot posts every 20 s
    // for the length of every batch, and which therefore arrives before any
    // reader after almost every deploy -- took the `else` arm with
    // `latestScan === null`, stored `{heartbeat_at}` over the saved scan, and
    // the cards, symbols, scan_at, deepscan and breaker block were gone
    // until the next manual /scan. The guard two statements down had been
    // written for exactly that replace, one branch over.
    await getLatestScan();
    // A cadence stamp from a batch that is still working. It must not
    // replace the stored scan: no cards, no balances, no "we scanned and
    // found nothing". The status line reads heartbeat_at while it is a
    // real time, and a stopped batch simply stops posting it.
    if (incoming.heartbeat === true) {
      const beat = new Date().toISOString();
      if (latestScan && typeof latestScan === 'object' && savedScanRead) {
        latestScan = { ...latestScan, heartbeat_at: beat };
        try {
          await pool.execute(
            'REPLACE INTO scan_cache (id, scan_json) VALUES (1, ?)',
            [JSON.stringify(latestScan)]
          );
        } catch (dbErr) {
          console.error('Scan heartbeat write error:', dbErr.message);
        }
      } else {
        // Nothing loaded: no saved scan, or a read that failed. The beat
        // lives in memory for the status line and is NOT written, because
        // a REPLACE here is the only statement that can turn a saved scan
        // this process could not read into a row holding one timestamp --
        // or into a cycle summary kept in memory while it was unread.
        latestScan = { ...(latestScan || {}), heartbeat_at: beat };
        if (!heartbeatUnstoredSaid) {
          heartbeatUnstoredSaid = true;
          console.warn('Scan heartbeat kept in memory only: no saved scan was loaded, '
                       + 'so nothing is written over the scan_cache row');
        }
      }
      nudge('scan');
      res.json({ ok: true, heartbeat: true });
      return;
    }
    // The v2.1 signal reading, posted on its own after every 15m close
    // (bot/utils/website_sync.py, `sync_v21`). Like the heartbeat it is laid
    // beside the stored scan and replaces none of it: not the cards, not the
    // balances, and not the clocks the status line reads for the engine's
    // scan (`received_at`, `scan_at`, `heartbeat_at`). A scan from this
    // morning must not look fresh because a signal reading arrived.
    if (incoming.v21_only === true) {
      const block = incoming.v21;
      if (block === null || typeof block !== 'object' || Array.isArray(block)) {
        return res.status(400).json({ error: 'v21_block_required' });
      }
      // The newest reading is kept. This push is retried for tens of seconds,
      // and a retry that lands after the next reading is answered ok (the
      // bot must not send it again) and changes nothing.
      if (V21.newestBlock(block, latestScan && latestScan.v21, Date.now()) === block) {
        latestScan = { ...(latestScan || {}), v21: block };
        // Written once the saved row has been read, whether it held a scan
        // or not. With the row unread the reading stays in memory, for the
        // reason the heartbeat's does: a REPLACE here would turn saved cards
        // this process never saw into a row holding one block.
        if (savedScanRead) {
          try {
            await pool.execute(
              'REPLACE INTO scan_cache (id, scan_json) VALUES (1, ?)',
              [JSON.stringify(latestScan)]
            );
          } catch (dbErr) {
            console.error('v2.1 reading write error:', dbErr && dbErr.name ? dbErr.name : 'Error');
          }
        }
        nudge('scan');
      }
      res.json({ ok: true, v21: true });
      return;
    }
    // Preserve the deep-scan pattern block across scans that don't carry one.
    // A fresh block (from /deepscan) is stamped with its web arrival time; a
    // carried-forward block is dropped once older than the TTL.
    let deepscan = incoming.deepscan
      ? { ...incoming.deepscan, received_at: new Date().toISOString() }
      : (latestScan && latestScan.deepscan) || null;
    if (deepscan && deepscan.received_at) {
      const age = Date.now() - new Date(deepscan.received_at).getTime();
      if (!(age >= 0 && age < DEEPSCAN_TTL_MS)) deepscan = null;
    }
    // THE SAME SENTENCE APPLIES WORD FOR WORD TO THE ENTRY CARDS. The bot's
    // autonomous cycle pushes a SUMMARY every cycle -- circuit breaker and
    // regime, no scan -- and the wholesale replace below wiped the last manual
    // /scan's cards within a cycle. The panel then printed "No qualifying
    // setups in the last scan", a claim about the risk gate assembled from a
    // payload that ran no scan. The producer now OMITS the two blocks when it
    // scanned nothing (an empty list is a scan that found nothing, which is a
    // different fact), so they are carried forward here with the time of the
    // scan that produced them.
    //
    // NO TTL, deliberately: the panel already has a freshness bound for a
    // scan, and a second one here would be a second answer about when a card
    // is old. What is preserved is the FACT and its AGE; the panel decides
    // what to say and says it.
    const scanBlocks = {};
    for (const key of ['entry_cards', 'symbols', 'entry_cards_read']) {
      if (Object.prototype.hasOwnProperty.call(incoming, key)) continue;
      if (latestScan && Object.prototype.hasOwnProperty.call(latestScan, key)) {
        scanBlocks[key] = latestScan[key];
      }
    }
    // The age of the SCAN those blocks came from, not of this push. Carried
    // forward with them, and stamped fresh whenever a real scan supplies them.
    const scanAt = Object.prototype.hasOwnProperty.call(incoming, 'entry_cards')
      ? new Date().toISOString()
      : (latestScan && latestScan.scan_at) || null;
    // AND TO THE v2.1 READING. A scan carries the reading the feed held when
    // the scan was built, a cycle summary may carry none, and either can land
    // after a newer reading was posted on its own. The newest one is kept
    // (`newestBlock`), and a push with no block keeps the one that is held.
    // Which of two readings is newer is all that is decided here. Whether a
    // reading is still current is its own deadline's to say, and the reader
    // asks it (lib/v21_signals.js).
    const v21 = V21.newestBlock(incoming.v21, latestScan && latestScan.v21, Date.now());
    latestScan = {
      ...incoming,
      ...scanBlocks,
      ...(deepscan ? { deepscan } : {}),
      ...(scanAt ? { scan_at: scanAt } : {}),
      received_at: new Date().toISOString(),
    };
    if (v21) latestScan.v21 = v21;
    else delete latestScan.v21;
    // Persist to DB so it survives cold starts -- unless the saved row could
    // not be read and this push does not carry a scan of its own. A cycle
    // summary carries the cards forward from the saved row, and with that row
    // unread it has none to carry: writing it would replace saved cards this
    // process never saw. It stays in memory, and the next push retries the
    // read. A push that carries its own scan is the newer scan either way.
    const ownScan = Object.prototype.hasOwnProperty.call(incoming, 'entry_cards');
    if (savedScanRead || ownScan) {
      try {
        await pool.execute(
          'REPLACE INTO scan_cache (id, scan_json) VALUES (1, ?)',
          [JSON.stringify(latestScan)]
        );
        savedScanRead = true;
      } catch (dbErr) {
        console.error('Scan cache write error:', dbErr.message);
      }
    }
    // Update portfolio summary from circuit_breaker if present
    const cb = latestScan.circuit_breaker;
    if (cb && (cb.equity != null || cb.total_trades != null || cb.live_unavailable)) {
      // Same contract as the GET cold-start path below — and it matters MORE
      // here: this ingest runs on every bot scan sync and overwrites the
      // in-memory summary, so a careful null on the cold path was being
      // stamped back to `equity: 0` seconds later by this one. A live account
      // whose balance cannot be read must render "—", never "$0.00" — zero
      // reads as "account wiped", which is a fabricated (and alarming) number.
      latestPortfolio = {
        // And `|| 0` here too, on the ingest that overwrites the cold path
        // seconds later — the copy whose own comment above explains why a
        // careful null must not be stamped back to zero. Both copies fixed
        // together, because fixing one and leaving the other is how this pair
        // survived the first pass.
        equity: cb.live_unavailable ? null : (cb.equity ?? null),
        // `?? null`, as on the GET path: an unread book is not a flat one.
        open_count: cb.open_count ?? null,
        // Same contract as the GET path above, and it matters more here for
        // the same reason the equity comment gives: this ingest runs on every
        // scan sync and stamps over whatever the cold path carefully set.
        net_pnl: cb.net_pnl ?? null,
        total_trades: cb.total_trades ?? null,
        win_rate: cb.win_rate ?? null,
        record_unreadable: !!cb.record_unreadable,
        // Three-valued through lib/live_mode: a payload with no live_mode
        // in it is not PAPER, it is unread. Same reading as the operator path.
        mode: modeWord(readLiveMode(cb)),
        live_unavailable: !!cb.live_unavailable,
        updated_at: latestScan.received_at,
      };
    }
    nudge('scan');
    res.json({ ok: true });
  } catch (err) {
    console.error('Scan sync error:', err.stack || err.message);
    res.status(500).json({ error: 'Scan sync failed' });
  }
});

/**
 * POST /api/bot/sync/v21/seal — Body: { flips: [ the flips the bot is about to
 * announce ] }. Seals each one (Provable Calls v12, lib/v21_receipts.js)
 * before the bot sends it: one receipt per market and signal bar, the same
 * one back for a repeated flip, `conflict` with no seal for a market and
 * bar already sealed as something else, and `late` with no seal for a flip
 * more than an hour past its close.
 *
 * POST /api/bot/sync/v21/delivered — Body: { keys, recipients, delivered_s,
 * unclocked, failed }: how one message's delivery went. The first report for
 * a receipt is the one kept.
 *
 * POST /api/bot/sync/v21/no-call — Body: { day, closes_read }: the bot's
 * claim, once a UTC day is over, that v2.1 announced no flip that day after
 * reading every market at all 96 of its closes. Sealed (Provable Calls v13)
 * once no flip of the day can still be sealed and before the next day ends
 * (`too_early`, `late`), refused with `day_has_calls` for a day holding a
 * flip receipt, and the same receipt again for a day already sealed.
 *
 * All three answer 404 while the website's V21_RECEIPTS_ENABLED is off, the same
 * as a path this server does not have. A request read wrong is 400 and
 * changes nothing; a store that did not answer is 503 naming the class.
 */
function v21ReceiptRoute(work) {
  return async (req, res) => {
    if (!require('../lib/v21_receipts_flag').flagOn()) return res.status(404).json({ error: 'Not found' });
    const R = require('../lib/v21_receipts');
    try {
      return res.json({ ok: true, ...(await work(R, req.body || {})) });
    } catch (err) {
      if (err instanceof R.ReceiptInputError) {
        return res.status(400).json({ error: 'bad_request', field: err.field, index: err.index });
      }
      console.error('v2.1 receipt error:', err.name || 'Error');
      return res.status(503).json({ error: 'unreadable', detail: err.name || 'Error' });
    }
  };
}

router.post('/v21/seal', v21ReceiptRoute(async (R, body) => ({ receipts: await R.sealFlips(body.flips) })));
router.post('/v21/delivered', v21ReceiptRoute(async (R, body) => R.recordDelivery(body)));
router.post('/v21/no-call', v21ReceiptRoute(async (R, body) => ({ claim: await R.claimNoCall(body) })));

/**
 * POST /api/bot/sync/flight
 * Body: { records: [ joined DECISION↔OUTCOME flight records ],
 *         chain: { ok, length, tip_hash, problems } }
 *
 * Guardian Flight Recorder ingest. The bot pushes recent provenance-complete
 * decision records and the authoritative hash-chain verification result. Purely
 * a read-only mirror for the website — the tamper-evident ledger itself lives
 * bot-side. Bot-secret authed (botAuth middleware above).
 */
router.post('/flight', async (req, res) => {
  try {
    const body = req.body || {};
    const records = Array.isArray(body.records) ? body.records.slice(0, 200) : [];
    const chain = (body.chain && typeof body.chain === 'object') ? body.chain : {};
    const policy = (body.policy && typeof body.policy === 'object') ? body.policy : null;
    // Guardian console posture (chain health + per-module risk + armed flags).
    // Read-only, optional — older bots don't send it, so it stays null then.
    const guardian_status = (body.guardian_status && typeof body.guardian_status === 'object')
      ? body.guardian_status : null;
    latestFlight = { records, chain, policy, guardian_status, updated_at: new Date().toISOString() };
    // Safety incidents (blocks & recoveries) mirrored from the sealed chain.
    // Only attach when the bot actually sent the field — an OLDER bot omits it,
    // and leaving `incidents` absent lets the incidents route derive from
    // rejected records during the deploy transition (a sent [] means "synced,
    // genuinely none" and is left as-is).
    if (Array.isArray(body.incidents)) latestFlight.incidents = body.incidents.slice(0, 60);
    // Persist so it survives cold starts (table may not exist on older DBs —
    // in-memory still serves in that case).
    try {
      await pool.execute(
        'REPLACE INTO flight_cache (id, flight_json) VALUES (1, ?)',
        [JSON.stringify(latestFlight)]
      );
    } catch (dbErr) {
      console.error('Flight cache write error:', dbErr.message);
    }
    nudge('flight', { count: records.length, chain_ok: chain.ok !== false });
    res.json({ ok: true, stored: records.length });
  } catch (err) {
    console.error('Flight sync error:', err.stack || err.message);
    res.status(500).json({ error: 'Flight sync failed' });
  }
});

/**
 * A setup-cell label the bot recorded, or null when it did not.
 *
 * A missing signal_type, timeframe or source is not a cell. Stringifying a
 * number, or filling `unknown` when the field was absent, would publish a
 * group the row never named. Stored beside the seal, like expires_at: a
 * display dimension, not a decision fact.
 */
function recordedLabel(value, max) {
  if (typeof value !== 'string') return null;
  const text = value.trim();
  if (!text) return null;
  return text.slice(0, max);
}

/**
 * POST /api/bot/sync/signals
 * Body: { signals: [{ signal_key, symbol, direction, confidence, score, pattern,
 *         regime, signal_type, timeframe, source, entry_price, stop_loss,
 *         take_profit, rr, thesis, status, pnl, created_at, resolved_at,
 *         expires_at }] }
 *
 * Append/UPSERT to the global signal stream. signal_key is the stable per-signal
 * id from the bot, so re-syncing the same signal updates its outcome (status/pnl)
 * rather than duplicating. Global stream (not per-user); the dashboard joins each
 * user's taken trades to it. Bot-secret authed (botAuth middleware above).
 *
 * signal_type, timeframe and source are stored beside the seal. A missing one
 * is null. A re-sync updates the outcome only, so the cell cannot move.
 */
/** A ratio the bot stated, or null. `Number(x) || 0` would store an absent
 *  after-fees figure as a measured zero, which reads as "the fees take it all". */
function netRr(v) {
  if (v === null || v === undefined || v === '' || typeof v === 'boolean') return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

/** true/false as 1/0; anything else (absent, unread) null. */
function feeLosing(v) {
  if (v === true) return 1;
  if (v === false) return 0;
  return null;
}

// A CALL'S OUTCOME ONLY MOVES FORWARD. The re-sync used to write status, pnl
// and resolved_at unconditionally, so a late NEW or OPEN for a call already
// TARGET (the publish push landing after the outcome, or a walk retried from
// an older ledger) put the row back to pending and erased its R. A stored
// final word now keeps all three against a non-final one; final over final
// (a correction) still writes. The words are the one reading the pages use
// (public/js/signal-status-model.js, parity-tested against the bot's tuple).
//
// STATUS IS ASSIGNED LAST. MySQL evaluates ON DUPLICATE KEY UPDATE
// assignments left to right, and a column named after it has been assigned
// reads its NEW value. With this condition the order happens not to change the
// answer (where it holds, status is left as it was; where it fails, the new
// status keeps it failing), but the column every condition reads goes last so
// that a later edit to the condition cannot quietly start reading the incoming
// word. The seal, its payload, sealed_at and every decision value are never in
// this clause.
const SignalWords = require('../public/js/signal-status-model.js');
const sqlWordList = (words) => {
  for (const w of words) {
    if (!/^[A-Z_]+$/.test(w)) throw new Error('a signal status word is not a bare word');
  }
  return words.map((w) => `'${w}'`).join(', ');
};
const FINAL_WORDS_SQL = sqlWordList(SignalWords.TERMINAL);
const PENDING_WORDS_SQL = sqlWordList(SignalWords.PENDING);
const KEEPS_FINAL = `status IN (${FINAL_WORDS_SQL}) AND VALUES(status) NOT IN (${FINAL_WORDS_SQL})`;
const OUTCOME_ASSIGNMENTS = `
           pnl = IF(${KEEPS_FINAL}, pnl, VALUES(pnl)),
           resolved_at = IF(${KEEPS_FINAL}, resolved_at, VALUES(resolved_at)),
           status = IF(${KEEPS_FINAL}, status, VALUES(status))`;

router.post('/signals', async (req, res) => {
  try {
    const list = Array.isArray(req.body && req.body.signals) ? req.body.signals : [];
    if (list.length === 0) return res.json({ ok: true, upserted: 0 });
    // Cap a single batch to bound the write cost of a malformed/huge payload.
    const batch = list.slice(0, 500);
    let upserted = 0;
    const { sealCall } = require('../lib/callseal');
    for (const s of batch) {
      if (!s || !s.signal_key || !s.symbol || !s.direction) continue;
      // Provable Calls: the receipt is sealed from the EXACT coerced values
      // being stored, at the moment the call first lands. ON DUPLICATE KEY
      // updates only outcome fields — a re-sync (resolution) can never touch
      // the seal, the payload, or any decision-time value.
      const fixed = {
        signal_key: String(s.signal_key).slice(0, 128),
        symbol: String(s.symbol).slice(0, 32),
        direction: String(s.direction).slice(0, 8),
        confidence: Number(s.confidence) || 0,
        entry_price: Number(s.entry_price) || 0,
        stop_loss: Number(s.stop_loss) || 0,
        take_profit: Number(s.take_profit) || 0,
        pattern: s.pattern ? String(s.pattern).slice(0, 64) : null,
        regime: s.regime ? String(s.regime).slice(0, 32) : null,
        // Sealed as of kind v4: the REASON for the call is now inside the hash,
        // not merely stored beside it. Same truncation the column takes, so the
        // sealed string and the stored row can never disagree.
        thesis: s.thesis != null ? String(s.thesis) : null,
        created_at: s.created_at ? new Date(s.created_at) : new Date(),
      };
      const receipt = sealCall(fixed);
      // When the signal stops being live, as the bot states it (its idea
      // TTL). Stored beside the seal, never inside it: it is a display
      // window, not a decision fact. A value that does not parse is no
      // window, and a row with none is never read as live.
      const exp = s.expires_at ? new Date(s.expires_at) : null;
      const expiresAt = exp && Number.isFinite(exp.getTime()) ? exp : null;
      const values = [
        fixed.signal_key,
        fixed.symbol,
        fixed.direction,
        fixed.confidence,
        Number(s.score) || 0,
        fixed.pattern,
        fixed.regime,
        fixed.entry_price,
        fixed.stop_loss,
        fixed.take_profit,
        Number(s.rr) || 0,
        fixed.thesis,
        s.status ? String(s.status).slice(0, 16) : 'NEW',
        (s.pnl === null || s.pnl === undefined) ? null : Number(s.pnl),
        fixed.created_at,
        s.resolved_at ? new Date(s.resolved_at) : null,
        receipt.seal,
        receipt.seal_payload,
        new Date(),
        expiresAt,
        recordedLabel(s.signal_type, 64),
        recordedLabel(s.timeframe, 32),
        recordedLabel(s.source, 64),
        // What the fees leave of `rr` (`trade_costs.rr_fields`), stored
        // beside the seal like the three above. Null-preserving: an absent
        // or unreadable figure is no figure, never a measured 0.
        netRr(s.net_rr),
        feeLosing(s.rr_fee_losing),
      ];
      try {
        await pool.execute(
          `INSERT INTO signals
           (signal_key, symbol, direction, confidence, score, pattern, regime,
            entry_price, stop_loss, take_profit, rr, thesis, status, pnl,
            created_at, resolved_at, seal, seal_payload, sealed_at, expires_at,
            signal_type, timeframe, source, net_rr, rr_fee_losing)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
         ON DUPLICATE KEY UPDATE ${OUTCOME_ASSIGNMENTS}`,
          values
        );
      } catch (err) {
        // A rolling deploy can serve before a pre-existing database has the
        // optional columns (the three setup dimensions, the after-fees
        // ratio). Never stop the primary signal
        // stream for an exploratory scoreboard: preserve the original row
        // shape and let the next migration/cold start add the dimensions.
        if (!err || (err.code !== 'ER_BAD_FIELD_ERROR' && Number(err.errno) !== 1054)) throw err;
        await pool.execute(
          `INSERT INTO signals
             (signal_key, symbol, direction, confidence, score, pattern, regime,
              entry_price, stop_loss, take_profit, rr, thesis, status, pnl,
              created_at, resolved_at, seal, seal_payload, sealed_at, expires_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON DUPLICATE KEY UPDATE ${OUTCOME_ASSIGNMENTS}`,
          values.slice(0, 20)
        );
      }
      upserted++;
    }
    nudge('signals');
    res.json({ ok: true, upserted });
  } catch (err) {
    console.error('Signals sync error:', err.stack || err.message);
    res.status(500).json({ error: 'Signals sync failed' });
  }
});

/** An integer query value inside [lo, hi]; absent or unreadable is `dflt`. */
function boundedInt(raw, lo, hi, dflt) {
  if (raw === undefined || raw === null || raw === '') return dflt;
  const n = Number(raw);
  if (!Number.isFinite(n)) return dflt;
  return Math.min(hi, Math.max(lo, Math.floor(n)));
}

/** A DECIMAL column as a number, or null when it does not read. */
function decimalOrNull(v) {
  if (v === null || v === undefined || v === '') return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

/**
 * GET /api/bot/sync/signals/pending?after_id=&limit=&older_than_s=
 *
 * The sealed calls this server still holds as pending (NEW or OPEN), oldest
 * id first, for the operator's backfill (scripts/signal_outcomes_backfill.py)
 * to walk on public candles. Calls the bot's outcome ledger evicted while
 * pending were never re-sent, so their rows stayed NEW here for good; the
 * backfill answers them through the same POST /signals the bot uses.
 *
 * Bot-secret authed (botAuth above). Keyset paging on `id`; `limit` is 1-500
 * and inlined as an integer (a bound LIMIT is refused by MySQL's prepared
 * path). `older_than_s` (default an hour) leaves out calls too young for a
 * closed bar after them. Only sealed rows: an unsealed call is not counted by
 * the Claw Record whatever its outcome. A database that does not answer is a
 * 503 naming the exception class, never an empty page.
 */
router.get('/signals/pending', async (req, res) => {
  const afterId = boundedInt(req.query.after_id, 0, Number.MAX_SAFE_INTEGER, 0);
  const limit = boundedInt(req.query.limit, 1, 500, 500);
  const olderThanS = boundedInt(req.query.older_than_s, 0, 365 * 86400, 3600);
  const before = new Date(Date.now() - olderThanS * 1000);
  let rows;
  try {
    [rows] = await pool.execute(
      `SELECT id, signal_key, symbol, direction, entry_price, stop_loss, take_profit,
              status, created_at, sealed_at
       FROM signals
       WHERE status IN (${PENDING_WORDS_SQL}) AND seal IS NOT NULL AND sealed_at IS NOT NULL
         AND created_at < ? AND id > ?
       ORDER BY id ASC LIMIT ${limit}`,
      [before, afterId]);
  } catch (err) {
    console.error('Pending signals read failed:', err.name || 'Error');
    return res.status(503).json({ error: 'The pending calls could not be read',
                                  exception: err.name || 'Error' });
  }
  const iso = (v) => {
    const t = v == null ? NaN : new Date(v).getTime();
    return Number.isFinite(t) ? new Date(t).toISOString() : null;
  };
  const signals = (rows || []).map((r) => ({
    id: Number(r.id),
    signal_key: String(r.signal_key),
    symbol: String(r.symbol || ''),
    direction: String(r.direction || ''),
    entry_price: decimalOrNull(r.entry_price),
    stop_loss: decimalOrNull(r.stop_loss),
    take_profit: decimalOrNull(r.take_profit),
    status: String(r.status || ''),
    created_at: iso(r.created_at),
    sealed_at: iso(r.sealed_at),
  }));
  const full = signals.length === limit;
  res.json({ ok: true, signals,
             next_after_id: full ? signals[signals.length - 1].id : null });
});

/**
 * POST /api/bot/sync/credentials/sealing-key
 * Body: { kid, pem, alg }
 *
 * THIS IS WHAT TURNS THE CONNECT FORM ON. The bot publishes the PUBLIC half of
 * its credential-sealing keypair here (first pull after boot, again on change,
 * hourly otherwise); routes/credentials.js seals each submission to it, so the
 * website stores exchange keys it cannot itself read.
 *
 * It replaces a two-deployment key ceremony: WEB_CREDS_KEY had to be generated
 * by hand and set IDENTICALLY in the bot's env and this app's, and until both
 * were set the connect form answered 503 — which is what "I entered my API
 * keys on the website and nothing saved" was.
 *
 * Nothing secret crosses this endpoint, so a rejection here is about the key
 * being unusable, never about it being sensitive. The record is VETTED before
 * it is stored (lib/sealing_key.js): the alternative is finding out it is
 * malformed at submit time, on a user's screen, with their keys already typed
 * in. Bot-secret authed by the middleware above.
 */
router.post('/credentials/sealing-key', async (req, res) => {
  try {
    const rec = await require('../lib/sealing_key').storeSealingKey(req.body || {});
    res.json({ ok: true, kid: rec.kid });
  } catch (err) {
    // Two different faults, and answering both the same would send the
    // operator to the wrong side: a key we refuse is the BOT's to fix and
    // republishing cannot help, a write we could not do is ours and the next
    // publish retries into it.
    const bad = !!err.unusableSealingKey;
    console.error('Sealing key publish %s:', bad ? 'rejected' : 'failed',
                  err.stack || err.message);
    // Through safeErrorText even though the caller is the authenticated bot:
    // the reason IS worth returning — it is what a bot operator needs to fix
    // the key — and F-15 is a rule about the shape of a response, not about
    // who is reading it. An OpenSSL error carrying a path is still a path.
    if (bad) {
      return res.status(400).json({ error: 'unusable_sealing_key',
                                    detail: require('../lib/safe_error').safeErrorText(err) });
    }
    res.status(500).json({ error: 'Failed to store the sealing key' });
  }
});

/**
 * GET /api/bot/sync/credentials/pending
 * Bot pulls pending exchange-credential requests (sealed to its own key, or
 * encrypted under the legacy shared WEB_CREDS_KEY). The bot opens them, imports
 * into its Fernet store keyed by telegram_id (connect) or removes them
 * (disconnect), then ACKs so the row is cleared. Bot-secret authed.
 */
router.get('/credentials/pending', async (req, res) => {
  try {
    const [rows] = await pool.execute(
      `SELECT user_id, telegram_id, exchange, action, encrypted_payload, created_at
       FROM pending_credentials ORDER BY created_at ASC LIMIT 100`
    );
    res.json({ pending: rows });
  } catch (err) {
    console.error('Cred pending fetch error:', err.stack || err.message);
    res.status(500).json({ error: 'Failed to fetch pending credentials' });
  }
});

/**
 * POST /api/bot/sync/credentials/ack
 * Body: { acks: [{ user_id, action, ok }] }
 * For each successful ack, delete the pending row and update connection status
 * (connect -> connected=true, disconnect -> connected=false). Bot-secret authed.
 */
router.post('/credentials/ack', async (req, res) => {
  try {
    const acks = Array.isArray(req.body && req.body.acks) ? req.body.acks.slice(0, 200) : [];
    let applied = 0;
    let rejected = 0;
    for (const a of acks) {
      // A FAILED ACK IS AN ANSWER AND IT WAS BEING THROWN AWAY.
      //
      // This read `if (!a || a.user_id == null || !a.ok) continue;` — so every
      // `ok: false` was dropped: the error string went nowhere, the
      // pending_credentials row was never deleted, and /status therefore kept
      // returning `pending: 'connect'` forever. The card showed "⏳ applying
      // bitget…" with no timeout while the bot re-pulled and re-failed the
      // same row every 30 seconds. The bot's own contract distinguishes three
      // outcomes precisely so this endpoint can act on them, and it acted on
      // one; a row it deliberately leaves UN-acked (transient) never arrives
      // here at all, so clearing on a received failure cannot lose a retry.
      if (!a || a.user_id == null) continue;
      const uid = parseInt(a.user_id);
      if (!Number.isInteger(uid)) continue;
      // Carry the venue from the pending row (or the bot's ack) so the status
      // badge names the right exchange instead of always "bitget".
      const [prow] = await pool.execute(
        'SELECT exchange FROM pending_credentials WHERE user_id = ?', [uid]);
      const venue = String(a.venue || (prow[0] && prow[0].exchange) || 'bitget').toLowerCase();
      await pool.execute('DELETE FROM pending_credentials WHERE user_id = ?', [uid]);
      // ONE ROW PER (USER, VENUE), and nothing here may move a row to another
      // venue. These writes said `ON DUPLICATE KEY UPDATE exchange = ...`; on a
      // table still keyed on user_id alone (production's, until the per-venue
      // table) the duplicate was the user's OTHER venue, and a refused Bybit
      // key rewrote a connected Bitget row as Bybit's. exchange_venue_status is
      // keyed (user_id, exchange) from birth, and the update names no venue.

      if (!a.ok) {
        // Not connected, and SAY WHY. The reason is the venue's own words as
        // relayed by the bot, bounded here as well as bot-side because this is
        // the boundary that writes it to a column and serves it to a browser.
        const why = String(a.error || 'the exchange rejected these keys').slice(0, 200);
        await pool.execute(
          `INSERT INTO exchange_venue_status (user_id, exchange, connected, last_error)
           VALUES (?, ?, ?, ?)
           ON DUPLICATE KEY UPDATE
             connected = VALUES(connected), last_error = VALUES(last_error),
             updated_at = CURRENT_TIMESTAMP`,
          [uid, venue, false, why]
        );
        rejected++;
        continue;
      }

      const connected = a.action === 'disconnect' ? false : true;
      await pool.execute(
        `INSERT INTO exchange_venue_status (user_id, exchange, connected, last_error)
         VALUES (?, ?, ?, NULL)
         ON DUPLICATE KEY UPDATE
           connected = VALUES(connected), last_error = NULL,
           updated_at = CURRENT_TIMESTAMP`,
        [uid, venue, connected]
      );
      applied++;
    }
    res.json({ ok: true, applied, rejected });
  } catch (err) {
    console.error('Cred ack error:', err.stack || err.message);
    res.status(500).json({ error: 'Failed to ack credentials' });
  }
});

/**
 * POST /api/bot/sync/credentials/state
 * The bot's held-venues report: every user its key store holds, per venue
 * "held" or "unreadable" (bot/utils/credential_pull.py report_held_venues).
 * Bot-secret authed. Venue names and states only; no key ever crosses here.
 *
 * THE KEYS CARD WAS A COPY OF THIS SITE'S OWN LAST ACK. It learned a venue's
 * state only by answering a key submitted here, so a key linked with /connect
 * in Telegram never reached it, nor one removed with /disconnect or lost with
 * a wiped data dir. On 8 October it showed Bitget connected while the bot
 * held no key file at all, then not connected after the key was re-linked in
 * Telegram. This reconciles exchange_venue_status with what the bot holds:
 *
 *   held        -> connected, no error
 *   unreadable  -> not connected, and why (stored on the bot, not readable)
 *   not held    -> not connected, no error
 *
 * COMPLETE OR NOTHING. A report that does not say it covers every user, or
 * that carries one entry this route cannot read, is refused whole: an entry
 * skipped here would read as a user the bot holds nothing for, and turn their
 * cards off. A venue with a key submission in flight is left to its ack, and
 * a row is written only when it changes.
 */
const HELD_UNREADABLE = 'The bot has these keys stored but cannot read them '
  + '(its encryption key changed). Connect them again to fix it.';

function readReport(body) {
  if (!body || body.complete !== true || !Array.isArray(body.users)
      || body.users.length > 20000) return null;
  const held = new Map();
  for (const u of body.users) {
    const tg = String((u && u.telegram_id) ?? '').trim();
    if (!/^-?\d{1,20}$/.test(tg) || !u.venues || typeof u.venues !== 'object'
        || Array.isArray(u.venues) || held.has(tg)) return null;
    const entries = Object.entries(u.venues);
    if (entries.length > 32) return null;
    const vs = new Map();
    for (const [v, st] of entries) {
      if (st !== 'held' && st !== 'unreadable') return null;
      // A venue this site does not list (a newer bot's) has no card to set.
      if (isVenue(v)) vs.set(v, st);
    }
    held.set(tg, vs);
  }
  return held;
}

async function setVenueStatus(uid, venue, connected, why) {
  if (why) {
    await pool.execute(
      `INSERT INTO exchange_venue_status (user_id, exchange, connected, last_error)
       VALUES (?, ?, ?, ?)
       ON DUPLICATE KEY UPDATE
         connected = VALUES(connected), last_error = VALUES(last_error),
         updated_at = CURRENT_TIMESTAMP`,
      [uid, venue, connected, why]);
  } else {
    await pool.execute(
      `INSERT INTO exchange_venue_status (user_id, exchange, connected, last_error)
       VALUES (?, ?, ?, NULL)
       ON DUPLICATE KEY UPDATE
         connected = VALUES(connected), last_error = NULL,
         updated_at = CURRENT_TIMESTAMP`,
      [uid, venue, connected]);
  }
}

async function venueInFlight(uid) {
  const [p] = await pool.execute('SELECT exchange FROM pending_credentials WHERE user_id = ?', [uid]);
  return p.length ? String(p[0].exchange || 'bitget').toLowerCase() : null;
}

router.post('/credentials/state', async (req, res) => {
  try {
    const held = readReport(req.body);
    if (!held) return res.status(400).json({ error: 'incomplete_report' });
    const out = { connected: 0, disconnected: 0, unreadable: 0 };
    const want = async (uid, venue, row, connected, why) => {
      const same = row && !!row.connected === connected && (row.last_error ?? null) === (why ?? null);
      if (same) return;
      await setVenueStatus(uid, venue, connected, why);
      if (connected) out.connected += 1;
      else if (why) out.unreadable += 1;
      else out.disconnected += 1;
    };
    // Every reported user with a linked account on this site.
    for (const [tg, vs] of held) {
      const uid = await webUserFor(tg);
      if (uid == null) continue;
      const inFlight = await venueInFlight(uid);
      const [rows] = await pool.execute(
        'SELECT connected, exchange, last_error FROM exchange_venue_status WHERE user_id = ?', [uid]);
      const have = new Map(rows.map((r) => [r.exchange || 'bitget', r]));
      for (const [v, st] of vs) {
        if (v === inFlight) continue;
        if (st === 'held') await want(uid, v, have.get(v), true, null);
        else await want(uid, v, have.get(v), false, HELD_UNREADABLE);
      }
      for (const [v, r] of have) {
        if (r.connected && !vs.has(v) && v !== inFlight) await want(uid, v, r, false, null);
      }
    }
    // Linked accounts the report does not hold at all: the bot has no key for
    // them, so a card still reading "connected" is the stale copy this fixes.
    const [live] = await pool.execute(
      `SELECT s.user_id, s.exchange, u.telegram_id
       FROM exchange_venue_status s JOIN users u ON u.id = s.user_id
       WHERE s.connected = 1 AND u.telegram_linked = 1`);
    for (const r of live) {
      if (held.has(String(r.telegram_id))) continue;
      const v = r.exchange || 'bitget';
      if (v === await venueInFlight(r.user_id)) continue;
      await want(r.user_id, v, { connected: true, last_error: null }, false, null);
    }
    res.json({ ok: true, ...out });
  } catch (err) {
    console.error('Cred state error:', err.stack || err.message);
    res.status(500).json({ error: 'Failed to apply the held-venues report' });
  }
});

/**
 * GET /api/bot/sync/controls/pending
 * Bot pulls pending live-control changes (live on/off, margin cap, pause).
 * Bot-secret authed.
 */
router.get('/controls/pending', async (req, res) => {
  try {
    const [rows] = await pool.execute(
      `SELECT user_id, telegram_id, live_enabled, max_margin, paused, venues, created_at
       FROM pending_controls ORDER BY created_at ASC LIMIT 200`
    );
    res.json({ pending: rows });
  } catch (err) {
    console.error('Controls pending fetch error:', err.stack || err.message);
    res.status(500).json({ error: 'Failed to fetch pending controls' });
  }
});

/**
 * POST /api/bot/sync/controls/ack
 * Body: { acks: [{ user_id, live_enabled, max_margin, paused, allowlisted, ok }] }
 * Bot reports the APPLIED state (from its UserStore). Clears the pending row and
 * mirrors the state into user_controls for the web UI. Bot-secret authed.
 */
router.post('/controls/ack', async (req, res) => {
  try {
    const acks = Array.isArray(req.body && req.body.acks) ? req.body.acks.slice(0, 200) : [];
    let applied = 0;
    for (const a of acks) {
      if (!a || a.user_id == null || !a.ok) continue;
      const uid = parseInt(a.user_id);
      if (!Number.isInteger(uid)) continue;
      await pool.execute('DELETE FROM pending_controls WHERE user_id = ?', [uid]);
      await pool.execute(
        `INSERT INTO user_controls (user_id, live_enabled, max_margin, paused, allowlisted, venues, venues_mode)
         VALUES (?, ?, ?, ?, ?, ?, ?)
         ON DUPLICATE KEY UPDATE live_enabled = VALUES(live_enabled),
           max_margin = VALUES(max_margin), paused = VALUES(paused),
           allowlisted = VALUES(allowlisted), venues = VALUES(venues),
           venues_mode = VALUES(venues_mode), updated_at = CURRENT_TIMESTAMP`,
        [uid, a.live_enabled ? 1 : 0,
         (a.max_margin === null || a.max_margin === undefined) ? null : Number(a.max_margin),
         a.paused ? 1 : 0, a.allowlisted ? 1 : 0,
         // The venues the bot ACTUALLY holds. `undefined` (an older bot that
         // does not send the field) writes NULL — "we have not been told" —
         // rather than '' , which would claim the bot had cleared the
         // selection. An ack that omits a field has said nothing about it.
         (a.venues === null || a.venues === undefined) ? null : String(a.venues),
         // NULL from an older bot means "we have not been told", which the UI
         // must not render as `off` — that would be a confident claim about a
         // control nobody reported on.
         (a.venues_mode === null || a.venues_mode === undefined)
           ? null : String(a.venues_mode)]
      );
      applied++;
    }
    res.json({ ok: true, applied });
  } catch (err) {
    console.error('Controls ack error:', err.stack || err.message);
    res.status(500).json({ error: 'Failed to ack controls' });
  }
});

/**
 * GET /api/bot/sync/flatten/pending  — bot pulls emergency-stop flatten requests.
 * POST /api/bot/sync/flatten/ack { acks:[{user_id, ok}] } — clear completed ones.
 * Bot-secret authed. The bot closes the user's positions via THEIR own executor
 * before acking, so a failed close is retried next poll (row is left in place).
 */
router.get('/flatten/pending', async (req, res) => {
  try {
    const [rows] = await pool.execute(
      'SELECT user_id, telegram_id, created_at FROM pending_flatten ORDER BY created_at ASC LIMIT 200');
    res.json({ pending: rows });
  } catch (err) {
    console.error('Flatten pending error:', err.stack || err.message);
    res.status(500).json({ error: 'Failed to fetch flatten requests' });
  }
});

router.post('/flatten/ack', async (req, res) => {
  try {
    const acks = Array.isArray(req.body && req.body.acks) ? req.body.acks.slice(0, 200) : [];
    let applied = 0;
    for (const a of acks) {
      if (!a || a.user_id == null || !a.ok) continue;
      const uid = parseInt(a.user_id);
      if (!Number.isInteger(uid)) continue;
      await pool.execute('DELETE FROM pending_flatten WHERE user_id = ?', [uid]);
      applied++;
    }
    res.json({ ok: true, applied });
  } catch (err) {
    console.error('Flatten ack error:', err.stack || err.message);
    res.status(500).json({ error: 'Failed to ack flatten' });
  }
});

/**
 * GET /api/bot/sync/leaderboard/pending
 * DESIRED-STATE pull (not a queue — no ack needed, idempotent): every user who
 * has opted in to the public leaderboard (anonymous handle set) AND has a
 * linked bot account. The bot publishes each user's own sealed, size-agnostic
 * statement under that handle and reconcile-removes handles that drop out of
 * this set, so opt-out (handle cleared) takes effect on the next pull.
 * Bot-secret authed.
 */
router.get('/leaderboard/pending', async (req, res) => {
  try {
    const [rows] = await pool.execute(
      `SELECT id AS user_id, telegram_id, leaderboard_handle AS handle
         FROM users
        WHERE leaderboard_handle IS NOT NULL AND telegram_id IS NOT NULL
        LIMIT 500`
    );
    res.json({ optins: rows });
  } catch (err) {
    console.error('Leaderboard pending fetch error:', err.stack || err.message);
    res.status(500).json({ error: 'Failed to fetch leaderboard opt-ins' });
  }
});

/**
 * Telegram-parity reads (bot-secret authed): the bot renders the SAME
 * Node-side intelligence surfaces the web panels use — /exposure /research
 * /rwa on Telegram call these instead of duplicating the logic in Python.
 * All read-only; exposure maps the caller's telegram_id to their web account.
 */
router.get('/exposure', async (req, res) => {
  try {
    const tg = String(req.query.telegram_id || '').slice(0, 32);
    if (!tg) return res.status(400).json({ error: 'telegram_id required' });
    const userId = await webUserFor(tg);
    if (userId == null) return res.status(404).json({ error: 'No linked web account' });
    res.json(await require('../lib/exposure').buildExposure(userId));
  } catch (err) {
    console.error('Sync exposure error:', err.stack || err.message);
    res.status(500).json({ error: 'Exposure unavailable' });
  }
});

router.get('/research/:symbol', async (req, res) => {
  try {
    const base = String(req.params.symbol || '').toUpperCase()
      .replace(/[^A-Z0-9]/g, '').replace(/USDT$/, '').slice(0, 10);
    if (!base) return res.status(400).json({ error: 'symbol required' });
    const d = await require('../lib/research').buildDossier(base);
    if (!d) return res.status(404).json({ error: 'Not listed on the venue — no trusted data' });
    res.json(d);
  } catch (err) {
    console.error('Sync research error:', err.stack || err.message);
    res.status(500).json({ error: 'Research unavailable' });
  }
});

router.get('/rwa', async (req, res) => {
  try {
    res.json(await require('../lib/rwa').getRadar());
  } catch (err) {
    console.error('Sync rwa error:', err.stack || err.message);
    res.status(500).json({ error: 'RWA radar unavailable' });
  }
});

/**
 * The website chat's own cards, for the Telegram commands that render them
 * (/nft /spot /airdrops /replay /letter /venue_router /meme_radar /wallet
 * /defi /exposure /research /networth /idleyield): ONE renderer per card — the same function the web intercept
 * answers with — so the two surfaces cannot drift, and Python carries no
 * second formatter. Whitelisted by name: an unknown name is a 404, never a
 * lookup on a prototype.
 *
 * `telegram_id` is read only by the cards with a per-person half. The
 * airdrops card adds the caller's wallet-readiness hints WHEN the identity
 * maps to a web account (a linked Telegram id, or a web caller's own
 * `web:<uid>`; see `webUserFor`) and answers the public radar otherwise;
 * the wallet, DeFi, exposure, net-worth and idle-yield cards ARE the caller's own book,
 * so a caller nobody could map gets `unlinked` (a fact the bot puts into
 * its own words) and never a guessed wallet. The research card is public and takes the
 * symbol the sentence names (`SOL/USDT` stays a query parameter; a slash
 * in a path segment does not survive the hop). The query parameters are
 * each one card's own argument: a stake for the replay, an asset for the
 * venue router, a chain for the wallet, a symbol for the dossier. Anything
 * else on the query string is ignored.
 */
/**
 * The web account behind the identity the bot passes on — ONE mapper for
 * every per-person read on this router. The website resolves that identity
 * itself (lib/identity.js): a Telegram-linked account is its telegram_id, a
 * web-only account is `web:<uid>` — "the caller by construction", in that
 * module's words — and the first draft looked both up as a Telegram id, so a
 * web-only account was `unlinked` to its own wallet card. null = no account
 * for that identity, never somebody else's row.
 */
/**
 * The web account a caller maps to, or null. A `web:<uid>` is its own
 * account; a Telegram id maps to the account that holds it AND is linked
 * (`telegram_linked`). The unlink route above clears the flag and keeps
 * `telegram_id` (it doubles as the Telegram OAuth identity) on the stated
 * contract that every consumer requires the pair -- routes/credentials.js
 * and routes/controls.js do. This mapper, a month younger, read the id
 * alone, and six doors were stacked on it: after /unlink the same chat
 * still read the account's wallet, DeFi, exposure, net-worth and idle-yield
 * dollars and still armed alerts on it, while "Unlinked from <email>" had
 * been said. A disconnected chat is unlinked here too, now.
 */
async function webUserFor(tg) {
  const id = String(tg || '').trim();
  if (!id) return null;
  const web = /^web:(\d{1,18})$/.exec(id);
  const [rows] = web
    ? await pool.execute('SELECT id FROM users WHERE id = ?', [Number(web[1])])
    : await pool.execute(
        'SELECT id FROM users WHERE telegram_id = ? AND telegram_linked = 1', [id]);
  return rows.length ? rows[0].id : null;
}
const UNLINKED = { reply_html: null, unlinked: true };
// A `web:<uid>` the website cannot map is an account that is not there; a
// Telegram id it cannot map is a chat with no (linked) web account, which is
// still a Telegram user the BOT knows.
const isWebId = (tg) => /^web:/.test(String(tg || '').trim());
const cardStake = (q) => {
  const n = parseFloat(String(q.stake ?? ''));
  return Number.isFinite(n) && n > 0 ? n : 1000;
};
const cardBase = (q) => {
  // The intercept's own shape: two to ten alphanumerics, USDT dropped. A
  // parameter that is not an asset name narrows to nothing rather than to a
  // one-letter "asset" the scan then reports as missing.
  const b = String(q.base || '').toUpperCase().replace(/[^A-Z0-9]/g, '').replace(/USDT$/, '');
  return /^[A-Z0-9]{2,10}$/.test(b) ? b : '';
};
const cardChain = (q) => {
  const c = String(q.chain || '').toLowerCase().replace(/[^a-z]/g, '').slice(0, 12);
  return c || null;
};
// The price-alert intercept's argument is the SENTENCE: its own parser reads
// it, so the bot hands the words over rather than a second reading of them.
const cardText = (q) => String(q.text ?? '').slice(0, 240);
const CHAT_CARDS = {
  nft: () => require('../lib/opensea').nftChatCard(),
  spot: () => require('../lib/spot').spotChatCard(),
  airdrops: async (tg) => require('../lib/airdrops').airdropChatCard(await webUserFor(tg)),
  replay: (tg, q) => require('../lib/replay').replayChatCard(cardStake(q)),
  letter: () => require('../lib/letter').letterChatCard(),
  venue_router: (tg, q) => require('../lib/venue_router').venueRouterChatCard(cardBase(q)),
  meme_radar: () => require('../lib/meme').memeChatCard(),
  rwa: () => require('../lib/rwa').rwaChatCard(),
  // The US spot ETF flows: the card, and the payload it was built from as
  // `data`, so Telegram's `/etf` draws its picture from the same figures.
  etf_flows: () => require('../lib/etf_flows').etfChatCard(),
  wallet: async (tg, q) => {
    const userId = await webUserFor(tg);
    return userId == null ? UNLINKED : require('../lib/wallet').walletChatCard(userId, cardChain(q), tg);
  },
  defi: async (tg) => {
    const userId = await webUserFor(tg);
    return userId == null ? UNLINKED : require('../lib/defi').defiChatCard(userId);
  },
  // Cross-venue exposure left the website's intercept table. Both doors
  // fetch this card. The read is that caller's perps netted against their
  // on-chain spot. Nothing here resizes, hedges, or closes a position.
  exposure: async (tg) => {
    const userId = await webUserFor(tg);
    return userId == null ? UNLINKED : require('../lib/exposure').exposureChatCard(userId);
  },
  // The research dossier left the website's intercept table. Both doors
  // fetch this card. The symbol is the one the sentence names. The dossier
  // is public venue data plus the recorded history. Nothing here places,
  // confirms, sizes, or closes a trade.
  research: (_tg, q) => {
    const raw = q.symbol;
    const symbol = typeof raw === 'string' ? raw : '';
    return require('../lib/research').researchChatCard(symbol);
  },
  // Net worth left the website's intercept table. Both doors fetch this
  // card. The read is that caller's exchange plus their on-chain wallet;
  // paper is labelled simulated and never added in. Nothing here places,
  // confirms, sizes, or closes. Dollars stay on this private card.
  // A Telegram chat with no linked web account still has a book the bot
  // holds -- its paper portfolio and the exchange it connected on Telegram
  // -- and the gateway half of this card is keyed on the Telegram id, not
  // on a web account. Answering `unlinked` there sent a caller who asked
  // for net worth to /link a wallet they had not asked about, over a book
  // one hop away. The card renders with no web account (no wallet half,
  // and it says so); only an unmapped `web:<uid>` is unlinked.
  networth: async (tg) => {
    const userId = await webUserFor(tg);
    if (userId == null && isWebId(tg)) return UNLINKED;
    return require('../lib/networth').networthChatCard(tg, userId);
  },
  // Idle yield left the website's intercept table. Both doors fetch this
  // card. The read is that caller's linked wallet, never the operator's
  // exchange book. Nothing here places, confirms, sizes, or stakes.
  // Dollars stay on this private card.
  idleyield: async (tg) => {
    const userId = await webUserFor(tg);
    return userId == null
      ? UNLINKED
      : require('../lib/idle_yield').idleyieldChatCard(tg, userId);
  },
  // The website's price-alert parser, for both doors. `channel=web` is the
  // push sentence the website chat used to render itself; anything else,
  // including a missing channel, stays Telegram's sentence — the default
  // this route has always sent, so an older bot keeps that wording.
  alerts: async (tg, q) => {
    const userId = await webUserFor(tg);
    if (userId == null) return UNLINKED;
    const alerts = require('../lib/alerts');
    const channel = String(q.channel || '') === 'web' ? 'web' : 'telegram';
    const card = await alerts.maybeHandleAlertChat(userId, cardText(q), { channel });
    return card || alerts.alertHelpCard();
  },
};

router.get('/card/:name', async (req, res) => {
  const name = String(req.params.name || '');
  if (!Object.prototype.hasOwnProperty.call(CHAT_CARDS, name)) {
    return res.status(404).json({ error: 'Unknown card' });
  }
  try {
    const tg = String(req.query.telegram_id || '').slice(0, 32);
    const card = await CHAT_CARDS[name](tg, req.query || {});
    if (card && card.unlinked === true) {
      return res.json({ reply_html: null, intent: name, unlinked: true });
    }
    if (!card || typeof card.reply_html !== 'string') throw new Error('card renderer answered nothing');
    // A card may carry the payload it was rendered from, for a surface
    // that draws it (the ETF flows picture). Only a plain object travels.
    const data = card.data && typeof card.data === 'object' && !Array.isArray(card.data)
      ? { data: card.data } : {};
    res.json({ reply_html: card.reply_html, intent: name, ...data });
  } catch (err) {
    console.error(`Sync card ${name} error:`, err.stack || err.message);
    res.status(500).json({ error: 'Card unavailable' });
  }
});

// The bot's Telegram delivery of tripped alerts: undelivered trips for linked
// accounts, oldest first, and the acks that stamp them. A failed send is
// stamped with its reason so one trip cannot retry forever — the rule the
// stance ack states — and the stamp says sent or failed, never one word for
// both.
router.get('/alerts/pending', async (req, res) => {
  try {
    const rows = await require('../lib/alerts').pendingTelegramTrips(Number(req.query.limit) || 50);
    res.json({
      trips: rows.map((t) => ({
        id: t.id, alert_id: t.alert_id, telegram_id: String(t.telegram_id),
        title: t.title, body: t.body, tripped_at: t.tripped_at,
      })),
    });
  } catch (err) {
    console.error('Sync alerts/pending error:', err.stack || err.message);
    res.status(500).json({ error: 'Alert trips unavailable' });
  }
});

router.post('/alerts/ack', async (req, res) => {
  try {
    const acks = Array.isArray(req.body && req.body.acks) ? req.body.acks : [];
    const n = await require('../lib/alerts').ackTelegramTrips(acks);
    res.json({ ok: true, acked: n });
  } catch (err) {
    console.error('Sync alerts/ack error:', err.stack || err.message);
    res.status(500).json({ error: 'Ack failed' });
  }
});

// DEX taker-flow radar for the engine's gated on-chain voter (PR JJ) — the
// bot pulls the SAME payload the public Markets panel renders.
router.get('/onchain-flow', async (req, res) => {
  try {
    res.json(await require('../lib/onchain_flow').getFlowRadar());
  } catch (err) {
    console.error('Sync onchain-flow error:', err.stack || err.message);
    res.status(500).json({ error: 'Flow radar unavailable' });
  }
});

// Read-side accessor for routes/guardian.js: in-memory first, DB on cold start.
/**
 * The cached flight record, or null.
 *
 * `getLatestFlight.lastReadFailed` reports whether the last cold read RAISED,
 * as against finding nothing — because those are opposite facts and the caller
 * had no way to tell them apart. A null from here rendered as
 * "No decisions recorded yet." on /api/guardian/flight and as `recorderOk =
 * null` on the readiness axis, so an unreachable database published a
 * confident negative about the tamper-evident evidence chain: the surface an
 * operator opens precisely to find out whether the record is intact.
 *
 * A property on the function rather than a second return value: every existing
 * caller awaits a record and would have to be rewritten to destructure one,
 * and the two that care can ask.
 */
async function getLatestFlight() {
  // Reset on the warm path too. The flag describes whether the record we are
  // handing back could be read, not whether some earlier cold read once failed
  // — and a stale `true` would answer 503 about a record we are holding.
  if (latestFlight) { getLatestFlight.lastReadFailed = false; return latestFlight; }
  try {
    const [rows] = await pool.execute(
      'SELECT flight_json FROM flight_cache WHERE id = 1');
    if (rows.length > 0 && rows[0].flight_json) {
      latestFlight = JSON.parse(rows[0].flight_json);
    }
    getLatestFlight.lastReadFailed = false;
  } catch (err) {
    // Cold-start miss and "the table is not there yet" are genuinely fine, and
    // indistinguishable from a dead pool at this layer — so the flag says
    // "could not read", and the caller says so in those words rather than
    // inventing which of the two it was.
    getLatestFlight.lastReadFailed = true;
  }
  return latestFlight;
}
getLatestFlight.lastReadFailed = false;

/**
 * Daily Duel over the bot channel.
 *
 * The Telegram surface is deliberately THIN: it reads the card and records a
 * call through lib/duel_service, the same code the web route uses. Scoring the
 * duel a second time in Python would be a second set of rules that agreed with
 * the first only until one of them changed.
 *
 * Identity is resolved here from the linked Telegram id, never trusted from
 * the body — the bot says who is asking, and the mapping to a web account is
 * this side's to make.
 */
async function duelUserFor(req) {
  const tg = String(req.query.telegram_id || (req.body || {}).telegram_id || '').slice(0, 32);
  if (!tg) return { error: 'telegram_id required', status: 400 };
  const userId = await webUserFor(tg);
  if (userId == null) return { error: 'No linked web account', status: 404 };
  return { id: userId };
}

/**
 * GET /context/smart-money?symbol=   (X-Bot-Secret authed)
 *
 * The smart-money line for a symbol, read through Flovia and remembered for
 * a day (lib/smart_money.js). The bot asks here when it renders a signal
 * card, so one symbol is read once a day however many cards show it, and
 * the answer is the reader's own three-valued result: read, or not read
 * with the reason. The bot prints exactly that; nothing here decides.
 */
router.get('/context/smart-money', async (req, res) => {
  const symbol = String(req.query.symbol || '').slice(0, 32);
  if (!symbol) return res.status(400).json({ error: 'symbol required' });
  try {
    const { smartMoneyReading } = require('../lib/smart_money');
    const reading = await smartMoneyReading(symbol);
    res.setHeader('Cache-Control', 'no-store');
    res.json({ symbol, reading });
  } catch (err) {
    console.error('Smart-money context error:', (err && err.constructor && err.constructor.name) || 'Error');
    res.status(503).json({ error: 'context_unavailable' });
  }
});

router.get('/duel', async (req, res) => {
  try {
    const who = await duelUserFor(req);
    if (who.error) return res.status(who.status).json({ error: who.error });
    const svc = require('../lib/duel_service');
    const [card, rec] = [await svc.cardFor(who.id), await svc.recordFor(who.id)];
    res.json({
      day: card.day,
      horizon_hours: card.horizon_hours,
      rounds: card.rounds,
      open: card.open,
      accuracy: rec.accuracy,
      marks: rec.marks,
      streak: rec.streak,
      // The season's chips block (lib/duel_chips.js), or null when the layer
      // is off and nothing was put: the bot offers chips only from this.
      chips: card.chips,
      counts_only: true,
    });
  } catch (err) {
    console.error('Sync duel error:', err.stack || err.message);
    res.status(503).json({ error: 'The duel card is unavailable', reason: err.rcReason || null });
  }
});

router.post('/duel/pick', async (req, res) => {
  try {
    const who = await duelUserFor(req);
    if (who.error) return res.status(who.status).json({ error: who.error });
    const body = req.body || {};
    // Chips ride with the call or not at all; absent is none, and the
    // service checks every limit and says why it refuses.
    const out = await require('../lib/duel_service')
      .placePick(who.id, Number(body.round_id), body.pick, new Date(), { chips: body.chips });
    if (!out.ok) {
      const { status, ...rest } = out;
      return res.status(status).json(rest);
    }
    res.json(out);
  } catch (err) {
    console.error('Sync duel pick error:', err.stack || err.message);
    res.status(500).json({ error: 'Could not record your call' });
  }
});

// ── Signal preferences (lib/signal_prefs.js) ──────────────────────────────
// The bot asks who switched a source off on Telegram (one bulk read, cached
// there for a minute), reads and flips one LINKED member's Telegram switch
// for `/signals settings`, and hands over each public signal it sent so the
// signal email job can mail it (lib/signal_mail.js). The bot never switches
// email: that needs the member's own session and the double opt-in. A store
// that does not answer is 503 with nothing in it, never an empty map: an
// empty map would read as "nobody switched anything off".

const SIGNAL_TG = /^[1-9][0-9]{0,19}$/;

function _signalStoreDown(res, where, err) {
  console.error(`[sync] signal ${where}: ${err && err.name}`);
  return res.status(503).json({ error: 'signal_prefs_unreadable' });
}

async function _linkedSignalMember(tg) {
  const uid = await webUserFor(tg);
  if (uid == null) return null;
  const who = await require('../lib/signal_prefs').member(uid);
  return who && who.plan !== 'deleted' ? who : null;
}

router.get('/signal-prefs', async (req, res) => {
  res.set('Cache-Control', 'no-store');
  const SP = require('../lib/signal_prefs');
  const tg = req.query && req.query.tg;
  if (tg !== undefined && (typeof tg !== 'string' || !SIGNAL_TG.test(tg))) {
    return res.status(400).json({ error: 'tg is a Telegram user id' });
  }
  try {
    if (tg === undefined) return res.json({ off: await SP.telegramOff() });
    const who = await _linkedSignalMember(tg);
    if (!who) return res.json({ linked: false });
    const sources = await SP.read(who.id);
    return res.json({
      linked: true,
      sources: sources.map((s) => ({ id: s.id, label: s.label, paper: s.paper, telegram: s.telegram, email: s.email })),
      email: { state: SP.optInState(await SP.optInRow(who.id), who.email, new Date()) },
    });
  } catch (err) {
    return _signalStoreDown(res, 'prefs read', err);
  }
});

router.post('/signal-prefs', async (req, res) => {
  const b = req.body;
  if (!b || typeof b !== 'object' || Array.isArray(b)) return res.status(400).json({ error: 'not_a_change' });
  if (Object.prototype.hasOwnProperty.call(b, 'email')) {
    return res.status(400).json({ error: 'email_is_switched_on_the_website' });
  }
  if (Object.keys(b).sort().join(',') !== 'source,telegram,tg'
      || typeof b.tg !== 'string' || !SIGNAL_TG.test(b.tg) || typeof b.telegram !== 'boolean') {
    return res.status(400).json({ error: 'not_a_change' });
  }
  if (typeof b.source !== 'string' || !require('../lib/signal_registry').has(b.source)) {
    return res.status(400).json({ error: 'unknown_source' });
  }
  try {
    const who = await _linkedSignalMember(b.tg);
    if (!who) return res.status(404).json({ error: 'not_linked' });
    const saved = await require('../lib/signal_prefs').setPref(who.id, b.source, { telegram: b.telegram });
    return res.json({ source: { id: saved.id, telegram: saved.telegram, email: saved.email } });
  } catch (err) {
    return _signalStoreDown(res, 'prefs write', err);
  }
});

router.post('/signal-event', async (req, res) => {
  const mail = require('../lib/signal_mail');
  const parsed = mail.parseEvent(req.body, new Date());
  if (!parsed.ok) return res.status(400).json({ error: parsed.error });
  // The public flag alone: an admin preview walks the switches and the
  // confirmation, and the job that would mail this reads the same flag.
  if (require('../lib/signal_email_flag').flagOn() !== true) {
    return res.json({ stored: false, reason: 'signal_email_off' });
  }
  try {
    return res.json(await mail.recordEvent(parsed.event, new Date()));
  } catch (err) {
    return _signalStoreDown(res, 'event write', err);
  }
});

/**
 * POST /api/bot/sync/v21-90m
 * The bot's v2.1 90m reading, pushed after every 15m close while the bot's
 * V21_90M_VIEW_ENABLED is on (bot/utils/website_sync.py, `sync_v21_90m`).
 * Held in memory by lib/v21_90m_board.js, which keeps the newest and is the
 * one reader. Accepted whatever the website's own flag says: that flag
 * decides who may read the view, and the operator's preview reads it too.
 * (authenticated — requires X-Bot-Secret)
 */
router.post('/v21-90m', (req, res) => {
  const block = (req.body || {}).v21_90m;
  if (block === null || typeof block !== 'object' || Array.isArray(block)) {
    return res.status(400).json({ error: 'v21_90m_block_required' });
  }
  // A retry that lands after the next reading is answered ok (the bot must
  // not send it again) and changes nothing. No live-stream event: one would
  // reach every browser whether the view is on or not, and the page asks.
  V21_90M.ingest(block, Date.now());
  res.json({ ok: true, v21_90m: true });
});

module.exports = router;
// Named accessor for routes/reports.js (in-memory + DB cold-start fallback).
module.exports.getLatestReports = getLatestReports;
module.exports.readReports = readReports;
// Named accessor for routes/macro.js + lib/status.js. In-memory first, then the
// DB (scan_cache) on cold start — so a web restart (every deploy on an
// ephemeral host) doesn't reset the scan to "no data" while the last engine
// push is still sitting in the DB. Mirrors getLatestReports().
// The one load of the saved scan, for every reader. Retried until a read
// answers (a row, or no row). What arrived in memory while it could not be
// read is newer than the row and is laid over it; the row supplies what
// that left out (the cards a cycle summary carries forward).
async function getLatestScan() {
  if (savedScanRead) return latestScan;
  try {
    const [rows] = await pool.execute('SELECT scan_json FROM scan_cache WHERE id = 1');
    const saved = (rows.length > 0 && rows[0].scan_json) ? JSON.parse(rows[0].scan_json) : null;
    savedScanRead = true;
    if (saved && typeof saved === 'object') {
      // The one block that is not "memory is newer": a v2.1 reading says
      // when it was made, and a late retry of an older one can be what
      // arrived while the row was unread.
      const v21 = V21.newestBlock(latestScan && latestScan.v21, saved.v21, Date.now());
      latestScan = latestScan ? { ...saved, ...latestScan } : saved;
      if (v21) latestScan = { ...latestScan, v21 };
    }
  } catch (err) {
    console.error('Scan cache load error:', err && err.name ? err.name : 'Error');
  }
  return latestScan;
}
module.exports.getLatestScan = getLatestScan;
// The held scan AND whether the saved row was read, for a reader that must
// tell "no v2.1 reading" from "could not look" (lib/v21_signals.js).
async function scanReading() {
  await getLatestScan();
  return { scan: latestScan, saved_read: savedScanRead };
}
module.exports.scanReading = scanReading;
// Named accessor for routes/guardian.js — the Flight Recorder ledger mirror.
module.exports.getLatestFlight = getLatestFlight;
// Exported so the redaction can be TESTED, not just read. The first version of
// its test reimplemented `req.user ? summary : scrub(summary)` locally and
// therefore passed with the real function reverted to returning the raw
// summary — a vacuous test of the exact kind this audit keeps finding.
module.exports.summaryFor = summaryFor;
// Same reason, same lesson: `scanFor` is exported so its test calls the
// SHIPPED function rather than re-deriving the answer next to it.
module.exports.scanFor = scanFor;

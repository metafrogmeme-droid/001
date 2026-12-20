/**
 * Database layer - uses MySQL (TiDB) when DATABASE_URL is available,
 * falls back to in-memory storage for demo/development.
 */

let pool = null;
let memDb = null;
let USE_MYSQL = !!process.env.DATABASE_URL;

// Which statement is in flight, as a SHORT descriptor — "CREATE TABLE users".
// migrate() runs 80+ statements; a bare ER_PARSE_ERROR from the server names
// none of them, so an operator sees "the database failed" and cannot tell
// which DDL a MySQL-compatible-but-not-identical server rejected. Recording
// the descriptor turns that into one line. It is a verb and an object name
// from DDL this repository authors — no user data, no values, no secrets.
let _lastStatement = null;

/** The last statement descriptor attempted, or null. Never throws. */
function lastStatement() {
  return _lastStatement;
}

/** 'CREATE TABLE IF NOT EXISTS users (…' → 'CREATE TABLE users'. */
function describeSql(sql) {
  try {
    const flat = String(sql || '').replace(/\s+/g, ' ').trim();
    const m = flat.match(
      /^(CREATE TABLE|CREATE INDEX|ALTER TABLE|DROP TABLE|CREATE UNIQUE INDEX)\s+(?:IF NOT EXISTS\s+)?(?:IF EXISTS\s+)?`?([A-Za-z0-9_]+)`?/i);
    if (m) return `${m[1].toUpperCase()} ${m[2]}`;
    return flat.slice(0, 40);
  } catch (e) {
    return null;
  }
}

/**
 * A mysql2 pool config from a connection URL, with `?ssl=` normalised.
 *
 * mysql2 accepts several spellings of the `ssl` query parameter and rejects
 * others outright, BEFORE a single packet is sent:
 *
 *   ?ssl={"rejectUnauthorized":true}   accepted (raw or percent-encoded)
 *   ?ssl=Amazon%20RDS                  accepted — a named bundled CA profile
 *   ?ssl=true  ·  ?ssl=1               THROWS "SSL profile must be an object,
 *                                      instead it's a boolean"
 *
 * That last spelling is the one most connection-string builders emit, and the
 * failure it produces is indistinguishable from a database outage at a glance:
 * the pool cannot be created, this file fails closed and loud, and the operator
 * goes looking at the database. It is a string format.
 *
 * So the boolean spellings are converted to the object mysql2 wanted, and
 * everything else is passed through untouched — a named profile still resolves
 * to its bundled CA, and an explicit object is still honoured verbatim. The
 * secure reading of a bare `ssl=true` is that the certificate SHOULD be
 * verified, so it becomes `{rejectUnauthorized: true}` rather than a disabled
 * check; nothing here can weaken a TLS setting the operator asked for.
 *
 * TWO MORE SPELLINGS, BOTH FOUND IN PRODUCTION.
 *
 * The mechanism behind all of this is one line in mysql2's own URL parser
 * (`connection_config.js`): every query parameter is fed to `JSON.parse` and
 * falls back to a plain string when that throws. So the value's JSON validity
 * — not its meaning — decides what mysql2 receives.
 *
 *   ?ssl={"rejectUnauthorized":true}  valid JSON  → an object. WORKS, and this
 *                                    function must not touch it: intercepting
 *                                    it would discard a `ca`, or override an
 *                                    explicit `rejectUnauthorized:false`.
 *   ?ssl={rejectUnauthorized:true}    NOT JSON (bare key) → a string → mysql2
 *                                    looks it up as a named profile and throws
 *                                    "Unknown SSL profile". Normalised here.
 *
 *   ?ssl-mode=REQUIRED · ?sslmode=require · ?sslaccept=strict
 *                                    mysql2 does not know these keys. It prints
 *                                    "Ignoring invalid configuration option"
 *                                    to stderr and CONNECTS IN PLAINTEXT.
 *
 * That last one is the only fail-OPEN case in the set, which makes it the
 * dangerous one: a URL that asked for TLS, credentials on the wire, and a
 * warning on a stream nobody reads. DigitalOcean, Aiven and PlanetScale all
 * emit that spelling. A requested-but-unhonoured TLS setting is exactly the
 * "absent is never a measurement" rule at the network layer, so the modes that
 * unambiguously REQUIRE encryption are converted rather than dropped. Values
 * that merely prefer it (`PREFERRED`, `allow`) are left alone — plaintext is
 * within what they permit, and guessing past that would be inventing intent.
 *
 * IT NEVER LOGS OR RETURNS THE URL. It carries the password, and a connection
 * error that quotes it would put credentials in the log this file prints on the
 * way down.
 */

/** Keys that request TLS in a spelling mysql2 silently ignores. */
const TLS_MODE_KEYS = ['ssl-mode', 'sslmode', 'sslaccept'];
/** Values on those keys that REQUIRE encryption; anything else is not assumed. */
const TLS_MODE_REQUIRES = new Set(['required', 'require', 'strict',
  'verify_ca', 'verify-ca', 'verify_identity', 'verify-full', 'verify-identity']);

/**
 * `{rejectUnauthorized:true}` — an object literal that is not valid JSON.
 * Quote the bare keys and try once. NEVER `eval`: this string arrives from the
 * environment, and looking like an object literal is not a licence to execute
 * it. Unparseable input returns null and the caller passes the URL through, so
 * mysql2 names the problem instead of this function guessing at it.
 */
function looseObject(text) {
  const quoted = text
    .replace(/'/g, '"')
    .replace(/([{,]\s*)([A-Za-z_$][\w$]*)\s*:/g, '$1"$2":');
  try {
    const v = JSON.parse(quoted);
    return v && typeof v === 'object' && !Array.isArray(v) ? v : null;
  } catch (_) {
    return null;
  }
}

function poolConfigFrom(rawUrl) {
  let u;
  try {
    u = new URL(rawUrl);
  } catch (_) {
    // Not parseable as a URL — hand it to mysql2 unchanged so the driver
    // produces its own error. Guessing at a malformed URL is worse than
    // letting the thing that owns the format complain about it.
    return rawUrl;
  }

  const ssl = u.searchParams.get('ssl');
  if (ssl !== null) {
    const raw = ssl.trim();
    const flag = raw.toLowerCase();
    if (flag === 'true' || flag === '1') {
      u.searchParams.delete('ssl');
      return { uri: u.toString(), ssl: { rejectUnauthorized: true } };
    }
    if (raw.startsWith('{')) {
      // Valid JSON already reaches mysql2 as the object the operator wrote.
      // Returning here rather than re-deriving it is the whole point: the
      // re-derived version cannot carry a `ca`, and would silently upgrade a
      // deliberate `rejectUnauthorized:false` into a connection that fails.
      try {
        JSON.parse(raw);
        return rawUrl;
      } catch (_) { /* not JSON — the bare-key form, normalised below */ }
      const opts = looseObject(raw);
      if (!opts) return rawUrl;
      u.searchParams.delete('ssl');
      return { uri: u.toString(), ssl: opts };
    }
    // A named profile, `false`, `0`, or something unrecognised: mysql2 owns
    // the meaning of all of those and handles them without help.
    return rawUrl;
  }

  // No `ssl` param. Does another spelling ask for TLS in a way mysql2 drops?
  let requiresTls = false;
  let found = false;
  for (const key of TLS_MODE_KEYS) {
    const v = u.searchParams.get(key);
    if (v === null) continue;
    found = true;
    if (TLS_MODE_REQUIRES.has(v.trim().toLowerCase())) requiresTls = true;
  }
  // Only rewrite when the answer is unambiguous. A `PREFERRED` left in place
  // still draws mysql2's warning, which is correct — we did not understand it,
  // so we do not quietly absorb it.
  if (!found || !requiresTls) return rawUrl;

  for (const key of TLS_MODE_KEYS) u.searchParams.delete(key);
  return { uri: u.toString(), ssl: { rejectUnauthorized: true } };
}

if (USE_MYSQL) {
  try {
    const mysql = require('mysql2/promise');
    pool = mysql.createPool(poolConfigFrom(process.env.DATABASE_URL));
    // Wrap once, permanently: every execute/query records what it is about to
    // run. Cheap (a regex on a string this file authored), and it cannot
    // change behaviour — it delegates unconditionally and never swallows.
    for (const fn of ['execute', 'query']) {
      const orig = pool[fn].bind(pool);
      pool[fn] = (sql, ...rest) => {
        try { _lastStatement = describeSql(sql); } catch (e) { /* never block a query */ }
        return orig(sql, ...rest);
      };
    }
    console.log('Using MySQL database');
  } catch (err) {
    // FAIL CLOSED. This used to log and set `USE_MYSQL = false`, which
    // demoted a production deployment to an empty in-memory store and kept
    // serving 200s. Every panel then rendered "no trades", "no positions",
    // "no data" — each one truthful about the store it was reading and each
    // one a lie about the account. A 500 is a bad minute; a 200-serving
    // amnesiac is a user concluding their positions are gone.
    //
    // `DATABASE_URL` being set IS the operator saying "use this database".
    // The only honest responses to "I cannot" are to say so and stop. Note
    // that `createPool` is inside this try as well, so a malformed URL — a
    // typo — took the same silent path; `mysql2` is a declared dependency, so
    // a genuine import failure means a broken install, not a missing extra.
    //
    // Same rule bot/utils/state_guard.py already applies to the bot: "Fail
    // CLOSED and LOUD. An operator who sees this refuse has a five-second
    // fix; an operator who does not see it loses the vault and finds out days
    // later."
    console.error('FATAL: DATABASE_URL is set but the MySQL pool could not be '
      + 'created. Refusing to start on an in-memory database — it would serve '
      + 'empty results as if they were real.');
    console.error('  cause:', err.stack || err.message);
    console.error('  unset DATABASE_URL to run deliberately in-memory.');
    throw new Error(`database unavailable: ${err.message}`);
  }
}

// ── In-memory database ──────────────────────────────────────────

/** Split on commas outside parentheses and quotes. */
function splitTopLevel(text) {
  const parts = [];
  let depth = 0; let quote = null; let start = 0;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quote) { if (ch === quote) quote = null; continue; }
    if (ch === "'" || ch === '"') quote = ch;
    else if (ch === '(') depth += 1;
    else if (ch === ')') depth -= 1;
    else if (ch === ',' && depth === 0) { parts.push(text.slice(start, i)); start = i + 1; }
  }
  parts.push(text.slice(start));
  return parts.map((p) => p.trim()).filter(Boolean);
}

/** `'A', 'B'` as ['A', 'B'], upper-cased: the default collation is case-insensitive. */
function sqlWordList(text) {
  return text.split(',').map((w) => w.trim().replace(/^'|'$/g, '').toUpperCase());
}

/**
 * Apply a signals `ON DUPLICATE KEY UPDATE` clause the way MySQL does:
 * assignment by assignment, LEFT TO RIGHT, each seeing the columns the ones
 * before it already set. The ingest's terminal guard depends on that order
 * (routes/sync.js assigns status last), and a shim that evaluated every
 * condition against the old row would pass a clause that erases outcomes in
 * production. Only the two shapes the ingest writes are understood:
 * `c = VALUES(c)` and `c = IF(status IN (..) AND VALUES(status) NOT IN (..),
 * c, VALUES(c))`. Anything else throws, never a guess. A NULL on either side
 * of an IN makes the condition NULL, which IF reads as false.
 */
function applySignalUpsert(clause, existing, incoming) {
  const plain = /^(\w+)\s*=\s*VALUES\((\w+)\)$/i;
  const guarded = new RegExp(String.raw`^(\w+)\s*=\s*IF\(\s*status\s+IN\s*\(([^)]*)\)\s+AND\s+`
    + String.raw`VALUES\(status\)\s+NOT\s+IN\s*\(([^)]*)\)\s*,\s*(\w+)\s*,\s*VALUES\((\w+)\)\s*\)$`, 'i');
  for (const assignment of splitTopLevel(clause)) {
    let m = assignment.match(plain);
    if (m) { existing[m[1].toLowerCase()] = incoming[m[2].toLowerCase()]; continue; }
    m = assignment.match(guarded);
    if (!m) {
      const err = new Error(`MemoryDB cannot evaluate the upsert assignment: ${assignment}`);
      err.code = 'ER_MEMORYDB_UNIMPLEMENTED';
      throw err;
    }
    const stored = existing.status == null ? null : String(existing.status).toUpperCase();
    const sent = incoming.status == null ? null : String(incoming.status).toUpperCase();
    const keep = stored !== null && sent !== null
      && sqlWordList(m[2]).includes(stored) && !sqlWordList(m[3]).includes(sent);
    const col = m[1].toLowerCase();
    existing[col] = keep ? existing[m[4].toLowerCase()] : incoming[m[5].toLowerCase()];
  }
}

class MemoryDB {
  /**
   * Which in-memory store backs each `user_id`-keyed table, for erasure.
   *
   * `key: 'user_id'` means the object is keyed BY the user id, so the delete
   * is one property lookup. The plain objects without it (`walletLinkCodes`)
   * are keyed by something else and carry `user_id` in the VALUE, which is the
   * distinction the old wallet_link_codes branch got wrong.
   *
   * Pinned against `account_erasure.js` by a test: a table added to the
   * erasure list with no store here would throw at runtime, and this map is
   * the only place that knowledge lives.
   */
  static USER_SCOPED_STORES = {
    pending_credentials: { field: 'pendingCreds' },
    exchange_status: { field: 'exchangeStatus', key: 'user_id' },
    exchange_venue_status: { field: 'exchangeStatus', key: 'user_id' },
    pending_controls: { field: 'pendingControls' },
    user_controls: { field: 'userControls', key: 'user_id' },
    pending_flatten: { field: 'pendingFlatten' },
    arena_api_keys: { field: 'arenaApiKeys' },
    arena_envelopes: { field: 'envelopes' },
    trades: { field: 'trades' },
    equity_snapshots: { field: 'snapshots' },
    arena_accounts: { field: 'arenaAccounts', key: 'user_id' },
    arena_positions: { field: 'arenaPositions' },
    arena_trades: { field: 'arenaTrades' },
    wallet_link_codes: { field: 'walletLinkCodes' },
    push_subscriptions: { field: 'pushSubs' },
    copy_subscriptions: { field: 'copySubs' },
    user_profiles: { field: 'userProfiles', key: 'user_id' },
    user_alerts: { field: 'userAlerts' },
    user_alert_trips: { field: 'userAlertTrips' },
    user_strategies: { field: 'userStrategies' },
    user_watchlist: { field: 'watchlist' },
    arena_follows: { field: 'arenaFollows', key: 'user_id' },
    duel_picks: { field: 'duelPicks' },
    learn_diary: { field: 'learnDiary' },
    learn_progress: { field: 'learnProgress' },
    pi_payments: { field: 'piPayments' },
    pi_coach_usage: { field: 'piCoachUsage' },
    signal_prefs: { field: 'signalPrefs' },
    signal_email_optin: { field: 'signalOptin', key: 'user_id' },
    signal_email_deliveries: { field: 'signalDeliveries' },
  };

  // ── Transactions ────────────────────────────────────────────────────────
  //
  // The suite and the no-DATABASE_URL deployment mode both run on this class.
  // Without these, `withTransaction` could only ever be exercised against a
  // live MySQL — so the rollback path would ship having never once executed
  // in a test, which is the shape this repo spends its guard tests on.
  //
  // The snapshot is GENERIC over own enumerable properties on purpose. A
  // hand-listed set of tables would silently miss the next one added to the
  // constructor, and a rollback that restores some tables and not others is
  // worse than no rollback at all: it leaves a tree nobody designed. Same
  // reason preflight parses ci.yml instead of restating it.
  _snapshot() {
    const snap = {};
    for (const k of Object.keys(this)) {
      const v = this[k];
      snap[k] = (v && typeof v === 'object') ? structuredClone(v) : v;
    }
    return snap;
  }

  _restore(snap) {
    for (const k of Object.keys(snap)) this[k] = snap[k];
    // A key created DURING the transaction is not in the snapshot; drop it,
    // or a rolled-back write survives as a table nobody rolled back.
    for (const k of Object.keys(this)) {
      if (!(k in snap)) delete this[k];
    }
  }

  async getConnection() {
    const db = this;
    let snap = null;
    return {
      execute: (...a) => db.execute(...a),
      query: (...a) => db.execute(...a),
      beginTransaction: async () => { snap = db._snapshot(); },
      commit: async () => { snap = null; },
      rollback: async () => {
        // Rolling back without a snapshot would silently do nothing and
        // report success — the caller believes its writes were undone.
        if (snap === null) throw new Error('rollback without beginTransaction');
        db._restore(snap);
        snap = null;
      },
      release: () => { snap = null; },
    };
  }

  constructor() {
    this.authAttempts = {};  // attempt_key -> { fails, first_at, locked_until } (lib/durable_attempts)
    this.oauthStates = {};   // state_key -> { kind, payload, expires_at } (lib/oauth_state_store)
    this.jobRuns = {};       // job -> { last_started } (lib/shared_schedule)
    this.jobState = {};      // job -> { state, updated_at } (lib/job_state)
    this.rateHits = {};      // bucket_key -> { hits, expires_at } (lib/rate_limit)
    this.users = [];
    this.trades = [];
    this.snapshots = [];
    this._nextUserId = 1;
    this._nextTradeId = 1;
    this._nextSnapId = 1;
    this.scanCache = null; // { scan_json, updated_at }
    this.floviaReads = new Map(); // k -> { k, payload, read_at, expires_at }
    this.signals = [];     // global signal stream (UPSERT by signal_key)
    this._nextSignalId = 1;
    this.agentEvents = []; // public agent mind-stream feed (bounded ring)
    this._nextAgentEventId = 1;
    this.reportsCache = null;  // { reports_json, updated_at } (single row)
    this.flightCache = null;   // { flight_json, updated_at } (single row)
    this.walletLinkCodes = {};   // code -> { user_id, expires_at }
    this.walletLinkNonces = {};  // address -> { message, expires_at }
    this.userProfiles = {};    // user_id -> { risk_pref, watchlist, prefs }
    this.pushSubs = [];        // web-push subscriptions (UPSERT by endpoint)
    this._nextPushSubId = 1;
    this.pendingStance = null; // { mode, requested_by, telegram_id, created_at } (single row)
    this.pendingCreds = [];   // pending_credentials (UPSERT by user_id)
    this.sealingKey = null;   // bot_sealing_key: { kid, pem, alg, updated_at }
    this.exchangeStatus = {}; // user_id -> { connected }
    this.pendingControls = []; // pending_controls (UPSERT by user_id)
    this.userControls = {};   // user_id -> { live_enabled, max_margin, paused, allowlisted }
    this.pendingFlatten = []; // pending_flatten (UPSERT by user_id)
    this.userAlerts = [];     // custom "tell me when…" tripwires
    this._nextAlertId = 1;
    this.userAlertTrips = []; // one row per alert trip: the bot's Telegram delivery queue
    this._nextAlertTripId = 1;
    this.userStrategies = []; // user-authored marketplace strategies (config only)
    this._nextStrategyId = 1;
    this.agentLetters = [];   // weekly agent letters (UPSERT-free; one per week_key)
    this.learnDiary = [];     // study-room diary: one entry per (user_id, day)
    this.envelopes = [];      // armed authority envelopes: one per user_id
    this.learnProgress = [];  // study-room lessons read: one row per (user_id, slug)
    this.copySubs = [];       // strategy-agent follows (UNIQUE user_id+agent_id)
    this._nextCopySubId = 1;
    this.arenaAccounts = {};  // user_id -> { balance, created_at } (paper arena)
    this.arenaPositions = []; // open paper positions
    this._nextArenaPosId = 1;
    this.arenaTrades = [];    // closed paper trades (history)
    this._nextArenaTradeId = 1;
    this.arenaSeasons = [];   // named competition windows (no resets)
    this._nextArenaSeasonId = 1;
    this.arenaFollows = {};   // user_id -> practice-follow prefs (paper only)
    this.watchlist = [];      // { user_id, symbol, created_at } (starred symbols)
    this.sealRoots = [];      // { day, root, seal_count, computed_at } — immutable daily Merkle roots
    this.sealRootAnchors = []; // { day, chain, tx, from_addr, block_time, verified_at } — one per (day, chain), first write wins
    this.sealRootOts = [];    // { day, root, proof, calendars, bitcoin_height, block_time, submitted_at, checked_at } — one per day
    this.duelRounds = [];     // Daily Duel rounds, unique on (day, idx)
    this._nextDuelRoundId = 1;
    this.duelPicks = [];      // Daily Duel picks, unique on (user_id, round_id)
    this.piPayments = [];     // Pi tips (routes/pi_payments.js), unique payment_id
    this.piCoachUsage = [];   // Ask the Claw allowance (lib/pi_coach.js), one row per (user_id, day)
    this.piTestnetSignins = []; // Testnet Pi app sign-in uids (lib/pi_testnet_a2u.js)
    this.piTestnetA2u = [];   // Testnet App-to-User payouts, one row per uid
    this.memeclawPlans = [];  // Memeclaw terms planned for a wallet (lib/memeclaw_store.js)
    this.memeclawCoins = [];  // Memeclaw coins the chain says the factory created
    this.memeclawTrades = []; // Memeclaw Trade events, (tx_hash, log_index) unique
    this.memeclawPaperPlayers = [];  // Memeclaw practice players (lib/memeclaw_paper.js), key hash only
    this.memeclawPaperCoins = [];    // Memeclaw practice coins
    this.memeclawPaperHoldings = []; // (player, coin) -> amount
    this.memeclawPaperTrades = [];   // practice trades, auto id
    this._nextPaperTradeId = 1;
    this._nextDuelPickId = 1;
    // The arena key routes ARE implemented here now — see the ARENA API KEYS
    // branches below. They were not, which left mint/verify/bind/revoke
    // reachable only by source scan while the MCP write tools authenticate
    // through them.
    this.arenaApiKeys = [];
    this._nextArenaKeyId = 1;
    this.agents = [];         // { id, slug, user_id, display_name, seal, seal_payload, sealed_at }
    this._nextAgentId = 1;
    this.scanSeals = [];      // { id, scan_key, user_id, agent_slug, tool, seal, seal_payload, sealed_at }
    this._nextScanSealId = 1;
    this.v21Receipts = [];    // lib/v21_receipts.js: one row per sealed v2.1 flip or day without a call
    this._nextV21ReceiptId = 1;
    // Signal preferences and signal email (lib/signal_prefs.js, lib/signal_mail.js).
    this.signalPrefs = [];      // { user_id, source, telegram, email, email_since, updated_at }
    this.signalOptin = {};      // user id -> { email, token_hash, requested_at, confirmed_at }
    this.signalEvents = [];     // { id, source, event_key, title, event_at, created_at }
    this._nextSignalEventId = 1;
    this.signalDeliveries = []; // { user_id, event_id, kind, sent_at }
  }

  /**
   * The statements lib/v21_receipts.js sends, matched exactly on the
   * normalised text and answered as MySQL would, both unique keys included:
   * a shim that accepted a second seal for one flip would pass a test against
   * a duplicate production refuses.
   */
  /**
   * The statements lib/signal_prefs.js and lib/signal_mail.js send, matched
   * exactly on the normalised text and answered as MySQL would: REPLACE
   * replaces the whole row, a duplicate (source, event_key) or (user_id,
   * event_id) is ER_DUP_ENTRY, and a SELECT returns only the columns it names.
   * Any other statement naming these tables throws: their correctness is
   * their SQL.
   */
  _signalMailStatement(flat, params, sql) {
    const pick = (row, cols) => Object.fromEntries(cols.map((c) => [c, row[c]]));
    const uidOf = (v) => String(Number(v));
    switch (flat) {
      case 'SELECT SOURCE, TELEGRAM, EMAIL, EMAIL_SINCE FROM SIGNAL_PREFS WHERE USER_ID = ?':
        return [this.signalPrefs.filter((r) => uidOf(r.user_id) === uidOf(params[0]))
          .map((r) => pick(r, ['source', 'telegram', 'email', 'email_since'])), []];
      case 'REPLACE INTO SIGNAL_PREFS (USER_ID, SOURCE, TELEGRAM, EMAIL, EMAIL_SINCE, UPDATED_AT) VALUES (?, ?, ?, ?, ?, ?)': {
        const [uid, source, telegram, email, since, at] = params;
        const before = this.signalPrefs.length;
        this.signalPrefs = this.signalPrefs.filter(
          (r) => !(uidOf(r.user_id) === uidOf(uid) && r.source === source));
        const replaced = before - this.signalPrefs.length;
        this.signalPrefs.push({ user_id: Number(uid), source, telegram, email, email_since: since, updated_at: at });
        return [{ affectedRows: 1 + replaced }, []];
      }
      case 'SELECT U.TELEGRAM_ID, P.SOURCE FROM SIGNAL_PREFS P JOIN USERS U ON U.ID = P.USER_ID '
        + 'WHERE P.TELEGRAM = 0 AND U.TELEGRAM_LINKED = 1 AND U.TELEGRAM_ID IS NOT NULL': {
        const out = [];
        for (const p of this.signalPrefs) {
          if (Number(p.telegram) !== 0) continue;
          const u = this.users.find((x) => uidOf(x.id) === uidOf(p.user_id));
          if (!u || !(u.telegram_linked === true || u.telegram_linked === 1) || u.telegram_id == null) continue;
          out.push({ telegram_id: u.telegram_id, source: p.source });
        }
        return [out, []];
      }
      case 'SELECT EMAIL, TOKEN_HASH, REQUESTED_AT, CONFIRMED_AT FROM SIGNAL_EMAIL_OPTIN WHERE USER_ID = ?': {
        const r = this.signalOptin[uidOf(params[0])];
        return [r ? [pick(r, ['email', 'token_hash', 'requested_at', 'confirmed_at'])] : [], []];
      }
      case 'REPLACE INTO SIGNAL_EMAIL_OPTIN (USER_ID, EMAIL, TOKEN_HASH, REQUESTED_AT, CONFIRMED_AT) VALUES (?, ?, ?, ?, NULL)': {
        const key = uidOf(params[0]);
        const had = Object.prototype.hasOwnProperty.call(this.signalOptin, key);
        this.signalOptin[key] = { email: params[1], token_hash: params[2], requested_at: params[3], confirmed_at: null };
        return [{ affectedRows: had ? 2 : 1 }, []];
      }
      case 'UPDATE SIGNAL_EMAIL_OPTIN SET CONFIRMED_AT = ?, TOKEN_HASH = NULL WHERE USER_ID = ? AND TOKEN_HASH = ? AND CONFIRMED_AT IS NULL': {
        const r = this.signalOptin[uidOf(params[1])];
        if (!r || r.token_hash !== params[2] || r.confirmed_at != null) return [{ affectedRows: 0 }, []];
        r.confirmed_at = params[0]; r.token_hash = null;
        return [{ affectedRows: 1 }, []];
      }
      case 'INSERT IGNORE INTO SIGNAL_EVENTS (SOURCE, EVENT_KEY, TITLE, EVENT_AT, CREATED_AT) VALUES (?, ?, ?, ?, ?)': {
        const [source, key, title, eventAt, createdAt] = params;
        if (this.signalEvents.some((e) => e.source === source && e.event_key === key)) return [{ affectedRows: 0, insertId: 0 }, []];
        const id = this._nextSignalEventId++;
        this.signalEvents.push({ id, source, event_key: key, title, event_at: eventAt, created_at: createdAt });
        return [{ affectedRows: 1, insertId: id }, []];
      }
      case 'SELECT ID, SOURCE, TITLE, EVENT_AT, CREATED_AT FROM SIGNAL_EVENTS WHERE CREATED_AT >= ? AND CREATED_AT <= ? ORDER BY ID': {
        const [lo, hi] = params.map((x) => new Date(x).getTime());
        return [this.signalEvents
          .filter((e) => new Date(e.created_at).getTime() >= lo && new Date(e.created_at).getTime() <= hi)
          .sort((a, b) => a.id - b.id)
          .map((e) => pick(e, ['id', 'source', 'title', 'event_at', 'created_at'])), []];
      }
      case 'SELECT USER_ID, SOURCE, EMAIL_SINCE FROM SIGNAL_PREFS WHERE EMAIL = 1 ORDER BY USER_ID':
        return [this.signalPrefs.filter((r) => Number(r.email) === 1)
          .sort((a, b) => Number(a.user_id) - Number(b.user_id))
          .map((r) => pick(r, ['user_id', 'source', 'email_since'])), []];
      case 'SELECT EVENT_ID, KIND, SENT_AT FROM SIGNAL_EMAIL_DELIVERIES WHERE USER_ID = ? AND SENT_AT >= ?': {
        const lo = new Date(params[1]).getTime();
        return [this.signalDeliveries
          .filter((d) => uidOf(d.user_id) === uidOf(params[0]) && new Date(d.sent_at).getTime() >= lo)
          .map((d) => pick(d, ['event_id', 'kind', 'sent_at'])), []];
      }
      case 'INSERT IGNORE INTO SIGNAL_EMAIL_DELIVERIES (USER_ID, EVENT_ID, KIND, SENT_AT) VALUES (?, ?, ?, ?)': {
        const [uid, eventId, kind, sentAt] = params;
        if (this.signalDeliveries.some((d) => uidOf(d.user_id) === uidOf(uid) && Number(d.event_id) === Number(eventId))) {
          return [{ affectedRows: 0 }, []];
        }
        this.signalDeliveries.push({ user_id: Number(uid), event_id: Number(eventId), kind, sent_at: sentAt });
        return [{ affectedRows: 1 }, []];
      }
      default: {
        const err = new Error(`MemoryDB has no handler for: ${describeSql(sql) || 'unrecognised statement'} (signal mail tables).`);
        err.code = 'ER_MEMORYDB_UNIMPLEMENTED';
        throw err;
      }
    }
  }

  _v21ReceiptsStatement(flat, params, sql) {
    const R = this.v21Receipts;
    const COLS = 'RECEIPT_KEY, KIND, DAY, SYMBOL, BASE, TIER, BAR_TS, CLOSE_MS, SEAL, SEAL_PAYLOAD, SEALED_AT, '
      + 'DELIVERY_REPORTED_AT, RECIPIENTS, DELIVERED, UNCLOCKED, FAILED, FIRST_DELIVERED_S, LAST_DELIVERED_S';
    const rowsOf = (pred) => [R.filter(pred).map((r) => ({ ...r })), []];
    const at = (x) => new Date(x).getTime();
    switch (flat) {
      case `SELECT ${COLS} FROM V21_RECEIPTS WHERE RECEIPT_KEY = ?`:
        return rowsOf((r) => r.receipt_key === params[0]);
      case `SELECT ${COLS} FROM V21_RECEIPTS WHERE KIND = 'FLIP' AND SYMBOL = ? AND BAR_TS = ?`:
        return rowsOf((r) => r.kind === 'flip' && r.symbol === params[0] && Number(r.bar_ts) === Number(params[1]));
      case `SELECT ${COLS} FROM V21_RECEIPTS WHERE DAY >= ? AND DAY <= ?`:
        return rowsOf((r) => r.day >= params[0] && r.day <= params[1]);
      case 'SELECT SEAL FROM V21_RECEIPTS WHERE SEALED_AT >= ? AND SEALED_AT < ?':
        return [R.filter((r) => r.sealed_at != null && at(r.sealed_at) >= at(params[0]) && at(r.sealed_at) < at(params[1]))
          .map((r) => ({ seal: r.seal })), []];
      case "INSERT INTO V21_RECEIPTS (RECEIPT_KEY, KIND, DAY, SYMBOL, BASE, TIER, BAR_TS, CLOSE_MS, SEAL, SEAL_PAYLOAD, SEALED_AT) VALUES (?, 'FLIP', ?, ?, ?, ?, ?, ?, ?, ?, ?)": {
        const [key, day, symbol, base, tier, barTs, closeMs, seal, payload, sealedAt] = params;
        const dup = R.some((r) => r.receipt_key === key)
          ? 'uniq_v21_receipt_key'
          : R.some((r) => r.kind === 'flip' && r.symbol === symbol && Number(r.bar_ts) === Number(barTs)) ? 'uniq_v21_flip' : null;
        if (dup) {
          const err = new Error(`Duplicate entry for key '${dup}'`);
          err.code = 'ER_DUP_ENTRY';
          throw err;
        }
        R.push({
          id: this._nextV21ReceiptId++, receipt_key: key, kind: 'flip', day, symbol, base, tier,
          bar_ts: Number(barTs), close_ms: Number(closeMs), seal, seal_payload: payload, sealed_at: sealedAt,
          delivery_reported_at: null, recipients: null, delivered: null, unclocked: null, failed: null,
          first_delivered_s: null, last_delivered_s: null,
        });
        return [{ affectedRows: 1, insertId: this._nextV21ReceiptId - 1 }, []];
      }
      case "SELECT COUNT(*) AS N FROM V21_RECEIPTS WHERE KIND = 'FLIP' AND DAY = ?":
        return [[{ n: R.filter((r) => r.kind === 'flip' && r.day === params[0]).length }], []];
      case "INSERT INTO V21_RECEIPTS (RECEIPT_KEY, KIND, DAY, SEAL, SEAL_PAYLOAD, SEALED_AT) VALUES (?, 'NO_CALL', ?, ?, ?, ?)": {
        const [key, day, seal, payload, sealedAt] = params;
        if (R.some((r) => r.receipt_key === key)) {
          const err = new Error("Duplicate entry for key 'uniq_v21_receipt_key'");
          err.code = 'ER_DUP_ENTRY';
          throw err;
        }
        R.push({
          id: this._nextV21ReceiptId++, receipt_key: key, kind: 'no_call', day, symbol: null, base: null, tier: null,
          bar_ts: null, close_ms: null, seal, seal_payload: payload, sealed_at: sealedAt,
          delivery_reported_at: null, recipients: null, delivered: null, unclocked: null, failed: null,
          first_delivered_s: null, last_delivered_s: null,
        });
        return [{ affectedRows: 1, insertId: this._nextV21ReceiptId - 1 }, []];
      }
      case "UPDATE V21_RECEIPTS SET DELIVERY_REPORTED_AT = ?, RECIPIENTS = ?, DELIVERED = ?, UNCLOCKED = ?, FAILED = ?, FIRST_DELIVERED_S = ?, LAST_DELIVERED_S = ? WHERE RECEIPT_KEY = ? AND KIND = 'FLIP' AND DELIVERY_REPORTED_AT IS NULL": {
        const r = R.find((x) => x.receipt_key === params[7] && x.kind === 'flip' && x.delivery_reported_at == null);
        if (!r) return [{ affectedRows: 0 }, []];
        [r.delivery_reported_at, r.recipients, r.delivered, r.unclocked, r.failed,
          r.first_delivered_s, r.last_delivered_s] = params.slice(0, 7);
        return [{ affectedRows: 1 }, []];
      }
      default: {
        const err = new Error(`MemoryDB has no handler for: ${describeSql(sql) || 'unrecognised statement'} (v21_receipts).`);
        err.code = 'ER_MEMORYDB_UNIMPLEMENTED';
        throw err;
      }
    }
  }

  // Minimal query interface matching mysql2 pool.execute() return format
  /**
   * The statements lib/durable_attempts.js, lib/oauth_state_store.js,
   * lib/shared_schedule.js, lib/job_state.js and lib/rate_limit.js send,
   * answered as MySQL would.
   */
  _sharedStateStatement(flat, params, sql) {
    const A = this.authAttempts;
    const O = this.oauthStates;
    const stale = (r, cutoff, now) => Number(r.first_at) < cutoff && (r.locked_until == null || Number(r.locked_until) < now);
    const prefixOf = (like) => String(like).replace(/%$/, '');
    switch (flat) {
      case 'SELECT FAILS, FIRST_AT, LOCKED_UNTIL FROM AUTH_ATTEMPTS WHERE ATTEMPT_KEY = ?': {
        const r = A[params[0]];
        return [r ? [{ ...r }] : [], []];
      }
      case 'DELETE FROM AUTH_ATTEMPTS WHERE ATTEMPT_KEY = ? AND FIRST_AT < ? AND (LOCKED_UNTIL IS NULL OR LOCKED_UNTIL < ?)': {
        const r = A[params[0]];
        if (r && stale(r, params[1], params[2])) { delete A[params[0]]; return [{ affectedRows: 1 }, []]; }
        return [{ affectedRows: 0 }, []];
      }
      case 'INSERT INTO AUTH_ATTEMPTS (ATTEMPT_KEY, FAILS, FIRST_AT, LOCKED_UNTIL) VALUES (?, 1, ?, NULL) ON DUPLICATE KEY UPDATE FAILS = FAILS + 1': {
        const r = A[params[0]];
        if (r) { r.fails = Number(r.fails) + 1; return [{ affectedRows: 2 }, []]; }
        A[params[0]] = { fails: 1, first_at: params[1], locked_until: null };
        return [{ affectedRows: 1 }, []];
      }
      case 'UPDATE AUTH_ATTEMPTS SET LOCKED_UNTIL = ? WHERE ATTEMPT_KEY = ? AND FAILS >= ?': {
        const r = A[params[1]];
        if (r && Number(r.fails) >= Number(params[2])) { r.locked_until = params[0]; return [{ affectedRows: 1 }, []]; }
        return [{ affectedRows: 0 }, []];
      }
      case 'DELETE FROM AUTH_ATTEMPTS WHERE ATTEMPT_KEY = ?': {
        const had = Object.prototype.hasOwnProperty.call(A, params[0]);
        delete A[params[0]];
        return [{ affectedRows: had ? 1 : 0 }, []];
      }
      case 'DELETE FROM AUTH_ATTEMPTS WHERE ATTEMPT_KEY LIKE ? AND FIRST_AT < ? AND (LOCKED_UNTIL IS NULL OR LOCKED_UNTIL < ?)': {
        let n = 0;
        for (const k of Object.keys(A)) {
          if (k.startsWith(prefixOf(params[0])) && stale(A[k], params[1], params[2])) { delete A[k]; n += 1; }
        }
        return [{ affectedRows: n }, []];
      }
      case 'DELETE FROM AUTH_ATTEMPTS WHERE ATTEMPT_KEY LIKE ?': {
        let n = 0;
        for (const k of Object.keys(A)) if (k.startsWith(prefixOf(params[0]))) { delete A[k]; n += 1; }
        return [{ affectedRows: n }, []];
      }
      case 'REPLACE INTO AUTH_ATTEMPTS (ATTEMPT_KEY, FAILS, FIRST_AT, LOCKED_UNTIL) VALUES (?, ?, ?, ?)':
        A[params[0]] = { fails: params[1], first_at: params[2], locked_until: params[3] };
        return [{ affectedRows: 1 }, []];
      case 'REPLACE INTO OAUTH_STATES (STATE_KEY, KIND, PAYLOAD, EXPIRES_AT) VALUES (?, ?, ?, ?)':
        O[params[0]] = { kind: params[1], payload: params[2], expires_at: params[3] };
        return [{ affectedRows: 1 }, []];
      case 'SELECT KIND, PAYLOAD, EXPIRES_AT FROM OAUTH_STATES WHERE STATE_KEY = ?': {
        const r = O[params[0]];
        return [r ? [{ ...r }] : [], []];
      }
      case 'DELETE FROM OAUTH_STATES WHERE STATE_KEY = ? AND KIND = ?': {
        const r = O[params[0]];
        if (r && r.kind === params[1]) { delete O[params[0]]; return [{ affectedRows: 1 }, []]; }
        return [{ affectedRows: 0 }, []];
      }
      case 'DELETE FROM OAUTH_STATES WHERE EXPIRES_AT < ?': {
        let n = 0;
        for (const k of Object.keys(O)) if (Number(O[k].expires_at) < Number(params[0])) { delete O[k]; n += 1; }
        return [{ affectedRows: n }, []];
      }
      case 'UPDATE JOB_RUNS SET LAST_STARTED = ? WHERE JOB = ? AND LAST_STARTED <= ?': {
        const r = this.jobRuns[params[1]];
        if (r && Number(r.last_started) <= Number(params[2])) { r.last_started = params[0]; return [{ affectedRows: 1 }, []]; }
        return [{ affectedRows: 0 }, []];
      }
      case 'SELECT LAST_STARTED FROM JOB_RUNS WHERE JOB = ?': {
        const r = this.jobRuns[params[0]];
        return [r ? [{ ...r }] : [], []];
      }
      case 'INSERT INTO JOB_RUNS (JOB, LAST_STARTED) VALUES (?, ?)': {
        if (Object.prototype.hasOwnProperty.call(this.jobRuns, params[0])) {
          const err = new Error(`Duplicate entry '${params[0]}' for key 'PRIMARY'`);
          err.code = 'ER_DUP_ENTRY'; err.errno = 1062;
          throw err;
        }
        this.jobRuns[params[0]] = { last_started: params[1] };
        return [{ affectedRows: 1 }, []];
      }
      case 'DELETE FROM JOB_RUNS WHERE JOB = ?': {
        const had = Object.prototype.hasOwnProperty.call(this.jobRuns, params[0]);
        delete this.jobRuns[params[0]];
        return [{ affectedRows: had ? 1 : 0 }, []];
      }
      case 'SELECT STATE FROM JOB_STATE WHERE JOB = ?': {
        const r = this.jobState[params[0]];
        return [r ? [{ state: r.state }] : [], []];
      }
      case 'REPLACE INTO JOB_STATE (JOB, STATE, UPDATED_AT) VALUES (?, ?, ?)':
        this.jobState[params[0]] = { state: params[1], updated_at: params[2] };
        return [{ affectedRows: 1 }, []];
      case 'DELETE FROM JOB_STATE WHERE JOB = ?': {
        const had = Object.prototype.hasOwnProperty.call(this.jobState, params[0]);
        delete this.jobState[params[0]];
        return [{ affectedRows: had ? 1 : 0 }, []];
      }
      case 'SELECT HITS FROM RATE_HITS WHERE BUCKET_KEY = ?': {
        const r = this.rateHits[params[0]];
        return [r ? [{ hits: r.hits }] : [], []];
      }
      case 'INSERT INTO RATE_HITS (BUCKET_KEY, HITS, EXPIRES_AT) VALUES (?, 1, ?)': {
        if (Object.prototype.hasOwnProperty.call(this.rateHits, params[0])) {
          const err = new Error(`Duplicate entry '${params[0]}' for key 'PRIMARY'`);
          err.code = 'ER_DUP_ENTRY'; err.errno = 1062;
          throw err;
        }
        this.rateHits[params[0]] = { hits: 1, expires_at: params[1] };
        return [{ affectedRows: 1 }, []];
      }
      case 'UPDATE RATE_HITS SET HITS = HITS + 1 WHERE BUCKET_KEY = ? AND HITS < ?': {
        const r = this.rateHits[params[0]];
        if (r && Number(r.hits) < Number(params[1])) { r.hits = Number(r.hits) + 1; return [{ affectedRows: 1 }, []]; }
        return [{ affectedRows: 0 }, []];
      }
      case 'DELETE FROM RATE_HITS WHERE EXPIRES_AT < ?': {
        let n = 0;
        for (const k of Object.keys(this.rateHits)) {
          if (Number(this.rateHits[k].expires_at) < Number(params[0])) { delete this.rateHits[k]; n += 1; }
        }
        return [{ affectedRows: n }, []];
      }
      default: {
        const err = new Error(`MemoryDB has no handler for: ${describeSql(sql) || 'unrecognised statement'} (shared-state tables).`);
        err.code = 'ER_MEMORYDB_UNIMPLEMENTED';
        throw err;
      }
    }
  }

  async execute(sql, params = []) {
    const cmd = sql.trim().toUpperCase();

    // Refuse a bound LIMIT exactly like production does. mysql2's execute()
    // sends JS numbers as DOUBLE, and MySQL rejects a DOUBLE as a prepared
    // LIMIT argument — ER_WRONG_ARGUMENTS. The shim used to accept `LIMIT ?`
    // happily, which is how one placeholder in the follow sweep 500ed
    // GET /api/arena/account for every follower in production while the whole
    // suite stayed green. A shim that is more permissive than the database it
    // stands in for is not a test double, it is a blindfold.
    if (/LIMIT\s+\?/.test(cmd)) {
      const err = new Error('Incorrect arguments to LIMIT');
      err.code = 'ER_WRONG_ARGUMENTS';
      throw err;
    }

    // SCHEMA STATEMENTS ARE DELIBERATELY IGNORED, not unimplemented.
    //
    // The shim's "tables" are JS arrays whose shape is fixed in code, so DDL
    // has nothing to apply and no-opping is the correct answer — unlike a
    // SELECT or an INSERT, where having no branch means the caller is being
    // handed an invented result.
    //
    // Listed explicitly because the fall-through below now throws. `migrate()`
    // runs 80+ of these, each inside its own try/catch, so treating them as
    // unimplemented would raise twenty-odd exceptions on every boot and have
    // them all swallowed — noise that trains people to ignore the very signal
    // the throw exists to give. Caught by this file's own test rather than in
    // review.
    if (cmd.startsWith('CREATE TABLE') || cmd.startsWith('ALTER TABLE')
        || cmd.startsWith('CREATE INDEX') || cmd.startsWith('CREATE UNIQUE INDEX')
        || cmd.startsWith('DROP TABLE') || cmd.startsWith('DROP INDEX')) {
      return [[], []];
    }

    // The status page's database probe (lib/status.js pingDatabase): a
    // liveness read, answered the way MySQL answers it. The shim is an
    // in-process store, so a read of it that reaches here came back.
    if (/^SELECT 1$/.test(cmd)) return [[{ 1: 1 }], []];

    // Shared failure counters (lib/durable_attempts.js) and OAuth handoff
    // state (lib/oauth_state_store.js). Matched EXACTLY on the normalised
    // statement, and every other statement naming these tables throws below:
    // the stores' correctness is their SQL, so the shim answers only the SQL
    // they send, the way MySQL would.
    if (cmd.includes('AUTH_ATTEMPTS') || cmd.includes('OAUTH_STATES')
        || cmd.includes('JOB_RUNS') || cmd.includes('JOB_STATE') || cmd.includes('RATE_HITS')) {
      return this._sharedStateStatement(cmd.replace(/\s+/g, ' '), params, sql);
    }
    if (cmd.includes('V21_RECEIPTS')) {
      return this._v21ReceiptsStatement(cmd.replace(/\s+/g, ' '), params, sql);
    }

    // ACCOUNT ERASURE — every `DELETE FROM <t> WHERE user_id = ?` in one place.
    //
    // `app/lib/account_erasure.js` emits this one statement shape against 23
    // tables. Half of them had no DELETE branch here at all, so the deletion
    // route threw ER_MEMORYDB_UNIMPLEMENTED on the first uncovered table — in
    // the suite AND in the no-DATABASE_URL deployment mode this class exists
    // to serve.
    //
    // Deliberately matched with an ANCHORED regex on the whole statement
    // rather than `cmd.includes('DELETE FROM …')`. Sitting this high in the
    // dispatcher, a substring test would shadow the narrower deletes below it
    // — `DELETE FROM user_alerts WHERE id = ? AND user_id = ?` deletes ONE
    // alert, and swallowing it here would silently erase the lot. Extra
    // clauses fall through to the branch that understands them.
    //
    // It also fixes a wrong answer that was already here: the generic
    // `DELETE FROM wallet_link_codes` branch treats `params[0]` as the CODE
    // (its primary key), so the erasure statement, which passes a user id,
    // deleted nothing and reported `affectedRows: 1` while doing it.
    const erase = cmd.match(/^DELETE FROM (\w+) WHERE USER_ID = \?$/);
    if (erase) {
      const store = MemoryDB.USER_SCOPED_STORES[erase[1].toLowerCase()];
      if (store) {
        const uid = String(params[0]);
        let removed = 0;
        if (store.key === 'user_id') {              // object keyed BY user id
          if (Object.prototype.hasOwnProperty.call(this[store.field], uid)) {
            delete this[store.field][uid]; removed = 1;
          }
        } else if (Array.isArray(this[store.field])) {
          const before = this[store.field].length;
          this[store.field] = this[store.field].filter(
            (r) => String(r.user_id) !== uid);
          removed = before - this[store.field].length;
        } else {                                    // object whose VALUES carry it
          for (const k of Object.keys(this[store.field])) {
            if (String(this[store.field][k].user_id) === uid) {
              delete this[store.field][k]; removed += 1;
            }
          }
        }
        return [{ affectedRows: removed }, []];
      }
      // No entry in the map is NOT "nothing to delete" — it is an unmapped
      // table, and answering `affectedRows: 0` would report a successful
      // erasure of rows nobody looked for. Fall through to the throw.
    }

    // Signal preferences and signal email. Below the erasure branch, so its
    // `DELETE FROM <t> WHERE user_id = ?` is answered there from the map.
    if (/\bSIGNAL_(PREFS|EMAIL_OPTIN|EVENTS|EMAIL_DELIVERIES)\b/.test(cmd)) {
      return this._signalMailStatement(cmd.replace(/\s+/g, ' '), params, sql);
    }

    // MySQL returns only the columns a SELECT names. The signals branches
    // below returned the whole stored row, so a read that forgot a column
    // (`expires_at`, which decides whether a call may still be acted on)
    // looked complete in every test. `*` keeps the whole row.
    const projectSignals = (rows) => {
      const m = sql.match(/select\s+([\s\S]+?)\s+from\s+signals\b/i);
      if (!m || m[1].trim() === '*') return rows.map(r => ({ ...r }));
      const cols = m[1].split(',').map(c => c.trim().split(/\s+/).pop().split('.').pop().toLowerCase());
      return rows.map(r => { const o = {}; for (const c of cols) o[c] = r[c]; return o; });
    };

    // -- SIGNALS -- (checked before TRADES: the stats query shares COUNT(*)/wins
    // aliases with trade handlers, so it must match here first.)
    if (cmd.includes('INSERT INTO SIGNALS')) {
      // params: signal_key, symbol, direction, confidence, score, pattern,
      // regime, entry_price, stop_loss, take_profit, rr, thesis, status, pnl,
      // created_at, resolved_at. ON DUPLICATE KEY updates status/pnl/resolved_at.
      // Columns are read off the statement's own list, not a positional
      // table: a writer that names a column the table grew later (expires_at)
      // must land in that column whatever else it names.
      const named = sql.match(/INSERT\s+INTO\s+signals\s*\(([^)]*)\)/i);
      const cols = named
        ? named[1].split(',').map(c => c.trim().toLowerCase())
        : ['signal_key','symbol','direction','confidence','score','pattern',
          'regime','entry_price','stop_loss','take_profit','rr','thesis','status','pnl',
          'created_at','resolved_at','seal','seal_payload','sealed_at','expires_at'];
      const row = {}; cols.forEach((k, i) => { row[k] = params[i]; });
      const existing = this.signals.find(s => s.signal_key === row.signal_key);
      if (existing) {
        // Provable Calls: ON DUPLICATE updates outcome fields ONLY — the
        // seal, payload and every decision-time value stay untouched. A
        // statement that carries the clause gets it evaluated as MySQL would
        // (applySignalUpsert); the bare seeding INSERTs the tests write keep
        // the old outcome-fields update.
        const clause = sql.match(/ON\s+DUPLICATE\s+KEY\s+UPDATE([\s\S]*)$/i);
        if (clause) applySignalUpsert(clause[1], existing, row);
        else { existing.status = row.status; existing.pnl = row.pnl; existing.resolved_at = row.resolved_at; }
      } else {
        row.id = this._nextSignalId++;
        this.signals.push(row);
      }
      return [{ affectedRows: 1 }, []];
    }

    if (cmd.includes('FROM SIGNALS') && cmd.includes('SEAL IS NOT NULL AND SEALED_AT IS NOT NULL')
        && cmd.includes('ID > ?')) {
      // The backfill's read (GET /api/bot/sync/signals/pending): sealed rows
      // in the statement's pending words, created before params[0], id after
      // params[1], ascending id, the inline LIMIT. Ahead of the `ID >` sweep
      // below, which ignores the status and seal filters.
      const words = sqlWordList((cmd.match(/STATUS IN \(([^)]*)\)/) || [])[1] || '');
      const before = new Date(params[0]).getTime();
      const after = Number(params[1]);
      const lim = Number((cmd.match(/LIMIT\s+(\d+)/) || [])[1]);
      const rows = this.signals
        .filter((s) => s.status != null && words.includes(String(s.status).toUpperCase())
          && s.seal != null && s.sealed_at != null
          && new Date(s.created_at).getTime() < before && Number(s.id) > after)
        .sort((a, b) => Number(a.id) - Number(b.id))
        .slice(0, lim);
      return [projectSignals(rows), []];
    }

    // The Claw Record's two reads (lib/claw_record.js groupsSql / recentSql),
    // answered with MySQL's semantics rather than the record's own functions,
    // so the route's SQL path is checked against the pure path, not against
    // itself. Ahead of the digest branch below, which also matches COUNT(*)
    // and CREATED_AT >= and would answer a single count.
    const clawMs = (v) => (v == null ? NaN : new Date(v).getTime());
    const clawEligibility = (s) => {
      if (s.seal == null || s.seal === '' || s.sealed_at == null) return 'unsealed';
      if (s.resolved_at != null && clawMs(s.sealed_at) > clawMs(s.resolved_at)) return 'sealed_after_outcome';
      return 'sealed';
    };
    // The double answers only the clauses the statement CARRIES: a read
    // whose eligibility or outcome expression is not the one these
    // branches implement is refused, never answered as if it were.
    const flat = cmd.replace(/\s+/g, ' ');
    const clawShape = (...parts) => {
      if (parts.every((p) => flat.includes(p))) return;
      const err = new Error('MemoryDB does not implement this Claw Record read');
      err.code = 'ER_MEMORYDB_UNIMPLEMENTED';
      throw err;
    };
    const CLAW_ELIGIBILITY = [
      "WHEN SEAL IS NULL OR SEAL = '' OR SEALED_AT IS NULL THEN 'UNSEALED'",
      "WHEN RESOLVED_AT IS NOT NULL AND SEALED_AT > RESOLVED_AT THEN 'SEALED_AFTER_OUTCOME'",
      "ELSE 'SEALED' END",
    ];
    if (cmd.includes('FROM SIGNALS') && cmd.includes('FLOOR(UNIX_TIMESTAMP(CREATED_AT) / 86400) AS DAY_N')) {
      clawShape(...CLAW_ELIGIBILITY, 'END AS ELIG',
        "CASE WHEN PNL IS NULL THEN NULL WHEN PNL > 0 THEN 'WIN' WHEN PNL < 0 THEN 'LOSS' ELSE 'FLAT' END AS OUTCOME",
        'CASE WHEN PNL IS NULL THEN STATUS ELSE NULL END AS WORD',
        'COUNT(*) AS N, SUM(PNL) AS SUM_R', 'WHERE CREATED_AT >= ?', 'GROUP BY DAY_N, ELIG, OUTCOME, WORD');
      const since = clawMs(params[0]);
      const lim = Number((cmd.match(/LIMIT\s+(\d+)/) || [])[1]);
      const groups = new Map();
      for (const s of this.signals) {
        const created = clawMs(s.created_at);
        if (!(created >= since)) continue;
        const pnl = s.pnl == null ? null : Number(s.pnl);
        const g = {
          day_n: Math.floor(created / 86400000),
          elig: clawEligibility(s),
          outcome: pnl === null ? null : pnl > 0 ? 'win' : pnl < 0 ? 'loss' : 'flat',
          word: pnl === null ? s.status : null,
        };
        const k = JSON.stringify([g.day_n, g.elig, g.outcome, g.word]);
        if (!groups.has(k)) groups.set(k, { ...g, n: 0, sum_r: null });
        const into = groups.get(k);
        into.n += 1;
        if (pnl !== null) into.sum_r = (into.sum_r === null ? 0 : into.sum_r) + pnl;   // SUM skips NULL
      }
      return [[...groups.values()].slice(0, lim), []];
    }
    if (cmd.includes('FROM SIGNALS') && cmd.includes('ORDER BY COALESCE(RESOLVED_AT, CREATED_AT) DESC, SIGNAL_KEY DESC')) {
      clawShape(...CLAW_ELIGIBILITY, "END) = 'SEALED'", 'WHERE CREATED_AT >= ?');
      const resolvedOnly = flat.includes('AND PNL IS NOT NULL AND');
      const at = (s) => clawMs(s.resolved_at == null ? s.created_at : s.resolved_at);
      const since = clawMs(params[0]);
      let after = () => true;
      if (cmd.includes('AND SIGNAL_KEY < ?')) {
        const c = clawMs(params[1]); const key = String(params[3]);
        after = (s) => at(s) < c || (at(s) === c && String(s.signal_key) < key);
      } else if (cmd.includes('COALESCE(RESOLVED_AT, CREATED_AT) < ?')) {
        const c = clawMs(params[1]);
        after = (s) => at(s) < c;
      }
      const lim = Number((cmd.match(/LIMIT\s+(\d+)/) || [])[1]);
      const rows = this.signals
        .filter((s) => clawMs(s.created_at) >= since && (!resolvedOnly || s.pnl != null)
          && clawEligibility(s) === 'sealed' && after(s))
        .sort((a, b) => (at(b) - at(a))
          || (String(a.signal_key) < String(b.signal_key) ? 1 : String(a.signal_key) > String(b.signal_key) ? -1 : 0))
        .slice(0, lim);
      return [projectSignals(rows), []];
    }

    if (cmd.includes('FROM SIGNALS') && cmd.includes('COUNT(*)') && cmd.includes('CREATED_AT >=')) {
      // welcome-back digest: signals in the half-open window [lo, hi) --
      // the upper bound is the read's own instant (routes/since.js), so a
      // row created during the read is the next digest's, once.
      const lo = new Date(params[0]).getTime();
      const hi = cmd.includes('CREATED_AT <') ? new Date(params[1]).getTime() : Infinity;
      const n = this.signals.filter(s => {
        const c = new Date(s.created_at).getTime();
        return c >= lo && c < hi;
      }).length;
      return [[{ n }], []];
    }
    if (cmd.includes('FROM SIGNALS') && cmd.includes('GROUP BY STATUS')) {
      // How many signals carry each outcome word (routes/signals.js).
      const counts = new Map();
      for (const s of this.signals) {
        const w = s.status == null ? null : s.status;
        counts.set(w, (counts.get(w) || 0) + 1);
      }
      return [[...counts].map(([status, n]) => ({ status, n })), []];
    }
    if (cmd.includes('FROM SIGNALS') && cmd.includes('COUNT(*)')) {
      const resolved = this.signals.filter(s => s.pnl !== null && s.pnl !== undefined);
      const wins = resolved.filter(s => Number(s.pnl) > 0).length;
      const losses = resolved.filter(s => Number(s.pnl) < 0).length;
      const net = resolved.reduce((a, s) => a + (Number(s.pnl) || 0), 0);
      return [[{ resolved: resolved.length, wins, losses, net_pnl: net, net_r: net }], []];
    }

    if (cmd.includes('FROM SIGNALS') && cmd.includes('SIGNAL_KEY = ?')) {
      // Provable Calls verify: one sealed row by its stable key
      const rows = this.signals.filter(s => s.signal_key === params[0]);
      return [projectSignals(rows), []];
    }
    if (cmd.includes('FROM SIGNALS') && cmd.includes('SEALED_AT >=')) {
      // Daily seal roots: seals minted inside one UTC day window
      const lo = new Date(params[0]).getTime(), hi = new Date(params[1]).getTime();
      const rows = this.signals.filter(s => s.sealed_at
        && new Date(s.sealed_at).getTime() >= lo && new Date(s.sealed_at).getTime() < hi);
      return [rows.map(r => ({ ...r })), []];
    }
    if (cmd.includes('FROM SIGNALS') && cmd.includes('RESOLVED_AT >=')) {
      // daily digest: rows resolved since a cutoff (NULL resolved_at never
      // passes a >= comparison, mirroring MySQL)
      const lo = new Date(params[0]).getTime();
      const rows = this.signals.filter(
        s => s.resolved_at && new Date(s.resolved_at).getTime() >= lo);
      return [rows.map(r => ({ ...r })), []];
    }
    if (cmd.includes('FROM SIGNALS') && cmd.includes('WHERE ID = ?')) {
      // Open ONE named signal as a paper trade.
      //
      // Without this branch the catch-all below took over, and the catch-all
      // ignores WHERE and reads the LAST PARAM as a LIMIT — so asking for
      // signal 3 returned the three newest signals and the route opened
      // srows[0], a different call than the user clicked. It would have looked
      // perfectly fine in tests and traded the wrong symbol in production.
      const id = Number(params[0]);
      const rows = this.signals.filter(s => Number(s.id) === id);
      return [projectSignals(rows), []];
    }
    if (cmd.includes('FROM SIGNALS') && cmd.includes('EXPIRES_AT >')) {
      // Live signals: the window the bot stated (WHERE expires_at > ?). A row
      // with no expiry never passes a > comparison in MySQL, and does not
      // here. The catch-all below IGNORES the WHERE, which is how a filter
      // on a status nobody wrote read as working in every copy test.
      const now = new Date(params[0]).getTime();
      const m = cmd.match(/LIMIT\s+(\d+)/);
      const lim = m ? Number(m[1]) : 100;
      const rows = this.signals
        .filter(s => s.expires_at != null && new Date(s.expires_at).getTime() > now)
        .sort((a, b) => new Date(b.created_at) - new Date(a.created_at))
        .slice(0, lim);
      return [projectSignals(rows), []];
    }
    if (cmd.includes('FROM SIGNALS') && cmd.includes('ID >')) {
      // Practice-follow sweep: WHERE id > ? ORDER BY id ASC LIMIT 5. The
      // limit comes from the inline SQL — reading it from the last param
      // would now misread the cursor id as a row count.
      const after = Number(params[0]) || 0;
      const m = cmd.match(/LIMIT\s+(\d+)/);
      const lim = m ? Number(m[1]) : 5;
      const rows = this.signals.filter(s => Number(s.id) > after)
        .sort((a, b) => Number(a.id) - Number(b.id)).slice(0, lim);
      return [projectSignals(rows), []];
    }

    if (cmd.includes('FROM SIGNALS') && cmd.includes('ORDER BY ID DESC')) {
      // Newest by ID (the Arena picker, the practice-follow start). MySQL
      // orders by the column the statement names; the catch-all below sorts
      // by created_at, which is a different answer for a row pushed late.
      const inline = cmd.match(/LIMIT\s+(\d+)/);
      const limit = inline ? Number(inline[1]) : 50;
      const rows = [...this.signals]
        .sort((a, b) => Number(b.id) - Number(a.id))
        .slice(0, limit);
      return [projectSignals(rows), []];
    }
    if (cmd.includes('FROM SIGNALS') && cmd.includes('ORDER BY RESOLVED_AT')) {
      // Analytics. MySQL returns only the columns the SELECT names, and only
      // rows with a pnl. The catch-all below returns the whole stored row and
      // ignores WHERE, which is how a query that forgot `signal_type` still
      // looked grouped in every test. Project the named columns.
      const selected = sql.match(/select\s+([\s\S]+?)\s+from\s+signals/i);
      const cols = selected
        ? selected[1].split(',').map(c => c.trim().toLowerCase().split(/\s+/).pop())
        : [];
      const limitM = cmd.match(/LIMIT\s+(\d+)/);
      const limit = limitM ? Number(limitM[1]) : 2000;
      const rows = this.signals
        .filter(s => s.pnl !== null && s.pnl !== undefined)
        .sort((a, b) => {
          const ta = a.resolved_at ? new Date(a.resolved_at).getTime() : 0;
          const tb = b.resolved_at ? new Date(b.resolved_at).getTime() : 0;
          return tb - ta;
        })
        .slice(0, limit)
        .map(s => {
          const out = {};
          for (const c of cols) out[c] = s[c];
          return out;
        });
      return [rows, []];
    }
    if (cmd.includes('FROM SIGNALS')) {
      // Filters are ignored in the mock; newest-first up to the LIMIT. An
      // INLINE `LIMIT 12` wins over the last param — reading the last param
      // when the statement has none produced NaN and silently fell back to 50,
      // so a query that asked for 12 rows got 50 here and 12 in MySQL.
      const inline = cmd.match(/LIMIT\s+(\d+)/);
      const limit = inline ? Number(inline[1]) : (parseInt(params[params.length - 1]) || 50);
      const rows = [...this.signals]
        .sort((a, b) => new Date(b.created_at) - new Date(a.created_at))
        .slice(0, limit);
      return [projectSignals(rows), []];
    }

    // -- AGENT LETTERS (weekly fund-style letter; one row per ISO week) --
    // -- LEARN PROGRESS (study room lessons; one row per user per slug) --
    if (cmd.includes('INSERT INTO LEARN_PROGRESS')) {
      // params: user_id, slug, done_at. ON DUPLICATE keeps the FIRST done_at
      // (re-reading never rewrites history); a bare insert throws like MySQL.
      const existing = this.learnProgress.find(
        (e) => e.user_id === params[0] && e.slug === params[1]);
      if (existing) {
        if (!cmd.includes('ON DUPLICATE KEY UPDATE')) {
          const err = new Error(`Duplicate entry '${params[0]}-${params[1]}' for key 'uq_learn_prog'`);
          err.code = 'ER_DUP_ENTRY';
          throw err;
        }
        return [{ affectedRows: 0 }, []];
      }
      this.learnProgress.push({ user_id: params[0], slug: params[1], done_at: params[2] });
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM LEARN_PROGRESS')) {
      const rows = this.learnProgress.filter((e) => e.user_id === params[0]);
      return [rows.map((r) => ({ ...r })), []];
    }

    // -- ARENA ENVELOPES (armed authority envelopes; one per user) --
    if (cmd.includes('INSERT INTO ARENA_ENVELOPES')) {
      // params: user_id, source_text, rules_json, created_at. PK(user_id):
      // ON DUPLICATE upserts (re-arming replaces the envelope); a bare
      // duplicate INSERT throws exactly as MySQL would.
      const existing = this.envelopes.find(e => e.user_id === params[0]);
      if (existing) {
        if (!cmd.includes('ON DUPLICATE KEY UPDATE')) {
          const err = new Error(`Duplicate entry '${params[0]}' for key 'PRIMARY'`);
          err.code = 'ER_DUP_ENTRY';
          throw err;
        }
        existing.source_text = params[1];
        existing.rules_json = params[2];
        existing.enabled = 1;
        return [{ affectedRows: 2 }, []];
      }
      this.envelopes.push({ user_id: params[0], source_text: params[1],
        rules_json: params[2], enabled: 1, created_at: params[3] });
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM ARENA_ENVELOPES') && !cmd.startsWith('DELETE')) {
      const rows = this.envelopes.filter(x => x.user_id === params[0]);
      return [rows.map(r => ({ ...r })), []];
    }
    if (cmd.includes('DELETE FROM ARENA_ENVELOPES')) {
      const before = this.envelopes.length;
      this.envelopes = this.envelopes.filter(x => x.user_id !== params[0]);
      return [{ affectedRows: before - this.envelopes.length }, []];
    }

    // -- LEARN DIARY (study room; one entry per user per UTC day) --
    if (cmd.includes('INSERT INTO LEARN_DIARY')) {
      // params: user_id, day, body, created_at. Unique (user_id, day) is
      // enforced exactly as MySQL enforces it: with ON DUPLICATE the second
      // write upserts (body replaced, edited_at set — a race loser IS a
      // second write); without it, ER_DUP_ENTRY throws.
      const existing = this.learnDiary.find(e => e.user_id === params[0] && e.day === params[1]);
      if (existing) {
        if (!cmd.includes('ON DUPLICATE KEY UPDATE')) {
          const err = new Error(`Duplicate entry '${params[0]}-${params[1]}' for key 'uq_learn_user_day'`);
          err.code = 'ER_DUP_ENTRY';
          throw err;
        }
        existing.body = params[2];
        existing.edited_at = params[3];
        return [{ affectedRows: 2 }, []];
      }
      this.learnDiary.push({ user_id: params[0], day: params[1], body: params[2],
        created_at: params[3], edited_at: null });
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM LEARN_DIARY')) {
      if (cmd.includes('AND DAY = ?')) {
        const rows = this.learnDiary.filter(x => x.user_id === params[0] && x.day === params[1]);
        return [rows.map(r => ({ ...r })), []];
      }
      // list: WHERE user_id = ? ORDER BY day DESC LIMIT 60 (inline limit)
      const rows = this.learnDiary.filter(x => x.user_id === params[0])
        .sort((a, b) => String(b.day).localeCompare(String(a.day)))
        .slice(0, 60);
      return [rows.map(r => ({ ...r })), []];
    }

    if (cmd.includes('INSERT INTO AGENT_LETTERS')) {
      // params: week_key, generated_at, letter_json
      if (!this.agentLetters.some(l => l.week_key === params[0])) {
        this.agentLetters.push({ week_key: params[0], generated_at: params[1],
          letter_json: params[2] });
      }
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM AGENT_LETTERS')) {
      if (cmd.includes('WHERE WEEK_KEY')) {
        return [this.agentLetters.filter(l => l.week_key === params[0]).map(r => ({ ...r })), []];
      }
      const rows = [...this.agentLetters]
        .sort((a, b) => String(b.week_key).localeCompare(String(a.week_key)))
        .slice(0, 52)
        .map(({ week_key, generated_at }) => ({ week_key, generated_at }));
      return [rows, []];
    }

    // -- USER ALERT TRIPS (the bot's Telegram delivery queue) --
    // Checked before USER ALERTS: 'USER_ALERT_TRIPS' must never fall through
    // to a substring match on 'USER_ALERT'.
    if (cmd.includes('INSERT INTO USER_ALERT_TRIPS')) {
      // params: alert_id, user_id, title, body, value, tripped_at
      this.userAlertTrips.push({
        id: this._nextAlertTripId++, alert_id: params[0], user_id: params[1],
        title: params[2], body: params[3], value: params[4], tripped_at: params[5],
        tg_delivered_at: null, tg_result: null,
      });
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('UPDATE USER_ALERT_TRIPS')) {
      // params: tg_delivered_at, tg_result, id — stamps an UNDELIVERED row once
      const t = this.userAlertTrips.find(x => x.id === params[2] && x.tg_delivered_at === null);
      if (!t) return [{ affectedRows: 0 }, []];
      t.tg_delivered_at = params[0]; t.tg_result = params[1];
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM USER_ALERT_TRIPS')) {
      // the pending read: undelivered rows whose person has a telegram id,
      // and -- when the statement says so, as lib/alerts.js does -- one
      // that is still LINKED. A disconnected chat gets no trip.
      const linkedOnly = cmd.includes('TELEGRAM_LINKED = 1')
        || cmd.includes('TELEGRAM_LINKED = TRUE');
      const rows = this.userAlertTrips
        .filter(t => t.tg_delivered_at === null)
        .map(t => {
          const u = this.users.find(x => x.id === t.user_id);
          return u && u.telegram_id && (!linkedOnly || !!u.telegram_linked)
            ? { id: t.id, alert_id: t.alert_id, title: t.title, body: t.body,
                tripped_at: t.tripped_at, telegram_id: u.telegram_id }
            : null;
        })
        .filter(Boolean)
        .sort((a, b) => a.id - b.id)
        .slice(0, 200);
      return [rows, []];
    }

    // -- USER ALERTS (custom "tell me when…" tripwires; one-shot) --
    // Checked before USERS handlers: 'USER_ALERTS' must never fall through
    // to a substring match on 'USERS'.
    if (cmd.includes('INSERT INTO USER_ALERTS')) {
      // params: user_id, symbol, metric, op, threshold, mode, cooldown_min, created_at
      this.userAlerts.push({
        id: this._nextAlertId++, user_id: params[0], symbol: params[1],
        metric: params[2], op: params[3], threshold: params[4],
        mode: params[5], cooldown_min: params[6],
        active: 1, trigger_price: null, created_at: params[7], triggered_at: null,
      });
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM USER_ALERTS') && cmd.includes('COUNT(*)')) {
      const n = this.userAlerts.filter(
        a => a.user_id === params[0] && a.active === 1).length;
      return [[{ n }], []];
    }
    if (cmd.includes('UPDATE USER_ALERTS')) {
      // Two shapes share the params (triggered_at, trigger_price, id [, cutoff]):
      //  one-shot disarm  … SET ACTIVE = 0, …          WHERE id AND active = 1
      //  recurring restamp … SET triggered_at, … WHERE id AND active = 1
      //                      AND (triggered_at IS NULL OR triggered_at <= ?)
      const a = this.userAlerts.find(x => x.id === params[2] && x.active === 1);
      if (!a) return [{ affectedRows: 0 }, []];
      if (cmd.includes('ACTIVE = 0')) {
        a.active = 0;
      } else if (params.length > 3) {
        // cooldown guard: only restamp if the last fire is old enough
        const cutoff = new Date(params[3]).getTime();
        const last = a.triggered_at ? new Date(a.triggered_at).getTime() : null;
        if (last !== null && last > cutoff) return [{ affectedRows: 0 }, []];
      }
      a.triggered_at = params[0]; a.trigger_price = params[1];
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('DELETE FROM USER_ALERTS')) {
      // params: id, user_id (own rows only)
      const before = this.userAlerts.length;
      this.userAlerts = this.userAlerts.filter(
        a => !(a.id === params[0] && a.user_id === params[1]));
      return [{ affectedRows: before - this.userAlerts.length }, []];
    }
    if (cmd.includes('FROM USER_ALERTS')) {
      if (cmd.includes('WHERE USER_ID')) {
        const rows = this.userAlerts.filter(a => a.user_id === params[0])
          .sort((a, b) => b.id - a.id).slice(0, 50);
        return [rows.map(r => ({ ...r })), []];
      }
      // engine sweep: WHERE active = 1
      return [this.userAlerts.filter(a => a.active === 1).map(r => ({ ...r })), []];
    }

    // -- USER STRATEGIES (user-authored marketplace strategies; config only) --
    // Placed before USERS handlers so a substring match on 'USERS' can't swallow
    // these ('USER_STRATEGIES' shares the 'USER' prefix). No dollar fields (§4).
    if (cmd.includes('INSERT INTO USER_STRATEGIES')) {
      // params: user_id, slug, name, tagline, how, icon, rules, risk_label, regime, horizon, created_at, updated_at
      this.userStrategies.push({
        id: this._nextStrategyId++, user_id: params[0], slug: params[1], name: params[2],
        tagline: params[3], how: params[4], icon: params[5], rules: params[6],
        risk_label: params[7], regime: params[8], horizon: params[9],
        visibility: 'draft', published_at: null, created_at: params[10], updated_at: params[11],
      });
      return [{ affectedRows: 1, insertId: this._nextStrategyId - 1 }, []];
    }
    if (cmd.includes('FROM USER_STRATEGIES') && cmd.includes('COUNT(*)')) {
      const pub = cmd.includes("VISIBILITY = 'PUBLIC'");
      const n = this.userStrategies.filter(
        s => s.user_id === params[0] && (!pub || s.visibility === 'public')).length;
      return [[{ n }], []];
    }
    if (cmd.includes('UPDATE USER_STRATEGIES')) {
      if (cmd.includes('SET VISIBILITY')) {
        if (cmd.includes('PUBLISHED_AT')) {
          // publish — params: updated_at, published_at, id, user_id.
          // COALESCE semantics: the FIRST publish date sticks forever, so no
          // publish/unpublish cycle can ever buy a fresher position.
          const s = this.userStrategies.find(x => x.id === params[2] && x.user_id === params[3]);
          if (!s) return [{ affectedRows: 0 }, []];
          s.visibility = 'public'; s.updated_at = params[0];
          if (!s.published_at) s.published_at = params[1];
          return [{ affectedRows: 1 }, []];
        }
        // unpublish — params: visibility, updated_at, id, user_id
        const s = this.userStrategies.find(x => x.id === params[2] && x.user_id === params[3]);
        if (!s) return [{ affectedRows: 0 }, []];
        s.visibility = params[0]; s.updated_at = params[1];
        return [{ affectedRows: 1 }, []];
      }
      // full-row edit — params: name, tagline, how, icon, rules, risk_label, regime, horizon, updated_at, id, user_id
      const s = this.userStrategies.find(x => x.id === params[9] && x.user_id === params[10]);
      if (!s) return [{ affectedRows: 0 }, []];
      s.name = params[0]; s.tagline = params[1]; s.how = params[2]; s.icon = params[3];
      s.rules = params[4]; s.risk_label = params[5]; s.regime = params[6]; s.horizon = params[7];
      s.updated_at = params[8];
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('DELETE FROM USER_STRATEGIES')) {
      // params: id, user_id (own rows only)
      const before = this.userStrategies.length;
      this.userStrategies = this.userStrategies.filter(
        s => !(s.id === params[0] && s.user_id === params[1]));
      return [{ affectedRows: before - this.userStrategies.length }, []];
    }
    if (cmd.includes('FROM USER_STRATEGIES')) {
      if (cmd.includes('AND USER_ID')) {
        // getById: WHERE id = ? AND user_id = ?
        const rows = this.userStrategies.filter(s => s.id === params[0] && s.user_id === params[1]);
        return [rows.map(r => ({ ...r })), []];
      }
      if (cmd.includes('WHERE USER_ID')) {
        const rows = this.userStrategies.filter(s => s.user_id === params[0])
          .sort((a, b) => b.id - a.id).slice(0, 50);
        return [rows.map(r => ({ ...r })), []];
      }
      if (cmd.includes('WHERE SLUG')) {
        const rows = this.userStrategies.filter(
          s => s.slug === params[0] && s.visibility === 'public');
        return [rows.map(r => ({ ...r })), []];
      }
      // public list: WHERE visibility = 'public' ... LIMIT <n> (inline — a
      // bound LIMIT is ER_WRONG_ARGUMENTS on real MySQL, and now here too)
      const lm = cmd.match(/LIMIT\s+(\d+)/);
      const rows = this.userStrategies.filter(s => s.visibility === 'public')
        .sort((a, b) => new Date(b.published_at || b.created_at) - new Date(a.published_at || a.created_at))
        .slice(0, lm ? Number(lm[1]) : 120);
      return [rows.map(r => ({ ...r })), []];
    }

    // -- PAPER TRADING ARENA (virtual accounts; §4: no real funds ever) --
    if (cmd.includes('INSERT INTO ARENA_ACCOUNTS')) {
      // params: user_id, balance, created_at
      if (!this.arenaAccounts[params[0]]) {
        this.arenaAccounts[params[0]] = { user_id: params[0], balance: params[1], created_at: params[2] };
      }
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('UPDATE ARENA_ACCOUNTS')) {
      // params: balance, user_id
      const a = this.arenaAccounts[params[1]];
      if (!a) return [{ affectedRows: 0 }, []];
      a.balance = params[0];
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM ARENA_ACCOUNTS')) {
      if (cmd.includes('WHERE USER_ID')) {
        const a = this.arenaAccounts[params[0]];
        return [a ? [{ ...a }] : [], []];
      }
      // leaderboard: all accounts
      return [Object.values(this.arenaAccounts).map(a => ({ ...a })), []];
    }
    if (cmd.includes('INSERT INTO ARENA_POSITIONS')) {
      // Two shapes: legacy (user_id, symbol, direction, entry, margin,
      // leverage, source, tp, sl, opened_at) and sealed — same prefix with
      // (trade_key, seal, seal_payload, sealed_at) between sl and opened_at.
      const sealed = cmd.includes('TRADE_KEY');
      this.arenaPositions.push({
        id: this._nextArenaPosId++, user_id: params[0], symbol: params[1],
        direction: params[2], entry: params[3], margin: params[4],
        leverage: params[5], source: params[6] || 'manual',
        tp: params[7] == null ? null : params[7], sl: params[8] == null ? null : params[8],
        trade_key: sealed ? params[9] : null,
        seal: sealed ? params[10] : null,
        seal_payload: sealed ? params[11] : null,
        sealed_at: sealed ? params[12] : null,
        opened_at: sealed ? params[13] : params[9],
        signal_key: cmd.includes('AGENT_SLUG') ? params[14] : null,
        agent_slug: cmd.includes('AGENT_SLUG') ? params[15] : null,
      });
      return [{ affectedRows: 1, insertId: this._nextArenaPosId - 1 }, []];
    }
    if (cmd.includes('INSERT INTO ARENA_FOLLOWS')) {
      // upsert — params: user_id, enabled, margin, leverage, last_signal_id, created_at
      this.arenaFollows[params[0]] = { user_id: params[0], enabled: params[1],
        margin: params[2], leverage: params[3], last_signal_id: params[4], created_at: params[5] };
      return [{ affectedRows: 1 }, []];
    }
    // -- USER WATCHLIST (starred symbols; UNIQUE(user_id, symbol)) --
    if (cmd.includes('INSERT INTO USER_WATCHLIST')) {
      // params: user_id, symbol, created_at
      if (!this.watchlist.some(w => w.user_id === params[0] && w.symbol === params[1])) {
        this.watchlist.push({ user_id: params[0], symbol: params[1], created_at: params[2] });
      }
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('DELETE FROM USER_WATCHLIST')) {
      // params: user_id, symbol
      const before = this.watchlist.length;
      this.watchlist = this.watchlist.filter(
        w => !(w.user_id === params[0] && w.symbol === params[1]));
      return [{ affectedRows: before - this.watchlist.length }, []];
    }
    if (cmd.includes('FROM USER_WATCHLIST')) {
      if (cmd.includes('WHERE USER_ID')) {
        const rows = this.watchlist.filter(w => w.user_id === params[0]);
        return [rows.map(r => ({ ...r })), []];
      }
      return [this.watchlist.map(r => ({ ...r })), []];   // pattern watch: everyone
    }
    if (cmd.includes('UPDATE ARENA_FOLLOWS')) {
      // params: last_signal_id, user_id[, expected last_signal_id]. With the
      // third, a compare-and-set: the claim lands only on the cursor it read,
      // as MySQL's WHERE does, so two sweeps cannot both claim one stretch.
      const f = this.arenaFollows[params[1]];
      if (!f) return [{ affectedRows: 0 }, []];
      if (cmd.includes('AND LAST_SIGNAL_ID = ?')
          && Number(f.last_signal_id || 0) !== Number(params[2])) {
        return [{ affectedRows: 0 }, []];
      }
      f.last_signal_id = params[0];
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM ARENA_FOLLOWS') && cmd.includes('ENABLED = 1')) {
      // The minute sweep: every follower who has it on.
      const rows = Object.values(this.arenaFollows).filter(f => Number(f.enabled) === 1);
      return [rows.map(f => ({ user_id: f.user_id })), []];
    }
    if (cmd.includes('FROM ARENA_FOLLOWS')) {
      const f = this.arenaFollows[params[0]];
      return [f ? [{ ...f }] : [], []];
    }
    if (cmd.includes('UPDATE ARENA_POSITIONS')) {
      if (cmd.includes('TRAIL_PCT = ?')) {
        // Exit edit with trail: SET tp = ?, sl = ?, trail_pct = ?, exits_edited = 1
        //                       WHERE id = ? AND user_id = ?
        const pos = this.arenaPositions.find(p => p.id === params[3] && p.user_id === params[4]);
        if (pos) { pos.tp = params[0]; pos.sl = params[1]; pos.trail_pct = params[2]; pos.exits_edited = 1; }
        return [{ affectedRows: pos ? 1 : 0 }, []];
      }
      if (cmd.includes('SET SL = ?')) {
        // Trail ratchet (mechanical): SET sl = ? WHERE id = ? AND user_id = ?
        const pos = this.arenaPositions.find(p => p.id === params[1] && p.user_id === params[2]);
        if (pos) pos.sl = params[0];
        return [{ affectedRows: pos ? 1 : 0 }, []];
      }
      // Legacy exit edit: SET tp = ?, sl = ?, exits_edited = 1 WHERE id = ? AND user_id = ?
      const pos = this.arenaPositions.find(p => p.id === params[2] && p.user_id === params[3]);
      if (pos) { pos.tp = params[0]; pos.sl = params[1]; pos.exits_edited = 1; }
      return [{ affectedRows: pos ? 1 : 0 }, []];
    }
    if (cmd.includes('DELETE FROM ARENA_POSITIONS')) {
      // params: id, user_id (own rows only)
      const before = this.arenaPositions.length;
      this.arenaPositions = this.arenaPositions.filter(
        p => !(p.id === params[0] && p.user_id === params[1]));
      return [{ affectedRows: before - this.arenaPositions.length }, []];
    }
    if (cmd.includes('FROM ARENA_POSITIONS') && cmd.includes('WHERE AGENT_SLUG')) {
      return [[{ n: this.arenaPositions.filter(x => x.agent_slug === params[0]).length }], []];
    }
    if (cmd.includes('FROM ARENA_POSITIONS')) {
      if (cmd.includes('WHERE TRADE_KEY')) {
        // Provable Calls verify: one open position by its receipt key
        const rows = this.arenaPositions.filter(p => p.trade_key === params[0]);
        return [rows.map(r => ({ ...r })), []];
      }
      if (cmd.includes('SEALED_AT >=')) {
        // Daily seal roots: seals minted inside one UTC day window
        const lo = new Date(params[0]).getTime(), hi = new Date(params[1]).getTime();
        const rows = this.arenaPositions.filter(p => p.sealed_at
          && new Date(p.sealed_at).getTime() >= lo && new Date(p.sealed_at).getTime() < hi);
        return [rows.map(r => ({ ...r })), []];
      }
      if (cmd.includes('WHERE ID')) {
        // params: id, user_id
        const rows = this.arenaPositions.filter(p => p.id === params[0] && p.user_id === params[1]);
        return [rows.map(r => ({ ...r })), []];
      }
      if (cmd.includes('WHERE USER_ID')) {
        const rows = this.arenaPositions.filter(p => p.user_id === params[0])
          .sort((a, b) => b.id - a.id);
        return [rows.map(r => ({ ...r })), []];
      }
      // leaderboard: all open positions
      return [this.arenaPositions.map(r => ({ ...r })), []];
    }
    if (cmd.includes('INSERT INTO ARENA_TRADES')) {
      // Two shapes: legacy (user_id, symbol, direction, entry, exit_price,
      // margin, leverage, pnl, reason, opened_at, closed_at) and sealed —
      // (trade_key, seal, seal_payload, sealed_at) between reason and opened_at.
      const sealed = cmd.includes('TRADE_KEY');
      this.arenaTrades.push({
        id: this._nextArenaTradeId++, user_id: params[0], symbol: params[1],
        direction: params[2], entry: params[3], exit_price: params[4],
        margin: params[5], leverage: params[6], pnl: params[7],
        reason: params[8],
        trade_key: sealed ? params[9] : null,
        seal: sealed ? params[10] : null,
        seal_payload: sealed ? params[11] : null,
        sealed_at: sealed ? params[12] : null,
        opened_at: sealed ? params[13] : params[9],
        closed_at: sealed ? params[14] : params[10],
        signal_key: cmd.includes('AGENT_SLUG') ? params[15] : null,
        agent_slug: cmd.includes('AGENT_SLUG') ? params[16] : null,
        // Appended LAST in the column list so every position above is
        // unchanged and the two older shapes keep working untouched.
        source: cmd.includes('SOURCE') ? (params[17] || 'manual') : 'manual',
      });
      return [{ affectedRows: 1, insertId: this._nextArenaTradeId - 1 }, []];
    }
    if (cmd.includes('INSERT INTO ARENA_SEASONS')) {
      // Two shapes: (name, starts, ends, created) legacy, or with RULES at
      // index 3 — (name, starts, ends, rules, created).
      const hasRules = cmd.includes('RULES');
      this.arenaSeasons.push({ id: this._nextArenaSeasonId++, name: params[0],
        starts_at: params[1], ends_at: params[2],
        rules: hasRules ? params[3] : null,
        created_at: hasRules ? params[4] : params[3] });
      return [{ affectedRows: 1, insertId: this._nextArenaSeasonId - 1 }, []];
    }
    if (cmd.includes('UPDATE ARENA_SEASONS')) {
      // ceremony flags — params: value(1), id  (SET announced_live / announced_end)
      // or the operator's rename — params: name, id  (SET name)
      const srow = this.arenaSeasons.find(x => x.id === params[1]);
      if (!srow) return [{ affectedRows: 0 }, []];
      if (cmd.includes('ANNOUNCED_LIVE')) srow.announced_live = params[0];
      if (cmd.includes('ANNOUNCED_END')) srow.announced_end = params[0];
      if (cmd.includes('SET NAME = ?')) srow.name = params[0];   // operator rename
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM ARENA_SEASONS')) {
      // newest first — the route picks the relevant one
      const rows = this.arenaSeasons.slice().sort((a, b) => b.id - a.id);
      return [rows.map(r => ({ ...r })), []];
    }
    if (cmd.includes('FROM ARENA_TRADES') && cmd.includes('WHERE AGENT_SLUG')) {
      // Per-agent record: attributed closes, newest first.
      const rows = this.arenaTrades.filter(t => t.agent_slug === params[0])
        .sort((a, b) => new Date(b.closed_at) - new Date(a.closed_at)).slice(0, 500);
      return [rows.map(r => ({ ...r })), []];
    }
    if (cmd.includes('FROM ARENA_TRADES')) {
      if (cmd.includes('WHERE TRADE_KEY')) {
        // Provable Calls verify: one closed trade by its receipt key
        const rows = this.arenaTrades.filter(t => t.trade_key === params[0]);
        return [rows.map(r => ({ ...r })), []];
      }
      if (cmd.includes('SEALED_AT >=')) {
        // Daily seal roots: seals minted inside one UTC day window
        const lo = new Date(params[0]).getTime(), hi = new Date(params[1]).getTime();
        const rows = this.arenaTrades.filter(t => t.sealed_at
          && new Date(t.sealed_at).getTime() >= lo && new Date(t.sealed_at).getTime() < hi);
        return [rows.map(r => ({ ...r })), []];
      }
      if (cmd.includes('COUNT(*)') && cmd.includes('CLOSED_AT >=')) {
        // tape pulse: WHERE closed_at >= ? (single cutoff, count only)
        const lo = new Date(params[0]).getTime();
        const n = this.arenaTrades.filter(
          t => new Date(t.closed_at).getTime() >= lo).length;
        return [[{ n }], []];
      }
      if (cmd.includes('USER_ID = ?') && cmd.includes('CLOSED_AT >=') && cmd.includes('CLOSED_AT <')) {
        // learn diary: the caller's closes inside ONE UTC day window. Must be
        // matched BEFORE the single-cutoff branch below — falling through
        // there would silently ignore the upper bound and attach every close
        // since `lo` to the diary day.
        const lo = new Date(params[1]).getTime(), hi = new Date(params[2]).getTime();
        const rows = this.arenaTrades.filter(t => t.user_id === params[0]
          && new Date(t.closed_at).getTime() >= lo
          && new Date(t.closed_at).getTime() < hi);
        return [rows.map(r => ({ ...r })), []];
      }
      if (cmd.includes('USER_ID = ?') && cmd.includes('CLOSED_AT >=')) {
        // welcome-back digest: the caller's own closes in the half-open
        // window [lo, hi) -- see the signals count above.
        const lo = new Date(params[1]).getTime();
        const hi = cmd.includes('CLOSED_AT <') ? new Date(params[2]).getTime() : Infinity;
        const rows = this.arenaTrades.filter(t => {
          const c = new Date(t.closed_at).getTime();
          return t.user_id === params[0] && c >= lo && c < hi;
        });
        return [rows.map(r => ({ ...r })), []];
      }
      if (cmd.includes('CLOSED_AT >=')) {
        // season window: WHERE closed_at >= ? AND closed_at <= ?
        const lo = new Date(params[0]).getTime(), hi = new Date(params[1]).getTime();
        const rows = this.arenaTrades.filter(t => {
          const c = new Date(t.closed_at).getTime();
          return c >= lo && c <= hi;
        });
        return [rows.map(r => ({ ...r })), []];
      }
      if (cmd.includes('COUNT(*)') && cmd.includes('GROUP BY USER_ID')) {
        // Two shapes: all closes, and receipt-backed closes only (leaderboard
        // 🔏 badge). The sealed filter must be honored BEFORE the generic count.
        const sealedOnly = cmd.includes('SEAL IS NOT NULL');
        const counts = {};
        for (const t of this.arenaTrades) {
          if (sealedOnly && !t.seal) continue;
          counts[t.user_id] = (counts[t.user_id] || 0) + 1;
        }
        return [Object.entries(counts).map(([user_id, n]) => ({ user_id: Number(user_id), n })), []];
      }
      if (!cmd.includes('WHERE')) {
        // live tape: newest closes across ALL users (route maps to handles)
        const rows = this.arenaTrades.slice().sort((a, b) => b.id - a.id).slice(0, 40);
        return [rows.map(r => ({ ...r })), []];
      }
      if (cmd.includes('WHERE USER_ID') && !cmd.includes('LIMIT') && !cmd.includes('CLOSED_AT')) {
        // streaks/quests: the user's FULL close history (no cap)
        const rows = this.arenaTrades.filter(t => t.user_id === params[0])
          .sort((a, b) => b.id - a.id);
        return [rows.map(r => ({ ...r })), []];
      }
      // history: WHERE user_id = ? ORDER BY id DESC LIMIT 30
      const rows = this.arenaTrades.filter(t => t.user_id === params[0])
        .sort((a, b) => b.id - a.id).slice(0, 30);
      return [rows.map(r => ({ ...r })), []];
    }

    // -- SEAL ROOT ANCHORS (one per day and chain; Base and the DogeOS testnet, 2026-10-19) --
    if (cmd.includes('INSERT IGNORE INTO SEAL_ROOT_ANCHORS')) {
      // params: day, chain, tx, from_addr, block_time, verified_at — first write per (day, chain) wins
      const dup = this.sealRootAnchors.some(r => r.day === params[0] && r.chain === params[1]);
      if (!dup) {
        this.sealRootAnchors.push({ day: params[0], chain: params[1], tx: params[2],
          from_addr: params[3], block_time: params[4], verified_at: params[5] });
      }
      return [{ affectedRows: dup ? 0 : 1 }, []];
    }
    if (cmd.includes('FROM SEAL_ROOT_ANCHORS')) {
      return [this.sealRootAnchors.filter(r => r.day === params[0]).map(r => ({ ...r })), []];
    }

    // -- SEAL ROOT OTS (the day's root timestamped in Bitcoin through OpenTimestamps, 2026-10-21) --
    if (cmd.includes('INSERT IGNORE INTO SEAL_ROOT_OTS')) {
      // params: day, root, proof, calendars, submitted_at — first write per day wins
      const dup = this.sealRootOts.some(r => r.day === params[0]);
      if (!dup) {
        this.sealRootOts.push({ day: params[0], root: params[1], proof: params[2], calendars: params[3],
          bitcoin_height: null, block_time: null, submitted_at: params[4], checked_at: null });
      }
      return [{ affectedRows: dup ? 0 : 1 }, []];
    }
    if (cmd.includes('UPDATE SEAL_ROOT_OTS')) {
      // params: proof, bitcoin_height, block_time, checked_at, day, root
      const r = this.sealRootOts.find(x => x.day === params[4] && x.root === params[5]);
      if (!r) return [{ affectedRows: 0 }, []];
      Object.assign(r, { proof: params[0], bitcoin_height: params[1], block_time: params[2], checked_at: params[3] });
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM SEAL_ROOT_OTS WHERE DAY = ?')) {
      return [this.sealRootOts.filter(r => r.day === params[0]).map(r => ({ ...r })), []];
    }
    if (cmd.includes('FROM SEAL_ROOT_OTS')) {
      // the job's list: not yet in a Bitcoin block, newest first
      return [this.sealRootOts.filter(r => r.bitcoin_height == null)
        .sort((a, b) => (a.day < b.day ? 1 : -1)).slice(0, 14).map(r => ({ ...r })), []];
    }

    // -- SEAL ROOTS (Provable Calls v3 — one immutable Merkle root per UTC day) --
    if (cmd.includes('UPDATE SEAL_ROOTS')) {
      // Anchor record: SET anchor_tx = ?, anchored_at = ? WHERE day = ? AND anchor_tx IS NULL
      // First anchor wins — an anchored root is immutable like the root itself.
      const row = this.sealRoots.find(r => r.day === params[2] && r.anchor_tx == null);
      if (row) { row.anchor_tx = params[0]; row.anchored_at = params[1]; }
      return [{ affectedRows: row ? 1 : 0 }, []];
    }
    if (cmd.includes('INSERT INTO SEAL_ROOTS')) {
      // params: day, root, seal_count, leaves, computed_at — first write wins (immutable)
      if (!this.sealRoots.some(r => r.day === params[0])) {
        this.sealRoots.push({ day: params[0], root: params[1],
          seal_count: params[2], leaves: params[3], computed_at: params[4] });
      }
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM SEAL_ROOTS')) {
      if (cmd.includes('WHERE DAY')) {
        return [this.sealRoots.filter(r => r.day === params[0]).map(r => ({ ...r })), []];
      }
      const rows = this.sealRoots.slice().sort((a, b) => (a.day < b.day ? 1 : -1));
      return [rows.map(r => ({ ...r })), []];
    }

    // -- ARENA API KEYS --
    //
    // These branches did not exist. `lib/arena_keys.js` was therefore
    // unreachable under the shim, so mint/verify/bind/revoke — the entire
    // credential path an autonomous agent authenticates with — had never been
    // exercised by a test, only source-scanned. That is the distinction
    // CLAUDE.md draws between code being PRESENT and code being REACHED, and
    // the arena_open MCP tool sits behind it.
    //
    // Ordered specific-first: the UPDATEs share a table name, so a looser
    // branch above a tighter one would shadow it.
    if (cmd.includes('INSERT INTO ARENA_API_KEYS')) {
      // params: user_id, key_hash, label, created_at
      if (this.arenaApiKeys.some((k) => k.key_hash === params[1])) {
        const err = new Error("Duplicate entry for key 'uniq_arena_key_hash'");
        err.code = 'ER_DUP_ENTRY';
        throw err;
      }
      this.arenaApiKeys.push({
        id: this._nextArenaKeyId++, user_id: params[0], key_hash: params[1],
        label: params[2] || '', created_at: params[3],
        last_used_at: null, revoked_at: null, agent_slug: null,
      });
      return [{ affectedRows: 1, insertId: this._nextArenaKeyId - 1 }, []];
    }
    if (cmd.includes('UPDATE ARENA_API_KEYS')) {
      const live = (k) => k.revoked_at == null;
      if (cmd.includes('SET LAST_USED_AT')) {
        const k = this.arenaApiKeys.find((x) => x.id === params[1]);
        if (k) k.last_used_at = params[0];
        return [{ affectedRows: k ? 1 : 0 }, []];
      }
      if (cmd.includes('SET AGENT_SLUG = NULL')) {
        const k = this.arenaApiKeys.find((x) => x.id === params[0] && x.user_id === params[1]);
        if (k) k.agent_slug = null;
        return [{ affectedRows: k ? 1 : 0 }, []];
      }
      if (cmd.includes('SET AGENT_SLUG')) {
        const k = this.arenaApiKeys.find((x) => x.id === params[1] && x.user_id === params[2]);
        if (k) k.agent_slug = params[0];
        return [{ affectedRows: k ? 1 : 0 }, []];
      }
      if (cmd.includes('SET REVOKED_AT')) {
        const k = this.arenaApiKeys.find(
          (x) => x.id === params[1] && x.user_id === params[2] && live(x));
        if (k) k.revoked_at = params[0];
        return [{ affectedRows: k ? 1 : 0 }, []];
      }
      return [{ affectedRows: 0 }, []];
    }
    if (cmd.includes('FROM ARENA_API_KEYS')) {
      const live = this.arenaApiKeys.filter((k) => k.revoked_at == null);
      if (cmd.includes('COUNT(*)')) {
        return [[{ n: live.filter((k) => k.user_id === params[0]).length }], []];
      }
      if (cmd.includes('WHERE KEY_HASH')) {
        return [live.filter((k) => k.key_hash === params[0]).map((k) => ({ ...k })), []];
      }
      if (cmd.includes('WHERE ID = ? AND USER_ID')) {
        return [live.filter((k) => k.id === params[0] && k.user_id === params[1])
          .map((k) => ({ ...k })), []];
      }
      if (cmd.includes('WHERE USER_ID')) {
        return [live.filter((k) => k.user_id === params[0])
          .sort((a, b) => b.id - a.id).map((k) => ({ ...k })), []];
      }
      return [live.map((k) => ({ ...k })), []];
    }

    // -- SCAN SEALS (pre-signature receipts; UNIQUE on scan_key) --
    if (cmd.includes('INSERT INTO SCAN_SEALS')) {
      // params: scan_key, user_id, agent_slug, tool, seal, seal_payload, sealed_at
      if (this.scanSeals.some((s) => s.scan_key === params[0])) {
        const err = new Error("Duplicate entry for key 'uniq_scan_key'");
        err.code = 'ER_DUP_ENTRY';
        throw err;
      }
      this.scanSeals.push({
        id: this._nextScanSealId++, scan_key: params[0],
        user_id: params[1] == null ? null : params[1],
        agent_slug: params[2] == null ? null : params[2],
        tool: params[3], seal: params[4], seal_payload: params[5],
        sealed_at: params[6],
      });
      return [{ affectedRows: 1, insertId: this._nextScanSealId - 1 }, []];
    }
    if (cmd.includes('FROM SCAN_SEALS')) {
      if (cmd.includes('WHERE SCAN_KEY')) {
        return [this.scanSeals.filter((s) => s.scan_key === params[0])
          .map((s) => ({ ...s })), []];
      }
      // The daily sweep: SELECT seal ... WHERE sealed_at >= ? AND < ?
      if (cmd.includes('WHERE SEALED_AT')) {
        const lo = new Date(params[0]).getTime(), hi = new Date(params[1]).getTime();
        return [this.scanSeals
          .filter((s) => s.sealed_at && new Date(s.sealed_at).getTime() >= lo
                      && new Date(s.sealed_at).getTime() < hi)
          .map((s) => ({ seal: s.seal })), []];
      }
      if (cmd.includes('WHERE AGENT_SLUG')) {
        return [this.scanSeals.filter((s) => s.agent_slug === params[0])
          .sort((a, b) => b.id - a.id).map((s) => ({ ...s })), []];
      }
      if (cmd.includes('WHERE USER_ID')) {
        return [this.scanSeals.filter((s) => s.user_id === params[0])
          .sort((a, b) => b.id - a.id).map((s) => ({ ...s })), []];
      }
      return [this.scanSeals.map((s) => ({ ...s })), []];
    }

    // -- AGENTS (claimed slugs; UNIQUE on slug) --
    //
    // The UNIQUE index is modelled rather than assumed. lib/agents.js checks
    // availability and then inserts, and relies on the index to arbitrate two
    // concurrent claims — a shim that accepted the second write would let a
    // test pass against a race that production refuses, which is exactly the
    // blindfold the LIMIT branch above exists to prevent.
    if (cmd.includes('INSERT INTO AGENTS')) {
      // params: slug, user_id, display_name, seal, seal_payload, sealed_at, created_at
      if (this.agents.some((a) => a.slug === params[0])) {
        const err = new Error("Duplicate entry for key 'uniq_agent_slug'");
        err.code = 'ER_DUP_ENTRY';
        throw err;
      }
      this.agents.push({
        id: this._nextAgentId++, slug: params[0], user_id: params[1],
        display_name: params[2] == null ? null : params[2], seal: params[3],
        seal_payload: params[4], sealed_at: params[5], created_at: params[6],
      });
      return [{ affectedRows: 1, insertId: this._nextAgentId - 1 }, []];
    }
    if (cmd.includes('FROM AGENTS')) {
      if (cmd.includes('COUNT(*)')) {
        return [[{ n: this.agents.filter((a) => a.user_id === params[0]).length }], []];
      }
      // The ownership question — slug AND user together, never either alone.
      if (cmd.includes('WHERE SLUG = ? AND USER_ID')) {
        return [this.agents.filter((a) => a.slug === params[0] && a.user_id === params[1])
          .map((a) => ({ ...a })), []];
      }
      if (cmd.includes('WHERE SLUG')) {
        return [this.agents.filter((a) => a.slug === params[0]).map((a) => ({ ...a })), []];
      }
      if (cmd.includes('WHERE USER_ID')) {
        return [this.agents.filter((a) => a.user_id === params[0])
          .sort((a, b) => b.id - a.id).map((a) => ({ ...a })), []];
      }
      // seal_roots' daily sweep: SELECT seal FROM agents WHERE sealed_at >= ? AND < ?
      if (cmd.includes('WHERE SEALED_AT')) {
        const lo = new Date(params[0]).getTime(), hi = new Date(params[1]).getTime();
        return [this.agents
          .filter((a) => a.sealed_at && new Date(a.sealed_at).getTime() >= lo
                      && new Date(a.sealed_at).getTime() < hi)
          .map((a) => ({ seal: a.seal })), []];
      }
      return [this.agents.map((a) => ({ ...a })), []];
    }

    // -- PUSH SUBSCRIPTIONS (web push; UPSERT by endpoint) --
    if (cmd.includes('INSERT INTO PUSH_SUBSCRIPTIONS')) {
      // params: user_id, endpoint, keys_json
      const i = this.pushSubs.findIndex(s => s.endpoint === params[1]);
      if (i >= 0) {
        this.pushSubs[i].user_id = params[0];
        this.pushSubs[i].keys_json = params[2];
      } else {
        this.pushSubs.push({ id: this._nextPushSubId++, user_id: params[0],
          endpoint: params[1], keys_json: params[2], created_at: new Date() });
      }
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('DELETE FROM PUSH_SUBSCRIPTIONS')) {
      if (cmd.includes('ORDER BY ID ASC')) {          // drop oldest for user
        const mine = this.pushSubs.filter(s => s.user_id === params[0])
          .sort((a, b) => a.id - b.id);
        if (mine.length) this.pushSubs = this.pushSubs.filter(s => s.id !== mine[0].id);
      } else if (cmd.includes('AND ENDPOINT')) {      // user-scoped unsubscribe
        this.pushSubs = this.pushSubs.filter(
          s => !(s.user_id === params[0] && s.endpoint === params[1]));
      } else {                                        // prune by endpoint (410)
        this.pushSubs = this.pushSubs.filter(s => s.endpoint !== params[0]);
      }
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM PUSH_SUBSCRIPTIONS') && cmd.includes('COUNT(*)')) {
      return [[{ n: this.pushSubs.filter(s => s.user_id === params[0]).length }], []];
    }
    if (cmd.includes('FROM PUSH_SUBSCRIPTIONS')) {
      const rows = cmd.includes('WHERE USER_ID')
        ? this.pushSubs.filter(s => s.user_id === params[0])
        : [...this.pushSubs].sort((a, b) => b.id - a.id);
      return [rows.map(s => ({ ...s })), []];
    }

    // -- COPY SUBSCRIPTIONS (strategy-agent follows; UNIQUE user_id+agent_id) --
    if (cmd.includes('INSERT INTO COPY_SUBSCRIPTIONS')) {
      // params: user_id, agent_id. Idempotent on (user_id, agent_id).
      if (!this.copySubs.some(s => s.user_id === params[0] && s.agent_id === params[1])) {
        this.copySubs.push({ id: this._nextCopySubId++, user_id: params[0],
          agent_id: params[1], created_at: new Date() });
      }
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('DELETE FROM COPY_SUBSCRIPTIONS')) {
      // params: user_id, agent_id (user-scoped unfollow).
      this.copySubs = this.copySubs.filter(
        s => !(s.user_id === params[0] && s.agent_id === params[1]));
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM COPY_SUBSCRIPTIONS') && cmd.includes('GROUP BY AGENT_ID')) {
      const byAgent = new Map();
      for (const sub of this.copySubs) {
        if (!byAgent.has(sub.agent_id)) byAgent.set(sub.agent_id, new Set());
        byAgent.get(sub.agent_id).add(sub.user_id);
      }
      return [[...byAgent.entries()].map(([agent_id, users]) => ({ agent_id, n: users.size })), []];
    }
    if (cmd.includes('FROM COPY_SUBSCRIPTIONS') && cmd.includes('COUNT(*)')) {
      return [[{ n: this.copySubs.filter(s => s.user_id === params[0]).length }], []];
    }
    if (cmd.includes('FROM COPY_SUBSCRIPTIONS')) {
      const rows = this.copySubs.filter(s => s.user_id === params[0])
        .sort((a, b) => a.id - b.id);
      return [rows.map(s => ({ ...s })), []];
    }

    // -- USER PROFILES (per-user agent profile: risk pref, watchlist, prefs) --
    if (cmd.includes('INTO USER_PROFILES')) {
      // params: user_id, risk_pref, watchlist, prefs (UPSERT by user_id)
      this.userProfiles[params[0]] = {
        user_id: params[0], risk_pref: params[1],
        watchlist: params[2], prefs: params[3], updated_at: new Date(),
      };
      return [{ affectedRows: 1 }, []];
    }
    // Topic-push fan-out: ALL profiles (no user_id param). Matched before the
    // single-profile lookup, which requires params[0].
    if (cmd.includes('FROM USER_PROFILES') && cmd.includes('LIMIT 2000')) {
      return [Object.values(this.userProfiles).slice(0, 2000)
        .map(p => ({ user_id: p.user_id, prefs: p.prefs })), []];
    }
    if (cmd.includes('FROM USER_PROFILES')) {
      const p = this.userProfiles[params[0]];
      return [p ? [{ ...p }] : [], []];
    }

    // -- REPORTS CACHE (single-row, like scan_cache) --
    if (cmd.includes('REPLACE INTO REPORTS_CACHE')) {
      this.reportsCache = { reports_json: params[0], updated_at: new Date() };
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM REPORTS_CACHE')) {
      return [this.reportsCache ? [{ ...this.reportsCache }] : [], []];
    }

    // -- FLIGHT CACHE (single-row, same shape) --
    // The ONLY table the suite exercised that the shim did not implement:
    // measured by logging every fall-through across all 2,388 tests, which
    // produced exactly five hits and one table name. Both statements were
    // answered with empty rows, so the Guardian flight recorder wrote to
    // nothing and read back nothing, and every test over it agreed.
    if (cmd.includes('REPLACE INTO FLIGHT_CACHE')) {
      this.flightCache = { id: 1, flight_json: params[0], updated_at: new Date() };
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM FLIGHT_CACHE')) {
      return [this.flightCache ? [{ ...this.flightCache }] : [], []];
    }

    // -- PENDING STANCE (single-row admin request queue) --
    if (cmd.includes('REPLACE INTO PENDING_STANCE')) {
      // params: mode, requested_by, telegram_id
      this.pendingStance = {
        id: 1, mode: params[0], requested_by: params[1],
        telegram_id: params[2], created_at: new Date(),
      };
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('DELETE FROM PENDING_STANCE')) {
      // `WHERE requested_by = ?` comes from account erasure and must clear the
      // row only when it is that person's request. The approval path deletes
      // `WHERE id = 1` and still clears unconditionally.
      if (cmd.includes('REQUESTED_BY')) {
        const mine = this.pendingStance
          && String(this.pendingStance.requested_by) === String(params[0]);
        if (mine) this.pendingStance = null;
        return [{ affectedRows: mine ? 1 : 0 }, []];
      }
      this.pendingStance = null;
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM PENDING_STANCE')) {
      return [this.pendingStance ? [{ ...this.pendingStance }] : [], []];
    }

    // -- AGENT EVENTS (public mind-stream feed; bounded ring) --
    if (cmd.includes('INSERT INTO AGENT_EVENTS')) {
      // params: event_type, severity, symbol, title, body, data_json, created_at
      const row = {
        id: this._nextAgentEventId++,
        event_type: params[0], severity: params[1], symbol: params[2],
        title: params[3], body: params[4], data_json: params[5],
        created_at: params[6] || new Date(),
      };
      this.agentEvents.push(row);
      return [{ insertId: row.id }, []];
    }
    if (cmd.includes('FROM AGENT_EVENTS') && cmd.includes('COUNT(*)')) {
      // welcome-back digest: engine events in the half-open window [lo, hi)
      // -- see the signals count.
      const lo = new Date(params[0]).getTime();
      const hi = cmd.includes('CREATED_AT <') ? new Date(params[1]).getTime() : Infinity;
      const n = this.agentEvents.filter(e => {
        const c = new Date(e.created_at).getTime();
        return c >= lo && c < hi;
      }).length;
      return [[{ n }], []];
    }
    if (cmd.includes('FROM AGENT_EVENTS') && cmd.includes('OFFSET')) {
      // Prune probe: SELECT id ... ORDER BY id DESC LIMIT 1 OFFSET <keep>
      const m = cmd.match(/OFFSET\s+(\d+)/);
      const off = m ? parseInt(m[1]) : 0;
      const sorted = [...this.agentEvents].sort((a, b) => b.id - a.id);
      return [sorted.slice(off, off + 1).map(r => ({ id: r.id })), []];
    }
    if (cmd.includes('DELETE FROM AGENT_EVENTS')) {
      // DELETE ... WHERE id <= ? (ring-buffer prune)
      const cutoff = Number(params[0]);
      this.agentEvents = this.agentEvents.filter(e => e.id > cutoff);
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM AGENT_EVENTS')) {
      const m = cmd.match(/LIMIT\s+(\d+)/);
      const limit = m ? parseInt(m[1]) : 50;
      const rows = [...this.agentEvents].sort((a, b) => b.id - a.id).slice(0, limit);
      return [rows, []];
    }

    // -- BOT SEALING KEY (single row; public half only) --
    if (cmd.includes('INTO BOT_SEALING_KEY')) {
      // params: kid, pem, alg — id is the literal 1 in the SQL.
      this.sealingKey = { kid: params[0], pem: params[1], alg: params[2],
        updated_at: new Date() };
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM BOT_SEALING_KEY')) {
      return [this.sealingKey ? [{ ...this.sealingKey }] : [], []];
    }

    // -- PENDING CREDENTIALS / EXCHANGE STATUS --
    if (cmd.includes('INSERT INTO PENDING_CREDENTIALS')) {
      // params: user_id, telegram_id, exchange(venue), [encrypted_payload] —
      // action is a literal in the SQL ('connect'/'disconnect'). UPSERT by user_id.
      const action = cmd.includes("'DISCONNECT'") ? 'disconnect' : 'connect';
      const row = {
        user_id: params[0], telegram_id: params[1],
        exchange: params[2] || 'bitget', action,
        encrypted_payload: action === 'disconnect' ? null : params[3],
        created_at: new Date(),
      };
      const i = this.pendingCreds.findIndex(p => p.user_id === row.user_id);
      if (i >= 0) this.pendingCreds[i] = { id: this.pendingCreds[i].id, ...row };
      else this.pendingCreds.push({ id: this.pendingCreds.length + 1, ...row });
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('DELETE FROM PENDING_CREDENTIALS')) {
      this.pendingCreds = this.pendingCreds.filter(p => String(p.user_id) !== String(params[0]));
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM PENDING_CREDENTIALS')) {  // SELECT (DELETE handled above)
      if (cmd.includes('WHERE USER_ID')) {
        return [this.pendingCreds.filter(p => String(p.user_id) === String(params[0])), []];
      }
      return [[...this.pendingCreds].sort((a, b) => a.created_at - b.created_at), []];
    }
    if (cmd.includes('INSERT INTO EXCHANGE_VENUE_STATUS')) {
      // params: user_id, exchange(venue), connected, [last_error] — upsert per
      // (user, venue) so multiple connected exchanges coexist. The success
      // path writes a literal NULL in the SQL and passes 3 params; the
      // rejection path passes the reason as a 4th.
      const key = String(params[0]);
      if (!this.exchangeStatus[key] || !Array.isArray(this.exchangeStatus[key])) {
        this.exchangeStatus[key] = [];
      }
      const venue = params[1] || 'bitget';
      const lastError = params.length > 3 ? (params[3] ?? null) : null;
      const row = this.exchangeStatus[key].find(r => r.exchange === venue);
      if (row) {
        row.connected = !!params[2];
        row.last_error = lastError;
      } else {
        this.exchangeStatus[key].push(
          { exchange: venue, connected: !!params[2], last_error: lastError });
      }
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM EXCHANGE_VENUE_STATUS S JOIN USERS U')) {
      // routes/sync.js /credentials/state: connected rows, with the account's
      // Telegram id. Each clause is honoured only when the statement carries
      // it, as MySQL does, so a statement that dropped one reads differently
      // here too.
      const connectedOnly = cmd.includes('S.CONNECTED = 1');
      const linkedOnly = cmd.includes('U.TELEGRAM_LINKED = 1');
      const out = [];
      for (const [uid, rows] of Object.entries(this.exchangeStatus)) {
        const u = this.users.find((x) => String(x.id) === String(uid));
        if (!u || !Array.isArray(rows) || (linkedOnly && !u.telegram_linked)) continue;
        for (const r of rows) {
          if (!connectedOnly || r.connected) {
            out.push({ user_id: u.id, exchange: r.exchange || 'bitget', telegram_id: u.telegram_id });
          }
        }
      }
      return [out, []];
    }
    if (cmd.includes('FROM EXCHANGE_VENUE_STATUS')) {
      const rows = this.exchangeStatus[String(params[0])];
      return [Array.isArray(rows)
        ? rows.map(r => ({ connected: r.connected, exchange: r.exchange || 'bitget',
                           last_error: r.last_error ?? null }))
        : [], []];
    }

    // -- PENDING CONTROLS / USER CONTROLS --
    if (cmd.includes('DELETE FROM PENDING_CONTROLS')) {
      this.pendingControls = this.pendingControls.filter(p => String(p.user_id) !== String(params[0]));
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('INSERT INTO PENDING_CONTROLS')) {
      // params: user_id, telegram_id, live_enabled, max_margin, paused
      const row = { user_id: params[0], telegram_id: params[1],
        live_enabled: params[2], max_margin: params[3], paused: params[4],
        created_at: new Date() };
      const i = this.pendingControls.findIndex(p => String(p.user_id) === String(row.user_id));
      if (i >= 0) this.pendingControls[i] = { id: this.pendingControls[i].id, ...row };
      else this.pendingControls.push({ id: this.pendingControls.length + 1, ...row });
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM PENDING_CONTROLS')) {
      if (cmd.includes('WHERE USER_ID')) {
        return [this.pendingControls.filter(p => String(p.user_id) === String(params[0])), []];
      }
      return [[...this.pendingControls].sort((a, b) => a.created_at - b.created_at), []];
    }
    if (cmd.includes('INSERT INTO USER_CONTROLS')) {
      // params: user_id, live_enabled, max_margin, paused, allowlisted
      this.userControls[params[0]] = {
        live_enabled: !!params[1], max_margin: params[2],
        paused: !!params[3], allowlisted: !!params[4],
      };
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM USER_CONTROLS')) {
      const c = this.userControls[params[0]];
      return [c ? [c] : [], []];
    }
    if (cmd.includes('DELETE FROM PENDING_FLATTEN')) {
      this.pendingFlatten = this.pendingFlatten.filter(p => String(p.user_id) !== String(params[0]));
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('INTO PENDING_FLATTEN')) {
      const row = { user_id: params[0], telegram_id: params[1], created_at: new Date() };
      const i = this.pendingFlatten.findIndex(p => String(p.user_id) === String(row.user_id));
      if (i >= 0) this.pendingFlatten[i] = row; else this.pendingFlatten.push(row);
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM PENDING_FLATTEN')) {
      if (cmd.includes('WHERE USER_ID')) {
        return [this.pendingFlatten.filter(p => String(p.user_id) === String(params[0])), []];
      }
      return [[...this.pendingFlatten].sort((a, b) => a.created_at - b.created_at), []];
    }

    // -- USERS --
    // The first-steps mail's candidates (lib/onboarding_mail.js): accounts
    // created inside one epoch-second window, not yet mailed, not opted out.
    // The bounds come from the params and both guards from the statement, so
    // a query that dropped one would not be answered as if it had it.
    if (cmd.startsWith('SELECT ID, EMAIL, EMAIL_VERIFIED FROM USERS WHERE UNIX_TIMESTAMP(CREATED_AT) > ? AND UNIX_TIMESTAMP(CREATED_AT) <= ?')) {
      const lo = Number(params[0]);
      const hi = Number(params[1]);
      const m = cmd.match(/LIMIT\s+(\d+)/);
      const lim = m ? Number(m[1]) : Infinity;
      const notSent = cmd.includes('ONBOARDING_EMAIL_SENT_AT IS NULL');
      const notOut = cmd.includes('EMAIL_OPTED_OUT_AT IS NULL');
      const rows = this.users.filter((u) => {
        const sec = Math.floor(new Date(u.created_at).getTime() / 1000);
        return sec > lo && sec <= hi
          && (!notSent || u.onboarding_email_sent_at == null)
          && (!notOut || u.email_opted_out_at == null);
      }).sort((a, b) => a.id - b.id).slice(0, lim)
        .map((u) => ({ id: u.id, email: u.email, email_verified: u.email_verified }));
      return [rows, []];
    }
    if (cmd.includes('INSERT INTO USERS')) {
      const exists = this.users.find(u => u.email === params[0]);
      if (exists) {
        const err = new Error('Duplicate entry'); err.code = 'ER_DUP_ENTRY'; throw err;
      }
      const user = { id: this._nextUserId++, email: params[0], password_hash: null,
        google_id: null, telegram_id: null, discord_id: null, x_id: null,
        wallet_address: null, farcaster_fid: null, pi_uid: null,
        avatar_url: null, plan: 'free',
        telegram_linked: false, link_token: null, link_token_expires: null,
        email_verified: false, verify_token: null, verify_token_expires: null,
        reset_token: null, reset_token_expires: null,
        referral_code: null, referred_by: null,
        // Mirrors the MySQL column's `NOT NULL DEFAULT 0`. Without it the
        // shim returns `undefined`, every comparison reads as epoch 0, and
        // token revocation is silently INERT — which matters more than usual
        // because the whole web suite runs against this shim, so the feature
        // would have looked tested while doing nothing.
        token_epoch: 0,
        // The MySQL columns' DEFAULT NULL: opted in, first-steps mail not sent.
        email_opted_out_at: null, onboarding_email_sent_at: null,
        leaderboard_handle: null, created_at: new Date() };
      // Column order varies: email/password vs the OAuth passwordless inserts.
      if (cmd.includes('PASSWORD_HASH')) {
        user.password_hash = params[1];
      } else if (cmd.includes('GOOGLE_ID')) {
        user.google_id = params[1]; user.avatar_url = params[2]; user.telegram_linked = !!params[3];
      } else if (cmd.includes('TELEGRAM_ID')) {
        user.telegram_id = params[1]; user.avatar_url = params[2]; user.telegram_linked = !!params[3];
      } else if (cmd.includes('DISCORD_ID')) {
        user.discord_id = params[1]; user.avatar_url = params[2]; user.telegram_linked = !!params[3];
      } else if (cmd.includes('X_ID')) {
        user.x_id = params[1]; user.avatar_url = params[2]; user.telegram_linked = !!params[3];
      } else if (cmd.includes('WALLET_ADDRESS')) {
        user.wallet_address = params[1]; user.avatar_url = params[2]; user.telegram_linked = !!params[3];
      } else if (cmd.includes('FARCASTER_FID')) {
        // Was missing: a Farcaster sign-in created a row with no fid here, so
        // the shim's second sign-in made a SECOND account where MySQL finds
        // the first. Honoured, as MySQL honours it.
        user.farcaster_fid = params[1]; user.avatar_url = params[2]; user.telegram_linked = !!params[3];
      } else if (cmd.includes('PI_UID')) {
        user.pi_uid = params[1]; user.avatar_url = params[2]; user.telegram_linked = !!params[3];
      }
      this.users.push(user);
      return [{ insertId: user.id }, []];
    }

    if (cmd.includes('FROM USERS WHERE GOOGLE_ID')) {
      return [this.users.filter(u => u.google_id === params[0]), []];
    }

    if (cmd.includes('FROM USERS WHERE TELEGRAM_ID')) {
      // HONOUR THE WHERE CLAUSE WE WERE ACTUALLY GIVEN — the lesson the
      // siwf_nonces UPDATE below records, running the other way.
      //
      // This branch answered `telegram_id = ?` and nothing else, so
      // `... AND id != ?` (auth.js /validate-token, RC-2026-001) matched the
      // very row it names to EXCLUDE. The shim was LESS correct than the
      // statement it was handed, which is the worse direction of the two: a
      // user re-linking their own Telegram id was told it belonged to someone
      // else, in tests only, because MySQL honours the clause. The double
      // disagreed with production and the TEST was the thing lying.
      //
      // Found by a test that expected 200 and got 409 — not by reading this.
      const excludeId = cmd.includes('AND ID != ?') || cmd.includes('AND ID <> ?');
      // `AND telegram_linked = 1` (routes/sync.js webUserFor): a chat the
      // account has disconnected maps to no account. Honoured here for the
      // reason above: MySQL honours it.
      const linkedOnly = cmd.includes('AND TELEGRAM_LINKED = 1')
        || cmd.includes('AND TELEGRAM_LINKED = TRUE');
      return [this.users.filter(u =>
        String(u.telegram_id) === String(params[0])
        && (!excludeId || String(u.id) !== String(params[1]))
        && (!linkedOnly || !!u.telegram_linked)), []];
    }

    if (cmd.includes('FROM USERS WHERE DISCORD_ID')) {
      return [this.users.filter(u => String(u.discord_id) === String(params[0])), []];
    }

    if (cmd.includes('FROM USERS WHERE X_ID')) {
      return [this.users.filter(u => String(u.x_id) === String(params[0])), []];
    }

    if (cmd.includes('FROM USERS WHERE FARCASTER_FID')) {
      return [this.users.filter(u => u.farcaster_fid != null
        && String(u.farcaster_fid) === String(params[0])), []];
    }

    if (cmd.includes('FROM USERS WHERE PI_UID')) {
      return [this.users.filter(u => u.pi_uid != null
        && String(u.pi_uid) === String(params[0])), []];
    }

    if (cmd.includes('FROM USERS WHERE WALLET_ADDRESS')) {
      return [this.users.filter(u => u.wallet_address != null
        && String(u.wallet_address).toLowerCase() === String(params[0]).toLowerCase()), []];
    }

    if (cmd.startsWith('UPDATE USERS SET GOOGLE_ID')) {
      const user = this.users.find(u => u.id === params[1]);
      if (user) user.google_id = params[0];
      return [{ affectedRows: user ? 1 : 0 }, []];
    }

    if (cmd.startsWith('UPDATE USERS SET TELEGRAM_ID')) {
      const user = this.users.find(u => u.id === params[1]);
      if (user) {
        user.telegram_id = params[0];
        // `, telegram_linked = TRUE` beside the id (the shape a linked
        // fixture writes): honoured, as MySQL honours it.
        if (cmd.includes('TELEGRAM_LINKED = TRUE')) user.telegram_linked = true;
      }
      return [{ affectedRows: user ? 1 : 0 }, []];
    }

    if (cmd.startsWith('UPDATE USERS SET DISCORD_ID')) {
      const user = this.users.find(u => u.id === params[1]);
      if (user) user.discord_id = params[0];
      return [{ affectedRows: user ? 1 : 0 }, []];
    }

    if (cmd.startsWith('UPDATE USERS SET X_ID')) {
      const user = this.users.find(u => u.id === params[1]);
      if (user) user.x_id = params[0];
      return [{ affectedRows: user ? 1 : 0 }, []];
    }

    if (cmd.startsWith('UPDATE USERS SET FARCASTER_FID')) {
      const user = this.users.find(u => u.id === params[1]);
      if (user) user.farcaster_fid = params[0];
      return [{ affectedRows: user ? 1 : 0 }, []];
    }

    if (cmd.startsWith('UPDATE USERS SET PI_UID')) {
      const user = this.users.find(u => u.id === params[1]);
      if (user) user.pi_uid = params[0];
      return [{ affectedRows: user ? 1 : 0 }, []];
    }

    if (cmd.startsWith('UPDATE USERS SET WALLET_ADDRESS')) {
      const user = this.users.find(u => u.id === params[1]);
      if (user) user.wallet_address = params[0];
      return [{ affectedRows: user ? 1 : 0 }, []];
    }

    if (cmd.startsWith('UPDATE USERS SET SOL_ADDRESS')) {
      // Two shapes, and the shim must honour BOTH — matching only the first
      // silently no-ops the second, which is how a shim quietly diverges from
      // the database it stands in for:
      //   [sol_address|null, id]                → address only
      //   [sol_address|null, sol_verified, id]  → address + ownership claim
      const withVerified = params.length === 3;
      const user = this.users.find(u => u.id === params[withVerified ? 2 : 1]);
      if (user) {
        user.sol_address = params[0];
        if (withVerified) user.sol_verified = params[1];
      }
      return [{ affectedRows: user ? 1 : 0 }, []];
    }

    // -- Referral / invite --
    // Revocation (M12). The increment is done in SQL on MySQL so two
    // concurrent logouts cannot both read N and both write N+1; the shim is
    // single-threaded, so `+= 1` is the faithful equivalent.
    if (cmd.startsWith('UPDATE USERS SET TOKEN_EPOCH')) {
      const user = this.users.find(u => u.id === params[0]);
      if (user) user.token_epoch = (Number(user.token_epoch) || 0) + 1;
      return [{ affectedRows: user ? 1 : 0 }, []];
    }
    if (cmd.startsWith('UPDATE USERS SET REFERRAL_CODE')) {
      const user = this.users.find(u => u.id === params[1]);
      if (user) user.referral_code = params[0];
      return [{ affectedRows: user ? 1 : 0 }, []];
    }
    if (cmd.startsWith('UPDATE USERS SET REFERRED_BY')) {
      const user = this.users.find(u => u.id === params[1]);
      if (user) user.referred_by = params[0];
      return [{ affectedRows: user ? 1 : 0 }, []];
    }
    if (cmd.includes('FROM USERS WHERE REFERRAL_CODE')) {
      return [this.users.filter(u => u.referral_code != null && u.referral_code === params[0]), []];
    }
    if (cmd.includes('FROM USERS WHERE REFERRED_BY')) {
      return [this.users.filter(u => u.referred_by === params[0]), []];
    }

    // -- Leaderboard opt-in (anonymous handle) --
    if (cmd.startsWith('UPDATE USERS SET LAST_SEEN_AT')) {
      const user = this.users.find(u => u.id === params[1]);
      if (user) user.last_seen_at = params[0];
      return [{ affectedRows: user ? 1 : 0 }, []];
    }
    if (cmd.startsWith('UPDATE USERS SET LEADERBOARD_HANDLE')) {
      const user = this.users.find(u => u.id === params[1]);
      if (user) user.leaderboard_handle = params[0];  // params[0] may be null (opt-out)
      return [{ affectedRows: user ? 1 : 0 }, []];
    }
    // Bot sync desired-state pull: opted-in AND bot-linked, aliased columns.
    // Matched on both predicates (the route's SQL is multi-line, so exact
    // 'FROM USERS WHERE …' adjacency can't be relied on). Must be matched
    // BEFORE the generic handle handler below.
    if (cmd.includes('LEADERBOARD_HANDLE IS NOT NULL')
        && cmd.includes('TELEGRAM_ID IS NOT NULL')) {
      return [this.users
        .filter(u => u.leaderboard_handle != null && u.telegram_id != null)
        .slice(0, 500)
        .map(u => ({ user_id: u.id, telegram_id: u.telegram_id,
                     handle: u.leaderboard_handle })), []];
    }
    if (cmd.includes('FROM USERS WHERE LEADERBOARD_HANDLE IS NOT NULL')) {
      return [this.users.filter(u => u.leaderboard_handle != null), []];
    }
    if (cmd.includes('FROM USERS WHERE LEADERBOARD_HANDLE')) {  // = ?  (uniqueness check)
      return [this.users.filter(u => u.leaderboard_handle != null
        && String(u.leaderboard_handle).toLowerCase() === String(params[0]).toLowerCase()), []];
    }

    if (cmd.includes('FROM USERS WHERE EMAIL')) {
      const rows = this.users.filter(u => u.email === params[0]);
      return [rows, []];
    }

    if (cmd.includes('FROM USERS WHERE ID')) {
      const rows = this.users.filter(u => u.id === params[0]);
      return [rows, []];
    }

    if (cmd.startsWith('UPDATE USERS SET TELEGRAM_LINKED')) {
      // params: [linked, id] — plain linked-flag set (test fixtures / admin
      // tooling; the real link flow goes through the LINK_TOKEN branch below).
      const user = this.users.find(u => u.id === params[1]);
      if (user) user.telegram_linked = !!params[0];
      return [{ affectedRows: user ? 1 : 0 }, []];
    }

    if (cmd.includes('UPDATE USERS SET LINK_TOKEN')) {
      // Could be the link-token generation (3 params) or token consumption (1 param)
      if (cmd.includes('TELEGRAM_LINKED')) {
        // Consume token: ...telegram_linked=TRUE[, telegram_id=?] WHERE id=?
        // params end with the user id; telegram_id (if present) is just before it.
        const userId = params[params.length - 1];
        const tgId = cmd.includes('TELEGRAM_ID') ? params[params.length - 2] : null;
        const user = this.users.find(u => u.id === userId);
        if (user) {
          user.link_token = null; user.link_token_expires = null; user.telegram_linked = true;
          if (tgId != null) user.telegram_id = tgId;
        }
        return [{ affectedRows: user ? 1 : 0 }, []];
      }
      const user = this.users.find(u => u.id === params[2]);
      if (user) { user.link_token = params[0]; user.link_token_expires = params[1]; }
      return [{ affectedRows: user ? 1 : 0 }, []];
    }

    if (cmd.includes('FROM USERS WHERE LINK_TOKEN')) {
      const now = new Date();
      const rows = this.users.filter(u => u.link_token === params[0] && u.link_token_expires > now);
      return [rows, []];
    }

    // -- Account management: verify + reset tokens, password changes --
    if (cmd.startsWith('UPDATE USERS SET VERIFY_TOKEN')) {
      // params: [verify_token, verify_token_expires, id]
      const user = this.users.find(u => u.id === params[params.length - 1]);
      if (user) { user.verify_token = params[0]; user.verify_token_expires = params[1]; }
      return [{ affectedRows: user ? 1 : 0 }, []];
    }
    if (cmd.includes('FROM USERS WHERE VERIFY_TOKEN')) {
      const now = new Date();
      const rows = this.users.filter(u => u.verify_token === params[0] && u.verify_token_expires > now);
      return [rows, []];
    }
    // Email preferences (lib/email_prefs.js). params: [opted_out_at | null, id]
    if (cmd.startsWith('UPDATE USERS SET EMAIL_OPTED_OUT_AT = ? WHERE ID = ?')) {
      const user = this.users.find(u => u.id === params[1]);
      if (user) user.email_opted_out_at = params[0];
      return [{ affectedRows: user ? 1 : 0 }, []];
    }
    // The first-steps mail's claim (lib/onboarding_mail.js): the guard is read
    // from the statement, so a second claim on the same row changes nothing,
    // exactly as MySQL answers it. params: [sent_at, id]
    if (cmd.startsWith('UPDATE USERS SET ONBOARDING_EMAIL_SENT_AT = ? WHERE ID = ?')) {
      const guarded = cmd.includes('AND ONBOARDING_EMAIL_SENT_AT IS NULL');
      const user = this.users.find(u => u.id === params[1]);
      if (!user || (guarded && user.onboarding_email_sent_at != null)) return [{ affectedRows: 0 }, []];
      user.onboarding_email_sent_at = params[0];
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.startsWith('UPDATE USERS SET EMAIL_VERIFIED')) {
      // params: [id]
      const user = this.users.find(u => u.id === params[params.length - 1]);
      if (user) { user.email_verified = true; user.verify_token = null; user.verify_token_expires = null; }
      return [{ affectedRows: user ? 1 : 0 }, []];
    }
    if (cmd.startsWith('UPDATE USERS SET RESET_TOKEN')) {
      // params: [reset_token, reset_token_expires, id]
      const user = this.users.find(u => u.id === params[params.length - 1]);
      if (user) { user.reset_token = params[0]; user.reset_token_expires = params[1]; }
      return [{ affectedRows: user ? 1 : 0 }, []];
    }
    if (cmd.includes('FROM USERS WHERE RESET_TOKEN')) {
      const now = new Date();
      const rows = this.users.filter(u => u.reset_token === params[0] && u.reset_token_expires > now);
      return [rows, []];
    }
    if (cmd.startsWith('UPDATE USERS SET PASSWORD_HASH')) {
      // Reset flow clears reset_token too: [hash, id] or [hash, id] with reset clear.
      const user = this.users.find(u => u.id === params[params.length - 1]);
      if (user) {
        user.password_hash = params[0];
        if (cmd.includes('RESET_TOKEN')) { user.reset_token = null; user.reset_token_expires = null; }
      }
      return [{ affectedRows: user ? 1 : 0 }, []];
    }

    // -- TRADES --
    if (cmd.startsWith('SELECT DISTINCT SOURCE FROM TRADES WHERE USER_ID = ?')) {
      // The sources on a user's rows, NULL included (routes/sync.js).
      const seen = new Set(this.trades.filter(t => t.user_id === params[0])
        .map(t => (t.source === undefined ? null : t.source)));
      return [[...seen].map(source => ({ source })), []];
    }

    if (cmd.includes('DELETE FROM TRADES') && cmd.includes('USER_ID')) {
      if (cmd.includes('LIMIT 1')) {
        // Delete ONE open trade. Honour the tighter key when the statement
        // carries it -- sync.js's close event matches direction + entry_price
        // so it closes THIS position and not an arbitrary same-symbol one --
        // and report the real affectedRows. The previous branch matched on
        // symbol alone and always answered 0, which would have made the
        // caller's "nothing matched, fall back to symbol-only" path delete a
        // SECOND row on this backend. MySQL reports the true count; this
        // shim has to as well or the fallback is a bug here and not there.
        const tight = cmd.includes('DIRECTION') && cmd.includes('ENTRY_PRICE');
        const idx = this.trades.findIndex(t =>
          t.user_id === params[0] && t.symbol === params[1] && t.status === 'OPEN'
          && (!tight || (String(t.direction) === String(params[2])
                         && Number(t.entry_price) === Number(params[3]))));
        if (idx >= 0) this.trades.splice(idx, 1);
        return [{ affectedRows: idx >= 0 ? 1 : 0 }, []];
      } else if (cmd.includes("STATUS = 'OPEN'")) {
        // Delete only the user's OPEN rows (portfolio write-through refresh)
        this.trades = this.trades.filter(t => !(t.user_id === params[0] && t.status === 'OPEN'));
      } else {
        this.trades = this.trades.filter(t => t.user_id !== params[0]);
      }
      return [{ affectedRows: 0 }, []];
    }

    if (cmd.includes('INSERT INTO TRADES')) {
      // Parse the COLUMN LIST, not the parameter count. The previous branch
      // dispatched on params.length (11 / 10 / 9) beside a comment asserting
      // that "both real call sites bind exactly 11 params" -- true when it
      // was written, and untrue once `venue` and `event_id` joined the real
      // statements: a full-sync OPEN position (11 params) was then stored as
      // a CLOSED trade with exit_price = its size, and a trade-event close
      // (12 params) fell through every branch and stored `{ id }` alone. A
      // column the statement names is bound in order; a quoted literal is
      // taken as written; anything else is refused, like every other shape
      // this shim does not understand. Schema defaults fill what the
      // statement did not say, so the row reads like the MySQL row would.
      const m = /INSERT INTO trades\s*\(([^)]*)\)\s*VALUES\s*\(([^)]*)\)/i.exec(sql);
      if (!m) throw new Error('MemoryDB: unparseable INSERT INTO trades');
      const cols = m[1].split(',').map((c) => c.trim().toLowerCase()).filter(Boolean);
      const vals = m[2].split(',').map((v) => v.trim()).filter(Boolean);
      if (cols.length !== vals.length) {
        throw new Error(`MemoryDB: INSERT INTO trades names ${cols.length} columns but supplies ${vals.length} values`);
      }
      const trade = { id: this._nextTradeId++ };
      let pi = 0;
      cols.forEach((c, k) => {
        const v = vals[k];
        if (v === '?') trade[c] = params[pi++];
        else if (/^'.*'$/.test(v)) trade[c] = v.slice(1, -1);
        else if (/^NULL$/i.test(v)) trade[c] = null;
        else if (/^-?\d+(\.\d+)?$/.test(v)) trade[c] = Number(v);
        else throw new Error(`MemoryDB: unsupported value ${v} in INSERT INTO trades`);
      });
      if (pi !== params.length) {
        throw new Error(`MemoryDB: INSERT INTO trades binds ${pi} placeholders but received ${params.length} params`);
      }
      if (!('status' in trade)) trade.status = 'OPEN';          // schema DEFAULT 'OPEN'
      if (!('fees' in trade)) trade.fees = 0;                   // DEFAULT 0
      if (!('venue' in trade)) trade.venue = 'bitget';          // DEFAULT 'bitget'
      if (!('book' in trade)) trade.book = null;                // DEFAULT NULL
      if (!('source' in trade)) trade.source = null;            // NULL
      if (!('opened_at' in trade)) trade.opened_at = new Date(); // DEFAULT CURRENT_TIMESTAMP
      this.trades.push(trade);
      return [{ insertId: trade.id }, []];
    }

    if (cmd.includes('UPDATE USERS SET TOTP_SECRET')) {
      // params: [secret|null, enabled, backup_codes_json|null, id]
      const u = this.users.find(x => x.id === params[params.length - 1]);
      if (u) {
        u.totp_secret = params[0];
        u.totp_enabled = params[1];
        u.totp_backup_codes = params[2];
      }
      return [{ affectedRows: u ? 1 : 0 }, []];
    }

    if (cmd.includes('UPDATE USERS SET TOTP_BACKUP_CODES')) {
      // params: [backup_codes_json, id]
      const u = this.users.find(x => x.id === params[1]);
      if (u) u.totp_backup_codes = params[0];
      return [{ affectedRows: u ? 1 : 0 }, []];
    }

    if (cmd.startsWith('UPDATE USERS SET PLAN = ? WHERE ID = ?')) {
      // Tier sync for a website-only member: params [plan, id]. The "not
      // linked" condition is read OUT OF THE STATEMENT, not restated here: a
      // shim that applied it on its own would pass a route that dropped it.
      const guarded = cmd.includes('TELEGRAM_LINKED IS NULL OR TELEGRAM_LINKED = FALSE');
      const u = this.users.find(x => x.id === params[1] && (!guarded || !x.telegram_linked));
      if (u) u.plan = params[0];
      return [{ affectedRows: u ? 1 : 0 }, []];
    }

    if (cmd.includes('UPDATE USERS SET PLAN')) {
      // Tier sync: params [plan, telegram_id]
      const u = this.users.find(x => String(x.telegram_id) === String(params[1]));
      if (u) u.plan = params[0];
      return [{ affectedRows: u ? 1 : 0 }, []];
    }

    // The users half of account erasure: tombstone the row in place.
    //
    // Identified by its `plan = 'deleted'` clause rather than by a prefix — an
    // `UPDATE USERS SET EMAIL = ?` also fits an ordinary address change, and
    // answering that one with a full identity wipe would be catastrophic.
    //
    // The nulled columns are read OUT OF THE STATEMENT rather than restated
    // here. `IDENTIFYING_COLUMNS` changes when somebody adds an identifying
    // field, and a second hand-maintained copy of that list in the shim would
    // drift exactly once: silently, the day it started to matter.
    if (cmd.startsWith('UPDATE USERS SET EMAIL = ?')
        && cmd.includes("PLAN = 'DELETED'")) {
      const u = this.users.find(x => String(x.id) === String(params[params.length - 1]));
      if (!u) return [{ affectedRows: 0 }, []];
      u.email = params[0];
      for (const m of sql.matchAll(/(\w+)\s*=\s*NULL/gi)) u[m[1]] = null;
      u.telegram_linked = false;
      u.email_verified = false;
      u.token_epoch = (u.token_epoch || 0) + 1;
      u.plan = 'deleted';
      return [{ affectedRows: 1 }, []];
    }

    if (cmd.includes('UPDATE TRADES SET NOTES')) {
      // params: notes, id, user_id
      const t = this.trades.find(t => t.id === params[1] && t.user_id === params[2]);
      if (t) t.notes = params[0];
      return [{ affectedRows: t ? 1 : 0 }, []];
    }

    // The scored-denominator aggregate, shared by routes/portfolio.js,
    // routes/leaderboard.js and routes/sync.js:
    //
    //   COUNT(*) AS total, SUM(CASE WHEN pnl IS NOT NULL ...) AS scored,
    //   SUM(CASE WHEN pnl > 0 ...) AS wins, SUM(pnl) AS net_pnl
    //
    // `trades.pnl` is nullable, so `total` and `scored` are DIFFERENT numbers
    // and this shim must not collapse them — that distinction is the entire
    // reason the query exists. Matched before the older handlers below, whose
    // looser `COUNT(*) && PNL > 0` test would otherwise swallow it and answer
    // with a lone `wins`, leaving every other field undefined.
    if (cmd.includes('PNL IS NOT NULL') && cmd.includes('COUNT(*)') && cmd.includes('SUM(PNL)')) {
      const all = params.length
        ? this.trades.filter(t => t.user_id === params[0]
            && t.status === (params[1] || 'CLOSED'))
        : this.trades.filter(t => t.status === 'CLOSED');
      const priced = all.filter(t => t.pnl !== null && t.pnl !== undefined
        && Number.isFinite(parseFloat(t.pnl)));
      return [[{
        total: all.length,
        scored: priced.length,
        wins: priced.filter(t => parseFloat(t.pnl) > 0).length,
        // SUM over an empty set is NULL in MySQL, not 0 — and the callers rely
        // on that to tell an unpriceable book from a flat one.
        net_pnl: priced.length
          ? priced.reduce((a, t) => a + parseFloat(t.pnl), 0) : null,
      }], []];
    }

    if (cmd.includes('SUM(PNL)') && cmd.includes('SUM(FEES)') && cmd.includes('COUNT(*)')) {
      const closed = this.trades.filter(t => t.user_id === params[0] && t.status === 'CLOSED');
      const net_pnl = closed.reduce((a, t) => a + (parseFloat(t.pnl) || 0), 0);
      const total_fees = closed.reduce((a, t) => a + (parseFloat(t.fees) || 0), 0);
      return [[{ net_pnl, total_fees, total_trades: closed.length }], []];
    }

    if (cmd.includes('COALESCE(SUM(PNL)') && !cmd.includes('SUM(FEES)')) {
      const closed = this.trades.filter(t => t.user_id === params[0] && t.status === params[1]);
      const total_pnl = closed.reduce((a, t) => a + (parseFloat(t.pnl) || 0), 0);
      return [[{ total_pnl }], []];
    }

    if (cmd.includes('COUNT(*)') && cmd.includes('PNL > 0')) {
      const wins = this.trades.filter(t => t.user_id === params[0] && t.status === params[1] && parseFloat(t.pnl) > 0);
      return [[{ wins: wins.length }], []];
    }

    if (cmd.includes('COUNT(*)') && cmd.includes('FROM TRADES') && cmd.includes('STATUS') && !cmd.includes('PNL')) {
      if (cmd.includes('OPEN')) {
        const count = this.trades.filter(t => t.user_id === params[0] && t.status === 'OPEN').length;
        return [[{ open_count: count }], []];
      }
      // /api/trades/history's count query has status = 'CLOSED' as a literal,
      // not a bound param -- there is no params[1] to compare against there.
      const status = cmd.includes("STATUS = 'CLOSED'") ? 'CLOSED' : params[1];
      const count = this.trades.filter(t => t.user_id === params[0] && t.status === status).length;
      return [[{ total: count }], []];
    }

    if (cmd.includes('SELECT PNL, SIZE_USD')) {
      const rows = this.trades.filter(t => t.user_id === params[0] && t.status === params[1]).sort((a, b) => new Date(a.closed_at) - new Date(b.closed_at));
      return [rows, []];
    }

    if (cmd.includes('COALESCE(CLOSED_AT')) {
      // GET /api/trades/activity -- both OPEN and CLOSED trades, newest first
      const limit = params[1] || 60;
      const rows = this.trades.filter(t => t.user_id === params[0])
        .sort((a, b) => new Date(b.closed_at || b.opened_at) - new Date(a.closed_at || a.opened_at))
        .slice(0, limit);
      return [rows, []];
    }

    if (cmd.includes("STATUS = 'CLOSED'") && cmd.includes('ORDER BY CLOSED_AT ASC')) {
      // Track-record aggregation: full closed history, oldest first.
      const rows = this.trades
        .filter(t => t.user_id === params[0] && t.status === 'CLOSED' && t.closed_at)
        .sort((a, b) => new Date(a.closed_at) - new Date(b.closed_at));
      return [rows, []];
    }

    if (cmd.includes("STATUS = 'CLOSED'") && cmd.includes('ORDER BY CLOSED_AT DESC')) {
      let rows = this.trades.filter(t => t.user_id === params[0] && t.status === 'CLOSED').sort((a, b) => new Date(b.closed_at) - new Date(a.closed_at));
      const limit = params[1] || 50;
      const offset = params[2] || 0;
      rows = rows.slice(offset, offset + limit);
      return [rows, []];
    }

    if (cmd.includes("STATUS = 'OPEN'") && cmd.includes('ORDER BY OPENED_AT')) {
      const rows = this.trades.filter(t => t.user_id === params[0] && t.status === 'OPEN').sort((a, b) => new Date(b.opened_at) - new Date(a.opened_at));
      return [rows, []];
    }

    // -- EQUITY SNAPSHOTS --
    // `snapshot_at` is one second wide in MySQL, so two readings can tie on
    // it. The tie is broken by id only where the statement says so; without
    // the clause the rows stay in the order they were written, which is one
    // of the answers MySQL may give.
    const snapOrder = (dir) => {
      const byId = cmd.includes(`ORDER BY SNAPSHOT_AT ${dir}, ID ${dir}`);
      const sign = dir === 'DESC' ? -1 : 1;
      return (x, y) => sign * ((new Date(x.snapshot_at) - new Date(y.snapshot_at))
        || (byId ? x.id - y.id : 0));
    };

    if (cmd.includes('DELETE FROM EQUITY_SNAPSHOTS') && cmd.includes('AND ID = ?')) {
      // One reading, by id, for its owner (lib/bot_record.js thinning).
      const before = this.snapshots.length;
      this.snapshots = this.snapshots.filter(s => !(s.user_id === params[0] && s.id === params[1]));
      return [{ affectedRows: before - this.snapshots.length }, []];
    }

    if (cmd.includes('DELETE FROM EQUITY_SNAPSHOTS')) {
      this.snapshots = this.snapshots.filter(s => s.user_id !== params[0]);
      return [{ affectedRows: 0 }, []];
    }

    if (cmd.includes('INSERT INTO EQUITY_SNAPSHOTS')) {
      this.snapshots.push({ id: this._nextSnapId++, user_id: params[0], equity: params[1], snapshot_at: params[2] });
      return [{ insertId: this._nextSnapId - 1 }, []];
    }

    // Global equity snapshot query (no user_id filter) - for public portfolio summary
    if (cmd.includes('FROM EQUITY_SNAPSHOTS') && cmd.includes('ORDER BY SNAPSHOT_AT DESC') && params.length === 0) {
      const rows = [...this.snapshots].sort((a, b) => new Date(b.snapshot_at) - new Date(a.snapshot_at)).slice(0, 1);
      return [rows, []];
    }

    if (cmd.includes('FROM EQUITY_SNAPSHOTS') && cmd.includes('AND SNAPSHOT_AT < ?')) {
      // The readings older than a cutoff, oldest first (lib/bot_record.js).
      const cutoff = new Date(params[1]).getTime();
      const rows = this.snapshots
        .filter(s => s.user_id === params[0] && new Date(s.snapshot_at).getTime() < cutoff)
        .sort(snapOrder('ASC'));
      return [rows, []];
    }

    if (cmd.includes('FROM EQUITY_SNAPSHOTS') && cmd.includes('ORDER BY SNAPSHOT_AT DESC')) {
      // The LIMIT the statement carries, as MySQL applies it. Every caller
      // but the equity curve asks for 1; a statement with none is refused.
      const lim = /LIMIT (\d+)\s*$/.exec(cmd);
      if (!lim) throw new Error('MemoryDB: newest-first equity_snapshots read without a LIMIT');
      const rows = this.snapshots.filter(s => s.user_id === params[0]).sort(snapOrder('DESC')).slice(0, Number(lim[1]));
      return [rows, []];
    }

    if (cmd.includes('FROM EQUITY_SNAPSHOTS')) {
      const rows = this.snapshots.filter(s => s.user_id === params[0]).sort(snapOrder('ASC')).slice(0, 365);
      return [rows, []];
    }

    // Global trade stats queries (no user_id filter) - for public portfolio summary
    if (cmd.includes('COUNT(*)') && cmd.includes('SUM(PNL)') && cmd.includes("STATUS = 'CLOSED'") && params.length === 0) {
      const closed = this.trades.filter(t => t.status === 'CLOSED');
      const net_pnl = closed.reduce((a, t) => a + (parseFloat(t.pnl) || 0), 0);
      return [[{ total: closed.length, net_pnl }], []];
    }

    if (cmd.includes('COUNT(*)') && cmd.includes("STATUS = 'OPEN'") && params.length === 0) {
      const count = this.trades.filter(t => t.status === 'OPEN').length;
      return [[{ open_count: count }], []];
    }

    if (cmd.includes('COUNT(*)') && cmd.includes('PNL > 0') && params.length === 0) {
      const wins = this.trades.filter(t => t.status === 'CLOSED' && parseFloat(t.pnl) > 0).length;
      return [[{ wins }], []];
    }

    // -- FLOVIA READS (lib/flovia_reads.js) --
    if (cmd.includes('REPLACE INTO FLOVIA_READS')) {
      this.floviaReads.set(params[0], { k: params[0], payload: params[1], read_at: params[2], expires_at: params[3] });
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM FLOVIA_READS') && cmd.startsWith('SELECT')) {
      // `WHERE k = ?` or `WHERE k IN (?, ?, ...)`: every bound key is a key.
      const rows = [];
      for (const k of params) { const row = this.floviaReads.get(k); if (row) rows.push({ ...row }); }
      return [rows, []];
    }
    if (cmd.includes('DELETE FROM FLOVIA_READS')) {
      const cutoff = params[0] instanceof Date ? params[0].getTime() : Date.parse(params[0]);
      let n = 0;
      for (const [k, row] of this.floviaReads) {
        const exp = row.expires_at instanceof Date ? row.expires_at.getTime() : Date.parse(row.expires_at);
        if (exp < cutoff) { this.floviaReads.delete(k); n++; }
      }
      return [{ affectedRows: n }, []];
    }

    // -- SCAN CACHE --
    if (cmd.includes('REPLACE INTO SCAN_CACHE') || (cmd.includes('INSERT') && cmd.includes('SCAN_CACHE'))) {
      this.scanCache = { id: 1, scan_json: params[0], updated_at: new Date() };
      return [{ affectedRows: 1 }, []];
    }

    if (cmd.includes('FROM SCAN_CACHE')) {
      return [this.scanCache ? [this.scanCache] : [], []];
    }

    // -- WALLET LINK CODES (phone/QR flow) --
    if (cmd.includes('INTO WALLET_LINK_CODES')) {          // REPLACE INTO ... (code, user_id, expires_at)
      this.walletLinkCodes[params[0]] = { code: params[0], user_id: params[1], expires_at: params[2] };
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('DELETE FROM WALLET_LINK_CODES')) {
      if (cmd.includes('EXPIRES_AT <')) {                  // prune expired
        const cutoff = params[0];
        for (const k of Object.keys(this.walletLinkCodes)) {
          if (this.walletLinkCodes[k].expires_at < cutoff) delete this.walletLinkCodes[k];
        }
      } else {
        delete this.walletLinkCodes[params[0]];
      }
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM WALLET_LINK_CODES')) {
      const rec = this.walletLinkCodes[params[0]];
      return [rec ? [{ user_id: rec.user_id, expires_at: rec.expires_at }] : [], []];
    }

    // -- WALLET LINK NONCES (phone/QR flow) --
    if (cmd.includes('INTO WALLET_LINK_NONCES')) {         // REPLACE INTO ... (address, message, expires_at)
      this.walletLinkNonces[params[0]] = { address: params[0], message: params[1], expires_at: params[2] };
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('DELETE FROM WALLET_LINK_NONCES')) {
      if (cmd.includes('EXPIRES_AT <')) {
        const cutoff = params[0];
        for (const k of Object.keys(this.walletLinkNonces)) {
          if (this.walletLinkNonces[k].expires_at < cutoff) delete this.walletLinkNonces[k];
        }
      } else {
        delete this.walletLinkNonces[params[0]];
      }
      return [{ affectedRows: 1 }, []];
    }
    if (cmd.includes('FROM WALLET_LINK_NONCES')) {
      const rec = this.walletLinkNonces[params[0]];
      return [rec ? [{ message: rec.message, expires_at: rec.expires_at }] : [], []];
    }

    // -- DAILY DUEL --
    // Both tables carry a UNIQUE key in the real schema and BOTH are enforced
    // here. They are not conveniences: (day, idx) is what makes lazy round
    // creation race-safe, and (user_id, round_id) IS the write-once anti-cheat.
    // A shim that let a second pick through would keep the suite green while
    // production let players revise a call after seeing the outcome.
    // A half-open time window [lo, hi) for the duel sweeps; hi may be absent.
    const inWindow = (at, lo, hi) => {
      const t = new Date(at).getTime();
      return t >= new Date(lo).getTime() && (hi == null || t < new Date(hi).getTime());
    };
    if (cmd.includes('INSERT INTO DUEL_ROUNDS') || cmd.includes('INSERT IGNORE INTO DUEL_ROUNDS')) {
      const [day, idx] = params;
      if (this.duelRounds.some(r => r.day === day && Number(r.idx) === Number(idx))) {
        // INSERT IGNORE: the row already exists, nothing inserted, no error.
        return [{ affectedRows: 0, insertId: 0 }, []];
      }
      // The column list decides the shape, as it does in SQL: the old five
      // columns (the share and public-board suites plant classic rounds that
      // way) and the categories' eight.
      const cols = (cmd.match(/\(([^)]*)\)\s*VALUES/) || ['', ''])[1]
        .split(',').map((c) => c.trim());
      const col = (name) => { const i = cols.indexOf(name); return i < 0 ? null : params[i]; };
      const kind = col('KIND');
      const thr = col('THRESHOLD_PCT');
      this.duelRounds.push({
        id: this._nextDuelRoundId++, day, idx: Number(idx),
        kind: kind == null ? 'direction' : kind,
        symbol: col('SYMBOL'),
        symbol_b: col('SYMBOL_B') == null ? null : col('SYMBOL_B'),
        threshold_pct: thr == null ? null : Number(thr),
        agent_direction: col('AGENT_DIRECTION') == null ? null : col('AGENT_DIRECTION'),
        signal_key: col('SIGNAL_KEY') == null ? null : col('SIGNAL_KEY'),
        meta: col('META') == null ? null : String(col('META')),
        seal: col('SEAL') == null ? null : String(col('SEAL')),
        seal_payload: col('SEAL_PAYLOAD') == null ? null : String(col('SEAL_PAYLOAD')),
        odds: col('ODDS') == null ? null : String(col('ODDS')),
        odds_source: col('ODDS_SOURCE') == null ? null : String(col('ODDS_SOURCE')),
        created_at: col('CREATED_AT') || new Date().toISOString(),
        created_at: new Date().toISOString(),
      });
      return [{ affectedRows: 1, insertId: this._nextDuelRoundId - 1 }, []];
    }
    if (cmd.includes('FROM DUEL_ROUNDS')) {
      // '>=' is checked first: 'WHERE DAY >= ?' does not contain 'WHERE DAY = ?',
      // but keeping the wider window ahead of the exact match documents intent.
      let rows;
      if (cmd.includes('WHERE DAY >=')) {
        rows = this.duelRounds.filter(r => r.day >= params[0]);
      } else if (cmd.includes('WHERE DAY =')) {
        rows = this.duelRounds.filter(r => r.day === params[0]);
      } else if (cmd.includes('WHERE SEAL =')) {
        rows = this.duelRounds.filter(r => r.seal && r.seal === params[0]);
      } else if (cmd.includes('WHERE CREATED_AT >=')) {
        // The daily root's sweep: a half-open window [lo, hi).
        rows = this.duelRounds.filter(r => inWindow(r.created_at, params[0], params[1]));
      } else {
        rows = this.duelRounds.slice();
      }
      rows = rows.slice().sort((a, b) =>
        (a.day < b.day ? -1 : a.day > b.day ? 1 : a.idx - b.idx));
      return [rows.map(r => ({ ...r })), []];
    }
    if (cmd.includes('INSERT INTO DUEL_PICKS')) {
      const [user_id, round_id] = params;
      if (this.duelPicks.some(p => Number(p.user_id) === Number(user_id)
        && Number(p.round_id) === Number(round_id))) {
        const err = new Error("Duplicate entry for key 'uniq_duel_pick'");
        err.code = 'ER_DUP_ENTRY';
        err.errno = 1062;
        throw err;
      }
      const pcols = (cmd.match(/\(([^)]*)\)\s*VALUES/) || ['', ''])[1]
        .split(',').map((c) => c.trim());
      const pcol = (name) => { const i = pcols.indexOf(name); return i < 0 ? null : params[i]; };
      this.duelPicks.push({
        id: this._nextDuelPickId++, user_id: Number(user_id), round_id: Number(round_id),
        pick: pcol('PICK'),
        entry_price: pcol('ENTRY_PRICE'),
        entry_price_b: pcol('ENTRY_PRICE_B') == null ? null : pcol('ENTRY_PRICE_B'),
        resolves_at: pcol('RESOLVES_AT'),
        settle_price: null, settle_price_b: null, settle_state: null, settled_at: null,
        seal: pcol('SEAL') == null ? null : pcol('SEAL'),
        seal_payload: pcol('SEAL_PAYLOAD') == null ? null : pcol('SEAL_PAYLOAD'),
        settle_seal: null, settle_payload: null,
        chips: pcol('CHIPS') == null ? null : Number(pcol('CHIPS')),
        flagged_at: null, review_state: null, review_outcome: null, review_seal: null, review_payload: null, reviewed_at: null,
        created_at: pcol('CREATED_AT') || new Date().toISOString(),
      });
      return [{ affectedRows: 1, insertId: this._nextDuelPickId - 1 }, []];
    }
    if (cmd.startsWith('UPDATE DUEL_PICKS SET ')) {
      // The SET list is parsed, not counted: this handler used to tell four
      // statement shapes apart by which column names appeared and bind
      // parameters by position per shape, and every new settlement column
      // (the v7 seal, then the second reading) added a shape. A column the
      // statement names is bound in order, like the trades INSERT above;
      // the trailing `WHERE id = ?` takes the last parameter.
      // A flag and a review are written once: `AND <column> IS NULL` after the
      // id is the guard that makes the second write land nowhere, and it is
      // honoured here as MySQL honours it, never assumed.
      const m = /UPDATE duel_picks SET ([\s\S]*?) WHERE id = \?(?:\s+AND\s+(\w+)\s+IS\s+NULL)?\s*$/i.exec(sql.trim());
      if (!m) throw new Error('MemoryDB: unparseable UPDATE duel_picks');
      const cols = m[1].split(',').map((c) => c.trim().split('=')[0].trim().toLowerCase()).filter(Boolean);
      if (cols.length + 1 !== params.length) {
        throw new Error(`MemoryDB: UPDATE duel_picks sets ${cols.length} columns but received ${params.length - 1} values`);
      }
      const guard = m[2] ? m[2].toLowerCase() : null;
      const p = this.duelPicks.find(x => Number(x.id) === Number(params[params.length - 1])
        && (!guard || x[guard] == null));
      if (p) cols.forEach((c, k) => { p[c] = params[k] == null ? null : params[k]; });
      return [{ affectedRows: p ? 1 : 0 }, []];
    }
    if (cmd.includes('FROM DUEL_PICKS')) {
      let rows;
      if (cmd.includes('WHERE USER_ID =')) {
        rows = this.duelPicks.filter(p => Number(p.user_id) === Number(params[0]));
      } else if (cmd.includes('WHERE SETTLE_SEAL =')) {
        rows = this.duelPicks.filter(p => p.settle_seal && p.settle_seal === params[0]);
      } else if (cmd.includes('WHERE SEAL =')) {
        rows = this.duelPicks.filter(p => p.seal && p.seal === params[0]);
      } else if (/WHERE ID = \?/.test(cmd)) {
        rows = this.duelPicks.filter(p => Number(p.id) === Number(params[0]));
      } else if (cmd.includes('WHERE REVIEWED_AT >=')) {
        rows = this.duelPicks.filter(p => p.reviewed_at && inWindow(p.reviewed_at, params[0], params[1]));
      } else if (cmd.includes('WHERE REVIEW_SEAL =')) {
        rows = this.duelPicks.filter(p => p.review_seal && p.review_seal === params[0]);
      } else if (cmd.includes('WHERE SETTLED_AT >=')) {
        rows = this.duelPicks.filter(p => p.settled_at && inWindow(p.settled_at, params[0], params[1]));
      } else if (cmd.includes('WHERE CREATED_AT >=')) {
        rows = this.duelPicks.filter(p => inWindow(p.created_at, params[0], params[1]));
      } else {
        rows = this.duelPicks.slice();
      }
      return [rows.map(p => ({ ...p })), []];
    }

    // ── siwf_nonces: single-use sign-in nonces ────────────────────────────
    // Implemented rather than left to fall through, because the property under
    // test is that a nonce is spendable EXACTLY ONCE — and a shim that
    // answered empty rows would report every nonce as unknown, which passes a
    // "replay is refused" test for entirely the wrong reason.
    if (cmd.startsWith('INSERT INTO SIWF_NONCES')) {
      this.siwfNonces = this.siwfNonces || [];
      this.siwfNonces.push({
        nonce: params[0], created_at: params[1], expires_at: params[2], used_at: null,
      });
      return [{ affectedRows: 1 }, []];
    }
    // Matched on the TABLE, not an exact column list. The shim's job here is
    // to model the row, and pinning the projection would make it answer one
    // caller and throw at the next — which reads as "unimplemented" for a
    // statement that is merely spelled differently.
    if (cmd.startsWith('SELECT') && cmd.includes('FROM SIWF_NONCES')) {
      this.siwfNonces = this.siwfNonces || [];
      const hit = this.siwfNonces.filter(n => n.nonce === params[0]);
      return [hit.map(n => ({ ...n })), []];
    }
    if (cmd.startsWith('UPDATE SIWF_NONCES SET USED_AT')) {
      // The `AND used_at IS NULL` condition is the whole point: it is what
      // makes two concurrent consumers of one nonce resolve to one winner.
      // Dropping it here would make the race test pass against a shim that
      // does not model the thing being tested.
      this.siwfNonces = this.siwfNonces || [];
      // HONOUR THE WHERE CLAUSE WE WERE ACTUALLY GIVEN. The first version
      // applied `used_at IS NULL` unconditionally, which made the shim MORE
      // correct than the statement it was handed — so deleting that condition
      // from the real SQL changed nothing here and the race test went on
      // passing. A mutation is what said so: the guard was in the double, not
      // in the code under test.
      const guarded = cmd.includes('USED_AT IS NULL');
      const row = this.siwfNonces.find(n =>
        n.nonce === params[1] && (!guarded || n.used_at == null));
      if (!row) return [{ affectedRows: 0 }, []];
      row.used_at = params[0];
      return [{ affectedRows: 1 }, []];
    }

    // ── pi_payments: Pi tips (routes/pi_payments.js) ─────────────────────
    // Each WHERE guard is read from the statement it was handed, as the
    // siwf_nonces branch above does: the guards ARE the idempotency, and a
    // shim that applied them unconditionally would keep a test green after
    // the real SQL lost one.
    const pp = cmd.replace(/\s+/g, ' ');
    if (pp.startsWith('INSERT INTO PI_PAYMENTS')) {
      this.piPayments = this.piPayments || [];
      if (this.piPayments.some((r) => r.id === params[0])) {
        const err = new Error(`Duplicate entry '${params[0]}' for key 'PRIMARY'`);
        err.code = 'ER_DUP_ENTRY'; err.errno = 1062;
        throw err;
      }
      this.piPayments.push({
        id: params[0], user_id: params[1], kind: params[2],
        // DECIMAL(20,7) comes back from mysql2 as a string.
        amount: Number(params[3]).toFixed(7), status: params[4],
        payment_id: null, txid: null, created_at: params[5], updated_at: params[6],
      });
      return [{ affectedRows: 1 }, []];
    }
    // Coach Plus (lib/pi_coach.js plusUntil): this person's latest
    // completed payment of a kind. Read BEFORE the by-id branch below, which
    // would read its first parameter as an order id.
    if (pp.startsWith('SELECT UPDATED_AT FROM PI_PAYMENTS WHERE USER_ID = ? AND KIND = ? AND STATUS = ? ORDER BY UPDATED_AT DESC LIMIT 1')) {
      this.piPayments = this.piPayments || [];
      const hit = this.piPayments
        .filter((r) => String(r.user_id) === String(params[0]) && r.kind === params[1] && r.status === params[2])
        .sort((a, b) => new Date(b.updated_at) - new Date(a.updated_at));
      return [hit.slice(0, 1).map((r) => ({ updated_at: r.updated_at })), []];
    }
    if (pp.startsWith('SELECT') && pp.includes('FROM PI_PAYMENTS')) {
      this.piPayments = this.piPayments || [];
      const byUser = pp.includes('AND USER_ID = ?');
      const hit = this.piPayments.filter((r) => r.id === params[0]
        && (!byUser || String(r.user_id) === String(params[1])));
      return [hit.map((r) => ({ ...r })), []];
    }
    if (pp.startsWith('UPDATE PI_PAYMENTS SET PAYMENT_ID = ?')) {
      this.piPayments = this.piPayments || [];
      // UNIQUE (payment_id): one Pi payment settles one order.
      if (this.piPayments.some((r) => r.payment_id === params[0] && r.id !== params[2])) {
        const err = new Error(`Duplicate entry '${params[0]}' for key 'uq_pi_payments_payment'`);
        err.code = 'ER_DUP_ENTRY'; err.errno = 1062;
        throw err;
      }
      const row = this.piPayments.find((r) => r.id === params[2]
        && (!pp.includes('AND USER_ID = ?') || String(r.user_id) === String(params[3]))
        && (!pp.includes('PAYMENT_ID IS NULL') || r.payment_id == null));
      if (!row) return [{ affectedRows: 0 }, []];
      row.payment_id = params[0]; row.updated_at = params[1];
      return [{ affectedRows: 1 }, []];
    }
    if (pp.startsWith('UPDATE PI_PAYMENTS SET TXID = ?')) {
      this.piPayments = this.piPayments || [];
      const guarded = pp.includes('(TXID IS NULL OR TXID = ?)');
      const row = this.piPayments.find((r) => r.id === params[2]
        && (!guarded || r.txid == null || r.txid === params[3]));
      if (!row) return [{ affectedRows: 0 }, []];
      row.txid = params[0]; row.updated_at = params[1];
      return [{ affectedRows: 1 }, []];
    }
    if (pp.startsWith('UPDATE PI_PAYMENTS SET STATUS = ?')) {
      this.piPayments = this.piPayments || [];
      let cond = () => true;
      if (pp.includes('AND STATUS = ?')) cond = (r) => r.status === params[3];
      else if (pp.includes('AND STATUS <> ?')) cond = (r) => r.status !== params[3];
      const row = this.piPayments.find((r) => r.id === params[2] && cond(r));
      if (!row) return [{ affectedRows: 0 }, []];
      row.status = params[0]; row.updated_at = params[1];
      return [{ affectedRows: 1 }, []];
    }

    // ── pi_coach_usage: Ask the Claw's allowance (lib/pi_coach.js) ────────
    // The guards are read from the statement, as above: `count < ?` IS the
    // cap and `count > 0` keeps a give-back from going negative.
    if (pp.startsWith('UPDATE PI_COACH_USAGE SET COUNT = COUNT + 1')) {
      this.piCoachUsage = this.piCoachUsage || [];
      const row = this.piCoachUsage.find((r) => String(r.user_id) === String(params[0]) && r.day === params[1]
        && (!pp.includes('AND COUNT < ?') || r.count < Number(params[2])));
      if (!row) return [{ affectedRows: 0 }, []];
      row.count += 1;
      return [{ affectedRows: 1 }, []];
    }
    if (pp.startsWith('UPDATE PI_COACH_USAGE SET COUNT = COUNT - 1')) {
      this.piCoachUsage = this.piCoachUsage || [];
      const row = this.piCoachUsage.find((r) => String(r.user_id) === String(params[0]) && r.day === params[1]
        && (!pp.includes('AND COUNT > 0') || r.count > 0));
      if (!row) return [{ affectedRows: 0 }, []];
      row.count -= 1;
      return [{ affectedRows: 1 }, []];
    }
    if (pp.startsWith('INSERT INTO PI_COACH_USAGE')) {
      this.piCoachUsage = this.piCoachUsage || [];
      if (this.piCoachUsage.some((r) => String(r.user_id) === String(params[0]) && r.day === params[1])) {
        const err = new Error(`Duplicate entry '${params[0]}-${params[1]}' for key 'PRIMARY'`);
        err.code = 'ER_DUP_ENTRY'; err.errno = 1062;
        throw err;
      }
      this.piCoachUsage.push({ user_id: params[0], day: params[1], count: Number(params[2]) });
      return [{ affectedRows: 1 }, []];
    }
    if (pp.startsWith('SELECT COUNT FROM PI_COACH_USAGE WHERE USER_ID = ? AND DAY = ?')) {
      this.piCoachUsage = this.piCoachUsage || [];
      const row = this.piCoachUsage.find((r) => String(r.user_id) === String(params[0]) && r.day === params[1]);
      return [row ? [{ count: row.count }] : [], []];
    }

    // ── pi_testnet_signins / pi_testnet_a2u (lib/pi_testnet_a2u.js) ──────
    // Guards are read from the statement, as the pi_payments branch is:
    // payment_id IS NULL is what keeps a second id off a row that already
    // has one, and the duplicate uid is a real duplicate-key error.
    if (pp.startsWith('INSERT INTO PI_TESTNET_SIGNINS')) {
      this.piTestnetSignins = this.piTestnetSignins || [];
      const existing = this.piTestnetSignins.find((r) => r.uid === params[0]);
      if (existing) {
        if (pp.includes('ON DUPLICATE KEY UPDATE')) existing.signed_in_at = params[1];
        else {
          const err = new Error(`Duplicate entry '${params[0]}' for key 'PRIMARY'`);
          err.code = 'ER_DUP_ENTRY'; err.errno = 1062;
          throw err;
        }
      } else {
        this.piTestnetSignins.push({ uid: params[0], signed_in_at: params[1] });
      }
      return [{ affectedRows: 1 }, []];
    }
    if (pp.startsWith('SELECT UID, SIGNED_IN_AT FROM PI_TESTNET_SIGNINS')) {
      this.piTestnetSignins = this.piTestnetSignins || [];
      const rows = this.piTestnetSignins.map((r) => ({ ...r }))
        .sort((a, b) => new Date(b.signed_in_at) - new Date(a.signed_in_at));
      return [pp.includes('LIMIT 50') ? rows.slice(0, 50) : rows, []];
    }
    if (pp.startsWith('SELECT UID FROM PI_TESTNET_SIGNINS WHERE UID = ?')) {
      this.piTestnetSignins = this.piTestnetSignins || [];
      const hit = this.piTestnetSignins.filter((r) => r.uid === params[0]);
      return [hit.map((r) => ({ uid: r.uid })), []];
    }
    if (pp.startsWith('INSERT INTO PI_TESTNET_A2U')) {
      this.piTestnetA2u = this.piTestnetA2u || [];
      if (this.piTestnetA2u.some((r) => r.uid === params[0])) {
        const err = new Error(`Duplicate entry '${params[0]}' for key 'PRIMARY'`);
        err.code = 'ER_DUP_ENTRY'; err.errno = 1062;
        throw err;
      }
      this.piTestnetA2u.push({
        uid: params[0], amount: params[1], payment_id: null, txid: null,
        status: params[2], created_at: params[3], updated_at: params[4],
      });
      return [{ affectedRows: 1 }, []];
    }
    if (pp.startsWith('SELECT UID, AMOUNT, PAYMENT_ID, TXID, STATUS, CREATED_AT, UPDATED_AT FROM PI_TESTNET_A2U WHERE UID = ?')) {
      this.piTestnetA2u = this.piTestnetA2u || [];
      return [this.piTestnetA2u.filter((r) => r.uid === params[0]).map((r) => ({ ...r })), []];
    }
    if (pp.startsWith('SELECT UID, AMOUNT, PAYMENT_ID, TXID, STATUS, CREATED_AT, UPDATED_AT FROM PI_TESTNET_A2U')) {
      this.piTestnetA2u = this.piTestnetA2u || [];
      return [this.piTestnetA2u.map((r) => ({ ...r })), []];
    }
    if (pp.startsWith('UPDATE PI_TESTNET_A2U SET PAYMENT_ID = ?')) {
      this.piTestnetA2u = this.piTestnetA2u || [];
      if (this.piTestnetA2u.some((r) => r.payment_id === params[0] && r.uid !== params[2])) {
        const err = new Error(`Duplicate entry '${params[0]}' for key 'uq_pi_testnet_a2u_payment'`);
        err.code = 'ER_DUP_ENTRY'; err.errno = 1062;
        throw err;
      }
      const row = this.piTestnetA2u.find((r) => r.uid === params[2]
        && (!pp.includes('PAYMENT_ID IS NULL') || r.payment_id == null));
      if (!row) return [{ affectedRows: 0 }, []];
      row.payment_id = params[0]; row.updated_at = params[1];
      return [{ affectedRows: 1 }, []];
    }
    if (pp.startsWith('UPDATE PI_TESTNET_A2U SET TXID = ?')) {
      this.piTestnetA2u = this.piTestnetA2u || [];
      const guarded = pp.includes('(TXID IS NULL OR TXID = ?)');
      const row = this.piTestnetA2u.find((r) => r.uid === params[2]
        && (!guarded || r.txid == null || r.txid === params[3]));
      if (!row) return [{ affectedRows: 0 }, []];
      row.txid = params[0]; row.updated_at = params[1];
      return [{ affectedRows: 1 }, []];
    }
    if (pp.startsWith('UPDATE PI_TESTNET_A2U SET STATUS = ?')) {
      this.piTestnetA2u = this.piTestnetA2u || [];
      const row = this.piTestnetA2u.find((r) => r.uid === params[2]);
      if (!row) return [{ affectedRows: 0 }, []];
      row.status = params[0]; row.updated_at = params[1];
      return [{ affectedRows: 1 }, []];
    }
    if (pp.startsWith('DELETE FROM PI_TESTNET_A2U')) {
      this.piTestnetA2u = this.piTestnetA2u || [];
      const before = this.piTestnetA2u.length;
      this.piTestnetA2u = this.piTestnetA2u.filter((r) => !(r.uid === params[0]
        && (!pp.includes('PAYMENT_ID IS NULL') || r.payment_id == null)));
      return [{ affectedRows: before - this.piTestnetA2u.length }, []];
    }

    // ── memeclaw: the testnet launchpad (lib/memeclaw_store.js) ──────────
    // Every guard is read from the statement, as the pi branches above do:
    // `seal IS NULL`, `used_at IS NULL` and the newest-trade comparison ARE
    // the once-only rules, and a shim that applied them regardless would keep
    // a test green after the real SQL lost one.
    if (pp.includes('MEMECLAW_')) {
      if (pp.startsWith('INSERT INTO MEMECLAW_PLANS')) {
        if (this.memeclawPlans.some((r) => r.terms_hash === params[0])) {
          const err = new Error(`Duplicate entry '${params[0]}' for key 'PRIMARY'`);
          err.code = 'ER_DUP_ENTRY'; err.errno = 1062;
          throw err;
        }
        const [terms_hash, chain_id, factory, creator, name, symbol, description, dev_buy, created_at] = params;
        this.memeclawPlans.push({ terms_hash, chain_id, factory, creator, name, symbol, description, dev_buy,
          created_at, used_at: null });
        return [{ affectedRows: 1 }, []];
      }
      if (pp.startsWith('SELECT TERMS_HASH,') && pp.includes('FROM MEMECLAW_PLANS WHERE TERMS_HASH = ?')) {
        return [this.memeclawPlans.filter((r) => r.terms_hash === params[0]).map((r) => ({ ...r })), []];
      }
      if (pp.startsWith('UPDATE MEMECLAW_PLANS SET USED_AT = ? WHERE TERMS_HASH = ?')) {
        const row = this.memeclawPlans.find((r) => r.terms_hash === params[1]
          && (!pp.includes('AND USED_AT IS NULL') || r.used_at == null));
        if (!row) return [{ affectedRows: 0 }, []];
        row.used_at = params[0];
        return [{ affectedRows: 1 }, []];
      }
      if (pp.startsWith('DELETE FROM MEMECLAW_PLANS WHERE CREATED_AT < ?')) {
        const before = new Date(params[0]).getTime();
        const keep = this.memeclawPlans.filter((r) => !(new Date(r.created_at).getTime() < before
          && (!pp.includes('AND USED_AT IS NULL') || r.used_at == null)));
        const n = this.memeclawPlans.length - keep.length;
        this.memeclawPlans = keep;
        return [{ affectedRows: n }, []];
      }
      if (pp.startsWith('INSERT IGNORE INTO MEMECLAW_COINS')) {
        const [token, chain_id, factory, creator, name, symbol, terms_hash, tx_hash, block_number, launched_at,
          doge_reserve, token_reserve, hidden_at, hidden_reason, created_at] = params;
        if (this.memeclawCoins.some((r) => r.token === token)) return [{ affectedRows: 0 }, []];
        this.memeclawCoins.push({ token, chain_id, factory, creator, name, symbol, description: null, terms_hash,
          terms_recorded: 0, tx_hash, block_number, launched_at, doge_reserve, token_reserve, last_block: null,
          last_log_index: null, trade_count: 0, last_trade_at: null, seal: null, seal_payload: null, sealed_at: null,
          hidden_at, hidden_reason, created_at });
        return [{ affectedRows: 1 }, []];
      }
      if (pp.startsWith('UPDATE MEMECLAW_COINS SET DESCRIPTION = ?, TERMS_RECORDED = 1, SEAL = ?')) {
        const row = this.memeclawCoins.find((r) => r.token === params[4]
          && (!pp.includes('AND SEAL IS NULL') || r.seal == null)
          && (!pp.includes('AND TERMS_HASH = ?') || r.terms_hash === params[5]));
        if (!row) return [{ affectedRows: 0 }, []];
        Object.assign(row, { description: params[0], terms_recorded: 1, seal: params[1], seal_payload: params[2],
          sealed_at: params[3] });
        return [{ affectedRows: 1 }, []];
      }
      if (pp.startsWith('UPDATE MEMECLAW_COINS SET HIDDEN_AT = ?, HIDDEN_REASON = ? WHERE TOKEN = ?')) {
        const row = this.memeclawCoins.find((r) => r.token === params[2]);
        if (!row) return [{ affectedRows: 0 }, []];
        row.hidden_at = params[0]; row.hidden_reason = params[1];
        return [{ affectedRows: 1 }, []];
      }
      if (pp.startsWith('UPDATE MEMECLAW_COINS SET TRADE_COUNT = TRADE_COUNT + 1 WHERE TOKEN = ?')) {
        const row = this.memeclawCoins.find((r) => r.token === params[0]);
        if (!row) return [{ affectedRows: 0 }, []];
        row.trade_count += 1;
        return [{ affectedRows: 1 }, []];
      }
      if (pp.startsWith('UPDATE MEMECLAW_COINS SET DOGE_RESERVE = ?, TOKEN_RESERVE = ?, LAST_BLOCK = ?')) {
        const [doge, tok, block, idx, at, token, b1, b2, i2] = params;
        const guarded = pp.includes('(LAST_BLOCK IS NULL OR LAST_BLOCK < ? OR (LAST_BLOCK = ? AND LAST_LOG_INDEX < ?))');
        const row = this.memeclawCoins.find((r) => r.token === token && (!guarded || r.last_block == null
          || r.last_block < b1 || (r.last_block === b2 && r.last_log_index < i2)));
        if (!row) return [{ affectedRows: 0 }, []];
        Object.assign(row, { doge_reserve: doge, token_reserve: tok, last_block: block, last_log_index: idx,
          last_trade_at: at });
        return [{ affectedRows: 1 }, []];
      }
      if (pp.startsWith('SELECT SEAL FROM MEMECLAW_COINS WHERE SEALED_AT >= ? AND SEALED_AT < ?')) {
        const lo = new Date(params[0]).getTime(); const hi = new Date(params[1]).getTime();
        return [this.memeclawCoins.filter((r) => r.sealed_at && new Date(r.sealed_at).getTime() >= lo
          && new Date(r.sealed_at).getTime() < hi).map((r) => ({ seal: r.seal })), []];
      }
      if (pp.startsWith('SELECT COUNT(*) AS N FROM MEMECLAW_COINS WHERE CREATOR = ?')) {
        return [[{ n: this.memeclawCoins.filter((r) => r.creator === params[0]).length }], []];
      }
      if (pp.startsWith('SELECT TOKEN, CHAIN_ID,') && pp.includes('FROM MEMECLAW_COINS')) {
        if (pp.includes('WHERE TOKEN = ?')) {
          return [this.memeclawCoins.filter((r) => r.token === params[0]).map((r) => ({ ...r })), []];
        }
        if (pp.includes('WHERE SEAL = ?')) {
          return [this.memeclawCoins.filter((r) => r.seal != null && r.seal === params[0]).map((r) => ({ ...r })), []];
        }
        if (pp.includes('ORDER BY BLOCK_NUMBER DESC LIMIT 500')) {
          return [this.memeclawCoins.slice().sort((a, b) => b.block_number - a.block_number).slice(0, 500)
            .map((r) => ({ ...r })), []];
        }
      }
      // ── practice mode (lib/memeclaw_paper.js). FOR UPDATE is a lock in
      // MySQL and nothing here: the shim runs one statement at a time.
      if (pp.startsWith('INSERT INTO MEMECLAW_PAPER_PLAYERS')) {
        const [id, key_hash, doge, created_at] = params;
        if (this.memeclawPaperPlayers.some((r) => r.id === id || r.key_hash === key_hash)) {
          const err = new Error(`Duplicate entry '${id}' for key 'PRIMARY'`);
          err.code = 'ER_DUP_ENTRY'; err.errno = 1062;
          throw err;
        }
        this.memeclawPaperPlayers.push({ id, key_hash, doge: String(doge), launches_today: 0, launches_day: null,
          refilled_at: null, created_at });
        return [{ affectedRows: 1 }, []];
      }
      if (pp.startsWith('SELECT ID, KEY_HASH,') && pp.includes('FROM MEMECLAW_PAPER_PLAYERS WHERE KEY_HASH = ?')) {
        return [this.memeclawPaperPlayers.filter((r) => r.key_hash === params[0]).map((r) => ({ ...r })), []];
      }
      if (pp.startsWith('SELECT ID, KEY_HASH,') && pp.includes('FROM MEMECLAW_PAPER_PLAYERS WHERE ID = ?')) {
        return [this.memeclawPaperPlayers.filter((r) => r.id === params[0]).map((r) => ({ ...r })), []];
      }
      if (pp.startsWith('UPDATE MEMECLAW_PAPER_PLAYERS SET DOGE = ?, REFILLED_AT = ? WHERE ID = ?')) {
        const row = this.memeclawPaperPlayers.find((r) => r.id === params[2]);
        if (!row) return [{ affectedRows: 0 }, []];
        row.doge = String(params[0]); row.refilled_at = params[1];
        return [{ affectedRows: 1 }, []];
      }
      if (pp.startsWith('UPDATE MEMECLAW_PAPER_PLAYERS SET DOGE = ? WHERE ID = ?')) {
        const row = this.memeclawPaperPlayers.find((r) => r.id === params[1]);
        if (!row) return [{ affectedRows: 0 }, []];
        row.doge = String(params[0]);
        return [{ affectedRows: 1 }, []];
      }
      if (pp.startsWith('UPDATE MEMECLAW_PAPER_PLAYERS SET LAUNCHES_TODAY = ?, LAUNCHES_DAY = ? WHERE ID = ?')) {
        const row = this.memeclawPaperPlayers.find((r) => r.id === params[2]);
        if (!row) return [{ affectedRows: 0 }, []];
        row.launches_today = Number(params[0]); row.launches_day = params[1];
        return [{ affectedRows: 1 }, []];
      }
      if (pp.startsWith('DELETE FROM MEMECLAW_PAPER_PLAYERS WHERE ID = ?')) {
        const n = this.memeclawPaperPlayers.length;
        this.memeclawPaperPlayers = this.memeclawPaperPlayers.filter((r) => r.id !== params[0]);
        return [{ affectedRows: n - this.memeclawPaperPlayers.length }, []];
      }
      if (pp.startsWith('DELETE FROM MEMECLAW_PAPER_HOLDINGS WHERE PLAYER = ?')) {
        const n = this.memeclawPaperHoldings.length;
        this.memeclawPaperHoldings = this.memeclawPaperHoldings.filter((r) => r.player !== params[0]);
        return [{ affectedRows: n - this.memeclawPaperHoldings.length }, []];
      }
      if (pp.startsWith('SELECT COIN, AMOUNT FROM MEMECLAW_PAPER_HOLDINGS WHERE PLAYER = ?')) {
        return [this.memeclawPaperHoldings.filter((r) => r.player === params[0]).map((r) => ({ coin: r.coin, amount: r.amount })), []];
      }
      if (pp.startsWith('SELECT AMOUNT FROM MEMECLAW_PAPER_HOLDINGS WHERE PLAYER = ? AND COIN = ?')) {
        return [this.memeclawPaperHoldings.filter((r) => r.player === params[0] && r.coin === params[1])
          .map((r) => ({ amount: r.amount })), []];
      }
      if (pp.startsWith('INSERT INTO MEMECLAW_PAPER_HOLDINGS (PLAYER, COIN, AMOUNT) VALUES (?, ?, ?) ON DUPLICATE KEY UPDATE AMOUNT = VALUES(AMOUNT)')) {
        const row = this.memeclawPaperHoldings.find((r) => r.player === params[0] && r.coin === params[1]);
        if (row) row.amount = String(params[2]);
        else this.memeclawPaperHoldings.push({ player: params[0], coin: params[1], amount: String(params[2]) });
        return [{ affectedRows: row ? 2 : 1 }, []];
      }
      if (pp.startsWith('INSERT INTO MEMECLAW_PAPER_COINS')) {
        const [id, name, symbol, description, creator, token_reserve, created_at] = params;
        if (this.memeclawPaperCoins.some((r) => r.id === id)) {
          const err = new Error(`Duplicate entry '${id}' for key 'PRIMARY'`);
          err.code = 'ER_DUP_ENTRY'; err.errno = 1062;
          throw err;
        }
        this.memeclawPaperCoins.push({ id, name, symbol, description, creator, doge_reserve: '0',
          token_reserve: String(token_reserve), trade_count: 0, created_at, last_trade_at: null, hidden_at: null, hidden_reason: null });
        return [{ affectedRows: 1 }, []];
      }
      if (pp.startsWith('SELECT ID, NAME, SYMBOL,') && pp.includes('FROM MEMECLAW_PAPER_COINS')) {
        if (pp.includes('WHERE ID = ?')) return [this.memeclawPaperCoins.filter((r) => r.id === params[0]).map((r) => ({ ...r })), []];
        if (pp.includes('ORDER BY CREATED_AT DESC LIMIT 500')) {
          return [this.memeclawPaperCoins.slice().sort((a, b) => new Date(b.created_at) - new Date(a.created_at)).slice(0, 500)
            .map((r) => ({ ...r })), []];
        }
      }
      if (pp.startsWith('UPDATE MEMECLAW_PAPER_COINS SET DOGE_RESERVE = ?, TOKEN_RESERVE = ?, TRADE_COUNT = TRADE_COUNT + 1, LAST_TRADE_AT = ? WHERE ID = ?')) {
        const row = this.memeclawPaperCoins.find((r) => r.id === params[3]);
        if (!row) return [{ affectedRows: 0 }, []];
        row.doge_reserve = String(params[0]); row.token_reserve = String(params[1]);
        row.trade_count += 1; row.last_trade_at = params[2];
        return [{ affectedRows: 1 }, []];
      }
      if (pp.startsWith('UPDATE MEMECLAW_PAPER_COINS SET HIDDEN_AT = ?, HIDDEN_REASON = ? WHERE ID = ?')) {
        const row = this.memeclawPaperCoins.find((r) => r.id === params[2]);
        if (!row) return [{ affectedRows: 0 }, []];
        row.hidden_at = params[0]; row.hidden_reason = params[1];
        return [{ affectedRows: 1 }, []];
      }
      if (pp.startsWith('INSERT INTO MEMECLAW_PAPER_TRADES')) {
        const [coin, player, is_buy, doge_amount, token_amount, doge_reserve, token_reserve, created_at] = params;
        const id = this._nextPaperTradeId++;
        this.memeclawPaperTrades.push({ id, coin, player, is_buy, doge_amount: String(doge_amount),
          token_amount: String(token_amount), doge_reserve: String(doge_reserve), token_reserve: String(token_reserve), created_at });
        return [{ affectedRows: 1, insertId: id }, []];
      }
      if (pp.startsWith('SELECT ID, COIN, PLAYER,') && pp.includes('FROM MEMECLAW_PAPER_TRADES WHERE COIN = ? ORDER BY ID DESC LIMIT 50')) {
        return [this.memeclawPaperTrades.filter((r) => r.coin === params[0]).sort((a, b) => b.id - a.id).slice(0, 50)
          .map((r) => ({ ...r })), []];
      }
      if (pp.startsWith('INSERT IGNORE INTO MEMECLAW_TRADES')) {
        const [tx_hash, log_index, token, trader, is_buy, doge_amount, token_amount, doge_reserve, token_reserve,
          block_number, block_time] = params;
        if (this.memeclawTrades.some((r) => r.tx_hash === tx_hash && r.log_index === log_index)) {
          return [{ affectedRows: 0 }, []];
        }
        this.memeclawTrades.push({ tx_hash, log_index, token, trader, is_buy, doge_amount, token_amount,
          doge_reserve, token_reserve, block_number, block_time });
        return [{ affectedRows: 1 }, []];
      }
      if (pp.startsWith('SELECT TX_HASH, LOG_INDEX,') && pp.includes('FROM MEMECLAW_TRADES')) {
        if (pp.includes('WHERE TOKEN = ? AND TRADER = ?')) {
          return [this.memeclawTrades.filter((r) => r.token === params[0] && r.trader === params[1])
            .map((r) => ({ ...r })), []];
        }
        if (pp.includes('WHERE TOKEN = ? ORDER BY BLOCK_NUMBER DESC, LOG_INDEX DESC LIMIT 50')) {
          return [this.memeclawTrades.filter((r) => r.token === params[0])
            .sort((a, b) => (b.block_number - a.block_number) || (b.log_index - a.log_index)).slice(0, 50)
            .map((r) => ({ ...r })), []];
        }
      }
    }

    // NO BRANCH MATCHED. This used to `return [[], []]` — the shim inventing
    // an answer it does not have, in the one shape this repository treats as
    // the founding defect: a failed read rendering as an empty result.
    //
    // It is not hypothetical and it is not rare in consequence. Every test in
    // the ~2,400-test web suite runs against this class, so an unimplemented
    // statement did not fail — it passed, quietly, and the surface above it
    // was asserted to be correct while reading from nothing. `flight_cache`
    // above was exactly that: four writes and a read, all answered with empty
    // rows, all green.
    //
    // Measured before switching: logging every fall-through across the whole
    // suite produced five hits and a single table. So this throw costs
    // nothing today, and the next unimplemented statement announces itself
    // instead of being absorbed.
    //
    // The message carries `describeSql`'s short descriptor — a verb and a
    // table name from DDL this repository authors. No values, no user data,
    // no secrets, same contract as `_lastStatement`.
    const err = new Error(
      `MemoryDB has no handler for: ${describeSql(sql) || 'unrecognised statement'}. `
      + 'The in-memory shim answers only the statements it implements; '
      + 'returning empty rows here would report "no data" for a query that '
      + 'was never run. Add a branch for it in MemoryDB.query().');
    err.code = 'ER_MEMORYDB_UNIMPLEMENTED';
    throw err;
  }
}

if (!USE_MYSQL) {
  memDb = new MemoryDB();
  pool = memDb;
  console.log('Using in-memory database (no DATABASE_URL found)');
}

/**
 * Every table the migration creates. Kept beside the DDL and pinned to it by
 * a test, so the two cannot drift: a new CREATE TABLE without a new entry
 * here would make the fast path below skip it forever.
 */
const EXPECTED_TABLES = Object.freeze([
  'users',
  'trades',
  'equity_snapshots',
  'scan_cache',
  'flovia_reads',
  'wallet_link_codes',
  'wallet_link_nonces',
  'auth_attempts',
  'oauth_states',
  'job_runs',
  'job_state',
  'rate_hits',
  'signals',
  'push_subscriptions',
  'copy_subscriptions',
  'user_profiles',
  'agent_letters',
  'user_alerts',
  'user_alert_trips',
  'user_strategies',
  'reports_cache',
  'flight_cache',
  'pending_stance',
  'agent_events',
  'bot_sealing_key',
  'pending_credentials',
  'exchange_status',
  'exchange_venue_status',
  'pending_controls',
  'user_controls',
  'pending_flatten',
  'arena_accounts',
  'arena_positions',
  'arena_trades',
  'arena_api_keys',
  'arena_envelopes',
  'signal_prefs',
  'signal_email_optin',
  'signal_events',
  'signal_email_deliveries',
  'agents',
  'scan_seals',
  'v21_receipts',
  'learn_diary',
  'learn_progress',
  'seal_roots',
  'seal_root_anchors',
  'seal_root_ots',
  'arena_seasons',
  'arena_follows',
  'user_watchlist',
  'duel_rounds',
  'duel_picks',
  'siwf_nonces',
  'pi_payments',
  'pi_coach_usage',
  'pi_testnet_signins',
  'pi_testnet_a2u',
  'memeclaw_plans',
  'memeclaw_coins',
  'memeclaw_trades',
  'memeclaw_paper_players',
  'memeclaw_paper_coins',
  'memeclaw_paper_holdings',
  'memeclaw_paper_trades',
]);

/**
 * Is the schema already in place? True only when EVERY expected table exists
 * (a partial schema must still run the full DDL), false when the database
 * answered and something is missing, and a THROW when it did not answer.
 *
 * Why this exists: the migration is 33 distributed DDL statements, and on a
 * serverless cluster it takes minutes. Re-running it on every boot to create
 * tables that already exist burned that time on each restart, held the
 * readiness gate closed the whole while, and spent connections doing nothing.
 * One information_schema query answers the same question in milliseconds.
 *
 * The query carries its own time limit: a connection that answers nothing
 * fails in SCHEMA_CHECK_TIMEOUT_MS, as a connect that answers nothing already
 * does in mysql2's connectTimeout (10 s), instead of holding the instance
 * not-ready for the whole migration attempt. What an unanswered check means is
 * schemaPath()'s decision, below.
 */
const SCHEMA_CHECK_TIMEOUT_MS = 10000;

// Columns added to `users` after it first shipped, reconciled on the fast path
// for the same reason as the signal columns above. `farcaster_fid` reached
// production only because its change also added a TABLE (siwf_nonces), which
// forced one full DDL run; a column added on its own would never have run
// anywhere the schema was already current. Each may carry the index it needs.
const REQUIRED_USER_COLUMNS = Object.freeze({
  // The Pi Network user, as Pi's /v2/me names it for this app (routes/pi_auth.js).
  pi_uid: 'VARCHAR(64) DEFAULT NULL',
  // When the member turned off the mail that is not a security notice
  // (lib/email_prefs.js). NULL is opted in, the default.
  email_opted_out_at: 'DATETIME DEFAULT NULL',
  // When the one-time first-steps mail was claimed for this member
  // (lib/onboarding_mail.js). Set before the send, so a member gets it once.
  onboarding_email_sent_at: 'DATETIME DEFAULT NULL',
});
const USER_COLUMN_INDEXES = Object.freeze({
  // One Pi account is one RUNECLAW account.
  pi_uid: 'CREATE UNIQUE INDEX idx_users_pi_uid ON users (pi_uid)',
});

async function ensureUserColumns() {
  const [rows] = await pool.query({
    sql: `SELECT COLUMN_NAME AS c FROM information_schema.COLUMNS
          WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'users'`,
    timeout: SCHEMA_CHECK_TIMEOUT_MS,
  });
  const have = new Set((rows || []).map(
    (r) => String(r.c || r.COLUMN_NAME || '').toLowerCase()));
  const missing = Object.keys(REQUIRED_USER_COLUMNS).filter((c) => !have.has(c));
  if (!missing.length) return [];
  const additions = missing.map(
    (c) => `ADD COLUMN ${c} ${REQUIRED_USER_COLUMNS[c]}`).join(', ');
  await pool.query(`ALTER TABLE users ${additions}`);
  for (const c of missing) {
    if (!USER_COLUMN_INDEXES[c]) continue;
    try {
      await pool.query(USER_COLUMN_INDEXES[c]);
    } catch (e) {
      // Already there is the state we wanted; anything else is not.
      if (!e || e.code !== 'ER_DUP_KEYNAME') throw e;
    }
  }
  return missing;
}

async function schemaIsCurrent() {
  const [rows] = await pool.query({
    sql: 'SELECT TABLE_NAME AS t FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE()',
    timeout: SCHEMA_CHECK_TIMEOUT_MS,
  });
  const have = new Set((rows || []).map((r) => String(r.t || r.TABLE_NAME || '').toLowerCase()));
  return EXPECTED_TABLES.every((t) => have.has(t.toLowerCase()));
}

// Columns added after the signals table first shipped. The table-only fast
// path must reconcile these before it returns: CREATE TABLE IF NOT EXISTS does
// not evolve an existing table, and skipping every DDL statement otherwise
// leaves the reader and writer permanently ahead of production's schema.
const REQUIRED_SIGNAL_COLUMNS = Object.freeze({
  net_rr: 'DECIMAL(10,4) DEFAULT NULL',
  rr_fee_losing: 'TINYINT(1) DEFAULT NULL',
});

async function ensureSignalColumns() {
  const [rows] = await pool.query({
    sql: `SELECT COLUMN_NAME AS c FROM information_schema.COLUMNS
          WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'signals'`,
    timeout: SCHEMA_CHECK_TIMEOUT_MS,
  });
  const have = new Set((rows || []).map(
    (r) => String(r.c || r.COLUMN_NAME || '').toLowerCase()));
  const missing = Object.keys(REQUIRED_SIGNAL_COLUMNS).filter((c) => !have.has(c));
  if (!missing.length) return [];
  const additions = missing.map(
    (c) => `ADD COLUMN ${c} ${REQUIRED_SIGNAL_COLUMNS[c]}`).join(', ');
  await pool.query(`ALTER TABLE signals ${additions}`);
  return missing;
}

// The Daily Duel's categories (2026-10-19) added columns to two tables that
// every production database already had, so the fast path — which returns
// before the ALTERs below it — would have left them without a `kind` and
// without a mover's second price: the net_rr lesson, a third time, caught by
// test/fast_path_reconciles_every_later_column.test.js before it shipped.
const REQUIRED_DUEL_ROUND_COLUMNS = Object.freeze({
  kind: "VARCHAR(12) NOT NULL DEFAULT 'direction'",
  symbol_b: 'VARCHAR(20) NULL',
  threshold_pct: 'DOUBLE NULL',
  // A football round's teams and kick-off, as JSON text (lib/sports_feed.js).
  meta: 'TEXT NULL',
  // The round's commitment (Provable Calls v6): sealed when dealt, stance
  // included, revealed once the player has called (lib/callseal.js).
  seal: 'VARCHAR(64) NULL',
  seal_payload: 'TEXT NULL',
  // Chips (2026-10-22, lib/duel_chips.js): the decimal odds per pick the
  // round was dealt at, as JSON text, and the table they came from. NULL is
  // a round dealt without chips (the layer off, or a match the feed prices
  // nowhere), never odds of zero.
  odds: 'TEXT NULL',
  odds_source: 'VARCHAR(24) NULL',
});
const REQUIRED_DUEL_PICK_COLUMNS = Object.freeze({
  entry_price_b: 'DOUBLE NULL',
  settle_price_b: 'DOUBLE NULL',
  // The settlement's own receipt (Provable Calls v7), naming the call seal.
  settle_seal: 'VARCHAR(64) NULL',
  settle_payload: 'TEXT NULL',
  // A second reading at settlement (lib/second_price.js): the other source's
  // price per leg, and whether it disagreed. NULL is "not checked" on all
  // three, which every settlement before 2026-10-20 is.
  settle_second_price: 'DOUBLE NULL',
  settle_second_price_b: 'DOUBLE NULL',
  settle_disputed: 'TINYINT NULL',
  // The chips put with the call (lib/duel_chips.js). NULL is "no chips were
  // put", never 0: a call without chips and a call with none are one thing,
  // and zero is refused at the door.
  chips: 'INT NULL',
  // A flag and a review (lib/duel_review.js): the player who made the call
  // may flag its settlement within the check window, and the operator's
  // review of a flagged or disputed settlement writes a receipt of its own.
  // All NULL until each happens; the settlement's own receipt never changes.
  flagged_at: 'TIMESTAMP NULL',
  review_state: 'VARCHAR(10) NULL',
  review_outcome: 'VARCHAR(8) NULL',
  review_seal: 'VARCHAR(64) NULL',
  review_payload: 'TEXT NULL',
  reviewed_at: 'TIMESTAMP NULL',
});
// The share card's book (2026-10-20): `trades` is on every production
// database, so the ALTER below the fast path never runs there. Reconciled
// here, as the signal and user columns are; the fast-path test caught the
// column sitting below the mark when the branch met the merged tree.
const REQUIRED_TRADE_COLUMNS = Object.freeze({
  // 'paper' | 'live' from the bot's record, NULL when the row carried none.
  book: 'VARCHAR(5) DEFAULT NULL',
  // The `record_source` the bot push named (lib/bot_record.js), NULL when it
  // named none and on every row written before 2026-12-19.
  source: 'VARCHAR(40) NULL',
});
/** `pick` must hold a mover's 'second': the width the categories need. */
const DUEL_PICK_WIDTH = 8;

async function ensureTableColumns(table, required) {
  const [rows] = await pool.query({
    sql: `SELECT COLUMN_NAME AS c FROM information_schema.COLUMNS
          WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = '${table}'`,
    timeout: SCHEMA_CHECK_TIMEOUT_MS,
  });
  const have = new Set((rows || []).map(
    (r) => String(r.c || r.COLUMN_NAME || '').toLowerCase()));
  const missing = Object.keys(required).filter((c) => !have.has(c));
  if (!missing.length) return [];
  const additions = missing.map((c) => `ADD COLUMN ${c} ${required[c]}`).join(', ');
  await pool.query(`ALTER TABLE ${table} ${additions}`);
  return missing;
}

/**
 * Widen duel_picks.pick to DUEL_PICK_WIDTH where it is narrower. The width is
 * READ first: a MODIFY run blind on every boot is a table rewrite on a
 * serverless cluster, and an unreadable width is left alone and said so,
 * never widened on a guess.
 */
async function ensureDuelPickWidth() {
  const [rows] = await pool.query({
    sql: `SELECT CHARACTER_MAXIMUM_LENGTH AS n FROM information_schema.COLUMNS
          WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'duel_picks' AND COLUMN_NAME = 'pick'`,
    timeout: SCHEMA_CHECK_TIMEOUT_MS,
  });
  const row = (rows || [])[0];
  const n = row == null ? NaN : Number(row.n != null ? row.n : row.CHARACTER_MAXIMUM_LENGTH);
  if (!Number.isFinite(n)) {
    console.error('duel_picks.pick width could not be read; not widened');
    return false;
  }
  if (n >= DUEL_PICK_WIDTH) return false;
  await pool.query(`ALTER TABLE duel_picks MODIFY COLUMN pick VARCHAR(${DUEL_PICK_WIDTH}) NOT NULL`);
  return true;
}

/**
 * seal_root_anchors was sized for EVM chains: `tx` for a 66-character 0x hash
 * and `from_addr` for a 42-character 0x address. A Solana signature is up to
 * 88 base58 characters and a Solana address up to 44, and MySQL refuses a
 * value that does not fit (strict mode), so a verified Solana anchor would be
 * dropped at the INSERT. Widened where narrower; READ first, as the pick
 * width is, and an unreadable width is left alone and said so.
 */
const ANCHOR_TX_WIDTH = 100;
const ANCHOR_FROM_WIDTH = 64;
async function ensureAnchorWidths() {
  const [rows] = await pool.query({
    sql: `SELECT COLUMN_NAME AS c, CHARACTER_MAXIMUM_LENGTH AS n FROM information_schema.COLUMNS
          WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'seal_root_anchors' AND COLUMN_NAME IN ('tx', 'from_addr')`,
    timeout: SCHEMA_CHECK_TIMEOUT_MS,
  });
  const width = {};
  for (const r of rows || []) {
    width[String(r.c || r.COLUMN_NAME || '').toLowerCase()] = Number(r.n != null ? r.n : r.CHARACTER_MAXIMUM_LENGTH);
  }
  const changes = [];
  for (const [col, want, nullity] of [['tx', ANCHOR_TX_WIDTH, 'NOT NULL'], ['from_addr', ANCHOR_FROM_WIDTH, 'NULL']]) {
    const n = Object.prototype.hasOwnProperty.call(width, col) ? width[col] : NaN;
    if (!Number.isFinite(n)) {
      console.error(`seal_root_anchors.${col} width could not be read; not widened`);
      continue;
    }
    if (n < want) changes.push(`MODIFY COLUMN ${col} VARCHAR(${want}) ${nullity}`);
  }
  if (!changes.length) return [];
  await pool.query(`ALTER TABLE seal_root_anchors ${changes.join(', ')}`);
  return changes;
}

/**
 * A football call has no entry price, so `entry_price` must take NULL. Read
 * first, for the same reasons as the width above; an unreadable answer is
 * left alone and said so.
 */
async function ensureDuelPickEntryNullable() {
  const [rows] = await pool.query({
    sql: `SELECT IS_NULLABLE AS n FROM information_schema.COLUMNS
          WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'duel_picks' AND COLUMN_NAME = 'entry_price'`,
    timeout: SCHEMA_CHECK_TIMEOUT_MS,
  });
  const row = (rows || [])[0];
  const v = row == null ? '' : String(row.n != null ? row.n : row.IS_NULLABLE || '').toUpperCase();
  if (v !== 'YES' && v !== 'NO') {
    console.error('duel_picks.entry_price nullability could not be read; not changed');
    return false;
  }
  if (v === 'YES') return false;
  await pool.query('ALTER TABLE duel_picks MODIFY COLUMN entry_price DOUBLE NULL');
  return true;
}

/**
 * Which way migrate() goes: 'fast' (every table is there), 'ddl' (the database
 * answered and something is missing), or a throw (it did not answer: this
 * attempt fails, and server.js's retry loop asks again a second later, on a
 * fresh connection).
 *
 * THREE ANSWERS, NOT TWO (2026-10-11). The check used to return false on any
 * error, so a check the database never answered ran the full DDL. Measured on
 * the live site: a new instance whose first contact with the database was slow
 * spent its first attempt in the 33 statements until the 180 s attempt cap,
 * and became ready 3.5 minutes after it started, answering every /api/ call
 * `starting` the whole time; instances whose first check answered were ready
 * in 1 to 6 seconds. An unanswered check still never SKIPS the migration: it
 * keeps the instance not-ready, and after UNREADABLE_CHECKS_BEFORE_DDL of them
 * in a row the DDL runs anyway, so a database whose information_schema can
 * never be read still gets its schema.
 */
const UNREADABLE_CHECKS_BEFORE_DDL = 3;
let _unreadableChecks = 0;

async function schemaPath(check = schemaIsCurrent) {
  let current;
  try {
    current = await check();
  } catch (err) {
    _unreadableChecks += 1;
    if (_unreadableChecks < UNREADABLE_CHECKS_BEFORE_DDL) throw err;
    _unreadableChecks = 0;
    return 'ddl';
  }
  _unreadableChecks = 0;
  return current ? 'fast' : 'ddl';
}

/** Test seam: forget the unanswered checks, as a fresh process has none. */
function _resetSchemaPath() {
  _unreadableChecks = 0;
}

/**
 * The per-(user, venue) connection status, in a table BORN keyed that way.
 *
 * `exchange_status` was created keyed on user_id alone, and the migration
 * that re-keyed it could not run on TiDB (see migrate()). A new table needs
 * no ALTER, no DROP PRIMARY KEY and no RENAME, so it is created the same way
 * on every engine, and the legacy table is left exactly as it is.
 *
 * Seeded ONCE, from the legacy table, while it is still empty: INSERT IGNORE,
 * so a pair already present is never overwritten. Through query(), the text
 * protocol, as all DDL here is. A failed seed is logged with its code and
 * not thrown: the table is a mirror of what the bot acked, and an empty one
 * reads "not connected" until the next ack, which is honest; a website that
 * will not boot over it is not.
 */
// The parameter is named `pool` on purpose: migration_ddl.test.js finds every
// CREATE TABLE by `pool.query(`, and this one must be held to the same checks.
async function ensureVenueStatusTable(pool) {
  await pool.query(`
    CREATE TABLE IF NOT EXISTS exchange_venue_status (
      user_id INT NOT NULL,
      exchange VARCHAR(16) NOT NULL DEFAULT 'bitget',
      connected BOOLEAN DEFAULT FALSE,
      last_error VARCHAR(200) DEFAULT NULL,
      updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
      PRIMARY KEY (user_id, exchange)
    )
  `);
  try {
    const [rows] = await pool.query('SELECT COUNT(*) AS n FROM exchange_venue_status');
    const n = Number(rows && rows[0] && rows[0].n);
    if (n === 0) {
      await pool.query(`
        INSERT IGNORE INTO exchange_venue_status (user_id, exchange, connected, last_error, updated_at)
        SELECT user_id, COALESCE(NULLIF(exchange, ''), 'bitget'), connected, last_error, updated_at
        FROM exchange_status
      `);
    }
  } catch (e) {
    console.error('exchange_venue_status seed failed (%s): %s', e.code || e.name, e.message);
  }
}

async function migrate() {
  // DDL goes through query(), NOT execute().
  //
  // execute() uses mysql2's binary PREPARED-STATEMENT protocol, and server
  // support for PREPARING DDL is not universal — TiDB answers a statement it
  // cannot prepare with ER_PARSE_ERROR (1064), a SYNTAX error, for SQL that is
  // perfectly valid. That is what took the website's database down: the
  // connection, TLS and the credentials were all fine and the server was
  // answering, but every migration attempt died on a 1064 that named nothing,
  // which read for hours like a connection-string or an allowlist fault.
  //
  // Nothing here is parameterised — 32 CREATE TABLE statements, no
  // placeholders, no bound values — so preparing them buys exactly nothing and
  // costs portability. query() sends the text protocol, which is what DDL
  // wants. Every OTHER call in this file still uses execute(): those carry
  // user values, and prepared statements are how they stay injection-safe.
  if (USE_MYSQL) {
    // Fast path: if every table is already there, the 33 statements below
    // are no-ops that still cost minutes on a serverless cluster. Skip them.
    // A check the database did not answer throws out of here (schemaPath).
    if (await schemaPath() === 'fast') {
      const added = await ensureSignalColumns();
      if (added.length) console.log(`Signals schema reconciled: ${added.join(', ')}`);
      const addedUsers = await ensureUserColumns();
      if (addedUsers.length) console.log(`Users schema reconciled: ${addedUsers.join(', ')}`);
      const addedTrades = await ensureTableColumns('trades', REQUIRED_TRADE_COLUMNS);
      if (addedTrades.length) console.log(`Trades schema reconciled: ${addedTrades.join(', ')}`);
      const addedRounds = await ensureTableColumns('duel_rounds', REQUIRED_DUEL_ROUND_COLUMNS);
      if (addedRounds.length) console.log(`Duel rounds schema reconciled: ${addedRounds.join(', ')}`);
      const addedPicks = await ensureTableColumns('duel_picks', REQUIRED_DUEL_PICK_COLUMNS);
      if (addedPicks.length) console.log(`Duel picks schema reconciled: ${addedPicks.join(', ')}`);
      if (await ensureDuelPickWidth()) console.log(`Duel picks schema reconciled: pick widened to ${DUEL_PICK_WIDTH}`);
      if (await ensureDuelPickEntryNullable()) console.log('Duel picks schema reconciled: entry_price takes NULL');
      const widened = await ensureAnchorWidths();
      if (widened.length) console.log(`Seal root anchors schema reconciled: ${widened.join(', ')}`);
      console.log('Schema already current — skipping full DDL');
      return 'fast';
    }
    await pool.query(`
      CREATE TABLE IF NOT EXISTS users (
        id INT AUTO_INCREMENT PRIMARY KEY,
        email VARCHAR(255) UNIQUE NOT NULL,
        password_hash VARCHAR(255) NOT NULL,
        plan VARCHAR(50) DEFAULT 'free',
        telegram_linked BOOLEAN DEFAULT FALSE,
        telegram_id VARCHAR(32) DEFAULT NULL,
        link_token VARCHAR(100),
        link_token_expires TIMESTAMP NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
      )
    `);
    // Back-fill telegram_id on pre-existing deployments (CREATE TABLE IF NOT
    // EXISTS won't add it). Ignore the duplicate-column error if already present.
    try {
      await pool.execute('ALTER TABLE users ADD COLUMN telegram_id VARCHAR(32) DEFAULT NULL');
    } catch (e) { /* column already exists — fine */ }
    // Token epoch (M12): bumped on logout and on password change, so every
    // token minted before that moment stops verifying. Without it a stolen
    // 30-day JWT was an unrevocable month of account access — including
    // submitting exchange API keys. `bot/api/token_store.py` has done this
    // since RC-AUD-020; the Express side never got it.
    //
    // DEFAULT 0 matters: existing users get epoch 0, and tokens minted before
    // this column existed carry no epoch, which reads as 0 — so nobody is
    // logged out by the deploy that adds it.
    try {
      await pool.execute('ALTER TABLE users ADD COLUMN token_epoch INT NOT NULL DEFAULT 0');
    } catch (e) { /* exists */ }
    // 2FA (MH1): TOTP secret, enabled flag, hashed one-time backup codes.
    try {
      await pool.execute('ALTER TABLE users ADD COLUMN totp_secret VARCHAR(64) DEFAULT NULL');
    } catch (e) { /* exists */ }
    try {
      await pool.execute('ALTER TABLE users ADD COLUMN totp_enabled TINYINT NOT NULL DEFAULT 0');
    } catch (e) { /* exists */ }
    try {
      await pool.execute('ALTER TABLE users ADD COLUMN totp_backup_codes TEXT DEFAULT NULL');
    } catch (e) { /* exists */ }
    // OAuth: google_id + avatar_url, and password_hash must be nullable
    // (OAuth accounts have no password). Each guarded — ignore if present.
    try {
      await pool.execute('ALTER TABLE users ADD COLUMN google_id VARCHAR(64) DEFAULT NULL');
    } catch (e) { /* exists */ }
    try {
      await pool.execute('ALTER TABLE users ADD COLUMN avatar_url VARCHAR(512) DEFAULT NULL');
    } catch (e) { /* exists */ }
    // Social OAuth expansion: Discord + X (Twitter) provider identities.
    try {
      await pool.execute('ALTER TABLE users ADD COLUMN discord_id VARCHAR(64) DEFAULT NULL');
    } catch (e) { /* exists */ }
    try {
      await pool.execute('ALTER TABLE users ADD COLUMN x_id VARCHAR(64) DEFAULT NULL');
    } catch (e) { /* exists */ }
    // Multi-venue exchange keys used to re-key exchange_status here with
    // `ALTER TABLE ... DROP PRIMARY KEY, ADD PRIMARY KEY (user_id, exchange)`
    // inside a catch that swallowed every failure. TiDB cannot drop a
    // clustered integer primary key, so on the production database it never
    // ran, the table kept PRIMARY KEY (user_id), and every ack's
    // `ON DUPLICATE KEY UPDATE exchange = ...` rewrote a user's ONE row: a
    // refused Bybit key overwrote a connected Bitget row. The per-venue table
    // below is created with its key instead (ensureVenueStatusTable).
    // Alerts 2.0: recurring mode + cooldown on pre-existing deployments.
    try {
      await pool.execute("ALTER TABLE user_alerts ADD COLUMN mode VARCHAR(12) NOT NULL DEFAULT 'once'");
    } catch (e) { /* exists */ }
    try {
      await pool.execute('ALTER TABLE user_alerts ADD COLUMN cooldown_min INT NOT NULL DEFAULT 60');
    } catch (e) { /* exists */ }
    // Self-custody sign-in: the user's EVM wallet address (lowercased, unique).
    try {
      await pool.execute('ALTER TABLE users ADD COLUMN wallet_address VARCHAR(42) DEFAULT NULL');
    } catch (e) { /* exists */ }
    // Solana WATCH address (base58, read-only mirror — no signing surface).
    try {
      await pool.execute('ALTER TABLE users ADD COLUMN sol_address VARCHAR(48) DEFAULT NULL');
    } catch (e) { /* exists */ }
    // Was that address PROVEN by an ed25519 signature, or merely typed in?
    // The server has always verified the signature correctly and returned the
    // answer — then discarded it, so a proven address and a pasted one were
    // stored identically and both rendered as "watch address". Defaults to 0,
    // which is the honest reading of every row that existed before this column:
    // unverified until someone signs.
    try {
      await pool.execute('ALTER TABLE users ADD COLUMN sol_verified TINYINT(1) NOT NULL DEFAULT 0');
    } catch (e) { /* exists */ }
    try {
      await pool.execute('CREATE UNIQUE INDEX idx_users_wallet_address ON users (wallet_address)');
    } catch (e) { /* index exists */ }
    try {
      await pool.execute('ALTER TABLE users MODIFY COLUMN password_hash VARCHAR(255) NULL');
    } catch (e) { /* already nullable */ }
    // Account management: email verification + password reset. Tokens are
    // stored HASHED (sha256 hex) — a DB leak can't be replayed to reset/verify.
    // Each ALTER is guarded so re-running migrate() on a live DB is a no-op.
    try {
      await pool.execute('ALTER TABLE users ADD COLUMN email_verified BOOLEAN DEFAULT FALSE');
    } catch (e) { /* exists */ }
    try {
      await pool.execute('ALTER TABLE users ADD COLUMN verify_token VARCHAR(100) DEFAULT NULL');
    } catch (e) { /* exists */ }
    try {
      await pool.execute('ALTER TABLE users ADD COLUMN verify_token_expires TIMESTAMP NULL');
    } catch (e) { /* exists */ }
    try {
      await pool.execute('ALTER TABLE users ADD COLUMN reset_token VARCHAR(100) DEFAULT NULL');
    } catch (e) { /* exists */ }
    try {
      await pool.execute('ALTER TABLE users ADD COLUMN reset_token_expires TIMESTAMP NULL');
    } catch (e) { /* exists */ }
    // Invite / referral: each user's own share code + who referred them.
    try {
      await pool.execute('ALTER TABLE users ADD COLUMN referral_code VARCHAR(16) DEFAULT NULL');
    } catch (e) { /* exists */ }
    try {
      await pool.execute('ALTER TABLE users ADD COLUMN referred_by INT DEFAULT NULL');
    } catch (e) { /* exists */ }
    try {
      await pool.execute('CREATE UNIQUE INDEX idx_users_referral_code ON users (referral_code)');
    } catch (e) { /* index exists */ }
    // Leaderboard opt-in: an anonymous display handle (NULL = not on the board).
    try {
      await pool.execute('ALTER TABLE users ADD COLUMN leaderboard_handle VARCHAR(24) DEFAULT NULL');
    } catch (e) { /* exists */ }
    try {
      await pool.execute('CREATE UNIQUE INDEX idx_users_leaderboard_handle ON users (leaderboard_handle)');
    } catch (e) { /* index exists */ }
    // Welcome-back digest: when the user last read /api/since (NULL = never).
    try {
      await pool.execute('ALTER TABLE users ADD COLUMN last_seen_at TIMESTAMP NULL DEFAULT NULL');
    } catch (e) { /* exists */ }
    await pool.query(`
      CREATE TABLE IF NOT EXISTS trades (
        id INT AUTO_INCREMENT PRIMARY KEY,
        user_id INT NOT NULL,
        symbol VARCHAR(30) NOT NULL,
        direction VARCHAR(10) NOT NULL,
        entry_price DECIMAL(18,8) NOT NULL,
        exit_price DECIMAL(18,8),
        size_usd DECIMAL(14,2) NOT NULL,
        pnl DECIMAL(14,2),
        fees DECIMAL(14,2) DEFAULT 0,
        status VARCHAR(10) DEFAULT 'OPEN',
        pattern VARCHAR(100),
        stop_loss DECIMAL(18,8),
        take_profit DECIMAL(18,8),
        opened_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        closed_at TIMESTAMP NULL,
        notes TEXT DEFAULT NULL,
        venue VARCHAR(20) NOT NULL DEFAULT 'bitget',
        book VARCHAR(5) DEFAULT NULL,
        source VARCHAR(40) NULL,
        INDEX idx_user_status (user_id, status),
        INDEX idx_user_opened (user_id, opened_at)
      )
    `);
    // Back-fill notes on pre-existing deployments (CREATE TABLE IF NOT EXISTS
    // won't add it). Ignore the duplicate-column error if already present.
    try {
      await pool.execute('ALTER TABLE trades ADD COLUMN notes TEXT DEFAULT NULL');
    } catch (e) { /* column already exists — fine */ }
    // WHERE THE TRADE HAPPENED. The bot learned to record this (TradeExecution
    // and JournalEntry both carry it), and the attribution died at the wire:
    // this table had no column for it and the sync sent none, so the dashboard
    // — the surface someone actually looks at — could never show it.
    //
    // NOT NULL DEFAULT 'bitget' because that is what every existing row IS. A
    // nullable column would make history read as "venue unknown" when it is
    // known perfectly well, and would put a NULL through every group-by.
    try {
      await pool.execute(
        "ALTER TABLE trades ADD COLUMN venue VARCHAR(20) NOT NULL DEFAULT 'bitget'");
    } catch (e) { /* column already exists — fine */ }
    // WHICH BOOK the trade was on: 'paper' or 'live', as the bot said, and
    // NULL when it did not (a row synced by an older bot, or one whose record
    // carried no flag). Nullable on purpose, unlike `venue`: the agent's
    // record has carried both books over time, so a default here would be a
    // guess, and the share card built from this row prints a PAPER or LIVE
    // chip only from a value the bot sent.
    try {
      await pool.execute('ALTER TABLE trades ADD COLUMN book VARCHAR(5) DEFAULT NULL');
    } catch (e) { /* column already exists — fine */ }
    // WHICH ACCOUNT the row came from: the `record_source` a bot push named
    // (lib/bot_record.js). NULL when the push named none, which is every row
    // before this column, so a default would be a guess here too.
    try {
      await pool.execute('ALTER TABLE trades ADD COLUMN source VARCHAR(40) NULL');
    } catch (e) { /* column already exists — fine */ }
    // Multi-venue selection, for deployments whose tables predate it. Nullable
    // on BOTH: NULL means "nothing proposed" / "the bot has not told us yet",
    // and neither is the same as "no venues".
    for (const stmt of [
      'ALTER TABLE pending_controls ADD COLUMN venues VARCHAR(200) DEFAULT NULL',
      'ALTER TABLE user_controls ADD COLUMN venues VARCHAR(200) DEFAULT NULL',
      'ALTER TABLE user_controls ADD COLUMN venues_mode VARCHAR(16) DEFAULT NULL',
    ]) {
      try { await pool.execute(stmt); } catch (e) { /* already there — fine */ }
    }
    await pool.query(`
      CREATE TABLE IF NOT EXISTS equity_snapshots (
        id INT AUTO_INCREMENT PRIMARY KEY,
        user_id INT NOT NULL,
        equity DECIMAL(14,2) NOT NULL,
        snapshot_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        INDEX idx_user_snap (user_id, snapshot_at)
      )
    `);
    await pool.query(`
      CREATE TABLE IF NOT EXISTS scan_cache (
        id INT PRIMARY KEY DEFAULT 1,
        scan_json LONGTEXT NOT NULL,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
      )
    `);
    // Remembered Flovia reads (lib/flovia_reads.js): one row per key, so a
    // read good for a day is made once across every instance. expires_at is
    // the row's own horizon; a stale row reads as absent.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS flovia_reads (
        k VARCHAR(190) PRIMARY KEY,
        payload MEDIUMTEXT NOT NULL,
        read_at TIMESTAMP NOT NULL,
        expires_at TIMESTAMP NOT NULL,
        INDEX idx_flovia_reads_exp (expires_at)
      )
    `);
    // Phone/QR wallet-link: short-lived single-use codes + sign nonces persisted
    // so the flow survives a web restart or a second instance between "show QR"
    // and "phone signs" (see lib/wallet_link_store). expires_at is epoch ms.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS wallet_link_codes (
        code VARCHAR(32) PRIMARY KEY,
        user_id VARCHAR(64) NOT NULL,
        expires_at BIGINT NOT NULL
      )
    `);
    await pool.query(`
      CREATE TABLE IF NOT EXISTS wallet_link_nonces (
        address VARCHAR(64) PRIMARY KEY,
        message TEXT NOT NULL,
        expires_at BIGINT NOT NULL
      )
    `);
    // Shared by every web instance: the host replaces its instance about every
    // 70 seconds, with overlap, so per-process state does not survive. Failure
    // counters for the login and second-factor limits (lib/durable_attempts;
    // the key is a hash, never an email or address) and the OAuth handoff
    // between /start and /callback (lib/oauth_state_store). Times are epoch ms.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS auth_attempts (
        attempt_key VARCHAR(96) PRIMARY KEY,
        fails INT NOT NULL,
        first_at BIGINT NOT NULL,
        locked_until BIGINT NULL
      )
    `);
    await pool.query(`
      CREATE TABLE IF NOT EXISTS oauth_states (
        state_key VARCHAR(128) PRIMARY KEY,
        kind VARCHAR(8) NOT NULL,
        payload TEXT NOT NULL,
        expires_at BIGINT NOT NULL
      )
    `);
    // Timed jobs, for the same reason: when each job last started, claimed by
    // one conditional UPDATE so exactly one instance runs it when it is due
    // (lib/shared_schedule), and what each job remembers between runs, as JSON
    // (lib/job_state). Times are epoch ms.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS job_runs (
        job VARCHAR(64) PRIMARY KEY,
        last_started BIGINT NOT NULL
      )
    `);
    await pool.query(`
      CREATE TABLE IF NOT EXISTS job_state (
        job VARCHAR(64) PRIMARY KEY,
        state MEDIUMTEXT NOT NULL,
        updated_at BIGINT NOT NULL
      )
    `);
    // Request limits (lib/rate_limit), for the same reason: one row per
    // (limiter, hashed key, window), raised by a conditional UPDATE so the
    // instances share one count. expires_at is the end of the window after
    // the row's own, the last moment it is read.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS rate_hits (
        bucket_key VARCHAR(128) PRIMARY KEY,
        hits INT NOT NULL,
        expires_at BIGINT NOT NULL,
        KEY idx_rate_hits_expires (expires_at)
      )
    `);
    // Global signal stream (every generated signal, taken or not). signal_key is
    // a stable per-signal id from the bot so re-syncs UPSERT (update outcome)
    // instead of duplicating. pnl/status are filled when the signal resolves.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS signals (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        signal_key VARCHAR(128) NOT NULL UNIQUE,
        symbol VARCHAR(32) NOT NULL,
        direction VARCHAR(8) NOT NULL,
        confidence DECIMAL(6,4) DEFAULT 0,
        score DECIMAL(10,4) DEFAULT 0,
        pattern VARCHAR(64) DEFAULT NULL,
        regime VARCHAR(32) DEFAULT NULL,
        entry_price DECIMAL(20,8) DEFAULT 0,
        stop_loss DECIMAL(20,8) DEFAULT 0,
        take_profit DECIMAL(20,8) DEFAULT 0,
        rr DECIMAL(10,4) DEFAULT 0,
        net_rr DECIMAL(10,4) DEFAULT NULL,
        rr_fee_losing TINYINT(1) DEFAULT NULL,
        thesis TEXT DEFAULT NULL,
        status VARCHAR(16) DEFAULT 'NEW',
        pnl DECIMAL(20,8) DEFAULT NULL,
        signal_type VARCHAR(64) DEFAULT NULL,
        timeframe VARCHAR(32) DEFAULT NULL,
        source VARCHAR(64) DEFAULT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        resolved_at TIMESTAMP NULL DEFAULT NULL,
        seal VARCHAR(64) DEFAULT NULL,
        seal_payload TEXT DEFAULT NULL,
        sealed_at TIMESTAMP NULL DEFAULT NULL,
        expires_at TIMESTAMP NULL DEFAULT NULL,
        INDEX idx_created (created_at),
        INDEX idx_symbol (symbol),
        INDEX idx_expires (expires_at)
      )
    `);
    // Provable Calls columns for pre-existing installs (fresh installs get
    // them from the CREATE above).
    for (const ddl of [
      'ALTER TABLE signals ADD COLUMN seal VARCHAR(64) DEFAULT NULL',
      'ALTER TABLE signals ADD COLUMN seal_payload TEXT DEFAULT NULL',
      'ALTER TABLE signals ADD COLUMN sealed_at TIMESTAMP NULL DEFAULT NULL',
      // When the signal stops being live, stated by the bot (its idea TTL).
      // The copy readers select on it; nothing ever wrote the 'OPEN' status
      // they used to select on.
      'ALTER TABLE signals ADD COLUMN expires_at TIMESTAMP NULL DEFAULT NULL',
      // Setup-cell dimensions. Nullable, no filler default: a row that never
      // recorded a timeframe must not become timeframe='' or 'unknown'.
      'ALTER TABLE signals ADD COLUMN signal_type VARCHAR(64) DEFAULT NULL',
      'ALTER TABLE signals ADD COLUMN timeframe VARCHAR(32) DEFAULT NULL',
      'ALTER TABLE signals ADD COLUMN source VARCHAR(64) DEFAULT NULL',
      // What the fees leave of `rr`, as the bot states it, and which absence
      // a null `net_rr` is (1: the target does not cover the fees). Both
      // null on a row written before them: no claim about fees, never 0.
      'ALTER TABLE signals ADD COLUMN net_rr DECIMAL(10,4) DEFAULT NULL',
      'ALTER TABLE signals ADD COLUMN rr_fee_losing TINYINT(1) DEFAULT NULL',
    ]) {
      try { await pool.execute(ddl); } catch (e) { /* exists */ }
    }
    // Web-push subscriptions (opt-in, per browser). endpoint is the unique
    // key so re-subscribing the same browser updates instead of duplicating.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS push_subscriptions (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        user_id INT NOT NULL,
        endpoint VARCHAR(500) NOT NULL UNIQUE,
        keys_json TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        INDEX idx_push_user (user_id)
      )
    `);
    // Strategy-Agent follows (Marketplace Phase 3). A user "follows" a listed
    // agent to surface its live would-take picks and (opt-in) milestone alerts.
    // Follow-only — nothing here moves real funds; copying is user-initiated and
    // paper-only via the normal trade ticket. agent_id is a catalogue slug.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS copy_subscriptions (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        user_id INT NOT NULL,
        agent_id VARCHAR(64) NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE KEY uniq_copy_user_agent (user_id, agent_id),
        INDEX idx_copy_user (user_id)
      )
    `);
    // Per-user agent profile: the user's OWN risk preference (display + chat
    // context only — never touches the operator bot's global stance), pinned
    // watchlist, and UI prefs. JSON columns are validated/whitelisted by
    // routes/profile.js before write.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS user_profiles (
        user_id INT PRIMARY KEY,
        risk_pref VARCHAR(16) DEFAULT NULL,
        watchlist TEXT DEFAULT NULL,
        prefs TEXT DEFAULT NULL,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
      )
    `);
    // Weekly agent letters — one per completed ISO week, composed entirely
    // from recorded data (lib/letter.js). week_key is the natural key.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS agent_letters (
        id INT AUTO_INCREMENT PRIMARY KEY,
        week_key VARCHAR(10) NOT NULL UNIQUE,
        generated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        letter_json LONGTEXT NOT NULL
      )
    `);
    // Custom user alerts ("tell me when BTC drops below 100k"). One-shot
    // tripwires: the alert engine (lib/alerts.js) evaluates active rows
    // against public tickers and deactivates a row as it trips. Notification
    // only — an alert can never place or touch a trade.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS user_alerts (
        id INT AUTO_INCREMENT PRIMARY KEY,
        user_id INT NOT NULL,
        symbol VARCHAR(24) NOT NULL,
        metric VARCHAR(20) NOT NULL DEFAULT 'price',
        op VARCHAR(2) NOT NULL,
        threshold DOUBLE NOT NULL,
        mode VARCHAR(12) NOT NULL DEFAULT 'once',
        cooldown_min INT NOT NULL DEFAULT 60,
        active TINYINT NOT NULL DEFAULT 1,
        trigger_price DOUBLE DEFAULT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        triggered_at TIMESTAMP NULL DEFAULT NULL,
        INDEX idx_alerts_user (user_id),
        INDEX idx_alerts_active (active)
      )
    `);
    // One row per TRIP of a user alert, read by the bot's poll so a linked
    // Telegram account gets the same sentence the push carried. Written
    // beside the push, never instead of it; `tg_delivered_at` is the bot's
    // ack and `tg_result` says sent or failed-with-reason, so a blocked bot
    // does not retry one trip forever.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS user_alert_trips (
        id INT AUTO_INCREMENT PRIMARY KEY,
        alert_id INT NOT NULL,
        user_id INT NOT NULL,
        title VARCHAR(120) NOT NULL,
        body VARCHAR(500) NOT NULL,
        value DOUBLE DEFAULT NULL,
        tripped_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        tg_delivered_at TIMESTAMP NULL DEFAULT NULL,
        tg_result VARCHAR(80) DEFAULT NULL,
        INDEX idx_alert_trips_user (user_id),
        INDEX idx_alert_trips_pending (tg_delivered_at)
      )
    `);
    // User-authored marketplace strategies. A strategy is a CONFIG (intent-rule
    // chips + prose), never a performance claim — no dollar/stat columns (§4).
    // `rules` is a JSON array of {type,value}; `visibility` gates the public
    // marketplace. Saving/publishing never touches a trade.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS user_strategies (
        id INT AUTO_INCREMENT PRIMARY KEY,
        user_id INT NOT NULL,
        slug VARCHAR(64) NOT NULL,
        name VARCHAR(80) NOT NULL,
        tagline VARCHAR(160),
        how VARCHAR(600),
        icon VARCHAR(8),
        rules JSON NOT NULL,
        risk_label VARCHAR(24),
        regime VARCHAR(24),
        horizon VARCHAR(24),
        visibility VARCHAR(12) NOT NULL DEFAULT 'draft',
        published_at TIMESTAMP NULL DEFAULT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        INDEX idx_strat_user (user_id),
        INDEX idx_strat_pub (visibility, slug)
      )
    `);
    // Back-fill published_at on pre-existing deployments (CREATE TABLE IF NOT
    // EXISTS won't add it). NULL for already-public legacy rows on purpose —
    // inventing a publish date they never had would be a fabricated number;
    // the public ordering falls back to created_at, which is real.
    try {
      await pool.execute('ALTER TABLE user_strategies ADD COLUMN published_at TIMESTAMP NULL DEFAULT NULL');
    } catch (e) { /* column already exists — fine */ }
    // Arena attribution: which signal (and which agent's pick) opened a paper
    // position, carried onto the closed trade. Nullable — only the verified
    // copy flow ever writes them; every other open stays NULL forever.
    for (const ddl of [
      'ALTER TABLE arena_positions ADD COLUMN signal_key VARCHAR(128) NULL',
      'ALTER TABLE arena_positions ADD COLUMN agent_slug VARCHAR(64) NULL',
      'ALTER TABLE arena_trades ADD COLUMN signal_key VARCHAR(128) NULL',
      'ALTER TABLE arena_trades ADD COLUMN agent_slug VARCHAR(64) NULL',
      'ALTER TABLE arena_trades ADD INDEX idx_arena_trades_agent (agent_slug)',
    ]) {
      try { await pool.execute(ddl); } catch (e) { /* already applied — fine */ }
    }
    // Bot-pushed intelligence reports (funding scan / arb tracker / parity /
    // yield radar) — single-row cache like scan_cache. The yield section is
    // operator-sensitive and only served to admin-plan users (routes/reports.js).
    await pool.query(`
      CREATE TABLE IF NOT EXISTS reports_cache (
        id INT PRIMARY KEY DEFAULT 1,
        reports_json LONGTEXT NOT NULL,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
      )
    `);
    // Guardian Flight Recorder cache (single row): the bot pushes recent joined
    // decision records + the engine-verified hash-chain status. Read-only
    // provenance surface for the website — the authoritative ledger lives
    // bot-side in logs/audit_chain.jsonl.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS flight_cache (
        id INT PRIMARY KEY DEFAULT 1,
        flight_json LONGTEXT NOT NULL,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
      )
    `);
    // Admin-queued strategy-stance change (global, single in-flight row).
    // The bot pulls it, re-verifies the requester's tier is 'admin' against
    // its OWN UserStore, applies RUNTIME.strategy_mode, then acks (deletes).
    await pool.query(`
      CREATE TABLE IF NOT EXISTS pending_stance (
        id INT PRIMARY KEY DEFAULT 1,
        mode VARCHAR(16) NOT NULL,
        requested_by INT NOT NULL,
        telegram_id VARCHAR(32) NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
      )
    `);
    // Public agent mind-stream feed (bot-pushed, SSE-rebroadcast). Bounded
    // ring: the sync route prunes to the newest ~500 rows. No user data —
    // operator-agent activity only, pre-sanitized bot-side (agent_feed.py).
    await pool.query(`
      CREATE TABLE IF NOT EXISTS agent_events (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        event_type VARCHAR(24) NOT NULL,
        severity VARCHAR(16) DEFAULT 'info',
        symbol VARCHAR(32) DEFAULT NULL,
        title VARCHAR(300) NOT NULL,
        body TEXT DEFAULT NULL,
        data_json TEXT DEFAULT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        INDEX idx_agent_events_created (created_at)
      )
    `);
    // The bot's PUBLIC sealing key, published over the bot-secret sync channel
    // (lib/sealing_key.js). Single row. Nothing secret lives here — the private
    // half never leaves the bot — but it is persisted rather than kept in
    // memory because the web app restarts on every deploy, and a key that died
    // with the process would leave the connect form off until the bot's next
    // hourly publish.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS bot_sealing_key (
        id TINYINT PRIMARY KEY,
        kid VARCHAR(32) NOT NULL,
        pem TEXT NOT NULL,
        alg VARCHAR(64) NOT NULL,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
      )
    `);
    // Pending exchange-credential submissions. The website seals the keys to
    // the bot's published key (RSA-OAEP + AES-256-GCM, above) — or, on a
    // deployment still running the legacy shared-key path, encrypts them under
    // WEB_CREDS_KEY — into encrypted_payload; the bot PULLS pending rows over
    // the shared-secret channel, imports them into its own Fernet store keyed
    // by telegram_id, then the row is deleted. One in-flight request per user
    // (UPSERT). Raw keys are NEVER stored in plaintext.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS pending_credentials (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        user_id INT NOT NULL UNIQUE,
        telegram_id VARCHAR(32) NOT NULL,
        exchange VARCHAR(16) DEFAULT 'bitget',
        action VARCHAR(16) DEFAULT 'connect',
        encrypted_payload TEXT DEFAULT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
      )
    `);
    // Per-user exchange connection status, set by the bot's ack after it imports
    // (connect) or removes (disconnect) the credentials. Drives the web UI badge.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS exchange_status (
        user_id INT NOT NULL,
        exchange VARCHAR(16) NOT NULL DEFAULT 'bitget',
        connected BOOLEAN DEFAULT FALSE,
        -- Why the last attempt failed, in the VENUE's own words, or NULL when
        -- the last attempt succeeded. Without it a rejected key had nowhere to
        -- land: the ack was discarded, the pending row was never cleared, and
        -- the card sat on "applying…" forever while the bot re-failed the same
        -- row every 30s. A user cannot fix "applying"; they can fix "IP not
        -- whitelisted".
        last_error VARCHAR(200) DEFAULT NULL,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        PRIMARY KEY (user_id, exchange)
      )
    `);
    // Back-fill on pre-existing deployments — CREATE TABLE IF NOT EXISTS will
    // not add it. NULL default, so a row written before this column existed
    // reads as "no recorded failure", which is what it means.
    try {
      await pool.execute('ALTER TABLE exchange_status ADD COLUMN last_error VARCHAR(200) DEFAULT NULL');
    } catch (e) { /* column already exists — fine */ }
    await ensureVenueStatusTable(pool);
    // Pending per-user live-control changes (flags/numbers, not secrets — no
    // encryption). The web queues a change; the bot pulls + applies it via the
    // UserStore (live on/off, per-trade margin cap, pause-to-paper), then acks.
    // NULL columns mean "leave unchanged". One in-flight request per user.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS pending_controls (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        user_id INT NOT NULL UNIQUE,
        telegram_id VARCHAR(32) NOT NULL,
        live_enabled TINYINT DEFAULT NULL,
        max_margin DECIMAL(20,2) DEFAULT NULL,
        paused TINYINT DEFAULT NULL,
        -- Multi-venue: the venues this user PROPOSES to trade on, comma-
        -- separated. THREE states, and collapsing any two of them is a bug:
        --   NULL  no venue change proposed (another control may be)
        --   ''    proposed: clear the selection, back to a single venue
        --   'a,b' proposed: trade these
        -- NULL vs '' is the difference between "leave my venues alone" and
        -- "turn multi-venue off", and a writer that sends '' for both would
        -- silently drop somebody's selection every time they changed an
        -- unrelated control.
        venues VARCHAR(200) DEFAULT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
      )
    `);
    // Current applied control state, written back by the bot's ack (the bot's
    // UserStore is the source of truth; this mirrors it for the web UI).
    await pool.query(`
      CREATE TABLE IF NOT EXISTS user_controls (
        user_id INT PRIMARY KEY,
        live_enabled BOOLEAN DEFAULT FALSE,
        max_margin DECIMAL(20,2) DEFAULT NULL,
        paused BOOLEAN DEFAULT FALSE,
        allowlisted BOOLEAN DEFAULT FALSE,
        -- The venues the BOT actually holds, written by its ack. Distinct from
        -- pending_controls.venues on purpose: a user who sets venues on the web
        -- and is shown a tick before the bot has applied them believes they are
        -- trading two venues while every order still goes to one. This module's
        -- own docstring records that exact failure for pause-to-paper — the site
        -- showed "paused" while confirmed trades went to the exchange.
        venues VARCHAR(200) DEFAULT NULL,
        -- off | shadow | enforce, from the bot's ack. Stored NEXT TO the
        -- selection because a stored selection reads back identically whether
        -- multi-venue is enforcing or off, so the selection alone cannot answer
        -- whether the book is actually spread across them. Same shape, same
        -- reason, as user_controls tracking paused separately from whether
        -- paper mode is even available.
        --
        -- Kept free of backticks and question marks on purpose: this comment
        -- lives INSIDE a JS template literal, so a backtick ends the string,
        -- and the injection-boundary test greps for a placeholder character
        -- within pool.query template literals without stripping comments.
        -- Prose that asks a question reads as an unprepared query. CLAUDE.md
        -- records four earlier false failures of that shape; this file just
        -- produced the fifth and sixth.
        venues_mode VARCHAR(16) DEFAULT NULL,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
      )
    `);
    // Emergency-stop flatten requests. Separate from pending_controls because the
    // bot processes it asynchronously (closes the user's live positions via THEIR
    // own executor) and must not clear the request until the close completes.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS pending_flatten (
        user_id INT PRIMARY KEY,
        telegram_id VARCHAR(32) NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
      )
    `);
    // Paper Trading Arena — virtual accounts for every registered user, no
    // exchange keys or bot gateway required. §4: virtual funds only; the public
    // leaderboard built on these shows percent return + opt-in handles only.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS arena_accounts (
        user_id INT PRIMARY KEY,
        balance DOUBLE NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
      )
    `);
    await pool.query(`
      CREATE TABLE IF NOT EXISTS arena_positions (
        id INT AUTO_INCREMENT PRIMARY KEY,
        user_id INT NOT NULL,
        symbol VARCHAR(20) NOT NULL,
        direction VARCHAR(5) NOT NULL,
        entry DOUBLE NOT NULL,
        margin DOUBLE NOT NULL,
        leverage INT NOT NULL,
        source VARCHAR(10) NOT NULL DEFAULT 'manual',
        tp DOUBLE NULL,
        sl DOUBLE NULL,
        exits_edited TINYINT(1) NOT NULL DEFAULT 0,
        trail_pct DOUBLE NULL,
        trade_key VARCHAR(40) NULL,
        seal VARCHAR(64) NULL,
        seal_payload TEXT NULL,
        sealed_at TIMESTAMP NULL,
        signal_key VARCHAR(128) NULL,
        agent_slug VARCHAR(64) NULL,
        opened_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        INDEX idx_arena_pos_user (user_id),
        INDEX idx_arena_pos_key (trade_key),
        INDEX idx_arena_pos_agent (agent_slug)
      )
    `);
    // Back-fill columns on pre-existing deployments (CREATE TABLE IF NOT
    // EXISTS won't add them).
    try {
      await pool.execute("ALTER TABLE arena_positions ADD COLUMN source VARCHAR(10) NOT NULL DEFAULT 'manual'");
    } catch (e) { /* already present */ }
    try { await pool.execute('ALTER TABLE arena_positions ADD COLUMN tp DOUBLE NULL'); } catch (e) { /* present */ }
    try { await pool.execute('ALTER TABLE arena_positions ADD COLUMN sl DOUBLE NULL'); } catch (e) { /* present */ }
    // Exit-edit marker: the open-time seal records the ORIGINAL exits, so a
    // later edit must be visible or the receipt overstates discipline.
    try { await pool.execute('ALTER TABLE arena_positions ADD COLUMN exits_edited TINYINT(1) NOT NULL DEFAULT 0'); } catch (e) { /* present */ }
    // Trailing distance (percent). When set, `sl` holds the ratcheted level.
    try { await pool.execute('ALTER TABLE arena_positions ADD COLUMN trail_pct DOUBLE NULL'); } catch (e) { /* present */ }
    // Provable Calls v2 — arena receipts sealed at open time.
    try { await pool.execute('ALTER TABLE arena_positions ADD COLUMN trade_key VARCHAR(40) NULL'); } catch (e) { /* present */ }
    try { await pool.execute('ALTER TABLE arena_positions ADD COLUMN seal VARCHAR(64) NULL'); } catch (e) { /* present */ }
    try { await pool.execute('ALTER TABLE arena_positions ADD COLUMN seal_payload TEXT NULL'); } catch (e) { /* present */ }
    try { await pool.execute('ALTER TABLE arena_positions ADD COLUMN sealed_at TIMESTAMP NULL'); } catch (e) { /* present */ }
    try { await pool.execute('ALTER TABLE arena_positions ADD INDEX idx_arena_pos_key (trade_key)'); } catch (e) { /* present */ }
    await pool.query(`
      CREATE TABLE IF NOT EXISTS arena_trades (
        id INT AUTO_INCREMENT PRIMARY KEY,
        user_id INT NOT NULL,
        symbol VARCHAR(20) NOT NULL,
        direction VARCHAR(5) NOT NULL,
        entry DOUBLE NOT NULL,
        exit_price DOUBLE NOT NULL,
        margin DOUBLE NOT NULL,
        leverage INT NOT NULL,
        pnl DOUBLE NOT NULL,
        reason VARCHAR(12) NOT NULL,
        trade_key VARCHAR(40) NULL,
        seal VARCHAR(64) NULL,
        seal_payload TEXT NULL,
        sealed_at TIMESTAMP NULL,
        signal_key VARCHAR(128) NULL,
        agent_slug VARCHAR(64) NULL,
        opened_at TIMESTAMP NULL,
        closed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        source VARCHAR(10) NOT NULL DEFAULT 'manual',
        INDEX idx_arena_tr_user (user_id),
        INDEX idx_arena_tr_key (trade_key),
        INDEX idx_arena_trades_agent (agent_slug)
      )
    `);
    // Provenance, carried from the position on close. `arena_positions` has
    // had `source` all along; the closed row did not, and the per-agent record
    // is built from CLOSED rows — so without this the record cannot tell a
    // trade the agent made itself from one a member copied, and would publish
    // the two summed under a heading that means only the second.
    try {
      await pool.execute("ALTER TABLE arena_trades ADD COLUMN source VARCHAR(10) NOT NULL DEFAULT 'manual'");
    } catch (e) { /* already present */ }
    await pool.query(`
      CREATE TABLE IF NOT EXISTS arena_api_keys (
        id INT AUTO_INCREMENT PRIMARY KEY,
        user_id INT NOT NULL,
        key_hash CHAR(64) NOT NULL,
        label VARCHAR(40) NOT NULL DEFAULT '',
        created_at TIMESTAMP NULL,
        last_used_at TIMESTAMP NULL,
        revoked_at TIMESTAMP NULL,
        agent_slug VARCHAR(64) NULL,
        UNIQUE KEY uniq_arena_key_hash (key_hash),
        KEY idx_arena_keys_user (user_id)
      )
    `);
    // The identity this key trades as. NULL means "trades as its owner", which
    // is every key that existed before this column — the agent record only
    // ever sees a slug that was deliberately bound.
    try {
      await pool.execute('ALTER TABLE arena_api_keys ADD COLUMN agent_slug VARCHAR(64) NULL');
    } catch (e) { /* already present */ }
    // Pre-signature scan receipts. The INPUT IS NEVER STORED — only its
    // sha256, inside `seal_payload`. Both scanners promise callers that
    // nothing they send is kept, and sealing must not quietly break that
    // promise: what is retained is a commitment to the bytes, which is
    // checkable by whoever holds them and inert to everyone else.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS scan_seals (
        id INT AUTO_INCREMENT PRIMARY KEY,
        scan_key VARCHAR(40) NOT NULL,
        user_id INT NULL,
        agent_slug VARCHAR(64) NULL,
        tool VARCHAR(32) NOT NULL,
        seal CHAR(64) NOT NULL,
        seal_payload TEXT NOT NULL,
        sealed_at TIMESTAMP NULL,
        UNIQUE KEY uniq_scan_key (scan_key),
        KEY idx_scan_seals_user (user_id),
        KEY idx_scan_seals_agent (agent_slug),
        KEY idx_scan_seals_sealed (sealed_at)
      )
    `);
    // v2.1 receipts (lib/v21_receipts.js, Provable Calls v12): each flip the
    // bot announces, sealed before it is sent, with how its delivery went.
    // One receipt per market and signal bar (uniq_v21_flip), so a second
    // request for the same flip cannot mint a second seal. `day` is the UTC
    // day of the 15m close the flip was read at. A day without a call is a
    // row too (kind 'no_call', v13, keyed nocall:<day>, so one per day); it
    // names no market, so its market columns are NULL. The TIMESTAMP columns are
    // NULL-able on purpose: a NOT NULL first TIMESTAMP can be set to the
    // current time by the delivery UPDATE on a server without
    // explicit_defaults_for_timestamp, which would move a seal to another day.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS v21_receipts (
        id INT AUTO_INCREMENT PRIMARY KEY,
        receipt_key VARCHAR(80) NOT NULL,
        kind VARCHAR(16) NOT NULL,
        day CHAR(10) NOT NULL,
        symbol VARCHAR(32) NULL,
        base VARCHAR(24) NULL,
        tier VARCHAR(16) NULL,
        bar_ts BIGINT NULL,
        close_ms BIGINT NULL,
        seal CHAR(64) NOT NULL,
        seal_payload TEXT NOT NULL,
        sealed_at TIMESTAMP NULL,
        delivery_reported_at TIMESTAMP NULL,
        recipients INT NULL,
        delivered INT NULL,
        unclocked INT NULL,
        failed INT NULL,
        first_delivered_s BIGINT NULL,
        last_delivered_s BIGINT NULL,
        UNIQUE KEY uniq_v21_receipt_key (receipt_key),
        UNIQUE KEY uniq_v21_flip (kind, symbol, bar_ts),
        KEY idx_v21_receipts_day (day),
        KEY idx_v21_receipts_sealed (sealed_at)
      )
    `);
    // Per-source signal preferences (lib/signal_prefs.js). NO ROW IS TODAY'S
    // BEHAVIOUR: Telegram on for a chat that watches, email off, so nobody
    // changes at deploy. Sources are config/signal_sources.json's ids.
    // `email_since` is when email was last switched on for the source: no
    // event before it is mailed. DATETIME, not TIMESTAMP, for the reason the
    // v21_receipts note gives.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS signal_prefs (
        user_id INT NOT NULL,
        source VARCHAR(32) NOT NULL,
        telegram TINYINT NOT NULL DEFAULT 1,
        email TINYINT NOT NULL DEFAULT 0,
        email_since DATETIME NULL,
        updated_at DATETIME NULL,
        PRIMARY KEY (user_id, source),
        KEY idx_signal_prefs_source (source, telegram)
      )
    `);
    // The double opt-in for signal email: one row per member, the address it
    // was asked for, and the SHA-256 of the confirmation token (never the
    // token). Confirmed only while `email` is still the account's address.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS signal_email_optin (
        user_id INT NOT NULL PRIMARY KEY,
        email VARCHAR(255) NOT NULL,
        token_hash CHAR(64) NULL,
        requested_at DATETIME NULL,
        confirmed_at DATETIME NULL
      )
    `);
    // A signal the bot sent to every watching chat, kept for the signal email
    // job (lib/signal_mail.js). One row per (source, event_key): a resent event
    // is a duplicate, not a second mail. Stored only while SIGNAL_EMAIL_ENABLED
    // is on. `event_at` is the bot's clock, shown in the mail; `created_at`
    // is this website's, which the job compares with its own times.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS signal_events (
        id INT AUTO_INCREMENT PRIMARY KEY,
        source VARCHAR(32) NOT NULL,
        event_key VARCHAR(191) NOT NULL,
        title VARCHAR(200) NOT NULL,
        event_at DATETIME NULL,
        created_at DATETIME NOT NULL,
        UNIQUE KEY uniq_signal_event (source, event_key),
        KEY idx_signal_events_created (created_at)
      )
    `);
    // One row per member per event mailed, written BEFORE the send: a rerun
    // or a second job never mails the same event twice.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS signal_email_deliveries (
        user_id INT NOT NULL,
        event_id INT NOT NULL,
        kind VARCHAR(8) NOT NULL,
        sent_at DATETIME NOT NULL,
        PRIMARY KEY (user_id, event_id),
        KEY idx_signal_deliveries_user (user_id, sent_at)
      )
    `);
    // Agent identity — a slug that belongs to someone. `seal`/`sealed_at`
    // are not decoration: lib/seal_roots.js selects seals by `sealed_at`
    // across every sealed surface, so a claim rides into that day's Merkle
    // root and is anchored on Base with the trades. "This agent existed on
    // this date" then rests on a block timestamp rather than on this column.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS agents (
        id INT AUTO_INCREMENT PRIMARY KEY,
        slug VARCHAR(64) NOT NULL,
        user_id INT NOT NULL,
        display_name VARCHAR(80) NULL,
        seal CHAR(64) NOT NULL,
        seal_payload TEXT NOT NULL,
        sealed_at TIMESTAMP NULL,
        created_at TIMESTAMP NULL,
        UNIQUE KEY uniq_agent_slug (slug),
        KEY idx_agents_user (user_id),
        KEY idx_agents_sealed (sealed_at)
      )
    `);
    await pool.query(`
      CREATE TABLE IF NOT EXISTS arena_envelopes (
        user_id INT PRIMARY KEY,
        source_text TEXT NOT NULL,
        rules_json TEXT NOT NULL,
        enabled TINYINT NOT NULL DEFAULT 1,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
      )
    `);
    await pool.query(`
      CREATE TABLE IF NOT EXISTS learn_diary (
        id INT AUTO_INCREMENT PRIMARY KEY,
        user_id INT NOT NULL,
        day CHAR(10) NOT NULL,
        body TEXT NOT NULL,
        created_at TIMESTAMP NULL,
        edited_at TIMESTAMP NULL,
        UNIQUE KEY uq_learn_user_day (user_id, day),
        INDEX idx_learn_user (user_id)
      )
    `);
    await pool.query(`
      CREATE TABLE IF NOT EXISTS learn_progress (
        id INT AUTO_INCREMENT PRIMARY KEY,
        user_id INT NOT NULL,
        slug VARCHAR(80) NOT NULL,
        done_at TIMESTAMP NULL,
        UNIQUE KEY uq_learn_prog (user_id, slug),
        INDEX idx_learn_prog_user (user_id)
      )
    `);
    // Durable idempotency for bot trade-event delivery (#1015 follow-up).
    // The in-process guard there covers the retry window -- seconds, per
    // container -- and a restart landing between an attempt and its retry
    // could still double-insert. This makes the database the authority.
    //
    // NULLABLE on purpose: MySQL permits many NULLs in a UNIQUE index, so
    // every pre-existing row keeps working untouched and only rows that
    // carry an id are constrained. An additive column plus an index; no
    // backfill, no rewrite of history.
    try { await pool.execute('ALTER TABLE trades ADD COLUMN event_id VARCHAR(64) NULL'); } catch (e) { /* present */ }
    try { await pool.execute('ALTER TABLE trades ADD UNIQUE INDEX idx_trades_event_id (event_id)'); } catch (e) { /* present */ }
    // RC-2026-001, the race the application-level check in
    // `app/auth.js` /validate-token cannot close on its own: two concurrent
    // calls can both read "this telegram_id is unclaimed" before either
    // writes. A unique index makes the second one lose at the database.
    // NULLs are unconstrained in a MySQL unique index, so the many accounts
    // that have never linked are untouched.
    //
    // This catch DISTINGUISHES where the ones around it deliberately do not,
    // and the difference matters here. `/* present */` reads every failure as
    // "the index is already there" — which, for an index whose job is to stop
    // an account takeover, would report a security control as installed on
    // exactly the deployment where it could not be. The two outcomes need
    // different words because they need different actions from an operator.
    try {
      await pool.execute(
        'ALTER TABLE users ADD UNIQUE INDEX uniq_users_telegram_id (telegram_id)');
    } catch (e) {
      const msg = (e && e.message) || '';
      if (e && e.code === 'ER_DUP_KEYNAME') {
        /* already installed by an earlier boot */
      } else if (e && e.code === 'ER_DUP_ENTRY') {
        console.error(
          'SECURITY: users.telegram_id holds DUPLICATE values, so the unique index ' +
          'was NOT installed. Two web accounts share one Telegram identity — which ' +
          'is the RC-2026-001 outcome. Find them with: SELECT telegram_id, ' +
          'COUNT(*) c FROM users WHERE telegram_id IS NOT NULL GROUP BY telegram_id ' +
          'HAVING c > 1; resolve, then restart to install the index.');
      } else {
        console.error('users.telegram_id unique index NOT installed:', msg);
      }
    }
    // Provable Calls v2 — the seal rides the position onto the closed trade.
    try { await pool.execute('ALTER TABLE arena_trades ADD COLUMN trade_key VARCHAR(40) NULL'); } catch (e) { /* present */ }
    try { await pool.execute('ALTER TABLE arena_trades ADD COLUMN seal VARCHAR(64) NULL'); } catch (e) { /* present */ }
    try { await pool.execute('ALTER TABLE arena_trades ADD COLUMN seal_payload TEXT NULL'); } catch (e) { /* present */ }
    try { await pool.execute('ALTER TABLE arena_trades ADD COLUMN sealed_at TIMESTAMP NULL'); } catch (e) { /* present */ }
    try { await pool.execute('ALTER TABLE arena_trades ADD INDEX idx_arena_tr_key (trade_key)'); } catch (e) { /* present */ }
    await pool.query(`
      CREATE TABLE IF NOT EXISTS seal_roots (
        day VARCHAR(10) PRIMARY KEY,
        root VARCHAR(64) NOT NULL,
        seal_count INT NOT NULL,
        leaves MEDIUMTEXT NULL,
        computed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        anchor_tx VARCHAR(66) NULL,
        anchored_at TIMESTAMP NULL
      )
    `);
    // Anchor columns for pre-existing deployments.
    try { await pool.execute('ALTER TABLE seal_roots ADD COLUMN anchor_tx VARCHAR(66) NULL'); } catch (e) { /* present */ }
    try { await pool.execute('ALTER TABLE seal_roots ADD COLUMN anchored_at TIMESTAMP NULL'); } catch (e) { /* present */ }
    // A day's root anchored on more than one chain (Base, the DogeOS testnet):
    // one row per (day, chain), written only after the chain verified the
    // transaction, first write wins. seal_roots.anchor_tx stays the Base leg's
    // older spelling and is read as such (lib/seal_roots.js anchorsFor).
    await pool.query(`
      CREATE TABLE IF NOT EXISTS seal_root_anchors (
        day VARCHAR(10) NOT NULL,
        chain VARCHAR(24) NOT NULL,
        tx VARCHAR(${ANCHOR_TX_WIDTH}) NOT NULL,
        from_addr VARCHAR(${ANCHOR_FROM_WIDTH}) NULL,
        block_time TIMESTAMP NULL,
        verified_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (day, chain)
      )
    `);
    // The day's root timestamped in Bitcoin through OpenTimestamps
    // (lib/root_ots.js): the proof file as base64, growing from "pending at
    // the calendars" to a path into a Bitcoin block. bitcoin_height is
    // written only after this server checked that block's header itself.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS seal_root_ots (
        day VARCHAR(10) NOT NULL PRIMARY KEY,
        root CHAR(64) NOT NULL,
        proof MEDIUMTEXT NOT NULL,
        calendars VARCHAR(512) NULL,
        bitcoin_height INT NULL,
        block_time TIMESTAMP NULL,
        submitted_at TIMESTAMP NULL,
        checked_at TIMESTAMP NULL
      )
    `);
    await pool.query(`
      CREATE TABLE IF NOT EXISTS arena_seasons (
        id INT AUTO_INCREMENT PRIMARY KEY,
        name VARCHAR(60) NOT NULL,
        starts_at TIMESTAMP NOT NULL,
        ends_at TIMESTAMP NOT NULL,
        announced_live TINYINT NOT NULL DEFAULT 0,
        announced_end TINYINT NOT NULL DEFAULT 0,
        rules TEXT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
      )
    `);
    // Sign In With Farcaster: server-issued, SINGLE-USE nonces.
    //
    // In a table rather than in memory because the web app may run more than
    // one replica: an in-process Set would issue a nonce on one and fail to
    // find it on the next, so sign-in would work or not depending on which
    // container answered. `used_at` is what makes replay impossible — the row
    // is not deleted on use, so a replayed nonce is DISTINGUISHABLE from one
    // that never existed, and the logs can tell those apart.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS siwf_nonces (
        nonce VARCHAR(64) PRIMARY KEY,
        created_at TIMESTAMP NOT NULL,
        expires_at TIMESTAMP NOT NULL,
        used_at TIMESTAMP NULL
      )
    `);
    // Farcaster identity, joining google_id / telegram_id / discord_id / x_id
    // on the same find-or-create path (auth.js `_PROVIDER_ID_COLUMN`).
    try {
      await pool.query('ALTER TABLE users ADD COLUMN farcaster_fid VARCHAR(32) DEFAULT NULL');
    } catch (e) { /* column already exists */ }
    try {
      await pool.query('CREATE UNIQUE INDEX idx_users_farcaster_fid ON users (farcaster_fid)');
    } catch (e) { /* index already exists */ }
    // Pi Network identity (routes/pi_auth.js). Also reconciled on the fast
    // path by ensureUserColumns(), which is where an existing deployment gets it.
    try {
      await pool.query('ALTER TABLE users ADD COLUMN pi_uid VARCHAR(64) DEFAULT NULL');
    } catch (e) { /* column already exists */ }
    try {
      await pool.query('CREATE UNIQUE INDEX idx_users_pi_uid ON users (pi_uid)');
    } catch (e) { /* index already exists */ }
    // Email preferences and the one-time first-steps mail. Also reconciled on
    // the fast path by ensureUserColumns() (REQUIRED_USER_COLUMNS).
    try {
      await pool.execute('ALTER TABLE users ADD COLUMN email_opted_out_at DATETIME DEFAULT NULL');
    } catch (e) { /* column already exists */ }
    try {
      await pool.execute('ALTER TABLE users ADD COLUMN onboarding_email_sent_at DATETIME DEFAULT NULL');
    } catch (e) { /* column already exists */ }
    // Ceremony flags back-fill for pre-existing deployments.
    try { await pool.execute('ALTER TABLE arena_seasons ADD COLUMN announced_live TINYINT NOT NULL DEFAULT 0'); } catch (e) { /* present */ }
    try { await pool.execute('ALTER TABLE arena_seasons ADD COLUMN announced_end TINYINT NOT NULL DEFAULT 0'); } catch (e) { /* present */ }
    // Season rule variants (JSON, null = open season) back-fill.
    try { await pool.execute('ALTER TABLE arena_seasons ADD COLUMN rules TEXT NULL'); } catch (e) { /* present */ }
    // Practice-follow: mirror engine signals into the PAPER arena account.
    // §4: paper only — this can never route to a live venue.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS arena_follows (
        user_id INT PRIMARY KEY,
        enabled TINYINT NOT NULL DEFAULT 0,
        margin DOUBLE NOT NULL,
        leverage INT NOT NULL,
        last_signal_id BIGINT NOT NULL DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
      )
    `);
    await pool.query(`
      CREATE TABLE IF NOT EXISTS user_watchlist (
        user_id INT NOT NULL,
        symbol VARCHAR(30) NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (user_id, symbol)
      )
    `);
    // Daily Duel — the prediction game. A round is a SYMBOL and the agent's
    // stance on it, shared by everyone that UTC day. The unique (day, idx) key
    // is what makes lazy creation race-safe: concurrent first-readers all
    // INSERT IGNORE and then read back the same three rows.
    //
    // Deliberately no price and no horizon here. Both belong to the pick, so
    // that a player calling late in the day gets their own 24h window instead
    // of a free look at how the day has already gone.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS duel_rounds (
        id INT AUTO_INCREMENT PRIMARY KEY,
        day CHAR(10) NOT NULL,
        idx TINYINT NOT NULL,
        kind VARCHAR(12) NOT NULL DEFAULT 'direction',
        symbol VARCHAR(20) NOT NULL,
        symbol_b VARCHAR(20) NULL,
        threshold_pct DOUBLE NULL,
        agent_direction VARCHAR(5) NULL,
        signal_key VARCHAR(128) NULL,
        meta TEXT NULL,
        seal VARCHAR(64) NULL,
        seal_payload TEXT NULL,
        odds TEXT NULL,
        odds_source VARCHAR(24) NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE KEY uniq_duel_round (day, idx),
        INDEX idx_duel_rounds_day (day)
      )
    `);
    // One call per player per round, write-once: the unique key is the
    // anti-cheat. A call cannot be revised after the outcome is visible
    // because a second write simply has nowhere to land.
    //
    // settle_price NULL means "not settled yet"; settle_state 'unresolved' is
    // the terminal "we never got a price". Both are absences and both are
    // excluded from accuracy — neither is ever written as a zero.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS duel_picks (
        id INT AUTO_INCREMENT PRIMARY KEY,
        user_id INT NOT NULL,
        round_id INT NOT NULL,
        pick VARCHAR(8) NOT NULL,
        entry_price DOUBLE NULL,
        entry_price_b DOUBLE NULL,
        resolves_at TIMESTAMP NOT NULL,
        settle_price DOUBLE NULL,
        settle_price_b DOUBLE NULL,
        settle_state VARCHAR(12) NULL,
        settled_at TIMESTAMP NULL,
        seal VARCHAR(64) NULL,
        seal_payload TEXT NULL,
        settle_seal VARCHAR(64) NULL,
        settle_payload TEXT NULL,
        settle_second_price DOUBLE NULL,
        settle_second_price_b DOUBLE NULL,
        settle_disputed TINYINT NULL,
        chips INT NULL,
        flagged_at TIMESTAMP NULL,
        review_state VARCHAR(10) NULL,
        review_outcome VARCHAR(8) NULL,
        review_seal VARCHAR(64) NULL,
        review_payload TEXT NULL,
        reviewed_at TIMESTAMP NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE KEY uniq_duel_pick (user_id, round_id),
        INDEX idx_duel_picks_user (user_id),
        INDEX idx_duel_picks_round (round_id),
        INDEX idx_duel_picks_due (settle_state, resolves_at)
      )
    `);
    // The categories (2026-10-19). A round that predates them has no `kind`
    // and reads as a classic (direction) round; `pick` widens from 5 to 8 so
    // a mover's 'second' fits. Each ALTER is its own statement: a column that
    // already exists is the expected refusal (ER_DUP_FIELDNAME) and is
    // ignored, anything else is logged by class and code so a migration that
    // did not land is visible at boot rather than at the first 'second' call.
    // Spelled out, not derived from the REQUIRED_DUEL_* lists above: the
    // fast-path test reads these statements as text and holds the two lists
    // to them both ways, which a template it cannot read would defeat.
    for (const sql of [
      "ALTER TABLE duel_rounds ADD COLUMN kind VARCHAR(12) NOT NULL DEFAULT 'direction'",
      'ALTER TABLE duel_rounds ADD COLUMN symbol_b VARCHAR(20) NULL',
      'ALTER TABLE duel_rounds ADD COLUMN threshold_pct DOUBLE NULL',
      'ALTER TABLE duel_rounds ADD COLUMN meta TEXT NULL',
      'ALTER TABLE duel_rounds ADD COLUMN seal VARCHAR(64) NULL',
      'ALTER TABLE duel_rounds ADD COLUMN seal_payload TEXT NULL',
      'ALTER TABLE duel_rounds ADD COLUMN odds TEXT NULL',
      'ALTER TABLE duel_rounds ADD COLUMN odds_source VARCHAR(24) NULL',
      'ALTER TABLE duel_picks ADD COLUMN entry_price_b DOUBLE NULL',
      'ALTER TABLE duel_picks ADD COLUMN settle_price_b DOUBLE NULL',
      'ALTER TABLE duel_picks ADD COLUMN settle_seal VARCHAR(64) NULL',
      'ALTER TABLE duel_picks ADD COLUMN settle_payload TEXT NULL',
      'ALTER TABLE duel_picks ADD COLUMN settle_second_price DOUBLE NULL',
      'ALTER TABLE duel_picks ADD COLUMN settle_second_price_b DOUBLE NULL',
      'ALTER TABLE duel_picks ADD COLUMN settle_disputed TINYINT NULL',
      'ALTER TABLE duel_picks ADD COLUMN chips INT NULL',
      'ALTER TABLE duel_picks ADD COLUMN flagged_at TIMESTAMP NULL',
      'ALTER TABLE duel_picks ADD COLUMN review_state VARCHAR(10) NULL',
      'ALTER TABLE duel_picks ADD COLUMN review_outcome VARCHAR(8) NULL',
      'ALTER TABLE duel_picks ADD COLUMN review_seal VARCHAR(64) NULL',
      'ALTER TABLE duel_picks ADD COLUMN review_payload TEXT NULL',
      'ALTER TABLE duel_picks ADD COLUMN reviewed_at TIMESTAMP NULL',
      `ALTER TABLE duel_picks MODIFY COLUMN pick VARCHAR(${DUEL_PICK_WIDTH}) NOT NULL`,
      'ALTER TABLE duel_picks MODIFY COLUMN entry_price DOUBLE NULL',
    ]) {
      try {
        await pool.execute(sql);
      } catch (e) {
        if (!(e && (e.code === 'ER_DUP_FIELDNAME' || e.errno === 1060))) {
          console.error('duel schema migration did not apply:',
            (e && e.constructor && e.constructor.name) || 'Error', e && e.code, sql.split(' ').slice(0, 5).join(' '));
        }
      }
    }
    // Pi tips (routes/pi_payments.js). One row per tip the server offered: the
    // amount is ours, never the page's. payment_id is Pi's id, written BEFORE
    // Pi is asked to approve, and unique, so one Pi payment settles one row;
    // txid is written before Pi is asked to complete. status: created,
    // approved, completed.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS pi_payments (
        id VARCHAR(32) PRIMARY KEY,
        user_id INT NOT NULL,
        kind VARCHAR(16) NOT NULL,
        amount DECIMAL(20,7) NOT NULL,
        payment_id VARCHAR(64) NULL,
        txid VARCHAR(128) NULL,
        status VARCHAR(16) NOT NULL,
        created_at TIMESTAMP NOT NULL,
        updated_at TIMESTAMP NOT NULL,
        UNIQUE KEY uq_pi_payments_payment (payment_id),
        INDEX idx_pi_payments_user (user_id)
      )
    `);
    // Ask the Claw (lib/pi_coach.js): questions a Pi account has asked on a
    // UTC day. The UPDATE's `count < ?` is the cap; the row is here, not in
    // memory, so a restart or a second instance does not grant a second
    // allowance.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS pi_coach_usage (
        user_id INT NOT NULL,
        day CHAR(10) NOT NULL,
        count INT NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, day)
      )
    `);
    // Testnet Pi app sign-ins (lib/pi_testnet_a2u.js). The uid /v2/me returned
    // when the request was the Testnet app. A payout is only offered to one
    // of these, and only while PI_TESTNET_A2U_ENABLED is exactly 1.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS pi_testnet_signins (
        uid VARCHAR(64) NOT NULL PRIMARY KEY,
        signed_in_at TIMESTAMP NOT NULL
      )
    `);
    // One Testnet App-to-User payment per uid, at most ten rows. payment_id
    // is Pi's id, written before the transaction is signed. status: open,
    // completed.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS pi_testnet_a2u (
        uid VARCHAR(64) NOT NULL PRIMARY KEY,
        amount DECIMAL(20,7) NOT NULL,
        payment_id VARCHAR(64) NULL,
        txid VARCHAR(128) NULL,
        status VARCHAR(16) NOT NULL,
        created_at TIMESTAMP NOT NULL,
        updated_at TIMESTAMP NOT NULL,
        UNIQUE KEY uq_pi_testnet_a2u_payment (payment_id)
      )
    `);
    // Memeclaw, the DogeOS-testnet launchpad (lib/memeclaw_store.js). No
    // user id anywhere: the chain names the creator and every trader.
    // Amounts are base-unit decimal strings, as the chain wrote them.
    await pool.query(`
      CREATE TABLE IF NOT EXISTS memeclaw_plans (
        terms_hash CHAR(66) NOT NULL PRIMARY KEY,
        chain_id INT NOT NULL,
        factory CHAR(42) NOT NULL,
        creator CHAR(42) NOT NULL,
        name VARCHAR(64) NOT NULL,
        symbol VARCHAR(16) NOT NULL,
        description VARCHAR(600) NOT NULL,
        dev_buy VARCHAR(80) NOT NULL,
        created_at DATETIME NOT NULL,
        used_at DATETIME NULL,
        INDEX idx_memeclaw_plans_created (created_at)
      )
    `);
    await pool.query(`
      CREATE TABLE IF NOT EXISTS memeclaw_coins (
        token CHAR(42) NOT NULL PRIMARY KEY,
        chain_id INT NOT NULL,
        factory CHAR(42) NOT NULL,
        creator CHAR(42) NOT NULL,
        name VARCHAR(64) NOT NULL,
        symbol VARCHAR(16) NOT NULL,
        description VARCHAR(600) NULL,
        terms_hash CHAR(66) NOT NULL,
        terms_recorded TINYINT NOT NULL DEFAULT 0,
        tx_hash CHAR(66) NOT NULL,
        block_number BIGINT NOT NULL,
        launched_at DATETIME NOT NULL,
        doge_reserve VARCHAR(80) NOT NULL,
        token_reserve VARCHAR(80) NOT NULL,
        last_block BIGINT NULL,
        last_log_index INT NULL,
        trade_count INT NOT NULL DEFAULT 0,
        last_trade_at DATETIME NULL,
        seal CHAR(64) NULL,
        seal_payload TEXT NULL,
        sealed_at DATETIME NULL,
        hidden_at DATETIME NULL,
        hidden_reason VARCHAR(120) NULL,
        created_at DATETIME NOT NULL,
        INDEX idx_memeclaw_coins_creator (creator),
        INDEX idx_memeclaw_coins_sealed (sealed_at),
        INDEX idx_memeclaw_coins_seal (seal),
        INDEX idx_memeclaw_coins_block (block_number)
      )
    `);
    await pool.query(`
      CREATE TABLE IF NOT EXISTS memeclaw_trades (
        tx_hash CHAR(66) NOT NULL,
        log_index INT NOT NULL,
        token CHAR(42) NOT NULL,
        trader CHAR(42) NOT NULL,
        is_buy TINYINT NOT NULL,
        doge_amount VARCHAR(80) NOT NULL,
        token_amount VARCHAR(80) NOT NULL,
        doge_reserve VARCHAR(80) NOT NULL,
        token_reserve VARCHAR(80) NOT NULL,
        block_number BIGINT NOT NULL,
        block_time DATETIME NULL,
        PRIMARY KEY (tx_hash, log_index),
        INDEX idx_memeclaw_trades_token (token, block_number),
        INDEX idx_memeclaw_trades_trader (token, trader)
      )
    `);
    // Memeclaw's practice mode (lib/memeclaw_paper.js): practice DOGE and
    // practice coins, no wallet and no chain. A player is the SHA-256 of a
    // random key its browser keeps; no user id. Amounts are base units, as
    // DECIMAL so a value fits whole (1e27 is the supply).
    await pool.query(`
      CREATE TABLE IF NOT EXISTS memeclaw_paper_players (
        id CHAR(16) NOT NULL PRIMARY KEY,
        key_hash CHAR(64) NOT NULL,
        doge DECIMAL(65,0) NOT NULL,
        launches_today INT NOT NULL DEFAULT 0,
        launches_day CHAR(10) NULL,
        refilled_at DATETIME NULL,
        created_at DATETIME NOT NULL,
        UNIQUE KEY uq_memeclaw_paper_key (key_hash)
      )
    `);
    await pool.query(`
      CREATE TABLE IF NOT EXISTS memeclaw_paper_coins (
        id CHAR(17) NOT NULL PRIMARY KEY,
        name VARCHAR(64) NOT NULL,
        symbol VARCHAR(16) NOT NULL,
        description VARCHAR(600) NOT NULL,
        creator CHAR(16) NOT NULL,
        doge_reserve DECIMAL(65,0) NOT NULL,
        token_reserve DECIMAL(65,0) NOT NULL,
        trade_count INT NOT NULL DEFAULT 0,
        created_at DATETIME NOT NULL,
        last_trade_at DATETIME NULL,
        hidden_at DATETIME NULL,
        hidden_reason VARCHAR(120) NULL,
        INDEX idx_memeclaw_paper_coins_created (created_at)
      )
    `);
    await pool.query(`
      CREATE TABLE IF NOT EXISTS memeclaw_paper_holdings (
        player CHAR(16) NOT NULL,
        coin CHAR(17) NOT NULL,
        amount DECIMAL(65,0) NOT NULL,
        PRIMARY KEY (player, coin)
      )
    `);
    await pool.query(`
      CREATE TABLE IF NOT EXISTS memeclaw_paper_trades (
        id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        coin CHAR(17) NOT NULL,
        player CHAR(16) NOT NULL,
        is_buy TINYINT NOT NULL,
        doge_amount DECIMAL(65,0) NOT NULL,
        token_amount DECIMAL(65,0) NOT NULL,
        doge_reserve DECIMAL(65,0) NOT NULL,
        token_reserve DECIMAL(65,0) NOT NULL,
        created_at DATETIME NOT NULL,
        INDEX idx_memeclaw_paper_trades_coin (coin, id)
      )
    `);
    return 'ddl';
  }
  // In-memory DB needs no migration
  return 'memory';
}

/**
 * Which store is actually serving: 'mysql' or 'memory'.
 *
 * Until now the only trace of this was one `console.log` at boot, so "am I on
 * the real database?" was a question you answered by finding a startup line in
 * a log — or by noticing your data was missing. A surface that wants to refuse
 * to report a record, or a readiness probe that wants to say so, had nothing
 * to ask.
 *
 * Deliberately a function rather than a captured boolean: exported constants
 * snapshot at require time, which is the same import-time-capture that made
 * `DASHBOARD_KEY` untestable in H7.
 */
function backend() {
  return USE_MYSQL ? 'mysql' : 'memory';
}

/**
 * Run `fn(conn)` inside a database transaction, or throw.
 *
 * WHAT THIS EXISTS FOR. `POST /api/bot/sync` ran
 * `DELETE FROM trades WHERE user_id = ?` under autocommit and then replaced
 * the rows with a loop of individual INSERTs. Any throw in that loop — a
 * malformed row from the bot, a dropped connection, a deadlock — left the
 * DELETE committed and the account's entire trade history gone, permanently,
 * behind a response that said only "Sync failed". On a Restart=always bot
 * syncing on a schedule, one persistently bad row would destroy the history
 * on every attempt and never restore it.
 *
 * `beginTransaction` appeared NOWHERE in app/ before this: not one route was
 * atomic. That made it a systemic absence rather than one handler's oversight.
 *
 * It THROWS on a backend that cannot do transactions rather than quietly
 * running `fn` without one. A silent fallback would mean the caller believes
 * its writes are atomic when they are not, which is the failure this helper
 * exists to remove, reintroduced one level up. Both supported backends
 * implement `getConnection`, so the throw is a guard against a future third,
 * not a live path.
 */
async function withTransaction(fn) {
  if (!pool || typeof pool.getConnection !== 'function') {
    throw new Error('withTransaction: this database backend has no '
      + 'getConnection — refusing to run a non-atomic write as if it were atomic');
  }
  const conn = await pool.getConnection();
  try {
    await conn.beginTransaction();
    const out = await fn(conn);
    await conn.commit();
    return out;
  } catch (err) {
    // A rollback that itself fails must not mask the original error: that is
    // the one the caller needs, and the rollback failure is the lesser fact.
    try { await conn.rollback(); } catch (rbErr) {
      console.error('Rollback failed after:', err && err.message, '->', rbErr && rbErr.message);
    }
    throw err;
  } finally {
    try { conn.release(); } catch (_) { /* pool already gone */ }
  }
}

module.exports = {
  pool, migrate, lastStatement, describeSql, backend, withTransaction,
  EXPECTED_TABLES, REQUIRED_SIGNAL_COLUMNS, REQUIRED_USER_COLUMNS,
  REQUIRED_DUEL_ROUND_COLUMNS, REQUIRED_DUEL_PICK_COLUMNS, REQUIRED_TRADE_COLUMNS, DUEL_PICK_WIDTH,
  ANCHOR_TX_WIDTH, ANCHOR_FROM_WIDTH,
  schemaIsCurrent, schemaPath,
  ensureSignalColumns, ensureUserColumns, _resetSchemaPath, UNREADABLE_CHECKS_BEFORE_DDL, ensureVenueStatusTable,
  // Exported for tests. The URL it normalises is the one thing in this process
  // that cannot be exercised end-to-end without a live database, so the string
  // handling is tested directly instead of being trusted.
  poolConfigFrom,
};

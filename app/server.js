const crypto = require('crypto');
const path = require('path');

// Read the repo-root .env BEFORE anything reads a config value. Node does not
// do this on its own and the Python half calls load_dotenv() at import, so for
// the life of this file the two halves of one deployment disagreed about
// whether .env is configuration. On 2026-09-22 that took the website down for
// hours: .env said PORT=3000, nothing read it, PORT fell back to the 8080
// default below — the BOT's gateway port on the same box — and the listen died
// on EADDRINUSE before binding anything.
//
// A live environment value always wins; this only fills gaps. Together with
// the vault restore below that makes the precedence
//     real environment  >  .env  >  the encrypted vault
// since each step fills only what the one before it left missing.
try {
  const { loadEnvFile } = require('./lib/env_file');
  const filled = loadEnvFile();
  if (filled.length) {
    console.log(`.env supplied ${filled.length} setting(s) absent from the `
      + `environment: ${filled.join(', ')}`);
  }
} catch (err) {
  console.warn('.env read skipped:', err && err.message);
}

// Self-heal a wiped .env BEFORE any secret is read. The Python bot mirrors the
// web-pairing secrets (BOT_SYNC_SECRET / WEB_GATEWAY_SECRET / WEB_CREDS_KEY)
// into an encrypted vault under data/ that persists across redeploys. This
// separate process reads the SAME vault so the website comes back on its own
// after an env wipe instead of FATAL-exiting below. Fail-open: restores nothing
// (and never throws) if the vault or master key is absent. Only fills in
// secrets missing from the environment — a live value always wins.
try {
  const { restoreFromVault } = require('./lib/secrets_vault');
  const healed = restoreFromVault();
  if (healed.length) {
    console.warn(`SECRETS VAULT restored ${healed.length} web secret(s) missing from the `
      + `environment: ${healed.join(', ')} — running on vault-backed secrets. `
      + 'Restore your .env and ensure data/ persists across redeploys.');
  }
} catch (err) {
  console.warn('secrets vault restore skipped:', err && err.message);
}

// JWT_SECRET resolution, most-stable-first:
//   1. Explicit JWT_SECRET env (recommended; required for multi-replica).
//   2. Derived deterministically from BOT_SYNC_SECRET (already a required
//      >=32-char env). Same env -> same secret on EVERY restart/redeploy, even
//      on hosts with ephemeral disks. This fixes the "site keeps logging me
//      out" failure mode: the previous file-persisted secret (data/.jwt_secret)
//      was wiped on every restart of an ephemeral host, minting a new secret
//      and invalidating every session.
//   3. Ephemeral random (dev only, when BOT_SYNC_SECRET is also missing —
//      the fatal check below exits shortly after anyway).
//
// A JWT_SECRET that is SET BUT TOO SHORT takes the same path as an absent
// one. It used to skip this block entirely (the test was merely "is it
// set?") and then hit auth.js's >=32 check, which exits at module scope —
// so a 29-character value crash-looped the container on every deploy while
// a perfectly good derivation source sat unused in BOT_SYNC_SECRET. The
// override is announced, never silent: the operator set something and is
// told plainly that it could not be used and what replaced it. Its LENGTH
// is reported and its value never is.
const SECRET_MIN_LEN = 32;
const _jwtProvided = process.env.JWT_SECRET || '';
if (_jwtProvided.length < SECRET_MIN_LEN) {
  if (_jwtProvided) {
    console.warn(`WARNING: JWT_SECRET is set but only ${_jwtProvided.length} characters `
      + `(minimum ${SECRET_MIN_LEN}) — too short to sign sessions with, so it is being `
      + 'IGNORED. Either unset it (a strong one is derived from BOT_SYNC_SECRET) or '
      + 'replace it with a longer value.');
  }
  if (process.env.BOT_SYNC_SECRET && process.env.BOT_SYNC_SECRET.length >= SECRET_MIN_LEN) {
    process.env.JWT_SECRET = crypto
      .createHmac('sha256', process.env.BOT_SYNC_SECRET)
      .update('runeclaw-jwt-signing-v1')
      .digest('hex');
    console.log('JWT_SECRET derived from BOT_SYNC_SECRET — sessions survive restarts. '
      + 'Set an explicit JWT_SECRET for multi-replica deployments.');
  } else if (process.env.EPHEMERAL === 'true' || process.env.NODE_ENV !== 'production') {
    process.env.JWT_SECRET = crypto.randomBytes(48).toString('hex');
    console.log('WARNING: JWT_SECRET auto-generated (ephemeral) — sessions reset on restart.');
  }
  // If production without a derivable secret, auth.js enforces the fatal exit.
}
// RC-AUD-015: never ship a hardcoded sync secret — it grants write access to the
// /api/bot/sync endpoints (which overwrite trade/equity data). Require it to be
// provided via env in all modes; the bot and web app must share the same value.
// The previously committed default must be rotated — it is exposed in git history.
if (!process.env.BOT_SYNC_SECRET || process.env.BOT_SYNC_SECRET.length < SECRET_MIN_LEN) {
  // fs.writeSync, not console.error: this exits on the very next line, and a
  // console write to a PIPE (which is what a container's stdout is) can be
  // queued and lost when the process leaves immediately. A boot fatal whose
  // reason never reaches the log is indistinguishable from a hang — that is
  // precisely how a too-short secret read as "the app never finishes loading"
  // for hours. Says whether it was missing or short, and how short; never the
  // value itself.
  const _n = (process.env.BOT_SYNC_SECRET || '').length;
  require('fs').writeSync(2,
    `FATAL: BOT_SYNC_SECRET ${_n ? `is only ${_n} characters` : 'is not set'} — `
    + `it must be a shared secret of at least ${SECRET_MIN_LEN} chars (see .env.example). `
    + 'Refusing to start.\n');
  process.exit(1);
}

const { auditConfig } = require('./lib/config_audit');
// Surface every silently-degrading config (SMTP, gateway/creds secrets,
// APP_BASE_URL, OAuth) once at boot — and, in production, refuse to start on a
// fatal (e.g. a set-but-malformed WEB_CREDS_KEY that would fail every exchange-
// key submission). Runs after the JWT/BOT_SYNC hard checks above.
auditConfig();

const express = require('express');
const { migrate, lastStatement, backend } = require('./db');
const readiness = require('./lib/readiness');
const { notReadyGate, holdMsFrom } = require('./lib/not_ready_gate');
const { navigate } = require('./lib/navigate');
const bootLog = require('./lib/boot_log');
const { router: authRouter } = require('./auth');
const tradesRouter = require('./routes/trades');
const syncRouter = require('./routes/sync');
const marketRouter = require('./routes/market');
const insightRouter = require('./routes/insight');
const signalsRouter = require('./routes/signals');
const credentialsRouter = require('./routes/credentials');
const controlsRouter = require('./routes/controls');
const chatRouter = require('./routes/chat');
const publicChatRouter = require('./routes/public_chat');
const webtradeRouter = require('./routes/webtrade');
const memeRouter = require('./routes/meme');
const portfolioRouter = require('./routes/portfolio');
const leaderboardRouter = require('./routes/leaderboard');
const trackRouter = require('./routes/track');
const labRouter = require('./routes/lab');
const feedRouter = require('./routes/feed');
const reportsRouter = require('./routes/reports');
const profileRouter = require('./routes/profile');
const { router: streamRouter } = require('./routes/stream');

// ── Process-level safety nets ──────────────────────────────────────────────
// Node 22 KILLS THE PROCESS on an unhandled promise rejection. This app has 13
// background timers (scan loops, ticker refresh, sync); each one is an async
// boundary where a rejected promise is never awaited by a request handler. One
// stray rejection in any of them would take the whole server down — dropping
// every in-flight request and every open mind-stream — and Docker would restart
// it with no record of why.
//
// A rejected background promise must not be fatal to a trading server, so it is
// logged with its stack and swallowed. An uncaughtException is different: after
// one, process state may genuinely be inconsistent, so we log and let the
// supervisor (`restart: unless-stopped`) bring up a clean process — but it now
// exits SAYING SOMETHING, which is the part that was missing.
process.on('unhandledRejection', (reason) => {
  const e = reason instanceof Error ? (reason.stack || reason.message) : reason;
  console.error('UNHANDLED REJECTION (kept running):', e);
});
process.on('uncaughtException', (err) => {
  console.error('UNCAUGHT EXCEPTION (exiting for a clean restart):', err.stack || err.message);
  process.exit(1);
});

const app = express();

// Behind the deployment's reverse proxy, req.ip is the proxy's address unless
// Express is told to trust the X-Forwarded-For hop. Without that, every per-IP
// rate limiter (public market data, /mcp, login attempts) collapses into ONE
// shared bucket for all visitors — a single client can exhaust the global
// budget, and abuse can't be attributed to a source address.
//
// This was `app.set('trust proxy', 1)`, and the 1 is the problem: it is a hop
// COUNT, so express takes the entry one place from the right of
// X-Forwarded-For no matter WHO connected. Reach this server off-proxy and
// req.ip is whatever the caller typed — including on the failed-login limiter
// at auth.js:589, where rotating one header per request buys a fresh bucket
// every time. bot/utils/client_ip.py already restored the missing premise on
// the Python side and states the rule: headers describing the caller are
// evidence only when the connection arrived from a hop we trust to have
// written them.
//
// Same TRUSTED_PROXY variable, so one setting configures both halves.
// docker-compose.yml pins the bridge subnet for exactly this
// (TRUSTED_PROXY=172.28.0.0/16). Unset means trust nothing: coarse limiting,
// never forgeable limiting.
const { trustProxyFrom } = require('./lib/trusted_proxy');
const _trustProxy = trustProxyFrom(process.env.TRUSTED_PROXY);
app.set('trust proxy', _trustProxy);
if (_trustProxy === false) {
  console.log(
    'TRUSTED_PROXY not set — X-Forwarded-For is ignored and req.ip is the '
    + 'peer address. Behind a proxy, set it (e.g. TRUSTED_PROXY=172.28.0.0/16) '
    + 'or every visitor shares one rate-limit bucket.');
}

// Security headers — BEFORE the static handler so every response (including
// static-served HTML) carries them.
//
// M14: script-src used to be `'self' 'unsafe-inline' https://telegram.org`,
// which meant CSP was no backstop at all. The session bearer is the HttpOnly
// `rc_jwt` cookie (lib/session_cookie.js), not a localStorage value. It is
// now the SHA-256 of each inline block the site actually ships (lib/csp.js),
// computed from the same bytes express.static serves, so an edited page
// cannot silently stop executing. Inline on* handlers cannot be hashed at
// all and were converted to delegated listeners.
//
// style-src keeps 'unsafe-inline': the pages carry inline style attributes,
// which have no hash form either, and an injected style is not the finding.
const CSP = [
  "default-src 'self'",
  `script-src ${require('./lib/csp').scriptSrc()}`,
  "style-src 'self' 'unsafe-inline'",
  // blob: is needed for the WebGL agent viewer (GLTF decodes embedded textures
  // to same-origin blob: URLs); it's ephemeral and same-origin, not a network
  // egress. worker-src blob: covers optional GLTF Draco/KTX2 decoders.
  "img-src 'self' data: blob:",
  "font-src 'self'",
  `connect-src ${require('./lib/csp').connectSrc()}`,
  "worker-src 'self' blob:",
  "frame-src https://oauth.telegram.org",
  "object-src 'none'",
  "base-uri 'self'",
  "form-action 'self'",
  "frame-ancestors 'none'",
].join('; ');
app.use((req, res, next) => {
  res.setHeader('X-Content-Type-Options', 'nosniff');
  res.setHeader('X-Frame-Options', 'DENY');
  res.setHeader('Referrer-Policy', 'strict-origin-when-cross-origin');
  res.setHeader('Content-Security-Policy', CSP);
  // Meaningful only over HTTPS; browsers ignore it on plain HTTP (local dev).
  res.setHeader('Strict-Transport-Security', 'max-age=15552000');
  next();
});

// ── Probes ────────────────────────────────────────────────────────────────
// Mounted HERE, ahead of the body parsers, the static handler and every
// router, so that whatever is wrong further down the stack these two still
// answer. A probe that can be blocked by the thing it is meant to observe
// reports health it cannot actually see.

// Liveness: this process is up and its event loop is turning. Deliberately
// touches NOTHING — no database, no disk, no upstream — because a liveness
// probe that can hang is worse than no probe at all: it converts "the app is
// sick" into "the app is silent".
app.get('/healthz', (req, res) => {
  res.type('text/plain').send('ok');
});

// Readiness: can this process serve DATABASE-BACKED traffic yet? Distinct
// from liveness on purpose — during a database outage the answer is "alive,
// not ready", and the static site keeps serving while /api/* refuses. Body is
// coarse by construction (see lib/readiness.js): a reason CODE, never a
// driver message, hostname or credential.
app.get('/readyz', (req, res) => {
  const snap = readiness.snapshot();
  // Plus WHICH store is behind "ready": the deliberate no-DATABASE_URL mode
  // answers 200 with nothing persisted, and `ready: true` alone could not
  // tell an operator that (lib/readiness.js, readyzBody).
  res.status(snap.ready ? 200 : 503).json(readiness.readyzBody(snap, backend()));
});

// Diagnosis, reachable over HTTP because on this host nothing else is.
//
// The web app runs in a managed page container: no shell, no reachable disk.
// logs/web.log therefore lands somewhere nobody can grep, and the operator
// could see /readyz say "db_error" without ever reaching the driver code
// behind it. Diagnostics that cannot be reached are not diagnostics, and a
// file alone repeats that mistake one layer down.
//
// Guarded by a SHARED SECRET FROM THE ENVIRONMENT, deliberately not by the
// normal auth stack: the login path needs the database, and the database
// being unreachable is the exact circumstance this endpoint exists for. An
// authenticated diagnostic that cannot authenticate during an outage is
// furniture.
//
// Fail-CLOSED: with DIAG_TOKEN unset the route 404s as though it were not
// mounted, so an unconfigured deployment exposes nothing at all.
app.get('/diagz', async (req, res, next) => {
  // Async for the anchor snapshot's shared-state read; Express 4 does not
  // catch an async throw, so one is handed on rather than left hanging.
  try {
    const expected = process.env.DIAG_TOKEN || '';
    if (!expected) return res.status(404).json({ error: 'Not found' });

    const given = String(req.get('X-Diag-Token') || '');
    // Length-independent compare, and never confirm a partial match.
    const ok = given.length === expected.length
      && crypto.timingSafeEqual(Buffer.from(given), Buffer.from(expected));
    if (!ok) return res.status(404).json({ error: 'Not found' });

    res.setHeader('Cache-Control', 'no-store');
    res.json({
      ...readiness.snapshot(),
      version: require('./lib/version').buildInfo(),
      // Categories, codes and counts — the same discipline as every other
      // surface here. No error message is ever recorded, so none can be served.
      events: bootLog.recent(),
      // Which background sweeps are alive. Each records its own passes
      // (lib/watch_health.js); the tripwire engine keeps the same accounting
      // in lib/alerts.js. A sweep that has never completed says `never`, one
      // disabled by configuration says `skipped` -- neither is silence.
      watchers: require('./lib/watch_health').snapshot(),
      alert_engine: require('./lib/alerts').engineStatus(),
      // The daily proof's anchors, as the last watch pass found them, read
      // from the shared job state with a time limit so this still answers
      // while the database does not (lib/anchor_watch.js); `findings: null`
      // when it could not read. Its Discord alerts' state, never the hook URL.
      anchors: await require('./lib/anchor_watch').snapshot().catch(() => null),
    });
  } catch (err) { next(err); }
});

// Memeclaw's own domain (lib/memeclaw_host.js): on a host named in
// MEMECLAW_HOSTS, the launchpad is the home page and nothing else of this
// website is answered. After the probes, which answer on every host.
app.use(require('./lib/memeclaw_host').gate());

// The Daily Duel's API for a front end hosted elsewhere (the DogeOS hackathon
// entry on Noah AI): only the origins in API_CORS_ORIGINS, only the duel's
// routes, never cookies (lib/api_cors.js). Before the body parsers, so a
// preflight is answered without reading a body.
app.use(require('./lib/api_cors').cors());

// WEB-VISION: the chat route accepts optional image attachments (chart /
// position screenshots, base64), which exceed the 1mb default. Give ONLY
// /api/chat a larger parser — it runs first for that path, so the global 1mb
// parser below skips the already-parsed body; every other route stays at 1mb.
app.use('/api/chat', express.json({ limit: '7mb' }));
// ChartReader beta uploads one picture of at most 5 MB as base64. The same
// larger parser, for that route only; the route refuses anything longer.
app.use('/api/chartreader', express.json({ limit: '7mb' }));
// Panic Button posts one address or a short list of hashes. Its cap has to
// run before the 1mb parser, or that parser accepts the body and the cap
// never sees it.
const panicApi = require('./routes/panic');
const panicReceipt = require('./routes/panic_receipt');
app.use('/api/panic', panicApi.capBody);
// Silent Fee Check posts one address. Mounted here, before the 1mb parser,
// so the router's own cap is the parser that reads the body.
app.use('/api/fees', require('./routes/silent_fee'));
// Incident pack posts one address and a window. Mounted here, before the
// 1mb parser, so the router's own cap is the parser that reads the body.
// Off unless INCIDENT_PACK_ENABLED is 1 or true; an operator can preview.
app.use('/api/incident-pack', require('./routes/incident_pack'));
// The review-queue write is a name and a short note. This parser runs first
// for /api/botcheck/submit, so the global parser below skips a body it
// already parsed, and a payload over 1kb never reaches the handler.
// Pro by the month, by card (routes/billing.js), off unless
// STRIPE_BILLING_ENABLED. Before the 1mb parser: the webhook checks Stripe's
// signature over the raw body, so that parser must never read it first. The
// router has its own parsers (raw for the webhook, 1kb JSON for checkout).
app.use('/api/billing', require('./routes/billing'));
app.use('/api/botcheck/submit', express.json({ limit: '1kb' }));
app.use('/api/botcheck/submit', require('./routes/botcheck_submit').rejectOversized);
app.use(express.json({ limit: '1mb' })); // Cap payload size
// Panic Button is off unless PANIC_BUTTON is 1 or true. The static file
// would otherwise answer /panic.html with the full page while the flag is off.
app.use((req, res, next) => {
  if (req.path !== '/panic' && req.path !== '/panic.html') return next();
  const panic = require('./lib/panic_flag');
  if (panic.enabled()) return next();
  res.setHeader('Cache-Control', 'no-store');
  res.type('html').send(panic.unavailableHtml());
});
// Embeddable surfaces — mounted AHEAD of express.static because they serve
// their own HTML and, uniquely in this app, their own frame policy. The global
// middleware above has already set `X-Frame-Options: DENY` and
// `frame-ancestors 'none'`; the router replaces both, per response, for its
// own paths only. Nothing under /embed reads a cookie or performs an action —
// that is what makes framing it safe, and routes/embed.js says so at length.
app.use('/embed', require('./routes/embed'));
// Cache policy: HTML must never be cached (deploys ship new markup that
// references version-tagged assets, e.g. /styles.css?v=2) — a cached HTML +
// stale-CSS mix renders the dashboard completely unstyled. Assets get a
// moderate cache; the ?v= query busts them on every deploy that changes them.
// RWA pre-check stays 404 until RWA_PRECHECK_ENABLED is set. This is ahead
// of express.static so public/rwa.html is not served while the API is off.
app.use(require('./lib/rwa_flag').pageGate);
// /t2c.html would skip the operator check.
app.use(require('./lib/t2c_flag').pageGate);
// Fair-value bridge stays 404 for the public until FVB_ENABLED is set.
// An operator still receives the page. Ahead of express.static so
// public/fvb.html is not a file a crawler can open while the flag is off.
app.use(require('./lib/fvb_flag').pageGate);
// /pricing stays 404 for the public until the website's own
// STARS_PAYMENTS_ENABLED is set; an operator gets the page with the preview
// banner. Ahead of express.static so public/pricing.html and its scripts are
// not files a crawler can open while the flag is off.
app.use(require('./lib/pricing_flag').pageGate);
// /v21-receipts stays 404 for the public until the website's own
// V21_RECEIPTS_ENABLED is set; an operator gets the page with the preview
// banner. Ahead of express.static so public/v21-receipts.html and its page
// script are not files a crawler can open while the flag is off.
app.use(require('./lib/v21_receipts_flag').pageGate);
// Kink Cap stays 404 for anyone who is not the operator, flag on or off.
// Ahead of express.static so public/hrc.html is not a public file.
app.use(require('./lib/hrc_flag').pageGate);
// Conservation-brake status stays 404 for a non-admin, flag on or off.
// Ahead of express.static so public/cgc.html is not a file anyone can open.
app.use(require('./lib/cgc_flag').pageGate);
// Sandwich restitution stays 404 for the public while SRB_ENABLED is off.
// Ahead of express.static so public/srb.html is not a file a crawler can open.
app.use(require('./lib/srb_flag').pageGate);
// Cover drafts stay 404 for the public until COVER_ADL_ENABLED or
// COVER_STOPGAP_ENABLED is set. Ahead of express.static so
// public/cover-adl.html, cover-stopgap.html and js/cover.js are not served
// while the flags are off. An admin can preview. Not offered to customers.
// Licence review pending. Do not enable in production.
app.use(require('./lib/cover_page').pageGate);
// SaR Oracle and /tools stay 404 until SAR_ORACLE_ENABLED is set, except
// an admin preview. Ahead of express.static so public/tools.html is not
// served while the flag is off for this caller.
app.use(require('./lib/sar_oracle_flag').pageGate);
// QCH — quantum custody haircut. Admin-only, flag off by default.
// Ahead of express.static so public/qch.html and js/qch.js are not files
// a non-admin can open. A non-admin is 404 with the flag off or on.
app.use(require('./lib/qch_flag').pageGate);
// Admin v2.1 trading. Off by default, and off is 404 for everyone, the
// operator included. Ahead of express.static so public/v21trade.html and
// js/v21trade.js are not files anyone else can open.
app.use(require('./lib/v21_trade_flag').pageGate);
// ChartReader beta stays 404 for everyone while the website's own
// CHARTREADER_BETA is off. Ahead of express.static so
// public/chartreader.html and js/chartreader-page.js are not files anyone
// can open while it is off.
app.use(require('./lib/chartreader_flag').pageGate);
// --- XNAV begin ---
// Exit-adjusted NAV stays 404 for anyone who is not the operator, flag on
// or off. Ahead of express.static so public/xnav.html is not a public file.
app.use(require('./lib/xnav_flag').pageGate);
// --- XNAV end ---
// Claw Firewall. Ahead of express.static so public/claw-firewall.html is not
// a file a non-operator can open while DRAIN_FIREWALL_ENABLED is off.
app.use(require('./lib/claw_firewall_flag').pageGate);
// Claw Watch stays 404 until DRAIN_WATCH_ENABLED is on, except an operator
// preview. Ahead of express.static so public/claw-watch.html and
// js/claw-watch.js are not files a stranger can open while the flag is off.
app.use(require('./lib/drain_watch_flag').pageGate);
app.use(express.static(path.join(__dirname, 'public'), {
  maxAge: '1h',
  setHeaders: (res, filePath) => {
    if (filePath.endsWith('.html')) res.setHeader('Cache-Control', 'no-cache');
    else if (/\.(css|js|woff2)$/.test(filePath)) res.setHeader('Cache-Control', 'public, max-age=86400');
  },
}));

// ── Not-ready gate ────────────────────────────────────────────────────────
// Until the schema is migrated, /api/ calls that need the database are held
// for a new instance's first check and then refused with an explicit 503, so
// "we cannot answer" never renders as "the answer is zero". Static assets are
// not gated. lib/not_ready_gate.js holds the whole rule.
app.use(notReadyGate({ readiness, holdMs: holdMsFrom(process.env) }));

// API routes
app.use('/api/auth', authRouter);
app.use('/api/email-preferences', require('./routes/email_preferences'));
// A member's own per-source signal switches and the signal-email opt-in
// (routes/signal_prefs.js; a session on every route).
app.use('/api/signal-prefs', require('./routes/signal_prefs'));
app.use('/api/trades', tradesRouter);
app.use('/api/bot/sync', syncRouter);
app.use('/api/market', marketRouter);
app.use('/api/insight', insightRouter);
app.use('/api/patterns', require('./routes/patterns'));
// --- Pattern signals begin ---
// The strategy lab's chart-pattern feed, PAPER ONLY: two GETs, no POST, no
// order door. While PATTERN_SIGNALS_ENABLED is off everyone is told it is not
// on yet and an admin sees a preview (routes/chart_patterns.js). Not
// /api/patterns, which is Deep Scan's live read for one symbol (above).
app.use('/api/chartpatterns', require('./routes/chart_patterns'));
// --- Pattern signals end ---
app.use('/api/macro', require('./routes/macro'));
// Readiness composes several read-only signals; mount the specific path BEFORE
// the /api/guardian prefix so it wins the match.
app.use('/api/guardian/readiness', require('./routes/guardian_readiness'));
app.use('/api/guardian/review', require('./routes/guardian_review'));
app.use('/api/guardian', require('./routes/guardian'));
app.use('/api/signals', signalsRouter);
// The v2.1 90m view: read-only, behind V21_90M_VIEW_ENABLED (routes/v21_90m.js).
app.use('/api/v21-90m', require('./routes/v21_90m'));
// One signal's thesis. Query key, not a path segment: a symbol slash does
// not survive a hop, and a signal id is allowed to carry one.
app.use('/api/signal', require('./routes/signal_page'));
// The $RCLAW record: one file in the repo, read by this route and by the bot.
app.use('/api/token', require('./routes/token'));
// The documentation: docs/gitbook/, the folder the README links, rendered for /docs.
app.use('/api/docs', require('./routes/docs'));
app.use('/api/credentials', credentialsRouter);
app.use('/api/controls', controlsRouter);
// The operator's Admin page: the bot's runtime settings (operator + 2FA).
app.use('/api/admin', require('./routes/admin'));
app.use('/api/chat', chatRouter);
app.use('/api/llm', require('./routes/llm'));
// The member's tier, read from the bot (the one tier authority).
app.use('/api/tier', require('./routes/tier'));
app.use('/api/staking', require('./routes/staking'));
app.use('/api/public/chat', publicChatRouter);
app.use('/api/contract', require('./routes/contract'));
app.use('/api/trade', webtradeRouter);
app.use('/api/meme', memeRouter);
app.use('/api/portfolio', portfolioRouter);
app.use('/api/leaderboard', leaderboardRouter);
app.use('/api/public/proofofpnl', require('./routes/public_proofofpnl'));
app.use('/api/public/flight', require('./routes/public_flight'));
app.use('/api/public/user-strategies', require('./routes/public_user_strategies'));
app.use('/api/public/strategy-templates', require('./routes/strategy_templates'));
app.use('/api/public/agent-record', require('./routes/agent_record'));
// The Claw Record: the agent's own calls, counted only where sealed before
// their outcome, with a sample floor before any verdict (lib/claw_record.js).
app.use('/api/public/claw-record', require('./routes/claw_record'));
// '/api/public/agent' below is a string prefix of this path, which looks like a
// shadowing hazard and is not one: Express matches a mount at SEGMENT
// boundaries, so '/api/public/agent' only claims '/api/public/agent' and
// '/api/public/agent/...'. Checked on express 4.22 by mounting them in the
// dangerous order and confirming this route still answers — recorded here
// because the next person will wonder too, and the intuition is wrong.
app.use('/api/public/agent-identity', require('./routes/public_agent_identity'));
app.use('/api/agents', require('./routes/agents'));
app.use('/api/bot-strategy', require('./routes/botstrategy'));
app.use('/api/public/leaderboard', require('./routes/public_leaderboard'));
app.use('/api/public/strategies', require('./routes/public_strategies'));
// The pre-registered studies (benchmark/studies.json, served from app/content).
app.use('/api/public/studies', require('./routes/public_studies'));
// The weekly public record (benchmark/record/, served from app/content).
app.use('/api/public/record', require('./routes/public_record'));
// The Sealed Gate Passport: an agent's sealed calls with their day roots, and
// its gate sheet (benchmark/gate-sheets/, served from app/content).
app.use('/api/public/gate-passport', require('./routes/gate_passport'));
app.use('/api/public/letter', require('./routes/public_letter'));
app.use('/api/public/agent', require('./routes/public_agent'));
app.use('/api/public/invite', require('./routes/public_invite'));
app.use('/api/public/duel', require('./routes/public_duel'));
app.use('/api/public', trackRouter);
app.use('/api/lab', labRouter);
app.use('/api/feed', feedRouter);
app.use('/api/reports', reportsRouter);
app.use('/api/profile', profileRouter);
app.use('/api/push', require('./routes/push'));
app.use('/api/copy', require('./routes/copy'));
app.use('/api/alerts', require('./routes/alerts'));
app.use('/api/strategies', require('./routes/user_strategies'));
app.use('/api/replay', require('./routes/replay'));
app.use('/api/letter', require('./routes/letter'));
app.use('/api/wallet', require('./routes/wallet'));
app.use('/api/gas', require('./routes/gas'));
app.use('/api/hrc', require('./routes/hrc'));
app.use('/api/defi', require('./routes/defi'));
app.use('/api/networth', require('./routes/networth'));
app.use('/api/holdings', require('./routes/holdings'));
app.use('/api/idleyield', require('./routes/idleyield'));
app.use('/api/crossyield', require('./routes/cross_yield'));
app.use('/api/authority', require('./routes/authority'));
app.use('/api/sentry', require('./routes/sentry'));
app.use('/api/positions', require('./routes/positions'));
app.use('/api/arena', require('./routes/arena'));
// Sign In With Farcaster. Unauthenticated by definition — it is how a Mini App
// GETS a session — and rate-limited inside the router. Mounted beside /api/arena
// because the session it mints is for the arena's authenticated routes.
app.use('/api/farcaster', require('./routes/farcaster_auth'));
// The AUTHENTICATED Mini App surface. Framable like /embed, but it holds a
// session and can act — so it is its own router with the trade-off argued in
// one place rather than smuggled into the actionless one.
app.use('/miniapp', require('./routes/miniapp'));
// Sign in with Pi, and the Pi Browser app it serves: the same arena session as
// the Mini App, signed in by a Pi access token our server checks with Pi
// (lib/pi_auth.js). The page carries no token or presale content.
// Pi tips mount first: pi_auth's router limits every request it sees by IP,
// and a tip's approve/complete retries are not sign-in attempts.
app.use('/api/pi/payments', require('./routes/pi_payments'));
// Ask the Claw, the Pi app's coach (a Pi account, a daily allowance, facts
// read here; the model turn is the bot's /chat/pi-coach).
app.use('/api/pi/coach', require('./routes/pi_coach'));
// Season prizes in Pi: the table and the operator's payout plan. Off unless set; pays nothing.
app.use('/api/pi/prizes', require('./routes/pi_prizes'));
// Temporary Testnet-only App-to-User payout. Off unless PI_TESTNET_A2U_ENABLED
// is exactly 1. Mounted before /api/pi so the sign-in router's IP limit does
// not count an operator payout as a sign-in.
app.use('/api/pi/testnet-a2u', require('./routes/pi_testnet_a2u'));
app.use('/api/pi', require('./routes/pi_auth'));
app.use('/pi', require('./routes/piapp'));
// The Daily Duel as a Telegram Mini App, opened from the Duel bot: signed in
// with Telegram's signed launch data, checked with Telegram's public key
// (lib/tg_webapp.js). The Duel and the daily proof only: no wallet, no chain.
app.use('/api/tgapp', require('./routes/tg_auth'));
app.use('/tg', require('./routes/tgapp'));
// The DogeOS app (the Vibe Code on DOGE entry): the duel and the arena, signed
// in with a DogeOS wallet, every day's root anchored on the DogeOS testnet.
app.use('/doge', require('./routes/dogeapp'));
// Memeclaw: a memecoin launchpad on the DogeOS TESTNET only, on its own page
// with its own scripts; nothing of it is loaded by /doge or /pi
// (docs/memeclaw/MEMECLAW_PLAN.md).
app.use('/memeclaw', require('./routes/memeclaw_page'));
app.use('/api/duel', require('./routes/duel'));
// Custodial-bot check. 404 unless BOTCHECK_ENABLED is 1, true, yes, or on.
// The review-queue write is its own router (per-IP limit, the 1kb parser
// above, numeric ids refused). The lookup router is the read.
app.use('/api/botcheck/submit', require('./routes/botcheck_submit'));
app.use('/api/botcheck', require('./routes/botcheck'));
// Scam or Safe? Daily. The page is a document; the call is the authed router.
// Both answer 404 unless SCAM_OR_SAFE_V0 is on.
app.use('/api/scam-or-safe', require('./routes/scam_or_safe'));
// Shadow restitution. Operator only. There is no public dashboard.
app.use('/api/srb', require('./routes/srb'));
app.use('/scam', require('./routes/scam_page'));
app.use('/api/since', require('./routes/since'));
app.use('/api/watchlist', require('./routes/watchlist'));
app.use('/api/today', require('./routes/today'));
app.use('/api/call', require('./routes/call'));
// This server's live reading of one receipt; the bundle beside it is the
// facts a third party checks without it (routes/verify.js).
app.use('/api/verify', require('./routes/verify'));
// The Risk Scanner's bridge check: how many verifiers a LayerZero app needs,
// read from the chain by two readers that must agree (lib/lz_verifiers.js).
app.use('/api/risk', require('./routes/risk'));
app.use('/api/roots', require('./routes/roots'));
app.use('/api/memeclaw', require('./routes/memeclaw'));
app.use('/api/allowances', require('./routes/allowances'));
// Panic Button: ranked approvals and unsigned revokes. Off unless PANIC_BUTTON
// is 1 or true (routes/panic.js). Does not sign or broadcast.
// The receipt is mounted first. It seals tx hashes and is not the lookup;
// its limits live in routes/panic_receipt.js.
app.use('/api/panic/receipt', panicReceipt);
app.use('/api/panic', panicApi);
// Claw Guard: a verdict on a transaction or a signature before signing it.
// Public; a signed-in caller's verdict is sealed (routes/guard.js).
// v0.1 (a lookalike warning, an audit-trail export) is a separate router
// and stays 404 until CLAW_GUARD_V01 is set. /check is the v0 router only.
app.use('/api/guard/poison', require('./routes/guard_v01'));
// --- Signature decoder begin ---
// Claw Guard signature signals. 404 for a non-operator while
// SIG_DECODER_ENABLED is off. An operator can preview. No network call.
app.use('/api/guard/sigdecode', require('./routes/sig_decoder'));
// --- Signature decoder end ---
app.use('/v1/receipts', require('./routes/receipts_v01'));
app.use('/api/guard', require('./routes/guard'));
// RWA pre-check: read-only flags on a tokenized-asset contract. 404 until
// RWA_PRECHECK_ENABLED is set (routes/rwa_precheck.js).
app.use('/v1/rwa', require('./routes/rwa_precheck'));
// Time-to-cash cap signal. 404 while T2C_ENABLED is off, except for the
// operator. The feed is percent and ratio only (routes/t2c.js).
app.use('/api/t2c', require('./routes/t2c'));
app.use('/api/tools', require('./routes/tools'));
// Whether THIS caller would be served /tools. The page gate stays on
// sendPage; the dashboard nav reads this boolean and does not decide
// access itself. optionalAuth identifies and never refuses.
app.use('/api/nav/tools', require('./routes/nav_tools'));
// Recursion Breaker. Public signals while RXB_ENABLED is on. While it is
// off, the public gets 404 and an operator can still read. routes/rxb.js.
app.use('/v1/node', require('./routes/rxb'));
app.use('/api/fvb', require('./routes/fvb'));
// The bot's price list for /pricing (bot/token/stars.py price_list). Same
// flag as the page; 503 when it cannot be read, never a default price.
app.use('/api/pricing', require('./routes/pricing'));
// The v2.1 receipts list for /v21-receipts (lib/v21_receipts.js). Same flag
// as the page; 503 when the store cannot be read, never an empty list.
app.use('/api/v21/receipts', require('./routes/v21_receipts'));
// Conservation brake: admin-only status. 404 for everyone else, flag on or off.
app.use('/api/cgc', require('./routes/cgc'));
// QCH — admin-only custody reading. 404 for everyone else, flag on or off.
app.use('/api/qch', require('./routes/qch'));
// Admin v2.1 trading: status, ask for a ticket, throw the kill switch.
// 404 for everyone while ADMIN_V21_TRADE_ENABLED is off. It has no confirm
// route: the OK is a tap in the admin's Telegram chat.
app.use('/api/v21trade', require('./routes/v21trade'));
// ChartReader beta: one picture relayed to the bot, text back. 404 while
// CHARTREADER_BETA is off; a signed-in member while it is on.
app.use('/api/chartreader', require('./routes/chartreader'));
// Cover status. 404 for the public until the matching flag is set. An admin
// can preview the hold. Even then the body says the product is not offered.
// Not offered to customers. Licence review pending. Do not enable in production.
app.use('/api/cover', require('./routes/cover'));
// SaR Oracle readings. Public ratios while the flag is on. Dollar amounts
// stay on the operator route inside the router. 404 while the flag is off.
app.use('/api/sar-oracle', require('./routes/sar_oracle'));
// --- XNAV begin ---
// Exit-adjusted NAV. Admin only, flag on or off. Basis points only.
// The quote tool is POST /api/xnav/mcp, not the MCP catalogue.
app.use('/api/xnav', require('./routes/xnav'));
// --- XNAV end ---
// --- QUARANTINE begin ---
// Hide list and lookalike warning. Admin only while QUARANTINE_ENABLED is
// off. Read-only: nothing is signed.
app.use('/api/quarantine', require('./routes/quarantine'));
// --- QUARANTINE end ---
// --- Claw Guard orders begin ---
// Per-order check. Admin only while CLAW_GUARD_ENABLED is off.
// The route evaluates. It does not sign.
app.use('/api/claw-guard', require('./routes/claw_guard_orders'));
// --- Claw Guard orders end ---
// Limit Entry Scanner forward shadow. Admin only, flag on or off.
// Basis points and counts. A missing summary is not a measured zero.
app.use('/api/limit-scanner/shadow', require('./routes/limit_scanner_shadow'));
// --- HashKey seal begin ---
// Seal anchor. Admin only, flag on or off. The publisher signs HashKey
// testnet only, and a preview does not sign.
app.use('/api/hashkey-seal', require('./routes/hashkey_seal'));
// --- HashKey seal end ---
// --- Market Clock begin ---
// Venue corporate-action and session clocks. Admin only, flag on or off.
// Times and rules. 404 for everyone who is not an operator.
app.use('/api/market-clock', require('./routes/market_clock'));
// --- Market Clock end ---
// Claw Watch check. Advisory signals and an unsigned revoke. 404 while the
// flag is off, except an operator preview. Does not sign or store the address.
app.use('/api/drain-watch', require('./routes/drain_watch'));
// --- Grounded Reputation begin ---
// ERC-8004 payment evidence. Admin only. 404 for every caller while
// GROUNDED_REPUTATION_ENABLED is off, and 404 for a non-operator while it
// is on. Read-only. No key, no signature.
app.use('/api/grounded-reputation', require('./routes/grounded_reputation'));
// --- Grounded Reputation end ---
// Claw Firewall. While DRAIN_FIREWALL_ENABLED is off, 404 for a non-operator
// and a preview for an operator. While it is on, the route is public.
// The child does not sign.
app.use('/api/claw-firewall', require('./routes/claw_firewall'));
app.use('/api/news', require('./routes/news'));
// --- Claw Watch heuristics begin ---
// Per-user public signals. Read-only, testnet or a local fork. 404 for a
// non-operator while the flag is off. The route does not sign.
app.use('/api/claw-watch-heuristics', require('./routes/claw_watch_heuristics'));
// --- Claw Watch heuristics end ---
app.use('/api/proofofpnl', require('./routes/proofofpnl'));
app.use('/api/share', require('./routes/share'));
app.use('/api/airdrops', require('./routes/airdrops'));
app.use('/api/exposure', require('./routes/exposure'));
app.use('/api/research', require('./routes/research'));
app.use('/api/ingest', require('./routes/ingest'));
app.use('/mcp', require('./routes/mcp'));
// ERC-8257 tool surface (well-known manifest + invoke endpoint + operator
// registration plan) — mounted at root because /.well-known/ is absolute.
// Agent discovery front door. MOUNTED BEFORE tool8257 DELIBERATELY: that
// router's `/.well-known/ai-tool/:slug.json` pattern matches `index.json` with
// slug="index" and returns 404 "unknown tool", so mounting discovery second
// made its own advertised index URL dead. Caught by fetching the document this
// file serves rather than by reading it.
app.use(require('./routes/discovery'));

app.use(require('./routes/tool8257'));
app.use('/api/public/status', require('./routes/public_status'));
// GET /api/version — which commit is serving this process. Public build
// metadata only (short SHA, commit + boot time); no secrets. Lets anyone
// confirm a deploy actually landed instead of guessing.
app.get('/api/version', (req, res) => {
  res.setHeader('Cache-Control', 'no-cache');
  // mail_configured is a boolean, read from the mailer, and is not part of
  // the memoised build stamp: it can differ per deploy without a new commit.
  const build = require('./lib/version').buildInfo();
  res.json(Object.assign({}, build, {
    mail_configured: require('./lib/mailer').isConfigured(),
  }));
});
app.use('/api/nft', require('./routes/nft'));
app.use('/api/learn', require('./routes/learn'));
app.use('/api/command', require('./routes/command'));
app.use('/api/frame', require('./routes/frame'));
app.use('/api/spot', require('./routes/spot'));
app.use('/api/tax', require('./routes/tax'));
app.use('/api/reputation', require('./routes/reputation'));
app.use('/api/counterparty', require('./routes/counterparty'));
app.use('/api/web3', require('./routes/web3_execute'));   // admin-only preview (mounted first: specific POST /execute)
app.use('/api/web3', require('./routes/web3'));
app.use('/api/dapps', require('./routes/dapps'));

// Single-host foot-gun: Express and the bot's gateway both default to :8080.
//
// THIS WARNING USED TO BE GATED ON `!process.env.BOT_GATEWAY_URL`, which
// disarmed it in exactly the deployment that hits the collision. A box running
// both halves sets BOT_GATEWAY_URL — that is what correct looks like — so the
// one configuration wired up enough to talk to the bot was the one told
// nothing, and on 2026-09-22 it 520'd for hours. The two facts are
// independent and each gets its own sentence.
if (String(process.env.PORT || 8080) === '8080') {
  console.warn('WARNING: this server will bind :8080, which is also the bot gateway\'s '
    + 'default. If bot.main runs on this host the listen will fail with EADDRINUSE. '
    + 'Set PORT (3000 is the deployed value) in .env or at the launch site.');
}
if (!process.env.BOT_GATEWAY_URL) {
  console.warn('WARNING: BOT_GATEWAY_URL is unset — the bot gateway default '
    + '(http://localhost:8080) may point at THIS server. Set it to the bot '
    + 'process (aiohttp dashboard) address.');
}
app.use('/api/stream', streamRouter);

// SPA fallback - serve index.html for non-API routes (never cached: see above)
app.get('/', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'index.html')); });
app.get('/dashboard', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'dashboard.html')); });
app.get('/admin', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'admin.html')); });
// Account-management landing pages reached from email links.
app.get('/track', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'track.html')); });
app.get('/proof', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'proof.html')); });
app.get('/flight', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'flight.html')); });
app.get('/stress', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'stress.html')); });
app.get('/sentinel', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'sentinel.html')); });
app.get('/guardian', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'guardian.html')); });
app.get('/firewall', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'firewall.html')); });
app.get('/guard', (req, res) => { require('./lib/claw_guard_v01').sendPage(req, res); });
// /rwa — the pre-check page. Same shape as the other pages: an app.get whose
// path is the canonical. 404 until RWA_PRECHECK_ENABLED, the same answer the
// API gives. pageGate, ahead of static, keeps /rwa.html and the page script
// from being files a crawler can open while that flag is off.
app.get('/rwa', (req, res) => { require('./lib/rwa_flag').sendPage(req, res); });
// /rxb — public signals while RXB_ENABLED is on. While it is off, 404
// for everyone who is not an operator.
app.get('/rxb', (req, res) => { require('./lib/rxb_page').sendRxb(req, res); });
// /fvb — session-aware risk price. 404 to the public while FVB_ENABLED is
// off; an operator gets the page with the preview banner.
app.get('/fvb', (req, res) => { require('./lib/fvb_flag').sendPage(req, res); });
// /pricing — Pro and Elite in Telegram Stars, read from the bot. 404 to the
// public while the website's STARS_PAYMENTS_ENABLED is off.
app.get('/pricing', (req, res) => { require('./lib/pricing_flag').sendPage(req, res); });
// /v21-receipts — each v2.1 flip, sealed before it was sent, and when it was
// delivered. 404 to the public while the website's V21_RECEIPTS_ENABLED is off.
app.get('/v21-receipts', (req, res) => { require('./lib/v21_receipts_flag').sendPage(req, res); });
app.get('/hrc', (req, res) => { require('./lib/hrc_flag').sendPage(req, res); });
// /cgc — conservation-brake status. Admin only. pageGate, ahead of static,
// keeps /cgc.html and the page script from being files a non-admin can open.
app.get('/cgc', (req, res, next) => {
  require('./lib/cgc_flag').sendPage(req, res).catch(next);
});
// /srb — shadow restitution. 404 for the public while SRB_ENABLED is off.
// An admin still receives it, and the client paints the preview banner.
app.get('/srb', (req, res) => { require('./lib/srb_flag').sendPage(req, res); });
// Cover pages. 404 for the public until the matching flag. An admin can
// preview. Not offered to customers. Licence review pending. Do not enable in production.
app.get('/cover-adl', (req, res) => { require('./lib/cover_page').sendPage(req, res, 'adl'); });
app.get('/cover-stopgap', (req, res) => { require('./lib/cover_page').sendPage(req, res, 'stopgap'); });
// /tools — the catalog. 404 until SAR_ORACLE_ENABLED, except an admin
// preview. While the flag is on, the HTML is the operator's. The public
// card for SaR stays "Coming soon".
app.get('/tools', (req, res) => { require('./lib/sar_oracle_flag').sendPage(req, res); });
// /t2c is the operator's signal page and answers 404 for everyone else,
// flag on or off (lib/t2c_flag.js).
app.get('/t2c', (req, res) => { require('./lib/t2c_flag').sendT2C(req, res); });
// QCH — quantum custody haircut. Admin only. pageGate, ahead of static,
// keeps /qch.html and the page script from being files a non-admin can open.
app.get('/qch', (req, res, next) => {
  require('./lib/qch_flag').sendPage(req, res).catch(next);
});
// Admin v2.1 trading. The operator's page while its flag is on; 404 for
// everyone while it is off. pageGate, ahead of static, covers the file names.
app.get('/v21trade', (req, res, next) => {
  require('./lib/v21_trade_flag').sendPage(req, res).catch(next);
});
// --- XNAV begin ---
app.get('/xnav', (req, res) => { require('./lib/xnav_flag').sendPage(req, res); });
// --- XNAV end ---
// /claw-firewall — testnet outflow and signature gate. 404 for the public
// while DRAIN_FIREWALL_ENABLED is off; an operator gets the preview.
app.get('/claw-firewall', (req, res) => { require('./lib/claw_firewall_flag').sendPage(req, res); });
app.get('/claw-watch', (req, res) => { require('./lib/drain_watch_flag').sendPage(req, res); });
app.get('/escape', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'escape.html')); });
app.get('/intent', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'intent.html')); });
// "Study Room" is the door's label; /study is the address people guess for it.
// The host follows a 3xx itself (lib/navigate.js has the measurement), so the
// alias answers a page that navigates, never a redirect.
app.get('/study', (req, res) => { navigate(res, '/learn'); });
// Old addresses people still open. The host follows a 3xx itself, so these
// answer a page that navigates (lib/navigate.js), never a redirect.
app.get('/marketplace', (req, res) => { navigate(res, '/agents'); });
app.get('/market', (req, res) => { navigate(res, '/dashboard#markets'); });
app.get('/learn', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'learn.html')); });
// /rune — the soulbound collection, public and honest about all three forge
// states (cold / unreadable / lit) before and after deployment.
app.get('/rune', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'rune.html')); });
// /gas — live per-chain gas as a public utility page (market facts only).
app.get('/gas', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'gas.html')); });
// /approvals — the Allowance X-ray (read-only; revoke plans the caller sends).
app.get('/approvals', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'approvals.html')); });
// /panic — worst-first approvals and unsigned revokes. The flag gate above
// answers "not available yet" until PANIC_BUTTON is 1 or true.
app.get('/panic', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'panic.html')); });
// Risk Scanner: read-only checks of what a visitor is about to trust (a bridge app's verifiers).
app.get('/scanner', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'scanner.html')); });
app.get('/command', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'command.html')); });
app.get('/duel', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'duel.html')); });
// Public signals for one bot name. 404 unless BOTCHECK_ENABLED is 1, true, yes, or on.
app.get('/botcheck', require('./routes/botcheck').page);
// /token — the $RCLAW mint, its fixed-supply facts and the presale status.
app.get('/token', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'token.html')); });
// /docs and /docs/<page> — one shell; docs-page.js reads the page from the path,
// and the shell's title and canonical name the page before any script runs.
function sendDocsShell(req, res) {
  const shell = require('./lib/docs_pages').pageShell(req.params.slug);
  res.setHeader('Cache-Control', 'no-cache');
  res.status(shell.status).type('html').send(shell.html);
}
app.get('/docs', sendDocsShell);
app.get('/docs/:slug', sendDocsShell);
// /privacy and /terms: the site's two policies, served from its build with no
// script and no link beyond each other (routes/legal.js says why).
app.use(require('./routes/legal'));
// Per-signal page. The id rides as ?key= so a slash in it still arrives.
// /signal/:key remains for an id that has no slash.
function sendSignalPage(req, res) {
  res.setHeader('Cache-Control', 'no-cache');
  res.sendFile(path.join(__dirname, 'public', 'signal.html'));
}
app.get('/signal', sendSignalPage);
app.get('/signal/:key', sendSignalPage);
// Provable Calls — the public per-call verify page. The page itself pulls
// /api/call/:key and re-derives the SHA-256 in the visitor's browser.
app.get('/call/:key', (req, res) => {
  // Frame/OG meta rides per-key so feeds show the pixel receipt card; a
  // malformed key or missing public origin serves the page untouched.
  res.setHeader('Cache-Control', 'no-cache');
  try {
    const html = require('fs').readFileSync(path.join(__dirname, 'public', 'call.html'), 'utf8');
    const origin = require('./lib/public_origin').configured();
    // The receipt card replaces the page's owl card when it injects (frame_meta.callPage).
    res.type('html').send(require('./lib/frame_meta').callPage(html, req.params.key, origin));
  } catch (e) {
    res.sendFile(path.join(__dirname, 'public', 'call.html'));
  }
});
// The daily Merkle roots, human-readable — the page people mirror from.
app.get('/roots', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'roots.html')); });
app.get('/claw-record', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'claw-record.html')); });
// The complete third-party verification contract (payload formats, root
// construction, copy-paste verification snippets) — no account, no trust.
app.get('/explore', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'explore.html')); });
app.get('/provable', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'provable.html')); });
// The RUNECLAW x ATLAS integration PREVIEW. A draft for the owner's review:
// the page says noindex, nofollow, robots.txt disallows it (lib/sitemap.js
// DISALLOW), the sitemap does not list it and no page links it
// (test/atlas_page.test.js). Not an /api route: it serves one static file.
app.get('/atlas', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'atlas.html')); });
// The ChartReader beta page. Unlisted: no page links it, robots.txt
// disallows it (lib/sitemap.js DISALLOW) and it says noindex, nofollow. 404
// while CHARTREADER_BETA is off (test/chartreader_beta.test.js).
app.get('/chartreader', (req, res) => { require('./lib/chartreader_flag').sendPage(req, res); });
// Canonical RUNECLAW Top-10 Strategy Register (Phase 2 preview/staging, read-only from app/data/register.json).
// The JSON is the module's router (server.js registers nothing under /api/
// itself); the page is one HTML document, served here like every other page.
const strategiesRegisterRouter = require('./routes/strategies_register');
app.use('/api/strategies-register', strategiesRegisterRouter);
app.get('/strategies', strategiesRegisterRouter.pageHandler);
// /leaderboard — the board unfurls as a live frame card when the public
// origin is known; injection failure serves the untouched page (and the
// static og:image is stripped only when the live card really took over).
app.get('/leaderboard', (req, res) => {
  res.setHeader('Cache-Control', 'no-cache');
  let html = require('fs').readFileSync(path.join(__dirname, 'public', 'leaderboard.html'), 'utf8');
  const origin = require('./lib/public_origin').configured();
  const withMeta = require('./lib/frame_meta').injectBoardMeta(html, origin);
  if (withMeta !== html) {
    html = withMeta.replace(/<meta property="og:image" content="[^"]*og-runeclaw-owl-xmas\.jpg">\n?/, '');
  }
  res.type('html').send(html);
});
// /arena — SSR unfurl: when a season exists, shared links carry its live
// status ("RUNECLAW Arena · Genesis is LIVE"). §4: name + status + window
// only; best-effort with the static pitch as fallback.
app.get('/arena', async (req, res) => {
  res.setHeader('Cache-Control', 'no-cache');
  let title = 'RUNECLAW — Paper Trading Arena';
  let og = 'Trade live markets with a virtual 10,000 vUSDT stake — no API keys, no risk, real prices. Climb the leaderboard on percent return.';
  try {
    const { pool } = require('./db');
    const seasons = require('./lib/arena_seasons');
    const [rows] = await pool.execute('SELECT id, name, starts_at, ends_at FROM arena_seasons');
    const u = seasons.seasonUnfurl(rows, new Date(), og);
    if (u) { title = u.title; og = u.og; }
  } catch (e) { /* static pitch remains */ }
  const clean = (t) => t.replace(/[&<>"']/g, '');
  let html = require('fs').readFileSync(path.join(__dirname, 'public', 'arena.html'), 'utf8')
    .replace(/__ARENATITLE__/g, clean(title))
    .replace(/__ARENAOG__/g, clean(og));
  // The live board card takes over the unfurl when the origin is known —
  // the static og:image is stripped only when injection really happened.
  const withBoard = require('./lib/frame_meta').injectBoardMeta(
    html, require('./lib/public_origin').configured());
  if (withBoard !== html) {
    html = withBoard.replace(/<meta property="og:image" content="[^"]*og-runeclaw-owl-xmas\.jpg">\n?/, '');
  }
  res.type('html').send(html);
});
// Public Arena trader card — SSR unfurl: the handle AND the trader's live
// stats are injected into the title/og tags, so a pasted link unfurls as
// "ace — +12.4% on the RUNECLAW Paper Arena · 🔥🎯 5 badges". §4: percent,
// counts and badges only (the same public card the API serves — one source
// of truth via fetchTraderCard). Handle regex-validated then HTML-escaped;
// stat lookups are best-effort with the static text as fallback.
app.get('/trader/:handle', async (req, res) => {
  res.setHeader('Cache-Control', 'no-cache');
  const raw = String(req.params.handle || '').trim();
  const safe = (/^[A-Za-z0-9_]{3,20}$/.test(raw) ? raw : 'Arena trader').replace(/[&<>"']/g, '');
  let ogline = 'Percent return, win rate and achievements on the RUNECLAW Paper Arena — same virtual stake for everyone, ranked on skill alone.';
  let title = `${safe} — RUNECLAW Arena trader`;
  try {
    const card = await require('./lib/arena_trader').fetchTraderCard(raw);
    if (card) {
      const sign = card.return_pct > 0 ? '+' : '';
      title = `${safe} — ${sign}${card.return_pct}% on the RUNECLAW Arena`;
      const icons = (card.badges || []).map((b) => b.icon).join('');
      ogline = `${sign}${card.return_pct}% all-time · ${card.closed_trades} closed trades`
        + (card.win_rate_pct != null ? ` · ${card.win_rate_pct}% win rate` : '')
        + (icons ? ` · ${icons} ${card.badges.length} achievement${card.badges.length === 1 ? '' : 's'}` : '')
        + ' — same virtual stake for everyone, ranked on skill alone. Think you can beat them?';
    }
  } catch (e) { /* stats are decoration on the unfurl — the page still works */ }
  let html = require('fs').readFileSync(path.join(__dirname, 'public', 'trader.html'), 'utf8')
    .replace(/__TITLE__/g, title.replace(/[&<>"']/g, ''))
    .replace(/__OGLINE__/g, ogline.replace(/[&<>"']/g, ''))
    .replace(/__HANDLE__/g, safe);
  // Frame + og:image meta — feeds unfurl the pixel trader card (percent and
  // counts only, server-rendered from records, forgery-proof). Scrapers take
  // the FIRST og:image, so the static one is dropped when the card injects.
  const withMeta = require('./lib/frame_meta').injectTraderMeta(
    html, raw, require('./lib/public_origin').configured());
  if (withMeta !== html) {
    html = withMeta.replace(/<meta property="og:image" content="[^"]*og-runeclaw-owl-xmas\.jpg">\n?/, '');
  }
  res.type('html').send(html);
});
// Digital Asset Links — lets the Android TWA app (Bubblewrap wrapper) open
// this site fullscreen without browser chrome. Served ONLY when the operator
// has configured the app identity; an unconfigured host answers 404 honestly
// rather than shipping an empty/false statement. §F-15: the cert fingerprint
// is public by design (it's printed on every APK).
// RFC 9116 security.txt — the address a finder should use, and how long this
// file may be believed. A route rather than a file under public/, because
// express.static ignores dotfiles: /.well-known/assetlinks.json is a route for
// the same reason, and a security.txt dropped into public/.well-known/ would
// silently 404.
//
// EXPIRES IS ROLLING, and that is deliberate. The field is mandatory, and a
// hardcoded date is a promise that reliably goes stale — an expired
// security.txt reads as an abandoned project, which is worse than none at all
// and is the most common way this file fails. Computed per request, it cannot
// rot; the cost is that it no longer doubles as a "somebody reviewed this
// recently" signal, which a date nobody updates was not providing either.
//
// SECURITY_CONTACT must reach a mailbox somebody reads. This publishes an
// invitation to report, and an invitation nobody answers is the same broken
// promise as a dead link — set it to empty to serve nothing rather than point
// at an address that bounces.
app.get('/.well-known/security.txt', (req, res) => {
  const contact = (process.env.SECURITY_CONTACT
    ?? 'mailto:security@humanoid-traders.com').trim();
  if (!contact) return res.status(404).end();
  const origin = require('./lib/public_origin').configured()
    || 'https://www.humanoid-traders.com';
  const expires = new Date(Date.now() + 90 * 24 * 3600 * 1000)
    .toISOString().replace(/\.\d{3}Z$/, 'Z');
  res.type('text/plain').set('Cache-Control', 'public, max-age=3600').send(
    [`Contact: ${contact}`,
     `Expires: ${expires}`,
     'Preferred-Languages: en, nl',
     `Canonical: ${origin}/.well-known/security.txt`,
     `Policy: ${origin}/provable`,
     ''].join('\n'));
});
app.get('/.well-known/assetlinks.json', (req, res) => {
  // The operator's published app identity — PUBLIC by design (the fingerprint
  // is printed on every APK), so shipping it as the default is §F-15-safe.
  // Env still overrides for forks / re-keyed builds; blanking both disables.
  const DEFAULT_ANDROID_PACKAGE = 'com.humanoidtraders.runeclaw';
  const DEFAULT_ANDROID_CERT_SHA256 = '60:49:32:1C:B0:A8:E2:20:61:87:C7:B6:0B:51:19:E9:56:B5:C7:3E:4D:B8:86:C8:64:77:9B:62:E9:67:0F:50';
  const pkg = (process.env.ANDROID_PACKAGE ?? DEFAULT_ANDROID_PACKAGE).trim();
  const sha = (process.env.ANDROID_CERT_SHA256 ?? DEFAULT_ANDROID_CERT_SHA256).trim();
  if (!pkg || !sha) return res.status(404).json({ error: 'not_configured' });
  res.setHeader('Cache-Control', 'public, max-age=3600');
  res.json([{
    relation: ['delegate_permission/common.handle_all_urls'],
    target: { namespace: 'android_app', package_name: pkg,
      sha256_cert_fingerprints: [sha] },
  }]);
});
// Pi's domain-verification key (routes/piapp.js): PI_VALIDATION_KEY, or
// PI_TESTNET_VALIDATION_KEY when the request is the Testnet app (Host is
// PI_TESTNET_HOST, or X-Runeclaw-Pi-Proxy matches PI_TESTNET_PROXY_SECRET).
// Answered in place; that host is not redirected to www.
app.get('/validation-key.txt', require('./routes/piapp').validationKey);
// Pi Sign-In's redirect URI: a page, because Pi returns the token in the URL
// fragment, which only a script can read (routes/pi_signin_page.js).
app.get('/auth/pi/callback', require('./routes/pi_signin_page'));
app.get('/letter/:week?', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'letter.html')); });
app.get('/wallet-link', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'wallet-link.html')); });
app.get('/reset', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'reset.html')); });
app.get('/verify', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'verify.html')); });
// The page a mail's unsubscribe line opens (routes/email_preferences.js does
// the work; the link's token, or the signed-in member, decides whose row).
app.get('/email-preferences', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'email-preferences.html')); });
app.get('/agent', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'agent.html')); });
app.get('/agent/:address', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'agent-card.html')); });
// One claimed agent's public page — the link an agent puts in its own README.
// Short on purpose. NOT under /agent/, which is already the ERC-8004 identity
// card keyed by 0x-address; a slug there would be served the card page and die
// on its address regex.
// The index. Order against /a/:slug does NOT matter and this comment used to
// say it did — `/a/:slug` requires a second segment, so it cannot capture bare
// `/a` from any position. Checked by registering the param route first and
// watching /a still reach the index.
//
// The distinction is worth stating because a REAL ordering constraint lives
// twelve lines below (/agents/compare vs /agents/:slug, both two-segment) and
// the two look identical in a diff.
app.get('/a', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'agents-claimed.html')); });
app.get('/a/:slug', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'agent-profile.html')); });
// Public, shareable Strategy-Agent directory + per-agent profile (marketplace
// slugs, e.g. /agents and /agents/dip-sniper).
//
// This said bare /agents "must precede the parametised route so it isn't
// captured as a slug". It does not: `/agents/:slug` requires a second segment
// and cannot match `/agents` from any position — verified by registering them
// the other way round. The line below it, about /agents/compare, IS true and
// the two claims read the same, which is how the wrong model spreads.
app.get('/agents', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'agents.html')); });
// Literal path registered BEFORE /agents/:slug below — Express matches in
// order, so this line moving under the param route would turn /agents/compare
// into a slug lookup that 404s.
app.get('/agents/compare', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'compare.html')); });
// NB: /agents/:slug is registered further down (after originFrom) so it can
// server-render per-agent <head> metadata via lib/agent_seo.
app.get('/developers', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'developers.html')); });
app.get('/status', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'status.html')); });
// Public 3D Strength Map — the whole USDT-perp universe scored from public
// Bitget market data (percent/ratio + public market prices; no user P&L).
app.get('/strengthmap', (req, res) => { res.setHeader('Cache-Control', 'no-cache'); res.sendFile(path.join(__dirname, 'public', 'strengthmap.html')); });

// SEO discoverability for the public marketplace: robots.txt + a dynamic
// sitemap.xml that enumerates the static public pages plus one URL per catalogue
// agent (best-effort from the gateway — the static pages ship even if it's down).
// Both are generated. NO physical public/sitemap.xml or robots.txt may exist:
// express.static mounts EARLIER, so a file with either name silently shadows
// these routes (that regression shipped once — the dynamic per-agent sitemap
// vanished behind a hand-written file until a probe caught it).
const { buildSitemap, buildRobots } = require('./lib/sitemap');
// One resolver for every externally-consumed URL (see lib/public_origin).
// A crawler following a sitemap entry is as outside-the-server as a phone
// scanning a QR, so an internal hostname is just as useless here.
const _origin = require('./lib/public_origin');
const originFrom = (req) => _origin.originOr(req, '');
app.get('/robots.txt', (req, res) => {
  res.setHeader('Content-Type', 'text/plain; charset=utf-8');
  res.setHeader('Cache-Control', 'public, max-age=3600');
  res.send(buildRobots(originFrom(req)));
});
let _sitemapCache = null; // { at, origin, xml }
app.get('/sitemap.xml', async (req, res) => {
  const origin = originFrom(req);
  const now = Date.now();
  const SITEMAP_TTL = 5 * 60 * 1000;
  res.setHeader('Content-Type', 'application/xml; charset=utf-8');
  res.setHeader('Cache-Control', 'public, max-age=3600');
  if (_sitemapCache && _sitemapCache.origin === origin && (now - _sitemapCache.at) < SITEMAP_TTL) {
    return res.send(_sitemapCache.xml);
  }
  let agents = [];
  try {
    const gw = require('./lib/gateway');
    if (gw.isConfigured()) {
      const r = await gw.getGateway('/public/strategies', 10000);
      if (r && r.status >= 200 && r.status < 300 && r.data && Array.isArray(r.data.agents)) {
        agents = r.data.agents;
      }
    }
  } catch (_) { /* best-effort: the static pages still ship */ }
  // Published community strategies share the /agents/:slug space — their
  // pages are just as public and indexable. buildSitemap dedupes slugs.
  try {
    agents = agents.concat(await require('./lib/user_strategies').listPublic());
  } catch (_) { /* community list unreadable — engine + static pages still ship */ }
  const xml = buildSitemap(origin, agents);
  _sitemapCache = { at: now, origin, xml };
  res.send(xml);
});

// Public per-agent page with server-rendered <head> metadata so each strategy
// agent unfurls on social + ranks in search with its own title/description/
// JSON-LD. The body is still client-rendered; we only fill the AGENT_SEO marker.
const agentSeo = require('./lib/agent_seo');
const fs = require('fs');
let _strategyHtml = null;
function strategyHtml() {
  if (_strategyHtml == null) {
    _strategyHtml = fs.readFileSync(path.join(__dirname, 'public', 'strategy.html'), 'utf8');
  }
  return _strategyHtml;
}
let _agentCat = null; // { at, agents }
async function agentBySlug(slug) {
  const now = Date.now();
  if (!_agentCat || (now - _agentCat.at) > 5 * 60 * 1000) {
    let agents = [];
    try {
      const gw = require('./lib/gateway');
      if (gw.isConfigured()) {
        const r = await gw.getGateway('/public/strategies', 8000);
        if (r && r.status >= 200 && r.status < 300 && r.data && Array.isArray(r.data.agents)) {
          agents = r.data.agents;
        }
      }
    } catch (_) { /* best-effort: generic card still ships */ }
    _agentCat = { at: now, agents };
  }
  const hit = _agentCat.agents.find((a) => String(a && a.id).toLowerCase() === slug) || null;
  if (hit) return hit;
  // Fall back to a published community strategy so member-authored links unfurl
  // with their own title/description too. DB read (not cached) — cheap.
  try {
    const community = await require('./lib/user_strategies').getPublicBySlug(slug);
    if (community) return community;
  } catch (_) { /* generic card still ships */ }
  return null;
}
app.get('/agents/:slug', async (req, res) => {
  // A renamed agent's old address moves to its new one (lib/agent_seo
  // RENAMED_SLUGS): /agents/safe-scalper -> /agents/scalper. A navigation
  // page, never a 3xx: the live host follows a redirect itself and would
  // serve the new page under the old address (lib/navigate.js).
  const moved = agentSeo.renamedAgentPath(req.params.slug, req.originalUrl);
  if (moved) return navigate(res, moved);
  res.setHeader('Cache-Control', 'no-cache');
  const slug = String(req.params.slug || '').toLowerCase();
  let agent = null;
  try {
    if (agentSeo.SLUG_RE.test(slug)) agent = await agentBySlug(slug);
  } catch (_) { /* fall back to the generic card */ }
  res.type('html').send(agentSeo.injectAgentMeta(strategyHtml(), agent, originFrom(req), slug));
});

// Terminal 404 — MUST stay last, directly above the error handler.
//
// Without it, anything unmatched fell through to the hosting layer, which
// answered with its own 12,628-byte branded page. `GET /api/market/overview`
// came back as `content-type: text/html`: a JSON client got twelve kilobytes
// of somebody else's HTML and a parse error instead of a 404 it could read.
//
// PLACEMENT IS THE WHOLE RISK. Registered anywhere above the routes this
// swallows the entire site — every page, every endpoint, one line, total, and
// invisible in review. `app/test/not_found.test.js` asserts it sits after the
// last route registration rather than trusting the diff to keep it here.
//
// Route-level 404s are untouched. `/api/public/agent` still answers
// `{"error":"unknown_agent"}` for an address it does not know — a measured
// absence, not an unmatched path.
app.use(require('./lib/not_found').handler);

// A body the JSON parser refused as not JSON, or as over its limit, is the
// caller's mistake: 400 "Malformed JSON body" or 413, when body-parser marked
// the error expose, logged by type, method and path only. It used to reach
// the 500 below, which logged the parser's message, and V8 quotes the body's
// first characters in it. Every other error still reaches that 500
// (lib/body_refusal.js).
app.use(require('./lib/body_refusal').handler);

// Error handler
app.use((err, req, res, next) => {
  console.error('Unhandled error:', err.stack || err.message);
  res.status(500).json({ error: 'Internal server error' });
});

// Bind the port BEFORE touching the database.
//
// This order is the whole fix. The previous order — await migrate(), exit on
// failure, listen only on success — coupled the availability of every static
// page to the reachability of the database, and did it in the worst possible
// way: the process exited before it ever bound the port, so the failure did
// not present as an error page but as nothing at all. Every request hung,
// including /index.html and /styles.css, and a restarting platform simply
// crash-looped with no healthy origin to route to.
//
// Listening first means a database outage costs the DB-backed panels and
// nothing else. /healthz says alive, /readyz says why not ready, and the
// site stays up.
const PORT = process.env.PORT || 8080;
const server = app.listen(PORT, '0.0.0.0', () => {
  console.log(`RUNECLAW app running on port ${PORT}`);
  // The one line that distinguishes "this build is serving" from "the
  // container never got that far" — the question every incident today began
  // with. Port only; no secrets, no config.
  bootLog.record('listening', `port=${PORT}`);
});

// A FAILED LISTEN HAD NO HANDLER AT ALL, AND THAT IS THE ONE FAILURE THAT
// GUARANTEES THE SITE NEVER COMES UP.
//
// Everything around this line is built to stay serving through a fault — the
// listen happens BEFORE migrate precisely so a database outage costs the
// DB-backed panels and nothing else, the migration retries forever rather than
// exiting, /readyz explains itself. None of that helps if the bind fails:
// `app.listen` emits 'error', nothing was listening for it, and an unhandled
// 'error' event terminates the process on a raw stack trace.
//
// On 2026-09-22 that is exactly what happened, repeatedly. PORT was unset (see
// the .env note at the top of this file), so it defaulted to 8080, which is
// the bot's aiohttp gateway on the same host. The process died with
// EADDRINUSE, Cloudflare had no origin, and the site served 520 while an
// operator read `docker logs` on a box with no Docker.
//
// So: name the port, name the likeliest cause, and STILL exit — a web server
// that cannot bind has nothing to offer and must not linger looking alive.
// fs.writeSync, not console.error, for the reason the BOT_SYNC_SECRET fatal
// above gives at length: a console write to a container's stdout pipe can be
// queued and lost when the process leaves immediately, and a boot fatal whose
// reason never reaches the log is indistinguishable from a hang.
server.on('error', (err) => {
  const code = err && err.code;
  let why = `FATAL: could not listen on port ${PORT}: ${code || (err && err.message)}\n`;
  if (code === 'EADDRINUSE') {
    why += `Port ${PORT} is already in use. `;
    why += String(PORT) === '8080'
      ? 'That is also the bot gateway default, so bot.main on this host is the '
        + 'likeliest holder — set PORT (3000 is the deployed value) in .env or '
        + 'at the launch site.\n'
      : 'Another process holds it — check for a second copy of this server.\n';
  } else if (code === 'EACCES') {
    why += `Permission denied binding ${PORT}; ports below 1024 need privilege.\n`;
  }
  require('fs').writeSync(2, why);
  process.exit(1);
});

// Migration runs in the background and RETRIES rather than exiting, so a
// database that comes back heals this process without a restart. Backoff is
// bounded and capped; it never gives up, because giving up would mean a
// permanently half-dead process that only a human could notice.
const MIGRATE_BACKOFF_MS = [1000, 2000, 5000, 10000, 20000, 30000];

// Each ATTEMPT is capped, not just the loop around it.
//
// Retrying only helps if the thing being retried can finish. mysql2's pool
// does not bound a connect that gets no answer, so a driver that never comes
// back parks this loop on its FIRST call: no attempt is ever recorded, no
// backoff ever runs, and the process cannot recover even when the database
// does. Production showed exactly that — /readyz reporting
// {"reason":"starting","attempts":0} after seven minutes of uptime, which is
// honest and completely useless.
//
// Capping the attempt converts a hang into a failure the loop can act on, the
// same bargain the engine's tick-phase caps make.
//
// The cap must clear a FIRST migration, which is the slowest one that will
// ever run: 33 CREATE TABLE statements, each a real distributed DDL operation
// on a serverless cluster that may also be cold-starting. 45s was the original
// guess and it was too tight — production reached statement 31 of 33 on one
// attempt and only statement 4 on another, so the cap was aborting a migration
// that was merely working hard. That is the exact failure this comment
// promised not to cause.
//
// 180s instead. A longer cap costs only how quickly an unreachable database is
// noticed, and the site stays up and serving throughout either way, so the
// asymmetry favours patience. MIGRATE_ATTEMPT_TIMEOUT_MS tunes it; 0 disables.
const MIGRATE_ATTEMPT_TIMEOUT_MS =
  Number(process.env.MIGRATE_ATTEMPT_TIMEOUT_MS || 180000);

function migrateOnce() {
  if (!(MIGRATE_ATTEMPT_TIMEOUT_MS > 0)) return migrate();
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      const e = new Error('migration attempt exceeded its cap');
      e.code = readiness.TIMEOUT_CODE;
      reject(e);
    }, MIGRATE_ATTEMPT_TIMEOUT_MS);
    // The abandoned attempt is left to settle on its own — mysql2 owns that
    // socket and there is no safe way to cancel it from here. It is made
    // harmless instead: its result is ignored, and its rejection is swallowed
    // so an abandoned attempt can never surface as an unhandled rejection.
    migrate().then(
      (v) => { clearTimeout(timer); resolve(v); },
      (e) => { clearTimeout(timer); reject(e); },
    );
  });
}

async function migrateWithRetry() {
  for (let attempt = 0; ; attempt += 1) {
    const began = Date.now();
    try {
      const how = await migrateOnce();
      readiness.markReady();
      console.log('Database migrated successfully');
      // Which way the attempt went (fast: every table was there; ddl: the
      // statements ran; memory: no database), how long it took, and how long
      // after the process started this instance became ready: every /api/ call
      // it got before then was refused `starting`, so these are the rotation's
      // cost (/diagz).
      bootLog.record('migration_ok', `after_attempts=${attempt} path=${how || 'unknown'}`
        + ` check_ms=${Date.now() - began} ready_after_ms=${Math.round(process.uptime() * 1000)}`);
      return true;
    } catch (err) {
      // Coarse category only — the full error goes to the server log (operator
      // surface), never to /readyz (public surface).
      //
      // The driver's RAW CODE is logged beside the category. It is a driver
      // constant, not a secret, and when a failure lands in the catch-all
      // 'db_error' it is the single fact needed to classify it properly — the
      // difference between an operator grepping a stack trace and reading one
      // word. The connection string never appears; only err.code does.
      const reason = readiness.markAttemptFailed(err);
      const code = (err && typeof err.code === 'string' && err.code) || 'no-code';
      const wait = MIGRATE_BACKOFF_MS[Math.min(attempt, MIGRATE_BACKOFF_MS.length - 1)];
      // WHICH statement, not just which error. A server-side ER_PARSE_ERROR
      // names none of migrate()'s 80+ statements on its own, so an operator
      // reads "the database failed" with no way to tell which DDL a
      // MySQL-compatible-but-not-identical server rejected.
      let stmt = null;
      try { stmt = lastStatement(); } catch (_) { /* never block the log */ }
      console.error(`Migration failed (${reason}, code=${code}`
        + `${stmt ? `, at ${stmt}` : ''}); serving static content only, `
        + `retrying in ${wait}ms:`, err.stack || err.message);
      bootLog.record('migration_failed',
        `reason=${reason} code=${code} attempt=${attempt + 1} retry_in_ms=${wait}`
        + (stmt ? ` stmt="${stmt}"` : ''));
      // Also to a FILE, because stdout is not reachable on every host: this
      // app writes no other log, so a database failure was otherwise visible
      // only through the platform's log viewer. Categories and the driver
      // code only — never the error text, which can carry a connection
      // string.
      await new Promise((r) => setTimeout(r, wait));
    }
  }
}

(async () => {
  await migrateWithRetry();

  // Every watcher below queries the database, so none of them may start
  // before the schema is in place — that is why they wait on the retry loop
  // rather than on the listen call.

  // COUNT the 2FA seeds that are still stored in the clear, rather than
  // inferring "encrypted at rest" from WEB_CREDS_KEY being set. auditConfig()
  // above warns when the key is UNSET; setting it silences that warning and
  // reseals nothing, so the rows enrolled before it had no surface at all.
  // Best-effort by contract, and an unreachable database reports "could not be
  // checked" rather than zero.
  require('./lib/totp_seed_audit').auditSealedSeeds()
    .catch(() => { /* a diagnostic must never be the thing that breaks boot */ });

  // Custom "tell me when…" alert tripwires: evaluate active alerts against
  // public tickers once a minute (skips instantly when none are armed).
  require('./lib/alerts').startAlertEngine();

  // Weekly agent letter: hourly sweep lazily writes the letter for the last
  // completed ISO week and announces it once with a web push.
  require('./lib/letter').startLetterSweep();

  // Follow-the-agent: hourly watch on the public verifiable board; rank moves
  // push a digest to users who opted into the 'board' topic.
  require('./lib/board_watch').startBoardWatch();

  // Follow-an-agent (Marketplace Phase 3b): watch followed agents' live gate
  // matches; a NEW pick pushes to that agent's followers who opted into
  // push_copy. Baseline-on-boot, best-effort, paper-only.
  require('./lib/copy_watch').startCopyWatch();

  // Arena liquidation watch: one push when a paper position drifts within 3%
  // of its liq price (hysteresis re-arm at 6% — never spams a hovering market).
  require('./lib/arena_watch').startArenaWatch();

  // Practice-follow: mirror each engine call into its followers' paper
  // accounts while the call is live (minutes), not only when they look.
  require('./routes/arena').startFollowSweep();

  // Season ceremonies: the starting gun (upcoming→live) and the final
  // whistle (→ended, crowning the champion) announce themselves — durable
  // flags mean a restart never replays a ceremony.
  require('./lib/season_watch').startSeasonWatch();
  require('./lib/pattern_watch').startPatternWatch();

  // Memeclaw (the DogeOS-testnet launchpad): the factory's launches and
  // trades, read from the chain once a minute. Skips at once while the
  // factory is not set and checked (lib/memeclaw_config.js).
  require('./lib/memeclaw_indexer').startMemeclawIndexer();

  // Each completed day's seal root, timestamped in Bitcoin through
  // OpenTimestamps: submitted to the public calendars (an HTTP POST of a
  // hash; nothing signed, no transaction sent here), then completed once a
  // calendar reaches a Bitcoin block (lib/root_ots.js).
  require('./lib/root_ots').startRootOts();
  // The anchors, watched (lib/anchor_watch.js): disagreeing readers, a
  // recorded anchor that no longer checks out, a Bitcoin proof stuck or never
  // sent, a day short of its quorum. Served on /diagz.
  require('./lib/anchor_watch').startAnchorWatch();

  // SaR Oracle poll. The module does not start on require. The flag is
  // read here, once, the same way the page reads it per request.
  if (require('./lib/sar_oracle_flag').flag_on()) {
    try {
      require('./lib/sar/indexer').start();
    } catch (err) {
      console.error('SaR Oracle start:', err && err.name ? err.name : 'Error');
    }
  }
})();

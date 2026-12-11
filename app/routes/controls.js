/**
 * Live-trading controls (user-facing, JWT-authed).
 *
 * Users adjust their own live-trading settings here: enable/disable live, set a
 * per-trade margin cap, and pause (route trades to paper). These are flags/numbers
 * (not secrets) so they are NOT encrypted; the web queues a `pending_controls`
 * row, the bot PULLS + applies it via its UserStore (the source of truth), then
 * acks back the applied state.
 *
 * LIVE-TRADING CONTROLS ARE AN ADMIN'S (owner rule since 8 Dec 2026: ordinary
 * users paper trade, admins may trade live). A control is a live-trading
 * control when its only effect is on live orders or on whether an account
 * trades live: turning live on, any change to the live margin cap, leaving
 * paper, and the venues live orders route to. `liveControlRefusal` refuses
 * each for anyone who is not an admin, before any 2FA prompt and before
 * anything is queued. The controls that only de-risk stay open to every
 * member: turning live off, pausing to paper, and /stop. The bot's control
 * pull refuses the same four again for anyone it does not read as an admin
 * under LIVE_ADMIN_ONLY (bot/utils/control_pull.py), and it never applies a
 * web request to turn live ON for anyone: a grant is an admin's /grant_live.
 */

const express = require('express');
const { pool } = require('../db');
const { authMiddleware } = require('../auth');
const { rateLimit, userKey } = require('../lib/rate_limit');
const { parseSelection, serializeSelection, deserializeSelection } =
  require('../lib/venue_selection_wire');
const { postGateway, relay, isConfigured } = require('../lib/gateway');
const { stepUpBlock } = require('../lib/stepup');
const { uidKey } = require('../lib/second_factor_lockout');
const { foreignIdentityBlock } = require('../lib/identity');
const { secLog } = require('../lib/seclog');
const { isOperator } = require('../lib/operator_view');

const router = express.Router();
router.use(authMiddleware);

const ADMIN_ONLY_DETAIL = 'Blocked by your rule: live trading is admin-only. Your account '
  + 'paper trades; turning live off, pausing and the emergency stop stay open to you.';

// The one admin check for a live-trading control: the plan, re-read from the
// database (`isOperator`, the reading every operator-only control here uses).
// A read that fails is not an admin. Returns the response to send, or null.
async function liveControlRefusal(req) {
  if (await isOperator(req)) return null;
  secLog('controls_live_admin_only', req);
  return { status: 403, body: { error: 'admin_only', detail: ADMIN_ONLY_DETAIL } };
}

// Per-user limits on the mutating control endpoints. Emergency stop gets its own
// (slightly tighter) bucket so a settings-spam can't exhaust the stop budget.
const ctlLimit = rateLimit({ name: 'controls.change', windowMs: 60000, max: 20, key: userKey });
const stopLimit = rateLimit({ name: 'controls.stop', windowMs: 60000, max: 10, key: userKey });


// GET /api/controls/status -> current applied state + any pending change
router.get('/status', async (req, res) => {
  try {
    const uid = req.user.user_id;
    const [u] = await pool.execute(
      'SELECT telegram_linked, telegram_id FROM users WHERE id = ?', [uid]);
    const [cur] = await pool.execute(
      'SELECT live_enabled, max_margin, paused, allowlisted, venues, venues_mode FROM user_controls WHERE user_id = ?', [uid]);
    const [pend] = await pool.execute(
      'SELECT live_enabled, max_margin, paused, venues FROM pending_controls WHERE user_id = ?', [uid]);
    const c = cur[0] || {};
    const p = pend[0] || {};
    res.json({
      linked: !!(u[0] && u[0].telegram_linked),
      live_enabled: !!c.live_enabled,
      max_margin: c.max_margin != null ? Number(c.max_margin) : null,
      paused: !!c.paused,
      allowlisted: !!c.allowlisted,  // operator pre-approval; live needs this too
      // APPLIED, from the bot's ack — the venues it actually holds.
      venues: deserializeSelection(c.venues) || [],
      // PROPOSED but not yet applied, or null when nothing is in flight. These
      // are two fields and not one on purpose: a user shown their proposal as
      // though it were live believes their book is spread across venues while
      // every order still goes to one. This route's own module records that
      // exact failure for pause-to-paper — the site showed "paused" while
      // confirmed trades reached the exchange.
      venues_pending: deserializeSelection(p.venues),
      // null = the bot has not told us. NOT 'off' — see sync.js. The UI has to
      // distinguish "multi-venue is off" from "we do not know yet".
      venues_mode: c.venues_mode || null,
      pending: pend.length > 0,
    });
  } catch (err) {
    console.error('Controls status error:', err.stack || err.message);
    res.status(500).json({ error: 'Failed to read controls' });
  }
});

// POST /api/controls  body: { live_enabled?, max_margin?, paused? } (omit = unchanged)
router.post('/', ctlLimit, async (req, res) => {
  try {
    const uid = req.user.user_id;
    const [u] = await pool.execute(
      'SELECT telegram_linked, telegram_id, totp_enabled, totp_secret FROM users WHERE id = ?', [uid]);
    if (!u[0] || !u[0].telegram_linked || !u[0].telegram_id) {
      return res.status(409).json({ error: 'telegram_required', detail: 'Live trading and exchange keys require a linked Telegram account. Paper trading works without it.' });
    }
    const b = req.body || {};
    // Normalise: undefined/missing -> NULL (leave unchanged). Validate types.
    const live = (b.live_enabled === undefined || b.live_enabled === null) ? null : (b.live_enabled ? 1 : 0);
    const paused = (b.paused === undefined || b.paused === null) ? null : (b.paused ? 1 : 0);
    let margin = null;
    if (b.max_margin !== undefined && b.max_margin !== null && b.max_margin !== '') {
      const m = Number(b.max_margin);
      if (!Number.isFinite(m) || m < 0) return res.status(400).json({ error: 'max_margin must be a non-negative number' });
      margin = Math.min(m, 1e9);
    }
    // An admin's alone: turning live on, leaving paper, and the live margin
    // cap (the bot reads a member's cap only for their live orders). Asked
    // before the step-ups below, so a member is never prompted for a code
    // for a change that is then refused. Turning live off and pausing are
    // not asked: de-risking is never gated.
    if (live === 1 || paused === 0 || margin !== null) {
      const refused = await liveControlRefusal(req);
      if (refused) return res.status(refused.status).json(refused.body);
    }
    // 2FA step-up: ENABLING live trading is the money-unlock — require a fresh
    // code when 2FA is enrolled. Disabling live, pausing, and lowering margin
    // stay frictionless so de-risking is never gated (the /stop path never is).
    if (live === 1) {
      const blk = await stepUpBlock(u[0].totp_enabled, u[0].totp_secret, b.totp_code,
        'Enter your 6-digit authenticator code to enable live trading.',
        uidKey(req.user.user_id));
      if (blk) { secLog('controls_enable_2fa', req); return res.status(blk.status).json(blk.body); }
    }

    // RAISING the cap is a money-unlock too, and the comment above said so
    // before the code did. It promised that "lowering margin stays
    // frictionless" — but nothing distinguished lowering from raising, so
    // every margin change went through ungated, including the one that
    // increases how much of your balance the bot may put at risk. A stated
    // policy the code does not implement is the shape this repo keeps finding.
    //
    // WHAT THE WEB CAN ACTUALLY KNOW. The effective cap lives with the bot;
    // the web sees only the value it last proposed in `pending_controls`. So
    // "is this a raise?" is answered against that, and against nothing when no
    // proposal exists — in which case any positive cap is treated as a raise,
    // which errs toward asking. The bot re-verifies regardless; this is the
    // web half of the gate, not the whole of it.
    //
    // Lowering, clearing, pausing and disabling stay frictionless. De-risking
    // is never gated — that half of the comment was always true.
    if (margin !== null && margin > 0) {
      const [prev] = await pool.execute(
        'SELECT max_margin FROM pending_controls WHERE user_id = ?', [uid]);
      const known = prev[0] && prev[0].max_margin !== null
        ? Number(prev[0].max_margin) : null;
      if (known === null || margin > known) {
        const blk = await stepUpBlock(u[0].totp_enabled, u[0].totp_secret, b.totp_code,
          'Enter your 6-digit authenticator code to raise your margin cap.',
          uidKey(req.user.user_id));
        if (blk) { secLog('controls_margin_raise_2fa', req); return res.status(blk.status).json(blk.body); }
      }
    }
    if (live === null && paused === null && margin === null) {
      return res.status(400).json({ error: 'No control changes provided.' });
    }
    // RC-2026-025: the step-ups above read THIS account's factors; the row
    // written below is keyed on `u[0].telegram_id`, and the bot acts as it.
    // Same subject or refuse — see lib/identity.foreignIdentityBlock.
    //
    // NOT applied to /stop below, deliberately. That path has no step-up whose
    // subject could disagree, and this file's own rule is that de-risking is
    // never gated — a 403 there would block an emergency stop to close a hole
    // that the unique index already closes.
    const mism = await foreignIdentityBlock(u[0].telegram_id, uid);
    if (mism) { secLog('controls_identity_mismatch', req); return res.status(mism.status).json(mism.body); }
    await pool.execute(
      `INSERT INTO pending_controls (user_id, telegram_id, live_enabled, max_margin, paused)
       VALUES (?, ?, ?, ?, ?)
       ON DUPLICATE KEY UPDATE telegram_id = VALUES(telegram_id),
         live_enabled = VALUES(live_enabled), max_margin = VALUES(max_margin),
         paused = VALUES(paused), created_at = CURRENT_TIMESTAMP`,
      [uid, String(u[0].telegram_id), live, margin, paused]
    );
    secLog('controls_change', req, `live=${live} paused=${paused} margin=${margin}`);
    res.json({ ok: true, pending: true });
  } catch (err) {
    console.error('Controls submit error:', err.stack || err.message);
    res.status(500).json({ error: 'Failed to submit controls' });
  }
});

// POST /api/controls/venues  body: { venues: ["bitget","bybit"] } or []
//
// SEPARATE from POST /api/controls on purpose. That route's UPSERT writes every
// column from VALUES, so folding venues into it would mean a user changing their
// margin cap silently discards a venue proposal they made a moment earlier, and
// vice versa. This one touches the `venues` column and nothing else.
router.post('/venues', ctlLimit, async (req, res) => {
  try {
    const uid = req.user.user_id;
    const [u] = await pool.execute(
      'SELECT telegram_id, telegram_linked FROM users WHERE id = ?', [uid]);
    if (!u[0] || !u[0].telegram_linked) {
      return res.status(400).json({ error: 'Link your Telegram account first.' });
    }
    // Which venues LIVE orders route to: an admin's control, clearing
    // included (see liveControlRefusal).
    const refused = await liveControlRefusal(req);
    if (refused) return res.status(refused.status).json(refused.body);

    const parsed = parseSelection(req.body && req.body.venues);
    if (!parsed.ok) return res.status(400).json({ error: parsed.error });

    // CONNECTING IS NOT CONSENTING, and its converse: you cannot choose to
    // trade somewhere you have not linked. Checked here as well as in the bot
    // because a refusal the user sees immediately is worth more than one that
    // arrives via a sync they cannot observe — but the bot re-verifies against
    // its OWN credential store, which is the source of truth. This is the web
    // half of the gate, not the whole of it.
    const [st] = await pool.execute(
      'SELECT exchange FROM exchange_venue_status WHERE user_id = ? AND connected = 1', [uid]);
    const have = new Set(st.map((r) => String(r.exchange || 'bitget').toLowerCase()));
    const missing = parsed.venues.filter((v) => !have.has(v));
    if (missing.length) {
      return res.status(400).json({
        error: `connect these before selecting them: ${missing.join(', ')}`,
      });
    }

    await pool.execute(
      `INSERT INTO pending_controls (user_id, telegram_id, venues)
       VALUES (?, ?, ?)
       ON DUPLICATE KEY UPDATE telegram_id = VALUES(telegram_id),
         venues = VALUES(venues), created_at = CURRENT_TIMESTAMP`,
      [uid, String(u[0].telegram_id), serializeSelection(parsed.venues)]
    );
    secLog('controls_venues', req, `venues=${parsed.venues.join('|') || '(none)'}`);
    // `pending: true` is the honest answer and the only one available here. The
    // bot has not applied anything yet, and reporting these venues as live
    // would be the pause-to-paper failure with a different label.
    res.json({ ok: true, pending: true, venues: parsed.venues });
  } catch (err) {
    console.error('Venue selection error:', err.stack || err.message);
    res.status(500).json({ error: 'Failed to submit venue selection' });
  }
});

// POST /api/controls/stance  body: { mode } — queue a GLOBAL strategy-stance
// change (defensive/balanced/aggressive/manual). Admin plan only: stance is
// the operator bot's global posture, not a per-user setting. Plan is re-read
// fresh from the DB (not trusted from the JWT), and the bot re-verifies the
// requester's tier against its OWN UserStore before applying — the web can
// propose, only the bot decides.
const STANCE_MODES = new Set(['defensive', 'balanced', 'aggressive', 'manual']);
router.post('/stance', ctlLimit, async (req, res) => {
  try {
    const uid = req.user.user_id;
    const mode = String((req.body || {}).mode || '').toLowerCase();
    if (!STANCE_MODES.has(mode)) {
      return res.status(400).json({ error: 'mode must be one of defensive|balanced|aggressive|manual' });
    }
    const [u] = await pool.execute(
      'SELECT telegram_linked, telegram_id, plan FROM users WHERE id = ?', [uid]);
    if (!u[0] || String(u[0].plan) !== 'admin') {
      secLog('stance_denied', req, `mode=${mode}`);
      return res.status(403).json({ error: 'admin_required', detail: 'Stance is the agent\'s global posture — only the operator (admin plan) can change it.' });
    }
    if (!u[0].telegram_linked || !u[0].telegram_id) {
      return res.status(409).json({ error: 'telegram_required', detail: 'Link your Telegram account first so the bot can verify the request.' });
    }
    await pool.execute(
      'REPLACE INTO pending_stance (id, mode, requested_by, telegram_id) VALUES (1, ?, ?, ?)',
      [mode, uid, String(u[0].telegram_id)]);
    secLog('stance_queued', req, `mode=${mode}`);
    res.json({ ok: true, pending: true, mode });
  } catch (err) {
    console.error('Stance submit error:', err.stack || err.message);
    res.status(500).json({ error: 'Failed to queue stance change' });
  }
});

// POST /api/controls/stop -> EMERGENCY STOP: disable live + pause (flag changes,
// applied by the normal control pull) AND queue a flatten of the user's live
// positions (processed asynchronously by the bot via the user's own executor).
router.post('/stop', stopLimit, async (req, res) => {
  try {
    const uid = req.user.user_id;
    const [u] = await pool.execute(
      'SELECT telegram_linked, telegram_id FROM users WHERE id = ?', [uid]);
    if (!u[0] || !u[0].telegram_linked || !u[0].telegram_id) {
      return res.status(409).json({ error: 'telegram_required', detail: 'Live trading and exchange keys require a linked Telegram account. Paper trading works without it.' });
    }
    const tg = String(u[0].telegram_id);
    // Flag changes: live off + paused. (max_margin left unchanged = NULL.)
    await pool.execute(
      `INSERT INTO pending_controls (user_id, telegram_id, live_enabled, max_margin, paused)
       VALUES (?, ?, ?, ?, ?)
       ON DUPLICATE KEY UPDATE telegram_id = VALUES(telegram_id),
         live_enabled = VALUES(live_enabled), paused = VALUES(paused),
         created_at = CURRENT_TIMESTAMP`,
      [uid, tg, 0, null, 1]
    );
    // Flatten request (own table; the bot acks it only after the close completes).
    await pool.execute(
      `INSERT INTO pending_flatten (user_id, telegram_id) VALUES (?, ?)
       ON DUPLICATE KEY UPDATE telegram_id = VALUES(telegram_id), created_at = CURRENT_TIMESTAMP`,
      [uid, tg]
    );
    secLog('emergency_stop', req);
    res.json({ ok: true, stopping: true });
  } catch (err) {
    console.error('Emergency stop error:', err.stack || err.message);
    res.status(500).json({ error: 'Failed to queue emergency stop' });
  }
});

// ── Intent Compiler authoring (operator only) ──────────────────────────────
//
// Web parity for the Telegram /policy compile→preview→confirm→bind loop. The
// policy is the agent's GLOBAL, tighten-only risk-gate control, so — exactly
// like /stance above — plan is re-read fresh from the DB (never trusted from the
// JWT), a linked Telegram is required, and the request is forwarded to the bot
// gateway which re-verifies the caller is admin before it compiles or binds
// anything. The web proposes; the bot decides.
async function operatorGate(req, res) {
  const uid = req.user.user_id;
  const [u] = await pool.execute(
    'SELECT telegram_linked, telegram_id, plan FROM users WHERE id = ?', [uid]);
  if (!u[0] || String(u[0].plan) !== 'admin') {
    secLog('policy_denied', req);
    res.status(403).json({ error: 'admin_required', detail: 'The intent policy is the agent\'s global risk-gate control — only the operator (admin plan) can author it.' });
    return null;
  }
  if (!u[0].telegram_linked || !u[0].telegram_id) {
    res.status(409).json({ error: 'telegram_required', detail: 'Link your Telegram account first so the bot can verify the request.' });
    return null;
  }
  if (!isConfigured()) {
    res.status(503).json({ error: 'gateway_unconfigured', detail: 'The bot gateway is not configured, so policy authoring is unavailable right now.' });
    return null;
  }
  return String(u[0].telegram_id);
}

// POST /api/controls/policy/preview  body: { text } — compile a preview (no bind)
router.post('/policy/preview', ctlLimit, async (req, res) => {
  try {
    const tg = await operatorGate(req, res);
    if (!tg) return;
    const text = String((req.body || {}).text || '').slice(0, 600);
    if (!text.trim()) return res.status(400).json({ error: 'text required' });
    const r = await postGateway('/policy/preview', { telegram_id: tg, text }, 15000);
    return relay(res, r);
  } catch (err) {
    console.error('Policy preview error:', err.stack || err.message);
    res.status(502).json({ error: 'Policy preview failed' });
  }
});

// POST /api/controls/policy/apply  body: { text, mode } — compile + BIND
router.post('/policy/apply', ctlLimit, async (req, res) => {
  try {
    const tg = await operatorGate(req, res);
    if (!tg) return;
    const b = req.body || {};
    const text = String(b.text || '').slice(0, 600);
    const mode = String(b.mode || 'shadow').toLowerCase();
    if (!text.trim()) return res.status(400).json({ error: 'text required' });
    if (!['shadow', 'enforce'].includes(mode)) return res.status(400).json({ error: 'mode must be shadow or enforce' });
    const r = await postGateway('/policy/apply', { telegram_id: tg, text, mode }, 15000);
    secLog('policy_apply', req, `mode=${mode}`);
    return relay(res, r);
  } catch (err) {
    console.error('Policy apply error:', err.stack || err.message);
    res.status(502).json({ error: 'Policy apply failed' });
  }
});

// POST /api/controls/policy/mode  body: { mode } — off|shadow|enforce
router.post('/policy/mode', ctlLimit, async (req, res) => {
  try {
    const tg = await operatorGate(req, res);
    if (!tg) return;
    const mode = String((req.body || {}).mode || '').toLowerCase();
    if (!['off', 'shadow', 'enforce'].includes(mode)) return res.status(400).json({ error: 'mode must be off, shadow or enforce' });
    const r = await postGateway('/policy/mode', { telegram_id: tg, mode }, 12000);
    secLog('policy_mode', req, `mode=${mode}`);
    return relay(res, r);
  } catch (err) {
    console.error('Policy mode error:', err.stack || err.message);
    res.status(502).json({ error: 'Policy mode change failed' });
  }
});

// POST /api/controls/policy/clear — remove the bound policy
router.post('/policy/clear', ctlLimit, async (req, res) => {
  try {
    const tg = await operatorGate(req, res);
    if (!tg) return;
    const r = await postGateway('/policy/clear', { telegram_id: tg }, 12000);
    secLog('policy_clear', req);
    return relay(res, r);
  } catch (err) {
    console.error('Policy clear error:', err.stack || err.message);
    res.status(502).json({ error: 'Policy clear failed' });
  }
});

module.exports = router;

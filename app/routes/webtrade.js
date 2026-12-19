/**
 * Web manual trading (JWT-authed) — propose / confirm / cancel a manual trade
 * from the website, riding the bot's user gateway.
 *
 * Safety model (identical to Telegram /trade):
 *   propose -> the bot registers a PENDING idea (nothing executes),
 *   confirm -> engine.confirm_trade re-runs the risk gate and routes to the
 *   paper portfolio, or live ONLY if the user passes the bot's _can_trade_live
 *   (operator env allowlist AND user-store flag). The gateway also enforces
 *   proposer isolation: a web user can only confirm/cancel their own proposals.
 *
 * Identity is resolved server-side (lib/identity.js): linked telegram_id, or
 * "web:<user_id>" for web-only accounts — which the gateway auto-provisions
 * as PAPER-ONLY traders (structurally locked out of live execution).
 */

const express = require('express');
const { authMiddleware } = require('../auth');
const { rateLimit, userKey } = require('../lib/rate_limit');
const { resolveBotIdentity, foreignIdentityBlock } = require('../lib/identity');
const gateway = require('../lib/gateway');
const { pool } = require('../db');
const { stepUpBlock } = require('../lib/stepup');
const { uidKey } = require('../lib/second_factor_lockout');

const router = express.Router();
router.use(authMiddleware);

const tradeLimit = rateLimit({ name: 'webtrade.trade', windowMs: 60000, max: 10, key: userKey });

const SYMBOL_RE = /^[A-Z0-9]{1,15}$/;
const TRADE_ID_RE = /^[A-Za-z0-9:_\/-]{1,64}$/;

function secLog(event, req, extra) {
  const uid = req.user && req.user.user_id;
  console.log(`[SECURITY] ${event} user=${uid}${extra ? ' ' + extra : ''}`);
}

function finitePositive(v) {
  const n = Number(v);
  return Number.isFinite(n) && n > 0 ? n : null;
}

// POST /api/trade/propose  body: { direction, symbol, entry, sl, tp, margin?, paper_only?, levels_from? }
// `paper_only: true` (the "Open paper trade" buttons) asks the bot for a
// ticket that can only ever be confirmed as a paper fill: the bot refuses to
// stage it for a caller whose confirm would be live, and refuses the confirm
// if the mode moved. Only a JSON `true` is forwarded; the bot decides.
// `levels_from: "deepscan"` rides only with it: a paper-only limit that still
// holds a Deep Scan sweep's levels rests on the scan's bar-tied clock.
router.post('/propose', tradeLimit, async (req, res) => {
  try {
    if (!gateway.isConfigured()) {
      return res.status(503).json({ error: 'Web trading not configured' });
    }
    const b = req.body || {};
    const direction = String(b.direction || '').trim().toUpperCase();
    const symbol = String(b.symbol || '').trim().toUpperCase();
    const entry = finitePositive(b.entry);
    const sl = finitePositive(b.sl);
    const tp = finitePositive(b.tp);
    let margin;
    if (b.margin !== undefined && b.margin !== null && b.margin !== '') {
      margin = finitePositive(b.margin);
      if (margin === null) return res.status(400).json({ error: 'margin must be a positive number' });
    }
    if (!['LONG', 'SHORT'].includes(direction)) {
      return res.status(400).json({ error: 'direction must be LONG or SHORT' });
    }
    if (!SYMBOL_RE.test(symbol)) return res.status(400).json({ error: 'Invalid symbol' });
    if (entry === null || sl === null || tp === null) {
      return res.status(400).json({ error: 'entry, sl, tp must be positive numbers' });
    }
    // Order type: 'market' (open now) or 'limit' (rest at entry). Anything else
    // falls back to 'limit' — the platform default; the gateway re-validates.
    const orderType = String(b.order_type || 'limit').trim().toLowerCase() === 'market' ? 'market' : 'limit';
    const ident = await resolveBotIdentity(req);
    secLog('WEB_TRADE_PROPOSE', req, `${direction} ${symbol} ${orderType} entry=${entry} sl=${sl} tp=${tp}`);
    const r = await gateway.postGateway('/trade/propose', {
      telegram_id: ident.id,
      name: String(ident.email || '').split('@')[0],
      direction, symbol, entry, sl, tp, order_type: orderType,
      ...(margin !== undefined ? { margin } : {}),
      ...(b.paper_only === true ? { paper_only: true } : {}),
      // Where a paper-only ticket's levels came from. Forwarded only beside
      // the paper-only mark, and only as the one word the bot reads, so the
      // ordinary ticket never carries it.
      ...(b.paper_only === true && b.levels_from === 'deepscan' ? { levels_from: 'deepscan' } : {}),
    });
    return gateway.relay(res, r);
  } catch (err) {
    console.error('Trade propose proxy error:', err.stack || err.message);
    return res.status(502).json({ error: 'Trading unavailable' });
  }
});

// POST /api/trade/stage  body: { draft_id }
// Levels stay on the bot. A client that also sends prices is ignored.
router.post('/stage', tradeLimit, async (req, res) => {
  try {
    if (!gateway.isConfigured()) {
      return res.status(503).json({ error: 'Web trading not configured' });
    }
    const draftId = String((req.body || {}).draft_id || '').trim();
    if (!TRADE_ID_RE.test(draftId)) return res.status(400).json({ error: 'Invalid draft_id' });
    const ident = await resolveBotIdentity(req);
    secLog('WEB_TRADE_STAGE', req, `draft_id=${draftId}`);
    const r = await gateway.postGateway('/trade/stage', {
      telegram_id: ident.id,
      name: String(ident.email || '').split('@')[0],
      draft_id: draftId,
    });
    return gateway.relay(res, r);
  } catch (err) {
    console.error('Trade stage proxy error:', err.stack || err.message);
    return res.status(502).json({ error: 'Trading unavailable' });
  }
});

// POST /api/trade/confirm  body: { trade_id }
router.post('/confirm', tradeLimit, async (req, res) => {
  try {
    if (!gateway.isConfigured()) {
      return res.status(503).json({ error: 'Web trading not configured' });
    }
    const tradeId = String((req.body || {}).trade_id || '').trim();
    if (!TRADE_ID_RE.test(tradeId)) return res.status(400).json({ error: 'Invalid trade_id' });
    const ident = await resolveBotIdentity(req);
    // 2FA step-up: a confirm is a real-money move only when the identity is
    // actually LIVE-capable — and that is decided by the BOT (operator allowlist
    // + /live for linked users, or the fail-closed web-live gate for web-only
    // ids), NOT the web-side user_controls.live_enabled mirror. That mirror is
    // written only for web-originated control changes, so it is empty for a user
    // who enabled live in Telegram AND for every web-only live user — keying the
    // step-up off it let those live confirms skip 2FA. Ask the gateway for the
    // authoritative capability (the same _trade_mode the confirm itself uses) and
    // require a fresh code. Paper confirms stay frictionless (important for the
    // one-tap paper flow).
    //
    // THE PROBE RUNS FOR EVERY ACCOUNT, enrolled or not. It used to sit inside
    // `if (urow.totp_enabled)`, so an account that never enrolled skipped the
    // probe and the step-up alike and its live confirm went out with no second
    // factor at all. Owner rule since 8 Dec 2026: ordinary users paper trade,
    // admins may trade live, and a live confirm is a real-money move.
    const [urows] = await pool.execute(
      `SELECT totp_enabled, totp_secret FROM users WHERE id = ?`, [req.user.user_id]);
    const urow = urows[0] || {};
    // PAPER ONLY ON THE PROBE'S OWN EXPLICIT WORD. The comment on this line
    // used to promise that "a gateway hiccup requires the code" while the
    // expression below it read `lm.status === 200 && ... live_allowed` as the
    // condition for LIVE — so every hiccup that answered at all (a 429 from
    // the gateway's own limiter, a 503, a 500 with a JSON body, a 200 that
    // carried no `live_allowed`) came out NOT live-capable and the live
    // confirm skipped the code. Only a thrown fetch kept the promise. The one
    // answer that may skip the step-up is a 200 saying `live_allowed: false`;
    // an answer nobody could read is not evidence the account is paper.
    let liveCapable = true;
    try {
      const lm = await gateway.getGateway(
        `/trade/live_mode?telegram_id=${encodeURIComponent(ident.id)}`, 8000);
      liveCapable = !(lm && lm.status === 200 && lm.data && lm.data.live_allowed === false);
    } catch (_) { /* keep liveCapable = true: no answer requires the code */ }
    if (liveCapable) {
      if (!urow.totp_enabled) {
        // Nothing to step up WITH, so refuse before anything is forwarded. A
        // 403 with its own code, never the 401 `two_factor_required`, which
        // `postWithStepUp` (public/js/app.js) turns into a code prompt that
        // no code could answer.
        secLog('WEB_TRADE_CONFIRM_2FA_NOT_ENROLLED', req, `trade_id=${tradeId}`);
        return res.status(403).json({
          error: 'two_factor_enrollment_required',
          detail: 'Needs your OK: enroll two-factor authentication in your account '
            + 'security settings before confirming a live trade.',
        });
      }
      const blk = await stepUpBlock(urow.totp_enabled, urow.totp_secret,
        (req.body || {}).totp_code,
        'Enter your 6-digit authenticator code to confirm a live trade.',
        uidKey(req.user.user_id));
      if (blk) { secLog('WEB_TRADE_CONFIRM_2FA', req, `trade_id=${tradeId}`); return res.status(blk.status).json(blk.body); }
    }
    // RC-2026-025: the step-up above read THIS account's factors; the confirm
    // below is performed as `ident.id`. Same subject or refuse.
    const mism = await foreignIdentityBlock(ident.id, req.user.user_id);
    if (mism) { secLog('WEB_TRADE_IDENTITY_MISMATCH', req, `trade_id=${tradeId}`); return res.status(mism.status).json(mism.body); }
    secLog('WEB_TRADE_CONFIRM', req, `trade_id=${tradeId}`);
    const r = await gateway.postGateway('/trade/confirm', {
      telegram_id: ident.id, trade_id: tradeId,
    }, 30000);
    return gateway.relay(res, r);
  } catch (err) {
    console.error('Trade confirm proxy error:', err.stack || err.message);
    return res.status(502).json({ error: 'Trading unavailable' });
  }
});

// POST /api/trade/copilot  body: { direction, symbol, entry, sl, tp, margin?, order_type? }
// A read-only deterministic second opinion on a proposed trade — advice only.
router.post('/copilot', tradeLimit, async (req, res) => {
  try {
    if (!gateway.isConfigured()) {
      return res.status(503).json({ error: 'Web trading not configured' });
    }
    const b = req.body || {};
    const ident = await resolveBotIdentity(req);
    const r = await gateway.postGateway('/trade/copilot', {
      telegram_id: ident.id,
      direction: String(b.direction || '').toUpperCase(),
      symbol: String(b.symbol || '').toUpperCase(),
      entry: b.entry, sl: b.sl, tp: b.tp, margin: b.margin,
      // The ticket's order type decides the entry leg's fee, so it decides
      // the ratio the review nets out. Dropped here, every review priced a
      // market ticket as a resting limit. Normalised as /propose does.
      order_type: String(b.order_type || 'limit').trim().toLowerCase() === 'market' ? 'market' : 'limit',
    }, 12000);
    return gateway.relay(res, r);
  } catch (err) {
    console.error('Trade copilot proxy error:', err.stack || err.message);
    return res.status(502).json({ error: 'Co-pilot unavailable' });
  }
});

// POST /api/trade/cancel  body: { trade_id }
router.post('/cancel', tradeLimit, async (req, res) => {
  try {
    if (!gateway.isConfigured()) {
      return res.status(503).json({ error: 'Web trading not configured' });
    }
    const tradeId = String((req.body || {}).trade_id || '').trim();
    if (!TRADE_ID_RE.test(tradeId)) return res.status(400).json({ error: 'Invalid trade_id' });
    const ident = await resolveBotIdentity(req);
    secLog('WEB_TRADE_CANCEL', req, `trade_id=${tradeId}`);
    const r = await gateway.postGateway('/trade/cancel', {
      telegram_id: ident.id, trade_id: tradeId,
    });
    return gateway.relay(res, r);
  } catch (err) {
    console.error('Trade cancel proxy error:', err.stack || err.message);
    return res.status(502).json({ error: 'Trading unavailable' });
  }
});

// ── The caller's own paper book: its drawdown lock, and the way out ─────────
//
// Both routes act on ONE identity: the one `resolveBotIdentity` builds from
// this session (the linked Telegram id, else `web:<user_id>`). Nothing in the
// query or the body names a book, so no request reaches another person's.
// The bot scopes the action to that identity's PRACTICE book and practice
// breaker; nothing live is read or written (bot/core/practice_reset.py).

const paperResetLimit = rateLimit({ name: 'webtrade.paper_reset', windowMs: 60000, max: 5, key: userKey });

// GET /api/trade/paper-book — open positions, balance, the drawdown mark and
// whether the paper drawdown gate is refusing. A book the bot could not read
// is an error here (502), never a flat or an unlocked book.
router.get('/paper-book', async (req, res) => {
  try {
    if (!gateway.isConfigured()) {
      return res.status(503).json({ error: 'Web trading not configured' });
    }
    const ident = await resolveBotIdentity(req);
    const r = await gateway.getGateway(
      `/paper/book?telegram_id=${encodeURIComponent(ident.id)}`, 8000);
    return gateway.relay(res, r);
  } catch (err) {
    console.error('Paper book proxy error:', err.stack || err.message);
    return res.status(502).json({ error: 'Paper book unavailable' });
  }
});

// POST /api/trade/paper-reset — re-baseline the caller's own FLAT paper book
// (the drawdown mark moves to the current paper balance; the balance and the
// history are kept). The body is not read.
router.post('/paper-reset', paperResetLimit, async (req, res) => {
  try {
    if (!gateway.isConfigured()) {
      return res.status(503).json({ error: 'Web trading not configured' });
    }
    const ident = await resolveBotIdentity(req);
    // Same subject or refuse, as on the confirm: the action is performed as
    // `ident.id`, which must be this account's own identity.
    const mism = await foreignIdentityBlock(ident.id, req.user.user_id);
    if (mism) { secLog('WEB_PAPER_RESET_IDENTITY_MISMATCH', req); return res.status(mism.status).json(mism.body); }
    secLog('WEB_PAPER_RESET', req);
    const r = await gateway.postGateway('/paper/reset', { telegram_id: ident.id }, 12000);
    return gateway.relay(res, r);
  } catch (err) {
    console.error('Paper reset proxy error:', err.stack || err.message);
    return res.status(502).json({ error: 'Paper book unavailable' });
  }
});

module.exports = router;

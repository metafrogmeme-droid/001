'use strict';
/**
 * GET /api/call/:key — Provable Calls verify feed (public).
 *
 * Serves the sealed receipt for one signal: the seal (sha256 hex), the
 * canonical decision-time payload EXACTLY as sealed, when it was sealed,
 * the row's CURRENT decision-time values (so the client can surface any
 * drift — there should never be any), and the outcome. The client
 * re-derives sha256(seal_payload) with WebCrypto and compares — the server
 * is never trusted to say "verified".
 *
 * A LIVE CALL IS A MEMBER'S. While an engine signal is unresolved, a visitor
 * gets the seal, its time and its anchor, and not the payload or the
 * decision-time values: the seal commits now, the payload is
 * revealed when the call resolves, and the check above still runs then
 * (lib/signal_access.js). The answer depends on the viewer, so no shared
 * cache may keep it.
 */

const express = require('express');
const { pool } = require('../db');
const { anchorFor } = require('../lib/seal_roots');
const { signedIn, signalResolved, receiptFor, viewerCacheControl } = require('../lib/signal_access');
const { rateLimit, ipKey } = require('../lib/rate_limit');

// Identifies, never refuses. Lazy, as routes/sync.js requires it.
const optionalAuth = (req, res, next) => require('../auth').optionalAuth(req, res, next);

const router = express.Router();

// v3: the receipt's place in its day's Merkle root — null while the seal's
// UTC day is still open (never an early commitment), fail-open on errors.
async function anchorOf(seal, sealedAt) {
  try { return await anchorFor(seal, sealedAt); } catch (e) { return null; }
}

const KEY_RE = /^[A-Za-z0-9:_.\-]{4,128}$/;

const round2 = (n) => Math.round((Number(n) || 0) * 100) / 100;

// Arena receipt (Provable Calls v2): open position first, then closed trade.
// §4: this is a PUBLIC feed — percent return on margin only; margin and pnl
// (virtual dollars) never leave the row.
async function findArena(key) {
  const [open] = await pool.execute(
    'SELECT symbol, direction, entry, leverage, tp, sl, trade_key, seal, seal_payload, sealed_at, opened_at FROM arena_positions WHERE trade_key = ?', [key]);
  if (open[0] && open[0].seal) return { row: open[0], closed: false };
  const [done] = await pool.execute(
    'SELECT symbol, direction, entry, exit_price, margin, leverage, pnl, reason, trade_key, seal, seal_payload, sealed_at, opened_at, closed_at FROM arena_trades WHERE trade_key = ?', [key]);
  if (done[0] && done[0].seal) return { row: done[0], closed: true };
  return null;
}

/**
 * The one lookup both the public route and the MCP verify_call tool share:
 * → { code: 200, body } | { code: 400|404, body: { error } }
 */
async function lookupCall(key, viewer = {}) {
  {
    if (!KEY_RE.test(key)) return { code: 400, body: { error: 'Invalid call id' } };
    // A PRE-SIGNATURE scan receipt. Unlike every other receipt here, the thing
    // it commits to is not ours — it is a hash of calldata or text the caller
    // sent and we never kept. So there is no "current" row to compare against
    // and no drift check to run: the payload IS the record, and a holder of
    // the original input is the only party who can tie it to a transaction.
    if (key.startsWith('sc_')) {
      const row = await require('../lib/scan_seal').byKey(key);
      if (!row) {
        return { code: 404, body: { error: 'No sealed scan with that id. Receipts exist only for scans run with an Arena key and Claw Guard checks run signed in — an anonymous scan stores nothing, by design, and neither does an anonymous check.' } };
      }
      let p = null;
      try { p = JSON.parse(row.seal_payload); } catch (e) { p = null; }
      return { code: 200, body: {
        kind: p && p.kind === 'rwa_precheck' ? 'rwa_precheck' : 'presign_scan',
        scan_key: row.scan_key,
        tool: row.tool,
        agent_slug: row.agent_slug,
        sealed_at: row.sealed_at,
        seal: row.seal,
        seal_payload: row.seal_payload,
        // Lifted out of the payload so a reader does not have to parse it to
        // reach the two facts that decide how much this receipt is worth.
        deterministic: p ? !!p.deterministic : null,
        unknown: p && 'unknown' in p ? p.unknown : null,
        proves: p && p.kind === 'rwa_precheck'
          ? 'what the RWA pre-check SAID about a tokenized-asset contract: the flags it raised and the block it read. It is an automated pre-check, not an audit, and it does not prove the asset is sound.'
          : p && p.kind === 'presign_verdict'
          // A Guard verdict (v10) reads a simulation of ONE block's state, so
          // it is never "reproducible": the same request later can do
          // something else, and the payload names the block it read.
          ? 'what Claw Guard SAID before signing: its level, each reason and the block its simulation read. It is a reading, so it does not prove the verdict was right.'
          : p && p.deterministic
            ? 'what this calldata MEANS — a decode is reproducible, so anyone holding the original bytes can re-run it and get these same actions.'
            : 'what this scan SAID at this time. It is a heuristic, so it does not prove the verdict was right.',
        does_not_prove: p && p.kind === 'rwa_precheck'
          ? 'that the asset is sound or suitable. This is an automated pre-check. It does not issue, rate, recommend or promote any asset.'
          : 'that the transaction was ever signed, or that acting on this was without risk. A flag is not a verdict and a clean result is not a guarantee.',
        // The input was never stored. Said here rather than left to be noticed.
        input_note: 'The scanned bytes were never stored — the payload commits to their sha256. Whoever holds the original can prove this receipt is about it; nobody else can learn what it was.',
        verify: 'sha256 over the UTF-8 bytes of seal_payload, verbatim, is `seal`. The seal is a leaf in that day\'s Merkle root — see /api/roots.',
      } };
    }
    // The Daily Duel's receipts (lib/duel_receipts.js), addressed by seal: the
    // round, the call, the settlement and, since v9, a review.
    if (/^(round|duel|settle|review):/.test(key)) {
      // A signed-in player who has called the round opens its payload now;
      // everyone else when the round's day ends.
      const found = await require('../lib/duel_receipts').lookupDuel(key, { userId: viewer.userId || null });
      if (found) return found;
    }
    // A v2.1 flip (Provable Calls v12, lib/v21_receipts.js), shaped for the
    // viewer there: the side and the levels are a signed-in member's. A v2.1
    // day without a call (v13) is everyone's.
    if (key.startsWith('v21:') || key.startsWith('nocall:')) {
      return require('../lib/v21_receipts').lookupReceipt(key, { member: Boolean(viewer.userId) });
    }
    // A Memeclaw launch (Provable Calls v8, lib/memeclaw_receipts.js).
    if (key.startsWith('launch:')) {
      const found = await require('../lib/memeclaw_receipts').lookupLaunch(key);
      if (found) return found;
      return { code: 400, body: { error: 'Invalid launch receipt id' } };
    }
    if (key.startsWith('arena:')) {
      const found = await findArena(key);
      if (!found) {
        return { code: 404, body: { error: 'No sealed trade with that id — receipts exist for paper trades opened after Provable Calls v2 shipped.' } };
      }
      const t = found.row;
      // Closed-trade rows carry no tp/sl columns — omit those keys entirely
      // so the client's drift check only compares what the live row still
      // holds (a null here would read as a false rewrite).
      const current = {
        trade_key: t.trade_key, symbol: t.symbol, direction: t.direction,
        entry: Number(t.entry) || 0,
        leverage: Number(t.leverage) || 0,
        opened_at: t.opened_at,
      };
      if (!found.closed) {
        current.tp = t.tp == null ? null : Number(t.tp);
        current.sl = t.sl == null ? null : Number(t.sl);
      }
      return { code: 200, body: {
        kind: 'arena_trade',
        seal: t.seal,
        seal_payload: t.seal_payload,
        sealed_at: t.sealed_at,
        anchor: await anchorOf(t.seal, t.sealed_at),
        current,
        outcome: found.closed
          ? { status: 'CLOSED', reason: t.reason,
              exit_price: Number(t.exit_price) || 0,
              pct: Number(t.margin) > 0 ? round2((Number(t.pnl) / Number(t.margin)) * 100) : 0,
              closed_at: t.closed_at }
          : { status: 'OPEN' },
      } };
    }
    const [rows] = await pool.execute(
      'SELECT signal_key, symbol, direction, confidence, pattern, regime, entry_price, stop_loss, take_profit, thesis, status, pnl, created_at, resolved_at, seal, seal_payload, sealed_at FROM signals WHERE signal_key = ?',
      [key]);
    const s = rows[0];
    if (!s || !s.seal) {
      return { code: 404, body: { error: 'No sealed call with that id — receipts exist for calls made after Provable Calls shipped.' } };
    }
    return { code: 200, body: {
      kind: 'signal',
      seal: s.seal,
      seal_payload: s.seal_payload,
      sealed_at: s.sealed_at,
      anchor: await anchorOf(s.seal, s.sealed_at),
      current: {
        signal_key: s.signal_key, symbol: s.symbol, direction: s.direction,
        entry_price: Number(s.entry_price) || 0,
        stop_loss: Number(s.stop_loss) || 0,
        take_profit: Number(s.take_profit) || 0,
        confidence: Number(s.confidence) || 0,
        pattern: s.pattern || null, regime: s.regime || null,
        // Sealed as of kind v4, so it belongs in the drift comparison like any
        // other decision-time value. Older receipts carry no thesis in their
        // payload; the client skips fields the payload does not contain rather
        // than reporting every historical call as altered.
        thesis: s.thesis || null,
        created_at: s.created_at,
      },
      // §4: this receipt is PUBLIC. A signal's `pnl` is now written by the
      // bot's outcome walk (bot/core/signal_outcomes.py) as the R its levels
      // realized, never dollars; the receipt still carries the WORD and the
      // time, which is what an outcome is to a sealed call.
      //
      // The receipt's job is to prove WHAT was called and WHEN, sealed before
      // the outcome existed. status and resolved_at carry that. A signal row
      // has entry_price but no exit, so there is no honest percentage to put
      // here either — omit, never invent.
      //
      // `resolved` is a boolean about the row (a terminal word, or an outcome
      // read), never the outcome's amount: the reading that decides whether
      // a visitor may see the call (lib/signal_access.js::signalResolved).
      outcome: { status: s.status, resolved_at: s.resolved_at, resolved: signalResolved(s) },
    } };
  }
}

// The newest sealed call, for the landing page's live receipt.
//
// REGISTERED BEFORE `/:key` ON PURPOSE. `KEY_RE` happily matches the literal
// string "latest", so with the routes the other way round this endpoint would
// be swallowed by the lookup and answer 404 "no sealed call with that id" —
// which reads as "we have no receipts" rather than "you hit the wrong route".
//
// It exists rather than having the page scan /api/signals for the newest row
// carrying a seal, for two reasons. The landing page is the highest-traffic
// surface here, so one cached row beats a twenty-row scan per view; and
// "newest row" is NOT "newest sealed row" — calls predating Provable Calls
// have seal IS NULL, so a client-side scan that took signals[0] would show a
// receipt-shaped card with no receipt in it.
const LATEST_CACHE_MS = 20000;
let latestCache = { at: 0, body: null };

router.get('/latest', optionalAuth, async (req, res) => {
  try {
    // The cache holds the whole receipt; each viewer is shaped from it.
    if (latestCache.body && Date.now() - latestCache.at < LATEST_CACHE_MS) {
      viewerCacheControl(res, 15);
      return res.json(receiptFor(signedIn(req), latestCache.body));
    }
    const [rows] = await pool.execute(
      'SELECT signal_key FROM signals WHERE seal IS NOT NULL ORDER BY created_at DESC LIMIT 1');
    if (!rows[0] || !rows[0].signal_key) {
      // A real, measured absence: the table is readable and holds no sealed
      // call. Distinct from the 503 below, which means we could not look.
      return res.status(404).json({
        error: 'No sealed call yet',
        detail: 'Receipts exist for calls made after Provable Calls shipped.',
      });
    }
    const r = await lookupCall(String(rows[0].signal_key));
    if (r.code !== 200) {
      // The index said there is one and the lookup disagreed. Do not paper
      // over that with an empty receipt — a half-read receipt on the front
      // door is worse than no receipt at all.
      return res.status(503).json({ error: 'Verify feed unavailable' });
    }
    latestCache = { at: Date.now(), body: r.body };
    viewerCacheControl(res, 15);
    return res.json(receiptFor(signedIn(req), r.body));
  } catch (err) {
    console.error('Latest call error:', err.stack || err.message);
    // 503, never an empty 200. A landing widget that received {} would have
    // to guess, and the damaging guess is "there are no calls".
    return res.status(503).json({ error: 'Verify feed unavailable' });
  }
});

router.get('/:key', optionalAuth, async (req, res) => {
  try {
    const r = await lookupCall(String(req.params.key || ''), { userId: req.user && req.user.user_id ? req.user.user_id : null });
    if (r.code !== 200) return res.status(r.code).json(r.body);
    viewerCacheControl(res, 15);
    res.status(200).json(receiptFor(signedIn(req), r.body));
  } catch (err) {
    console.error('Call verify error:', err.stack || err.message);
    res.status(500).json({ error: 'Verify feed unavailable' });
  }
});

// GET /:key/bundle — the receipt's proof bundle (lib/proof_bundle.js,
// rcproof/1): the receipt this viewer is served, its Merkle path, every
// chain its day is anchored on and the Bitcoin proof file, in one document a
// third party can check without asking this server again. Facts, never a
// verdict: GET /api/verify/:key is this server's verdict, kept apart.
router.get('/:key/bundle', optionalAuth, async (req, res) => {
  try {
    const key = String(req.params.key || '');
    const r = await lookupCall(key, { userId: req.user && req.user.user_id ? req.user.user_id : null });
    if (r.code !== 200) return res.status(r.code).json(r.body);
    const receipt = receiptFor(signedIn(req), r.body);
    const day = receipt && receipt.anchor && receipt.anchor.day;
    let otsRow = null;
    let otsUnread = false;
    if (day) {
      try { otsRow = await require('../lib/root_ots').rowFor(day); } catch (e) { otsUnread = true; }
    }
    const bundle = require('../lib/proof_bundle').bundleOf(key, receipt, { otsRow, otsUnread });
    viewerCacheControl(res, 60);
    res.set('Content-Disposition', `attachment; filename="rcproof-${key.replace(/[^A-Za-z0-9_.-]/g, '_').slice(0, 80)}.json"`);
    res.status(200).json(bundle);
  } catch (err) {
    console.error('Proof bundle error:', err.name || 'Error');
    res.status(500).json({ error: 'Proof bundle unavailable' });
  }
});

// GET /:key/qr — the QR code a receipt card carries (public/js/receipt-card.js):
// this receipt's page on the public origin lib/public_origin.js answers, as a
// module matrix the page draws (lib/receipt_qr.js). It reads no receipt: the
// page asks only after it has one, and a QR for a key that names nothing opens
// a page that says so. The origin may come from the request when none is
// configured, so no shared cache keeps the answer.
router.get('/:key/qr', optionalAuth, rateLimit({ name: 'call.qr', windowMs: 60000, max: 30, key: ipKey }), (req, res) => {
  res.setHeader('Cache-Control', 'no-store');
  const key = String(req.params.key || '');
  if (!KEY_RE.test(key)) return res.status(400).json({ error: 'Invalid call id' });
  const po = require('../lib/public_origin').resolve(req);
  if (po.error) return res.status(503).json({ error: 'no_public_origin' });
  try {
    return res.json(require('../lib/receipt_qr').qrFor(po.origin, key));
  } catch (err) {
    console.error('Receipt QR error:', err.name || 'Error');
    return res.status(500).json({ error: 'QR unavailable', exception: err.name || 'Error' });
  }
});

module.exports = router;
module.exports.lookupCall = lookupCall;

/**
 * RUNECLAW Guardian — read-only API.
 *
 * The safety, control, evidence, and recovery layer for autonomous crypto
 * capital. The first module exposed here is the Agent Flight Recorder: a
 * provenance-complete, tamper-evident record of every trading decision.
 *
 * The authoritative ledger is a SHA-256 hash-chained, Ed25519-attested
 * append-only log held bot-side (logs/audit_chain.jsonl). The engine runs the
 * cryptographic verify() (it holds the file and the exact canonical hashing) and
 * pushes recent joined DECISION↔OUTCOME records plus the verification result via
 * /api/bot/sync/flight. This route is a read-only mirror of that.
 *
 * DOLLAR FIGURES ARE AUTHENTICATED; THE RECORD IS NOT.
 *
 * public_flight.js says, in its own header: "The authed /api/guardian/flight
 * keeps the full (dollar-carrying) record." That sentence described a boundary
 * that did not exist. This router never applied authMiddleware — its two
 * siblings, guardian_readiness.js and guardian_review.js, both do — so an
 * anonymous GET returned records straight from `outcome_event_payload`,
 * including `pnl_usd`, `entry_price` and `exit_price`, plus any `*_usd` field
 * inside `idea`/`risk`. sanitizeRecord() existed, worked, and was applied only
 * on the public route; the endpoint documented as the authed one was the
 * unauthenticated way around it.
 *
 * The endpoint stays reachable anonymously, because it must: dashboard.js
 * fetches both /flight and /incidents with `auth: false`. What changes is WHAT
 * an anonymous caller gets — the same §4-safe, percent/ratio-only view the
 * public route serves. The OPERATOR still gets the dollars; a signed-in caller
 * who is not the operator gets the public view too, because registration is
 * open and the chain is engine-wide -- every account's sealed sizes and
 * outcomes are on it (`lib/operator_view.js`).
 */

const express = require('express');
const { optionalAuth } = require('../auth');
const { getLatestFlight } = require('./sync');
const { inspectWindow, sanitizeRecord } = require('../lib/flight');
const { isOperator } = require('../lib/operator_view');
const { signedIn, flightRecordFor, viewerCacheControl } = require('../lib/signal_access');

const router = express.Router();
// Identifies, never refuses — see optionalAuth in auth.js.
router.use(optionalAuth);

/**
 * Redact for everyone but the OPERATOR. One helper, used by every handler in
 * this file, so a new endpoint here cannot forget it in the way this whole
 * router did.
 *
 * It used to redact for ANONYMOUS callers only, so any free signup read every
 * sealed record in dollars -- and the chain is engine-wide: the engine seals
 * `size_usd` for every confirm and the OUTCOME `pnl_usd` for every live close,
 * per-user accounts included. Signed in is not the operator
 * (`lib/operator_view.js`).
 */
const publicSafe = (operator, value) => (operator === true ? value : sanitizeRecord(value));
// A decision whose trade is still live is a member's (lib/signal_access.js):
// the operator's dollars are one question, the engine's live call another.
const forViewer = (req, operator, rec) => flightRecordFor(signedIn(req), publicSafe(operator, rec));

/** What a redacted view says about itself. True for an anonymous caller and a
 * signed-in one alike, so it names no door neither of them can open. */
const WITHHELD = 'Public view — percent/ratio only, no dollar amounts. Dollar '
  + 'figures are shown to the operator only.';

/**
 * GET /api/guardian/flight?limit=50
 * Returns the recent flight records + the engine-verified chain status.
 */
router.get('/flight', async (req, res) => {
  // The answer depends on who asks (the operator's figures, a member's live
  // calls), and it set no cache header at all: a shared cache keyed on the
  // URL could have handed the operator's records to the next visitor.
  viewerCacheControl(res, 0);
  try {
    const flight = await getLatestFlight();
    if (!flight || !Array.isArray(flight.records)) {
      // "No decisions recorded yet" is a MEASUREMENT — it says the recorder ran
      // and sealed nothing. getLatestFlight swallows a failed read and returns
      // the same null as an empty cache, so an unreachable database published
      // that sentence about the tamper-evident chain, on the page an operator
      // opens to check whether the evidence is intact. 503 rather than a 200
      // with a softer note: this endpoint has one source, so the panel must
      // paint an error state (CLAUDE.md's "guard" strategy), not an empty one.
      // A code, not a sentence, in `error`: a codeless 503 is what the panel
      // model reads as "this site is not connected to the trading bot".
      if (getLatestFlight.lastReadFailed) {
        return res.status(503).json({
          error: 'flight_record_unavailable',
          note: 'The decision record could not be read — this is not the same as '
            + 'an empty record. Nothing here is a statement about what the agent did.',
        });
      }
      return res.json({
        records: [], chain: null, guardian_status: (flight && flight.guardian_status) || null,
        window: null, updated_at: (flight && flight.updated_at) || null,
        note: 'No decisions recorded yet.',
      });
    }
    let limit = parseInt(req.query.limit, 10);
    if (!Number.isFinite(limit) || limit < 1) limit = 50;
    limit = Math.min(limit, 200);
    const records = flight.records.slice(0, limit);
    const operator = await isOperator(req);
    res.json({
      records: records.map((r) => forViewer(req, operator, r)),
      chain: flight.chain || {},
      policy: publicSafe(operator, flight.policy || null),
      guardian_status: flight.guardian_status || null,
      // The window check runs over the UNREDACTED records: it verifies hash
      // chaining and sequence, which the scrubber does not touch, and deriving
      // it from the redacted copy would only make it weaker.
      window: inspectWindow(records),
      updated_at: flight.updated_at || null,
      disclosure: operator ? undefined : WITHHELD,
    });
  } catch (err) {
    console.error('Guardian flight error:', err.stack || err.message);
    res.status(500).json({ error: 'Failed to read flight records' });
  }
});

/**
 * GET /api/guardian/flight/:decisionId
 * Returns one full decision record (with its outcome) by decision id.
 */
router.get('/flight/:decisionId', async (req, res) => {
  viewerCacheControl(res, 0);
  try {
    const flight = await getLatestFlight();
    const records = (flight && Array.isArray(flight.records)) ? flight.records : [];
    const rec = records.find((r) => r && r.decision_id === req.params.decisionId);
    if (!rec) return res.status(404).json({ error: 'Decision not found in recent window' });
    const operator = await isOperator(req);
    res.json({
      record: forViewer(req, operator, rec),
      chain: (flight && flight.chain) || {},
      disclosure: operator ? undefined : WITHHELD,
    });
  } catch (err) {
    console.error('Guardian flight-by-id error:', err.stack || err.message);
    res.status(500).json({ error: 'Failed to read decision' });
  }
});

/**
 * GET /api/guardian/incidents?limit=40
 * The safety-engine incident ledger — blocks (firewall / risk-gate rejection /
 * auth-denied / self-critique halt / intent-policy deny) and recoveries (escape
 * plans), plus twin/sentinel flags — mirrored read-only from the sealed chain.
 * Falls back to deriving blocks from REJECTED flight records for older bots that
 * don't yet send an `incidents` array. Percent/flags only, no dollar amounts.
 */
router.get('/incidents', async (req, res) => {
  viewerCacheControl(res, 0);
  try {
    const flight = await getLatestFlight();
    // The same three states as /flight above, for the same reason: a
    // flight_cache row nobody could read answered 200 with counts of zero
    // and "the controls have had nothing to stop or recover" — an all-clear
    // about the safety ledger manufactured from a failed read. This is the
    // reading the EXISTING incidents panel (renderGuardian) takes on its own,
    // with no flight sibling to throw first; the decision log sequences its
    // two reads, so for it the flight read fails first and this branch is
    // reached only by a transport failure of this request itself.
    if (!flight && getLatestFlight.lastReadFailed) {
      return res.status(503).json({
        error: 'incident_record_unavailable',
        note: 'The incident record could not be read — this is not the same as '
          + 'an empty record. Nothing here is a statement about what the controls did.',
      });
    }
    let limit = parseInt(req.query.limit, 10);
    if (!Number.isFinite(limit) || limit < 1) limit = 40;
    limit = Math.min(limit, 100);

    let incidents = (flight && Array.isArray(flight.incidents)) ? flight.incidents : null;
    let derived = false;
    if (!incidents) {
      // Fallback: surface rejected decisions as block incidents.
      const recs = (flight && Array.isArray(flight.records)) ? flight.records : [];
      incidents = recs
        .filter((r) => r && String(r.outcome || '').startsWith('REJECTED'))
        .map((r) => ({
          id: (r.chain && r.chain.entry_hash) || r.decision_id || '',
          ts: r.timestamp || '',
          kind: 'block', category: 'Risk-gate rejection', severity: 'high',
          symbol: r.symbol || '',
          detail: (r.risk && (r.risk.reason
            || (Array.isArray(r.risk.checks_failed) && r.risk.checks_failed[0]))) || 'rejected',
          chain: r.chain || null,
        }));
      derived = true;
    }
    incidents = incidents.slice(0, limit);
    const tally = { block: 0, recovery: 0, flag: 0 };
    for (const i of incidents) { if (i && tally[i.kind] !== undefined) tally[i.kind]++; }
    const operator = await isOperator(req);

    res.json({
      read_only: true,
      // The header of this endpoint already promised "Percent/flags only, no
      // dollar amounts" and nothing enforced it. `flight.incidents` arrives
      // unscrubbed from the bot, and the derived fallback copies `risk.reason`
      // and `checks_failed[0]` verbatim — risk reasons routinely name a dollar
      // cap. The promise is now kept by the scrubber rather than by intent.
      incidents: incidents.map((i) => publicSafe(operator, i)),
      counts: tally,
      derived,                          // true = fallback (rejections only)
      guardian_status: (flight && flight.guardian_status) || null,
      updated_at: (flight && flight.updated_at) || null,
      note: incidents.length ? undefined
        : 'No incidents recorded — the controls have had nothing to stop or recover.',
    });
  } catch (err) {
    console.error('Guardian incidents error:', err.stack || err.message);
    res.status(500).json({ error: 'Failed to read incidents' });
  }
});

module.exports = router;

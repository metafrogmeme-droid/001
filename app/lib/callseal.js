'use strict';
/**
 * Provable Calls — pre-commitment receipts for engine signals.
 *
 * A call is SEALED the moment it reaches the platform: a canonical JSON
 * payload of the DECISION-TIME facts (never outcome fields) is hashed with
 * SHA-256, and both payload and hash are stored beside the signal. Outcomes
 * attach to the SAME row later without touching the seal, so:
 *
 *   sha256(seal_payload) === seal            → the receipt is intact
 *   seal_payload fields === displayed fields → nothing was rewritten
 *
 * Anyone re-derives the hash in their browser on /call/:key — no backdated
 * calls, no deleted losers, no cherry-picking. "Don't trust the screenshot.
 * Verify the call."
 *
 * v1 honesty (stated on the verify page too): the seal proves internal
 * consistency and is broadcast at decision time (feed/SSE), so copies leave
 * the platform immediately; third-party timestamping (daily on-chain root
 * anchoring) is the planned v2.
 */

const crypto = require('crypto');
const { levelOf: confidenceLevel } = require('./duel_confidence');

/**
 * Canonical decision-time payload. Key insertion order IS the canonical
 * contract (v:1) — clients hash the served string verbatim, so there is no
 * re-canonicalization to drift.
 */
function canonicalPayload(s) {
  return JSON.stringify({
    v: 1,
    signal_key: String(s.signal_key),
    symbol: String(s.symbol),
    direction: String(s.direction),
    entry_price: Number(s.entry_price) || 0,
    stop_loss: Number(s.stop_loss) || 0,
    take_profit: Number(s.take_profit) || 0,
    confidence: Number(s.confidence) || 0,
    pattern: s.pattern ? String(s.pattern) : null,
    regime: s.regime ? String(s.regime) : null,
    created_at: new Date(s.created_at || Date.now()).toISOString(),
  });
}

function sealOf(payload) {
  return crypto.createHash('sha256').update(payload, 'utf8').digest('hex');
}

/**
 * A number, or null when there isn't one.
 *
 * v1 uses `Number(x) || 0`, which seals an unreadable confidence as a
 * measured zero — the shape CLAUDE.md's table names, sitting in the canonical
 * contract itself. It cannot be fixed there: the payload string IS the thing
 * every historical seal was computed over, so changing a single byte of v1
 * invalidates every receipt ever issued. A new kind is the only place the fix
 * can go, and this is it.
 */
function numOrNull(x) {
  if (x === null || x === undefined || x === '') return null;
  const n = Number(x);
  return Number.isFinite(n) ? n : null;
}

/**
 * v4 — a signal call WITH ITS REASONING SEALED.
 *
 * `v` in this file is a KIND discriminator, not a version counter: 1 is the
 * original signal call, 2 arena_trade, 3 duel_pick. So this is 4, and the
 * `kind` field spells it out rather than leaving 1 and 4 to be told apart by
 * their key sets.
 *
 * WHY THE REASONING BELONGS INSIDE THE HASH. `thesis` has been transmitted at
 * decision time and stored since the stream existed — `website_sync.py` sends
 * it in the same POST that gets sealed — and it is published by
 * `lib/public_signal.js`, `routes/signals.js` and `routes/copy.js`. It was
 * never sealed. In practice it is immutable (the sync's ON DUPLICATE KEY
 * touches only status, pnl and resolved_at), but nothing PROVED that to a
 * reader: an edit to the row would have been undetectable, and an unverifiable
 * narrative published beside an unforgeable receipt is exactly what this
 * product exists to make impossible. "Every call is hashed before the market
 * moves" was true of the numbers and not of the reason for them.
 *
 * Inline rather than a digest. A digest would need the reasoning served as a
 * second artifact and hashed by the client to compare — one more moving part,
 * and one more thing that can go missing. A thesis is a sentence; inline means
 * the client verifies it VERBATIM with the code it already runs,
 * `sha256(seal_payload)`, and the verification path stays single. That path is
 * the product.
 *
 * Key insertion order is the canonical contract, as in v1: clients hash the
 * served string verbatim, so there is no re-canonicalisation to drift.
 */
function canonicalSignalPayload(s) {
  return JSON.stringify({
    v: 4,
    kind: 'signal_call',
    signal_key: String(s.signal_key),
    symbol: String(s.symbol),
    direction: String(s.direction),
    entry_price: numOrNull(s.entry_price),
    stop_loss: numOrNull(s.stop_loss),
    take_profit: numOrNull(s.take_profit),
    confidence: numOrNull(s.confidence),
    pattern: s.pattern ? String(s.pattern) : null,
    regime: s.regime ? String(s.regime) : null,
    // Absent reasoning seals as null, NOT "". An empty string asserts "the
    // reasoning was empty"; null says "none was recorded". The sync coalesces
    // a missing reasoning to "" upstream, so without this the difference would
    // be hashed away permanently.
    thesis: s.thesis ? String(s.thesis) : null,
    created_at: new Date(s.created_at || Date.now()).toISOString(),
  });
}

/**
 * { seal_payload, seal } for a decision-time signal object.
 *
 * New seals are v4. Old rows keep the exact v1 string they were sealed with —
 * verification hashes the STORED payload, never a recomputed one, so both
 * kinds verify through the same client code with no migration and no reseal.
 */
function sealCall(s) {
  const seal_payload = canonicalSignalPayload(s);
  return { seal_payload, seal: sealOf(seal_payload) };
}

/**
 * v2 — Arena trader receipts. A paper trade is sealed at OPEN time: the fill
 * facts are hashed before anyone knows how the trade ends, and the seal rides
 * the position onto the closed-trade row untouched. §4: the payload is served
 * on a PUBLIC verify page, so it carries prices/leverage/times ONLY — never
 * margin or any vUSDT amount. The handle is whatever the trader had opted
 * into at open time (null = anonymous receipt, still verifiable by whoever
 * holds the key).
 */
function canonicalArenaPayload(t) {
  return JSON.stringify({
    v: 2,
    kind: 'arena_trade',
    trade_key: String(t.trade_key),
    handle: t.handle ? String(t.handle) : null,
    symbol: String(t.symbol),
    direction: String(t.direction),
    entry: Number(t.entry) || 0,
    leverage: Number(t.leverage) || 0,
    tp: t.tp == null ? null : Number(t.tp),
    sl: t.sl == null ? null : Number(t.sl),
    opened_at: new Date(t.opened_at || Date.now()).toISOString(),
  });
}

/** Unguessable content key for one paper trade — the /call/:key address. */
function newTradeKey() {
  return 'arena:' + crypto.randomBytes(9).toString('hex');
}

/** { seal_payload, seal } for an arena open. */
function sealArenaTrade(t) {
  const seal_payload = canonicalArenaPayload(t);
  return { seal_payload, seal: sealOf(seal_payload) };
}

/**
 * v3 — Daily Duel calls. A call is sealed the moment it is made, long before
 * the market answers. The seal is what makes the duel board worth reading: it
 * fixes the direction, the price it was called from and the horizon it runs
 * to, so a good record cannot be assembled after the fact.
 *
 * §4: this payload is servable on a public verify page, so it carries the
 * round, the call, the market price and the times only — never a balance or an
 * amount of anything, and never the agent's own stance, which other players
 * must not be able to read out of somebody else's receipt.
 */
function canonicalDuelPayload(p) {
  // v4 (2026-10-19): the round's category and what its question needs — the
  // second symbol and entry of a mover, the band of a range — so a receipt
  // for "BTC or ETH, which moves more" commits to both prices it was made at.
  // A classic round carries nulls there; its receipt changed only in version.
  //
  // `confidence` (low | medium | high) is appended last, and only when the
  // caller passed one. Absent, the string is the historical payload: a
  // receipt sealed without the field still verifies, and a flag that is off
  // never passes one. Key order of every earlier field is untouched.
  const body = {
    v: 4,
    kind: 'duel_pick',
    round_id: Number(p.round_id),
    day: String(p.day),
    category: p.kind == null ? 'direction' : String(p.kind),
    symbol: String(p.symbol),
    symbol_b: p.symbol_b == null ? null : String(p.symbol_b),
    threshold_pct: p.threshold_pct == null ? null : Number(p.threshold_pct),
    handle: p.handle ? String(p.handle) : null,
    pick: String(p.pick),
    // null for a call with no entry (a football match is settled by a score).
    entry_price: p.entry_price == null ? null : Number(p.entry_price),
    entry_price_b: p.entry_price_b == null ? null : Number(p.entry_price_b),
    resolves_at: new Date(p.resolves_at).toISOString(),
    picked_at: new Date(p.picked_at || Date.now()).toISOString(),
  };
  const confidence = confidenceLevel(p && p.confidence);
  if (confidence) body.confidence = confidence;
  return JSON.stringify(body);
}

/** { seal_payload, seal } for one duel call. */
function sealDuelPick(p) {
  const seal_payload = canonicalDuelPayload(p);
  return { seal_payload, seal: sealOf(seal_payload) };
}

/**
 * v6 — a DEALT ROUND, sealed before anyone calls it: a commitment.
 *
 * The classic round's whole point is that the Claw's stance is hidden until
 * the player commits. Until now that was a promise about the server ("we do
 * not change it"); this makes it a fact a player can check. The round's
 * facts, the stance INCLUDED, are hashed when the card is dealt, and the
 * hash is published on the card at once. The payload is revealed to the
 * player once they have called (and to everyone once the round has closed),
 * so sha256(payload) === the hash they saw before calling proves the stance
 * was fixed then, not written to fit afterwards.
 *
 * `nonce`: a three-way stance behind a bare hash is a three-guess secret.
 * Random hex characters in the payload make the commitment hide what it
 * commits to until it is opened. A round with no stance (a range, a mover, a
 * match) carries the nonce too; one payload shape, one rule. 128 bits since
 * 2026-10-21 (sixteen hex characters, 64 bits, before): the round stays
 * closed for up to a day, and 2^64 guesses is a bill a determined guesser
 * can pay in that time, where 2^128 is not. A round dealt before keeps its
 * sixteen; its seal is over its own payload either way.
 */
const ROUND_NONCE_BYTES = 16;
function newRoundNonce() {
  return crypto.randomBytes(ROUND_NONCE_BYTES).toString('hex');
}

function canonicalDuelRoundPayload(r) {
  const m = r.match && typeof r.match === 'object' ? r.match : null;
  return JSON.stringify({
    v: 6,
    kind: 'duel_round',
    day: String(r.day),
    idx: Number(r.idx),
    category: r.kind == null ? 'direction' : String(r.kind),
    symbol: String(r.symbol),
    symbol_b: r.symbol_b == null ? null : String(r.symbol_b),
    threshold_pct: numOrNull(r.threshold_pct),
    agent_direction: r.agent_direction == null ? null : String(r.agent_direction),
    match: m ? {
      event_id: m.event_id == null ? null : String(m.event_id),
      home: String(m.home || ''),
      away: String(m.away || ''),
      kickoff: m.kickoff == null ? null : new Date(m.kickoff).toISOString(),
    } : null,
    nonce: String(r.nonce),
    dealt_at: new Date(r.dealt_at || Date.now()).toISOString(),
  });
}

/** { seal_payload, seal } for one dealt round. */
function sealDuelRound(r) {
  const seal_payload = canonicalDuelRoundPayload(r);
  return { seal_payload, seal: sealOf(seal_payload) };
}

/**
 * v7 — a SETTLEMENT, sealed when the market (or the final score) answers.
 *
 * The call receipt (v4) stays outcome-free by the spec's rule 2: it is the
 * pre-commitment. The outcome gets a receipt OF ITS OWN that names the call
 * seal it settles and the round seal it was dealt under, so a reader holds a
 * chain: round sealed → call sealed → settlement sealed, each hash folded
 * into its day's root. An UNRESOLVED settlement is sealed too, with null
 * prices and `result: 'unresolved'`: "we could not price it" is a dated
 * fact worth a receipt, and the one a quiet rewrite would most like to lose.
 *
 * §4: prices, a score, a state and counts only; never an amount.
 */
function canonicalDuelSettlePayload(s) {
  return JSON.stringify({
    v: 7,
    kind: 'duel_settle',
    round_id: Number(s.round_id),
    call_seal: s.call_seal ? String(s.call_seal) : null,
    round_seal: s.round_seal ? String(s.round_seal) : null,
    category: s.kind == null ? 'direction' : String(s.kind),
    pick: String(s.pick),
    settle_state: String(s.settle_state),
    settle_price: numOrNull(s.settle_price),
    settle_price_b: numOrNull(s.settle_price_b),
    outcome: s.outcome == null ? null : String(s.outcome),
    result: String(s.result),
    marks: numOrNull(s.marks),
    settled_at: new Date(s.settled_at || Date.now()).toISOString(),
    // A SECOND READING, when one was made (2026-10-20): the same instant's
    // price from a second provider, and whether it disagreed with the close
    // past the tolerance. `disputed` is three-valued: true (disagreed), false
    // (agreed), null (no second reading: not checked). It rides INSIDE the
    // hashed bytes so no renderer can drop a dispute, and the venue's close
    // above stays the one price the verdict was given on.
    second_source: secondSourceOrNull(s.second_source),
    second_source_b: secondSourceOrNull(s.second_source_b),
    disputed: s.disputed == null ? null : Boolean(s.disputed),
  });
}

function secondSourceOrNull(x) {
  if (!x || typeof x !== 'object' || x.read !== true) return null;
  return {
    provider: String(x.provider || ''),
    price: numOrNull(x.price),
    source_at: x.source_at ? new Date(x.source_at).toISOString() : null,
  };
}

/** { seal_payload, seal } for one settlement. */
function sealDuelSettle(s) {
  const seal_payload = canonicalDuelSettlePayload(s);
  return { seal_payload, seal: sealOf(seal_payload) };
}

/**
 * v5 — a PRE-SIGNATURE scan, sealed before the transaction was signed.
 *
 * `xray_transaction` and `scan_transaction` both end their own descriptions
 * with "nothing is stored". That is a privacy promise and it is also why no
 * agent can ever show what it was told before it acted: the verdict evaporates.
 * Sealing it turns "we warned you" into something a third party can check.
 *
 * THE INPUT IS COMMITTED TO BY HASH, NEVER CARRIED
 *
 * Calldata holds destination addresses and amounts, and this payload is served
 * on a PUBLIC verify page and hashed into a PUBLIC daily root. So the seal
 * commits to `input_sha256` and the byte length — enough for anyone holding
 * the original calldata to prove this receipt is about THAT transaction, and
 * useless to anyone who does not. Same reasoning that kept `owner_user_id` out
 * of the agent claim.
 *
 * `deterministic` IS THE MOST IMPORTANT FIELD HERE
 *
 * An xray decode is reproducible: anyone can re-run it on the same calldata
 * and get the same actions, forever, so the receipt proves what the
 * transaction MEANT. A firewall text scan is a heuristic, so its receipt
 * proves only what we SAID. Those are different claims and a reader must never
 * have to guess which one they are holding — so the payload states it rather
 * than leaving it to be inferred from `tool`.
 *
 * `unknown` IS CARRIED THROUGH FOR THE SAME REASON THE DECODER HAS IT
 *
 * The decoder answers UNKNOWN outside its known selector set and says in its
 * own words that "unknown is not the same as harmless". A sealed, anchored,
 * official-looking receipt reading "nothing flagged" over calldata nobody
 * decoded is the worst thing this feature could produce, so the flag rides
 * INSIDE the hashed bytes where no renderer can drop it.
 */
function canonicalScanPayload(s) {
  return JSON.stringify({
    v: 5,
    kind: 'presign_scan',
    scan_key: String(s.scan_key),
    tool: String(s.tool),
    deterministic: !!s.deterministic,
    input_sha256: String(s.input_sha256),
    input_bytes: Number(s.input_bytes) || 0,
    // The decoded actions (xray) or matched patterns (firewall), as ids only —
    // the prose is a rendering concern and would drift between versions.
    actions: Array.isArray(s.actions) ? s.actions.map(String) : [],
    flags: Array.isArray(s.flags) ? s.flags.map(String) : [],
    // Three-valued and hashed: true = the decoder did not recognise it,
    // false = it did, null = the tool does not answer this question at all.
    unknown: s.unknown == null ? null : !!s.unknown,
    // The agent this scan was run for, when a bound key presented one.
    agent_slug: s.agent_slug ? String(s.agent_slug) : null,
    scanned_at: new Date(s.scanned_at || Date.now()).toISOString(),
  });
}

/** `{ seal_payload, seal }` for one pre-signature scan. */
function sealScan(s) {
  const seal_payload = canonicalScanPayload(s);
  return { seal_payload, seal: sealOf(seal_payload) };
}

/** sha256 of the exact bytes a caller sent, for `input_sha256`. */
/**
 * v8 — a Memeclaw launch, sealed when the website has read it from the chain
 * (lib/memeclaw.js, docs/memeclaw/MEMECLAW_PLAN.md). The terms the page
 * sealed before the wallet was asked (`terms_hash`, which the chain recorded
 * in the factory's Launched event at `block_number`), the coin the factory
 * created, and what the creator bought in the same transaction. Amounts are
 * base-unit decimal strings: an 18-decimal coin does not fit a JSON number.
 * No outcome fields: what the coin did later is the chain's to say.
 */
function canonicalMemeclawLaunchPayload(c) {
  const low = (x) => String(x == null ? '' : x).toLowerCase();
  return JSON.stringify({
    v: 8,
    kind: 'memeclaw_launch',
    chain_id: Number(c.chain_id),
    factory: low(c.factory),
    token: low(c.token),
    creator: low(c.creator),
    name: String(c.name),
    symbol: String(c.symbol),
    description: c.description == null ? '' : String(c.description),
    terms_hash: low(c.terms_hash),
    tx: low(c.tx),
    block_number: Number(c.block_number),
    launched_at: new Date(c.launched_at).toISOString(),
    creator_bought: String(c.creator_bought == null ? '0' : c.creator_bought),
  });
}

/** { seal_payload, seal } for one launch. */
function sealMemeclawLaunch(c) {
  const seal_payload = canonicalMemeclawLaunchPayload(c);
  return { seal_payload, seal: sealOf(seal_payload) };
}

/**
 * v9 — THE CHIPS LAYER on the Daily Duel (lib/duel_chips.js), 2026-10-22.
 * Three receipts, each its earlier kind with the chips facts appended inside
 * the hashed bytes, field order otherwise unchanged:
 *
 *   duel_round   v6 + `odds` (decimal per pick, or null for a round dealt
 *                without chips) and `odds_source` (the table it came from).
 *                Sealed at the deal: the odds a player is offered cannot move
 *                after anyone has called.
 *   duel_pick    v4 + `chips` and `odds` (the decimal they were put at). Only
 *                a call that carries chips is v9; one without stays v4. Still
 *                free of outcome fields (spec §5 rule 2).
 *   duel_settle  v7 + `chips`, `odds_used`, `payout` (the signed chip movement
 *                the verdict gives) and `held_until` (when a disputed
 *                settlement's chips are released; null when not held).
 *
 * The earlier builders make the bytes and this appends to their parse, so a
 * field order lives in one place. Chips are a play-money count with no
 * exchange rate (spec §6): never a dollar, never a token.
 */
function withChips(canonical, extra) {
  return JSON.stringify({ ...JSON.parse(canonical), v: 9, ...extra });
}

function oddsMapOrNull(o) {
  if (!o || typeof o !== 'object') return null;
  const out = {};
  for (const [k, v] of Object.entries(o)) out[String(k)] = Number(v);
  return out;
}

function sealDuelRoundChips(r) {
  const seal_payload = withChips(canonicalDuelRoundPayload(r), {
    odds: oddsMapOrNull(r.odds),
    odds_source: r.odds_source == null ? null : String(r.odds_source),
  });
  return { seal_payload, seal: sealOf(seal_payload) };
}

function sealDuelPickChips(p) {
  const seal_payload = withChips(canonicalDuelPayload(p), {
    chips: Number(p.chips),
    odds: numOrNull(p.odds),
  });
  return { seal_payload, seal: sealOf(seal_payload) };
}

function sealDuelSettleChips(s) {
  const seal_payload = withChips(canonicalDuelSettlePayload(s), {
    chips: Number(s.chips),
    odds_used: numOrNull(s.odds_used),
    payout: numOrNull(s.payout),
    held_until: s.held_until ? new Date(s.held_until).toISOString() : null,
  });
  return { seal_payload, seal: sealOf(seal_payload) };
}

/**
 * v9 `duel_review` — the operator's decision on a flagged or disputed
 * settlement (lib/duel_review.js). It names the settlement it decides on, the
 * call and the round, and never rewrites any of them: `decision` is stands,
 * push or corrected, `outcome` the corrected outcome (null otherwise), and
 * `evidence` what the operator checked, in their words.
 */
function canonicalDuelReviewPayload(r) {
  return JSON.stringify({
    v: 9,
    kind: 'duel_review',
    round_id: Number(r.round_id),
    call_seal: r.call_seal ? String(r.call_seal) : null,
    settle_seal: r.settle_seal ? String(r.settle_seal) : null,
    round_seal: r.round_seal ? String(r.round_seal) : null,
    category: r.kind == null ? 'direction' : String(r.kind),
    pick: String(r.pick),
    decision: String(r.decision),
    outcome: r.outcome == null ? null : String(r.outcome),
    evidence: String(r.evidence || ''),
    reviewed_at: new Date(r.reviewed_at || Date.now()).toISOString(),
  });
}

function sealDuelReview(r) {
  const seal_payload = canonicalDuelReviewPayload(r);
  return { seal_payload, seal: sealOf(seal_payload) };
}

/**
 * v10 `presign_verdict` — a Claw Guard verdict (routes/guard.js), sealed for
 * a signed-in caller before they sign.
 *
 * A v5 scan seals what a decoder or a pattern scan said. A verdict says more,
 * and every part of it is something the caller was told: the level, each
 * reason WITH its severity (the same reason can be graver in one context
 * than another, so the level cannot be rebuilt from ids alone), and the
 * simulation it read, by chain and block. A simulation reads ONE block's
 * state, so the block is inside the hashed bytes, and so is a simulation that
 * did not run: "no warning" over an effect nobody checked must not be
 * printable from this payload.
 *
 * As in v5, the input is never kept: `input_sha256` commits to the exact
 * bytes the caller sent, and only whoever holds them can tie the receipt to a
 * transaction. No amounts, no addresses: the simulated changes are counted
 * by kind, never listed.
 */
function canonicalGuardPayload(g) {
  const sim = g.simulation || null;
  return JSON.stringify({
    v: 10,
    kind: 'presign_verdict',
    scan_key: String(g.scan_key),
    request: String(g.request),
    input_sha256: String(g.input_sha256),
    input_bytes: Number(g.input_bytes) || 0,
    level: String(g.level),
    reasons: Array.isArray(g.reasons) ? g.reasons.map((r) => `${r.id}:${r.sev}`) : [],
    actions: Array.isArray(g.actions) ? g.actions.map(String) : [],
    unknown: g.unknown == null ? null : !!g.unknown,
    simulation: sim === null ? null : (sim.ok
      ? { ran: true, chain_id: Number(sim.chain_id), block: String(sim.block), status: String(sim.status),
          changes: Number(sim.changes) || 0 }
      : { ran: false, chain_id: sim.chain_id == null ? null : Number(sim.chain_id), reason: String(sim.reason) }),
    scanned_at: new Date(g.scanned_at || Date.now()).toISOString(),
  });
}

function sealGuard(g) {
  const seal_payload = canonicalGuardPayload(g);
  return { seal_payload, seal: sealOf(seal_payload) };
}

/**
 * v11 `rwa_precheck` — flags from a read-only tokenized-asset check.
 *
 * The address is not here. `input_sha256` commits to the canonical JSON
 * `{chain, asset, account}` and only whoever holds those bytes can tie the
 * receipt to a contract. `flags` are `id:state`. A check that could not be
 * read is an empty flag list plus `unreadable`, never a flag that says the
 * opposite. No amount and no feed answer is a field.
 */
function canonicalRwaPayload(g) {
  return JSON.stringify({
    v: 11,
    kind: 'rwa_precheck',
    scan_key: String(g.scan_key),
    input_sha256: String(g.input_sha256),
    input_bytes: numOrNull(g.input_bytes),
    chain_id: Number.isInteger(g.chain_id) ? g.chain_id : null,
    block: g.block == null ? null : String(g.block),
    flags: Array.isArray(g.flags) ? g.flags.map((f) => `${f.id}:${f.state}`) : [],
    unreadable: Array.isArray(g.unreadable) ? g.unreadable.map(String) : [],
    scanned_at: new Date(g.scanned_at || Date.now()).toISOString(),
  });
}

function sealRwa(g) {
  const seal_payload = canonicalRwaPayload(g);
  return { seal_payload, seal: sealOf(seal_payload) };
}

/**
 * v12 `v21_flip` — a v2.1 flip, sealed when the bot has put it on its flip
 * record and before it sends the flip to anyone (lib/v21_receipts.js).
 * Decision-time facts only: the market, the side it left and the side it
 * took, the signal bar, the 15m close it was read at, and the reference
 * levels the card prints. No size and no order. v2.1 flips never resolve,
 * so there is no outcome to attach later.
 *
 * A side is a member's (lib/signal_access.js), and a flip has only two:
 * without `nonce` anyone holding the seal could hash both and read the side
 * off whichever matched. The nonce is 16 random bytes, and the payload that
 * carries it is served to members only.
 */
function canonicalV21FlipPayload(f) {
  const text = (x) => (x == null ? null : String(x));
  return JSON.stringify({
    v: 12,
    kind: 'v21_flip',
    symbol: String(f.symbol),
    tier: String(f.tier),
    from_side: String(f.from_side),
    side: String(f.side),
    bar_at: new Date(f.bar_ts).toISOString(),
    close_at: new Date(f.as_of_ms).toISOString(),
    close: text(f.close),
    stop_ref: text(f.stop_ref),
    take_profit_ref: text(f.take_profit_ref),
    nonce: String(f.nonce),
    sealed_at: new Date(f.sealed_at || Date.now()).toISOString(),
  });
}

function sealV21Flip(f) {
  const seal_payload = canonicalV21FlipPayload(f);
  return { seal_payload, seal: sealOf(seal_payload) };
}

/**
 * v13 `v21_no_call` — a UTC day on which v2.1 announced no flip. The bot
 * claims it once the day is over, and only when it read every market it
 * announces at all 96 of the day's 15m closes; the website refuses it for a
 * day that holds a flip receipt (lib/v21_receipts.js). Sealed so a day
 * without a call is a leaf of a root like a day with one: a track record
 * that dropped a day would show the gap. Nothing in it is a member's, so
 * there is no nonce.
 */
function canonicalV21NoCallPayload(d) {
  return JSON.stringify({
    v: 13,
    kind: 'v21_no_call',
    day: String(d.day),
    closes_read: Number(d.closes_read),
    calls: 0,
    sealed_at: new Date(d.sealed_at || Date.now()).toISOString(),
  });
}

function sealV21NoCall(d) {
  const seal_payload = canonicalV21NoCallPayload(d);
  return { seal_payload, seal: sealOf(seal_payload) };
}

function inputDigest(text) {
  const buf = Buffer.from(String(text == null ? '' : text), 'utf8');
  return { sha256: crypto.createHash('sha256').update(buf).digest('hex'),
           bytes: buf.length };
}

module.exports = {
  canonicalPayload, canonicalSignalPayload, numOrNull, sealOf, sealCall,
  canonicalArenaPayload, sealArenaTrade, newTradeKey,
  canonicalDuelPayload, sealDuelPick,
  newRoundNonce, canonicalDuelRoundPayload, sealDuelRound,
  canonicalDuelSettlePayload, sealDuelSettle,
  canonicalScanPayload, sealScan, inputDigest,
  canonicalGuardPayload, sealGuard,
  canonicalRwaPayload, sealRwa,
  canonicalV21FlipPayload, sealV21Flip, canonicalV21NoCallPayload, sealV21NoCall,
  canonicalMemeclawLaunchPayload, sealMemeclawLaunch,
  sealDuelRoundChips, sealDuelPickChips, sealDuelSettleChips,
  canonicalDuelReviewPayload, sealDuelReview,
};

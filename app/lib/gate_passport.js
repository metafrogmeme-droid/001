'use strict';
/**
 * The Sealed Gate Passport: one strategy agent's public evidence, from two
 * sources read apart.
 *
 *   1. Its sealed calls: the newest rows in `arena_trades` that carry its slug
 *      and a seal (sealed when the trade opened, before its outcome existed),
 *      each with the UTC day its seal was minted and that day's root from
 *      `lib/seal_roots.js`.
 *   2. Its gate sheet: what the strategy lab published (`lib/gate_sheets.js`).
 *
 * A COMPOSITE VIEW, SO EACH SOURCE IS OMITTED ON ITS OWN, NEVER GUARDED AS ONE.
 * A database outage must not hide a published gate sheet, and a broken sheet
 * must not hide the calls. Each part carries its own state, and an unreadable
 * part says so in its own words instead of answering empty.
 *
 * WHAT A DAY'S ROOT SAYS ABOUT A CALL. A completed day's root commits to every
 * seal minted that day (`sealsForDay`). Today has no root yet: the day is still
 * open, and `rootForDay` refuses to commit to it early, so a call sealed today
 * says "open", never "not in a root". For a finished day, the call's seal is
 * looked up in the leaves the root was computed from: `in_root: false` is a
 * fact worth showing (the seal was not in the day when its root was fixed),
 * and leaves that could not be parsed are `in_root: null`, unknown. A past day
 * with a sealed call and no root row is a read that failed, since that day had
 * at least this one seal; it is `unreadable`, not "empty".
 *
 * Public by construction: a seal and its trade key are already public on
 * `/call/<key>` (lib/signal_access.js keeps a live call's payload, not its
 * seal), and nothing here carries a size, a price, a P&L or a member.
 */

const { pool } = require('../db');
const { rootForDay, anchorsFor, dayOf } = require('./seal_roots');
const { readGateSheet } = require('./gate_sheets');

const CALLS_MAX = 20;

const className = (e) => (e && e.constructor && e.constructor.name) || 'Error';

/** The agent's newest sealed calls and the roots of the days they were sealed on. */
async function sealedCalls(slug, { limit = CALLS_MAX, now = Date.now() } = {}) {
  let rows;
  try {
    // The per-agent record's own query (routes/agent_record.js), so both
    // surfaces read the same rows; the seal filter and the order are applied
    // below rather than in SQL.
    [rows] = await pool.execute(
      `SELECT trade_key, seal, sealed_at, source, closed_at
       FROM arena_trades WHERE agent_slug = ? ORDER BY closed_at DESC LIMIT 500`, [slug]);
  } catch (e) {
    return { state: 'unreadable', error: className(e) };
  }
  const picked = (rows || [])
    .filter((r) => r && r.seal && r.sealed_at && r.trade_key
      && Number.isFinite(new Date(r.sealed_at).getTime()))
    .sort((a, b) => new Date(b.sealed_at) - new Date(a.sealed_at))
    .slice(0, limit);
  const today = dayOf(now);
  const days = new Map();
  for (const r of picked) {
    const day = dayOf(r.sealed_at);
    if (days.has(day)) continue;
    if (day >= today) { days.set(day, { day, state: 'open' }); continue; }
    let row = null;
    try { row = await rootForDay(day); } catch (e) { row = null; }
    if (!row) { days.set(day, { day, state: 'unreadable' }); continue; }
    let leaves = null;
    try { leaves = JSON.parse(row.leaves); } catch (e) { leaves = null; }
    const anchors = await anchorsFor(day, row);
    days.set(day, { day, state: 'rooted', root: String(row.root),
      seal_count: Number(row.seal_count),
      anchors: anchors.map((a) => ({ chain: a.chain, tx: a.tx })),
      leaves: Array.isArray(leaves) ? new Set(leaves.map(String)) : null });
  }
  const calls = picked.map((r) => {
    const day = dayOf(r.sealed_at);
    const d = days.get(day);
    const seal = String(r.seal);
    return {
      key: String(r.trade_key),
      seal,
      sealed_at: new Date(r.sealed_at).toISOString(),
      day,
      // An agent trading as itself writes source 'agent' (lib/agent_record.js
      // OWN_SOURCE); every other row is a member copying its pick.
      source: r.source === 'agent' ? 'own' : 'copied',
      in_root: d.state !== 'rooted' ? null : (d.leaves ? d.leaves.has(seal) : null),
    };
  });
  return {
    state: 'read',
    calls,
    days: [...days.values()].map(({ leaves, ...rest }) => rest),
  };
}

/** Both halves of the passport, each with its own state. */
async function passportFor(slug) {
  let gateSheet;
  try { gateSheet = readGateSheet(slug); } catch (e) {
    gateSheet = { state: 'unreadable', reason: 'io', error: className(e) };
  }
  return { slug, gate_sheet: gateSheet, seals: await sealedCalls(slug) };
}

module.exports = { passportFor, sealedCalls, CALLS_MAX };

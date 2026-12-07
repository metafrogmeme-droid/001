'use strict';
/**
 * Authority Envelope enforcement — the Guardian principle made real on the
 * paper surface. The Intent Compiler turns words into typed rules; this
 * guard makes those rules REFUSE non-compliant Arena opens, deterministic
 * and server-side: the AI proposes, deterministic controls authorize.
 *
 * Honesty rules:
 * - Only rules this surface can truly enforce are enforced; everything else
 *   is returned in `unenforced` and SHOWN to the user as such — an envelope
 *   must never claim more protection than it delivers.
 * - Every refusal names its rule with a whole-line tid (`ev.<id>`) and the
 *   numbers that tripped it — recomputable from the order itself.
 * - Every refusal is the order check's block sentence: BLOCK_PREFIX, then
 *   the reason. It is the same opening the bot's order check uses
 *   (bot/claw_guard/verdicts.py), so a person reads one sentence for "your
 *   rule stopped this" on every surface (app/test/public_copy_wording.test.js).
 * - No rules → ok (an unarmed account trades exactly as before).
 */

/** The block sentence's opening words; verdicts.py's BLOCK_PREFIX. */
const BLOCK_PREFIX = 'Blocked by your rule: ';

/** The refusal when an armed envelope cannot be read: it fails closed. */
const UNREADABLE = BLOCK_PREFIX
  + 'your armed rule could not be read, so opens are refused until it can be (fail closed).';

// Rule ids this surface enforces on an open. Confidence/approval/liquidity
// tiers need signals or human flows that a manual paper open doesn't carry.
const ENFORCEABLE = new Set(['size_max', 'dir_long', 'loss_dd', 'scope_majors', 'lev_max']);

/**
 * @param rules  compiled envelope rules (intent-model output)
 * @param ctx    { symbol, direction, margin, leverage, balance, startBalance }
 * @returns { ok, violations: [{ id, en, params }], unenforced: [id] }
 */
function checkOpen(rules, ctx) {
  const rs = Array.isArray(rules) ? rules : [];
  const violations = [];
  const unenforced = [];
  const base = String(ctx.symbol || '').replace(/USDT$/i, '').toUpperCase();

  for (const r of rs) {
    if (!ENFORCEABLE.has(r.id)) { unenforced.push(r.id); continue; }
    if (r.id === 'size_max') {
      const pct = ctx.balance > 0 ? (Number(ctx.margin) / Number(ctx.balance)) * 100 : 100;
      if (pct > Number(r.value) + 1e-9) {
        violations.push({ id: 'size_max',
          en: BLOCK_PREFIX + 'this open is {pct}% of the book, above your cap of {max}% per position.',
          params: { pct: Math.round(pct * 10) / 10, max: r.value } });
      }
    } else if (r.id === 'dir_long') {
      if (String(ctx.direction).toUpperCase() === 'SHORT') {
        violations.push({ id: 'dir_long',
          en: BLOCK_PREFIX + 'long only, so shorts are refused.', params: {} });
      }
    } else if (r.id === 'loss_dd') {
      const dd = ctx.startBalance > 0
        ? ((ctx.startBalance - ctx.balance) / ctx.startBalance) * 100 : 0;
      if (dd >= Number(r.value)) {
        violations.push({ id: 'loss_dd',
          en: BLOCK_PREFIX + 'the book is down {dd}%, and new opens stop at {max}% drawdown.',
          params: { dd: Math.round(dd * 10) / 10, max: r.value } });
      }
    } else if (r.id === 'scope_majors') {
      const allowed = Array.isArray(r.value) ? r.value.map((s) => String(s).toUpperCase()) : [];
      if (allowed.length && !allowed.includes(base)) {
        violations.push({ id: 'scope_majors',
          en: BLOCK_PREFIX + '{sym} is outside your majors-only list ({list}).',
          params: { sym: base, list: allowed.join(', ') } });
      }
    } else if (r.id === 'lev_max') {
      if (Number(ctx.leverage) > Number(r.value)) {
        violations.push({ id: 'lev_max',
          en: BLOCK_PREFIX + '{lev}× is above your leverage cap of {max}×.',
          params: { lev: ctx.leverage, max: r.value } });
      }
    }
  }
  return { ok: violations.length === 0, violations, unenforced };
}

module.exports = { checkOpen, ENFORCEABLE, BLOCK_PREFIX, UNREADABLE };

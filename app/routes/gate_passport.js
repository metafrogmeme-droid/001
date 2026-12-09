'use strict';
/**
 * PUBLIC Sealed Gate Passport — GET /api/public/gate-passport/:slug.
 *
 * One strategy agent's sealed calls (with the root of each day they were
 * sealed on) and its gate sheet, as `lib/gate_passport.js` reads them: two
 * parts, each with its own state, so one dead source never blanks the other.
 * The agent page (/agents/<slug>) draws it, and the MCP tool get_gate_sheet
 * answers the same object.
 *
 * Read-only and public: seals, trade keys, day roots and the lab's published
 * gate results. No size, price, P&L or member identity. `optionalAuth` reads
 * a signed-in caller and changes nothing about the answer. IP-rate-limited
 * and briefly cached per slug.
 */

const express = require('express');
const { optionalAuth } = require('../auth');
const { rateLimit, ipKey } = require('../lib/rate_limit');
const { passportFor } = require('../lib/gate_passport');
const { SLUG_RE } = require('../lib/gate_sheets');

const router = express.Router();
router.use(rateLimit({ name: 'gate_passport', windowMs: 60000, max: 30, key: ipKey }));

const CACHE_MS = 60 * 1000;
const cache = new Map();   // slug -> { at, data }

router.get('/:slug', optionalAuth, async (req, res) => {
  const slug = String(req.params.slug || '').toLowerCase();
  if (!SLUG_RE.test(slug)) return res.status(400).json({ error: 'Invalid slug' });
  const now = Date.now();
  const hit = cache.get(slug);
  if (hit && (now - hit.at) < CACHE_MS) return res.json(hit.data);
  try {
    const data = await passportFor(slug);
    if (cache.size > 128) cache.clear();
    cache.set(slug, { at: now, data });
    res.json(data);
  } catch (err) {
    console.error('Gate passport error:', err && err.constructor ? err.constructor.name : 'Error');
    res.status(502).json({ error: 'Passport unavailable' });
  }
});

function _resetCache() { cache.clear(); }
router._resetCache = _resetCache;

module.exports = router;

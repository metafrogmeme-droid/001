'use strict';
/**
 * Where a browser test finds Chromium: the one reading every smoke test asks.
 *
 * The first of these that is a file, in this order:
 *
 *   1. `RC_SMOKE_CHROMIUM`
 *   2. `PLAYWRIGHT_CHROMIUM`
 *   3. under `PLAYWRIGHT_BROWSERS_PATH` (or `/opt/pw-browsers`), for each
 *      `chromium-<n>` directory, newest revision first:
 *        `chromium-<n>/chrome-linux/chrome`    (older Playwright builds)
 *        `chromium-<n>/chrome-linux64/chrome`  (newer ones)
 *
 * Answers null when none is a file, and the caller SKIPS and says so: a skip
 * is not a pass. This lookup used to be copied into each test file, and most
 * copies knew only `chrome-linux`, so on a box with the newer layout those
 * tests skipped unless `RC_SMOKE_CHROMIUM` named the binary.
 *
 * `env` defaults to `process.env`; the helper's own test hands it one.
 */
const fs = require('node:fs');
const path = require('node:path');

const DEFAULT_ROOT = '/opt/pw-browsers';
// Both names Playwright has given the directory that holds the binary.
const LAYOUTS = ['chrome-linux', 'chrome-linux64'];

function isFile(p) {
  try { return fs.statSync(p).isFile(); } catch (e) { return false; }
}

function revisionDirs(root) {
  let names;
  try { names = fs.readdirSync(root); } catch (e) { return []; } // no browsers dir
  return names
    .map((d) => { const m = /^chromium-(\d+)$/.exec(d); return m ? { d, n: Number(m[1]) } : null; })
    .filter(Boolean)
    .sort((a, b) => b.n - a.n)
    .map((x) => x.d);
}

/** Every path the lookup tries, in the order it tries them. */
function chromiumCandidates(env = process.env) {
  const cands = [env.RC_SMOKE_CHROMIUM, env.PLAYWRIGHT_CHROMIUM].filter(Boolean);
  const root = env.PLAYWRIGHT_BROWSERS_PATH || DEFAULT_ROOT;
  for (const d of revisionDirs(root)) {
    for (const layout of LAYOUTS) cands.push(path.join(root, d, layout, 'chrome'));
  }
  return cands;
}

function findChromium(env = process.env) {
  return chromiumCandidates(env).find(isFile) || null;
}

module.exports = { findChromium, chromiumCandidates, LAYOUTS, DEFAULT_ROOT };

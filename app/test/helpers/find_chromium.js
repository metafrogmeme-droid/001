'use strict';
/**
 * The Chromium a smoke test drives, or null (the test then skips and says so).
 *
 * ONE READING. There were 27 copies of this function under app/test and they
 * had drifted: two looked in `chrome-linux64/`, where current Playwright
 * releases put the Linux binary, and twenty-five looked only in
 * `chrome-linux/`; some read PLAYWRIGHT_CHROMIUM and some did not. On a box
 * whose Playwright ships `chrome-linux64/`, those twenty-five files reported
 * themselves skipped beside a working browser, and five of their assertions
 * had been failing unseen (the 13 December 2026 report).
 * find_chromium.test.js refuses a new private copy.
 *
 * Looked for, in order: RC_SMOKE_CHROMIUM, PLAYWRIGHT_CHROMIUM, then each
 * `chromium-<revision>` under PLAYWRIGHT_BROWSERS_PATH (default
 * /opt/pw-browsers), newest revision first, in both layouts. A name that is
 * not a file is passed over, so a stale variable falls through to the rest.
 *
 * RC_SMOKE_REQUIRE_CHROMIUM=1 turns "none found" from a skip into a throw
 * that names every path tried. Off by default, so a box without a browser
 * still runs the rest of the suite. It is for a job that installs Chromium on
 * purpose, where a browser landing somewhere this lookup does not look would
 * otherwise turn every smoke test back into a green skip.
 */
const fs = require('node:fs');
const path = require('node:path');

const LAYOUTS = [['chrome-linux', 'chrome'], ['chrome-linux64', 'chrome']];

function isFile(p) {
  try { return fs.statSync(p).isFile(); } catch (e) { return false; }
}

/** Every path findChromium would try, in the order it tries them. */
function chromiumCandidates(env = process.env) {
  const out = [env.RC_SMOKE_CHROMIUM, env.PLAYWRIGHT_CHROMIUM].filter(Boolean);
  const root = env.PLAYWRIGHT_BROWSERS_PATH || '/opt/pw-browsers';
  let dirs;
  try { dirs = fs.readdirSync(root); } catch (e) { dirs = []; /* no browsers dir */ }
  const revisions = dirs
    .map((d) => /^chromium-(\d+)$/.exec(d))
    .filter(Boolean)
    .sort((a, b) => Number(b[1]) - Number(a[1]));
  for (const m of revisions) for (const parts of LAYOUTS) out.push(path.join(root, m[0], ...parts));
  return out;
}

function findChromium(env = process.env) {
  const tried = chromiumCandidates(env);
  const found = tried.find(isFile);
  if (found) return found;
  if (env.RC_SMOKE_REQUIRE_CHROMIUM === '1') {
    throw new Error(`RC_SMOKE_REQUIRE_CHROMIUM=1 and no Chromium found; tried: ${tried.join(', ') || 'nothing (no browsers directory and no variable set)'}`);
  }
  return null;
}

module.exports = { findChromium, chromiumCandidates };

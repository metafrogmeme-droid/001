'use strict';
/**
 * Every browser test asks one lookup where Chromium is
 * (`helpers/find_chromium.js`), and that lookup knows both directory names
 * Playwright has used.
 *
 * Each smoke test used to carry its own copy, and most copies looked only in
 * `chromium-<n>/chrome-linux/chrome`. Newer Playwright builds put the binary
 * in `chrome-linux64/`, so on such a box those tests SKIPPED with "no
 * Chromium binary found" while the browser sat one directory over. A skip is
 * not a pass, and a skip on every run reads like a box with no browser.
 *
 * The lookup is driven against real directory trees. The source scan is for
 * the one shape a run cannot see: a new test that writes its own copy again.
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { findChromium, chromiumCandidates, DEFAULT_ROOT } = require('./helpers/find_chromium');
const { codeOnly } = require('./helpers/code_only');

function tree(files) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'rc-chromium-'));
  for (const rel of files) {
    const p = path.join(root, rel);
    fs.mkdirSync(path.dirname(p), { recursive: true });
    fs.writeFileSync(p, '');
  }
  return root;
}

test('the chrome-linux64 layout is found, as well as the older one', () => {
  const root = tree(['chromium-1243/chrome-linux64/chrome']);
  try {
    assert.strictEqual(findChromium({ PLAYWRIGHT_BROWSERS_PATH: root }),
      path.join(root, 'chromium-1243/chrome-linux64/chrome'));
  } finally { fs.rmSync(root, { recursive: true, force: true }); }
});

test('the chrome-linux layout is still found', () => {
  const root = tree(['chromium-1194/chrome-linux/chrome']);
  try {
    assert.strictEqual(findChromium({ PLAYWRIGHT_BROWSERS_PATH: root }),
      path.join(root, 'chromium-1194/chrome-linux/chrome'));
  } finally { fs.rmSync(root, { recursive: true, force: true }); }
});

test('with two revisions the newest wins, by number, not by name', () => {
  // '999' sorts after '1243' as a string; as a revision it is older.
  const root = tree(['chromium-999/chrome-linux/chrome', 'chromium-1243/chrome-linux64/chrome']);
  try {
    assert.strictEqual(findChromium({ PLAYWRIGHT_BROWSERS_PATH: root }),
      path.join(root, 'chromium-1243/chrome-linux64/chrome'));
  } finally { fs.rmSync(root, { recursive: true, force: true }); }
});

test('a directory where the binary should be, or a name that is not chromium-<n>, is not a browser', () => {
  const root = tree([
    'chromium-1243/chrome-linux64/chrome/not-a-binary',
    'chromium/chrome-linux64/chrome',
    'chromium_headless_shell-1243/chrome-linux/chrome',
  ]);
  try {
    assert.strictEqual(findChromium({ PLAYWRIGHT_BROWSERS_PATH: root }), null);
  } finally { fs.rmSync(root, { recursive: true, force: true }); }
});

test('RC_SMOKE_CHROMIUM, then PLAYWRIGHT_CHROMIUM, outrank the browsers directory', () => {
  const root = tree(['chromium-1243/chrome-linux64/chrome', 'mine/chrome', 'pw/chrome']);
  const mine = path.join(root, 'mine', 'chrome');
  const pwc = path.join(root, 'pw', 'chrome');
  try {
    assert.strictEqual(findChromium({ PLAYWRIGHT_BROWSERS_PATH: root, RC_SMOKE_CHROMIUM: mine, PLAYWRIGHT_CHROMIUM: pwc }), mine);
    assert.strictEqual(findChromium({ PLAYWRIGHT_BROWSERS_PATH: root, PLAYWRIGHT_CHROMIUM: pwc }), pwc);
    // A named binary that is not there falls through to the next candidate,
    // rather than handing the browser a path that does not exist.
    assert.strictEqual(findChromium({ PLAYWRIGHT_BROWSERS_PATH: root, RC_SMOKE_CHROMIUM: path.join(root, 'gone') }),
      path.join(root, 'chromium-1243/chrome-linux64/chrome'));
  } finally { fs.rmSync(root, { recursive: true, force: true }); }
});

test('no browser anywhere answers null, so the caller skips and says so', () => {
  const empty = tree([]);
  try {
    assert.strictEqual(findChromium({ PLAYWRIGHT_BROWSERS_PATH: empty }), null);
    assert.strictEqual(findChromium({ PLAYWRIGHT_BROWSERS_PATH: path.join(empty, 'missing') }), null);
  } finally { fs.rmSync(empty, { recursive: true, force: true }); }
});

test('both layouts are tried for each revision, and the default root is /opt/pw-browsers', () => {
  const root = tree(['chromium-7/chrome-linux/chrome']);
  try {
    assert.deepStrictEqual(chromiumCandidates({ PLAYWRIGHT_BROWSERS_PATH: root }), [
      path.join(root, 'chromium-7/chrome-linux/chrome'),
      path.join(root, 'chromium-7/chrome-linux64/chrome'),
    ]);
  } finally { fs.rmSync(root, { recursive: true, force: true }); }
  assert.strictEqual(DEFAULT_ROOT, '/opt/pw-browsers');
  // With no PLAYWRIGHT_BROWSERS_PATH every directory candidate is under it.
  for (const c of chromiumCandidates({})) assert.ok(c.startsWith(DEFAULT_ROOT + path.sep), c);
});

function jsFiles(dir) {
  const out = [];
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    if (e.name === 'node_modules') continue;
    const p = path.join(dir, e.name);
    if (e.isDirectory()) out.push(...jsFiles(p));
    else if (e.name.endsWith('.js')) out.push(p);
  }
  return out;
}

test('no test file carries its own Chromium lookup', () => {
  const HELPER = path.join(__dirname, 'helpers', 'find_chromium.js');
  // This file builds browser trees to drive the lookup, so it writes the
  // same path pieces a copy would.
  const ALLOWED = new Set([HELPER, __filename]);
  // A path piece only a lookup writes, a read of the browsers root, or the
  // lookup's own name being defined. The bare variable name is not a shape:
  // the skip messages tell a reader to set it.
  const SHAPE = /chrome-linux|pw-browsers|env\.PLAYWRIGHT_BROWSERS_PATH|function\s+findChromium\b|findChromium\s*=\s*(?:function|\()/;
  const files = jsFiles(__dirname);
  const hits = files.filter((f) => SHAPE.test(codeOnly(fs.readFileSync(f, 'utf8'))));
  // Both arms: the scan sees the one copy that is allowed, so a scan that
  // read nothing cannot pass as a clean tree.
  assert.ok(hits.includes(HELPER), 'the scan did not see the helper itself');
  assert.deepStrictEqual(hits.filter((f) => !ALLOWED.has(f)).map((f) => path.relative(__dirname, f)), [],
    'use require(\'./helpers/find_chromium\') instead of a copy of the lookup');
});

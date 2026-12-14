'use strict';
/**
 * Where the smoke tests look for Chromium: one helper, both Playwright layouts.
 *
 * Driven against a planted browsers directory, so it runs where no Chromium
 * is installed (CI's web job). And a scan, because "every smoke file asks the
 * one helper" is a property of the tree no run can reach: a private copy of
 * the lookup is how twenty-five files came to miss `chrome-linux64/`.
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const { findChromium, chromiumCandidates } = require('./helpers/find_chromium');
const { codeOnly } = require('./helpers/code_only');

function plant(files) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'pwb-'));
  for (const rel of files) {
    const p = path.join(root, rel);
    fs.mkdirSync(path.dirname(p), { recursive: true });
    fs.writeFileSync(p, '');
  }
  return root;
}

test('a Chromium in either Playwright layout is found', () => {
  for (const layout of ['chrome-linux', 'chrome-linux64']) {
    const root = plant([`chromium-1243/${layout}/chrome`]);
    assert.strictEqual(findChromium({ PLAYWRIGHT_BROWSERS_PATH: root }), path.join(root, 'chromium-1243', layout, 'chrome'), layout);
  }
});

test('nothing installed is null, not a path that is not there', () => {
  assert.strictEqual(findChromium({ PLAYWRIGHT_BROWSERS_PATH: plant(['chromium-1243/README']) }), null);
  assert.strictEqual(findChromium({ PLAYWRIGHT_BROWSERS_PATH: path.join(os.tmpdir(), 'no-such-browsers-dir-rc') }), null);
  // A directory named like the binary is not a binary.
  const root = plant(['chromium-1243/chrome-linux64/chrome/inside']);
  assert.strictEqual(findChromium({ PLAYWRIGHT_BROWSERS_PATH: root }), null);
});

test('a named binary comes first, and a stale name falls through to what is installed', () => {
  const root = plant(['chromium-1243/chrome-linux64/chrome', 'mine/chrome']);
  const mine = path.join(root, 'mine', 'chrome');
  assert.strictEqual(findChromium({ PLAYWRIGHT_BROWSERS_PATH: root, RC_SMOKE_CHROMIUM: mine }), mine);
  assert.strictEqual(findChromium({ PLAYWRIGHT_BROWSERS_PATH: root, PLAYWRIGHT_CHROMIUM: mine }), mine);
  assert.strictEqual(findChromium({ PLAYWRIGHT_BROWSERS_PATH: root, RC_SMOKE_CHROMIUM: path.join(root, 'gone') }),
    path.join(root, 'chromium-1243', 'chrome-linux64', 'chrome'));
});

test('the newest revision installed is the one driven', () => {
  const root = plant(['chromium-999/chrome-linux/chrome', 'chromium-1243/chrome-linux64/chrome', 'chromium-1100/chrome-linux64/chrome']);
  assert.strictEqual(findChromium({ PLAYWRIGHT_BROWSERS_PATH: root }), path.join(root, 'chromium-1243', 'chrome-linux64', 'chrome'));
  // Numeric, not lexical: "999" sorts after "1243" as a string.
  assert.deepStrictEqual(chromiumCandidates({ PLAYWRIGHT_BROWSERS_PATH: root }).map((p) => path.relative(root, p).split(path.sep)[0]),
    ['chromium-1243', 'chromium-1243', 'chromium-1100', 'chromium-1100', 'chromium-999', 'chromium-999']);
});

test('a job that requires Chromium fails where it would have skipped, and only there', () => {
  const empty = plant(['chromium-1243/README']);
  assert.throws(() => findChromium({ PLAYWRIGHT_BROWSERS_PATH: empty, RC_SMOKE_REQUIRE_CHROMIUM: '1' }),
    (e) => /no Chromium found/.test(e.message) && e.message.includes(path.join(empty, 'chromium-1243', 'chrome-linux64', 'chrome')));
  // The other arm: required and installed is the path, as it would be unasked.
  const root = plant(['chromium-1243/chrome-linux64/chrome']);
  assert.strictEqual(findChromium({ PLAYWRIGHT_BROWSERS_PATH: root, RC_SMOKE_REQUIRE_CHROMIUM: '1' }), path.join(root, 'chromium-1243', 'chrome-linux64', 'chrome'));
  // Unasked, nothing installed is still a skip.
  assert.strictEqual(findChromium({ PLAYWRIGHT_BROWSERS_PATH: empty }), null);
  assert.strictEqual(findChromium({ PLAYWRIGHT_BROWSERS_PATH: empty, RC_SMOKE_REQUIRE_CHROMIUM: '0' }), null);
});

test('no test file keeps its own copy of the lookup', () => {
  const dir = __dirname;
  const files = [];
  for (const sub of ['', 'helpers']) {
    for (const f of fs.readdirSync(path.join(dir, sub))) if (f.endsWith('.js')) files.push(path.join(sub, f));
  }
  const own = path.join('helpers', 'find_chromium.js');
  // This file names both layouts to plant them; it looks nothing up.
  const self = path.basename(__filename);
  const copies = files.filter((f) => f !== own && f !== self)
    .filter((f) => /\bfunction\s+findChromium\b|['"]chrome-linux(64)?['"]/.test(codeOnly(fs.readFileSync(path.join(dir, f), 'utf8'))));
  assert.deepStrictEqual(copies, [], 'these keep a private Chromium lookup; require helpers/find_chromium.js instead');
  // The scan can see a copy: the helper itself is one.
  assert.match(codeOnly(fs.readFileSync(path.join(dir, own), 'utf8')), /['"]chrome-linux64['"]/);
});

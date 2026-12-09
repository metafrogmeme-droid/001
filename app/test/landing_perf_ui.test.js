/**
 * Landing performance pass: the render-blocking wallet_picker script is now
 * deferred, and the heavy 3D hero (three.js ~150KB+), which loaded through a
 * reduced-motion-guarded, idle-deferred import, left the homepage on 9 Dec
 * 2026 for a 56px still brand mark. Verified by source assertion.
 */

const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');

const html = fs.readFileSync(path.join(__dirname, '..', 'public', 'index.html'), 'utf8');

test('wallet_picker is no longer render-blocking (deferred)', () => {
  // `defer` is the property; the cache-buster is not. See the same note in
  // dashboard_perf_ui.test.js — both pinned the literal tag including the
  // absence of a `?v=`, and both failed on adding one.
  assert.match(html, /<script src="\/js\/wallet_picker\.js(\?v=\d+)?" defer><\/script>/);
});

test('the 3D hero is not a static eager module script anymore', () => {
  assert.doesNotMatch(html, /<script type="module" src="\/js\/mascot3d\.js/);
});

test('the homepage loads no 3D hero at all: the brand mark is a small still image', () => {
  // Stricter than the guarded, idle-deferred import it replaces. The 9 Dec
  // 2026 homepage shows the product in the hero and keeps the mascot small as
  // a brand mark; the 3D viewer lives on /agent. A dynamic import that came
  // back here would need its reduced-motion and idle guards back too.
  const code = html.replace(/<!--[\s\S]*?-->/g, '');
  assert.doesNotMatch(code, /mascot3d|three(\.module)?\.js|data-rc-agent3d/);
  assert.match(code, /<img class="hero-mark" src="\/mascot\/[^"]+\.webp\?v=\d+" alt="" width="56" height="56"/);
});

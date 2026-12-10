/**
 * Landing performance pass: the render-blocking wallet_picker script is now
 * deferred, and the heavy 3D hero (three.js ~670KB plus the model) loads only
 * through a guarded, deferred import. It left the homepage on 9 Dec 2026 for a
 * 56px still brand mark and came back on 10 Dec as the hero's owl, with its
 * guards and a stricter one than it left with. Verified by source assertion
 * here because CI has no browser; the behaviour (a phone downloads none of it,
 * a desktop swaps the still for the 3D) is driven in Chromium by
 * the_owl_is_on_screen_even_when_the_3d_cannot_run.smoke.test.js.
 */

const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');

const PUBLIC = path.join(__dirname, '..', 'public');
const html = fs.readFileSync(path.join(PUBLIC, 'index.html'), 'utf8');
const code = html.replace(/<!--[\s\S]*?-->/g, '');

test('wallet_picker is no longer render-blocking (deferred)', () => {
  // `defer` is the property; the cache-buster is not. See the same note in
  // dashboard_perf_ui.test.js — both pinned the literal tag including the
  // absence of a `?v=`, and both failed on adding one.
  assert.match(html, /<script src="\/js\/wallet_picker\.js(\?v=\d+)?" defer><\/script>/);
});

test('the 3D hero is not a static eager module script anymore', () => {
  assert.doesNotMatch(html, /<script type="module" src="\/js\/mascot3d\.js/);
});

test('the brand mark above the headline is a small still image', () => {
  assert.match(code, /<img class="hero-mark" src="\/mascot\/[^"]+\.webp\?v=\d+" alt="" width="56" height="56"/);
});

test('the hero owl starts as its still, inside the stage the viewer mounts on', () => {
  // The still is on screen at first paint and stays wherever the 3D does not
  // run; mascot3d.js removes a `.rc3d-poster` only once the model is framed.
  // Its width and height reserve the square, so the swap shifts nothing.
  const stage = code.match(/<div class="hero-owl" data-rc-agent3d\b[^>]*>([\s\S]*?)<\/div>/);
  assert.ok(stage, 'the hero has no owl stage the viewer can mount on');
  const still = stage[1].match(/<img class="rc3d-poster" src="\/(mascot\/[^"?]+\.webp)\?v=\d+" width="(\d+)" height="(\d+)" alt=""/);
  assert.ok(still, 'the owl stage holds no still: on a phone, or without WebGL, it would be an empty box');
  assert.ok(fs.existsSync(path.join(PUBLIC, still[1])), `the still ${still[1]} is not committed`);
  assert.equal(still[2], still[3], 'the still is not square, so it and the square canvas would not share a box');
});

test('the hero 3D is one guarded import: after load, at idle, on screen, and only where it will run', () => {
  const loaders = [...code.matchAll(/<script>([\s\S]*?)<\/script>/g)]
    .map((m) => m[1]).filter((s) => s.includes("import('/js/mascot3d.js"));
  assert.equal(loaders.length, 1, `expected exactly one inline loader importing mascot3d.js, found ${loaders.length}`);
  const js = loaders[0];
  // Each guard returns before the import is ever made.
  assert.match(js, /prefers-reduced-motion: reduce\)'\)\.matches\) return;/, 'reduced motion still downloads the 3D');
  assert.match(js, /saveData[^\n]*\) return;/, 'save-data still downloads the 3D');
  assert.match(js, /addEventListener\('load', idle/, 'the import no longer waits for load');
  assert.match(js, /requestIdleCallback\(whenSeen/, 'the import no longer waits for an idle moment');
  assert.match(js, /IntersectionObserver/, 'the import no longer waits for the stage to be on screen');
  // One breakpoint, read from the module: the page's pre-check asks for the
  // width deviceWantsWebGL asks for. The old loader had no width check and a
  // phone downloaded three.js that the module then declined to draw.
  const mod = fs.readFileSync(path.join(PUBLIC, 'js', 'mascot3d.js'), 'utf8');
  const modBp = mod.match(/if \(w && w < (\d+)\) return false;/);
  assert.ok(modBp, 'mascot3d.js no longer states its width gate in the form this test reads');
  const pageBp = js.match(/if \(!\(window\.innerWidth >= (\d+)\)\) return;/);
  assert.ok(pageBp, 'the loader no longer refuses a narrow window before importing');
  assert.equal(pageBp[1], modBp[1], 'the loader and mascot3d.js disagree on the width that gets the 3D');
});

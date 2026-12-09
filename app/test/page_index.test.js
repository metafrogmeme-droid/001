'use strict';
/**
 * The landing page's outline — and why it no longer carries an index.
 *
 * Until 9 Dec 2026 the homepage was a CATALOGUE: fifteen sections, so it
 * carried a contents block (`#pageIndex`) under a row of doors, and
 * `syncPageIndex` in app.js hid an entry until its section had loaded, because
 * a contents line pointing at a section that is not there yet tells the
 * visitor something false.
 *
 * The owner-approved homepage of 9 Dec 2026 trimmed it to about seven
 * sections: hero, three pillars, how it works, how we test a strategy, try it,
 * the honest contract with a short FAQ, and the footer. Every section it
 * dropped moved somewhere reachable (/explore, /track, /proof, the dashboard);
 * the tests for those moves sit with the pages they moved to. A page that
 * short is read top to bottom, so the index went with the catalogue.
 *
 * What this file guards now:
 *   - the outline itself, in order, so a section added later is a decision
 *     somebody made and not a drift back to the wall;
 *   - every section can still be linked to and is labelled in all fourteen
 *     languages;
 *   - nothing on the page ships hidden and waits for a loader, which is the
 *     state the index's honesty rule existed for;
 *   - `syncPageIndex` (still in the shared app.js) does nothing on a page
 *     without an index, so it cannot throw here or anywhere else.
 */

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const PUB = path.join(__dirname, '..', 'public');
const html = fs.readFileSync(path.join(PUB, 'index.html'), 'utf8');
const appjs = fs.readFileSync(path.join(PUB, 'js', 'app.js'), 'utf8');
const css = fs.readFileSync(path.join(PUB, 'styles.css'), 'utf8');
const { STRINGS, LANGS } = require('../public/js/i18n.js');

/** Every `<section id="…">` on the page, in document order. */
const sectionIds = [...html.matchAll(/<section[^>]*\bid="([^"]+)"/g)]
  .map((m) => m[1])
  .filter((id) => id !== 'chatDrawer');           // a drawer, not a page section

const OUTLINE = ['bento', 'howItWorks', 'howWeTest', 'tryIt', 'contract'];

test('the homepage keeps the approved outline, in order', () => {
  assert.deepStrictEqual(sectionIds, OUTLINE,
    'the homepage sections changed: the approved outline is hero, pillars, '
    + 'how it works, how we test, try it, contract + FAQ, footer');
  const at = (s) => {
    const i = html.indexOf(s);
    assert.ok(i > 0, `${s} is missing from the homepage`);
    return i;
  };
  assert.ok(at('<header class="hero') < at('id="bento"'), 'the hero comes first');
  assert.ok(at('id="contract"') < at('<main class="auth-wrap"'),
    'the sign-up form follows the contract, so a visitor reads it first');
  assert.ok(at('<main class="auth-wrap"') < at('<footer class="site-footer">'));
});

test('no section is left without an id to link to', () => {
  const total = (html.match(/<section\b/g) || []).length;
  assert.strictEqual(total, sectionIds.length + 1,     // +1 for #chatDrawer
    'a <section> without an id cannot be linked to and is invisible here');
});

test('every section heading is translated in all fourteen locales', () => {
  const codes = LANGS.map((l) => l.code);
  assert.strictEqual(codes.length, 14);
  for (const id of OUTLINE) {
    const start = html.indexOf(`id="${id}"`);
    const open = html.lastIndexOf('<section', start);
    const close = html.indexOf('</section>', start);
    const block = html.slice(open, close);
    const label = (block.match(/aria-labelledby="([^"]+)"/) || [])[1];
    assert.ok(label, `#${id} is not labelled by a heading`);
    const h = block.match(new RegExp(`<h2[^>]*id="${label}"[^>]*data-i18n="([^"]+)"`));
    assert.ok(h, `#${id}'s heading #${label} is not translated`);
    const entry = STRINGS[h[1]];
    assert.ok(entry, `i18n defines ${h[1]}`);
    for (const c of codes) assert.ok(entry[c], `${h[1]} is missing ${c}`);
  }
});

test('no homepage section ships hidden waiting for a loader', () => {
  // The index's honesty rule existed for exactly these: a section that is
  // there only once its data loads. The two that did (the trade theater and
  // the leaders board) moved to /track and the footer; a new one is a
  // section whose empty state somebody has to decide.
  const hidden = [...html.matchAll(/<section[^>]*\bid="([^"]+)"[^>]*\shidden/g)]
    .map((m) => m[1])
    .filter((id) => id !== 'chatDrawer');
  assert.deepStrictEqual(hidden, []);
});

test('the page carries no index, and syncPageIndex is a no-op without one', () => {
  assert.doesNotMatch(html, /<nav class="page-index"/,
    'a page index came back: re-add its tests (every entry, both directions, '
    + 'and the hidden-section rule)');
  // app.js is a shared bundle. A landing-page feature that throws elsewhere
  // takes the whole bundle down with it.
  assert.match(appjs, /function syncPageIndex\(\)/);
  const fn = appjs.slice(appjs.indexOf('function syncPageIndex()'));
  assert.match(fn.slice(0, 400), /if \(!nav\) return;/);
});

test('anchored sections clear the sticky topbar', () => {
  // The topbar is position:sticky. Without scroll-margin every jump (#join,
  // #howWeTest) lands with the heading tucked underneath it.
  assert.match(css, /scroll-margin-top:\s*calc\(var\(--topbar-h\)/);
});

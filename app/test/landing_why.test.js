'use strict';
/**
 * Landing trust pillars — what backs the hero's promise. Capability claims
 * only (§4).
 *
 * Until 9 Dec 2026 this was the "Why RUNECLAW is different" band of four
 * pillars (explainable, guarded, non-custodial, verifiable). The owner-
 * approved homepage of that day replaced it with three pillars directly under
 * the hero (the paper Arena, sealed calls, Guardian) and an honest contract
 * that says what the product can and cannot do. "Non-custodial by design"
 * went: it told every visitor they would hold the keys to a live account,
 * and live trading is admin-only.
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');

const index = fs.readFileSync(path.join(__dirname, '..', 'public', 'index.html'), 'utf8');
const { STRINGS, LANGS } = require('../public/js/i18n.js');

function section(id) {
  const at = index.indexOf(`id="${id}"`);
  assert.ok(at > 0, `#${id} is gone`);
  return index.slice(index.lastIndexOf('<section', at), index.indexOf('</section>', at));
}

test('the three pillars are named, high on the page', () => {
  const b = section('bento');
  const heads = [...b.matchAll(/<h3 data-i18n="([^"]+)">([^<]+)<\/h3>/g)].map((m) => [m[1], m[2]]);
  assert.deepStrictEqual(heads, [
    ['bento.arena_h', 'Paper Trading Arena'],
    ['bento.proof_h', 'Provable Calls'],
    ['bento.guard_h', 'Guardian'],
  ]);
  assert.ok(index.indexOf('id="bento"') < index.indexOf('id="howItWorks"'),
    'the pillars come before the explanation');
  assert.doesNotMatch(index, /Non-custodial by design|data-i18n="sec\.why_h"/,
    'the four-pillar band is back with its keyed-live pillar');
});

test('the contract says what it can and cannot do, and the cannot side is the approved four', () => {
  const c = section('contract');
  const cannot = [...c.matchAll(/<li data-i18n="(con\.cannot\d)">([^<]+)<\/li>/g)].map((m) => m[2]);
  assert.deepStrictEqual(cannot, [
    'Promise returns.',
    'Backdate a call.',
    'Delete a losing call.',
    'Trade live for regular users. Live trading is admin-only.',
  ]);
  const can = [...c.matchAll(/<li data-i18n="con\.can\d">/g)];
  assert.ok(can.length >= 3, `the can side lists ${can.length} items`);
});

test('the pillar and contract copy is translated', () => {
  const keys = ['bento.arena_h', 'bento.proof_h', 'bento.guard_h', 'con.h', 'con.can_h', 'con.cannot_h',
    'con.cannot1', 'con.cannot2', 'con.cannot3', 'con.cannot4'];
  for (const k of keys) {
    for (const { code } of LANGS) assert.ok(STRINGS[k] && STRINGS[k][code], `${k} has ${code}`);
  }
  assert.match(index, /i18n(?:-core)?\.js\?v=\d+/);
});

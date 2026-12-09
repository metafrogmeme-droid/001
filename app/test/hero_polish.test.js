'use strict';
/**
 * WEB3-POLISH surface 3 — the landing hero (public/index.html). Browser-only,
 * so source-asserted. The record stat strip and its number-free shimmer
 * skeleton left the hero on 9 Dec 2026 (the record is on /track); the latest
 * sealed call took its place, and the same rule holds for it: its first paint
 * carries no number and no placeholder hash, and no reply leaves it loading.
 * The skeleton and trust-badge styles below stay in the shared stylesheet.
 */

const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');

const html = fs.readFileSync(path.join(__dirname, '..', 'public', 'index.html'), 'utf8');
const css = fs.readFileSync(path.join(__dirname, '..', 'public', 'styles.css'), 'utf8');

test('the hero record strip and its skeleton are gone with the record', () => {
  // The 9 Dec 2026 homepage replaced the record strip (trades, win rate, PF)
  // with the latest sealed call; the record lives on /track. A skeleton left
  // behind with no strip to fill would shimmer forever.
  assert.ok(!html.includes('hero-stat-skel'), 'a hero-stat skeleton is back without its strip');
  assert.ok(!html.includes('id="heroStats"'), 'the record strip is back on the homepage');
});

test('the sealed-call card ships in a number-free loading state', () => {
  // Its first paint is a sentence, not a placeholder hash or a stand-in
  // figure, and the receipt body stays hidden until a real one has loaded.
  const card = html.slice(html.indexOf('<div class="sealed-call" id="latestCall"'),
    html.indexOf('<a class="sc-record small"'));
  assert.ok(card.length > 100, 'the sealed-call card is gone from the hero');
  assert.match(card, /data-state="loading"/);
  assert.match(card, /<p class="sc-status muted" id="lcStatus" data-i18n="home\.lc_loading">[^<0-9]+<\/p>/);
  assert.match(card, /<div class="sc-body" id="lcBody" hidden>/);
  assert.match(card, /<code class="sc-seal" id="lcSeal"><\/code>/,
    'the seal ships empty: no placeholder hash before the read');
});

test('the loading state cannot strand: every reply and every failure resolves it', () => {
  // latest_sealed_call.test.js drives each arm; this pins that none is missing.
  const src = html.slice(html.indexOf("var box = document.getElementById('latestCall');"));
  assert.match(src, /if \(r\.status === 404\) return none\(\);/);
  assert.match(src, /if \(!r\.ok\) return unreadable\(\);/);
  assert.match(src, /return r\.json\(\)\.then\(render, unreadable\);/);
  assert.match(src, /\.catch\(unreadable\);/);
});

test('the hero-stat skeleton is styled and reduced-motion safe', () => {
  assert.match(css, /\.hero-stat-skel \{[\s\S]*animation: shimmer 1\.4s infinite/);
  assert.match(css, /prefers-reduced-motion: reduce\) \{ \.hero-stat-skel \{ animation: none/);
});

test('trust badges gain a staggered entrance and a hover lift', () => {
  assert.match(css, /\.trust-badge \{[\s\S]*animation: rc-badge-in \.5s/);
  assert.match(css, /\.trust-badge:hover \{ color: var\(--text\); transform: translateY\(-1px\)/);
  assert.match(css, /@keyframes rc-badge-in \{ from \{ opacity: 0/);
  // reduced-motion neutralises the entrance
  assert.match(css, /prefers-reduced-motion: reduce\) \{[\s\S]*\.trust-badge \{ animation: none/);
});

test('styles.css cache-buster was bumped so the hero polish ships', () => {
  // A FLOOR, not a range. This was `/styles\.css\?v=1[6-9]/`, which asserts
  // the version is 16-19 — so it passed for exactly four bumps and then failed
  // on the next legitimate one, which is what it did here at v=24. A test that
  // expires teaches people to edit the test to make a build go green, and that
  // habit costs far more than the check is worth.
  const m = html.match(/styles\.css\?v=(\d+)/);
  assert.ok(m, 'index.html no longer versions its stylesheet at all');
  assert.ok(Number(m[1]) >= 16,
    `styles.css is at v=${m[1]}; the hero polish shipped at v=16, so anything `
    + 'below that means a page went back to a sheet without it');
});

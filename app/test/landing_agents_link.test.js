'use strict';
/**
 * Discoverability: the public Strategy-Agent marketplace (/agents) must be
 * reachable AND recognisable from the landing page. It's labelled "Marketplace"
 * (the word visitors look for), linked from both nav blocks + the footer, and
 * linked from the page body — not buried in the nav. Source-asserted so it
 * can't silently regress.
 *
 * Until 9 Dec 2026 the body link was a live preview section of agent cards
 * with their return, win rate and profit factor. The owner-approved homepage
 * of that day dropped figures from the homepage (the hero's record strip went
 * the same way) and links the marketplace from two places in the body: the
 * quick links under How it works, and How we test a strategy, whose gate
 * sheets will live on each agent's page.
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');

const index = fs.readFileSync(path.join(__dirname, '..', 'public', 'index.html'), 'utf8');
const i18n = fs.readFileSync(path.join(__dirname, '..', 'public', 'js', 'i18n.js'), 'utf8');

test('the landing links to the public /agents marketplace in nav + footer', () => {
  // Two nav blocks (primary + mobile menu) + the footer = at least 3 links.
  const links = index.match(/href="\/agents"[^>]*>/g) || [];
  assert.ok(links.length >= 3, `expected /agents linked in nav (x2) + footer, found ${links.length}`);
  // The primary nav link is translatable and labelled "Marketplace". The key
  // is nav.marketplace, NOT nav.agents: the dashboard rail auto-emits
  // data-i18n="nav.<view id>" and has its own "Agents" view, so sharing the
  // key renamed that rail item to "Marketplace" in every non-English locale.
  assert.match(index, /<a href="\/agents" data-i18n="nav\.marketplace">Marketplace<\/a>/);
});

test('the nav link reads "Marketplace" across every locale', () => {
  assert.match(i18n, /'nav\.marketplace':\s*\{\s*en: 'Marketplace'/);
  const m = i18n.match(/'nav\.marketplace':\s*\{([^}]*)\}/);
  assert.ok(m);
  ['es', 'zh', 'pt', 'fr', 'ar'].forEach(function (loc) {
    assert.ok(new RegExp(loc + ':').test(m[1]), 'nav.marketplace missing locale ' + loc);
  });
});

const body = index.slice(index.indexOf('</header>'), index.indexOf('<footer class="site-footer">'));

test('the landing body links the marketplace, not only the nav', () => {
  assert.ok(body.length > 2000, 'the body slice is empty');
  assert.match(body, /<a class="btn btn--ghost btn--sm" href="\/agents">[^\n]*data-i18n="hero\.explore_market">Marketplace<\/span><\/a>/,
    'the quick links under How it works no longer open the marketplace');
  const test_ = body.slice(body.indexOf('id="howWeTest"'), body.indexOf('</section>', body.indexOf('id="howWeTest"')));
  assert.match(test_, /<a href="\/agents" data-i18n="test\.link">/,
    'How we test a strategy no longer links the agents it describes');
});

test('the body\'s marketplace labels are translated across every locale', () => {
  const { STRINGS, LANGS } = require('../public/js/i18n.js');
  for (const key of ['hero.explore_market', 'test.link']) {
    assert.ok(STRINGS[key], 'missing i18n key ' + key);
    for (const { code } of LANGS) assert.ok(STRINGS[key][code], `${key} missing locale ${code}`);
  }
});

test('the homepage prints no agent figures (§4 and the no-figures hero)', () => {
  // The preview fetched /api/public/strategies and printed return, win rate
  // and PF per agent. Those figures live on /agents and each agent's page.
  assert.doesNotMatch(index, /\/api\/public\/strategies/);
  assert.doesNotMatch(index, /id="marketplaceCards"/);
});

test('the i18n cache-buster was bumped so the new labels ship', () => {
  const m = index.match(/i18n(?:-core)?\.js\?v=(\d+)/);
  assert.ok(m && Number(m[1]) >= 3, 'i18n cache-buster is bumped past the baseline');
});

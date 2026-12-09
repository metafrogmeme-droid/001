/**
 * Landing conversion pass: trust-badge objection-killers, a "verified" chip on
 * the hero proof strip, and a sticky mobile CTA. Static HTML/CSS, so verified by
 * source assertion. Also guards §4: the additions add no dollar figure to the
 * public page.
 *
 * The 9 Dec 2026 homepage (owner-approved) replaced the badge row and the
 * record strip with the latest sealed call. The badges "Non-custodial — you
 * hold the keys" and "Withdrawal-disabled API keys" offered every visitor a
 * keyed live account under a sub-headline that now says "No keys", with live
 * trading admin-only; the one badge that was a checkable property, "Sealed
 * before the outcome", is the sealed-call card's own line.
 */

const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');

const html = fs.readFileSync(path.join(__dirname, '..', 'public', 'index.html'), 'utf8');
const css = fs.readFileSync(path.join(__dirname, '..', 'public', 'styles.css'), 'utf8');
const hero = html.slice(html.indexOf('<header class="hero'), html.indexOf('</header>'));

test('the hero\'s trust claim is the sealed call\'s own, checkable property', () => {
  assert.ok(hero.length > 500, 'the hero header is gone');
  const card = hero.slice(hero.indexOf('id="latestCall"'));
  assert.match(card, /<span data-i18n="lp\.tb_sealed">Sealed before the outcome<\/span>/,
    'the sealed-call card no longer says its call was sealed before the outcome');
  assert.match(card, /id="lcVerify"[^>]*>Verify this call</, 'and offers no way to check it');
  // The keyed-live badges contradict "No keys" and admin-only live trading.
  assert.doesNotMatch(hero, /Non-custodial|Withdrawal-disabled|<ul class="trust-badges"/);
  assert.match(html, /href="\/proof"/, 'the fill evidence is still linked from the page');
});

test('the hero makes no claim that an admin gates live trading', () => {
  // True until PER_USER_LIVE_ENABLED ships on; false the moment it does, and
  // it appeared in three places. Live runs on the trader's OWN keys now, so
  // "operator approval" would send a member to someone who cannot help them.
  assert.doesNotMatch(html, /operator approval/i);
});

test('the hero carries no verdict chip and links the record it no longer prints', () => {
  // A green "verified" chip on the profit factor was a verdict; the strip it
  // sat on is gone, and the record (profit factor below 1 included) is on
  // /track, linked by name.
  assert.doesNotMatch(hero, /chip--up|✓ verified/);
  assert.match(hero, /href="\/track" data-i18n="home\.lc_record">See the full record</);
});

test('a sticky mobile CTA links to the sign-up panel', () => {
  assert.match(html, /class="mobile-cta" href="#auth-panel"/);
});

test('conversion styles are defined and mobile-CTA is desktop-hidden', () => {
  assert.match(css, /\.trust-badges\b/);
  assert.match(css, /\.trust-badge\b/);
  assert.match(css, /\.mobile-cta \{ display: none; \}/);
  assert.match(css, /@media \(max-width: 639px\)[\s\S]*\.mobile-cta/);
});

test('§4: the hero adds no dollar figure', () => {
  // The badge row this checked is gone; the whole hero is checked instead.
  const visible = hero.replace(/<!--[\s\S]*?-->/g, '');
  assert.ok(visible.length > 500, 'the hero slice is empty: the check would pass against nothing');
  assert.ok(!visible.includes('$'), 'the hero must be percent/ratio only, no $');
});

'use strict';
/**
 * Landing promotion for the Paper Trading Arena — the growth on-ramp gets an
 * explore link, the lead pillar and the "Arena sandbox" column of Try it,
 * fully translated. §4: the band
 * sells the mechanism (same stake, percent ranking, anonymous handles) and
 * shows no dollar figures on this public surface.
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');

const index = fs.readFileSync(path.join(__dirname, '..', 'public', 'index.html'), 'utf8');
// The hero stayed on the landing page when /explore was split out, so
// hero assertions read index.html while section assertions read explore.
const landing = require('node:fs').readFileSync(
  require('node:path').join(__dirname, '..', 'public', 'index.html'), 'utf8');
const i18n = fs.readFileSync(path.join(__dirname, '..', 'public', 'js', 'i18n.js'), 'utf8');

test('the explore row links the Arena', () => {
  // The row MOVED out of the hero (2026-08-17). Seven competing actions above
  // the fold was the top finding of an external review and the operator's
  // stated priority 1, so the five feature pills now live in #howItWorks,
  // where a menu is what the reader wants.
  //
  // What this test protects is REACHABILITY — that the Arena is linked from
  // the landing page at all — not the row's address. Pinning the hero pinned
  // a layout decision as though it were the requirement.
  const row = index.slice(index.indexOf('class="how-explore"'));
  const cut = row.slice(0, row.indexOf('</section>'));
  assert.match(cut, /href="\/arena"/);
  assert.match(cut, /data-i18n="hero\.explore_arena"/);
});

test('the Arena sandbox sells the mechanism and links the tool', () => {
  // Since 9 Dec 2026 the Arena band is the "Arena sandbox" column of "Try
  // it", and the mechanism (one stake for everyone, the leverage cap,
  // liquidations, following an agent) is the lead pillar's own fact list,
  // directly under the hero; bento_claims.test.js derives its figures.
  const at = index.indexOf('id="tryIt"');
  assert.ok(at > 0, 'Try it is gone');
  const cut = index.slice(at, index.indexOf('</section>', at));
  const col = cut.slice(cut.indexOf('id="arenaTease"'));
  assert.ok(cut.indexOf('id="arenaTease"') > 0, 'the Arena sandbox left Try it');
  for (const k of ['try.arena_h', 'try.arena_p', 'try.arena_cta']) {
    assert.ok(col.includes(`data-i18n="${k}"`), `the sandbox column lost ${k}`);
  }
  assert.match(col, /href="\/arena#sandboxPanel"/);
  assert.match(col, /href="\/arena"/);
  const bento = index.slice(index.indexOf('id="bento"'), index.indexOf('</section>', index.indexOf('id="bento"')));
  for (const k of ['bento.arena_f1', 'bento.arena_f2', 'bento.arena_f3']) {
    assert.ok(bento.includes(`data-i18n="${k}"`), `the lead pillar lost ${k}`);
  }
  // §4: the public band shows no dollar amounts
  assert.ok(!/\$\s?\d/.test(cut) && !/\$\s?\d/.test(bento), 'no $-amount in the arena copy');
});

test('every arena key ships all six locales + cache-buster bumped', () => {
  for (const key of ['hero.explore_arena', 'try.arena_h', 'try.arena_p', 'try.arena_cta', 'sec.arena_cta',
    'bento.arena_f1', 'bento.arena_f2', 'bento.arena_f3']) {
    const line = i18n.split('\n').find(l => l.includes(`'${key}'`));
    assert.ok(line, `i18n has ${key}`);
    for (const loc of ['en:', 'es:', 'zh:', 'pt:', 'fr:', 'ar:']) {
      assert.ok(line.includes(loc), `${key} has ${loc}`);
    }
  }
  const m = index.match(/i18n(?:-core)?\.js\?v=(\d+)/);
  assert.ok(m && Number(m[1]) >= 12, 'i18n cache-buster >= 12');
});

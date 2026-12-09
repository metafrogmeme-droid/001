'use strict';
/**
 * The doors, the trim that replaced them, and the promise both made: moved,
 * never traded away.
 *
 * The five doors (Evidence, Play, Trade, Protection, Story) were added to a
 * fourteen-section homepage so a first-time visitor had a next step, and they
 * REMOVED NOTHING. This file's load-bearing assertion was never "the doors
 * exist"; it was "everything that was there before is still there".
 *
 * The 9 Dec 2026 homepage (owner-approved) did the full restructure the doors
 * stood in for: hero, three pillars, how it works, how we test, try it, the
 * honest contract, footer. The doors went with the catalogue they summarised.
 * The promise is the same and is now a LEDGER: every section the homepage
 * carried before that day is listed below with where it lives now, and each
 * entry is asserted against that page. A row cannot be dropped to get green
 * without the diff showing a section disappear from the ledger.
 */

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const PUB = path.join(__dirname, '..', 'public');
const read = (f) => fs.readFileSync(path.join(PUB, f), 'utf8');
const html = read('index.html');

/** The homepage's sections as of 8 Dec 2026, and where each one lives now. */
const LEDGER = [
  // Still on the homepage.
  { id: 'bento', page: 'index.html' },
  { id: 'howItWorks', page: 'index.html' },
  { id: 'askTease', page: 'index.html', within: 'tryIt' },
  { id: 'arenaTease', page: 'index.html', within: 'tryIt' },
  { id: 'mindTease', page: 'index.html', within: 'tryIt' },
  // Moved whole to another page.
  { id: 'venuesTease', page: 'explore.html' },
  { id: 'theaterSection', page: 'track.html' },
  { id: 'botchain', page: 'proof.html' },
  // Merged: the three "sealed" blocks became step 2 of How it works, which
  // keeps the daily-root strip and links /provable and /roots.
  { id: 'provableTease', mergedInto: 'howItWorks', keeps: ['id="rootStrip"', 'href="/provable"', 'href="/roots"'] },
  // Teasers of pages that exist on their own: the page stays, linked.
  { id: 'boardTease', linkedPage: '/leaderboard' },
  { id: 'marketplaceTease', linkedPage: '/agents' },
  // A static pitch with no loader and no link. Its claims are the pillars and
  // the contract now; its "you hold the keys" card offered every member a
  // live account, which live trading being admin-only retired.
  { id: 'whyTease', mergedInto: 'contract', keeps: ['data-i18n="con.can4"'] },
  // The doors: each destination stays one click from the homepage.
  { id: 'doorsTease', linkedPage: ['/proof', '/arena', '/dashboard', '/guardian', '/letter'] },
];

function sectionBody(page, id) {
  const at = page.indexOf(`id="${id}"`);
  assert.ok(at > 0, `#${id} is missing`);
  const open = page.lastIndexOf('<section', at);
  const close = page.indexOf('</section>', at);
  assert.ok(open >= 0 && close > at, `#${id} is not inside a section`);
  return page.slice(open, close);
}

test('every section the homepage carried still exists somewhere', () => {
  for (const row of LEDGER) {
    if (row.page) {
      const page = read(row.page);
      assert.match(page, new RegExp(`id="${row.id}"`), `${row.id} must survive on ${row.page}`);
      if (row.page !== 'index.html') {
        assert.ok(!html.includes(`id="${row.id}"`), `${row.id} is on BOTH pages — the move duplicated it`);
      }
      if (row.within) {
        assert.ok(sectionBody(html, row.within).includes(`id="${row.id}"`),
          `${row.id} should sit inside #${row.within}`);
      }
    } else if (row.mergedInto) {
      const body = sectionBody(html, row.mergedInto);
      for (const k of row.keeps) {
        assert.ok(body.includes(k), `#${row.mergedInto} lost ${k}, which carried #${row.id}`);
      }
    } else {
      for (const href of [].concat(row.linkedPage)) {
        assert.ok(html.includes(`href="${href}"`), `the homepage no longer links ${href} (was #${row.id})`);
        assert.ok(fs.existsSync(path.join(PUB, `${href.slice(1)}.html`)), `${href} has no page`);
      }
    }
  }
});

test('the ledger covers every section the homepage had, and nothing else', () => {
  // The old homepage's ids, as the commit before the restructure shipped them.
  const before = ['bento', 'venuesTease', 'howItWorks', 'mindTease', 'whyTease',
    'provableTease', 'doorsTease', 'askTease', 'theaterSection', 'boardTease',
    'marketplaceTease', 'arenaTease', 'botchain'];
  assert.deepStrictEqual(LEDGER.map((r) => r.id).sort(), before.slice().sort());
});

test('the pitches that moved to /explore earlier are still there and only there', () => {
  const explore = read('explore.html');
  for (const id of ['strengthTease', 'guardianTease', 'duelTease', 'pathTease', 'loopTease']) {
    assert.match(explore, new RegExp(`id="${id}"`), `${id} must survive on /explore`);
    assert.ok(!html.includes(`id="${id}"`), `${id} is on BOTH pages`);
  }
  assert.match(html, /href="\/explore"/, 'the homepage must offer the way to them');
});

test('the pinned surfaces still appear at least twice on the page', () => {
  // discoverability.test.js owns this rule; asserted here too because a trim
  // is the change most likely to tempt someone into thinning the nav.
  for (const href of ['/dashboard', '/track', '/proof', '/leaderboard', '/letter']) {
    const hits = html.split(`href="${href}"`).length - 1;
    assert.ok(hits >= 2, `${href} appears ${hits}x, floor is 2`);
  }
});

test('no dollar figure reaches this public surface', () => {
  // Public pages carry percent, ratio and count only.
  const visible = html.replace(/<script[\s\S]*?<\/script>/g, '').replace(/<!--[\s\S]*?-->/g, '');
  assert.ok(!/\$\s?\d/.test(visible), 'no dollar amounts on a public surface');
});

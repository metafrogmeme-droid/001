'use strict';
/**
 * The first line a visitor reads named one exchange.
 *
 * The old hero strip did this:
 *
 *     eb.removeAttribute('data-i18n');   // honest mode beats the static copy
 *     eb.textContent = (d.mode === 'LIVE' ? 'Live' : 'Paper mode')
 *       + ' · Bitget USDT-M futures · every trade recorded';
 *
 * It STRIPPED the translated copy and overwrote it with a hardcoded single
 * exchange, so the page contradicted itself above the fold. The fix was a
 * named renderer, `heroEyebrow`, that kept two facts apart: `venue` (where
 * THIS RECORD was traded, genuinely Bitget) and `venues_connectable` (counted
 * from `app/lib/venues.js`).
 *
 * The 9 Dec 2026 homepage (owner-approved) removed that strip outright: the
 * hero now carries the latest sealed call, and the record, its venue and its
 * age live on /track, linked "See the full record". So the renderer and its
 * eight extraction tests have no subject any more. What still has one:
 *
 *   - the original defect must not come back: nothing on the homepage may
 *     strip the hero's translated copy or print one exchange as the product;
 *   - the record's venue is still said, where the record is, from the
 *     payload's own field rather than retyped;
 *   - the payload's count is still the real venue list.
 */

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { codeOnly } = require('./helpers/code_only');

const PUBLIC = path.join(__dirname, '..', 'public');
const INDEX = fs.readFileSync(path.join(PUBLIC, 'index.html'), 'utf8');
const TRACK = fs.readFileSync(path.join(PUBLIC, 'track.html'), 'utf8');
const { VENUES } = require('../lib/venues');

function scripts(html) {
  const out = [];
  const re = /<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/g;
  let m;
  while ((m = re.exec(html))) out.push(codeOnly(m[1]));
  return out.join('\n');
}

function hero(html) {
  const start = html.indexOf('<header class="hero');
  assert.ok(start > 0, 'the homepage has no hero header');
  const end = html.indexOf('</header>', start);
  assert.ok(end > start, 'the hero header never closes');
  return html.slice(start, end);
}

test('no homepage script overwrites translated copy with an exchange name', () => {
  const js = scripts(INDEX);
  assert.doesNotMatch(js, /Bitget USDT-M futures/,
    'a script on the homepage types a single exchange as the product again');
  assert.doesNotMatch(js, /\.hero[^'"]*eyebrow/,
    'a script reaches into a hero eyebrow again: the strip it fed was removed');
});

test('the hero names no single exchange', () => {
  const h = hero(INDEX).replace(/<!--[\s\S]*?-->/g, '');
  assert.doesNotMatch(h, /Bitget/,
    'the hero names one exchange: to a reader who stops there, the product is '
    + 'a single-venue bot');
});

test('/track says which venue the RECORD is from, from the payload', () => {
  // The opposite failure. These are the operator's real trades on a real
  // exchange; the page beside them must name it, and from the payload's own
  // field so a change of venue is not a stale string.
  assert.match(TRACK, /<span id="venue">[^<]+<\/span>/,
    '/track lost the line that names the record\'s venue');
  const start = TRACK.indexOf("if (d.venue) $('venue').textContent = d.venue;");
  assert.ok(start > 0, '/track no longer fills the venue from the payload');
  // Drive the one line: a payload venue replaces the static copy, and a
  // payload without one leaves the static copy rather than blanking it.
  const line = TRACK.slice(start, TRACK.indexOf('\n', start));
  for (const [d, want] of [
    [{ venue: 'Bitget USDT-M perpetuals' }, 'Bitget USDT-M perpetuals'],
    [{ venue: 'Other venue' }, 'Other venue'],
    [{}, 'static'],
  ]) {
    const el = { textContent: 'static' };
    const ctx = { d, $: () => el };
    vm.createContext(ctx);
    vm.runInContext(line, ctx);
    assert.strictEqual(el.textContent, want);
  }
});

test('the count the server sends is the real venue list, not a typed number', () => {
  const src = fs.readFileSync(
    path.join(__dirname, '..', 'routes', 'track.js'), 'utf8');
  assert.match(src, /venues_connectable:\s*VENUES\.length/,
    'the payload types a venue count instead of counting the list — the number '
    + 'and the list will disagree the first time a venue is added');
  assert.ok(VENUES.length > 1,
    'app/lib/venues.js lists one venue or fewer');
});

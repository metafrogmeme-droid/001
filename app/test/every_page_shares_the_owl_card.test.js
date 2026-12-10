'use strict';
/**
 * A pasted link to the site unfurls as ONE card: the RUNECLAW owl
 * (`/img/og-runeclaw-mascot-v2.png`, drawn by `scripts/social_card.py`).
 *
 * The card it replaced, `og_image_1200x630.jpg`, was a diagram banner whose
 * chips read "RISK SAFE" and "PAPER SAFE". The new card has a NEW path
 * because X caches a preview by image URL: a new picture at the old URL
 * would keep showing the old one.
 *
 * What the card SAYS is held in Python, where its strings can be read
 * (`tests/test_the_social_card_says_nothing_it_may_not.py`). This file holds
 * the pages to it:
 *   - the file is a 1200x630 PNG the site serves;
 *   - `/` and `/pricing` name it in both og:image and twitter:image;
 *   - every static og:image / twitter:image on a page in app/public is a card
 *     from a closed list, and every listed card is still used;
 *   - nothing the website or the marketing site serves names the old file;
 *   - each og:image strip in server.js (the live frame card takes over the
 *     unfurl, and scrapers read the FIRST og:image) still matches the static
 *     line on the page it serves. A strip that misses leaves two og:images,
 *     and the static one wins.
 */

const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');
const { codeOnly } = require('./helpers/code_only');

const APP = path.join(__dirname, '..');
const REPO = path.join(APP, '..');
const PUB = path.join(APP, 'public');
const CARD = '/img/og-runeclaw-mascot-v2.png';
const CARD_URL = 'https://www.humanoid-traders.com' + CARD;
const OLD = 'og_image_1200x630';

// The static share cards a page in app/public may name. (The Pi app keeps its
// own card, pi_og_1200x630.jpg, named by routes/piapp.js and routes/dogeapp.js
// rather than by a page here: a different picture, not the diagram.)
const CARDS = [CARD_URL];

const read = (p) => fs.readFileSync(p, 'utf8');
const stripHtmlComments = (s) => s.replace(/<!--[\s\S]*?-->/g, (m) => m.replace(/[^\n]/g, ' '));

function walk(dir, keep, out = []) {
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    if (e.name === 'node_modules' || e.name.startsWith('.')) continue;
    const p = path.join(dir, e.name);
    if (e.isDirectory()) walk(p, keep, out);
    else if (keep(e.name)) out.push(p);
  }
  return out;
}

function shareImages(html) {
  const out = [];
  const re = /<meta\s+(?:property="og:image"|name="twitter:image")\s+content="([^"]*)"/g;
  for (const m of stripHtmlComments(html).matchAll(re)) out.push(m[1]);
  return out;
}

test('the card is a 1200x630 PNG under app/public', () => {
  const file = path.join(PUB, CARD);
  assert.ok(fs.existsSync(file), `${CARD} is named by the pages but not on disk`);
  const b = fs.readFileSync(file);
  assert.deepStrictEqual([...b.subarray(0, 8)], [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a], 'not a PNG');
  assert.strictEqual(b.subarray(12, 16).toString('ascii'), 'IHDR');
  assert.strictEqual(b.readUInt32BE(16), 1200, 'width');
  assert.strictEqual(b.readUInt32BE(20), 630, 'height');
});

test('/ and /pricing name the owl card in og:image and twitter:image', () => {
  for (const page of ['index.html', 'pricing.html']) {
    const html = read(path.join(PUB, page));
    assert.ok(html.includes(`<meta property="og:image" content="${CARD_URL}">`), `${page} og:image`);
    assert.ok(html.includes(`<meta name="twitter:image" content="${CARD_URL}">`), `${page} twitter:image`);
    assert.deepStrictEqual(shareImages(html), [CARD_URL, CARD_URL], `${page} names one card, twice`);
  }
});

test('every static share image in app/public is a listed card, and every listed card is used', () => {
  const used = new Set();
  for (const f of fs.readdirSync(PUB).filter((n) => n.endsWith('.html'))) {
    for (const src of shareImages(read(path.join(PUB, f)))) {
      if (src.includes('__')) continue; // a placeholder a route fills in at request time
      assert.ok(CARDS.includes(src), `${f} names a share image off the list: ${src}`);
      used.add(src);
    }
  }
  for (const c of CARDS) assert.ok(used.has(c), `${c} is listed but no page names it`);
});

test('nothing the website or the marketing site serves names the old banner', () => {
  const sources = [
    ...walk(PUB, (n) => /\.(html|js|json|txt|xml|webmanifest)$/.test(n)),
    ...walk(path.join(APP, 'templates'), (n) => n.endsWith('.html')),
    ...walk(path.join(APP, 'content'), (n) => n.endsWith('.html')),
    ...walk(path.join(APP, 'routes'), (n) => n.endsWith('.js')),
    ...walk(path.join(APP, 'lib'), (n) => n.endsWith('.js')),
    path.join(APP, 'server.js'),
    ...walk(path.join(REPO, 'website'), (n) => n.endsWith('.html')),
  ];
  assert.ok(sources.length > 300, `the walk found only ${sources.length} files`);
  const hits = [];
  for (const p of sources) {
    const raw = read(p);
    const code = p.endsWith('.js') ? codeOnly(raw) : stripHtmlComments(raw);
    if (code.includes(OLD)) hits.push(path.relative(REPO, p));
  }
  assert.deepStrictEqual(hits, [], 'these still name the old diagram banner');
  // The other arm: the same walk does find the card's name where pages carry it.
  const naming = sources.filter((p) => read(p).includes(CARD));
  assert.ok(naming.length > 40, `only ${naming.length} served files name the card`);
});

test('each og:image strip in server.js removes the static card from the page it serves', () => {
  const srv = codeOnly(read(path.join(APP, 'server.js')));
  const pages = { "app.get('/leaderboard'": 'leaderboard.html', "app.get('/arena'": 'arena.html', "app.get('/trader/:handle'": 'trader.html' };
  for (const [route, page] of Object.entries(pages)) {
    const at = srv.indexOf(route);
    assert.ok(at >= 0, `${route} is not in server.js`);
    const end = srv.indexOf('\n});', at);
    const block = srv.slice(at, end);
    const lits = [...block.matchAll(/\.replace\((\/<meta property="og:image"[^\n]*?\/)\s*,\s*''\)/g)];
    assert.strictEqual(lits.length, 1, `${route} has ${lits.length} og:image strips`);
    const body = lits[0][1];
    const re = new RegExp(body.slice(1, body.lastIndexOf('/')));
    const html = read(path.join(PUB, page));
    const ogImages = (s) => (s.match(/<meta property="og:image"[^>]*>/g) || []);
    assert.deepStrictEqual(ogImages(html), [`<meta property="og:image" content="${CARD_URL}">`],
      `${page} carries the card as its one static og:image`);
    const stripped = html.replace(re, '');
    assert.deepStrictEqual(ogImages(stripped), [],
      `${route}: the strip does not match ${page}'s static og:image, so a scraper reads the static card first`);
    const twitter = (s) => (s.match(/<meta name="twitter:image"[^>]*>/g) || []);
    assert.deepStrictEqual(twitter(stripped), twitter(html), `${route}: the strip touches only og:image`);
  }
});

'use strict';
/**
 * A pasted link to the site unfurls as ONE card: the RUNECLAW owl in its
 * Christmas hat (`/img/og-runeclaw-owl-xmas.jpg`), the picture the owner
 * approved on 10 Dec 2026, pinned by SHA-256 in `scripts/social_card.py`
 * (`CARD_SHA256`). The drawn card, `/img/og-runeclaw-mascot-v2.png`, stays
 * on disk as the evergreen card for after the season; no page names it.
 *
 * The card it replaced, at `og_image_1200x630.jpg`, was a diagram banner
 * whose chips read "RISK SAFE" and "PAPER SAFE". Pages name the card at a
 * NEW path because X caches a preview by image URL. The old path now holds
 * the same card as a JPEG, for previews other people built from it.
 *
 * What the card SAYS, and that both files are that card, is held in Python,
 * where an image can be decoded and its strings read
 * (`tests/test_the_social_card_says_nothing_it_may_not.py`). This file holds
 * the pages to it:
 *   - the card is a 1200x630 JPEG, and the old path holds the same bytes on both sites;
 *   - `/`, `/pricing`, `/leaderboard`, `/docs` (and each docs page),
 *     `/privacy` and `/terms` name it in og:image and twitter:image;
 *   - every page in app/public that a search engine may index names it, or
 *     is filled by a route that names it (a named list, two-way);
 *   - every static share image in app/public is a card from a closed list;
 *   - no share tag names the old path, and nothing else does but the named
 *     places that keep serving it;
 *   - where a live card takes over the unfurl (/leaderboard, /arena,
 *     /trader, /call), the static owl's og:image goes, because scrapers read
 *     the FIRST og:image. A strip that misses leaves two, and the owl wins.
 */

const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');
const { codeOnly } = require('./helpers/code_only');

const APP = path.join(__dirname, '..');
const REPO = path.join(APP, '..');
const PUB = path.join(APP, 'public');
const CARD = '/img/og-runeclaw-owl-xmas.jpg';
const CARD_URL = 'https://www.humanoid-traders.com' + CARD;
const OLD = 'og_image_1200x630';

// The static share cards a page in app/public may name. (The Pi app keeps its
// own card, pi_og_1200x630.jpg, named by routes/piapp.js and routes/dogeapp.js
// rather than by a page here: a different picture, not the diagram.)
const CARDS = [CARD_URL];

// Indexable pages in app/public whose head a route fills in at request time.
const FILLED_BY_A_ROUTE = {
  'strategy.html': 'agent_seo.js writes its og tags; its DEFAULT_IMAGE is the card (asserted below)',
};

// Code that still names the old path, and why. Two-way: a listed file that
// stops naming it fails, so the list cannot outlive its reason.
const KEEPS_THE_OLD_PATH = {
  'app/lib/memeclaw_host.js': "Memeclaw's domain keeps answering the old path; it is the same card now",
};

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

function assertNamesTheCard(html, where) {
  assert.ok(html.includes(`<meta property="og:image" content="${CARD_URL}">`), `${where}: og:image`);
  assert.ok(html.includes(`<meta name="twitter:image" content="${CARD_URL}">`), `${where}: twitter:image`);
  assert.ok(html.includes('<meta name="twitter:card" content="summary_large_image">'), `${where}: a large card`);
  assert.deepStrictEqual(shareImages(html), [CARD_URL, CARD_URL], `${where} names one card, twice`);
}

/** Width and height from a JPEG's start-of-frame segment. */
function jpegSize(b) {
  assert.deepStrictEqual([b[0], b[1]], [0xff, 0xd8], 'not a JPEG');
  let i = 2;
  while (i < b.length) {
    assert.strictEqual(b[i], 0xff, 'JPEG segment');
    const marker = b[i + 1];
    const len = b.readUInt16BE(i + 2);
    if (marker >= 0xc0 && marker <= 0xc3) return { height: b.readUInt16BE(i + 5), width: b.readUInt16BE(i + 7) };
    i += 2 + len;
  }
  throw new Error('no start-of-frame segment');
}

test('the card is a 1200x630 JPEG, and the old path holds the same card on both sites', () => {
  const file = path.join(PUB, CARD);
  assert.ok(fs.existsSync(file), `${CARD} is named by the pages but not on disk`);
  const b = fs.readFileSync(file);
  assert.deepStrictEqual(jpegSize(b), { width: 1200, height: 630 });
  const app = fs.readFileSync(path.join(PUB, OLD + '.jpg'));
  const site = fs.readFileSync(path.join(REPO, 'website', OLD + '.jpg'));
  assert.deepStrictEqual(jpegSize(app), { width: 1200, height: 630 });
  assert.ok(app.equals(site), 'the two copies of the old path differ');
  assert.ok(app.equals(b), 'the old path does not hold the card');
});

test('/, /pricing and /leaderboard name the owl card in og:image and twitter:image', () => {
  for (const page of ['index.html', 'pricing.html', 'leaderboard.html']) {
    assertNamesTheCard(read(path.join(PUB, page)), page);
  }
});

test('/docs, and every docs page built from its shell, name the owl card', () => {
  const docs = require('../lib/docs_pages');
  const shell = docs.pageShell();
  assert.strictEqual(shell.status, 200);
  assertNamesTheCard(shell.html, '/docs');
  const faq = docs.pageShell('faq');
  assert.strictEqual(faq.status, 200, 'docs/faq is a page');
  assert.ok(faq.html.includes('<link rel="canonical" href="https://www.humanoid-traders.com/docs/faq">'),
    'the page shell is the per-page one, not the bare shell');
  assertNamesTheCard(faq.html, '/docs/faq');
});

test('/privacy and /terms name the owl card', () => {
  const legal = require('../routes/legal');
  for (const slug of legal.PAGES) {
    assertNamesTheCard(legal.render(legal.readPage(slug)), '/' + slug);
  }
});

test('every page in app/public that may be indexed names the card, or a route fills it', () => {
  const filled = new Set();
  for (const f of fs.readdirSync(PUB).filter((n) => n.endsWith('.html'))) {
    const html = read(path.join(PUB, f));
    if (/<meta name="robots" content="[^"]*noindex/i.test(html)) continue;
    if (FILLED_BY_A_ROUTE[f]) {
      assert.deepStrictEqual(shareImages(html), [], `${f} is listed as route-filled but carries its own tags`);
      filled.add(f);
      continue;
    }
    assert.ok(shareImages(html).includes(CARD_URL), `${f} may be indexed and names no share card`);
  }
  for (const f of Object.keys(FILLED_BY_A_ROUTE)) assert.ok(filled.has(f), `${f} is listed but not found`);
  // strategy.html, as the route serves it: agent_seo fills the marker, for a
  // known agent and for the generic card alike.
  const seo = require('../lib/agent_seo');
  const shell = read(path.join(PUB, 'strategy.html'));
  assert.ok(shell.includes(seo.MARKER), 'strategy.html carries the marker agent_seo fills');
  const origin = 'https://www.humanoid-traders.com';
  for (const agent of [{ name: 'Scalper', tagline: 'Fast in, fast out.' }, null]) {
    assertNamesTheCard(seo.injectAgentMeta(shell, agent, origin, 'scalper'), `strategy.html (${agent ? 'agent' : 'generic'})`);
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

test('no share tag names the old path, and only the named places still do', () => {
  const sources = [
    ...walk(PUB, (n) => /\.(html|js|json|txt|xml|webmanifest)$/.test(n)),
    ...walk(path.join(APP, 'templates'), (n) => n.endsWith('.html')),
    ...walk(path.join(APP, 'content'), (n) => n.endsWith('.html')),
    ...walk(path.join(APP, 'routes'), (n) => n.endsWith('.js')),
    ...walk(path.join(APP, 'lib'), (n) => n.endsWith('.js')),
    path.join(APP, 'server.js'),
    ...walk(path.join(REPO, 'website'), (n) => n.endsWith('.html')),
    path.join(REPO, 'site', 'prerender.js'),
    path.join(REPO, 'dashboard_static', 'index.html'),
  ];
  assert.ok(sources.length > 300, `the walk found only ${sources.length} files`);
  const hits = [];
  for (const p of sources) {
    const raw = read(p);
    const code = p.endsWith('.js') ? codeOnly(raw) : stripHtmlComments(raw);
    if (code.includes(OLD)) hits.push(path.relative(REPO, p));
    for (const src of shareImages(raw)) {
      assert.ok(!src.includes(OLD), `${path.relative(REPO, p)} names the old path in a share tag`);
    }
  }
  assert.deepStrictEqual(hits.sort(), Object.keys(KEEPS_THE_OLD_PATH).sort(),
    'the files that name the old path are not the listed ones');
  // The other arm: the same walk does find the card's name where pages carry it.
  const naming = sources.filter((p) => read(p).includes(CARD));
  assert.ok(naming.length > 50, `only ${naming.length} served files name the card`);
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

test('/call: the receipt card replaces the owl when it injects, and the owl stays when it cannot', () => {
  const { callPage } = require('../lib/frame_meta');
  const html = read(path.join(PUB, 'call.html'));
  assertNamesTheCard(html, 'call.html');
  const receipt = 'https://frames.example/api/frame/call/sig%3Aabc-123/image';
  const out = callPage(html, 'sig:abc-123', 'https://frames.example');
  assert.deepStrictEqual(shareImages(out), [receipt], 'the receipt card is the only image a scraper finds');
  assert.ok(!/og:image:(width|height)/.test(out), "the owl's size does not describe the receipt card");
  assert.ok(out.includes('<meta name="twitter:card" content="summary_large_image">'), 'a large card on X');
  // The other arm: no injection, the page as it is, owl and all.
  assert.strictEqual(callPage(html, '<script>', 'https://frames.example'), html);
  assert.strictEqual(callPage(html, 'sig:abc-123', ''), html);
  const srv = codeOnly(read(path.join(APP, 'server.js')));
  const at = srv.indexOf("app.get('/call/:key'");
  assert.ok(srv.slice(at, srv.indexOf('\n});', at)).includes(".callPage(html, req.params.key, origin)"),
    '/call serves callPage');
});

'use strict';
/**
 * /atlas: the RUNECLAW x ATLAS integration PREVIEW page.
 *
 * A draft for the owner's review. It is served to anyone who has the address
 * and offered to nobody: no page links it, the sitemap does not list it,
 * robots.txt disallows it and its own head says noindex, nofollow.
 *
 * ONE SOURCE FOR THE WORDS. Marketing's copy arrives as slots.json, kept here
 * as fixtures/atlas_slots.json. The page is hand-bound HTML, so this file
 * holds the two together both ways:
 *   - every slot (text, label, title, alt, table cell) is on the page,
 *     verbatim, inside the section the slot belongs to;
 *   - the seven sections carry no words that are NOT a slot, apart from the
 *     table's three column heads and the site's own footer line (NOT_A_SLOT).
 *     A sentence typed straight into the page fails until it is a slot
 *     Marketing wrote.
 *
 * THE COPY RULES, checked on the page as served (visible text, title, meta
 * description, alt text) and on the page's own CSS, class names and comments:
 *   - the wording rule of 7 December 2026 (public_copy_wording.test.js): the
 *     s-word and every word built on it are out. The page says "guardrails",
 *     "pre-trade risk gate", "checks". The word is spelled in two halves below
 *     so this file passes its own check.
 *   - no token, price, ticker, sale, yield or earnings wording; no dates or
 *     timelines; no volume figures. The only digits on the page are the
 *     virtual balance, the two pillar numbers and the 8481 of "ERC-8481".
 *   - the paper book is perps-only and its balance is in vUSDT (the revision
 *     of 18 December 2026): the page never writes a bare "USDT", and it
 *     names spot only as something the ATLAS venue offers.
 *   - no claim of a live ATLAS integration, a partnership or an endorsement:
 *     those words appear only in the sentences that deny them.
 *   - what waits on ATLAS reads "Pending". No server address. One contact,
 *     mailto:info@humanoid-traders.com, and no link off the site.
 * Each rule has its other arm: the same checker is run over a sentence that
 * breaks it, so a checker that matches nothing cannot pass for a clean page.
 *
 * NOT CHECKED HERE: whether the copy is TRUE of the code. The slots are
 * bound as written. The 18 December 2026 revision rewrote nine places where
 * the first draft said more than the code does (pull request #852 lists
 * them); keeping the two in step is still a review, not this file.
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const { spawn } = require('node:child_process');
const { findChromium } = require('./helpers/find_chromium');

const APP = path.join(__dirname, '..');
const REPO = path.join(APP, '..');
const PUB = path.join(APP, 'public');
const PAGE_FILE = path.join(PUB, 'atlas.html');
const SLOTS = require('./fixtures/atlas_slots.json');
const PORT = 18783;

const html = fs.readFileSync(PAGE_FILE, 'utf8');

// ── Reading the page ────────────────────────────────────────────────────────

const decode = (s) => s.replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>')
  .replace(/&quot;/g, '"').replace(/&#39;/g, "'");
const squash = (s) => s.replace(/\s+/g, ' ').trim();

/** What a reader sees in a piece of markup: no comments, styles, scripts or tags. */
function visibleText(markup) {
  return squash(decode(markup
    .replace(/<!--[\s\S]*?-->/g, ' ')
    .replace(/<(style|script)\b[\s\S]*?<\/\1>/gi, ' ')
    // an inline tag does not break the sentence it sits in
    .replace(/<\/?(?:strong|b|em|i|span|a|abbr)\b[^>]*>/gi, '')
    .replace(/<[^>]+>/g, ' ')));
}

const attr = (tag, name) => {
  const m = new RegExp(`\\s${name}="([^"]*)"`).exec(tag);
  return m ? decode(m[1]) : null;
};
const tags = (markup, name) => markup.match(new RegExp(`<${name}\\b[^>]*>`, 'gi')) || [];
const alts = (markup) => tags(markup, 'img').map((t) => attr(t, 'alt'));

/** The seven sections, in page order, each cut from its opening tag to the next section's. */
function sections() {
  const opens = [...html.matchAll(/<(?:section|footer)\b[^>]*\sdata-section="([^"]+)"[^>]*>/g)];
  return opens.map((m, i) => ({
    slot: m[1],
    id: attr(m[0], 'id'),
    markup: html.slice(m.index, i + 1 < opens.length ? opens[i + 1].index : html.indexOf('</body>')),
  }));
}
const SECTIONS = sections();
const section = (slot) => {
  const hit = SECTIONS.filter((s) => s.slot === slot);
  assert.strictEqual(hit.length, 1, `one section bound to "${slot}", found ${hit.length}`);
  return hit[0];
};

/** An element's markup by its id: from its opening tag to the same tag closing at the same depth. */
function byId(id) {
  const open = new RegExp(`<(\\w+)\\b[^>]*\\sid="${id}"[^>]*>`).exec(html);
  assert.ok(open, `no element with id="${id}"`);
  const walk = new RegExp(`<(/?)${open[1]}\\b[^>]*>`, 'g');
  walk.lastIndex = open.index;
  let depth = 0;
  for (let m = walk.exec(html); m; m = walk.exec(html)) {
    depth += m[1] ? -1 : 1;
    if (depth === 0) return html.slice(open.index, walk.lastIndex);
  }
  throw new Error(`id="${id}" never closes`);
}

/** The text of every element in `markup` that carries data-slot="<name>". */
function slotTexts(markup, name) {
  const re = new RegExp(`<(\\w+)\\b[^>]*\\sdata-slot="${name}"[^>]*>([\\s\\S]*?)</\\1>`, 'g');
  return [...markup.matchAll(re)].map((m) => visibleText(m[2]));
}

// ── Reading the slots ───────────────────────────────────────────────────────

const SLOT_SECTIONS = SLOTS.sections.slice().sort((a, b) => a.order - b.order);
const slotSection = (id) => SLOT_SECTIONS.find((s) => s.id === id);

/** Keys of slots.json that are copy. Everything else (ids, files, sizes, hrefs, counts) is not. */
const COPY_KEYS = new Set(['text', 'label', 'title', 'item', 'side', 'status', 'alt']);

/** Every string of copy under a node of slots.json, as the page shows it. */
function copyOf(node, out = []) {
  if (Array.isArray(node)) {
    for (const x of node) (typeof x === 'string' ? out.push(x) : copyOf(x, out));
  } else if (node && typeof node === 'object') {
    const pair = typeof node.label === 'string' && typeof node.text === 'string';
    // A bullet is one line on the page: its label, a colon, its text.
    if (pair) out.push(`${node.label}: ${node.text}`);
    for (const [k, v] of Object.entries(node)) {
      if (typeof v === 'string') { if (COPY_KEYS.has(k) && !pair) out.push(v); } else copyOf(v, out);
    }
  }
  return out;
}

const pillars = slotSection('pillars').pillars;
const guard = pillars.find((p) => p.id === 'pillar_claw_guard').slots;
const sleeve = pillars.find((p) => p.id === 'pillar_paper_sleeve').slots;
const heroSlots = slotSection('hero').slots;
const BADGE = heroSlots.eyebrow_badge.text;
const CONTACT = 'mailto:info@humanoid-traders.com';

// ── The copy rules, as checkers that return what they found ─────────────────

/** The s-word, spelled in two halves. Any word built on it holds it, so no word boundary. */
const S_WORD = new RegExp('s' + 'afe', 'i');

const COMMERCIAL = /\b(?:tokens?|tokenomics|prices?|priced|pricing|tickers?|sales?|presales?|yields?|earn|earns|earned|earning|earnings|apy|apr)\b/i;
/** A cashtag, or a well-known symbol. vUSDT, the paper balance's unit, is not one (BARE_USDT below). */
const TICKER = /\$[A-Za-z]{2,}|\b(?:BTC|ETH|SOL|BNB|XRP|DOGE|USDC|ZRO|RCLAW|CLAW)\b/;
const WHEN = /\b(?:january|february|march|april|june|july|august|september|october|november|december|q[1-4]|today|tomorrow|tonight|soon|roadmap|timeline|deadline|eta|(?:this|next|last) (?:week|month|quarter|year)|in (?:the )?coming|days?|weeks?|months?|years?)\b/i;
/** Every run of digits a reader can see must be one of these: the balance, the pillar numbers, and ERC-8481. */
const DIGITS_ALLOWED = new Set(['10,000', '01', '02', '8481']);
/** The paper balance is vUSDT. "USDT" with no v before it would read as real funds. */
const BARE_USDT = /(?<!v)USDT\b/;
const digitRuns = (s) => s.match(/\d[\d.,:/-]*\d|\d/g) || [];
const CLAIM = /\b(?:partner\w*|endors\w*|official\w*|live (?:ATLAS )?integration|integrated with|integrates with|now live|powered by|in production)\b/i;
const IPV4 = /\b\d{1,3}(?:\.\d{1,3}){3}\b/;

/** The sentences that name a claim in order to deny it. Removed before CLAIM is looked for. */
const DENIALS = [
  slotSection('footer_disclaimer').slots.disclaimer.text,
  slotSection('status').slots.caption.text,
  guard.status_line.text,
];

function withoutDenials(text) {
  let s = text;
  for (const d of DENIALS) s = s.split(d).join(' ');
  return s;
}

/** Everything a reader, a screen reader or a search result is given. */
function readerText() {
  const title = /<title>([^<]*)<\/title>/.exec(html);
  const desc = tags(html, 'meta').map((t) => (attr(t, 'name') === 'description' ? attr(t, 'content') : null)).filter(Boolean);
  return squash([title ? decode(title[1]) : '', ...desc, visibleText(html.slice(html.indexOf('<body'))), ...alts(html)].join(' '));
}

function ruleBreaks(text) {
  const found = [];
  const hit = (re, why) => { const m = re.exec(text); if (m) found.push(`${why}: "${m[0]}"`); };
  hit(S_WORD, 'the s-word');
  hit(COMMERCIAL, 'token, price, ticker, sale, yield or earnings wording');
  hit(TICKER, 'a ticker');
  hit(BARE_USDT, 'a bare USDT');
  hit(WHEN, 'a date or a timeline');
  for (const d of digitRuns(text)) if (!DIGITS_ALLOWED.has(d)) found.push(`a figure: "${d}"`);
  const claim = CLAIM.exec(withoutDenials(text));
  if (claim) found.push(`a live-integration, partnership or endorsement claim: "${claim[0]}"`);
  return found;
}

// ── The page, as a file ─────────────────────────────────────────────────────

test('the head: the approved title and description, and noindex, nofollow', () => {
  assert.ok(html.includes(`<title>${SLOTS.meta.title.text}</title>`), 'the title is the slot');
  assert.strictEqual(SLOTS.meta.title.text, 'RUNECLAW × ATLAS: Integration Preview | RUNECLAW');
  const metas = tags(html.slice(0, html.indexOf('</head>')), 'meta');
  const named = (n) => metas.filter((t) => attr(t, 'name') === n).map((t) => attr(t, 'content'));
  assert.deepStrictEqual(named('description'), [SLOTS.meta.description.text]);
  assert.deepStrictEqual(named('robots'), ['noindex, nofollow']);
  assert.ok(html.includes('<meta name="robots" content="noindex, nofollow">'), 'the robots tag, as written');
  // A preview is not offered to a crawler or an unfurl by any other tag either.
  assert.ok(!/rel="canonical"|property="og:|name="twitter:/.test(html), 'no canonical and no share tags while in preview');
});

test('the seven sections, in order, with their ids', () => {
  assert.deepStrictEqual(SECTIONS.map((s) => s.slot), SLOT_SECTIONS.map((s) => s.id),
    'the page\'s sections are the slots\' sections, in the slots\' order');
  assert.deepStrictEqual(SECTIONS.map((s) => [s.slot, s.id]), [
    ['hero', 'hero'],
    ['pillars', 'pillars'],
    ['architecture', 'architecture'],
    ['taker_volume', 'taker-volume'],
    ['status', 'status'],
    ['closing_cta', 'contact'],
    ['footer_disclaimer', 'footer_disclaimer'],
  ]);
  // Each id is on the page once, so #architecture and #status land in one place.
  for (const s of SECTIONS) {
    assert.strictEqual(html.split(`id="${s.id}"`).length - 1, 1, `id="${s.id}" appears once`);
  }
  for (const p of pillars) assert.ok(byId('pillars').includes(`id="${p.id}"`), `${p.id} is inside #pillars`);
});

test('every slot is on the page verbatim, in its own section', () => {
  let bound = 0;
  for (const s of SLOT_SECTIONS) {
    const { markup } = section(s.id);
    const hay = [visibleText(markup), ...alts(markup)].join(' \n ');
    for (const copy of copyOf(s)) {
      assert.ok(hay.includes(copy), `#${s.id} does not carry the slot:\n  ${copy}`);
      bound += 1;
    }
  }
  // A walk that bound nothing proves nothing.
  assert.ok(bound > 70, `expected the page's copy, bound only ${bound} strings`);
});

/**
 * The words in a section that are not Marketing's, and why each is there.
 * Exact: a word more or a word less in either place fails.
 */
const NOT_A_SLOT = {
  // The table's column heads, named after the checklist's own keys.
  status: 'Item Side Status',
  // The site's footer line. Every page with a <footer> says whose it is
  // (branding_org_connection.test.js); the sentence is the site's, in lp.org_line.
  footer_disclaimer: 'RUNECLAW is the command core of Humanoid Traders.',
};

test('the sections say nothing that is not a slot', () => {
  for (const s of SLOT_SECTIONS) {
    let rest = visibleText(section(s.id).markup);
    for (const copy of copyOf(s).sort((a, b) => b.length - a.length)) rest = rest.split(copy).join(' ');
    assert.strictEqual(squash(rest), NOT_A_SLOT[s.id] || '', `#${s.id} carries words that are not in slots.json`);
  }
  // Above the first section there is the wordmark and nothing else.
  const top = html.slice(html.indexOf('<body'), html.indexOf('data-section="hero"'));
  assert.strictEqual(visibleText(top.slice(0, top.lastIndexOf('<'))), 'RUNECLAW by Humanoid Traders');
});

test('the three answers are exactly the three sentences', () => {
  const chips = slotTexts(byId('pillar_claw_guard'), 'answer_chip');
  assert.deepStrictEqual(chips, ['Allowed: within your limits', 'Blocked by your rule: …', 'Needs your OK: …']);
  assert.deepStrictEqual(chips, guard.answer_chips, 'and they are the slots');
  assert.strictEqual(slotTexts(html, 'answer_chip').length, 3, 'no fourth answer anywhere on the page');
});

test('both approved keys lines are present verbatim, each in its own pillar', () => {
  const GUARD_LINE = 'The hosted Claw Guard check service returns verdicts only and never places orders or holds exchange or wallet keys. '
    + 'In a bot runtime, a trade-only key acts only on payloads that clear the rule gate.';
  const SLEEVE_LINE = 'On the paper book, you trade virtual funds only — no exchange keys or wallet connection required. '
    + 'Connecting an exchange account for live trading is separate and optional.';
  assert.strictEqual(guard.keys_line.text, GUARD_LINE);
  assert.strictEqual(sleeve.keys_line.text, SLEEVE_LINE);
  assert.deepStrictEqual(slotTexts(byId('pillar_claw_guard'), 'keys_line'), [GUARD_LINE]);
  assert.deepStrictEqual(slotTexts(byId('pillar_paper_sleeve'), 'keys_line'), [SLEEVE_LINE]);
  // The architecture callout and the footer repeat both, whole and in this order.
  for (const id of ['architecture', 'footer_disclaimer']) {
    assert.ok(visibleText(byId(id)).includes(`${GUARD_LINE} ${SLEEVE_LINE}`), `#${id} carries both, whole`);
  }
  // The first draft's two lines said more than the code does, and are gone.
  const text = readerText();
  for (const old of ['It only answers', 'never asks for or holds your exchange keys']) {
    assert.ok(!text.includes(old), `the withdrawn keys line is still on the page: "${old}"`);
  }
});

test('the paper book is perps-only and its balance is vUSDT', () => {
  const text = readerText();
  // Every mention of the balance's unit is vUSDT, and there are several to read.
  assert.ok((text.match(/vUSDT/g) || []).length >= 8, 'the page names vUSDT');
  assert.strictEqual(BARE_USDT.exec(text), null);
  const sleeveText = visibleText(byId('pillar_paper_sleeve'));
  assert.ok(sleeveText.includes('perps-only paper book'), 'the sleeve pillar says perps-only');
  assert.ok(!/\bspot\b/i.test(sleeveText), 'the sleeve pillar offers spot practice');
  // Spot is named only as the venue's: every sentence that says it also says ATLAS.
  const spot = text.split(/(?<=[.!?])\s+/).filter((sentence) => /\bspot\b/i.test(sentence));
  assert.ok(spot.length >= 3, 'the page still says what ATLAS is');
  for (const sentence of spot) assert.ok(/ATLAS/.test(sentence), `spot without ATLAS: ${sentence}`);
  // The other arm: the checker sees the first draft's claim.
  assert.ok(BARE_USDT.test('a 10,000 USDT virtual balance') && !BARE_USDT.test('a 10,000 vUSDT virtual balance'));
});

test('the preview badge is in the hero, as text, and nothing hides it', () => {
  const hero = byId('hero');
  assert.deepStrictEqual(slotTexts(hero, 'eyebrow_badge'), [BADGE]);
  assert.strictEqual(BADGE, 'INTEGRATION PREVIEW · PENDING ONBOARDING');
  const open = /<\w+\b[^>]*\sdata-slot="eyebrow_badge"[^>]*>/.exec(hero)[0];
  assert.ok(!/\shidden\b|aria-hidden|style=/.test(open), 'the badge carries no hidden, aria-hidden or inline style');
  // It is the first thing in the hero, ahead of the headline.
  assert.ok(hero.indexOf('data-slot="eyebrow_badge"') < hero.indexOf('<h1'), 'the badge comes before the headline');
});

test('the status table is the checklist, and what waits on ATLAS reads Pending', () => {
  const rows = [...byId('status').matchAll(/<tr\b[^>]*>([\s\S]*?)<\/tr>/g)]
    .map((m) => [...m[1].matchAll(/<(t[hd])\b[^>]*>([\s\S]*?)<\/\1>/g)].map((c) => visibleText(c[2])));
  const checklist = slotSection('status').slots.checklist;
  assert.deepStrictEqual(rows[0], ['Item', 'Side', 'Status']);
  assert.deepStrictEqual(rows.slice(1), checklist.map((c) => [c.item, c.side, c.status]));
  const atlas = rows.slice(1).filter((r) => r[1] === 'ATLAS');
  assert.strictEqual(atlas.length, 4, 'four items wait on ATLAS');
  for (const r of atlas) assert.strictEqual(r[2], 'Pending', `"${r[0]}" must read Pending`);
  // The other arm: our own rows are not all Pending, so the check can tell the two apart.
  assert.ok(rows.slice(1).some((r) => r[1] === 'RUNECLAW' && r[2] !== 'Pending'));
});

test('the copy rules hold on everything a reader is given', () => {
  const text = readerText();
  assert.ok(text.length > 4000, `the page's text was not read (${text.length} characters)`);
  assert.deepStrictEqual(ruleBreaks(text), []);
  // The approved copy is held to the same rules where it is kept.
  assert.deepStrictEqual(ruleBreaks(copyOf(SLOTS.sections).join(' ')), []);
});

test('each copy rule catches the sentence that breaks it', () => {
  const clean = readerText();
  const broken = {
    'the s-word': `A ${'s' + 'afe'}r way to trade.`,
    'token, price, ticker, sale, yield or earnings wording': 'Earn yield on every order.',
    'a ticker': 'Trade $ATLS today.',
    'a bare USDT': 'A 10,000 USDT balance.',
    'a date or a timeline': 'Onboarding completes next quarter.',
    'a figure': 'Over 250,000 orders routed.',
    'a live-integration, partnership or endorsement claim': 'RUNECLAW is an official ATLAS partner.',
  };
  for (const [why, sentence] of Object.entries(broken)) {
    const found = ruleBreaks(`${clean} ${sentence}`);
    assert.ok(found.some((f) => f.startsWith(why)), `the checker missed: ${sentence} (found ${JSON.stringify(found)})`);
  }
  // A denial excuses only itself: the same claim outside the approved sentences is a claim.
  assert.ok(ruleBreaks('This is a live ATLAS integration.').length > 0);
  assert.deepStrictEqual(ruleBreaks(DENIALS.join(' ')), []);
});

test('the s-word is nowhere in the page: copy, alt text, class names, comments and its CSS', () => {
  assert.ok(!S_WORD.test(html), 'atlas.html holds the s-word');
  const css = (html.match(/<style\b[^>]*>([\s\S]*?)<\/style>/g) || []).join('\n');
  assert.ok(css.length > 500, 'the page\'s own CSS was not found');
  assert.ok(!S_WORD.test(css), 'the page\'s CSS holds the s-word');
  for (const alt of alts(html)) assert.ok(!S_WORD.test(alt), `alt text holds the s-word: ${alt}`);
  // The page keeps its CSS in the one <style> block. The shared styles.css is
  // not this page's to rewrite (it spells a CSS keyword and a code comment
  // that way) and is read by public_copy_wording.test.js under its own rule.
  const sheets = tags(html, 'link').filter((t) => attr(t, 'rel') === 'stylesheet').map((t) => attr(t, 'href'));
  assert.deepStrictEqual(sheets.map((h) => h.replace(/\?v=\d+$/, '')), ['/styles.css']);
  // The approved copy, this file and the picture names are held to it too.
  assert.ok(!S_WORD.test(JSON.stringify(SLOTS)), 'slots.json holds the s-word');
  assert.ok(!S_WORD.test(fs.readFileSync(__filename, 'utf8')), 'this test file holds the s-word');
  for (const f of fs.readdirSync(path.join(PUB, 'img', 'atlas'))) assert.ok(!S_WORD.test(f), f);
});

test('no server address, one contact, and no link off the site', () => {
  assert.ok(!IPV4.test(html), 'the page holds something shaped like an IP address');
  const hrefs = tags(html.slice(html.indexOf('<body')), 'a').map((t) => attr(t, 'href'));
  assert.deepStrictEqual(hrefs, ['/', '#architecture', '#status', CONTACT]);
  assert.deepStrictEqual(html.match(/mailto:[^"'\s<>]+/g), [CONTACT]);
  assert.deepStrictEqual(html.match(/[\w.+-]+@[\w-]+\.[\w.-]+/g), ['info@humanoid-traders.com']);
  assert.ok(!/https?:\/\//.test(html.replace(/<!--[\s\S]*?-->/g, '')), 'every address on the page is the site\'s own');
  // The two buttons go where the slots say.
  assert.strictEqual(heroSlots.primary_cta.href, '#architecture');
  assert.strictEqual(heroSlots.secondary_cta.href, '#status');
  assert.ok(byId('hero').includes(`href="#architecture">${heroSlots.primary_cta.label}</a>`));
  assert.ok(byId('hero').includes(`href="#status">${heroSlots.secondary_cta.label}</a>`));
  assert.ok(byId('contact').includes(`href="${CONTACT}">${slotSection('closing_cta').slots.cta.label}</a>`));
  // The page runs no script: it is words and pictures.
  assert.deepStrictEqual(tags(html, 'script'), []);
});

// ── The pictures ────────────────────────────────────────────────────────────

/** Width and height of a PNG, from its IHDR chunk. */
function pngSize(b) {
  assert.strictEqual(b.subarray(1, 4).toString('latin1'), 'PNG', 'not a PNG');
  return { width: b.readUInt32BE(16), height: b.readUInt32BE(20) };
}
const onDisk = (src) => path.join(PUB, src.replace(/\?v=\d+$/, ''));

const VISUALS = [
  { where: 'hero', visual: heroSlots.hero_visual, lazy: false },
  { where: 'pillar_paper_sleeve', visual: sleeve.paper_sleeve_card, lazy: true },
  { where: 'architecture', visual: slotSection('architecture').slots.architecture_diagram, lazy: true },
];

test('the three visuals sit where the slots put them, with their alt text and their real size', () => {
  for (const { where, visual, lazy } of VISUALS) {
    const name = path.basename(visual.file, '.png');
    const markup = byId(where);
    const imgs = tags(markup, 'img').filter((t) => attr(t, 'src').includes(name));
    assert.strictEqual(imgs.length, 1, `${name} appears once in #${where}`);
    const img = imgs[0];
    assert.strictEqual(html.split(name + '.png').length - 1, 1, `${name} is on the page once`);
    assert.strictEqual(attr(img, 'alt'), visual.alt, `${name}: the alt text is the slot`);
    assert.strictEqual(attr(img, 'width'), String(visual.width));
    assert.strictEqual(attr(img, 'height'), String(visual.height));
    assert.strictEqual(attr(img, 'loading'), lazy ? 'lazy' : null,
      lazy ? `${name} is below the fold and loads lazily` : `${name} is the first picture and is not deferred`);
    // The PNG the <img> names is the fallback; a WebP of the same picture is offered first.
    const png = onDisk(attr(img, 'src'));
    assert.ok(png.endsWith(`/img/atlas/${name}.png`));
    assert.deepStrictEqual(pngSize(fs.readFileSync(png)), { width: visual.width, height: visual.height });
    const picture = new RegExp(`<picture>\\s*(<source\\b[^>]*>)\\s*${img.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}`).exec(markup);
    assert.ok(picture, `${name} sits in a <picture> with a WebP source`);
    assert.strictEqual(attr(picture[1], 'type'), 'image/webp');
    const webp = fs.readFileSync(onDisk(attr(picture[1], 'srcset')));
    assert.strictEqual(webp.subarray(0, 4).toString('latin1') + webp.subarray(8, 12).toString('latin1'), 'RIFFWEBP');
    assert.ok(webp.length < fs.statSync(png).size, `${name}.webp is the lighter file`);
  }
});

test('every picture on the page is on disk and carries alt text', () => {
  const imgs = tags(html, 'img');
  assert.strictEqual(imgs.length, 4, 'the three visuals and the owl');
  for (const img of imgs) {
    assert.ok((attr(img, 'alt') || '').trim().length > 0, `no alt text: ${img}`);
    assert.ok(attr(img, 'width') && attr(img, 'height'), `no width and height: ${img}`);
    assert.ok(fs.statSync(onDisk(attr(img, 'src'))).size > 0, attr(img, 'src'));
  }
  for (const s of tags(html, 'source')) assert.ok(fs.statSync(onDisk(attr(s, 'srcset'))).size > 0);
  assert.ok(imgs.some((t) => attr(t, 'src').startsWith('/mascot/runeclaw_owl_round.webp')), 'the owl is the site\'s own file');
});

// ── Offered to nobody ───────────────────────────────────────────────────────

/** A link to /<name> in a served file: an href, or a path in a script string. */
const linkTo = (name) => new RegExp(
  `["'\`(=]\\s*(?:https?:\\/\\/[\\w.-]+)?\\/${name}(?:\\.html)?(?=["'\`#?)\\/\\s])`, 'i');

function walk(dir, keep, out = []) {
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    if (e.name === 'node_modules' || e.name === 'vendor' || e.name.startsWith('.')) continue;
    const p = path.join(dir, e.name);
    if (e.isDirectory()) walk(p, keep, out);
    else if (keep(e.name)) out.push(p);
  }
  return out;
}

test('no page, script or list on either site links /atlas', () => {
  const served = [
    ...walk(PUB, (n) => /\.(html|js|json|txt|xml|webmanifest)$/.test(n)),
    ...walk(path.join(APP, 'templates'), (n) => n.endsWith('.html')),
    ...walk(path.join(APP, 'content'), (n) => /\.(html|md)$/.test(n)),
    ...walk(path.join(REPO, 'website'), (n) => n.endsWith('.html')),
  ].filter((p) => p !== PAGE_FILE);
  assert.ok(served.length > 150, `the walk found only ${served.length} files`);
  const naming = (re) => served.filter((p) => re.test(fs.readFileSync(p, 'utf8'))).map((p) => path.relative(REPO, p));
  assert.deepStrictEqual(naming(linkTo('atlas')), []);
  // The other arm: the same walk and the same pattern do find a page that IS linked.
  const arena = naming(linkTo('arena'));
  assert.ok(arena.includes('app/public/index.html'), 'the walk cannot see the landing page\'s link to /arena');
  for (const named of ['index.html', 'xnav.html']) {
    assert.ok(!/atlas/i.test(fs.readFileSync(path.join(PUB, named), 'utf8')), `${named} names the page`);
  }
  assert.ok(!/\/atlas/i.test(fs.readFileSync(path.join(PUB, 'llms.txt'), 'utf8')), 'llms.txt lists the page');
});

test('the sitemap does not list /atlas and robots.txt disallows it', () => {
  const { STATIC_PATHS, DISALLOW, buildSitemap, buildRobots } = require('../lib/sitemap');
  assert.ok(!STATIC_PATHS.some((s) => /atlas/i.test(s.path)), 'STATIC_PATHS lists the page');
  assert.ok(!/atlas/i.test(buildSitemap('https://example.test', [{ id: 'dip-sniper' }])), 'the built sitemap lists the page');
  assert.ok(DISALLOW.includes('/atlas'), 'DISALLOW names /atlas while the page is a preview');
  const robots = buildRobots('https://example.test').split('\n');
  assert.ok(robots.includes('Disallow: /atlas'), 'robots.txt carries the line');
  // The other arm: an indexable page is offered and not disallowed, so both lists are live.
  assert.ok(STATIC_PATHS.some((s) => s.path === '/arena') && !DISALLOW.includes('/arena'));
});

// ── The page, as the server answers it ──────────────────────────────────────

let child;
let base;

function get(pathname) {
  return new Promise((resolve, reject) => {
    const req = http.get(`${base}${pathname}`, (res) => {
      const chunks = [];
      res.on('data', (c) => chunks.push(c));
      res.on('end', () => resolve({ status: res.statusCode, headers: res.headers, body: Buffer.concat(chunks) }));
    });
    req.on('error', reject);
  });
}

test.before(async () => {
  const env = { ...process.env, PORT: String(PORT), NODE_ENV: 'test' };
  delete env.DATABASE_URL;
  env.BOT_SYNC_SECRET = 'b'.repeat(48);
  env.JWT_SECRET = 'j'.repeat(64);
  child = spawn(process.execPath, ['server.js'], { cwd: APP, env, stdio: ['ignore', 'pipe', 'pipe'] });
  let log = '';
  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error(`server did not listen:\n${log.slice(-2000)}`)), 20000);
    const onData = (buf) => {
      log += buf.toString();
      if (log.includes(`running on port ${PORT}`)) { clearTimeout(timer); resolve(); }
    };
    child.stdout.on('data', onData);
    child.stderr.on('data', onData);
    child.on('exit', (code) => { clearTimeout(timer); reject(new Error(`server exited ${code}:\n${log.slice(-2000)}`)); });
  });
  base = `http://127.0.0.1:${PORT}`;
});

test.after(() => {
  if (child && !child.killed) child.kill('SIGTERM');
});

test('GET /atlas answers 200 with the page, no-cache, and noindex, nofollow', async () => {
  const res = await get('/atlas');
  assert.strictEqual(res.status, 200);
  assert.match(res.headers['content-type'], /^text\/html/);
  assert.strictEqual(res.headers['cache-control'], 'no-cache');
  assert.ok(res.body.equals(fs.readFileSync(PAGE_FILE)), 'the route serves atlas.html, byte for byte');
  assert.ok(res.body.toString('utf8').includes('<meta name="robots" content="noindex, nofollow">'));
  // The other arm: an address beside it is not the page.
  assert.strictEqual((await get('/atlas-not-a-page')).status, 404);
});

test('the server\'s robots.txt disallows /atlas', async () => {
  const res = await get('/robots.txt');
  assert.strictEqual(res.status, 200);
  assert.ok(res.body.toString('utf8').split('\n').includes('Disallow: /atlas'));
});

test('every picture and the stylesheet the page names resolve on the server', async () => {
  const body = html.slice(html.indexOf('<body'));
  const wanted = [
    ...tags(body, 'img').map((t) => [attr(t, 'src'), /^image\/(png|webp)/]),
    ...tags(body, 'source').map((t) => [attr(t, 'srcset'), /^image\/webp/]),
    ...tags(html, 'link').map((t) => [attr(t, 'href'), /^(text\/css|image\/svg)/]),
  ];
  assert.strictEqual(wanted.length, 9, 'four pictures, three WebP sources, the stylesheet and the icon');
  for (const [url, type] of wanted) {
    const res = await get(url);
    assert.strictEqual(res.status, 200, `${url} answered ${res.status}`);
    assert.match(res.headers['content-type'], type, url);
    assert.ok(res.body.length > 0, `${url} is empty`);
  }
});

// ── The page, as a browser lays it out ──────────────────────────────────────

let pw = null; try { pw = require('playwright-core'); } catch (e) { pw = null; }
const CHROMIUM = findChromium();
const SKIP = !pw ? 'playwright-core is not installed' : !CHROMIUM ? 'no Chromium binary found' : null;

test('desktop shows two pillars side by side, a phone stacks them, and the badge is on the first screen of both',
  SKIP ? { skip: SKIP } : {}, async () => {
    const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
    try {
      for (const [name, width, height] of [['desktop', 1280, 800], ['phone', 390, 844]]) {
        const ctx = await browser.newContext({ viewport: { width, height }, reducedMotion: 'reduce' });
        const page = await ctx.newPage();
        const errors = [];
        page.on('pageerror', (e) => errors.push(e.name));
        page.on('console', (m) => { if (m.type() === 'error') errors.push(m.text()); });
        const res = await page.goto(`${base}/atlas`, { waitUntil: 'load' });
        assert.strictEqual(res.status(), 200);

        const seen = await page.evaluate(() => {
          const box = (el) => { const r = el.getBoundingClientRect(); return { x: r.left, y: r.top, right: r.right, bottom: r.bottom, w: r.width, h: r.height }; };
          const badge = document.querySelector('[data-slot="eyebrow_badge"]');
          const style = getComputedStyle(badge);
          return {
            badge: box(badge),
            badgeText: badge.textContent.trim(),
            badgeShown: style.display !== 'none' && style.visibility === 'visible' && Number(style.opacity) === 1,
            badgeColour: style.color,
            warn: getComputedStyle(document.documentElement).getPropertyValue('--warn').trim(),
            guard: box(document.getElementById('pillar_claw_guard')),
            sleeve: box(document.getElementById('pillar_paper_sleeve')),
            docWidth: document.documentElement.scrollWidth,
            wide: [...document.querySelectorAll('body *')].filter((el) => el.getBoundingClientRect().right > window.innerWidth + 1)
              .map((el) => el.tagName + '.' + el.className).slice(0, 5),
          };
        });
        assert.strictEqual(seen.badgeText, BADGE);
        assert.ok(seen.badgeShown, `${name}: the badge is hidden`);
        assert.ok(seen.badge.w > 0 && seen.badge.y >= 0 && seen.badge.bottom <= height && seen.badge.x >= 0 && seen.badge.right <= width,
          `${name}: the badge is not on the first screen ${JSON.stringify(seen.badge)}`);
        assert.strictEqual(seen.warn, '#f5a524', 'the site\'s --warn');
        assert.strictEqual(seen.badgeColour, 'rgb(245, 165, 36)', `${name}: the preview badge wears --warn`);
        assert.ok(seen.docWidth <= width, `${name}: the page is ${seen.docWidth}px wide in a ${width}px window`);
        assert.deepStrictEqual(seen.wide, [], `${name}: something runs off the right edge`);
        if (name === 'desktop') {
          assert.ok(Math.abs(seen.guard.y - seen.sleeve.y) < 2 && seen.sleeve.x >= seen.guard.right,
            `desktop: the pillars are not two columns ${JSON.stringify([seen.guard, seen.sleeve])}`);
        } else {
          assert.ok(seen.sleeve.y >= seen.guard.bottom && Math.abs(seen.sleeve.x - seen.guard.x) < 2,
            `phone: the pillars are not stacked ${JSON.stringify([seen.guard, seen.sleeve])}`);
        }

        // Every picture decodes once it is scrolled to (two of them load lazily).
        for (const img of await page.locator('img').all()) {
          await img.scrollIntoViewIfNeeded();
          await img.evaluate((el) => (el.complete && el.naturalWidth ? null : new Promise((r) => { el.onload = r; el.onerror = r; })));
          const natural = await img.evaluate((el) => [el.currentSrc, el.naturalWidth, el.getBoundingClientRect().width]);
          assert.ok(natural[1] > 0, `${name}: ${natural[0]} did not decode`);
          assert.ok(natural[2] <= width, `${name}: ${natural[0]} is drawn wider than the window`);
        }
        // The hero's two buttons land on their sections. (The context asks for
        // reduced motion, which styles.css answers with an instant jump: a
        // smooth scroll in a headless browser under load may never finish.)
        for (const id of ['architecture', 'status']) {
          await page.evaluate(() => window.scrollTo(0, 0));
          await page.click(`#hero a[href="#${id}"]`);
          const top = await page.evaluate((i) => document.getElementById(i).getBoundingClientRect().top, id);
          assert.strictEqual(new URL(page.url()).hash, `#${id}`);
          assert.ok(top >= -1 && top < height / 2, `${name}: #${id} is ${top}px from the top after its button is pressed`);
        }
        assert.deepStrictEqual(errors, [], `${name}: the page logged an error`);
        await ctx.close();
      }
    } finally {
      await browser.close();
    }
  });

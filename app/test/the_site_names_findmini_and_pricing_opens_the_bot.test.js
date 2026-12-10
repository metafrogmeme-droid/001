'use strict';
/**
 * Three pieces of copy from the FindMini.app listing work (2026-12-10).
 *
 * 1. Every page that carries the site footer links the bot's FindMini.app
 *    listing, in words ("RUNECLAW on FindMini.app"), in a new tab, with
 *    neither the opener nor the referrer handed to the other site. /pricing
 *    has no site footer of its own and carries the same link in its footer.
 *    The pages are found by reading app/public, not listed here, so a fourth
 *    page that takes the site footer is held to it too. No footer names the
 *    bot by its raw handle: the handle lives only in hrefs.
 *
 * 2. /pricing's main button opens the bot with a start payload, so a visit
 *    from this page can be told apart. The static button and the price
 *    list's own bot link (PricingModel.PRICING_BOT_URL) are one URL, and
 *    tests/test_a_campaign_start_link_is_recorded_once.py holds that the
 *    bot's /start reads that payload.
 *
 * 3. /pricing's title, heading and four questions. The answers point at the
 *    price list for what a plan adds rather than restating it (the page
 *    carries no price of its own, and no list of benefits either), and the
 *    funds answer says what is true on every deployment: paper by default.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const model = require('../public/js/pricing-model');

const PUBLIC = path.join(__dirname, '..', 'public');
const FINDMINI = 'https://www.findmini.app/htruneclaw_bot/';
const LINK = '<a href="' + FINDMINI + '" target="_blank" rel="noopener noreferrer" data-i18n="nav.findmini">RUNECLAW on FindMini.app</a>';

function read(name) {
  return fs.readFileSync(path.join(PUBLIC, name), 'utf8');
}

function footers(html) {
  return html.match(/<footer\b[\s\S]*?<\/footer>/g) || [];
}

function words(html) {
  return html.replace(/<[^>]*>/g, ' ');
}

const SITE_FOOTER_PAGES = fs.readdirSync(PUBLIC)
  .filter((f) => f.endsWith('.html'))
  .filter((f) => /<footer class="site-footer">/.test(read(f)))
  .sort();

test('the walk finds the pages that carry the site footer, the home page first among them', () => {
  assert.ok(SITE_FOOTER_PAGES.includes('index.html'), SITE_FOOTER_PAGES.join(', '));
  assert.ok(SITE_FOOTER_PAGES.length >= 3, SITE_FOOTER_PAGES.join(', '));
});

test('every site footer, and the /pricing footer, links RUNECLAW on FindMini.app once', () => {
  for (const page of SITE_FOOTER_PAGES.concat(['pricing.html'])) {
    const html = read(page);
    const foot = footers(html);
    assert.equal(foot.length, 1, page + ' has one footer');
    assert.equal(foot[0].split(LINK).length - 1, 1, page + ': the FindMini.app link, as written');
    assert.equal(html.split(FINDMINI).length - 1, 1, page + ': linked from the footer only');
  }
});

test('the link text is translated in every locale, with both names kept in Latin script', () => {
  const { STRINGS } = require('../public/js/i18n');
  const entry = STRINGS['nav.findmini'];
  assert.ok(entry, 'nav.findmini is in the dictionary');
  const LOCALES = ['en', 'hi', 'it', 'es', 'zh', 'pt', 'fr', 'de', 'nl', 'ja', 'ko', 'ru', 'tr', 'ar'];
  assert.deepEqual(Object.keys(entry).sort(), LOCALES.slice().sort());
  assert.equal(entry.en, 'RUNECLAW on FindMini.app');
  for (const loc of LOCALES) {
    assert.ok(entry[loc].includes('RUNECLAW') && entry[loc].includes('FindMini.app'), loc + ': ' + entry[loc]);
  }
});

test('no footer names the bot by its raw handle', () => {
  for (const page of SITE_FOOTER_PAGES.concat(['pricing.html'])) {
    const text = words(footers(read(page))[0]);
    assert.ok(!/HTRUNECLAW_bot/i.test(text), page + ' prints the raw handle');
    assert.ok(text.includes('RUNECLAW on FindMini.app'), page);
  }
  // The check can see one: a planted handle in a footer's words is found.
  assert.ok(/HTRUNECLAW_bot/i.test(words('<footer><a href="x">@HTRUNECLAW_bot</a></footer>')));
});

test('/pricing\'s button and the price list open the bot with the same start payload', () => {
  const page = read('pricing.html');
  const buttons = page.match(/<a [^>]*>Open the RUNECLAW bot<\/a>/g) || [];
  assert.equal(buttons.length, 1, 'one main button');
  assert.ok(buttons[0].includes('href="' + model.PRICING_BOT_URL + '"'), buttons[0]);
  assert.ok(buttons[0].includes('target="_blank"') && buttons[0].includes('rel="noopener"'));
  assert.equal(model.PRICING_BOT_URL, model.BOT_URL + '?start=ref_web_pricing');
  // Telegram keeps a start payload of at most 64 of [A-Za-z0-9_-], and drops any other.
  assert.match(model.PRICING_BOT_URL.split('?start=')[1], /^[A-Za-z0-9_-]{1,64}$/);
  // The button sits above the price list, so it is there before the list is read.
  assert.ok(page.indexOf('Open the RUNECLAW bot') < page.indexOf('id="pricing-out"'));
});

test('/pricing\'s title, heading and link-preview title', () => {
  const page = read('pricing.html');
  const title = 'Paper-trade crypto and get signals in Telegram | RUNECLAW';
  assert.equal(page.match(/<title>([^<]*)<\/title>/)[1], title);
  assert.ok(page.includes('<meta property="og:title" content="' + title + '">'));
  assert.ok(page.includes('<meta name="twitter:title" content="' + title + '">'));
  assert.deepEqual(page.match(/<h1>([^<]*)<\/h1>/g), ['<h1>Paper trading, signals and alerts in Telegram</h1>']);
});

test('/pricing answers four questions, in Telegram Stars, without restating a price or a plan', () => {
  const page = read('pricing.html');
  const faq = page.slice(page.indexOf('<section class="pricing-faq"'), page.indexOf('</section>'));
  const asked = (faq.match(/<dt>([^<]*)<\/dt>/g) || []).map((d) => d.replace(/<\/?dt>/g, ''));
  assert.deepEqual(asked, ['What is RUNECLAW?', 'What do Pro and Elite add?',
    'How do I pay?', 'Does RUNECLAW hold my funds?']);
  const answers = (faq.match(/<dd>([^<]*)<\/dd>/g) || []).map((d) => d.replace(/<\/?dd>/g, ''));
  assert.equal(answers.length, 4);
  assert.match(answers[2], /Telegram Stars/);
  assert.match(answers[2], /\/upgrade/);
  assert.match(answers[3], /^No\. /);
  assert.match(answers[3], /never holds your funds/);
  assert.match(answers[3], /withdrawal/);
  assert.match(answers[3], /paper/);
  // What a plan adds is the bot's to say: pointed at, never copied here.
  assert.match(answers[1], /read from the bot itself/);
  const said = asked.concat(answers).join(' ');
  assert.ok(!/\d/.test(said.replace('v2.1', '')), 'a figure written into the answers');
  assert.ok(/\d/.test('Pro for 1000 Stars'), 'the check can see a figure');
  for (const word of [/wave\s*2/i, /claw guard/i, /\$/]) {
    assert.ok(!word.test(faq), 'the questions say ' + word);
  }
});

'use strict';
/**
 * The "PAPER MODE" graphic is published nowhere; the plain-text notice stays.
 *
 * The owner asked on 11 December 2026 for the Paper Mode logo to come off
 * the website: it did not look good. It was a 900x600 picture of the
 * RUNECLAW mark over the words "PAPER MODE — Live trading disabled by
 * default", and it was published twice:
 *
 *   app/public/paper_card.webp  the homepage hero's right column, until #828
 *                               put the owl there and deleted the file;
 *   website/paper_card.png      the marketing host's copy (api_bridge.py
 *                               mounts website/ at "/"). No page linked it,
 *                               but its URL answered, and
 *                               site/test/unreferenced_assets.txt kept it on
 *                               the reasoning that deleting such a file is the
 *                               operator's call. This is that call.
 *
 * The check is by CONTENT, not by name. A renamed copy is the same picture,
 * and a guard keyed on "paper_card" would pass it.
 *
 * THE OTHER ARM: the words stay. "Paper mode is the default. Live trading is
 * admin-only." is plain text under the homepage owl, and it is the notice
 * the owner asked to keep. A test that only checked the picture was gone
 * would pass a homepage that had lost its notice too.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');

const REPO = path.join(__dirname, '..', '..');
const PUBLISHED = [path.join(REPO, 'app', 'public'), path.join(REPO, 'website')];
const IMAGE = /\.(png|jpe?g|webp|gif|avif|svg)$/i;

// SHA-256 of each copy that was ever published, read from git history
// (53a0434^:app/public/paper_card.webp, and website/paper_card.png).
const PAPER_MODE_GRAPHIC = new Map([
  ['5a412f49333ea2e65569e367a86b4ff870a52612b61aef5a97c90f7d160ed655', 'paper_card.webp (homepage hero until #828)'],
  ['12f696a109339ba0dc25695cb1833cc30eb57ca89f4720261d7d297bee77f219', 'paper_card.png (website/ marketing host)'],
]);

function images(dir) {
  if (!fs.existsSync(dir)) return [];
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap((d) => {
    const full = path.join(dir, d.name);
    if (d.isDirectory()) return d.name === 'node_modules' ? [] : images(full);
    return IMAGE.test(d.name) ? [full] : [];
  });
}

test('the Paper Mode graphic is published under no name', () => {
  const all = PUBLISHED.flatMap(images);
  // A walk that found nothing proves nothing: both trees hold the site's
  // real pictures (the owl, the icons), so an empty list is a broken walk.
  assert.ok(all.length > 10, `expected the published images, found ${all.length}`);
  const hits = all.flatMap((f) => {
    const sha = crypto.createHash('sha256').update(fs.readFileSync(f)).digest('hex');
    return PAPER_MODE_GRAPHIC.has(sha)
      ? [`${path.relative(REPO, f)} is ${PAPER_MODE_GRAPHIC.get(sha)}`] : [];
  });
  assert.deepEqual(hits, [], 'the Paper Mode graphic is still published:\n  ' + hits.join('\n  '));
});

test('the homepage keeps its plain-text paper notice', () => {
  const home = fs.readFileSync(path.join(REPO, 'app', 'public', 'index.html'), 'utf8');
  const cap = home.match(/<figcaption[^>]*data-i18n="home\.shot_cap"[^>]*>([^<]*)<\/figcaption>/);
  assert.ok(cap, 'the hero lost its paper-mode caption');
  assert.equal(cap[1], 'Paper mode is the default. Live trading is admin-only.');
  // And it is text, not a picture of text: no <img> sits inside the caption.
  assert.doesNotMatch(cap[0], /<img/i);
  const core = fs.readFileSync(path.join(REPO, 'app', 'public', 'js', 'i18n-core.js'), 'utf8');
  assert.match(core, /"home\.shot_cap":\s*\{\s*en:\s*"Paper mode is the default\. Live trading is admin-only\."/,
    'the caption\'s dictionary entry is gone, so every other language would print the key');
});

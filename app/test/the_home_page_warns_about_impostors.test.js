'use strict';
/**
 * Two things a review of the home page (2026-10-19) found missing or crossed:
 * a safety line beside the Telegram door, and a link preview whose sentence
 * was not the page's own. Both are copy, so both are pinned.
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');

const html = fs.readFileSync(path.join(__dirname, '..', 'public', 'index.html'), 'utf8');
const meta = (sel) => {
  const m = html.match(new RegExp('<meta ' + sel + ' content="([^"]*)">'));
  assert.ok(m, sel);
  return m[1];
};

test('the Telegram steps are followed by the safety line, which names the one bot, in every language', () => {
  // The Telegram link steps moved to the dashboard's Account view on 9 Dec
  // 2026 (the homepage account card no longer carries them), so the line
  // follows them there, and the homepage keeps it where a visitor reads what
  // the product will and will not do: the contract section.
  const dash = require('node:fs').readFileSync(
    require('node:path').join(__dirname, '..', 'public', 'js', 'dashboard.js'), 'utf8');
  const i = dash.indexOf("TF('dd.tg_step3'");
  const k = dash.indexOf("T('acc.safety'", i);
  assert.ok(i > 0 && k > i && k - i < 400, 'the safety line sits right after the dashboard link steps');
  const fallback = dash.slice(k).match(/^T\('acc\.safety', '((?:[^'\\]|\\.)*)'\)/);
  assert.ok(fallback, 'the dashboard safety line has no English fallback');
  const i18n0 = require('../public/js/i18n.js');
  assert.strictEqual(fallback[1].replace(/\\'/g, "'"), i18n0.STRINGS['acc.safety'].en);
  const con = html.indexOf('id="contract"');
  const j = html.indexOf('data-i18n="acc.safety"');
  assert.ok(con > 0 && j > con && j < html.indexOf('</section>', con),
    'the homepage safety line sits in the contract section');
  const line = html.slice(j, html.indexOf('</p>', j));
  assert.match(line, /never message you first/);
  assert.match(line, /seed phrase/);
  assert.match(line, /@HTRUNECLAW_bot/);
  const i18n = require('../public/js/i18n.js');
  for (const l of i18n.LANGS) {
    const v = i18n.STRINGS['acc.safety'][l.code];
    assert.ok(v && v.includes('@HTRUNECLAW_bot'), `${l.code} does not name the bot`);
  }
});

test('the link preview says what the page says', () => {
  const description = meta('name="description"');
  assert.equal(meta('property="og:description"'), description);
  const first = description.split('. ')[0];
  assert.ok(meta('name="twitter:description"').startsWith(first), 'the X card opens with the same sentence');
});

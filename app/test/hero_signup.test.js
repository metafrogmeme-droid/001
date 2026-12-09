// The IA audit found the register form buried at landing position #7, so the
// hero carried an email capture that handed off to the real form. The owner-
// approved homepage of 9 Dec 2026 removed that field (and its "This email
// continues in the account form" line): the hero has one primary button,
// "Paper trade free", and one secondary, "Verify a call". The primary still
// hands off to the real register form, with no second auth path. These lock
// the surfacing and the hand-off.
const { test } = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const read = (p) => fs.readFileSync(path.join(__dirname, '..', 'public', p), 'utf8');
const html = read('index.html');
const hero = html.slice(html.indexOf('<header class="hero'), html.indexOf('</header>'));

test('the hero has exactly the two approved calls to action, and no email field', () => {
  assert.ok(hero.length > 500, 'the hero header is gone');
  const cta = hero.slice(hero.indexOf('<div class="hero-cta">'), hero.indexOf('</div>', hero.indexOf('<div class="hero-cta">')));
  const links = [...cta.matchAll(/<a class="([^"]+)" href="([^"]+)" data-i18n="([^"]+)">([^<]+)<\/a>/g)]
    .map((m) => ({ cls: m[1], href: m[2], key: m[3], text: m[4] }));
  assert.deepStrictEqual(links, [
    { cls: 'btn btn--primary', href: '#join', key: 'home.cta_paper', text: 'Paper trade free' },
    { cls: 'btn btn--ghost', href: '/provable', key: 'home.cta_verify', text: 'Verify a call' },
  ]);
  assert.doesNotMatch(hero, /<input|id="heroSignup"|hero\.free_note|This email continues/,
    'the hero email field (or its hand-off line) is back');
});

/** Run the #join door as the page ships it, with `hash` as the location. */
function runJoin(hash) {
  const start = html.indexOf('(function joinDoor(){');
  assert.ok(start > 0, 'the #join hand-off is gone');
  const end = html.indexOf('})();', start) + 5;
  const src = html.slice(start, end);
  assert.doesNotMatch(src, /fetch\(|XMLHttpRequest/, 'the hand-off must not POST directly');
  const seen = [];
  const reg = { focus() { seen.push('focus reg-email'); } };
  const panel = { scrollIntoView() { seen.push('scroll auth-panel'); } };
  const ctx = {
    location: { hash },
    document: {
      readyState: 'complete',
      getElementById: (id) => ({ 'auth-panel': panel, 'reg-email': reg }[id] || null),
      addEventListener() {},
    },
    setTimeout: (fn) => fn(),
  };
  ctx.window = { switchTab: (t) => seen.push(`switchTab ${t}`), addEventListener() {} };
  vm.createContext(ctx);
  vm.runInContext(src, ctx);
  return seen;
}

test('"Paper trade free" hands off to the real register form, not a duplicate auth path', () => {
  assert.deepStrictEqual(runJoin('#join'),
    ['switchTab register', 'scroll auth-panel', 'focus reg-email']);
  // The other arm: any other hash leaves the page alone.
  assert.deepStrictEqual(runJoin(''), []);
  assert.deepStrictEqual(runJoin('#forgot'), []);
  // The form it lands on is the one that registers.
  assert.match(html, /<input class="input" type="email" id="reg-email"/);
  assert.match(html, /data-act="doRegister"/);
});

test('the hero CTA labels exist in every language', () => {
  const { STRINGS, LANGS } = require('../public/js/i18n.js');
  for (const key of ['home.cta_paper', 'home.cta_verify']) {
    for (const { code } of LANGS) assert.ok(STRINGS[key] && STRINGS[key][code], `${key} missing ${code}`);
  }
});

'use strict';
/**
 * The root strip's window totals — the front door states, in counts anyone
 * can re-derive from /api/roots: how many sealed calls across how many
 * published daily roots, and (only when true) how many days are anchored.
 * Pins:
 * - the totals are computed from the SAME feed rows the strip already
 *   shows — one fetch, re-derivable numbers, no second source;
 * - the anchored clause renders only when anchored > 0 (zero would be
 *   honest, but "not yet anchored" is already covered by mirroring — the
 *   line simply doesn't appear);
 * - real-or-nothing survives: the strip (totals included) stays hidden
 *   until a completed day actually has a root;
 * - both keys ship all 14 locales with their slots.
 *
 * Since the 9 Dec 2026 homepage the strip sits in step 2 of "How it works",
 * and the totals are stricter than they were: the old loader summed
 * `Number(seal_count) || 0`, which counts an unreadable row as zero calls and
 * prints a partial total as the whole. The window total now appears only when
 * every row carries a count. Driven here rather than pattern-matched.
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const read = (...p) => fs.readFileSync(path.join(__dirname, '..', 'public', ...p), 'utf8');
const index = read('index.html');
const i18n = read('js', 'i18n.js');

const START = "(function () {\n  var strip = document.getElementById('rootStrip');";

/** Run the root-strip loader against an /api/roots payload. */
async function run(payload) {
  const i = index.indexOf(START);
  assert.ok(i > 0, 'the root-strip loader is gone');
  const src = index.slice(i, index.indexOf('</script>', i));
  const els = {
    rootStrip: { hidden: true },
    rootStripHead: { textContent: '' },
    rootStripHash: { textContent: '' },
    rootStripTotals: { textContent: '', hidden: true },
    psCmd: { textContent: '' },
    psCopy: { textContent: 'copy', addEventListener() {} },
  };
  const ctx = {
    document: { getElementById: (id) => els[id] || null },
    location: { origin: 'https://www.humanoid-traders.com' },
    navigator: {}, setTimeout, isFinite,
    fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve(payload) }),
  };
  vm.createContext(ctx);
  vm.runInContext(src, ctx);
  for (let k = 0; k < 8; k++) await Promise.resolve();
  return els;
}
const row = (day, n, extra = {}) => ({ day, root: 'a'.repeat(64), seal_count: n, ...extra });

test('totals come from the same feed rows, inside the same real-or-nothing guard', async () => {
  const els = await run({ roots: [row('2026-12-08', 5), row('2026-12-07', 7), row('2026-12-06', 0)] });
  assert.strictEqual(els.rootStrip.hidden, false);
  assert.strictEqual(els.rootStripTotals.hidden, false);
  assert.strictEqual(els.rootStripTotals.textContent, '12 sealed calls across 3 published daily roots');
  // No real root on the newest row: nothing at all, totals included.
  const none = await run({ roots: [{ day: '2026-12-08', root: '', seal_count: 5 }, row('2026-12-07', 7)] });
  assert.strictEqual(none.rootStrip.hidden, true);
  assert.strictEqual(none.rootStripTotals.textContent, '');
});

test('a row without a count withholds the window total rather than summing around it', async () => {
  for (const bad of [undefined, null, 'x', -1, NaN]) {
    const els = await run({ roots: [row('2026-12-08', 5), row('2026-12-07', bad)] });
    assert.strictEqual(els.rootStrip.hidden, false, 'the newest root itself is still good');
    assert.strictEqual(els.rootStripTotals.hidden, true,
      `seal_count=${String(bad)} on one row printed a partial total as the whole`);
  }
});

test('the anchored clause appears only when a day actually is anchored', async () => {
  const plain = await run({ roots: [row('2026-12-08', 5), row('2026-12-07', 7)] });
  assert.doesNotMatch(plain.rootStripTotals.textContent, /anchored/);
  const anch = await run({ roots: [row('2026-12-08', 5, { anchor_tx: '0xabc' }), row('2026-12-07', 7)] });
  assert.match(anch.rootStripTotals.textContent, / · 1 of those days anchored on Base$/);
});

test('the totals element lives inside the strip, hidden with it', () => {
  const strip = index.slice(index.indexOf('id="rootStrip"'), index.indexOf('</section>', index.indexOf('id="rootStrip"')));
  assert.match(strip, /id="rootStripTotals"/);
});

test('both keys ship all 14 locales with their slots', () => {
  for (const [key, slots] of [['sec.prov_totals', ['{s}', '{d}']],
    ['sec.prov_totals_anch', ['{a}']]]) {
    const line = i18n.split('\n').find((l) => l.includes(`'${key}':`));
    assert.ok(line, `i18n has ${key}`);
    for (const loc of ['en:', 'hi:', 'it:', 'es:', 'zh:', 'pt:', 'fr:', 'de:',
      'nl:', 'ja:', 'ko:', 'ru:', 'tr:', 'ar:']) {
      assert.ok(line.includes(loc), `${key} has ${loc}`);
    }
    for (const s of slots) {
      assert.ok((line.split(s).length - 1) >= 14, `${key}: ${s} in every locale`);
    }
  }
  const m = index.match(/i18n(?:-core)?\.js\?v=(\d+)/);
  assert.ok(m && Number(m[1]) >= 84, 'buster >= 84');
});

test('§4: counts only — no amount can enter the totals line', async () => {
  const loader = index.slice(index.indexOf("fetch('/api/roots'"));
  const block = loader.slice(0, loader.indexOf('})();'));
  assert.ok(!/usd|balance|pnl/i.test(block), 'the loader touches counts alone');
  // Driven: amount fields riding on the rows never reach the page.
  const els = await run({ roots: [row('2026-12-08', 5, { pnl_usd: 123.45, balance: 9876 })] });
  const shown = els.rootStripHead.textContent + ' ' + els.rootStripTotals.textContent;
  assert.ok(!/123\.45|9876|\$/.test(shown), shown);
});

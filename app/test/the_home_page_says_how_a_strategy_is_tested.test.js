'use strict';
/**
 * The homepage's "How we test a strategy" section is the strategy lab's gate
 * list, and it states no result.
 *
 * ONE LIST. js/strategy-gates.js is the list the Gate Passport pages read; the
 * homepage prints it as static markup so it is indexable and survives a dead
 * script. Two copies drift, and the first drift would be the homepage naming a
 * check no gate sheet reports, or skipping one every sheet does. So the markup
 * is read back here, in order, and compared with the module: id, label,
 * description, and which list (blocking or reported) each gate sits in. The
 * dictionary's English for every gate must be the module's English too, in all
 * fourteen languages present.
 *
 * NO RESULTS. The owner's rule is that nothing on this section is a made-up
 * result: it says what each gate checks, never that a strategy passed it.
 * Once the gate names are taken out, the section carries no figure at all.
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const PUB = path.join(__dirname, '..', 'public');
const { GATES } = require('../public/js/strategy-gates.js');
const { STRINGS, LANGS } = require('../public/js/i18n.js');

const html = fs.readFileSync(path.join(PUB, 'index.html'), 'utf8');

function section(src) {
  const m = src.match(/<section\b[^>]*id="howWeTest"[\s\S]*?<\/section>/);
  assert.ok(m, 'the homepage has a #howWeTest section');
  return m[0];
}

function list(src, id) {
  const m = src.match(new RegExp(`<(ol|ul)\\b[^>]*id="${id}"[^>]*>([\\s\\S]*?)</\\1>`));
  assert.ok(m, `#${id} is a list in the section`);
  return [...m[2].matchAll(/<li data-gate="([a-z0-9_]+)"><b data-i18n="gate\.\1">([^<]*)<\/b> <span class="muted small" data-i18n="gate\.\1_what">([^<]*)<\/span><\/li>/g)]
    .map((x) => ({ id: x[1], label: x[2], what: x[3] }));
}

function readGates(src) {
  const sec = section(src);
  return { blocking: list(sec, 'gatesBlocking'), info: list(sec, 'gatesInfo') };
}

function mismatches(src) {
  const got = readGates(src);
  const want = {
    blocking: GATES.filter((g) => g.blocking).map(({ id, label, what }) => ({ id, label, what })),
    info: GATES.filter((g) => !g.blocking).map(({ id, label, what }) => ({ id, label, what })),
  };
  const out = [];
  for (const k of ['blocking', 'info']) {
    try { assert.deepStrictEqual(got[k], want[k]); } catch (e) { out.push(k); }
  }
  return out;
}

test('the homepage prints the lab gate list, in order, in the right column', () => {
  assert.deepStrictEqual(mismatches(html), []);
  // Every gate the owner named is in the module, so it is on the page.
  const ids = GATES.map((g) => g.id);
  for (const want of ['g1_in_sample', 'g2_permutation', 'g3_walk_forward', 'g4_walk_forward_permutation',
    'parameter_plateau', 'cost_2x', 'delay_1bar', 'best_trade_removed',
    'random_entry_baseline', 'regime_split', 'survivorship']) {
    assert.ok(ids.includes(want), `${want} is a gate`);
  }
  assert.deepStrictEqual(GATES.filter((g) => !g.blocking).map((g) => g.id),
    ['random_entry_baseline', 'regime_split', 'survivorship'], 'three gates are information only');
});

test('a page that drops, reorders, rewords or moves a gate is caught', () => {
  const sec = section(html);
  const first = GATES[0];
  const second = GATES[1];
  const liOf = (g) => sec.match(new RegExp(`      <li data-gate="${g.id}">[^\\n]*\\n`))[0];
  const variants = {
    dropped: html.replace(liOf(first), ''),
    reordered: html.replace(liOf(first) + liOf(second), liOf(second) + liOf(first)),
    reworded: html.replace(`>${first.what}<`, '>It always wins.<'),
    moved: html.replace(liOf(GATES.find((g) => !g.blocking)), '')
      .replace('      </ol>', liOf(GATES.find((g) => !g.blocking)) + '      </ol>'),
  };
  for (const [name, page] of Object.entries(variants)) {
    assert.notStrictEqual(page, html, `${name}: the mutation changed the page`);
    assert.notDeepStrictEqual(mismatches(page), [], `${name}: the check notices`);
  }
});

test('the dictionary English is the module English, in every language', () => {
  for (const g of GATES) {
    for (const [key, en] of [[`gate.${g.id}`, g.label], [`gate.${g.id}_what`, g.what]]) {
      const row = STRINGS[key];
      assert.ok(row, `${key} is in the dictionary`);
      assert.strictEqual(row.en, en, `${key} English matches strategy-gates.js`);
      for (const lang of LANGS.map((l) => l.code)) {
        assert.ok(typeof row[lang] === 'string' && row[lang].trim(), `${key} has ${lang}`);
      }
    }
  }
});

test('the section states no result, and says the rejected strategies are published', () => {
  // Comments are not rendered; a comment that quotes a figure is not one.
  const sec = section(html).replace(/<!--[\s\S]*?-->/g, ' ');
  assert.match(sec, /We publish the strategies we rejected\./);
  // Take the gate names out (G1..G4, 2x, +1) and nothing numeric is left:
  // no percent, no ratio, no count, no "passed".
  const text = sec.replace(/<[^>]+>/g, ' ')
    .replace(/\bG[1-4]\b/g, '').replace(/\b2x-cost\b/g, '').replace(/\+1-bar\b/g, '');
  assert.doesNotMatch(text, /\d/, 'no figure in the section');
  assert.doesNotMatch(text, /\bpass(?:ed|es)?\b/i, 'no pass verdict in the section');
  // The guard itself: a section with a result in it is refused.
  const withResult = text + ' G1 in-sample: passed, Sharpe 1.4';
  assert.match(withResult.replace(/\bG[1-4]\b/g, ''), /\d/);
});

'use strict';
/**
 * The website's reader of config/signal_sources.json (lib/signal_registry.js):
 * the sources a member can choose on the Account panel, and the only ids a
 * preference may name. tests/test_signal_sources_registry.py runs this same
 * loader beside the bot's on the same documents; these tests pin the
 * website's own uses of it.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const S = require('../lib/signal_registry');

const FILE = path.join(__dirname, '..', '..', 'config', 'signal_sources.json');

test('the shipped registry lists the v2.1 flips and the engine signals', () => {
  const all = S.sources();
  assert.deepEqual(all.map((s) => s.id), ['v21', 'engine']);
  assert.deepEqual(S.ids(), ['v21', 'engine']);
  assert.deepEqual(S.get('v21').alert_types, ['V21_FLIP']);
  assert.deepEqual(S.get('engine').alert_types, ['TRADE_SIGNAL']);
  assert.equal(S.get('v21').paper, false);
  assert.equal(S.get('engine').paper, false);
});

test('an id the registry does not hold is no source', () => {
  for (const id of ['patterns', 'V21', '', null, undefined, 'v21 ', '__proto__', 'constructor', 'toString']) {
    assert.equal(S.get(id), null, String(id));
    assert.equal(S.has(id), false, String(id));
  }
  assert.equal(S.has('v21'), true);
});

test('what the loader hands out cannot be changed by a caller', () => {
  const v = S.get('v21');
  assert.throws(() => { v.paper = true; });
  assert.throws(() => { v.alert_types.push('X'); });
  assert.equal(S.get('v21').paper, false);
});

test('the file on disk is what the loader read', () => {
  const doc = JSON.parse(fs.readFileSync(FILE, 'utf8'));
  assert.deepEqual(S.parse(doc).map((s) => ({ ...s, alert_types: [...s.alert_types] })),
    doc.sources);
});

test('a malformed registry is refused, by name', () => {
  const good = () => ({ schema_version: 1, sources: [
    { id: 'v21', label: 'v2.1 flips', paper: false, alert_types: ['V21_FLIP'] },
  ] });
  assert.equal(S.parse(good()).length, 1);
  const bad = [
    null, [], { schema_version: 1 },
    { ...good(), schema_version: '1' },
    { schema_version: 1, sources: [{ ...good().sources[0], paper: 0 }] },
    { schema_version: 1, sources: [{ ...good().sources[0], extra: 1 }] },
    { schema_version: 1, sources: [good().sources[0], good().sources[0]] },
  ];
  for (const doc of bad) {
    assert.throws(() => S.parse(doc), (e) => e.name === 'RegistryError', JSON.stringify(doc));
  }
});

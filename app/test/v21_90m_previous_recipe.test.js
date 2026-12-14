'use strict';
/**
 * While the 90m view is public, the website's 4h v2.1 board says it is the
 * previous recipe, as /v21 does on Telegram. While it is off, the board's
 * answer is the one it was, the very same object, and the page draws what it
 * drew.
 */
const test = require('node:test');
const assert = require('node:assert/strict');

const Site = require('./helpers/v21_site');
const Site90 = require('./helpers/v21_90m_site');
const Flag = require('../lib/v21_90m_flag');
const Model = require('../public/js/v21-board-model');

const OFF_VALUES = [undefined, '', '0', 'false', 'yes', 'on', 'enabled', ' 2 '];

async function boardWithFlag(value, who = 'member') {
  return Site90.withFlag(value, () => Site.withReading(Site.reading(), (port) => Site.get(port, '/api/signals/v21', who)));
}

test('off, the 4h board answer is unchanged: its keys are the ones it had, and no note', async () => {
  for (const value of OFF_VALUES) {
    for (const who of ['member', 'visitor']) {
      const r = await boardWithFlag(value, who);
      assert.equal(r.status, 200);
      assert.deepEqual(Object.keys(r.data).sort(), ['state', 'v21'], `${value} ${who}`);
    }
  }
});

test('off, the note is not added and the answer is the same object', () => {
  const payload = { state: 'read', v21: { rows: [] } };
  let asked = 0;
  const since = () => { asked += 1; return '13 Dec 2026, 08:27 CET'; };
  for (const value of OFF_VALUES) {
    const env = value === undefined ? {} : { [Flag.FLAG]: value };
    assert.equal(Flag.withPreviousRecipe(payload, since, env), payload, String(value));
  }
  assert.equal(asked, 0, 'off reads nothing about the 90m view');
});

test('on, the 4h board says it is the previous recipe, with the 90m start when one is held', () => {
  const payload = { state: 'read', v21: { rows: [] } };
  const on = { [Flag.FLAG]: 'true' };
  assert.deepEqual(Flag.withPreviousRecipe(payload, () => '13 Dec 2026, 08:27 CET', on), {
    ...payload,
    recipe_note: 'Previous recipe (4h). The live strategy moved to 90m on 13 Dec 2026, 08:27 CET.',
  });
  assert.deepEqual(Flag.withPreviousRecipe(payload, () => null, on), {
    ...payload, recipe_note: 'Previous recipe (4h). The live strategy moved to 90m.',
  });
  assert.equal(payload.recipe_note, undefined, 'the answer it was handed is not changed');
  const thrown = Flag.withPreviousRecipe(payload, () => { throw new Error('x'); }, on);
  assert.equal(thrown.recipe_note, 'Previous recipe (4h). The live strategy moved to 90m.');
});

test('on, the door carries the note to a member and a visitor', async () => {
  for (const who of ['member', 'visitor']) {
    const r = await boardWithFlag('1', who);
    assert.equal(r.status, 200);
    assert.match(r.data.recipe_note, /^Previous recipe \(4h\)\. The live strategy moved to 90m/);
  }
});

test('the 4h panel draws the note when there is one, and nothing new when there is not', async () => {
  const off = (await boardWithFlag(undefined)).data;
  const on = (await boardWithFlag('true')).data;
  const without = Model.boardHtml(off);
  const withNote = Model.boardHtml(on);
  assert.doesNotMatch(without, /Previous recipe/);
  assert.match(withNote, /Previous recipe \(4h\)\. The live strategy moved to 90m/);
  assert.equal(withNote.replace(/<p class="small mb-2" role="note">[\s\S]*?<\/p>/, ''), without,
    'the note is the only difference');
  const evil = Model.boardHtml({ ...on, recipe_note: '<img src=x onerror=alert(1)>' });
  assert.ok(!evil.includes('<img src=x'));
});

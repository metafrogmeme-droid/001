'use strict';
/**
 * The v2.1 board can say that the live execution bot may differ from it.
 *
 * The board draws the recipe this repository's bot computes the v2.1 signal
 * with (bot/core/v21/recipe.py), and that recipe stays as it is. The bot that
 * executes v2.1 live is a separate program. It may enter a flip later than
 * the board's entry window, and on its real-size tier it may cap its stop at
 * a percent of the entry. Neither number is this repository's to know, so the
 * operator states them in the website's own settings
 * (lib/v21_live_note.js), and the recipe block then says that live may
 * differ, and by how much.
 *
 * Held here:
 *
 * UNSET, NOTHING CHANGES. The answers of both doors and the markup of the
 * board and the card are what they were, byte for byte.
 *
 * THE BOT'S RECIPE IS NOT RESTATED. The note says "3 ATR" and "15m" because
 * the recipe the bot pushed says so (its labels), not because this file or
 * the page holds a copy.
 *
 * A VALUE THAT CANNOT BE READ IS LEFT OUT, never drawn as a number, and a
 * window that is not wider than the board's own is not called wider.
 *
 * Driven over HTTP against the real routers for the doors, and through the
 * page model for the markup.
 */
const test = require('node:test');
const assert = require('node:assert/strict');

const V21 = require('../lib/v21_signals');
const Access = require('../lib/signal_access');
const Note = require('../lib/v21_live_note');
const M = require('../public/js/v21-board-model');
const site = require('./helpers/v21_site');

const SNAP = site.FIXTURE.snapshot;
const AT = SNAP.now_ms;
const ENV_MINUTES = 'V21_LIVE_LATE_ENTRY_MINUTES';
const ENV_CAP = 'V21_LIVE_STOP_CAP_PCT';

const BOTH = 'The live execution bot may use a wider late-entry window (up to 90 minutes from '
  + 'the first 15m close of the new side) and, on its real-size tier, a capped stop (the nearer '
  + 'of 3 ATR and 8% from the entry).';
const WINDOW_ONLY = 'The live execution bot may use a wider late-entry window (up to 90 minutes '
  + 'from the first 15m close of the new side).';
const CAP_ONLY = 'On its real-size tier, the live execution bot may use a capped stop (the '
  + 'nearer of 3 ATR and 8% from the entry).';

const wire = (x) => JSON.parse(JSON.stringify(x));
const plain = (html) => html.replace(/<[^>]*>/g, ' ')
  .replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>')
  .replace(/&quot;/g, '"').replace(/&#39;/g, "'")
  .replace(/\s+/g, ' ').trim();
const NOTE_MARK = 'data-v21-note="live"';

/** Run `fn` with the two settings as given (undefined unsets), then put them back. */
async function withSettings(values, fn) {
  const before = { [ENV_MINUTES]: process.env[ENV_MINUTES], [ENV_CAP]: process.env[ENV_CAP] };
  const put = (vals) => {
    for (const [k, v] of Object.entries(vals)) {
      if (v === undefined) delete process.env[k]; else process.env[k] = v;
    }
  };
  put({ [ENV_MINUTES]: undefined, [ENV_CAP]: undefined, ...values });
  try { return await fn(); } finally { put(before); }
}

/** What GET /api/signals/v21 answers, built the way the route builds it. */
function boardAnswer(who, note, block = SNAP) {
  const reading = V21.readBoard({ v21: block }, true, AT);
  const body = { state: reading.state, v21: Access.v21BoardFor(who === 'member', reading.board) };
  return wire(note === undefined ? body : { ...body, live_execution: note });
}

/** What GET /api/signal/v21?symbol= answers a member. */
function cardAnswer(asked, note, block = SNAP) {
  const { board } = V21.readBoard({ v21: block }, true, AT);
  const symbol = V21.resolveSymbol(board, asked);
  const body = {
    state: board.state, symbol, as_of_ms: board.as_of_ms, fresh_until_ms: board.fresh_until_ms,
    served_at_ms: board.served_at_ms, row: board.rows.find((r) => r.symbol === symbol),
    recipe: board.recipe,
  };
  return wire(note === undefined ? body : { ...body, live_execution: note });
}

function noteOf(html) {
  const at = html.indexOf(NOTE_MARK);
  if (at < 0) return null;
  const end = html.indexOf('</p>', at);
  return plain(html.slice(html.lastIndexOf('<p', at), end + 4));
}

function quietly(fn) {
  const warn = console.warn;
  const said = [];
  console.warn = (...args) => { said.push(args.join(' ')); };
  try { return { value: fn(), said }; } finally { console.warn = warn; }
}

// ── the setting ─────────────────────────────────────────────────────────────

test('unset or blank, there is nothing to say and an answer is passed through untouched', () => {
  for (const env of [{}, { [ENV_MINUTES]: '', [ENV_CAP]: '  ' }]) {
    Note._forgetWarnings();
    const { value, said } = quietly(() => Note.liveExecution(env));
    assert.equal(value, null);
    assert.deepEqual(said, [], 'a blank value is unset, not an unreadable one');
    const body = { state: 'read', v21: {} };
    assert.equal(Note.withLiveExecution(body, env), body, 'the same object, not a copy');
  }
});

test('the two values the operator states are read as numbers', () => {
  assert.deepEqual(Note.liveExecution({ [ENV_MINUTES]: '90', [ENV_CAP]: '8' }),
    { late_entry_minutes: 90, stop_cap_pct: 8 });
  assert.deepEqual(Note.liveExecution({ [ENV_MINUTES]: ' 1440 ' }), { late_entry_minutes: 1440 });
  assert.deepEqual(Note.liveExecution({ [ENV_CAP]: '7.5' }), { stop_cap_pct: 7.5 });
  assert.deepEqual(Note.liveExecution({ [ENV_CAP]: '50' }), { stop_cap_pct: 50 });
  assert.deepEqual(Note.liveExecution({ [ENV_MINUTES]: '1' }), { late_entry_minutes: 1 });
  const body = { state: 'read' };
  assert.deepEqual(Note.withLiveExecution(body, { [ENV_MINUTES]: '90' }),
    { state: 'read', live_execution: { late_entry_minutes: 90 } });
  assert.deepEqual(body, { state: 'read' }, 'the answer it was given is not changed');
});

test('a value that is set and cannot be read is left out, and the other still counts', () => {
  for (const bad of ['0', '1441', '90m', '-5', '9.5', 'abc', '1e2', '0x5A', '90 min']) {
    const { value, said } = quietly(() => Note.liveExecution({ [ENV_MINUTES]: bad, [ENV_CAP]: '8' }));
    assert.deepEqual(value, { stop_cap_pct: 8 }, `minutes ${JSON.stringify(bad)}`);
    assert.ok(said.length <= 1);
  }
  for (const bad of ['0', '0.00', '51', '8%', '-1', '7.555', 'abc', '1e1', '.5', '8.']) {
    const { value } = quietly(() => Note.liveExecution({ [ENV_MINUTES]: '90', [ENV_CAP]: bad }));
    assert.deepEqual(value, { late_entry_minutes: 90 }, `percent ${JSON.stringify(bad)}`);
  }
  const { value } = quietly(() => Note.liveExecution({ [ENV_MINUTES]: 'soon', [ENV_CAP]: 'lots' }));
  assert.equal(value, null, 'nothing readable is nothing to say, not a zero');
});

test('an unreadable value is named in the log once, by its name and never its text', () => {
  Note._forgetWarnings();
  const first = quietly(() => Note.liveExecution({ [ENV_CAP]: 'SECRET-LOOKING-TEXT' }));
  const again = quietly(() => Note.liveExecution({ [ENV_CAP]: 'SECRET-LOOKING-TEXT' }));
  assert.equal(first.said.length, 1);
  assert.match(first.said[0], /V21_LIVE_STOP_CAP_PCT/);
  assert.ok(!first.said[0].includes('SECRET-LOOKING-TEXT'));
  assert.equal(again.said.length, 0, 'once, not on every request');
  const fine = quietly(() => Note.liveExecution({ [ENV_MINUTES]: '90', [ENV_CAP]: '8' }));
  assert.equal(fine.said.length, 0, 'a readable value is not complained about');
  Note._forgetWarnings();
});

// ── the doors ───────────────────────────────────────────────────────────────

test('unset, both doors answer exactly what they answered before', async () => {
  await withSettings({}, () => site.withReading(site.reading(), async (port) => {
    for (const who of ['member', 'visitor']) {
      const r = await site.get(port, '/api/signals/v21', who);
      assert.equal(r.status, 200);
      assert.deepEqual(Object.keys(r.data), ['state', 'v21'], who);
    }
    const card = await site.get(port, '/api/signal/v21?symbol=ARB', 'member');
    assert.deepEqual(Object.keys(card.data),
      ['state', 'symbol', 'as_of_ms', 'fresh_until_ms', 'served_at_ms', 'row', 'recipe']);
  }));
});

test('set, the board door carries the note beside the board, to members and visitors', async () => {
  await withSettings({ [ENV_MINUTES]: '90', [ENV_CAP]: '8' },
    () => site.withReading(site.reading(), async (port) => {
      for (const who of ['member', 'visitor']) {
        const r = await site.get(port, '/api/signals/v21', who);
        assert.equal(r.status, 200);
        assert.deepEqual(r.data.live_execution, { late_entry_minutes: 90, stop_cap_pct: 8 }, who);
        // Beside the board, never inside the bot's recipe: that is still the
        // bot's, number for number.
        assert.deepEqual(r.data.v21.recipe, wire(SNAP.recipe), who);
        assert.equal(r.data.v21.recipe.stale_flip_max_age_minutes, 30);
        assert.equal(r.data.v21.recipe.stop_atr_mult, '3.0');
        assert.equal('live_execution' in r.data.v21, false);
      }
    }));
});

test('set, a member\'s one-market answer carries it, and a visitor\'s locked answer does not', async () => {
  await withSettings({ [ENV_MINUTES]: '90' }, () => site.withReading(site.reading(), async (port) => {
    const member = await site.get(port, '/api/signal/v21?symbol=ARB', 'member');
    assert.deepEqual(member.data.live_execution, { late_entry_minutes: 90 });
    assert.deepEqual(member.data.recipe, wire(SNAP.recipe));
    const visitor = await site.get(port, '/api/signal/v21?symbol=ARB', 'visitor');
    assert.deepEqual(Object.keys(visitor.data), ['symbol', 'base', 'locked', 'note', 'join'],
      'a locked answer draws no recipe, so it carries no note about one');
  }));
});

test('the doors read the setting when asked, not once at start', async () => {
  await site.withReading(site.reading(), async (port) => {
    await withSettings({}, async () => {
      const r = await site.get(port, '/api/signals/v21', 'visitor');
      assert.equal('live_execution' in r.data, false);
    });
    await withSettings({ [ENV_CAP]: '8' }, async () => {
      const r = await site.get(port, '/api/signals/v21', 'visitor');
      assert.deepEqual(r.data.live_execution, { stop_cap_pct: 8 });
    });
  });
});

// ── the markup ──────────────────────────────────────────────────────────────

test('with no note, the board and the card are drawn exactly as before', () => {
  for (const who of ['member', 'visitor']) {
    const html = M.boardHtml(boardAnswer(who));
    assert.equal(html.includes(NOTE_MARK), false, who);
    assert.equal(M.boardHtml(boardAnswer(who, null)), html, `${who}: a null note is no note`);
  }
  const card = M.cardHtml(cardAnswer('ARB'));
  assert.equal(card.includes(NOTE_MARK), false);
});

test('the note says both, inside the recipe block and after the bot\'s own lines', () => {
  const html = M.boardHtml(boardAnswer('visitor', { late_entry_minutes: 90, stop_cap_pct: 8 }));
  assert.equal(noteOf(html), BOTH);
  const recipe = html.slice(html.indexOf('<details'), html.indexOf('</details>'));
  assert.ok(recipe.includes(NOTE_MARK), 'inside the recipe block');
  assert.ok(recipe.indexOf('</ul>') < recipe.indexOf(NOTE_MARK), 'after the recipe\'s lines');
  // The recipe the board computes is unchanged: its own window and stop.
  for (const line of SNAP.recipe.lines) assert.ok(plain(html).includes(line), line);
  assert.ok(plain(html).includes('A flip is an entry for 30 minutes'));
  assert.ok(plain(html).includes('Stop on the mark price 3 ATR from the entry.'));
});

test('one value says only its own half', () => {
  assert.equal(noteOf(M.boardHtml(boardAnswer('member', { late_entry_minutes: 90 }))), WINDOW_ONLY);
  assert.equal(noteOf(M.boardHtml(boardAnswer('member', { stop_cap_pct: 8 }))), CAP_ONLY);
});

test('a window that is not wider than the board\'s own is not called wider', () => {
  for (const minutes of [30, 20, 1]) {
    assert.equal(noteOf(M.boardHtml(boardAnswer('member', { late_entry_minutes: minutes }))), null,
      `${minutes} minutes against the recipe's 30`);
    assert.equal(
      noteOf(M.boardHtml(boardAnswer('member', { late_entry_minutes: minutes, stop_cap_pct: 8 }))),
      CAP_ONLY);
  }
  assert.equal(noteOf(M.boardHtml(boardAnswer('member', { late_entry_minutes: 31 }))),
    WINDOW_ONLY.replace('90', '31'));
});

test('the multiple and the check are the recipe\'s own words, not a copy', () => {
  const block = structuredClone(SNAP);
  block.recipe.labels.stop_atr = '4';
  block.recipe.labels.check = '5m';
  const note = { late_entry_minutes: 90, stop_cap_pct: 7.5 };
  assert.equal(noteOf(M.boardHtml(boardAnswer('member', note, block))),
    'The live execution bot may use a wider late-entry window (up to 90 minutes from the first '
    + '5m close of the new side) and, on its real-size tier, a capped stop (the nearer of 4 ATR '
    + 'and 7.5% from the entry).');
  block.recipe.labels.check = '15m<b>';
  const html = M.boardHtml(boardAnswer('member', note, block));
  const raw = html.slice(html.indexOf(NOTE_MARK), html.indexOf('</p>', html.indexOf(NOTE_MARK)));
  assert.ok(raw.includes('15m&lt;b&gt;'), 'the recipe\'s words are escaped like every other');
});

test('a note the page cannot read is left out, and the board is still drawn', () => {
  const unreadable = [
    'yes', 5, [], { late_entry_minutes: '90' }, { late_entry_minutes: 90.5 },
    { late_entry_minutes: -90 }, { late_entry_minutes: null }, { stop_cap_pct: '8' },
    { stop_cap_pct: 0 }, { stop_cap_pct: -2 }, { stop_cap_pct: null }, {},
  ];
  for (const note of unreadable) {
    const html = M.boardHtml(boardAnswer('member', note));
    assert.equal(html.includes(NOTE_MARK), false, JSON.stringify(note));
    assert.equal(html, M.boardHtml(boardAnswer('member')), JSON.stringify(note));
  }
  assert.equal(noteOf(M.boardHtml(boardAnswer('member', { late_entry_minutes: '90', stop_cap_pct: 8 }))),
    CAP_ONLY, 'the readable half of a half-readable note');
});

test('the one-market card carries the same note in its recipe block', () => {
  const html = M.cardHtml(cardAnswer('ARB', { late_entry_minutes: 90, stop_cap_pct: 8 }));
  assert.equal(noteOf(html), BOTH);
  const recipe = html.slice(html.indexOf('<details'), html.indexOf('</details>'));
  assert.ok(recipe.includes(NOTE_MARK));
  // The card's own stop line is still the board's reference: 3 ATR.
  assert.match(plain(html), /Stop ref \$[0-9.,]+ \(3 ATR, on the mark price\)/);
});

'use strict';
/**
 * Gate sheets (app/lib/gate_sheets.js): the strategy lab's published result
 * for each gate, one file per strategy agent.
 *
 * The rule under test is the repo's: unreadable is never zero, and absent is
 * never a measurement. A sheet is `absent` (no file: "No gate sheet published
 * yet"), `unreadable` (a file that is not this format: none of it shown), or
 * `published`. A gate a published sheet leaves out is `reported: false`, which
 * is neither a pass nor a fail. Every refusal below is paired with the sheet it
 * refuses being accepted once the one fault is fixed, so a validator that
 * refused everything would fail here too.
 */

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const sheets = require('../lib/gate_sheets');
const { GATES } = require('../public/js/strategy-gates');

const REPO = path.join(__dirname, '..', '..');
const TODAY = '2026-12-09';

function tmpDir() { return fs.mkdtempSync(path.join(os.tmpdir(), 'gate-sheets-')); }

/** A complete, valid sheet: every gate reported, every blocking gate a pass. */
function goodSheet(slug = 'scalper') {
  return {
    schema: sheets.SCHEMA,
    slug,
    published_at: '2026-12-08',
    gates: GATES.map((g) => ({ id: g.id, status: g.blocking ? 'pass' : 'info',
      date: '2026-12-07', lab_commit: 'abc1234' })),
  };
}

function write(dir, slug, body) {
  fs.writeFileSync(path.join(dir, `${slug}.json`), typeof body === 'string' ? body : JSON.stringify(body));
}

// ── the three states ────────────────────────────────────────────────────────

test('no file is absent, and a valid file is published, from the same directory', () => {
  const dir = tmpDir();
  assert.deepEqual(sheets.readGateSheet('scalper', { dir, today: TODAY }), { state: 'absent' });
  write(dir, 'scalper', goodSheet());
  const r = sheets.readGateSheet('scalper', { dir, today: TODAY });
  assert.equal(r.state, 'published');
  assert.deepEqual(r.sheet.gates.map((g) => g.id), GATES.map((g) => g.id),
    'every gate, in the gates’ own order');
  assert.ok(r.sheet.gates.every((g) => g.reported === true));
  assert.equal(r.verdict.state, 'passed');
  assert.equal(r.verdict.blocking_total, GATES.filter((g) => g.blocking).length);
});

test('an absent directory is an absent sheet, and another I/O failure is unreadable, not absent', () => {
  assert.equal(sheets.readGateSheet('scalper', { dir: path.join(tmpDir(), 'none'), today: TODAY }).state, 'absent');
  // A directory path that runs through a FILE fails with ENOTDIR: the sheet
  // could not be opened, which is not the lab never having written one.
  const dir = tmpDir();
  const file = path.join(dir, 'plain');
  fs.writeFileSync(file, 'x');
  const r = sheets.readGateSheet('scalper', { dir: file, today: TODAY });
  assert.equal(r.state, 'unreadable');
  assert.equal(r.reason, 'io');
  assert.equal(r.error, 'ENOTDIR');
});

test('a folder in place of the file, and an oversized file, are unreadable', () => {
  const dir = tmpDir();
  fs.mkdirSync(path.join(dir, 'scalper.json'));
  assert.deepEqual(sheets.readGateSheet('scalper', { dir, today: TODAY }),
    { state: 'unreadable', reason: 'not_a_file' });
  const big = tmpDir();
  const s = goodSheet();
  s.gates[0].note = 'x';
  write(big, 'scalper', JSON.stringify(s) + ' '.repeat(sheets.MAX_BYTES));
  assert.deepEqual(sheets.readGateSheet('scalper', { dir: big, today: TODAY }),
    { state: 'unreadable', reason: 'too_large' });
});

test('a file that is not JSON is unreadable and shows nothing from it', () => {
  const dir = tmpDir();
  write(dir, 'scalper', '{"schema": "runeclaw.gate-sheet/1", ');
  const r = sheets.readGateSheet('scalper', { dir, today: TODAY });
  assert.deepEqual(r, { state: 'unreadable', reason: 'not_json' });
});

test('an invalid sheet is unreadable with its problems, and carries none of its rows', () => {
  const dir = tmpDir();
  const s = goodSheet();
  s.gates[0].status = 'info';           // a blocking gate cannot merely inform
  write(dir, 'scalper', s);
  const r = sheets.readGateSheet('scalper', { dir, today: TODAY });
  assert.equal(r.state, 'unreadable');
  assert.equal(r.reason, 'invalid');
  assert.ok(Array.isArray(r.problems) && r.problems.length === 1, JSON.stringify(r.problems));
  assert.equal(r.sheet, undefined, 'part of a sheet is not the sheet');
  assert.equal(r.verdict, undefined);
});

test('a slug that is not one is refused before any path is built', () => {
  for (const bad of ['../etc/passwd', 'Scalper', '', '-x', 'a/b', 'a'.repeat(65)]) {
    assert.throws(() => sheets.readGateSheet(bad, { dir: tmpDir() }), TypeError, bad);
  }
});

// ── the format, one fault at a time ─────────────────────────────────────────

/** Each case breaks one rule; `fix` puts it back. Both arms are asserted. */
const CASES = [
  ['unknown top-level field', (s) => { s.result = 'great'; }, (s) => { delete s.result; }],
  ['wrong schema', (s) => { s.schema = 'runeclaw.gate-sheet/2'; }, (s) => { s.schema = sheets.SCHEMA; }],
  ['slug other than the file name', (s) => { s.slug = 'dip-sniper'; }, (s) => { s.slug = 'scalper'; }],
  ['published_at not a calendar day', (s) => { s.published_at = '2026-02-30'; }, (s) => { s.published_at = '2026-12-08'; }],
  ['published_at after today', (s) => { s.published_at = '2026-12-10'; }, (s) => { s.published_at = TODAY; }],
  ['gates empty', (s) => { s.gates = []; }, (s) => { s.gates = goodSheet().gates; }],
  ['gates not a list', (s) => { s.gates = { g1_in_sample: 'pass' }; }, (s) => { s.gates = goodSheet().gates; }],
  ['a gate is not an object', (s) => { s.gates[0] = 'pass'; }, (s) => { s.gates[0] = goodSheet().gates[0]; }],
  ['a gate this site does not name', (s) => { s.gates[0].id = 'g5_vibes'; }, (s) => { s.gates[0].id = 'g1_in_sample'; }],
  ['a gate reported twice', (s) => { s.gates.push({ ...s.gates[0] }); }, (s) => { s.gates.pop(); }],
  ['a blocking gate reporting info', (s) => { s.gates[1].status = 'info'; }, (s) => { s.gates[1].status = 'fail'; }],
  ['an info gate reporting pass', (s) => { s.gates[s.gates.length - 1].status = 'pass'; },
    (s) => { s.gates[s.gates.length - 1].status = 'info'; }],
  ['a status in capitals', (s) => { s.gates[0].status = 'PASS'; }, (s) => { s.gates[0].status = 'pass'; }],
  ['a gate date that is not a day', (s) => { s.gates[0].date = '7 Dec 2026'; }, (s) => { s.gates[0].date = '2026-12-07'; }],
  ['a gate date after the sheet’s own', (s) => { s.gates[0].date = '2026-12-09'; }, (s) => { s.gates[0].date = '2026-12-08'; }],
  ['a lab commit that is not hex', (s) => { s.gates[0].lab_commit = 'main'; }, (s) => { s.gates[0].lab_commit = 'deadbeef'; }],
  ['a lab commit too short', (s) => { s.gates[0].lab_commit = 'abc12'; }, (s) => { s.gates[0].lab_commit = 'abc123456789'; }],
  ['an unknown field on a gate', (s) => { s.gates[0].sharpe = 2.1; }, (s) => { delete s.gates[0].sharpe; }],
  ['a note longer than the cap', (s) => { s.gates[0].note = 'x'.repeat(sheets.NOTE_MAX + 1); },
    (s) => { s.gates[0].note = 'x'.repeat(sheets.NOTE_MAX); }],
  ['a note that is not text', (s) => { s.gates[0].note = 3; }, (s) => { s.gates[0].note = 'three windows'; }],
  ['a note with a control character', (s) => { s.gates[0].note = 'a\u0007b'; }, (s) => { s.gates[0].note = 'a b'; }],
];

for (const [name, breakIt, fixIt] of CASES) {
  test(`refused: ${name}; accepted once fixed`, () => {
    const s = goodSheet();
    breakIt(s);
    const bad = sheets.validate(s, 'scalper', { today: TODAY });
    assert.equal(bad.ok, false, `${name} was accepted`);
    assert.ok(bad.problems.length >= 1);
    fixIt(s);
    const good = sheets.validate(s, 'scalper', { today: TODAY });
    assert.equal(good.ok, true, `${name}, fixed, was still refused: ${JSON.stringify(good.problems)}`);
  });
}

test('a problem names the field, never a value from the file', () => {
  const s = goodSheet();
  s.gates[0].status = '<img src=x onerror=alert(1)>';
  s.gates[1].id = '<b>pwned</b>';
  s['<i>key</i>'] = 1;
  const r = sheets.validate(s, 'scalper', { today: TODAY });
  assert.equal(r.ok, false);
  const text = r.problems.join('\n');
  assert.doesNotMatch(text, /<img|pwned|onerror/);
  assert.match(text, /gates\[0\]\.status must be pass or fail for g1_in_sample/);
  assert.match(text, /gates\[1\]\.id is not a gate this site names/);
});

// ── a gate left out, and the verdict ────────────────────────────────────────

test('a gate the sheet leaves out is not reported: neither a pass nor a fail', () => {
  const s = goodSheet();
  s.gates = s.gates.filter((g) => g.id !== 'delay_1bar' && g.id !== 'regime_split');
  const r = sheets.validate(s, 'scalper', { today: TODAY });
  assert.equal(r.ok, true);
  const row = (id) => r.sheet.gates.find((g) => g.id === id);
  assert.deepEqual(row('delay_1bar'), { id: 'delay_1bar', label: '+1-bar delay check', blocking: true, reported: false });
  assert.equal(row('delay_1bar').status, undefined, 'a missing gate carries no status at all');
  assert.equal(row('regime_split').reported, false);
  assert.equal(row('cost_2x').reported, true);
  const v = sheets.verdict(r.sheet);
  assert.equal(v.state, 'incomplete', 'seven passes and a gap is not "passed"');
  assert.equal(v.blocking_reported, v.blocking_total - 1);
  assert.deepEqual(v.blocking_failed, []);
});

test('the verdict: any blocking fail rejects; all blocking passes pass; info gates never decide', () => {
  const all = sheets.validate(goodSheet(), 'scalper', { today: TODAY }).sheet;
  assert.equal(sheets.verdict(all).state, 'passed');

  const failed = goodSheet();
  failed.gates.find((g) => g.id === 'cost_2x').status = 'fail';
  const fv = sheets.verdict(sheets.validate(failed, 'scalper', { today: TODAY }).sheet);
  assert.equal(fv.state, 'rejected');
  assert.deepEqual(fv.blocking_failed, ['cost_2x']);

  // A fail beside a gap is still a rejection: the failure is known.
  const both = goodSheet();
  both.gates = both.gates.filter((g) => g.id !== 'g1_in_sample');
  both.gates.find((g) => g.id === 'best_trade_removed').status = 'fail';
  assert.equal(sheets.verdict(sheets.validate(both, 'scalper', { today: TODAY }).sheet).state, 'rejected');

  // Only info gates reported: nothing blocking is known, so nothing passed.
  const infoOnly = goodSheet();
  infoOnly.gates = infoOnly.gates.filter((g) => !GATES.find((x) => x.id === g.id).blocking);
  const iv = sheets.verdict(sheets.validate(infoOnly, 'scalper', { today: TODAY }).sheet);
  assert.equal(iv.state, 'incomplete');
  assert.equal(iv.blocking_reported, 0);
});

test('a note is kept as the lab wrote it, and only on a reported gate', () => {
  const s = goodSheet();
  s.gates[0].note = 'Edge held on 3 of 3 windows.';
  const r = sheets.validate(s, 'scalper', { today: TODAY });
  assert.equal(r.sheet.gates[0].note, 'Edge held on 3 of 3 windows.');
  assert.equal(r.sheet.gates[1].note, undefined);
});

// ── the committed sheets and the documented format ──────────────────────────

test('every committed gate sheet is valid, and named for its slug', () => {
  const dir = path.join(REPO, 'benchmark', 'gate-sheets');
  const files = fs.readdirSync(dir).filter((f) => f.endsWith('.json'));
  for (const f of files) {
    const slug = f.replace(/\.json$/, '');
    assert.match(slug, sheets.SLUG_RE, `${f} is not named for a slug`);
    const r = sheets.readGateSheet(slug, { dir });
    assert.equal(r.state, 'published', `${f}: ${JSON.stringify(r.problems || r.reason)}`);
  }
  // The README is the one non-sheet file the folder keeps.
  assert.ok(fs.existsSync(path.join(dir, 'README.md')));
});

test('the README’s gate table is the list in strategy-gates.js', () => {
  const md = fs.readFileSync(path.join(REPO, 'benchmark', 'gate-sheets', 'README.md'), 'utf8');
  const section = md.slice(md.indexOf('## The gates'));
  const rows = [...section.matchAll(/^\| `([a-z0-9_]+)` \| ([^|]+) \| (yes|no[^|]*) \|$/gm)]
    .map((m) => ({ id: m[1], label: m[2].trim(), blocking: m[3] === 'yes' }));
  assert.deepEqual(rows, GATES.map((g) => ({ id: g.id, label: g.label, blocking: g.blocking })));
  assert.ok(md.includes(sheets.SCHEMA), 'the README names another schema');
  assert.ok(md.includes(String(sheets.NOTE_MAX)), 'the README states another note cap');
});

test('the website reads its copy of the sheets, which sync_content mirrors from benchmark/', () => {
  assert.equal(sheets.DIR, path.join(REPO, 'app', 'content', 'gate-sheets'));
  const { MIRRORS } = require('../scripts/sync_content');
  const m = MIRRORS.find(([from]) => from === 'benchmark/gate-sheets');
  assert.ok(m, 'benchmark/gate-sheets is not mirrored into app/content');
  assert.equal(m[1], 'gate-sheets');
  assert.ok(m[2].test('scalper.json'));
  assert.ok(!m[2].test('README.md'), 'the README stays home');
});

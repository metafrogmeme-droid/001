'use strict';
/**
 * The Gate Passport as the agent page draws it (public/js/gate-passport.js),
 * driven from the answers the route gives.
 *
 * Each part has three answers and each gets its own sentence: no sheet is
 * "No gate sheet published yet", a sheet that could not be read says so and
 * shows no rows, and a gate the sheet leaves out is "Not reported" with no
 * date or commit. Colour is a claim: green only on a reported pass, red only
 * on a reported fail. A passport the page could not fetch says that.
 */

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const GP = require('../public/js/gate-passport.js');
const { GATES } = require('../public/js/strategy-gates');

function sheetRows(mutate) {
  const gates = GATES.map((g) => ({ id: g.id, label: g.label, blocking: g.blocking, reported: true,
    status: g.blocking ? 'pass' : 'info', date: '2026-12-07', lab_commit: 'abc1234' }));
  if (mutate) mutate(gates);
  return gates;
}
function published(gates, verdict) {
  return { state: 'published', sheet: { schema: 'runeclaw.gate-sheet/1', slug: 'scalper',
    published_at: '2026-12-08', gates }, verdict };
}
const NO_CALLS = { state: 'read', calls: [], days: [] };

/** The <tr> of one gate, bounded by its own row element. */
function row(html, id) {
  const at = html.indexOf(`<tr data-gate="${id}">`);
  assert.ok(at >= 0, `no row for ${id}`);
  return html.slice(at, html.indexOf('</tr>', at));
}

// ── the gate sheet ──────────────────────────────────────────────────────────

test('no sheet reads "No gate sheet published yet", with no table and no verdict', () => {
  const html = GP.html({ slug: 'scalper', gate_sheet: { state: 'absent' }, seals: NO_CALLS });
  assert.match(html, /data-gp="sheet-absent"><b>No gate sheet published yet\.<\/b>/);
  assert.doesNotMatch(html, /<table/);
  assert.doesNotMatch(html, /gp-verdict/);
  assert.doesNotMatch(html, /sheet-unreadable/);
});

test('a sheet that could not be read says so, and shows none of its rows', () => {
  for (const gs of [{ state: 'unreadable', reason: 'invalid', problems: ['gates[0].status must be pass or fail'] },
    { state: 'unreadable', reason: 'not_json' }, undefined, { state: 'something-new' }]) {
    const html = GP.html({ slug: 'scalper', gate_sheet: gs, seals: NO_CALLS });
    assert.match(html, /data-gp="sheet-unreadable">This agent’s gate sheet could not be read, so none of its results are shown\./,
      JSON.stringify(gs));
    assert.doesNotMatch(html, /<table/);
    assert.doesNotMatch(html, /No gate sheet published yet/, 'unreadable is not absent');
  }
});

test('a published sheet lists every gate in order, with its result, date and lab commit', () => {
  const html = GP.html({ slug: 'scalper', seals: NO_CALLS,
    gate_sheet: published(sheetRows(), { state: 'passed', blocking_total: 8, blocking_reported: 8, blocking_failed: [] }) });
  const order = [...html.matchAll(/<tr data-gate="([a-z0-9_]+)">/g)].map((m) => m[1]);
  assert.deepEqual(order, GATES.map((g) => g.id));
  const g1 = row(html, 'g1_in_sample');
  assert.match(g1, /<b>G1 in-sample<\/b> <span class="muted gp-tag">blocking<\/span>/);
  assert.match(g1, /<span class="gp-badge" style="color:var\(--up\)">Pass<\/span>/);
  assert.match(g1, /<td class="gp-mono gp-date" data-label="Date">2026-12-07<\/td>/);
  assert.match(g1, /<td class="gp-mono gp-commit" data-label="Lab commit" title="abc1234">abc1234<\/td>/);
  const surv = row(html, 'survivorship');
  assert.match(surv, /info only/);
  assert.match(surv, /<span class="gp-badge" style="color:var\(--text-2\)">Info<\/span>/);
  assert.match(html, /Published 2026-12-08/);
  assert.match(html, /<p class="gp-verdict">Passed every blocking gate \(8 of 8\)\.<\/p>/);
  assert.match(html, /It is not a promise of returns\./);
});

test('a fail is red and only a fail; a gate left out is "Not reported", muted, with no date', () => {
  const gates = sheetRows((gs) => {
    gs.find((g) => g.id === 'cost_2x').status = 'fail';
    const d = gs.find((g) => g.id === 'delay_1bar');
    for (const k of ['status', 'date', 'lab_commit']) delete d[k];
    d.reported = false;
  });
  const html = GP.html({ slug: 'scalper', seals: NO_CALLS,
    gate_sheet: published(gates, { state: 'rejected', blocking_total: 8, blocking_reported: 7, blocking_failed: ['cost_2x'] }) });
  assert.match(row(html, 'cost_2x'), /style="color:var\(--down\)">Fail</);
  const gap = row(html, 'delay_1bar');
  assert.match(gap, /style="color:var\(--text-3\)">Not reported</);
  assert.doesNotMatch(gap, /var\(--up\)|var\(--down\)|Pass<|Fail</, 'a gap is neither result');
  assert.match(gap, /<td class="gp-mono gp-date" data-label="Date">—<\/td>/, 'a gate not reported has no date');
  assert.match(gap, /<td class="gp-mono gp-commit" data-label="Lab commit">—<\/td>/, 'nor a commit');
  assert.equal((html.match(/var\(--down\)/g) || []).length, 2, 'red on the fail and on the rejection line, nowhere else');
  assert.match(html, /Rejected: 1 of 8 blocking gates failed\./);
});

test('incomplete says so in its own words, and an unknown verdict draws no line', () => {
  const inc = GP.html({ slug: 's', seals: NO_CALLS,
    gate_sheet: published(sheetRows(), { state: 'incomplete', blocking_total: 8, blocking_reported: 6, blocking_failed: [] }) });
  assert.match(inc, /Incomplete: 6 of 8 blocking gates reported, none failed\./);
  const none = GP.html({ slug: 's', seals: NO_CALLS, gate_sheet: published(sheetRows(), undefined) });
  assert.doesNotMatch(none, /gp-verdict/);
  const odd = GP.html({ slug: 's', seals: NO_CALLS, gate_sheet: published(sheetRows(), { state: 'great' }) });
  assert.doesNotMatch(odd, /gp-verdict/);
});

test('a status this page does not know reads as not reported, never as a pass', () => {
  const gates = sheetRows((gs) => { gs[0].status = 'excellent'; });
  const html = GP.html({ slug: 's', seals: NO_CALLS, gate_sheet: published(gates, undefined) });
  assert.match(row(html, 'g1_in_sample'), /Not reported/);
});

test('a full lab commit shows its short form, and keeps the whole one in its title', () => {
  const full = '0123456789abcdef0123456789abcdef01234567';
  const gates = sheetRows((gs) => { gs[0].lab_commit = full; });
  const html = GP.html({ slug: 's', seals: NO_CALLS, gate_sheet: published(gates, undefined) });
  assert.match(row(html, 'g1_in_sample'), new RegExp(`title="${full}">0123456</td>`));
});

test('the lab’s note and every value are escaped', () => {
  const gates = sheetRows((gs) => { gs[0].note = '<img src=x onerror=alert(1)>'; gs[1].lab_commit = '"><script>'; });
  const html = GP.html({ slug: 's', seals: NO_CALLS, gate_sheet: published(gates, undefined) });
  assert.doesNotMatch(html, /<img|<script/);
  assert.match(html, /&lt;img src=x onerror=alert\(1\)&gt;/);
});

// ── the sealed calls ────────────────────────────────────────────────────────

const SEAL_A = 'a'.repeat(64);
const SEAL_B = 'b'.repeat(64);
const ROOT = 'c'.repeat(64);

test('calls: none, unreadable and listed are three different sentences', () => {
  const none = GP.html({ seals: NO_CALLS, gate_sheet: { state: 'absent' } });
  assert.match(none, /data-gp="calls-none">No sealed calls for this agent yet\./);
  for (const s of [{ state: 'unreadable', error: 'TypeError' }, undefined, { state: 'read' }]) {
    const bad = GP.html({ seals: s, gate_sheet: { state: 'absent' } });
    assert.match(bad, /data-gp="calls-unreadable">The sealed calls could not be read right now\./, JSON.stringify(s));
    assert.doesNotMatch(bad, /No sealed calls/, 'unreadable is not none');
  }
});

test('each call shows its seal, its day and that day’s root, and links its receipt', () => {
  const html = GP.html({ gate_sheet: { state: 'absent' }, seals: { state: 'read',
    calls: [
      { key: 'arena:000000000000000001', seal: SEAL_A, day: '2026-12-09', source: 'own', in_root: null },
      { key: 'arena:000000000000000002', seal: SEAL_B, day: '2026-12-08', source: 'copied', in_root: true },
      { key: 'arena:000000000000000003', seal: SEAL_B, day: '2026-12-07', source: 'copied', in_root: false },
      { key: 'arena:000000000000000004', seal: SEAL_A, day: '2026-12-06', source: 'copied', in_root: null },
    ],
    days: [
      { day: '2026-12-09', state: 'open' },
      { day: '2026-12-08', state: 'rooted', root: ROOT, seal_count: 4, anchors: [{ chain: 'base', tx: '0x1' }] },
      { day: '2026-12-07', state: 'rooted', root: ROOT, seal_count: 4, anchors: [] },
      { day: '2026-12-06', state: 'unreadable' },
    ] } });
  const items = html.split('<li>').slice(1);
  assert.equal(items.length, 4);
  assert.match(items[0], /<span class="chip">own trade<\/span>/);
  assert.match(items[0], new RegExp(`title="${SEAL_A}">aaaaaaaaaa…aaaaaa</code>`));
  assert.match(items[0], /Day still open: its root is fixed after midnight UTC/);
  assert.doesNotMatch(items[0], /in the root|not in the root/, 'an open day claims nothing about membership');
  assert.match(items[0], /<a href="\/call\/arena%3A000000000000000001">Verify ↗<\/a>/);
  assert.match(items[1], /copied pick/);
  assert.match(items[1], /Day root cccccccccc…cccccc · in the root · anchored on base/);
  assert.match(items[2], /Day root cccccccccc…cccccc · not in the root/);
  assert.doesNotMatch(items[2], /anchored/);
  assert.match(items[3], /Day root could not be read/);
});

// ── the page and the fetch ──────────────────────────────────────────────────

test('load draws the answer, and a failed fetch says the passport could not be read', async () => {
  const host = { innerHTML: '' };
  let asked = null;
  const ok = (body) => async (url) => { asked = url; return { ok: true, status: 200, json: async () => body }; };
  await GP.load(host, 'scalper', ok({ slug: 'scalper', gate_sheet: { state: 'absent' }, seals: NO_CALLS }));
  assert.equal(asked, '/api/public/gate-passport/scalper');
  assert.match(host.innerHTML, /No gate sheet published yet/);

  for (const fetchFn of [async () => ({ ok: false, status: 502, json: async () => ({}) }),
    async () => { throw new TypeError('Failed to fetch'); },
    async () => ({ ok: true, status: 200, json: async () => { throw new SyntaxError('bad'); } })]) {
    const h = { innerHTML: 'stale' };
    await GP.load(h, 'scalper', fetchFn);
    assert.match(h.innerHTML, /data-gp="unreadable">The Gate Passport could not be read right now\./);
    assert.doesNotMatch(h.innerHTML, /No gate sheet published yet|No sealed calls/,
      'a fetch that failed is not an answer of "none"');
  }
});

test('the agent page loads the passport script and draws it into its own host', () => {
  const page = fs.readFileSync(path.join(__dirname, '..', 'public', 'strategy.html'), 'utf8');
  const tag = page.indexOf('<script src="/js/gate-passport.js?v=');
  const inline = page.indexOf('<script>\n(function () {');
  assert.ok(tag > 0 && inline > tag, 'gate-passport.js must load before the page script that calls it');
  const { codeOnly } = require('./helpers/code_only');
  const code = codeOnly(page.slice(inline));
  assert.match(code, /'<div id="gatePassport"><\/div>'/);
  assert.match(code, /window\.GatePassport\.load\(document\.getElementById\('gatePassport'\), slug, window\.fetch\.bind\(window\)\)/);
});

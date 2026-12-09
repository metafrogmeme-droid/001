'use strict';
/**
 * Gate sheets: what the strategy lab found when it put one strategy agent
 * through the gates in `public/js/strategy-gates.js`.
 *
 * ONE FILE PER AGENT, written by the lab and committed:
 * `benchmark/gate-sheets/<slug>.json`. `app/scripts/sync_content.js` copies
 * it into `app/content/gate-sheets/`, which is what this reads, because the
 * web deploy ships `app/` and nothing beside it (the weekly record's
 * precedent, `lib/weekly_record.js`). The format is
 * `benchmark/gate-sheets/README.md`, and `validate` below is the one reading
 * of it: the page, the route and the MCP tool all take a sheet from here.
 *
 * THREE ANSWERS, NEVER TWO. A sheet is
 *
 *   - `absent`: no file for this agent. The lab has published nothing, and
 *     the page says "No gate sheet published yet". Not a fail.
 *   - `unreadable`: a file is there and could not be used (not JSON, or not
 *     this format). The reason is named; nothing from the file is shown,
 *     because a half-valid sheet would print some results as if they were
 *     the whole sheet.
 *   - `published`: every gate the sheet reports, in the gates' own order.
 *
 * A GATE THE SHEET DOES NOT REPORT IS NOT A FAIL, and not a pass either: it is
 * returned as `reported: false`, and the verdict counts it as missing. A
 * blocking gate reports `pass` or `fail`; an information-only gate reports
 * `info`, since it decides nothing. A status outside those, a gate this site
 * does not name, a date that is not a calendar day or lies after the sheet's
 * own date, and any field the format does not have are refused, so a typo in
 * the lab's file is a sheet the page will not show rather than a result it
 * invents.
 *
 * NO RESULT IS EVER WRITTEN HERE. This file reads what the lab published.
 */

const fs = require('node:fs');
const path = require('node:path');
const { GATES, byId } = require('../public/js/strategy-gates');

const SCHEMA = 'runeclaw.gate-sheet/1';
const DIR = path.join(__dirname, '..', 'content', 'gate-sheets');
const SLUG_RE = /^[a-z0-9][a-z0-9-]{0,63}$/;
const DATE_RE = /^(\d{4})-(\d{2})-(\d{2})$/;
const COMMIT_RE = /^[0-9a-f]{7,40}$/;
const NOTE_MAX = 280;
const MAX_BYTES = 64 * 1024;

const TOP_KEYS = ['schema', 'slug', 'published_at', 'gates'];
const GATE_KEYS = ['id', 'status', 'date', 'lab_commit', 'note'];

const isObject = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);

/** True for a real calendar day written YYYY-MM-DD. "2026-02-30" is not one. */
function isCalendarDay(s) {
  const m = DATE_RE.exec(String(s));
  if (!m) return false;
  const d = new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3])));
  return d.toISOString().slice(0, 10) === s;
}

/** The statuses a gate may report: a blocking gate passes or fails; an info gate informs. */
function statusesFor(gate) {
  return gate.blocking ? ['pass', 'fail'] : ['info'];
}

/**
 * Check a parsed sheet against the format. Returns `{ ok: true, sheet }` with
 * the sheet normalised (every gate, in the gates' order), or
 * `{ ok: false, problems }`. The problems name a field and what is wrong with
 * it, never a value from the file, so they can be shown as they are.
 */
function validate(raw, slug, { today = new Date().toISOString().slice(0, 10) } = {}) {
  const problems = [];
  if (!isObject(raw)) return { ok: false, problems: ['the sheet is not a JSON object'] };
  for (const k of Object.keys(raw)) {
    if (!TOP_KEYS.includes(k)) problems.push(`unknown field "${k}"`);
  }
  if (raw.schema !== SCHEMA) problems.push(`schema must be "${SCHEMA}"`);
  if (raw.slug !== slug) problems.push('slug must equal the file name');
  const published = raw.published_at;
  if (!isCalendarDay(published)) problems.push('published_at must be a date, YYYY-MM-DD');
  else if (published > today) problems.push('published_at is after today');
  if (!Array.isArray(raw.gates) || !raw.gates.length) {
    problems.push('gates must be a non-empty list');
    return { ok: false, problems };
  }
  const seen = new Map();
  raw.gates.forEach((g, i) => {
    const at = `gates[${i}]`;
    if (!isObject(g)) { problems.push(`${at} is not an object`); return; }
    for (const k of Object.keys(g)) {
      if (!GATE_KEYS.includes(k)) problems.push(`${at}: unknown field "${k}"`);
    }
    const gate = typeof g.id === 'string' ? byId(g.id) : null;
    if (!gate) { problems.push(`${at}.id is not a gate this site names`); return; }
    if (seen.has(gate.id)) { problems.push(`${at}.id repeats ${gate.id}`); return; }
    const allowed = statusesFor(gate);
    if (!allowed.includes(g.status)) {
      problems.push(`${at}.status must be ${allowed.join(' or ')} for ${gate.id}`);
    }
    if (!isCalendarDay(g.date)) problems.push(`${at}.date must be a date, YYYY-MM-DD`);
    else if (isCalendarDay(published) && g.date > published) {
      problems.push(`${at}.date is after published_at`);
    }
    if (typeof g.lab_commit !== 'string' || !COMMIT_RE.test(g.lab_commit)) {
      problems.push(`${at}.lab_commit must be 7 to 40 lowercase hex characters`);
    }
    if (g.note !== undefined) {
      if (typeof g.note !== 'string' || !g.note.trim()) problems.push(`${at}.note must be text`);
      else if (g.note.length > NOTE_MAX) problems.push(`${at}.note is longer than ${NOTE_MAX} characters`);
      // eslint-disable-next-line no-control-regex
      else if (/[\u0000-\u001f\u007f]/.test(g.note)) problems.push(`${at}.note carries a control character`);
    }
    seen.set(gate.id, g);
  });
  if (problems.length) return { ok: false, problems };
  const gates = GATES.map((gate) => {
    const g = seen.get(gate.id);
    const row = { id: gate.id, label: gate.label, blocking: gate.blocking };
    if (!g) return { ...row, reported: false };
    return { ...row, reported: true, status: g.status, date: g.date, lab_commit: g.lab_commit,
      ...(g.note !== undefined ? { note: g.note } : {}) };
  });
  return { ok: true, sheet: { schema: SCHEMA, slug, published_at: published, gates } };
}

/**
 * What a published sheet says about the blocking gates, counted from its rows.
 * `rejected` when any blocking gate failed; `passed` only when every blocking
 * gate reported a pass; `incomplete` when none failed and some did not report.
 */
function verdict(sheet) {
  const blocking = sheet.gates.filter((g) => g.blocking);
  const reported = blocking.filter((g) => g.reported);
  const failed = reported.filter((g) => g.status === 'fail').map((g) => g.id);
  const state = failed.length ? 'rejected'
    : reported.length === blocking.length ? 'passed' : 'incomplete';
  return { state, blocking_total: blocking.length, blocking_reported: reported.length,
    blocking_failed: failed };
}

/**
 * Read one agent's sheet. `{ state: 'absent' }`, `{ state: 'unreadable',
 * reason, problems? }` or `{ state: 'published', sheet, verdict }`. An I/O
 * failure other than "no such file" is unreadable, named by its code, never
 * absent: a sheet we could not open is not a sheet the lab never wrote.
 */
function readGateSheet(slug, { dir = process.env.GATE_SHEETS_DIR || DIR, today } = {}) {
  if (!SLUG_RE.test(String(slug))) throw new TypeError('invalid agent slug');
  const file = path.join(dir, `${slug}.json`);
  let text;
  try {
    const st = fs.statSync(file);
    if (!st.isFile()) return { state: 'unreadable', reason: 'not_a_file' };
    if (st.size > MAX_BYTES) return { state: 'unreadable', reason: 'too_large' };
    text = fs.readFileSync(file, 'utf8');
  } catch (e) {
    if (e && e.code === 'ENOENT') return { state: 'absent' };
    return { state: 'unreadable', reason: 'io', error: (e && (e.code || e.name)) || 'Error' };
  }
  let raw;
  try { raw = JSON.parse(text); } catch (e) { return { state: 'unreadable', reason: 'not_json' }; }
  const v = validate(raw, slug, today ? { today } : undefined);
  if (!v.ok) return { state: 'unreadable', reason: 'invalid', problems: v.problems };
  return { state: 'published', sheet: v.sheet, verdict: verdict(v.sheet) };
}

module.exports = { readGateSheet, validate, verdict, isCalendarDay, SCHEMA, DIR, SLUG_RE, MAX_BYTES, NOTE_MAX };

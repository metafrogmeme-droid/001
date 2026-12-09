'use strict';
/**
 * The Sealed Gate Passport: lib/gate_passport.js, the public route
 * GET /api/public/gate-passport/:slug, and the MCP tool get_gate_sheet.
 *
 * A composite view, so each part is driven failing on its own: a database
 * that cannot be read must not hide a published gate sheet, and a sheet that
 * cannot be read must not hide the calls. Today's calls have no root yet; a
 * finished day's root is the one seal_roots stores; a seal missing from the
 * leaves its day's root was computed from reads `in_root: false`.
 */
process.env.JWT_SECRET = process.env.JWT_SECRET || 'j'.repeat(64);
delete process.env.DATABASE_URL;

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const http = require('node:http');
const express = require('express');

const { pool } = require('../db');
const { sha256hex, merkleRoot, canonicalLeaves } = require('../lib/sealroot');
const passport = require('../lib/gate_passport');
const sheets = require('../lib/gate_sheets');
const { GATES } = require('../public/js/strategy-gates');

const H = (s) => sha256hex(s);
const DAY_MS = 24 * 3600 * 1000;
const dayOf = (t) => new Date(t).toISOString().slice(0, 10);

let sheetDir;
function useSheets() {
  sheetDir = fs.mkdtempSync(path.join(os.tmpdir(), 'gate-passport-'));
  process.env.GATE_SHEETS_DIR = sheetDir;
}
function publish(slug, mutate) {
  const s = {
    schema: sheets.SCHEMA, slug, published_at: dayOf(Date.now() - DAY_MS),
    gates: GATES.map((g) => ({ id: g.id, status: g.blocking ? 'pass' : 'info',
      date: dayOf(Date.now() - 2 * DAY_MS), lab_commit: '0123abcd' })),
  };
  if (mutate) mutate(s);
  fs.writeFileSync(path.join(sheetDir, `${slug}.json`), JSON.stringify(s));
}

function reset() {
  for (const t of ['arenaTrades', 'arenaPositions', 'sealRoots', 'sealRootAnchors', 'signals']) {
    if (Array.isArray(pool[t])) pool[t].length = 0;
  }
  useSheets();
  require('../routes/gate_passport')._resetCache();
}
test.beforeEach(reset);
test.after(() => { delete process.env.GATE_SHEETS_DIR; });

let nextId = 7000;
function trade(slug, { seal, sealedAt, source = 'manual', key } = {}) {
  const id = nextId++;
  pool.arenaTrades.push({ id, user_id: 55, symbol: 'BTCUSDT', direction: 'LONG', entry: 100,
    exit_price: 101, margin: 40, leverage: 3, pnl: 1.2, reason: 'tp', source,
    trade_key: key || `arena:${String(id).padStart(18, '0')}`, seal: seal === undefined ? H('s' + id) : seal,
    seal_payload: '{}', sealed_at: sealedAt, opened_at: sealedAt, closed_at: new Date(), agent_slug: slug });
  return pool.arenaTrades[pool.arenaTrades.length - 1];
}

// ── the sealed calls ────────────────────────────────────────────────────────

test('only this agent’s sealed rows, newest seal first, own and copied told apart', async () => {
  const y = new Date(Date.now() - DAY_MS);
  const a = trade('scalper', { sealedAt: new Date(y.getTime() - 3600e3) });
  const b = trade('scalper', { sealedAt: y, source: 'agent' });
  trade('scalper', { sealedAt: y, seal: null });              // never sealed: not a sealed call
  trade('dip-sniper', { sealedAt: y });                         // another agent's book
  const out = await passport.sealedCalls('scalper');
  assert.equal(out.state, 'read');
  assert.deepEqual(out.calls.map((c) => c.key), [b.trade_key, a.trade_key]);
  assert.deepEqual(out.calls.map((c) => c.source), ['own', 'copied']);
  assert.equal(out.calls[0].seal, b.seal);
  assert.equal(out.calls[0].sealed_at, y.toISOString());
  // Nothing a public payload must not carry rides along.
  const text = JSON.stringify(out);
  for (const k of ['pnl', 'margin', 'user_id', 'entry', 'exit_price', 'leverage', 'symbol']) {
    assert.ok(!text.includes(`"${k}"`), `${k} reached the passport`);
  }
});

test('the list is capped at the newest calls', async () => {
  const base = Date.now() - 3 * DAY_MS;
  for (let i = 0; i < passport.CALLS_MAX + 5; i++) trade('scalper', { sealedAt: new Date(base + i * 60e3) });
  const out = await passport.sealedCalls('scalper');
  assert.equal(out.calls.length, passport.CALLS_MAX);
  assert.equal(out.calls[0].sealed_at, new Date(base + (passport.CALLS_MAX + 4) * 60e3).toISOString());
});

test('a finished day carries its stored root, and the call is in it; today is open', async () => {
  const y = new Date(Date.now() - DAY_MS);
  const old = trade('scalper', { sealedAt: y });
  const other = trade('dip-sniper', { sealedAt: y });          // same day, another agent: same root
  const now = trade('scalper', { sealedAt: new Date() });
  const out = await passport.sealedCalls('scalper');
  const yd = out.days.find((d) => d.day === dayOf(y));
  assert.equal(yd.state, 'rooted');
  assert.equal(yd.root, merkleRoot(canonicalLeaves([old.seal, other.seal])),
    'the day’s root commits to every seal of the day, not to this agent’s alone');
  assert.equal(yd.seal_count, 2);
  assert.ok(!('leaves' in yd), 'the leaf set stays server-side');
  assert.equal(out.calls.find((c) => c.key === old.trade_key).in_root, true);

  const td = out.days.find((d) => d.day === dayOf(Date.now()));
  assert.deepEqual(td, { day: dayOf(Date.now()), state: 'open' });
  assert.equal(out.calls.find((c) => c.key === now.trade_key).in_root, null,
    'an open day says nothing about membership, either way');
});

test('a seal written into a day after its root was fixed reads not in the root', async () => {
  const y = new Date(Date.now() - DAY_MS);
  trade('scalper', { sealedAt: y });
  const roots = require('../lib/seal_roots');
  await roots.rootForDay(dayOf(y));                            // the day's root is fixed now
  const late = trade('scalper', { sealedAt: y });               // back-inserted afterwards
  const out = await passport.sealedCalls('scalper');
  assert.equal(out.calls.find((c) => c.key === late.trade_key).in_root, false);
  assert.equal(out.days.find((d) => d.day === dayOf(y)).seal_count, 1);
});

test('a finished day whose root could not be read is unreadable, not empty', async () => {
  const y = new Date(Date.now() - DAY_MS);
  const t = trade('scalper', { sealedAt: y });
  const orig = pool.execute.bind(pool);
  pool.execute = async (sql, params) => {
    if (/FROM\s+seal_roots/i.test(sql)) throw new Error('ER_LOCK_WAIT_TIMEOUT');
    return orig(sql, params);
  };
  try {
    const out = await passport.sealedCalls('scalper');
    assert.equal(out.state, 'read');
    assert.deepEqual(out.days, [{ day: dayOf(y), state: 'unreadable' }]);
    assert.equal(out.calls[0].key, t.trade_key);
    assert.equal(out.calls[0].in_root, null);
  } finally { pool.execute = orig; }
});

test('the anchors of a rooted day ride beside its root', async () => {
  const y = new Date(Date.now() - DAY_MS);
  trade('scalper', { sealedAt: y });
  const roots = require('../lib/seal_roots');
  await roots.rootForDay(dayOf(y));
  await roots.recordAnchor(dayOf(y), 'base', '0x' + 'ab'.repeat(32), { block_time: y.toISOString() });
  const out = await passport.sealedCalls('scalper');
  assert.deepEqual(out.days[0].anchors, [{ chain: 'base', tx: '0x' + 'ab'.repeat(32) }]);
});

test('an agent with no sealed rows reads as no calls, which is not unreadable', async () => {
  trade('scalper', { sealedAt: new Date(), seal: null });
  const out = await passport.sealedCalls('scalper');
  assert.deepEqual(out, { state: 'read', calls: [], days: [] });
});

// ── the two parts are omitted apart ─────────────────────────────────────────

test('a database that cannot be read hides the calls, not the published gate sheet', async () => {
  publish('scalper');
  const orig = pool.execute.bind(pool);
  pool.execute = async (sql, params) => {
    if (/FROM\s+arena_trades/i.test(sql)) { const e = new TypeError('connect ECONNREFUSED 10.0.0.5:3306'); throw e; }
    return orig(sql, params);
  };
  try {
    const p = await passport.passportFor('scalper');
    assert.deepEqual(p.seals, { state: 'unreadable', error: 'TypeError' },
      'the class, never the message (which carries a host)');
    assert.equal(p.gate_sheet.state, 'published');
  } finally { pool.execute = orig; }
});

test('a broken gate sheet hides the sheet, not the calls', async () => {
  fs.writeFileSync(path.join(sheetDir, 'scalper.json'), '{not json');
  const t = trade('scalper', { sealedAt: new Date() });
  const p = await passport.passportFor('scalper');
  assert.deepEqual(p.gate_sheet, { state: 'unreadable', reason: 'not_json' });
  assert.equal(p.seals.state, 'read');
  assert.equal(p.seals.calls[0].key, t.trade_key);
});

test('no sheet is absent, beside the calls', async () => {
  trade('scalper', { sealedAt: new Date() });
  const p = await passport.passportFor('scalper');
  assert.deepEqual(p.gate_sheet, { state: 'absent' });
  assert.equal(p.seals.calls.length, 1);
});

// ── the route ───────────────────────────────────────────────────────────────

let server, base;
test.before(async () => {
  const app = express();
  app.use('/api/public/gate-passport', require('../routes/gate_passport'));
  app.use(express.json());
  app.use('/mcp', require('../routes/mcp'));
  await new Promise((res) => { server = app.listen(0, '127.0.0.1', res); });
  base = `http://127.0.0.1:${server.address().port}`;
});
test.after(() => { if (server) server.close(); });

function request(method, p, body) {
  return new Promise((resolve, reject) => {
    const payload = body ? JSON.stringify(body) : null;
    const r = http.request(`${base}${p}`, { method,
      headers: payload ? { 'Content-Type': 'application/json' } : {} }, (res) => {
      let d = '';
      res.on('data', (c) => { d += c; });
      res.on('end', () => resolve({ status: res.statusCode, body: d ? JSON.parse(d) : null }));
    });
    r.on('error', reject);
    if (payload) r.write(payload);
    r.end();
  });
}

test('the route answers both parts for a slug, and refuses a slug that is not one', async () => {
  publish('scalper', (s) => { s.gates.find((g) => g.id === 'cost_2x').status = 'fail'; });
  const t = trade('scalper', { sealedAt: new Date(Date.now() - DAY_MS) });
  const r = await request('GET', '/api/public/gate-passport/scalper');
  assert.equal(r.status, 200);
  assert.equal(r.body.slug, 'scalper');
  assert.equal(r.body.gate_sheet.state, 'published');
  assert.equal(r.body.gate_sheet.verdict.state, 'rejected');
  assert.deepEqual(r.body.gate_sheet.verdict.blocking_failed, ['cost_2x']);
  assert.equal(r.body.seals.calls[0].key, t.trade_key);
  assert.equal(r.body.seals.days[0].state, 'rooted');

  const bad = await request('GET', '/api/public/gate-passport/..%2F..%2Fetc');
  assert.equal(bad.status, 400);
});

test('the route is public and reads the caller only optionally', () => {
  const router = require('../routes/gate_passport');
  const layer = router.stack.find((l) => l.route && l.route.path === '/:slug');
  assert.ok(layer, 'no GET /:slug route');
  const names = layer.route.stack.map((s) => s.name);
  assert.ok(names.includes('optionalAuth'), `chain was ${names.join(', ')}`);
  assert.ok(!names.includes('authMiddleware'), 'the passport is public');
});

test('the server mounts the passport where the agent page asks for it', () => {
  const { codeOnly } = require('./helpers/code_only');
  const src = codeOnly(fs.readFileSync(path.join(__dirname, '..', 'server.js'), 'utf8'));
  assert.match(src, /app\.use\('\/api\/public\/gate-passport', require\('\.\/routes\/gate_passport'\)\)/);
  const page = fs.readFileSync(path.join(__dirname, '..', 'public', 'js', 'gate-passport.js'), 'utf8');
  assert.ok(page.includes("'/api/public/gate-passport/'"));
});

// ── the MCP tool ────────────────────────────────────────────────────────────

test('get_gate_sheet is listed, read-only, and answers what the route answers', async () => {
  publish('scalper', (s) => { s.gates = s.gates.filter((g) => g.id !== 'survivorship'); });
  trade('scalper', { sealedAt: new Date(Date.now() - DAY_MS) });
  const { TOOLS } = require('../routes/mcp');
  assert.ok(TOOLS.get_gate_sheet, 'get_gate_sheet missing from TOOLS');
  assert.ok(!TOOLS.get_gate_sheet.computesOnInput, 'it serves published records');
  assert.ok(!TOOLS.get_gate_sheet.requiresKey, 'it is public');

  const list = await request('POST', '/mcp', { jsonrpc: '2.0', id: 1, method: 'tools/list' });
  assert.ok(list.body.result.tools.some((t) => t.name === 'get_gate_sheet'));

  const call = await request('POST', '/mcp', { jsonrpc: '2.0', id: 2, method: 'tools/call',
    params: { name: 'get_gate_sheet', arguments: { slug: 'scalper' } } });
  assert.equal(call.body.result.isError, false);
  const out = JSON.parse(call.body.result.content[0].text);
  require('../routes/gate_passport')._resetCache();
  const viaRoute = (await request('GET', '/api/public/gate-passport/scalper')).body;
  assert.deepEqual(out.gate_sheet, viaRoute.gate_sheet);
  assert.deepEqual(out.seals, viaRoute.seals);
  assert.equal(out.gate_sheet.sheet.gates.find((g) => g.id === 'survivorship').reported, false);
  assert.deepEqual(out.gates.map((g) => g.id), GATES.map((g) => g.id));
  assert.equal(out.page, '/agents/scalper');
});

test('get_gate_sheet says absent for an agent with no sheet, and refuses a bad slug', async () => {
  const call = await request('POST', '/mcp', { jsonrpc: '2.0', id: 3, method: 'tools/call',
    params: { name: 'get_gate_sheet', arguments: { slug: 'momentum-hunter' } } });
  const out = JSON.parse(call.body.result.content[0].text);
  assert.deepEqual(out.gate_sheet, { state: 'absent' });

  const bad = await request('POST', '/mcp', { jsonrpc: '2.0', id: 4, method: 'tools/call',
    params: { name: 'get_gate_sheet', arguments: { slug: '../x' } } });
  assert.equal(bad.body.result.isError, true);
  assert.match(bad.body.result.content[0].text, /slug must be/);

  const missing = await request('POST', '/mcp', { jsonrpc: '2.0', id: 5, method: 'tools/call',
    params: { name: 'get_gate_sheet', arguments: {} } });
  assert.match(missing.body.error.message, /Missing required argument: slug/);
});

test('the tool’s description names every gate, each under the kind of result it reports', () => {
  const { TOOLS } = require('../routes/mcp');
  const d = TOOLS.get_gate_sheet.description;
  const blockingPart = d.slice(d.indexOf('report pass or fail'), d.indexOf('report info'));
  const infoPart = d.slice(d.indexOf('report info'), d.indexOf('State "absent"'));
  for (const g of GATES) {
    assert.ok((g.blocking ? blockingPart : infoPart).includes(g.label),
      `${g.label} is not named where a ${g.blocking ? 'blocking' : 'information-only'} gate is`);
  }
  assert.match(d, /"absent" means no sheet is published yet/);
});

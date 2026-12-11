/**
 * The venue picker's Apply sends its selection encoded once, as an object.
 *
 * Reported 7 December: Account > Live Controls > the venue picker's "Apply"
 * always failed with a 500. Its click handler in public/js/dashboard.js handed
 * fetchJSON `body: JSON.stringify({ venues })`, and fetchJSON
 * (public/js/app.js) stringifies whatever body it is given. So the request
 * carried a JSON string, "{\"venues\":[\"bitget\"]}", and express.json(),
 * which takes only an object or an array in its default strict mode, refused
 * it as `entity.parse.failed`. Nothing took that error before server.js's
 * generic handler, so the member read "Internal server error" for a click
 * that could never have worked.
 *
 * venue_picker_model.test.js checked that the route's path was written in
 * dashboard.js, which it was, so the save counted as wired the whole time it
 * was broken.
 *
 * Driven: the Apply branch of the Live Controls click handler, cut out of
 * dashboard.js by its own `if`, over the real fetchJSON and authHeaders cut
 * out of app.js. Their fetch is a real HTTP request to the real controls
 * router, behind the JSON parser server.js mounts, on the in-memory database.
 * What the route stores is read from the statement it hands the database:
 * the in-memory database files a pending_controls row in the controls form's
 * columns and has no venues column, so a row read back could not show it.
 *
 * The account is an ADMIN's. Since 8 December the venues live orders route to
 * are an admin's control (owner rule: ordinary users paper trade, admins may
 * trade live), the route refuses a member before reading the selection, and
 * the panel offers the picker to admins only
 * (live_controls_are_admin_only.test.js). The last route case below presses
 * Apply as a member and reads that refusal.
 *
 * Run: npm test  (node --test test/)
 */

process.env.JWT_SECRET = 'j'.repeat(64);

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const express = require('express');
const jwt = require('jsonwebtoken');

const { pool } = require('../db');
const { serializeSelection } = require('../lib/venue_selection_wire');
const { codeOnly } = require('./helpers/code_only');

const PUBLIC = path.join(__dirname, '..', 'public');
const read = (...p) => fs.readFileSync(path.join(PUBLIC, ...p), 'utf8');
const DASH = codeOnly(read('js', 'dashboard.js'));
const APP = codeOnly(read('js', 'app.js'));

/**
 * The block a head opens, cut by brace depth. The block's brace is the first
 * one outside the head's parentheses, so a parameter list that destructures
 * (`fetchJSON(url, { method, body } = {})`) is not taken for it.
 */
function lift(src, head) {
  const a = src.indexOf(head);
  assert.ok(a >= 0, `${head} moved`);
  assert.equal(src.indexOf(head, a + 1), -1, `${head} matches twice`);
  let i = a;
  for (let parens = 0; i < src.length; i++) {
    if (src[i] === '(') parens += 1;
    else if (src[i] === ')') parens -= 1;
    else if (src[i] === '{' && parens === 0) break;
  }
  for (let depth = 0, j = i; j < src.length; j++) {
    if (src[j] === '{') depth += 1;
    else if (src[j] === '}') { depth -= 1; if (depth === 0) return src.slice(a, j + 1); }
  }
  return assert.fail(`${head} never closes`);
}

// A value made inside the sandbox, as plain data this realm can compare.
const plain = (v) => JSON.parse(JSON.stringify(v));

let server, base, token, uid, memberToken;

test.before(async () => {
  await pool.execute('INSERT INTO users (email, password_hash, name) VALUES (?, ?, ?)',
    ['venues@test.io', 'x', 'V']);
  const [rows] = await pool.execute('SELECT id FROM users WHERE email = ?', ['venues@test.io']);
  uid = rows[0].id;
  await pool.execute('UPDATE users SET telegram_id = ? WHERE id = ?', ['9077', uid]);
  const [u] = await pool.execute('SELECT * FROM users WHERE id = ?', [uid]);
  u[0].telegram_linked = true; // MemoryDB: set the flag directly
  u[0].plan = 'admin';         // the picker and its route are an admin's
  for (const venue of ['bitget', 'bybit']) {
    await pool.execute(
      `INSERT INTO exchange_venue_status (user_id, exchange, connected, last_error)
       VALUES (?, ?, ?, NULL) ON DUPLICATE KEY UPDATE connected = VALUES(connected)`,
      [uid, venue, true]);
  }
  token = jwt.sign({ user_id: uid, email: 'venues@test.io' }, process.env.JWT_SECRET);

  // A member with the same two venues connected: everything but the plan.
  await pool.execute('INSERT INTO users (email, password_hash, name) VALUES (?, ?, ?)',
    ['venues-member@test.io', 'x', 'M']);
  const [mrows] = await pool.execute('SELECT id FROM users WHERE email = ?', ['venues-member@test.io']);
  const memberUid = mrows[0].id;
  await pool.execute('UPDATE users SET telegram_id = ? WHERE id = ?', ['9078', memberUid]);
  const [mu] = await pool.execute('SELECT * FROM users WHERE id = ?', [memberUid]);
  mu[0].telegram_linked = true;
  mu[0].plan = 'free';
  for (const venue of ['bitget', 'bybit']) {
    await pool.execute(
      `INSERT INTO exchange_venue_status (user_id, exchange, connected, last_error)
       VALUES (?, ?, ?, NULL) ON DUPLICATE KEY UPDATE connected = VALUES(connected)`,
      [memberUid, venue, true]);
  }
  memberToken = jwt.sign({ user_id: memberUid, email: 'venues-member@test.io' }, process.env.JWT_SECRET);

  const app = express();
  // The parser server.js mounts for every route without its own: strict, the
  // default, which takes an object or an array and refuses a bare string.
  app.use(express.json({ limit: '1mb' }));
  app.use('/api/controls', require('../routes/controls'));
  // And its last word on an error nothing before it took.
  app.use((err, req, res, next) => { res.status(500).json({ error: 'Internal server error' }); });
  await new Promise((res) => { server = app.listen(0, '127.0.0.1', res); });
  base = `http://127.0.0.1:${server.address().port}`;
});

test.after(() => server && server.close());

/**
 * Tick `picked` and press Apply. Returns what the branch handed fetchJSON,
 * the body fetchJSON put on the wire, the status and body the route
 * answered, the parameters of each pending_controls write it asked for, and
 * what the member was shown.
 */
async function pressApply(picked, as = token) {
  const handed = [];
  const wire = [];
  const statuses = [];
  const answers = [];
  const writes = [];
  const views = [];
  const msg = { textContent: '' };
  const ctx = vm.createContext({
    TOKEN: as,
    AbortController, setTimeout, clearTimeout,
    handed,
    // The browser's fetch, against the test server: the same request, byte
    // for byte, with the page's relative URL resolved against it.
    fetch: async (url, init) => {
      wire.push(init.body);
      const r = await fetch(new URL(url, base), init);
      statuses.push(r.status);
      answers.push(await r.clone().json().catch(() => null));
      return r;
    },
    document: {
      getElementById: (id) => (id === 'venMsg' ? msg : null),
      querySelectorAll: (sel) => (sel === '.venuePick:checked'
        ? picked.map((value) => ({ value })) : []),
    },
    T: (key, fallback) => fallback,
    showView: (v) => { views.push(v); },
  });
  vm.runInContext(`${lift(APP, 'function authHeaders()')}
${lift(APP, 'async function fetchJSON(')}
var appFetchJSON = fetchJSON;
fetchJSON = function (url, opts) { handed.push({ url: url, opts: opts }); return appFetchJSON(url, opts); };`, ctx);
  const apply = vm.runInContext(
    `(async function (e) { ${lift(DASH, "if (e.target.id === 'venSave') {")} })`, ctx);
  const execute = pool.execute;
  pool.execute = function (sql, params) {
    if (/INSERT INTO pending_controls/i.test(String(sql))) writes.push(params);
    return execute.apply(this, arguments);
  };
  try {
    await apply({ target: { id: 'venSave' } });
  } finally {
    pool.execute = execute;
  }
  return { handed, wire, statuses, answers, writes, views, msg: msg.textContent };
}

test('Apply hands fetchJSON the selection as an object, and the wire carries it encoded once', async () => {
  const r = await pressApply(['bitget', 'bybit']);
  assert.equal(r.handed.length, 1, 'Apply did not call fetchJSON once');
  assert.equal(r.handed[0].url, '/api/controls/venues');
  assert.equal(r.handed[0].opts.method, 'POST');
  const { body } = r.handed[0].opts;
  assert.equal(typeof body, 'object',
    `Apply handed fetchJSON a ${typeof body} (${JSON.stringify(body)}), and fetchJSON encodes it again`);
  assert.ok(body !== null && !Array.isArray(body));
  assert.deepEqual(plain(body), { venues: ['bitget', 'bybit'] });

  assert.equal(r.wire.length, 1);
  const sent = JSON.parse(r.wire[0]);
  assert.equal(typeof sent, 'object', `the request body was a JSON string: ${r.wire[0]}`);
  assert.deepEqual(sent, { venues: ['bitget', 'bybit'] });
});

test('the route takes it: the admin reads "Queued" and the selection is stored as sent', async () => {
  const r = await pressApply(['bybit']);
  assert.deepEqual(r.statuses, [200], `the route answered ${r.statuses}, and the admin read "${r.msg}"`);
  assert.deepEqual(r.answers, [{ ok: true, pending: true, venues: ['bybit'] }]);
  assert.equal(r.msg, 'Queued — the bot applies it within a minute.');
  assert.deepEqual(r.views, ['account']);
  assert.deepEqual(r.writes, [[uid, '9077', serializeSelection(['bybit'])]]);
});

test('an empty selection is sent as an empty list, which the route stores as "single venue"', async () => {
  const r = await pressApply([]);
  assert.deepEqual(plain(r.handed[0].opts.body), { venues: [] });
  assert.deepEqual(r.statuses, [200]);
  assert.deepEqual(r.answers, [{ ok: true, pending: true, venues: [] }]);
  assert.deepEqual(r.writes, [[uid, '9077', serializeSelection([])]]);
});

test('the route reads what was sent: a venue that is not connected is refused by name', async () => {
  const r = await pressApply(['bitget', 'okx']);
  assert.deepEqual(r.statuses, [400]);
  assert.equal(r.msg, 'connect these before selecting them: okx');
  assert.deepEqual(r.views, [], 'a refused selection moved the admin off the panel');
  assert.deepEqual(r.writes, [], 'a refused selection was stored');
});

test('a member pressing Apply reads the admin-only refusal, and nothing is stored', async () => {
  const r = await pressApply(['bitget'], memberToken);
  assert.deepEqual(r.statuses, [403]);
  assert.equal(r.answers[0].error, 'admin_only');
  assert.equal(r.msg, r.answers[0].detail, 'the member did not read why');
  assert.match(r.msg, /^Blocked by your rule: live trading is admin-only\./);
  assert.deepEqual(r.views, []);
  assert.deepEqual(r.writes, [], 'a member\'s live venue routing was stored');
});

// ── every other page ────────────────────────────────────────────────────────

/** Every script a page runs: each file under public/js, each inline block. */
function publicScripts() {
  const out = [];
  (function walk(dir) {
    for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
      const p = path.join(dir, e.name);
      if (e.isDirectory()) { walk(p); continue; }
      const rel = path.relative(PUBLIC, p);
      if (e.name.endsWith('.js')) out.push({ file: rel, src: fs.readFileSync(p, 'utf8') });
      else if (e.name.endsWith('.html')) {
        const html = fs.readFileSync(p, 'utf8');
        const re = /<script\b([^>]*)>([\s\S]*?)<\/script>/gi;
        let m;
        while ((m = re.exec(html))) {
          if (/\bsrc\s*=/.test(m[1])) continue;
          const line = html.slice(0, m.index).split('\n').length;
          out.push({ file: `${rel}:${line}`, src: m[2] });
        }
      }
    }
  })(PUBLIC);
  return out;
}

/** The callee of the innermost call whose parentheses hold `at`. */
function enclosingCall(src, at) {
  for (let depth = 0, i = at - 1; i >= 0; i--) {
    const c = src[i];
    if (c === ')' || c === ']' || c === '}') depth += 1;
    else if (c === '(' || c === '[' || c === '{') {
      if (depth > 0) depth -= 1;
      else if (c === '(') return (src.slice(0, i).match(/[\w$.]+\s*$/) || [''])[0].trim();
    }
  }
  return '';
}

/** Calls in `src` that hand fetchJSON or postWithStepUp a body already encoded. */
function encodedTwice(src) {
  const code = codeOnly(src);
  const hits = [];
  const at = (i) => code.slice(0, i).split('\n').length;
  let m;
  const prop = /body\s*:\s*JSON\.stringify\(/g;
  while ((m = prop.exec(code))) {
    const callee = enclosingCall(code, m.index);
    if (/(^|\.)fetchJSON$/.test(callee)) hits.push(`${at(m.index)} ${callee}`);
  }
  const arg = /\bpostWithStepUp\(\s*[^,()]+,\s*JSON\.stringify\(/g;
  while ((m = arg.exec(code))) hits.push(`${at(m.index)} postWithStepUp`);
  return hits;
}

test('the scan finds the shape it looks for, and passes a raw fetch, which encodes nothing itself', () => {
  assert.deepEqual(encodedTwice(
    "await fetchJSON('/x', {\n  method: 'POST', body: JSON.stringify({ a: 1 }),\n});"), ['2 fetchJSON']);
  assert.deepEqual(encodedTwice(
    "RC.fetchJSON('/x', { method: 'POST', body: JSON.stringify(b) })"), ['1 RC.fetchJSON']);
  assert.deepEqual(encodedTwice("RC.postWithStepUp('/x', JSON.stringify(b))"), ['1 postWithStepUp']);
  assert.deepEqual(encodedTwice(
    "fetch('/x', { method: 'POST', headers: h, body: JSON.stringify(b) })"), []);
  assert.deepEqual(encodedTwice("fetchJSON('/x', { method: 'POST', body: { a: 1 } })"), []);
});

test('no page hands fetchJSON or postWithStepUp a body it has already encoded', () => {
  const scripts = publicScripts();
  assert.ok(scripts.some((s) => s.file === path.join('js', 'dashboard.js')), 'the walk missed dashboard.js');
  const hits = scripts.flatMap(({ file, src }) => encodedTwice(src).map((h) => `${file} line ${h}`));
  assert.deepEqual(hits, [],
    'fetchJSON encodes its body itself (public/js/app.js), so pass it the object, not JSON.stringify of it');
});

'use strict';
/**
 * A website holding a v2.1 90m reading, for tests that ask its doors.
 *
 * The real routers (the bot sync and the 90m view) are mounted on a stand-in
 * database, and a reading reaches them the way the bot's does: through
 * POST /api/bot/sync/v21-90m. The reading is the one the bot's feed made
 * (tests/fixtures/v21_90m/web_snapshot.json, written by
 * tests/test_v21_90m_website_contract.py), so what a test gets back is what a
 * browser would get from the bot's own block.
 *
 * Three callers: a visitor (no credential), a member (plan free) and the
 * operator (plan admin, read from the database as lib/operator_view.js does).
 */
process.env.JWT_SECRET = process.env.JWT_SECRET || 'j'.repeat(64);
process.env.BOT_SYNC_SECRET = process.env.BOT_SYNC_SECRET || 's'.repeat(48);

const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const express = require('express');
const jwt = require('jsonwebtoken');

const APP = path.join(__dirname, '..', '..');
const REPO = path.join(APP, '..');
const SECRET = process.env.BOT_SYNC_SECRET;
const FLAG = 'V21_90M_VIEW_ENABLED';

const TOKENS = {
  member: jwt.sign({ user_id: 7, email: 'member@test.dev' }, process.env.JWT_SECRET),
  admin: jwt.sign({ user_id: 1, email: 'operator@test.dev' }, process.env.JWT_SECRET),
};
const PLANS = { 7: 'free', 1: 'admin' };

const FIXTURE = JSON.parse(fs.readFileSync(
  path.join(REPO, 'tests', 'fixtures', 'v21_90m', 'web_snapshot.json'), 'utf8'));

const ROW_TIMES = ['bar_ts', 'flip_at_ms', 'first_seen_ms', 'fresh_until_ms', 'since_ms'];

/**
 * The fixture's reading, stamped with the present so this server's clock
 * finds it current (or, `agoMs` back, past its deadline). The record's dates
 * are the stats file's and stay as they are.
 */
function reading(agoMs = 0) {
  const block = structuredClone(FIXTURE.snapshot);
  const shift = Date.now() - agoMs - block.now_ms;
  for (const k of ['now_ms', 'as_of_ms', 'fresh_until_ms']) block[k] += shift;
  for (const row of block.rows) {
    for (const k of ROW_TIMES) if (Number.isSafeInteger(row[k])) row[k] += shift;
  }
  for (const chart of Object.values(block.charts)) {
    for (const bar of chart.bars_r) bar[0] += shift;
  }
  return block;
}

function makeDb() {
  const db = { planFails: false };
  db.pool = {
    execute: async (sql, params) => {
      if (/FROM users WHERE id/.test(sql)) {
        if (db.planFails) throw new Error('users unreadable');
        return [[{ plan: PLANS[params[0]] || 'free' }]];
      }
      if (/UPDATE rate_hits/.test(sql)) return [{ affectedRows: 1 }];
      return [[]];
    },
  };
  return db;
}

// The routers, the held reading, and the operator check, which reads the
// database it was loaded with: loaded again over the stand-in.
const FRESH = [
  path.join(APP, 'routes', 'sync.js'),
  path.join(APP, 'routes', 'v21_90m.js'),
  path.join(APP, 'lib', 'v21_90m_board.js'),
  path.join(APP, 'lib', 'admin_preview.js'),
  path.join(APP, 'lib', 'operator_view.js'),
];

/** A fresh website process: nothing held, the routers loaded again. */
function freshServer(db) {
  const dbPath = require.resolve(path.join(APP, 'db.js'));
  require.cache[dbPath] = { id: dbPath, filename: dbPath, loaded: true, exports: { pool: db.pool } };
  for (const file of FRESH) delete require.cache[require.resolve(file)];
  const app = express();
  app.use(express.json({ limit: '2mb' }));
  app.use('/api/bot/sync', require(FRESH[0]));
  app.use('/api/v21-90m', require(FRESH[1]));
  return http.createServer(app);
}

function request(port, method, p, { body, token, secret } = {}) {
  return new Promise((resolve, reject) => {
    const data = body === undefined ? '' : JSON.stringify(body);
    const r = http.request({
      port, method, path: p,
      headers: {
        ...(data ? { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(data) } : {}),
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        ...(secret ? { 'X-Bot-Secret': secret } : {}),
      },
    }, (res) => {
      let b = '';
      res.on('data', (c) => { b += c; });
      res.on('end', () => {
        let parsed = {};
        try { parsed = b ? JSON.parse(b) : {}; } catch { parsed = { unparsed: b }; }
        resolve({ status: res.statusCode, data: parsed, headers: res.headers, text: b });
      });
    });
    r.on('error', reject);
    r.end(data);
  });
}

async function withServer(db, fn) {
  const server = freshServer(db);
  await new Promise((res) => server.listen(0, '127.0.0.1', res));
  try { return await fn(server.address().port); } finally { server.close(); }
}

/** `fn` with the website's flag set to `value` (undefined: unset), restored after. */
async function withFlag(value, fn) {
  const had = Object.prototype.hasOwnProperty.call(process.env, FLAG);
  const before = process.env[FLAG];
  if (value === undefined) delete process.env[FLAG]; else process.env[FLAG] = value;
  try { return await fn(); } finally {
    if (had) process.env[FLAG] = before; else delete process.env[FLAG];
  }
}

const push = (port, block, secret = SECRET) =>
  request(port, 'POST', '/api/bot/sync/v21-90m', { body: { v21_90m: block }, secret });
const get = (port, p, who) => request(port, 'GET', p, TOKENS[who] ? { token: TOKENS[who] } : {});
const rowOf = (board, symbol) => board.rows.find((r) => r.symbol === symbol);

/** A website holding the pushed reading; `fn(port, db)` asks it. */
async function withReading(block, fn) {
  const db = makeDb();
  return withServer(db, async (port) => {
    const pushed = await push(port, block);
    if (pushed.status !== 200) throw new Error(`the push was refused: ${pushed.status}`);
    return fn(port, db);
  });
}

module.exports = {
  FIXTURE, FLAG, SECRET, TOKENS,
  reading, makeDb, freshServer, request, withServer, withFlag, push, get, rowOf, withReading,
};

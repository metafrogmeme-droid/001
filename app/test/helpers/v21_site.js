'use strict';
/**
 * A website holding a v2.1 reading, for tests that ask its doors.
 *
 * The real routers (the scan sync, the signals list, the one-signal page and
 * the bot-strategy router) are mounted on a stand-in database, and a reading
 * reaches them the way the bot's does: through POST /api/bot/sync/scan. What a
 * test gets back is what a browser gets.
 *
 * One harness, so the route tests and the page tests cannot be reading two
 * different websites.
 */
process.env.JWT_SECRET = process.env.JWT_SECRET || 'j'.repeat(64);
process.env.BOT_SYNC_SECRET = process.env.BOT_SYNC_SECRET || 's'.repeat(48);

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const express = require('express');
const jwt = require('jsonwebtoken');

const APP = path.join(__dirname, '..', '..');
const TOKEN = jwt.sign({ user_id: 7, email: 'member@test.dev' }, process.env.JWT_SECRET);
const SECRET = process.env.BOT_SYNC_SECRET;

const FIXTURE = JSON.parse(
  fs.readFileSync(path.join(__dirname, '..', 'fixtures', 'v21_snapshot.json'), 'utf8'));
// The fixture's reading, stamped with the present so this server's clock
// finds it current (or, `agoMs` back, past its deadline).
function reading(agoMs = 0) {
  const block = structuredClone(FIXTURE.snapshot);
  const shift = Date.now() - agoMs - block.now_ms;
  for (const k of ['now_ms', 'as_of_ms', 'fresh_until_ms']) block[k] += shift;
  for (const row of block.rows) {
    for (const k of ['entry_open_until_ms', 'flip_first_close_ms']) {
      if (Number.isSafeInteger(row[k])) row[k] += shift;
    }
  }
  return block;
}

function makeDb() {
  const db = { scan_json: null, readFails: false };
  db.pool = {
    execute: async (sql, params) => {
      if (/FROM users WHERE id/.test(sql)) return [[{ plan: 'free' }]];
      if (/REPLACE INTO scan_cache/.test(sql)) { db.scan_json = params[0]; return [{}]; }
      if (/SELECT scan_json(, updated_at)? FROM scan_cache/.test(sql)) {
        if (db.readFails) throw new Error('scan_cache unreadable');
        return [db.scan_json ? [{ scan_json: db.scan_json, updated_at: new Date() }] : []];
      }
      // The bot-strategy router's limiter counts a write in the database. A
      // count that lands is the answer it expects; without it the second
      // write of a minute is refused by the stand-in, not by the route.
      if (/UPDATE rate_hits/.test(sql)) return [{ affectedRows: 1 }];
      return [[]];
    },
  };
  return db;
}

const ROUTES = ['sync', 'signals', 'signal_page', 'botstrategy'];

// A fresh website process over the same database.
function freshServer(db) {
  const dbPath = require.resolve(path.join(APP, 'db.js'));
  require.cache[dbPath] = { id: dbPath, filename: dbPath, loaded: true, exports: { pool: db.pool } };
  for (const name of ROUTES) delete require.cache[require.resolve(path.join(APP, 'routes', `${name}.js`))];
  const app = express();
  app.use(express.json({ limit: '2mb' }));
  app.use('/api/bot/sync', require(path.join(APP, 'routes', 'sync.js')));
  app.use('/api/signals', require(path.join(APP, 'routes', 'signals.js')));
  app.use('/api/signal', require(path.join(APP, 'routes', 'signal_page.js')));
  app.use('/api/bot-strategy', require(path.join(APP, 'routes', 'botstrategy.js')));
  return http.createServer(app);
}

function request(port, method, p, { body, token, secret } = {}) {
  return new Promise((resolve, reject) => {
    const data = body ? JSON.stringify(body) : '';
    const r = http.request({
      port, method, path: p,
      headers: {
        ...(body ? { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(data) } : {}),
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        ...(secret ? { 'X-Bot-Secret': secret } : {}),
      },
    }, (res) => {
      let b = '';
      res.on('data', (c) => { b += c; });
      res.on('end', () => {
        let parsed = {};
        try { parsed = b ? JSON.parse(b) : {}; } catch { parsed = { unparsed: b }; }
        resolve({ status: res.statusCode, data: parsed, headers: res.headers });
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

const push = (port, block) =>
  request(port, 'POST', '/api/bot/sync/scan', { body: { v21_only: true, v21: block }, secret: SECRET });
const get = (port, p, who) => request(port, 'GET', p, who === 'member' ? { token: TOKEN } : {});
const rowOf = (board, symbol) => board.rows.find((r) => r.symbol === symbol);

/** A website holding the pushed reading; `fn(port)` asks it. */
async function withReading(block, fn) {
  const db = makeDb();
  return withServer(db, async (port) => {
    assert.equal((await push(port, block)).status, 200);
    return fn(port, db);
  });
}

/** A website whose saved scan cannot be read. */
async function withUnreadScan(fn) {
  const db = makeDb();
  await withServer(db, async (port) => { await push(port, reading()); });
  db.readFails = true;
  return withServer(db, fn);
}

module.exports = {
  FIXTURE, TOKEN, SECRET, ROUTES,
  reading, makeDb, freshServer, request, withServer,
  push, get, rowOf, withReading, withUnreadScan,
};

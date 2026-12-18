'use strict';
/**
 * A Lab run that asks to be left out of the debrief is left out.
 *
 * With the bot's `LLM_SUMMARY_HOOKS` on, a finished run's settings and four
 * of its figures are sent to the install's chat model for a three-line
 * debrief, unless the run sent `"debrief": false`. This route builds the
 * bridge's request from a list of fields it knows, so a field it does not
 * name is dropped: the opt-out would not arrive and the run would be sent.
 *
 * Driven: the real route relays to a mock bridge, and the test reads what
 * the bridge received.
 */
process.env.JWT_SECRET = process.env.JWT_SECRET || 'j'.repeat(64);

const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const jwt = require('jsonwebtoken');

const { pool } = require('../db');

const seen = [];
let bridge, server, base, token;

function post(p, body) {
  return new Promise((resolve, reject) => {
    const payload = JSON.stringify(body);
    const r = http.request(`${base}${p}`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
    }, (res) => {
      let d = '';
      res.on('data', (c) => { d += c; });
      res.on('end', () => resolve({ status: res.statusCode, data: d ? JSON.parse(d) : {} }));
    });
    r.on('error', reject);
    r.write(payload);
    r.end();
  });
}

test.before(async () => {
  bridge = http.createServer((req, res) => {
    let d = '';
    req.on('data', (c) => { d += c; });
    req.on('end', () => {
      seen.push({ url: req.url, body: d ? JSON.parse(d) : null });
      res.setHeader('Content-Type', 'application/json');
      res.end(JSON.stringify({ job_id: 'abc123', status: 'running' }));
    });
  });
  await new Promise((res) => bridge.listen(0, '127.0.0.1', res));
  process.env.BOT_API_URL = `http://127.0.0.1:${bridge.address().port}`;

  await pool.execute('INSERT INTO users (email, password_hash, name) VALUES (?, ?, ?)',
    ['lab-debrief@test.io', 'x', 'L']);
  const [rows] = await pool.execute('SELECT id FROM users WHERE email = ?', ['lab-debrief@test.io']);
  token = jwt.sign({ user_id: rows[0].id, email: 'lab-debrief@test.io' }, process.env.JWT_SECRET);

  const express = require('express');
  const app = express();
  app.use(express.json());
  app.use('/api/lab', require('../routes/lab'));
  await new Promise((res) => { server = app.listen(0, '127.0.0.1', res); });
  base = `http://127.0.0.1:${server.address().port}`;
});

test.after(() => {
  if (server) server.close();
  if (bridge) bridge.close();
});

async function relayed(body) {
  seen.length = 0;
  const r = await post('/api/lab/run', body);
  assert.equal(r.status, 200, JSON.stringify(r.data));
  assert.equal(seen.length, 1);
  assert.equal(seen[0].url, '/lab/run');
  return seen[0].body;
}

const has = (o, k) => Object.prototype.hasOwnProperty.call(o, k);

test('an opt-out reaches the bridge as the boolean it was sent as', async () => {
  const sent = await relayed({ dataset: 'majors_1h', debrief: false });
  assert.equal(sent.debrief, false);
});

test('a run that says nothing about the debrief sends no field, as before', async () => {
  const sent = await relayed({ dataset: 'majors_1h' });
  assert.equal(has(sent, 'debrief'), false);
});

test('an explicit yes is forwarded too', async () => {
  const sent = await relayed({ dataset: 'majors_1h', debrief: true });
  assert.equal(sent.debrief, true);
});

test('an opt-out that is not a boolean is forwarded as written for the bot to refuse, never dropped', async () => {
  // Dropped, the run would be debriefed although it asked not to be.
  const sent = await relayed({ dataset: 'majors_1h', debrief: 'false' });
  assert.equal(sent.debrief, 'false');
  const zero = await relayed({ dataset: 'majors_1h', debrief: 0 });
  assert.equal(zero.debrief, '0');
});

test('null and the empty string are no answer, not an opt-out', async () => {
  assert.equal(has(await relayed({ dataset: 'majors_1h', debrief: null }), 'debrief'), false);
  assert.equal(has(await relayed({ dataset: 'majors_1h', debrief: '' }), 'debrief'), false);
});

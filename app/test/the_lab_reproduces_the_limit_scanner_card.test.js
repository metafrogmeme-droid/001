'use strict';
/**
 * "Reproduce in Lab" on the Limit Entry Scanner's card runs the scanner.
 *
 * The card is measured with `--scanner limit_entry`, its numbers as one
 * `--scanner-config`, every market of its universe and, since the preset
 * revision of 7 Dec 2026, the 4h trend filter (`--trend-4h`). `labBody`
 * builds that request from the card, and the bot's Lab turns it into those
 * flags (`tests/test_reproduce_in_lab_runs_the_cards_backtest.py`). Between
 * them, this route kept four markets and dropped `scanner` and
 * `scanner_config`, so the bot ran the house pipeline on four markets under
 * the scanner card's name.
 *
 * Driven: the real `labBody` builds the request from the committed card, the
 * real route relays it to a mock bridge, and the test reads what the bridge
 * received.
 */
process.env.JWT_SECRET = process.env.JWT_SECRET || 'j'.repeat(64);

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const jwt = require('jsonwebtoken');

const { pool } = require('../db');
const { labBody } = require('../public/js/agent-scorecard.js');

const CARD = JSON.parse(fs.readFileSync(
  path.join(__dirname, '..', '..', 'benchmark', 'scorecards', 'limit-scanner.json'), 'utf8'));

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
    ['lab-scanner@test.io', 'x', 'L']);
  const [rows] = await pool.execute('SELECT id FROM users WHERE email = ?', ['lab-scanner@test.io']);
  token = jwt.sign({ user_id: rows[0].id, email: 'lab-scanner@test.io' }, process.env.JWT_SECRET);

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

test('the committed card is the scanner, over more than four markets, with the 4h filter', () => {
  // The fixture must be able to show the drop: a card of four markets or
  // fewer, or one without the scanner, would pass against the old route.
  assert.equal(CARD.gates.scanner, 'limit_entry');
  assert.ok(CARD.gates.scanner_config && typeof CARD.gates.scanner_config === 'object');
  assert.ok(CARD.symbols.length > 4, String(CARD.symbols.length));
  assert.equal(CARD.gates.trend_4h, true);
});

test('the bridge receives the scanner, its numbers, every market and the filter', async () => {
  const sent = await relayed(labBody(CARD.name, CARD).body);
  assert.equal(sent.scanner, 'limit_entry');
  assert.deepEqual(sent.scanner_config, CARD.gates.scanner_config);
  assert.deepEqual(sent.symbols, CARD.symbols);
  assert.equal(sent.trend_4h, true);
  assert.equal(sent.last_bars, CARD.bars);
});

test('labBody sends the filter as the card carries it, and nothing for a card without one', () => {
  const sent = (v) => labBody('X', { dataset: 'ds', gates: { trend_4h: v } }).body;
  assert.equal(sent(true).trend_4h, true);
  assert.equal(sent(false).trend_4h, false);
  // A corrupt gate goes to the Lab, which refuses it, rather than vanishing.
  assert.equal(sent('true').trend_4h, 'true');
  for (const v of [undefined, null]) {
    assert.equal(Object.prototype.hasOwnProperty.call(JSON.parse(JSON.stringify(sent(v))), 'trend_4h'),
      false, String(v));
  }
});

test('a card without the filter or the scanner sends neither', async () => {
  const gates = { ...CARD.gates };
  delete gates.trend_4h;
  delete gates.scanner;
  delete gates.scanner_config;
  const sent = await relayed(labBody('House', { ...CARD, gates }).body);
  for (const k of ['scanner', 'scanner_config', 'trend_4h']) {
    assert.equal(Object.prototype.hasOwnProperty.call(sent, k), false, k);
  }
});

test('a filter that is not a boolean is forwarded as written for the bot to refuse, never dropped', async () => {
  // Dropped, it would be a run without the filter under the card's name.
  const sent = await relayed({ dataset: 'limit_scanner_1h', trend_4h: 'yes' });
  assert.equal(sent.trend_4h, 'yes');
  const off = await relayed({ dataset: 'limit_scanner_1h', trend_4h: false });
  assert.equal(off.trend_4h, false);
});

test('a scanner config that is not an object is forwarded for the bot to refuse', async () => {
  // Dropped, the bot would run the scanner on its default numbers.
  const sent = await relayed({ dataset: 'limit_scanner_1h', scanner: 'limit_entry', scanner_config: 'x' });
  assert.equal(sent.scanner_config, 'x');
});

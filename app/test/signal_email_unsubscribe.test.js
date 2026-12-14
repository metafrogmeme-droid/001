'use strict';
/**
 * The signal mails' own unsubscribe: a signed link of its own purpose
 * (lib/email_prefs.js signalTokenFor), which switches signal email off for
 * every source and nothing else. Telegram switches stay as they were, the
 * account-wide opt-out stays as it was, and neither kind of link can do the
 * other's job. GET never changes anything; the one-click is a POST.
 */
process.env.JWT_SECRET = process.env.JWT_SECRET || 'j'.repeat(64);
process.env.BOT_SYNC_SECRET = 'u'.repeat(48);
process.env.APP_BASE_URL = 'https://app.test';
delete process.env.DATABASE_URL;

const test = require('node:test');
const assert = require('node:assert/strict');
const express = require('express');

const { pool } = require('../db');
const SP = require('../lib/signal_prefs');
const prefs = require('../lib/email_prefs');

let server; let base;
test.before(async () => {
  const app = express();
  app.use(express.json());
  app.use('/api/email-preferences', require('../routes/email_preferences'));
  await new Promise((r) => { server = app.listen(0, '127.0.0.1', r); });
  base = `http://127.0.0.1:${server.address().port}`;
});
test.after(() => server && server.close());

async function call(method, p, body) {
  const r = await fetch(base + p, {
    method, headers: { 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined,
  });
  const text = await r.text();
  let json = {};
  try { json = text ? JSON.parse(text) : {}; } catch (e) { json = { raw: text }; }
  return { status: r.status, json };
}

let n = 0;
async function member() {
  n += 1;
  const [r] = await pool.execute('INSERT INTO users (email, password_hash) VALUES (?, ?)', [`su${n}@example.com`, 'x']);
  const now = new Date();
  await SP.setPref(r.insertId, 'v21', { email: true, telegram: false }, now);
  await SP.setPref(r.insertId, 'engine', { email: true }, now);
  return { id: r.insertId, row: pool.users.find((x) => x.id === r.insertId) };
}
const sources = async (m) => Object.fromEntries((await SP.read(m.id)).map((s) => [s.id, s]));

test('the signal link reads the state without changing it, and the one-click switches signal email off', async () => {
  const a = await member();
  const b = await member();
  const t = prefs.signalTokenFor(a.id);

  const peek = await call('GET', `/api/email-preferences/signals?token=${t}`);
  assert.equal(peek.status, 200, JSON.stringify(peek.json));
  assert.equal(peek.json.email, true);
  assert.equal((await sources(a)).v21.email, true, 'a GET switched email off');

  const r = await call('POST', `/api/email-preferences/signals/unsubscribe?token=${t}`);
  assert.equal(r.status, 200, JSON.stringify(r.json));
  assert.equal(r.json.email, false);
  const after = await sources(a);
  assert.equal(after.v21.email, false);
  assert.equal(after.engine.email, false);
  assert.equal(after.v21.telegram, false, 'Telegram moved: it was off and must stay off');
  assert.equal(after.engine.telegram, true, 'Telegram moved: it was on and must stay on');
  assert.equal(a.row.email_opted_out_at, null, 'the signal link opted the account out of all mail');
  assert.equal((await call('GET', `/api/email-preferences/signals?token=${t}`)).json.email, false);
  // Somebody else's switches did not move.
  assert.equal((await sources(b)).v21.email, true);
  // Twice is fine: nothing left to switch off.
  assert.equal((await call('POST', `/api/email-preferences/signals/unsubscribe?token=${t}`)).status, 200);
});

test('a forged link, no link, or the other purpose\'s link is refused and changes nothing', async () => {
  const a = await member();
  const signalToken = prefs.signalTokenFor(a.id);
  const accountToken = prefs.tokenFor(a.id);
  const forged = signalToken.slice(0, -1) + (signalToken.endsWith('A') ? 'B' : 'A');
  const someoneElse = `${a.id + 1000}.${signalToken.split('.')[1]}`;
  for (const p of [
    `/api/email-preferences/signals/unsubscribe?token=${forged}`,
    `/api/email-preferences/signals/unsubscribe?token=${someoneElse}`,
    `/api/email-preferences/signals/unsubscribe?token=${accountToken}`,
    '/api/email-preferences/signals/unsubscribe',
  ]) {
    const r = await call('POST', p);
    assert.equal(r.status, 400, p);
    assert.equal(r.json.error, 'invalid_link', p);
  }
  assert.equal((await sources(a)).v21.email, true);
  // The signal link is not the account-wide preference link, either way.
  assert.equal((await call('POST', `/api/email-preferences/unsubscribe?token=${signalToken}`)).status, 400);
  assert.equal((await call('POST', `/api/email-preferences?token=${signalToken}`, { subscribed: false })).status, 400);
  assert.equal(a.row.email_opted_out_at == null, true, 'a signal link opted the account out');
  assert.equal((await call('GET', `/api/email-preferences/signals?token=${accountToken}`)).status, 400);
  // The other arm: each link does its own job.
  assert.equal((await call('POST', `/api/email-preferences/signals/unsubscribe?token=${signalToken}`)).status, 200);
  assert.equal((await call('POST', `/api/email-preferences/unsubscribe?token=${accountToken}`)).status, 200);
});

test('an erased account\'s link is refused', async () => {
  const a = await member();
  a.row.plan = 'deleted';
  const r = await call('POST', `/api/email-preferences/signals/unsubscribe?token=${prefs.signalTokenFor(a.id)}`);
  assert.equal(r.status, 400);
});

test('the two purposes never sign the same token', () => {
  for (const id of [1, 7, 12345]) {
    assert.notEqual(prefs.signalTokenFor(id), prefs.tokenFor(id));
    assert.equal(prefs.verifySignal(prefs.signalTokenFor(id)), id);
    assert.equal(prefs.verifySignal(prefs.tokenFor(id)), null);
    assert.equal(prefs.verify(prefs.signalTokenFor(id)), null);
  }
});

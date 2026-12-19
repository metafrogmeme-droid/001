/**
 * The website's paper-book routes act on the caller's own identity, and a
 * paper-only ticket is asked for only by a JSON `true`.
 *
 * Added 19 December 2026 with the "Open paper trade" buttons and the paper
 * book card on the Trade page:
 *
 *   GET  /api/trade/paper-book    the caller's practice book and its drawdown lock
 *   POST /api/trade/paper-reset   re-baseline that book when it is flat
 *   POST /api/trade/propose       forwards `paper_only: true` (and nothing else as it)
 *
 * What is driven: signed out is refused before the bot is asked; the identity
 * the bot receives is the one the server resolved for the session (the linked
 * Telegram id, else `web:<uid>`) whatever the query or the body says; a
 * refusal from the bot (409 not flat) reaches the browser as that, and a
 * book the bot could not read is an error, never a flat or an unlocked book.
 */

process.env.JWT_SECRET = 'j'.repeat(64);
process.env.WEB_GATEWAY_SECRET = 'g'.repeat(40);

const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const path = require('node:path');

const ROOT = path.join(__dirname, '..');
const jwt = require('jsonwebtoken');
const express = require('express');
const { pool } = require(path.join(ROOT, 'db'));
const gateway = require(path.join(ROOT, 'lib', 'gateway'));

const calls = [];
let answer = () => ({ status: 200, data: {} });

const realGet = gateway.getGateway;
const realPost = gateway.postGateway;

let server;
let base;
let seq = 0;

async function account({ linked = true } = {}) {
  seq += 1;
  const email = `paper-book-${seq}@test.io`;
  await pool.execute('INSERT INTO users (email, password_hash, name) VALUES (?, ?, ?)',
    [email, 'x', 'Paper']);
  const [rows] = await pool.execute('SELECT id FROM users WHERE email = ?', [email]);
  const uid = rows[0].id;
  const tg = String(515100 + seq);
  if (linked) {
    await pool.execute('UPDATE users SET telegram_id = ? WHERE id = ?', [tg, uid]);
    const [u] = await pool.execute('SELECT * FROM users WHERE id = ?', [uid]);
    u[0].telegram_linked = true;
  }
  return {
    uid,
    ident: linked ? tg : `web:${uid}`,
    token: jwt.sign({ user_id: uid, email }, process.env.JWT_SECRET),
  };
}

async function call(method, route, { token, body } = {}) {
  const headers = { 'content-type': 'application/json' };
  if (token) headers.Authorization = `Bearer ${token}`;
  const res = await fetch(base + route, {
    method, headers, body: body === undefined ? undefined : JSON.stringify(body),
  });
  let data = null;
  try { data = await res.json(); } catch (_) { /* no body */ }
  return { status: res.status, data };
}

test.before(async () => {
  gateway.getGateway = async (p) => { calls.push(['GET', p]); return answer('GET', p); };
  gateway.postGateway = async (p, b) => { calls.push(['POST', p, b]); return answer('POST', p, b); };
  const app = express();
  app.use(express.json());
  app.use('/api/trade', require(path.join(ROOT, 'routes', 'webtrade')));
  server = http.createServer(app);
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  base = `http://127.0.0.1:${server.address().port}`;
});

test.after(async () => {
  gateway.getGateway = realGet;
  gateway.postGateway = realPost;
  await new Promise((r) => server.close(r));
});

test.beforeEach(() => {
  calls.length = 0;
  answer = () => ({ status: 200, data: {} });
});

test('signed out, neither route asks the bot anything', async () => {
  const read = await call('GET', '/api/trade/paper-book');
  const reset = await call('POST', '/api/trade/paper-reset', { body: {} });
  assert.equal(read.status, 401);
  assert.equal(reset.status, 401);
  assert.deepEqual(calls, []);
});

test('the book that is read is the session\'s own, whatever the query names', async () => {
  for (const linked of [true, false]) {
    calls.length = 0;
    const me = await account({ linked });
    answer = () => ({
      status: 200,
      data: { paper_book: { readable: true, flat: true, drawdown_locked: true, can_rebaseline: true } },
    });
    const r = await call('GET', '/api/trade/paper-book?telegram_id=999&user_id=1&id=web:1',
      { token: me.token });
    assert.equal(r.status, 200);
    assert.equal(r.data.paper_book.drawdown_locked, true);
    assert.deepEqual(calls,
      [['GET', `/paper/book?telegram_id=${encodeURIComponent(me.ident)}`]]);
  }
});

test('the reset is sent as the session\'s own identity and nothing from the body', async () => {
  for (const linked of [true, false]) {
    calls.length = 0;
    const me = await account({ linked });
    answer = () => ({ status: 200, data: { paper_reset: { status: 'rebaselined', ok: true } } });
    const r = await call('POST', '/api/trade/paper-reset', {
      token: me.token,
      body: { telegram_id: '999', user_id: 1, target: 'web:1', all: true },
    });
    assert.equal(r.status, 200);
    assert.equal(r.data.paper_reset.status, 'rebaselined');
    assert.deepEqual(calls, [['POST', '/paper/reset', { telegram_id: me.ident }]]);
  }
});

test('"not flat" reaches the browser as the bot said it', async () => {
  const me = await account();
  answer = () => ({ status: 409, data: { paper_reset: { status: 'not_flat', open_positions: 2, ok: false } } });
  const r = await call('POST', '/api/trade/paper-reset', { token: me.token, body: {} });
  assert.equal(r.status, 409);
  assert.equal(r.data.paper_reset.status, 'not_flat');
  assert.equal(r.data.paper_reset.open_positions, 2);
});

test('a book the bot could not read is an error, never a flat or unlocked book', async () => {
  const me = await account();
  answer = () => ({ status: 503, data: { error: 'paper_book_unreadable', detail: 'OSError' } });
  const read = await call('GET', '/api/trade/paper-book', { token: me.token });
  assert.equal(read.status, 502);
  assert.equal(read.data.paper_book, undefined);
  assert.ok(read.data.error);
  const reset = await call('POST', '/api/trade/paper-reset', { token: me.token, body: {} });
  assert.equal(reset.status, 502);
  assert.equal(reset.data.paper_reset, undefined);
});

test('a bot that does not answer is an error too', async () => {
  const me = await account();
  answer = () => { throw new Error('ECONNREFUSED'); };
  const read = await call('GET', '/api/trade/paper-book', { token: me.token });
  assert.equal(read.status, 502);
  const reset = await call('POST', '/api/trade/paper-reset', { token: me.token, body: {} });
  assert.equal(reset.status, 502);
  // The exception's own text does not reach the browser.
  assert.ok(!JSON.stringify([read.data, reset.data]).includes('ECONNREFUSED'));
});

test('a reset for a Telegram id on somebody else\'s row is refused before the bot is asked', async () => {
  const owner = await account();
  const other = await account({ linked: false });
  // The latent case `foreignIdentityBlock` exists for: a row carrying an id
  // that belongs to another account.
  const [rows] = await pool.execute('SELECT * FROM users WHERE id = ?', [other.uid]);
  rows[0].telegram_id = owner.ident;
  rows[0].telegram_linked = true;
  const r = await call('POST', '/api/trade/paper-reset', { token: other.token, body: {} });
  assert.equal(r.status, 403);
  assert.equal(r.data.error, 'identity_mismatch');
  assert.deepEqual(calls.filter((c) => c[0] === 'POST'), []);
});

const TICKET = { direction: 'LONG', symbol: 'SOL', entry: 71, sl: 70, tp: 76 };

test('a paper-only ticket is forwarded as one', async () => {
  const me = await account();
  answer = () => ({ status: 200, data: { pending_trade: { trade_id: 'T1', paper_only: true } } });
  const r = await call('POST', '/api/trade/propose',
    { token: me.token, body: { ...TICKET, paper_only: true } });
  assert.equal(r.status, 200);
  const sent = calls.find((c) => c[1] === '/trade/propose')[2];
  assert.equal(sent.paper_only, true);
  assert.equal(sent.telegram_id, me.ident);
});

test('only a JSON true asks for it; a plain ticket carries no such key', async () => {
  for (const notTheFlag of [undefined, false, null, 'true', 1, 'yes', [true], { a: 1 }]) {
    calls.length = 0;
    const me = await account();
    const body = notTheFlag === undefined ? { ...TICKET } : { ...TICKET, paper_only: notTheFlag };
    const r = await call('POST', '/api/trade/propose', { token: me.token, body });
    assert.equal(r.status, 200, JSON.stringify(notTheFlag));
    const sent = calls.find((c) => c[1] === '/trade/propose')[2];
    assert.equal('paper_only' in sent, false, JSON.stringify(notTheFlag));
  }
});

test('a paper-only ticket may say its levels are the Deep Scan\'s, and only that ticket', async () => {
  const sentFor = async (body) => {
    calls.length = 0;
    const me = await account();
    const r = await call('POST', '/api/trade/propose', { token: me.token, body });
    assert.equal(r.status, 200, JSON.stringify(body));
    return calls.find((c) => c[1] === '/trade/propose')[2];
  };
  const said = await sentFor({ ...TICKET, paper_only: true, levels_from: 'deepscan' });
  assert.equal(said.paper_only, true);
  assert.equal(said.levels_from, 'deepscan');
  // The ordinary ticket, which an operator may confirm live, never carries it.
  for (const notPaper of [undefined, false, 'true', 1]) {
    const body = { ...TICKET, levels_from: 'deepscan' };
    if (notPaper !== undefined) body.paper_only = notPaper;
    const sent = await sentFor(body);
    assert.equal('levels_from' in sent, false, JSON.stringify(notPaper));
    assert.equal('paper_only' in sent, false, JSON.stringify(notPaper));
  }
  // Only the one word is forwarded; anything else is dropped, not passed on.
  for (const word of ['Deepscan', 'scan_skill', 'deepscan ', '', null, true, 1, ['deepscan'], { a: 1 }]) {
    const sent = await sentFor({ ...TICKET, paper_only: true, levels_from: word });
    assert.equal(sent.paper_only, true);
    assert.equal('levels_from' in sent, false, JSON.stringify(word));
  }
  // A paper-only ticket that says nothing of its levels is as it was.
  assert.equal('levels_from' in (await sentFor({ ...TICKET, paper_only: true })), false);
});

test('the bot\'s refusal of a paper-only ticket reaches the browser', async () => {
  const me = await account();
  answer = () => ({ status: 409, data: { error: 'paper_only_not_paper', detail: 'nothing was staged or placed' } });
  const r = await call('POST', '/api/trade/propose',
    { token: me.token, body: { ...TICKET, paper_only: true } });
  assert.equal(r.status, 409);
  assert.equal(r.data.error, 'paper_only_not_paper');
});

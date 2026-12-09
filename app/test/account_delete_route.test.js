'use strict';
/**
 * The bot is purged first, and a failure there must change NOTHING here.
 *
 * A user's exchange API keys live in the bot's encrypted vault, not in the web
 * database. So the tempting ordering — delete the rows, report success, then
 * ask the bot to clean up — has an unrecoverable failure mode: the bot keeps
 * holding the credentials that move real money, underneath a message telling
 * the person their account is gone. The inverse failure is visible and
 * retryable: an account whose bot state cleared and whose rows did not is
 * still an account, still logged in, and the user can press delete again.
 *
 * That ordering is the load-bearing property of the route and it has no seam.
 * A source scan can confirm the `502` is written; it cannot confirm the rows
 * survive it — which is the entire claim. This file runs the route against a
 * stub gateway and reads the database afterwards.
 *
 * IT FOUND A DEFECT ON ITS FIRST RUN. `postGateway` resolves an ENVELOPE,
 * `{status, data}`, and does not reject on a non-2xx. The route read
 * `purge.purged` straight off the envelope — always `undefined` — so it
 * refused every deletion that reached a working gateway with the message
 * saying the bot could not clear everything. Present, reached, and wrong: the
 * three-way distinction #999 is named for in CLAUDE.md.
 */

process.env.JWT_SECRET = process.env.JWT_SECRET || 'j'.repeat(64);
process.env.WEB_GATEWAY_SECRET = 'g'.repeat(48);      // isConfigured() needs >= 32
delete process.env.DATABASE_URL;

const test = require('node:test');
const assert = require('node:assert');
const http = require('node:http');
const express = require('express');

// ── a stub bot gateway, on a real socket ──────────────────────────────────
//
// Started BEFORE app/lib/gateway.js is required: it reads BOT_GATEWAY_URL once
// at module scope, so the port has to exist in the environment first.
let botCalls = [];
let botReply = { status: 200, body: { purged: true, stores: { exchange_credentials: 'deleted' } } };
//: Runs while the web request is blocked on this call — the only moment from
//: which the database can be observed MID-DELETION.
let onPurge = null;
const bot = http.createServer((req, res) => {
  let d = '';
  req.on('data', (c) => { d += c; });
  req.on('end', async () => {
    botCalls.push({ url: req.url, body: d ? JSON.parse(d) : null });
    if (onPurge) await onPurge();
    if (botReply === 'hang-up') { req.socket.destroy(); return; }
    res.writeHead(botReply.status, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify(botReply.body));
  });
});

let server, base, authModule, pool;

test.before(async () => {
  await new Promise((r) => bot.listen(0, '127.0.0.1', r));
  process.env.BOT_GATEWAY_URL = `http://127.0.0.1:${bot.address().port}`;

  authModule = require('../auth');
  ({ pool } = require('../db'));

  const app = express();
  app.use(express.json());
  app.use('/api/auth', authModule.router);
  app.get('/api/protected', authModule.authMiddleware, (req, res) => res.json({ ok: true }));
  await new Promise((r) => { server = app.listen(0, '127.0.0.1', r); });
  base = `http://127.0.0.1:${server.address().port}`;
});
test.after(() => { if (server) server.close(); bot.close(); });

function req(method, path, { token, body } = {}) {
  return new Promise((resolve, reject) => {
    const payload = body ? JSON.stringify(body) : null;
    const r = http.request(`${base}${path}`, {
      method,
      headers: {
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        ...(payload ? {
          'Content-Type': 'application/json',
          'Content-Length': Buffer.byteLength(payload),
        } : {}),
      },
    }, (res) => {
      let d = '';
      res.on('data', (c) => { d += c; });
      res.on('end', () => resolve({ status: res.statusCode, data: d ? JSON.parse(d) : {} }));
    });
    r.on('error', reject);
    if (payload) r.write(payload);
    r.end();
  });
}

/**
 * Seed a user straight into the database, linked to Telegram.
 *
 * Not through POST /register: registration and login share a per-IP rate
 * limiter, and a file that makes half a dozen accounts from one address starts
 * failing on 429s that have nothing to do with deletion.
 */
let seq = 0;
async function newUser({ telegram = true } = {}) {
  const bcrypt = require('bcryptjs');
  const email = `del${Date.now()}_${seq++}@example.com`;
  const password = 'longenoughpassword1';
  await pool.execute('INSERT INTO users (email, password_hash) VALUES (?, ?)',
    [email, await bcrypt.hash(password, 4)]);
  const [rows] = await pool.execute(
    'SELECT id, token_epoch FROM users WHERE email = ?', [email]);
  const id = rows[0].id;
  if (telegram) {
    await pool.execute('UPDATE users SET telegram_id = ? WHERE id = ?',
      [`tg${id}`, id]);
  }
  await pool.execute(
    'INSERT INTO user_watchlist (user_id, symbol, created_at) VALUES (?, ?, ?)',
    [id, 'BTCUSDT', new Date()]);
  botCalls = [];
  return {
    id, email, password,
    token: authModule.signToken({ id, email, token_epoch: rows[0].token_epoch }),
  };
}

/**
 * A SNAPSHOT of what the database holds for this account, right now.
 *
 * The spread is load-bearing, not tidiness. The in-memory shim hands back the
 * live row object for a `SELECT … FROM users`, so holding onto it and reading
 * a field later reads the row's CURRENT value — and the one test that captures
 * state mid-request then "observed" a tombstone that had not happened yet,
 * failing on correct code. A snapshot that mutates is not a snapshot.
 */
async function stillThere(id) {
  const [u] = await pool.execute('SELECT email, telegram_id FROM users WHERE id = ?', [id]);
  const [w] = await pool.execute('SELECT symbol FROM user_watchlist WHERE user_id = ?', [id]);
  return { user: u[0] ? { ...u[0] } : null, watchlist: w.length };
}

const CONFIRM = { password: 'longenoughpassword1', confirm: 'DELETE' };

// ── the ordering property ─────────────────────────────────────────────────

test('an unreachable bot aborts the deletion and changes nothing', async () => {
  const u = await newUser();
  botReply = 'hang-up';                    // socket destroyed mid-request

  const res = await req('DELETE', '/api/auth/account', { token: u.token, body: CONFIRM });
  assert.strictEqual(res.status, 502, JSON.stringify(res.data));

  const after = await stillThere(u.id);
  assert.strictEqual(after.user.email, u.email,
    'the account was erased even though the bot never confirmed — it is still '
    + 'holding the exchange credentials');
  assert.strictEqual(after.watchlist, 1, 'rows were deleted before the abort');
  assert.strictEqual((await req('GET', '/api/protected', { token: u.token })).status, 200,
    'the session was cleared for an account that still exists');
});

test('a partial bot purge aborts too, and says which store did not clear', async () => {
  const u = await newUser();
  botReply = {
    status: 409,
    body: { purged: false, stores: { exchange_credentials: 'error', agent_profile: 'deleted' } },
  };

  const res = await req('DELETE', '/api/auth/account', { token: u.token, body: CONFIRM });
  assert.strictEqual(res.status, 502);
  assert.strictEqual(res.data.bot_stores.exchange_credentials, 'error',
    'the caller cannot tell WHICH store failed, so the operator has nothing to '
    + 'act on and the user has no idea what survived');
  assert.strictEqual((await stillThere(u.id)).watchlist, 1);
});

test('the bot is asked before a single row is touched', async () => {
  // The ordering, observed rather than inferred: the gateway sees the request
  // while the account is still whole.
  const u = await newUser();
  let seen = null;
  botReply = { status: 200, body: { purged: true, stores: { user_record: 'deleted' } } };
  onPurge = async () => { seen = await stillThere(u.id); };
  try {
    const res = await req('DELETE', '/api/auth/account', { token: u.token, body: CONFIRM });
    assert.strictEqual(res.status, 200, JSON.stringify(res.data));
  } finally {
    onPurge = null;
  }
  assert.ok(seen, 'the bot was never called at all');
  assert.strictEqual(seen.watchlist, 1,
    'rows were already gone when the bot was asked — if it had failed, they '
    + 'would have been deleted for nothing');
  assert.strictEqual(seen.user.email, u.email);
});

// ── the successful path ───────────────────────────────────────────────────

test('a confirmed purge erases the account and ends the session', async () => {
  const u = await newUser();
  botReply = { status: 200, body: { purged: true, stores: { exchange_credentials: 'none' } } };

  const res = await req('DELETE', '/api/auth/account', { token: u.token, body: CONFIRM });
  assert.strictEqual(res.status, 200, JSON.stringify(res.data));
  assert.strictEqual(res.data.deleted, true);
  assert.strictEqual(res.data.bot_stores.exchange_credentials, 'none',
    'per-store outcomes are reported, so "there was nothing to delete" is not '
    + 'dressed up as "deleted"');

  const after = await stillThere(u.id);
  assert.match(after.user.email, /@account\.invalid$/);
  assert.strictEqual(after.user.telegram_id, null);
  assert.strictEqual(after.watchlist, 0);
  assert.strictEqual((await req('GET', '/api/protected', { token: u.token })).status, 401,
    'the token still works after the account was erased');
});

// REPLACES 'an account with no telegram link needs no bot round trip'.
//
// RC-2026-020. That test asserted `botCalls` was EMPTY for a web-only account,
// on the stated premise that this was "an account the bot has never heard of".
// The premise is false, and it is the whole finding: the gateway provisions a
// `web:<id>` identity on first request, so the bot holds that person's
// `user_settings.llm_api_key`, `user_news_keys.api_key`, their pasted
// `user_ingest_notes` and their `user_portfolio`, keyed at the negative of the
// website id. Skipping the round trip left every one of them on disk while the
// web half reported the account deleted.
//
// The route's own refusal three lines below the gate says why that matters —
// "it holds your exchange credentials, deleting here first would leave them
// behind" — and that reasoning never depended on a Telegram link existing.
test('a web-only account is still purged bot-side', async () => {
  const u = await newUser({ telegram: false });
  const res = await req('DELETE', '/api/auth/account', { token: u.token, body: CONFIRM });
  assert.strictEqual(res.status, 200, JSON.stringify(res.data));
  assert.strictEqual(botCalls.length, 1,
    'a web-only account skipped the bot purge, leaving its rows on disk');
  assert.match(String(botCalls[0].body.telegram_id), /^web:\d+$/,
    'the bot must be asked under the web identity it actually stores');
});

test('a telegram_id spelled as a web identity is refused, not sent', async () => {
  // The one construction where one account's purge key can name a different
  // human: `web:5` as a telegram_id resolves bot-side to the same row as
  // website user 5. Refusing costs nothing and closes it.
  const u = await newUser({ telegram: false });
  // `telegram_id` is VARCHAR(32) (app/db.js:2245), so this value is storable —
  // the construction is reachable, which is why the guard exists.
  await pool.execute('UPDATE users SET telegram_id = ? WHERE id = ?', ['web:5', u.id]);
  botCalls = [];
  const res = await req('DELETE', '/api/auth/account', { token: u.token, body: CONFIRM });
  assert.strictEqual(res.status, 409, JSON.stringify(res.data));
  assert.deepStrictEqual(botCalls, [], 'an ambiguous identity was sent to the bot');
});

test('a fault part-way through says so, instead of "nothing was removed"', async () => {
  // FAULT INJECTED AT THE POOL, because the property is about a failure that
  // arrives after the deletes have started and there is no other way to reach
  // that moment. `pool` is the same object the route holds.
  //
  // The route's first version answered "Account deletion failed — nothing was
  // removed." to every exception. The sentence is two claims and only the
  // first one was measured; the second is a reassurance about a state nobody
  // looked at, which is the failure this repository is built around.
  const u = await newUser({ telegram: false });
  const real = pool.execute.bind(pool);
  pool.execute = async (sql, params) => {
    if (/DELETE FROM user_watchlist/i.test(sql)) throw new Error('injected');
    return real(sql, params);
  };
  let res;
  try {
    res = await req('DELETE', '/api/auth/account', { token: u.token, body: CONFIRM });
  } finally {
    pool.execute = real;
  }
  assert.strictEqual(res.status, 500);
  assert.strictEqual(res.data.partial, true);
  assert.ok(!/nothing was removed/.test(res.data.error),
    'rows were already gone and the user was told none were');
  assert.match(res.data.error, /some may remain/i);

  // And the claim is true: earlier tables really were cleared.
  const [creds] = await pool.execute(
    'SELECT user_id FROM pending_credentials WHERE user_id = ?', [u.id]);
  assert.deepStrictEqual(creds, []);
});

// ── the gates in front of it ──────────────────────────────────────────────

test('a valid session is not enough on its own', async () => {
  const u = await newUser();
  botReply = { status: 200, body: { purged: true, stores: {} } };

  const noPhrase = await req('DELETE', '/api/auth/account',
    { token: u.token, body: { password: u.password } });
  assert.strictEqual(noPhrase.status, 400);
  assert.strictEqual(noPhrase.data.confirm_required, true);

  const badPw = await req('DELETE', '/api/auth/account',
    { token: u.token, body: { password: 'wrong-but-long-enough', confirm: 'DELETE' } });
  assert.strictEqual(badPw.status, 401);

  assert.strictEqual((await stillThere(u.id)).watchlist, 1);
  assert.deepStrictEqual(botCalls, [],
    'the bot was purged for a request that was then refused — the refusal came '
    + 'after an irreversible step');
});

test('an anonymous request cannot delete anything', async () => {
  const u = await newUser();
  const res = await req('DELETE', '/api/auth/account', { body: CONFIRM });
  assert.strictEqual(res.status, 401);
  assert.strictEqual((await stillThere(u.id)).watchlist, 1);
});

// ── the door ──────────────────────────────────────────────────────────────

test('every element the delete handlers read exists in the markup', () => {
  // A ROUTE NOBODY CAN REACH IS INDISTINGUISHABLE FROM ONE THAT DOES NOT WORK,
  // and the privacy page now tells people this exists. #999 in CLAUDE.md is the
  // same shape one level down: a card built inline, source-scanned, shipped,
  // and rendered zero times because the lookup missed.
  //
  // `getElementById(x).value` on a missing id throws, so a typo here is a
  // button that does nothing — and the two existing dispatcher tests cannot
  // see it: they check that the action is allowlisted and that the function
  // exists, both of which stay true.
  //
  // Since 9 Dec 2026 the form lives in the dashboard's Account view
  // (public/js/account-security.js): the handlers look ids up with `$()` and
  // the markup comes from the module's own html(), rendered here as shipped.
  const fs2 = require('node:fs');
  const path2 = require('node:path');
  const { codeOnly } = require('./helpers/code_only');
  const file = path2.join(__dirname, '..', 'public', 'js', 'account-security.js');
  const src = codeOnly(fs2.readFileSync(file, 'utf8'));
  const markup = require(file).html();

  const fnStart = src.indexOf('function delOpen(');
  assert.ok(fnStart > 0, 'the delete handlers are gone from the account settings');
  const fnEnd = src.indexOf('function linkedSignins(', fnStart);
  assert.ok(fnEnd > fnStart, 'the delete handlers are no longer followed by the linked sign-ins');
  const fns = src.slice(fnStart, fnEnd);
  const ids = new Set([...fns.matchAll(/(?:\$|setErr)\('([\w-]+)'/g)].map((m) => m[1]));
  assert.ok(ids.size >= 6, `only ${ids.size} elements referenced — is this the right slice?`);
  for (const id of ids) {
    assert.ok(markup.includes(`id="${id}"`), `the delete form reads #${id}, which no element has`);
  }
  // And the dashboard mounts that markup.
  const dash = fs2.readFileSync(path2.join(__dirname, '..', 'public', 'js', 'dashboard.js'), 'utf8');
  assert.match(dash, /self\.AccountSecurity\.mount\(host,/);
});

test('the page shows the server\'s reason rather than a generic failure', () => {
  // 502 (nothing was deleted anywhere), 500 with partial:true (some of it was)
  // and 401 are three different outcomes. Collapsing them into "something went
  // wrong" is the same defect as the blanket message the route itself carried:
  // a reassurance nobody measured, on the one screen where the difference is
  // whether your exchange keys still exist.
  const fs2 = require('node:fs');
  const path2 = require('node:path');
  const { codeOnly } = require('./helpers/code_only');
  const src = codeOnly(fs2.readFileSync(
    path2.join(__dirname, '..', 'public', 'js', 'account-security.js'), 'utf8'));
  const at = src.indexOf('function delGo(');
  assert.ok(at > 0, 'delGo is gone from the account settings');
  const go = src.slice(at, src.indexOf('function linkedSignins(', at));
  assert.match(go, /setErr\('del-msg',\s*res\.error\)/,
    'the server\'s message is replaced with a generic one');
  assert.match(go, /res\.deleted/,
    'a 200 that does not say `deleted` is treated as success');
});

test('every translation of the confirm prompt still asks for the word DELETE', () => {
  // The server compares the typed phrase against the literal string 'DELETE'.
  // A translator localising that word — which is the obviously correct thing to
  // do to a prompt — produces a confirmation step that CANNOT BE SATISFIED, in
  // whichever language it happens in, on the one control with no other way
  // through. The prompt is translated; the token inside it is not.
  const fs2 = require('node:fs');
  const path2 = require('node:path');
  const src = fs2.readFileSync(
    path2.join(__dirname, '..', 'public', 'js', 'i18n.js'), 'utf8');
  for (const key of ['a11y.del_confirm', 'acc.del_ph_confirm']) {
    const line = src.split('\n').find((l) => l.includes(`'${key}':`));
    assert.ok(line, `${key} is gone from the dictionary`);
    const langs = [...line.matchAll(/(\w{2}):\s*(['"])(.*?)\2/g)];
    assert.ok(langs.length >= 14, `${key} has only ${langs.length} translations`);
    for (const [, lang, , value] of langs) {
      assert.ok(value.includes('DELETE'),
        `${key}.${lang} localised the word DELETE — the server will refuse "${value}"`);
    }
  }
});

test('the confirmation phrase is matched loosely enough to be usable', async () => {
  // Case and surrounding whitespace are not the point; typing something else
  // entirely is. A phrase gate that rejects "delete " teaches people to
  // paste, which defeats it.
  const u = await newUser({ telegram: false });
  const res = await req('DELETE', '/api/auth/account',
    { token: u.token, body: { password: u.password, confirm: '  delete ' } });
  assert.strictEqual(res.status, 200, JSON.stringify(res.data));
});

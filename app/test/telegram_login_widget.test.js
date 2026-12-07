'use strict';
// On 2026-07-31 the operator registered www.humanoid-traders.com with
// BotFather's /setdomain — the one server-side step Telegram's Login Widget
// requires. The button still would not have appeared, and nothing anywhere
// would have said why.
//
// /auth/config gated `telegram_bot` on process.env.TELEGRAM_BOT_USERNAME. The
// landing page reads that field and only injects telegram-widget.js when it
// is truthy, so an unset env var produced an empty <div> — no error, no log,
// no failed request. Meanwhile the very same username is printed verbatim on
// the landing page, in all 14 i18n locales, and three times in the dashboard.
// It was never a secret; it was a required config value for a public constant.
//
// Then the button was gated on TELEGRAM_BOT_TOKEN in the WEB's environment,
// which the deploy never put there (scripts/prepare_web_env.py copies a short
// list of shared keys, and the bot token is not one of them, rightly: the web
// container is the internet-facing one). So the login stayed off in
// production with no switch anyone could find (2026-12-07).
//
// What it is now (app/lib/telegram_login.js):
//
//   TELEGRAM_LOGIN_ENABLED is the switch. It is OFF unless it is set, and a
//   switch that is on with nothing to verify against is still off.
//
//   THE SECRET IS THE KEY, NOT THE USERNAME. The widget's payload is signed
//   with SHA-256(bot token); TELEGRAM_LOGIN_KEY is that hash, derived by
//   prepare_web_env.py on the bot host, so the web can verify a login without
//   holding the bot token — the Mini App's rule for DUEL_BOT_TOKEN
//   (lib/tg_webapp.js), applied to the main bot. Neither the key nor the
//   token ever reaches the browser.
//
// These drive the real router; the page's own wiring is the one scan left,
// because a browser test is the only other way to reach it.

process.env.JWT_SECRET = process.env.JWT_SECRET || 'j'.repeat(64);
delete process.env.DATABASE_URL;

const test = require('node:test');
const assert = require('node:assert');
const crypto = require('node:crypto');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const express = require('express');

const login = require('../lib/telegram_login');

// Not a real token, and not the shape of one (bot/utils/secret_shapes.py).
const TOKEN = '4242:not-a-real-bot-token';
const KEY = crypto.createHash('sha256').update(TOKEN).digest('hex');
const ENV_KEYS = ['TELEGRAM_LOGIN_ENABLED', 'TELEGRAM_LOGIN_KEY', 'TELEGRAM_BOT_TOKEN',
  'BOT_TOKEN', 'TELEGRAM_BOT_USERNAME'];

function signed(fields, token = TOKEN) {
  const check = Object.keys(fields).sort().map((k) => `${k}=${fields[k]}`).join('\n');
  const secret = crypto.createHash('sha256').update(token).digest();
  return { ...fields, hash: crypto.createHmac('sha256', secret).update(check).digest('hex') };
}

function withEnv(values, fn) {
  return async () => {
    const saved = {};
    for (const k of ENV_KEYS) { saved[k] = process.env[k]; delete process.env[k]; }
    Object.assign(process.env, values);
    try { await fn(); } finally {
      for (const k of ENV_KEYS) {
        if (saved[k] === undefined) delete process.env[k]; else process.env[k] = saved[k];
      }
    }
  };
}

let server, base;
function req(method, urlPath, body) {
  return new Promise((resolve, reject) => {
    const data = body === undefined ? null : JSON.stringify(body);
    const r = http.request(`${base}${urlPath}`, { method, headers: {
      ...(data ? { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(data) } : {}) } }, (res) => {
      let raw = ''; res.on('data', (c) => { raw += c; });
      res.on('end', () => { let json = null; try { json = JSON.parse(raw); } catch (e) { /* none */ } resolve({ status: res.statusCode, raw, body: json }); });
    });
    r.on('error', reject); if (data) r.write(data); r.end();
  });
}

test.before(async () => {
  const app = express();
  app.use(express.json());
  app.use('/api/auth', require('../auth').router);
  await new Promise((resolve) => { server = app.listen(0, '127.0.0.1', () => { base = `http://127.0.0.1:${server.address().port}`; resolve(); }); });
});
test.after(() => new Promise((resolve) => server.close(resolve)));

// ── The switch ───────────────────────────────────────────────────────────────

test('off unless the operator turns it on', withEnv({}, () => {
  assert.strictEqual(login.telegramLogin({}).enabled, false);
  assert.strictEqual(login.telegramLogin({}).state, 'off');
  assert.strictEqual(login.telegramLogin({ TELEGRAM_LOGIN_KEY: KEY }).enabled, false,
    'a key alone is not the operator saying yes');
  for (const off of ['', '0', 'false', 'off', 'no', 'maybe']) {
    assert.strictEqual(
      login.telegramLogin({ TELEGRAM_LOGIN_ENABLED: off, TELEGRAM_LOGIN_KEY: KEY }).enabled, false, off);
  }
  for (const on of ['1', 'true', 'TRUE', 'yes', 'on', ' on ']) {
    assert.strictEqual(
      login.telegramLogin({ TELEGRAM_LOGIN_ENABLED: on, TELEGRAM_LOGIN_KEY: KEY }).enabled, true, on);
  }
}));

test('a switch that is on with nothing to verify against is off, and says why', () => {
  assert.strictEqual(login.telegramLogin({ TELEGRAM_LOGIN_ENABLED: '1' }).state, 'no_key');
  const bad = login.telegramLogin({ TELEGRAM_LOGIN_ENABLED: '1', TELEGRAM_LOGIN_KEY: 'abc123' });
  assert.strictEqual(bad.state, 'bad_key');
  assert.strictEqual(bad.enabled, false);
  assert.strictEqual(bad.key, null);
});

test('the key is SHA-256 of the bot token; the token itself still verifies where it is set', () => {
  const fromKey = login.telegramLogin({ TELEGRAM_LOGIN_ENABLED: '1', TELEGRAM_LOGIN_KEY: KEY.toUpperCase() });
  const fromToken = login.telegramLogin({ TELEGRAM_LOGIN_ENABLED: '1', TELEGRAM_BOT_TOKEN: TOKEN });
  assert.strictEqual(fromKey.keySource, 'key');
  assert.strictEqual(fromToken.keySource, 'bot_token');
  assert.ok(fromKey.key.equals(fromToken.key));
  // The key wins over a token, so a stale token copy cannot shadow it.
  const both = login.telegramLogin({ TELEGRAM_LOGIN_ENABLED: '1', TELEGRAM_LOGIN_KEY: KEY,
    TELEGRAM_BOT_TOKEN: 'other:token' });
  assert.strictEqual(both.keySource, 'key');
  assert.ok(both.key.equals(Buffer.from(KEY, 'hex')));
});

test('the public bot username has a default, not a required env var', () => {
  const on = { TELEGRAM_LOGIN_ENABLED: '1', TELEGRAM_LOGIN_KEY: KEY };
  assert.strictEqual(login.DEFAULT_BOT_USERNAME, 'HTRUNECLAW_bot');
  assert.strictEqual(login.telegramLogin(on).username, 'HTRUNECLAW_bot',
    'an unset TELEGRAM_BOT_USERNAME silently hid the login button');
  assert.strictEqual(login.telegramLogin({ ...on, TELEGRAM_BOT_USERNAME: '@ForkBot' }).username, 'ForkBot',
    'forks must still be able to override the default');
});

test('verification: a payload signed with the bot token passes, anything else does not', () => {
  const key = login.telegramLogin({ TELEGRAM_LOGIN_ENABLED: '1', TELEGRAM_LOGIN_KEY: KEY }).key;
  const now = 1_800_000_000;
  const good = signed({ id: 77, first_name: 'Ann', auth_date: now - 60 });
  assert.strictEqual(login.verifyLogin(good, key, now), true);
  assert.strictEqual(login.verifyLogin(signed({ id: 77, auth_date: now - 60 }, 'other:token'), key, now), false);
  assert.strictEqual(login.verifyLogin({ ...good, id: 78 }, key, now), false, 'a field changed after signing');
  assert.strictEqual(login.verifyLogin(signed({ id: 77, auth_date: now - 90000 }), key, now), false, 'stale');
  assert.strictEqual(login.verifyLogin(good, null, now), false, 'no key verifies nothing');
});

// ── The public config the page reads ────────────────────────────────────────

test('/auth/config advertises no login while the switch is off', withEnv({ TELEGRAM_LOGIN_KEY: KEY }, async () => {
  const r = await req('GET', '/api/auth/config');
  assert.strictEqual(r.status, 200);
  assert.strictEqual(r.body.telegram_bot, null);
}));

test('/auth/config advertises no login it cannot verify', withEnv({ TELEGRAM_LOGIN_ENABLED: '1' }, async () => {
  const r = await req('GET', '/api/auth/config');
  assert.strictEqual(r.body.telegram_bot, null,
    'advertising a login that cannot be verified is worse than hiding it');
}));

test('/auth/config names the bot when the switch is on and the key verifies',
  withEnv({ TELEGRAM_LOGIN_ENABLED: '1', TELEGRAM_LOGIN_KEY: KEY }, async () => {
    const r = await req('GET', '/api/auth/config');
    assert.strictEqual(r.body.telegram_bot, 'HTRUNECLAW_bot');
  }));

test('neither the key nor the bot token is ever sent to the browser',
  withEnv({ TELEGRAM_LOGIN_ENABLED: '1', TELEGRAM_BOT_TOKEN: TOKEN }, async () => {
    const r = await req('GET', '/api/auth/config');
    assert.strictEqual(r.body.telegram_bot, 'HTRUNECLAW_bot');
    assert.ok(!r.raw.includes(TOKEN), 'the token reached /auth/config');
    assert.ok(!r.raw.toLowerCase().includes(KEY), 'the key reached /auth/config');
  }));

// ── The login itself ────────────────────────────────────────────────────────

test('a signed payload is refused while the switch is off', withEnv({ TELEGRAM_LOGIN_KEY: KEY }, async () => {
  const now = Math.floor(Date.now() / 1000);
  const r = await req('POST', '/api/auth/telegram', signed({ id: 9001, first_name: 'Ann', auth_date: now }));
  assert.strictEqual(r.status, 503);
  assert.ok(!r.body.token, 'no session from a door that is shut');
}));

test('with the switch on, a payload signed by the bot logs in and a forged one does not',
  withEnv({ TELEGRAM_LOGIN_ENABLED: '1', TELEGRAM_LOGIN_KEY: KEY }, async () => {
    const now = Math.floor(Date.now() / 1000);
    const forged = await req('POST', '/api/auth/telegram',
      signed({ id: 9002, first_name: 'Eve', auth_date: now }, 'other:token'));
    assert.strictEqual(forged.status, 401);
    assert.ok(!forged.body.token);
    const real = await req('POST', '/api/auth/telegram', signed({ id: 9003, first_name: 'Ann', auth_date: now }));
    assert.strictEqual(real.status, 200, JSON.stringify(real.body));
    assert.ok(real.body.token, 'a verified login gets a session');
  }));

// ── The page ────────────────────────────────────────────────────────────────

test('the page injects the widget from the config field it is given', () => {
  const indexSrc = fs.readFileSync(path.join(__dirname, '..', 'public', 'index.html'), 'utf8');
  assert.match(indexSrc, /cfg\.telegram_bot/);
  assert.match(indexSrc, /data-telegram-login/);
  // A hardcoded username in the page would drift from the one the server
  // advertises, and only one of the two is the one BotFather knows.
  const i = indexSrc.indexOf('data-telegram-login');
  assert.match(indexSrc.slice(i, i + 120), /cfg\.telegram_bot/,
    'the widget must use the server-advertised username, not its own copy');
});

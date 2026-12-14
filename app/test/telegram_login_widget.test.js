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
// And the button could never have completed a login (site check, 13 Dec
// 2026). The page drew Telegram's iframe widget with data-onauth, and
// telegram-widget.js turns that attribute into a function with eval()
// (__parseFunction). The site's CSP has no 'unsafe-eval' and gets none, so
// the callback would have thrown EvalError the moment the operator turned the
// login on. The page now loads the same script with no data attributes, which
// defines Telegram.Login.auth and evaluates nothing, draws its own button, and
// on click opens Telegram's popup with the bot's public numeric id,
// TELEGRAM_BOT_ID (scripts/prepare_web_env.py derives it from the token: the
// digits before the colon). The popup returns the same signed payload, so
// POST /auth/telegram and verifyLogin are unchanged.
//
// These drive the real router; the page's own wiring is scanned here and
// driven in Chromium by the_telegram_login_needs_no_eval.smoke.test.js.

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
const { codeOnly } = require('./helpers/code_only');
const { FAKE_TELEGRAM_BOT_ID: BOT_ID } = require('./fake_secrets');

// Not a real token, and not the shape of one (bot/utils/secret_shapes.py).
const TOKEN = '4242:not-a-real-bot-token';
const KEY = crypto.createHash('sha256').update(TOKEN).digest('hex');
const ENV_KEYS = ['TELEGRAM_LOGIN_ENABLED', 'TELEGRAM_LOGIN_KEY', 'TELEGRAM_BOT_TOKEN',
  'BOT_TOKEN', 'TELEGRAM_BOT_USERNAME', 'TELEGRAM_BOT_ID'];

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

test('the bot id is the public digits the popup needs, and nothing else', () => {
  assert.strictEqual(login.botId({ TELEGRAM_BOT_ID: BOT_ID }), BOT_ID);
  assert.strictEqual(login.botId({ TELEGRAM_BOT_ID: ` ${BOT_ID} ` }), BOT_ID);
  for (const bad of [undefined, '', '   ', 'abc', `${BOT_ID}:secret`, '12a45678', '-123456789', '1234']) {
    assert.strictEqual(login.botId({ TELEGRAM_BOT_ID: bad }), null, `accepted ${JSON.stringify(bad)}`);
  }
  assert.strictEqual(login.botId({}), null);
  // Never read out of the token: a token in the web's environment is a finding
  // (config_audit), not a source of the id.
  assert.strictEqual(login.botId({ TELEGRAM_BOT_TOKEN: `${BOT_ID}:not-a-real-bot-token` }), null);
});

test('the login reading carries the bot id only when the login is on', () => {
  const on = { TELEGRAM_LOGIN_ENABLED: '1', TELEGRAM_LOGIN_KEY: KEY, TELEGRAM_BOT_ID: BOT_ID };
  assert.strictEqual(login.telegramLogin(on).botId, BOT_ID);
  assert.strictEqual(login.telegramLogin({ ...on, TELEGRAM_LOGIN_ENABLED: '0' }).botId, null);
  assert.strictEqual(login.telegramLogin({ ...on, TELEGRAM_LOGIN_KEY: '' }).botId, null,
    'a switch with nothing to verify is off, id or not');
  const noId = login.telegramLogin({ TELEGRAM_LOGIN_ENABLED: '1', TELEGRAM_LOGIN_KEY: KEY });
  assert.strictEqual(noId.enabled, true, 'the id is the button, not the verification: logins still verify');
  assert.strictEqual(noId.botId, null);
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

test('/auth/config advertises no login while the switch is off',
  withEnv({ TELEGRAM_LOGIN_KEY: KEY, TELEGRAM_BOT_ID: BOT_ID }, async () => {
    const r = await req('GET', '/api/auth/config');
    assert.strictEqual(r.status, 200);
    assert.strictEqual(r.body.telegram_bot, null);
    assert.strictEqual(r.body.telegram_bot_id, null, 'the page would draw a button for a login that is off');
  }));

test('/auth/config sends the bot id when the switch is on and the key verifies',
  withEnv({ TELEGRAM_LOGIN_ENABLED: '1', TELEGRAM_LOGIN_KEY: KEY, TELEGRAM_BOT_ID: BOT_ID }, async () => {
    const r = await req('GET', '/api/auth/config');
    assert.strictEqual(r.body.telegram_bot_id, BOT_ID);
    assert.strictEqual(r.body.telegram_bot, 'HTRUNECLAW_bot', 'the username field is unchanged');
  }));

test('/auth/config sends no bot id it does not have, and the page then draws no button', async () => {
  // A marker no other config field carries (the venue specs name a "secret").
  for (const id of [undefined, 'not-digits', `${BOT_ID}:tokenhalf-zq7`]) {
    const env = { TELEGRAM_LOGIN_ENABLED: '1', TELEGRAM_LOGIN_KEY: KEY };
    if (id !== undefined) env.TELEGRAM_BOT_ID = id;
    await withEnv(env, async () => {
      const r = await req('GET', '/api/auth/config');
      assert.strictEqual(r.body.telegram_bot_id, null, `sent ${JSON.stringify(id)}`);
      assert.ok(!r.raw.includes('tokenhalf-zq7'), 'part of a token-shaped value reached the browser');
    })();
  }
});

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
  withEnv({ TELEGRAM_LOGIN_ENABLED: '1', TELEGRAM_BOT_TOKEN: TOKEN, TELEGRAM_BOT_ID: BOT_ID }, async () => {
    const r = await req('GET', '/api/auth/config');
    assert.strictEqual(r.body.telegram_bot, 'HTRUNECLAW_bot');
    assert.strictEqual(r.body.telegram_bot_id, BOT_ID, 'only the public id goes out');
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

/** index.html's code: markup without its comments, inline scripts with theirs blanked. */
function pageCode() {
  return fs.readFileSync(path.join(__dirname, '..', 'public', 'index.html'), 'utf8')
    .replace(/<!--[\s\S]*?-->/g, ' ')
    .replace(/(<script\b[^>]*>)([\s\S]*?)(<\/script>)/gi, (_, open, body, close) => open + codeOnly(body) + close);
}

test('the page hands Telegram nothing to eval', () => {
  // telegram-widget.js runs data-onauth / data-onunauth through eval(), which
  // the CSP refuses; data-telegram-login is the iframe widget those belong to.
  const code = pageCode();
  for (const attr of ['data-onauth', 'data-onunauth', 'data-telegram-login']) {
    assert.ok(!code.includes(attr), `index.html still sets ${attr}`);
  }
  assert.ok(!/function onTelegramAuth\b/.test(code), 'the eval-named global callback is back');
});

test('the page opens Telegram\'s popup with the id the server sends, and hard-codes none', () => {
  const code = pageCode();
  const at = code.indexOf('if(cfg.telegram_bot_id){');
  assert.ok(at >= 0, 'the Telegram button is no longer gated on the config field');
  const { braced } = require('./helpers/fn_slice');
  const block = braced(code, code.indexOf('{', at));
  assert.match(block, /\.src='https:\/\/telegram\.org\/js\/telegram-widget\.js\?22'/);
  assert.ok(!/setAttribute\(\s*'data-/.test(block), 'the script is given data attributes again');
  assert.match(block, /\.auth\(\{bot_id:cfg\.telegram_bot_id,request_access:'write'\}/,
    'the popup must be opened with the server-advertised id');
  assert.match(block, /socialLogin\('\/auth\/telegram',user\)/, 'the signed payload must reach POST /auth/telegram');
  // A copy in the page drifts from the one the server advertises, and only one
  // of the two is the bot BotFather knows.
  assert.ok(!/HTRUNECLAW|\d{5,}/.test(block), 'a bot name or id is hard-coded in the login block');
  assert.ok(!/eval\(|new Function/.test(block));
});

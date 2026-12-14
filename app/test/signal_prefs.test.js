'use strict';
/**
 * Per-source signal preferences: one store on the website, edited from the
 * Account panel (/api/signal-prefs, a member's session) and from Telegram
 * (/api/bot/sync/signal-prefs, the bot's secret, for a LINKED account only),
 * and the double opt-in that email needs before anything is mailed.
 *
 * Driven through the real routes and the real auth on the in-memory
 * database. Two members everywhere, so a write that landed on the wrong row
 * or a read that answered for everyone shows up; every refusal sits beside
 * the success it guards.
 */
process.env.JWT_SECRET = process.env.JWT_SECRET || 'j'.repeat(64);
process.env.BOT_SYNC_SECRET = 's'.repeat(48);
process.env.APP_BASE_URL = 'https://app.test';
delete process.env.PUBLIC_ORIGIN;
delete process.env.SIGNAL_EMAIL_ENABLED;
delete process.env.DATABASE_URL;

const test = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const express = require('express');

const mailer = require('../lib/mailer');
const sent = [];
mailer.sendMail = async (msg) => { sent.push(msg); return { skipped: false }; };
mailer.isConfigured = () => true;

const authModule = require('../auth');
const { pool } = require('../db');
const SP = require('../lib/signal_prefs');
const registry = require('../lib/signal_registry');

const SECRET = process.env.BOT_SYNC_SECRET;
let server; let base;
test.before(async () => {
  const app = express();
  app.use(express.json());
  app.use('/api/signal-prefs', require('../routes/signal_prefs'));
  app.use('/api/email-preferences', require('../routes/email_preferences'));
  app.use('/api/bot/sync', require('../routes/sync'));
  await new Promise((r) => { server = app.listen(0, '127.0.0.1', r); });
  base = `http://127.0.0.1:${server.address().port}`;
});
test.after(() => server && server.close());

async function call(method, p, { body, bearer, secret } = {}) {
  const headers = { 'Content-Type': 'application/json' };
  if (bearer) headers.Authorization = `Bearer ${bearer}`;
  if (secret !== undefined) headers['X-Bot-Secret'] = secret;
  const r = await fetch(base + p, { method, headers, body: body ? JSON.stringify(body) : undefined });
  const text = await r.text();
  let json = {};
  try { json = text ? JSON.parse(text) : {}; } catch (e) { json = { raw: text }; }
  return { status: r.status, json };
}

let n = 0;
async function member({ verified = true, email, tg = null, linked = false, plan = null } = {}) {
  n += 1;
  const addr = email || `sp${n}@example.com`;
  const [r] = await pool.execute('INSERT INTO users (email, password_hash) VALUES (?, ?)', [addr, 'x']);
  const u = pool.users.find((x) => x.id === r.insertId);
  u.email_verified = verified;
  if (tg) { u.telegram_id = String(tg); u.telegram_linked = linked; }
  if (plan) u.plan = plan;
  return { id: r.insertId, email: addr, token: authModule.signToken(u), row: u };
}

const withFlag = async (value, fn) => {
  const before = process.env.SIGNAL_EMAIL_ENABLED;
  if (value === undefined) delete process.env.SIGNAL_EMAIL_ENABLED;
  else process.env.SIGNAL_EMAIL_ENABLED = value;
  try { return await fn(); } finally {
    if (before === undefined) delete process.env.SIGNAL_EMAIL_ENABLED;
    else process.env.SIGNAL_EMAIL_ENABLED = before;
  }
};

const view = async (m) => (await call('GET', '/api/signal-prefs', { bearer: m.token }));
const bySource = (j) => Object.fromEntries(j.sources.map((s) => [s.id, s]));
const confirmLink = (msg) => {
  const m = /signal_confirm=([A-Za-z0-9._-]+)/.exec(msg.text);
  assert.ok(m, 'the confirmation mail carries no link');
  return m[1];
};

// ── defaults and the member's own switches ─────────────────────────────────

test('no row is today\'s behaviour: every source on Telegram, email off', async () => {
  const a = await member();
  const r = await view(a);
  assert.equal(r.status, 200);
  assert.deepEqual(r.json.sources.map((s) => s.id), registry.ids());
  for (const s of r.json.sources) {
    assert.equal(s.telegram, true, s.id);
    assert.equal(s.email, false, s.id);
    assert.equal(s.label, registry.get(s.id).label);
    assert.equal(s.paper, registry.get(s.id).paper);
  }
  assert.equal(r.json.email.state, 'none');
  const [rows] = await pool.execute('SELECT source, telegram, email, email_since FROM signal_prefs WHERE user_id = ?', [a.id]);
  assert.equal(rows.length, 0, 'reading the defaults wrote rows');
});

test('a member switches one source off on Telegram, and only that source, and only theirs', async () => {
  const a = await member();
  const b = await member();
  const off = await call('PUT', '/api/signal-prefs', { bearer: a.token, body: { source: 'v21', telegram: false } });
  assert.equal(off.status, 200, JSON.stringify(off.json));
  let mine = bySource((await view(a)).json);
  assert.equal(mine.v21.telegram, false);
  assert.equal(mine.engine.telegram, true);
  const theirs = bySource((await view(b)).json);
  assert.equal(theirs.v21.telegram, true, 'another member\'s switch moved');
  const on = await call('PUT', '/api/signal-prefs', { bearer: a.token, body: { source: 'v21', telegram: true } });
  assert.equal(on.status, 200);
  mine = bySource((await view(a)).json);
  assert.equal(mine.v21.telegram, true);
});

test('a source the registry does not hold, or a switch that is not a boolean, is refused and writes nothing', async () => {
  const a = await member();
  for (const body of [
    { source: 'patterns', telegram: false },
    { source: '__proto__', telegram: false },
    { source: 'v21', telegram: 'false' },
    { source: 'v21', telegram: 0 },
    { source: 'v21' },
    { source: 'v21', telegram: false, sms: true },
    { telegram: false },
  ]) {
    const r = await call('PUT', '/api/signal-prefs', { bearer: a.token, body });
    assert.equal(r.status, 400, JSON.stringify(body));
  }
  const [rows] = await pool.execute('SELECT source, telegram, email, email_since FROM signal_prefs WHERE user_id = ?', [a.id]);
  assert.equal(rows.length, 0);
  assert.throws(() => SP.assertSource('patterns'), (e) => e.code === 'UNKNOWN_SOURCE');
  assert.doesNotThrow(() => SP.assertSource('engine'));
});

test('the member routes need a session', async () => {
  const a = await member();
  for (const [method, p, body] of [
    ['GET', '/api/signal-prefs'],
    ['PUT', '/api/signal-prefs', { source: 'v21', telegram: false }],
    ['POST', '/api/signal-prefs/email/resend', {}],
  ]) {
    assert.equal((await call(method, p, { body })).status, 401, `${method} ${p}`);
    assert.equal((await call(method, p, { body, bearer: 'not-a-token' })).status, 401, `${method} ${p}`);
  }
  assert.equal((await view(a)).status, 200);
});

test('an unreadable store is an error, never the defaults', async () => {
  const a = await member();
  const real = pool.execute;
  pool.execute = async function (sql, params) {
    if (/signal_prefs/i.test(sql)) throw new Error('store went away');
    return real.call(this, sql, params);
  };
  try {
    const r = await view(a);
    assert.equal(r.status, 503);
    assert.equal(r.json.error, 'signal_prefs_unreadable');
    assert.equal(r.json.sources, undefined, 'an unreadable read handed out sources');
    const bulk = await call('GET', '/api/bot/sync/signal-prefs', { secret: SECRET });
    assert.equal(bulk.status, 503);
    assert.equal(bulk.json.off, undefined);
  } finally {
    pool.execute = real;
  }
  assert.equal((await view(a)).status, 200);
});

// ── the bot's door ─────────────────────────────────────────────────────────

test('every bot door needs the bot secret', async () => {
  const doors = [
    ['GET', '/api/bot/sync/signal-prefs'],
    ['GET', '/api/bot/sync/signal-prefs?tg=1'],
    ['POST', '/api/bot/sync/signal-prefs', { tg: '1', source: 'v21', telegram: false }],
    ['POST', '/api/bot/sync/signal-event', { source: 'v21', key: 'k', title: 't', at: new Date().toISOString() }],
  ];
  for (const [method, p, body] of doors) {
    assert.equal((await call(method, p, { body })).status, 403, `${method} ${p} without a secret`);
    assert.equal((await call(method, p, { body, secret: 'x'.repeat(48) })).status, 403, `${method} ${p} wrong secret`);
  }
  assert.equal((await call('GET', '/api/bot/sync/signal-prefs', { secret: SECRET })).status, 200);
});

test('the bot reads who switched a source off, for linked accounts only', async () => {
  const linked = await member({ tg: 700001, linked: true });
  const unlinked = await member({ tg: 700002, linked: false });
  const untouched = await member({ tg: 700003, linked: true });
  for (const m of [linked, unlinked]) {
    assert.equal((await call('PUT', '/api/signal-prefs', { bearer: m.token, body: { source: 'engine', telegram: false } })).status, 200);
  }
  const r = await call('GET', '/api/bot/sync/signal-prefs', { secret: SECRET });
  assert.equal(r.status, 200);
  assert.deepEqual(Object.keys(r.json.off).sort(), [...registry.ids()].sort(), 'every source is answered, empty or not');
  assert.ok(r.json.off.engine.includes('700001'), 'a linked member\'s switch was not reported');
  assert.ok(!r.json.off.engine.includes('700002'), 'an unlinked chat was reported: its chat is not that account\'s');
  assert.ok(!r.json.off.engine.includes('700003'));
  assert.ok(!r.json.off.v21.includes('700001'), 'a switch reported under the wrong source');
  assert.ok(untouched);
});

test('the bot reads and flips one linked member\'s Telegram switch, and never their email', async () => {
  const m = await member({ tg: 710001, linked: true });
  const stranger = await member({ tg: 710002, linked: false });

  const none = await call('GET', `/api/bot/sync/signal-prefs?tg=${stranger.row.telegram_id}`, { secret: SECRET });
  assert.equal(none.status, 200);
  assert.deepEqual(none.json, { linked: false });

  const before = await call('GET', '/api/bot/sync/signal-prefs?tg=710001', { secret: SECRET });
  assert.equal(before.json.linked, true);
  assert.equal(bySource(before.json).v21.telegram, true);
  assert.equal(before.json.email.state, 'none');

  const flip = await call('POST', '/api/bot/sync/signal-prefs', { secret: SECRET, body: { tg: '710001', source: 'v21', telegram: false } });
  assert.equal(flip.status, 200, JSON.stringify(flip.json));
  assert.equal(bySource((await view(m)).json).v21.telegram, false, 'the website does not show the Telegram flip');

  const email = await call('POST', '/api/bot/sync/signal-prefs', { secret: SECRET, body: { tg: '710001', source: 'v21', email: true } });
  assert.equal(email.status, 400);
  const mixed = await call('POST', '/api/bot/sync/signal-prefs', { secret: SECRET, body: { tg: '710001', source: 'v21', telegram: true, email: true } });
  assert.equal(mixed.status, 400);
  assert.equal(bySource((await view(m)).json).v21.email, false);
  assert.equal(bySource((await view(m)).json).v21.telegram, false, 'a refused call moved the Telegram switch');

  const unlinked = await call('POST', '/api/bot/sync/signal-prefs', { secret: SECRET, body: { tg: '710002', source: 'v21', telegram: false } });
  assert.equal(unlinked.status, 404);
  assert.equal(bySource((await view(stranger)).json).v21.telegram, true);
  const unknown = await call('POST', '/api/bot/sync/signal-prefs', { secret: SECRET, body: { tg: '710001', source: 'nope', telegram: true } });
  assert.equal(unknown.status, 400);
});

test('the bot hands over a signal only while the flag is on, once per key, and only a title a mail may say', async () => {
  const at = new Date().toISOString();
  const post = (body) => call('POST', '/api/bot/sync/signal-event', { secret: SECRET, body });
  const stored = () => pool.signalEvents.length;

  await withFlag(undefined, async () => {
    const before = stored();
    const r = await post({ source: 'v21', key: 'off-1', title: 'v2.1 flip: BTC', at });
    assert.equal(r.status, 200);
    assert.deepEqual(r.json, { stored: false, reason: 'signal_email_off' });
    assert.equal(stored(), before, 'an event was stored while the flag is off');
  });

  await withFlag('1', async () => {
    const before = stored();
    const ok = await post({ source: 'engine', key: 'ev-1', title: 'Signal: BTC/USDT', at });
    assert.equal(ok.status, 200, JSON.stringify(ok.json));
    assert.equal(ok.json.stored, true);
    assert.equal(stored(), before + 1);
    const again = await post({ source: 'engine', key: 'ev-1', title: 'Signal: BTC/USDT', at });
    assert.equal(again.status, 200);
    assert.deepEqual(again.json, { stored: false, duplicate: true });
    // The same key under another source is another event.
    assert.equal((await post({ source: 'v21', key: 'ev-1', title: 'v2.1 flip: BTC', at })).json.stored, true);
    assert.equal(stored(), before + 2);

    const future = new Date(Date.now() + 10 * 60000).toISOString();
    for (const [body, why] of [
      [{ source: 'engine', key: 'b1', title: 'Signal: BTC at $97,000', at }, 'title_not_mailable'],
      [{ source: 'engine', key: 'b2', title: 'Signal: BTC take-profit near', at }, 'title_not_mailable'],
      [{ source: 'engine', key: 'b3', title: 'A safe entry', at }, 'title_not_mailable'],
      [{ source: 'engine', key: 'b4', title: 'Signal: BTC\nBcc: x@example.com', at }, 'title_not_mailable'],
      [{ source: 'engine', key: 'b5', title: 'x'.repeat(201), at }, 'title_not_mailable'],
      [{ source: 'patterns', key: 'b6', title: 'Signal: BTC', at }, 'unknown_source'],
      [{ source: 'engine', key: 'b7', title: 'Signal: BTC', at, body: 'the alert body' }, 'not_an_event'],
      [{ source: 'engine', key: '', title: 'Signal: BTC', at }, 'bad_key'],
      [{ source: 'engine', key: 'b9', title: 'Signal: BTC', at: future }, 'bad_time'],
      [{ source: 'engine', key: 'b10', title: 'Signal: BTC', at: 'yesterday' }, 'bad_time'],
    ]) {
      const r = await post(body);
      assert.equal(r.status, 400, JSON.stringify(body));
      assert.equal(r.json.error, why, JSON.stringify(body));
    }
    assert.equal(stored(), before + 2, 'a refused event was stored');
  });
});

// ── email: double opt-in ───────────────────────────────────────────────────

test('while SIGNAL_EMAIL_ENABLED is off, email cannot be switched on, except as an admin preview', async () => {
  const a = await member();
  const admin = await member({ plan: 'admin' });
  for (const value of [undefined, '', '0', 'false', 'yes', 'on']) {
    await withFlag(value, async () => {
      const from = sent.length;
      const r = await call('PUT', '/api/signal-prefs', { bearer: a.token, body: { source: 'v21', email: true } });
      assert.equal(r.status, 409, JSON.stringify(value));
      assert.equal(r.json.error, 'signal_email_off');
      assert.equal(sent.length, from, 'a confirmation went out while the flag is off');
      const v = (await view(a)).json;
      assert.equal(v.email.available, false);
      assert.equal(v.email.reason, 'off');
    });
  }
  assert.equal(bySource((await view(a)).json).v21.email, false);
  await withFlag(undefined, async () => {
    const r = await call('PUT', '/api/signal-prefs', { bearer: admin.token, body: { source: 'v21', email: true } });
    assert.equal(r.status, 200, JSON.stringify(r.json));
    assert.equal((await view(admin)).json.preview, true);
  });
});

test('email needs a real, verified address that has not opted out of mail', async () => {
  await withFlag('1', async () => {
    const unverified = await member({ verified: false });
    const synthetic = await member({ email: `telegram-${n + 1}@telegram.runeclaw.local` });
    const optedOut = await member();
    optedOut.row.email_opted_out_at = new Date();
    for (const [m, why] of [[unverified, 'email_unverified'], [synthetic, 'email_undeliverable'], [optedOut, 'email_opted_out']]) {
      const from = sent.length;
      const r = await call('PUT', '/api/signal-prefs', { bearer: m.token, body: { source: 'v21', email: true } });
      assert.equal(r.status, 409, why);
      assert.equal(r.json.error, why);
      assert.equal(sent.length, from, `${why}: a confirmation was sent`);
      assert.equal(bySource((await view(m)).json).v21.email, false, why);
    }
    const ok = await member();
    assert.equal((await call('PUT', '/api/signal-prefs', { bearer: ok.token, body: { source: 'v21', email: true } })).status, 200);
  });
});

test('turning email on sends ONE confirmation to the account address, and only its hash is kept', async () => {
  await withFlag('true', async () => {
    const a = await member();
    const from = sent.length;
    const r = await call('PUT', '/api/signal-prefs', { bearer: a.token, body: { source: 'v21', email: true } });
    assert.equal(r.status, 200, JSON.stringify(r.json));
    assert.equal(r.json.confirmation, 'sent');
    const mails = sent.slice(from);
    assert.equal(mails.length, 1);
    assert.equal(mails[0].to, a.email);
    // A notice on the signal list, not a security mail: it honours the
    // account's opt-out, and its one-click switches signal email off.
    assert.match(mails[0].listUnsubscribe, /^https:\/\/app\.test\/api\/email-preferences\/signals\/unsubscribe\?token=/);
    assert.match(mails[0].text, /48 hours/);
    const token = confirmLink(mails[0]);
    assert.ok(mails[0].text.includes(`https://app.test/email-preferences?signal_confirm=${token}`));

    const row = pool.signalOptin[String(a.id)];
    assert.equal(row.token_hash, crypto.createHash('sha256').update(token).digest('hex'));
    assert.ok(!JSON.stringify(pool.signalOptin).includes(token), 'the token itself is stored');

    // A second source, and the same one again: no second mail while one waits.
    await call('PUT', '/api/signal-prefs', { bearer: a.token, body: { source: 'engine', email: true } });
    await call('PUT', '/api/signal-prefs', { bearer: a.token, body: { source: 'v21', email: true } });
    assert.equal(sent.length, from + 1, 'a waiting confirmation was sent again');
    const v = (await view(a)).json;
    assert.equal(v.email.state, 'waiting');
    assert.equal(bySource(v).v21.email, true);
    assert.equal(bySource(v).engine.email, true);
  });
});

test('confirming is a POST; a GET changes nothing; a link works once, for 48 hours, for one address', async () => {
  await withFlag('1', async () => {
    const a = await member();
    const from = sent.length;
    await call('PUT', '/api/signal-prefs', { bearer: a.token, body: { source: 'v21', email: true } });
    const token = confirmLink(sent[from]);

    const peek = await call('GET', `/api/email-preferences/signals/confirm?token=${token}`);
    assert.notEqual(peek.status, 200);
    const state = await call('GET', `/api/email-preferences/signals?confirm=${encodeURIComponent(token)}`);
    assert.equal(state.status, 200);
    assert.equal(state.json.state, 'waiting');
    assert.equal((await view(a)).json.email.state, 'waiting', 'a GET confirmed the address');

    const forged = token.slice(0, -1) + (token.endsWith('A') ? 'B' : 'A');
    assert.equal((await call('POST', '/api/email-preferences/signals/confirm', { body: { token: forged } })).status, 400);
    assert.equal((await view(a)).json.email.state, 'waiting');

    const ok = await call('POST', '/api/email-preferences/signals/confirm', { body: { token } });
    assert.equal(ok.status, 200, JSON.stringify(ok.json));
    assert.equal((await view(a)).json.email.state, 'confirmed');
    assert.equal(pool.signalOptin[String(a.id)].token_hash, null, 'a used token still verifies');
    assert.equal((await call('POST', '/api/email-preferences/signals/confirm', { body: { token } })).status, 400);

    // 48 hours: a link one minute inside works, one minute past does not.
    for (const [ageMin, want] of [[48 * 60 - 1, 200], [48 * 60 + 1, 400]]) {
      const b = await member();
      const f = sent.length;
      await call('PUT', '/api/signal-prefs', { bearer: b.token, body: { source: 'engine', email: true } });
      const t = confirmLink(sent[f]);
      pool.signalOptin[String(b.id)].requested_at = new Date(Date.now() - ageMin * 60000);
      const r = await call('POST', '/api/email-preferences/signals/confirm', { body: { token: t } });
      assert.equal(r.status, want, `${ageMin} minutes`);
      assert.equal((await view(b)).json.email.state, want === 200 ? 'confirmed' : 'expired');
    }
  });
});

test('a changed account address is not confirmed, and an old link cannot confirm it', async () => {
  await withFlag('1', async () => {
    const a = await member();
    const f = sent.length;
    await call('PUT', '/api/signal-prefs', { bearer: a.token, body: { source: 'v21', email: true } });
    await call('POST', '/api/email-preferences/signals/confirm', { body: { token: confirmLink(sent[f]) } });
    assert.equal((await view(a)).json.email.state, 'confirmed');
    a.row.email = `moved${a.id}@example.com`;
    assert.equal((await view(a)).json.email.state, 'none');

    const b = await member();
    const g = sent.length;
    await call('PUT', '/api/signal-prefs', { bearer: b.token, body: { source: 'v21', email: true } });
    const t = confirmLink(sent[g]);
    b.row.email = `moved${b.id}@example.com`;
    assert.equal((await call('POST', '/api/email-preferences/signals/confirm', { body: { token: t } })).status, 400);
    assert.notEqual((await view(b)).json.email.state, 'confirmed');
  });
});

test('resend replaces the waiting link, and is refused once confirmed', async () => {
  await withFlag('1', async () => {
    const a = await member();
    const f = sent.length;
    await call('PUT', '/api/signal-prefs', { bearer: a.token, body: { source: 'v21', email: true } });
    const first = confirmLink(sent[f]);
    const r = await call('POST', '/api/signal-prefs/email/resend', { bearer: a.token, body: {} });
    assert.equal(r.status, 200, JSON.stringify(r.json));
    assert.equal(sent.length, f + 2);
    const second = confirmLink(sent[f + 1]);
    assert.notEqual(first, second);
    assert.equal((await call('POST', '/api/email-preferences/signals/confirm', { body: { token: first } })).status, 400, 'the replaced link still works');
    assert.equal((await call('POST', '/api/email-preferences/signals/confirm', { body: { token: second } })).status, 200);
    const again = await call('POST', '/api/signal-prefs/email/resend', { bearer: a.token, body: {} });
    assert.equal(again.status, 409);
    assert.equal(sent.length, f + 2);
  });
});

test('a member may ask for five new links an hour, and the sixth is refused unsent', async () => {
  await withFlag('1', async () => {
    const a = await member();
    await call('PUT', '/api/signal-prefs', { bearer: a.token, body: { source: 'v21', email: true } });
    const f = sent.length;
    for (let i = 0; i < 5; i += 1) {
      const r = await call('POST', '/api/signal-prefs/email/resend', { bearer: a.token, body: {} });
      assert.equal(r.status, 200, `resend ${i + 1}: ${JSON.stringify(r.json)}`);
    }
    assert.equal(sent.length, f + 5);
    const sixth = await call('POST', '/api/signal-prefs/email/resend', { bearer: a.token, body: {} });
    assert.equal(sixth.status, 429);
    assert.equal(sent.length, f + 5, 'a refused resend sent a mail');
    // The limit is the member's own: another member still gets a link.
    const b = await member();
    await call('PUT', '/api/signal-prefs', { bearer: b.token, body: { source: 'v21', email: true } });
    assert.equal((await call('POST', '/api/signal-prefs/email/resend', { bearer: b.token, body: {} })).status, 200);
  });
});

test('erasing an account takes its signal settings with it', async () => {
  const erasure = require('../lib/account_erasure');
  for (const t of ['signal_prefs', 'signal_email_optin', 'signal_email_deliveries']) {
    assert.ok(erasure.USER_SCOPED_TABLES.includes(t), t);
  }
  await withFlag('1', async () => {
    const a = await member();
    const keep = await member();
    for (const m of [a, keep]) {
      await call('PUT', '/api/signal-prefs', { bearer: m.token, body: { source: 'v21', email: true } });
    }
    for (const step of erasure.erasurePlan(a.id, { addresses: [] })) {
      if (step.table.startsWith('signal_')) await pool.execute(step.sql, step.params);
    }
    const [mine] = await pool.execute('SELECT source, telegram, email, email_since FROM signal_prefs WHERE user_id = ?', [a.id]);
    const [theirs] = await pool.execute('SELECT source, telegram, email, email_since FROM signal_prefs WHERE user_id = ?', [keep.id]);
    assert.equal(mine.length, 0);
    assert.equal(theirs.length, 1);
    assert.equal(pool.signalOptin[String(a.id)], undefined);
    assert.ok(pool.signalOptin[String(keep.id)]);
  });
});

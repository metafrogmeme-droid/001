'use strict';
/**
 * The Account view's Signals panel (public/js/signal-prefs.js): which signal
 * sources reach a member on Telegram and by email.
 *
 * Driven, not scanned. The module is pure (model, markup, the sentence after a
 * tap) plus one listener on its own host, so each piece runs here under Node:
 *
 *   - model() reads GET /api/signal-prefs or throws. A reply it cannot read is
 *     an error for the panel to paint, never "Telegram on, email off".
 *   - html() draws each state the route can answer, in both arms: a switch
 *     that is on and one that is off, email available and refused for each
 *     reason, every confirmation state, linked and not, preview and not.
 *   - Switching email OFF is never gated, so a source whose email is on keeps
 *     its Off switch even when email can no longer be switched on.
 *   - answer() picks the sentence after a tap from the status and the code,
 *     never from the server's own text.
 *   - mount() sends exactly the change the tapped switch names, then redraws.
 *
 * The browser half (the panel mounted by dashboard.js, in Chromium) is in
 * the_account_settings_live_in_the_dashboard.smoke.test.js.
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const SP = require('../public/js/signal-prefs.js');
const i18n = require('../public/js/i18n');

function reply(over) {
  return Object.assign({
    sources: [
      { id: 'v21', label: 'v2.1 flips', paper: false, telegram: true, email: false },
      { id: 'engine', label: 'Engine signals', paper: false, telegram: false, email: true },
    ],
    email: { state: 'confirmed', available: true },
    telegram_linked: true,
    preview: false,
  }, over || {});
}

const T = (k, en) => en;
const draw = (over) => SP.html(SP.model(reply(over)), T);
const button = (markup, source, channel, on) => markup.includes(
  `data-sp-act="set" data-sp-source="${source}" data-sp-channel="${channel}" data-sp-on="${on}"`);

test('model reads what the route answers', () => {
  const m = SP.model(reply());
  assert.deepStrictEqual(m.sources.map((s) => [s.id, s.telegram, s.email]),
    [['v21', true, false], ['engine', false, true]]);
  assert.strictEqual(m.email.state, 'confirmed');
  assert.strictEqual(m.email.available, true);
  assert.strictEqual(m.email.reason, null);
  assert.strictEqual(m.linked, true);
  assert.strictEqual(m.preview, false);
  assert.strictEqual(m.anyEmail, true);
  const off = SP.model(reply({ email: { state: 'none', available: false, reason: 'off' } }));
  assert.strictEqual(off.email.reason, 'off');
  const none = SP.model(reply({ sources: [{ id: 'v21', label: 'v2.1 flips', paper: true, telegram: true, email: false }] }));
  assert.strictEqual(none.anyEmail, false);
  assert.strictEqual(none.sources[0].paper, true);
});

test('model refuses a reply it cannot read, rather than reading it as off', () => {
  const bad = [
    null, undefined, 'x', [], {},
    reply({ sources: null }),
    reply({ sources: [{ id: 'v21', label: 'v2.1 flips', paper: false, telegram: 1, email: false }] }),
    reply({ sources: [{ id: 'v21', label: 'v2.1 flips', paper: false, email: false }] }),
    reply({ sources: [{ id: 'v21', label: 'v2.1 flips', paper: false, telegram: true, email: null }] }),
    reply({ sources: [{ label: 'no id', paper: false, telegram: true, email: false }] }),
    reply({ email: null }),
    reply({ email: { state: 'maybe', available: true } }),
    reply({ email: { state: 'none' } }),
    reply({ telegram_linked: undefined }),
    reply({ telegram_linked: 'yes' }),
  ];
  for (const b of bad) {
    assert.throws(() => SP.model(b), /signal_prefs_unreadable/, `read ${JSON.stringify(b)}`);
  }
  assert.doesNotThrow(() => SP.model(reply()));
});

test('each switch shows its state and flips to the other one', () => {
  const h = draw();
  // v21: Telegram on → its switch turns it off; email off → turns it on.
  assert.ok(button(h, 'v21', 'telegram', '0'), 'Telegram on offers Off');
  assert.ok(button(h, 'v21', 'email', '1'), 'email off offers On');
  // engine: the other way round.
  assert.ok(button(h, 'engine', 'telegram', '1'), 'Telegram off offers On');
  assert.ok(button(h, 'engine', 'email', '0'), 'email on offers Off');
  assert.ok(!button(h, 'v21', 'telegram', '1') && !button(h, 'engine', 'email', '1'),
    'no switch offers the state it already has');
  assert.match(h, /aria-pressed="true"[^>]*data-sp-source="v21" data-sp-channel="telegram"|data-sp-source="v21" data-sp-channel="telegram"[^>]*aria-pressed="true"/);
  assert.ok(h.includes('v2.1 flips') && h.includes('Engine signals'));
});

test('a paper source says so, and a live one does not', () => {
  const paper = draw({ sources: [{ id: 'v21', label: 'v2.1 flips', paper: true, telegram: true, email: false }] });
  assert.match(paper, /data-i18n="asig\.paper"/);
  assert.doesNotMatch(draw(), /data-i18n="asig\.paper"/);
});

test('email that cannot be switched on offers no On switch, and still offers Off', () => {
  const reasons = {
    off: 'asig.r_off',
    mail_not_configured: 'asig.r_mail',
    no_unsubscribe_key: 'asig.r_mail',
    email_undeliverable: 'asig.r_undeliverable',
    email_unverified: 'asig.r_unverified',
    email_opted_out: 'asig.r_opted_out',
    something_new: 'asig.r_other',
  };
  for (const [reason, key] of Object.entries(reasons)) {
    const h = draw({ email: { state: 'none', available: false, reason } });
    assert.ok(!button(h, 'v21', 'email', '1'), `${reason}: no On switch for email`);
    assert.ok(button(h, 'engine', 'email', '0'), `${reason}: a source with email on can still switch it off`);
    assert.ok(h.includes(`data-i18n="${key}"`), `${reason}: says why (${key})`);
    assert.ok(button(h, 'v21', 'telegram', '0'), `${reason}: Telegram switches are untouched`);
  }
  const ok = draw();
  for (const key of new Set(Object.values(reasons))) {
    assert.ok(!ok.includes(`data-i18n="${key}"`), `available email names no refusal (${key})`);
  }
});

test('the confirmation state is said, with a new link only where one helps', () => {
  const on = (state) => draw({ email: { state, available: true } });
  const resend = (h) => h.includes('data-sp-act="resend"');
  assert.ok(on('waiting').includes('data-i18n="asig.e_waiting"') && resend(on('waiting')));
  assert.ok(on('expired').includes('data-i18n="asig.e_expired"') && resend(on('expired')));
  assert.ok(on('none').includes('data-i18n="asig.e_none"') && resend(on('none')));
  assert.ok(on('confirmed').includes('data-i18n="asig.e_confirmed"') && !resend(on('confirmed')));
  // Nobody asked for email: no confirmation talk and no link to send.
  const quiet = draw({
    sources: [{ id: 'v21', label: 'v2.1 flips', paper: false, telegram: true, email: false }],
    email: { state: 'none', available: true },
  });
  assert.ok(!resend(quiet), 'no new link while no source has email on');
  assert.doesNotMatch(quiet, /data-i18n="asig\.e_/);
  // A link cannot be sent while email cannot be switched on.
  assert.ok(!resend(draw({ email: { state: 'waiting', available: false, reason: 'email_unverified' } })));
});

test('an unlinked Telegram is said, and a linked one is not', () => {
  const un = draw({ telegram_linked: false });
  assert.match(un, /data-i18n="asig\.unlinked"/);
  assert.match(un, /href="#account\/atg"/);
  assert.doesNotMatch(draw(), /data-i18n="asig\.unlinked"/);
});

test('an admin preview is labelled, and the public setting is not', () => {
  assert.match(draw({ preview: true }), /data-i18n="asig\.preview"/);
  assert.doesNotMatch(draw(), /data-i18n="asig\.preview"/);
});

test('a label is escaped, and every word is asked of T with a re-translation hook', () => {
  const h = draw({ sources: [{ id: 'v21', label: '<img src=x onerror=1>', paper: false, telegram: true, email: false }] });
  assert.ok(!h.includes('<img'), 'a label is text, not markup');
  assert.ok(h.includes('&lt;img'));
  const marked = SP.html(SP.model(reply({ telegram_linked: false, preview: true })), (k) => `[[${k}]]`);
  for (const k of ['asig.intro', 'asig.col_source', 'asig.col_tg', 'asig.col_email', 'asig.unlinked', 'asig.preview', 'asig.nothing_placed']) {
    assert.ok(marked.includes(`[[${k}]]`), `${k} is asked of T`);
    assert.ok(marked.includes(`data-i18n="${k}"`), `${k} has a data-i18n hook`);
  }
});

test('every word the panel says is in the dictionary, in every language', () => {
  const codes = i18n.LANGS.map((l) => l.code);
  const keys = Object.keys(SP.WORDS);
  assert.ok(keys.length >= 20, `the panel's words are one table (${keys.length})`);
  for (const k of keys) {
    const e = i18n.STRINGS[k];
    assert.ok(e, `${k} is missing from the dictionary`);
    assert.strictEqual(e.en, SP.WORDS[k], `${k}: the English is one reading`);
    for (const c of codes) assert.ok(e[c], `${k} is missing ${c}`);
  }
});

test('the words never call anything safe, a scam, a profit or an order placed for you', () => {
  for (const [k, en] of Object.entries(SP.WORDS)) {
    assert.doesNotMatch(en, /\bsafe\b|\bscam\b|\bprofit|\$\d|guarantee/i, `${k}: ${en}`);
  }
  assert.match(SP.WORDS['asig.nothing_placed'], /Nothing is placed for you/);
});

test('the sentence after a tap comes from the status and the code', () => {
  const ok = (data) => ({ status: 200, ok: true, data });
  const no = (status, error) => ({ status, ok: false, data: error ? { error } : null });
  const say = (kind, r) => SP.answer(kind, r, T);
  assert.strictEqual(say('set', ok({ source: {}, confirmation: 'sent' })), SP.WORDS['asig.sent']);
  assert.strictEqual(say('set', ok({ source: {}, confirmation: 'not_sent' })), SP.WORDS['asig.not_sent']);
  assert.strictEqual(say('set', ok({ source: {}, confirmation: 'waiting' })), SP.WORDS['asig.saved']);
  assert.strictEqual(say('set', ok({ source: {} })), SP.WORDS['asig.saved']);
  assert.strictEqual(say('resend', ok({ confirmation: 'sent' })), SP.WORDS['asig.link_sent']);
  assert.strictEqual(say('resend', ok({ confirmation: 'not_sent' })), SP.WORDS['asig.link_not_sent']);
  assert.strictEqual(say('set', no(409, 'signal_email_off')), SP.WORDS['asig.r_off']);
  assert.strictEqual(say('set', no(409, 'email_unverified')), SP.WORDS['asig.r_unverified']);
  assert.strictEqual(say('set', no(409, 'email_opted_out')), SP.WORDS['asig.r_opted_out']);
  assert.strictEqual(say('resend', no(409, 'already_confirmed')), SP.WORDS['asig.e_confirmed']);
  assert.strictEqual(say('resend', no(429, 'Too many confirmation emails asked for.')), SP.WORDS['asig.too_many']);
  assert.strictEqual(say('set', no(400, 'unknown_source')), SP.WORDS['asig.not_saved']);
  assert.strictEqual(say('set', no(409, 'something_new')), SP.WORDS['asig.not_saved']);
  // A server error can come after the write (the PUT reads the opt-in once it
  // has saved), so "nothing changed" would be a guess. Neither is said.
  assert.strictEqual(say('set', no(503, 'signal_prefs_unreadable')), SP.WORDS['asig.unsure']);
  assert.strictEqual(say('resend', no(500)), SP.WORDS['asig.unsure']);
  // No answer, or an answer that did not parse: whether it was saved is unknown.
  assert.strictEqual(say('set', no(0)), SP.WORDS['asig.unsure']);
  assert.strictEqual(say('set', { status: 200, ok: true, data: null }), SP.WORDS['asig.unsure']);
  // The server's own words never reach the page.
  assert.ok(!Object.values(SP.WORDS).some((w) => /Too many confirmation emails asked for/.test(w)));
});

// A host with one listener, and switches that answer closest()/getAttribute().
function fakeHost() {
  const listeners = [];
  const msg = { textContent: '' };
  const host = {
    addEventListener: (type, fn) => listeners.push({ type, fn }),
    contains: (el) => el && el.inside === true,
    querySelector: (sel) => (sel === '[data-sp-msg]' ? msg : null),
  };
  const el = (attrs, inside = true) => {
    const node = {
      inside, disabled: false,
      getAttribute: (n) => (n in attrs ? attrs[n] : null),
      closest: (sel) => (sel === '[data-sp-act]' && 'data-sp-act' in attrs ? node : null),
    };
    return node;
  };
  const click = async (target) => {
    const out = [];
    for (const l of listeners) if (l.type === 'click') out.push(l.fn({ target }));
    await Promise.all(out);
  };
  return { host, el, click, msg, listeners };
}

function fakeFetch(answers) {
  const calls = [];
  const fetch = async (url, init) => {
    calls.push({ url, method: init.method, body: init.body ? JSON.parse(init.body) : null, headers: init.headers, credentials: init.credentials });
    const a = answers[`${init.method} ${url}`] || { status: 200, body: {} };
    return { status: a.status || 200, ok: (a.status || 200) < 400, json: async () => a.body };
  };
  return { fetch, calls };
}

test('a tap sends exactly the change its switch names, then redraws and says what happened', async () => {
  const f = fakeHost();
  const net = fakeFetch({ 'PUT /api/signal-prefs': { body: { source: { id: 'v21', telegram: false, email: false } } } });
  let redraws = 0;
  const m = SP.mount(f.host, { fetch: net.fetch, T, authHeaders: () => ({ Authorization: 'Bearer t' }), redraw: () => { redraws += 1; } });
  assert.deepStrictEqual(Object.keys(m.actions).sort(), ['resend', 'set']);
  await f.click(f.el({ 'data-sp-act': 'set', 'data-sp-source': 'v21', 'data-sp-channel': 'telegram', 'data-sp-on': '0' }));
  assert.strictEqual(net.calls.length, 1);
  const c = net.calls[0];
  assert.strictEqual(c.url, '/api/signal-prefs');
  assert.strictEqual(c.method, 'PUT');
  assert.deepStrictEqual(c.body, { source: 'v21', telegram: false });
  assert.strictEqual(c.credentials, 'same-origin');
  assert.strictEqual(c.headers.Authorization, 'Bearer t');
  assert.strictEqual(redraws, 1, 'the panel redraws from the store after a tap');
  assert.strictEqual(f.msg.textContent, SP.WORDS['asig.saved']);

  await f.click(f.el({ 'data-sp-act': 'set', 'data-sp-source': 'engine', 'data-sp-channel': 'email', 'data-sp-on': '1' }));
  assert.deepStrictEqual(net.calls[1].body, { source: 'engine', email: true });
});

test('a refused tap redraws too, and says the refusal in the panel\'s own words', async () => {
  const f = fakeHost();
  const net = fakeFetch({ 'PUT /api/signal-prefs': { status: 409, body: { error: 'email_unverified' } } });
  let redraws = 0;
  SP.mount(f.host, { fetch: net.fetch, T, redraw: () => { redraws += 1; } });
  await f.click(f.el({ 'data-sp-act': 'set', 'data-sp-source': 'v21', 'data-sp-channel': 'email', 'data-sp-on': '1' }));
  assert.strictEqual(redraws, 1);
  assert.strictEqual(f.msg.textContent, SP.WORDS['asig.r_unverified']);
});

test('a resend posts to its own door, and nothing else reaches the network', async () => {
  const f = fakeHost();
  const net = fakeFetch({ 'POST /api/signal-prefs/email/resend': { body: { confirmation: 'sent' } } });
  SP.mount(f.host, { fetch: net.fetch, T, redraw: () => {} });
  await f.click(f.el({ 'data-sp-act': 'resend' }));
  assert.deepStrictEqual(net.calls.map((c) => [c.method, c.url, c.body]),
    [['POST', '/api/signal-prefs/email/resend', null]]);
  assert.strictEqual(f.msg.textContent, SP.WORDS['asig.link_sent']);
  // An unknown action, a switch with a bad channel or state, a click outside
  // the panel and a click on nothing reach nothing.
  await f.click(f.el({ 'data-sp-act': 'constructor' }));
  await f.click(f.el({ 'data-sp-act': 'set', 'data-sp-source': 'v21', 'data-sp-channel': 'sms', 'data-sp-on': '1' }));
  await f.click(f.el({ 'data-sp-act': 'set', 'data-sp-source': 'v21', 'data-sp-channel': 'email', 'data-sp-on': 'yes' }));
  await f.click(f.el({ 'data-sp-act': 'resend' }, false));
  await f.click(f.el({}));
  assert.strictEqual(net.calls.length, 1);
});

test('the panel binds no inline handler and is loaded before the dashboard bundle', () => {
  const src = fs.readFileSync(path.join(__dirname, '..', 'public', 'js', 'signal-prefs.js'), 'utf8');
  assert.doesNotMatch(src, /\son[a-z]+=/i, 'no inline event handler in the markup');
  const dash = fs.readFileSync(path.join(__dirname, '..', 'public', 'dashboard.html'), 'utf8');
  const mod = dash.indexOf('<script src="/js/signal-prefs.js?v=');
  const bundle = dash.indexOf('<script src="/js/dashboard.js?v=');
  assert.ok(mod > 0 && bundle > mod, 'dashboard.html loads js/signal-prefs.js before dashboard.js');
  const js = fs.readFileSync(path.join(__dirname, '..', 'public', 'js', 'dashboard.js'), 'utf8');
  assert.match(js, /<section class="panel" id="p-asig">[\s\S]{0,400}data-i18n="dp\.asig"/);
  assert.match(js, /self\.SignalPrefs\.mount\(/);
  assert.ok(i18n.STRINGS['dp.asig'], 'the panel title is in the dictionary');
});

'use strict';
/**
 * Password, two-factor sign-in, linked sign-ins and account deletion moved
 * from the public homepage to the dashboard's Account view in the 9 December
 * 2026 redesign (js/account-security.js). Moving a door is how a door gets
 * lost, so this drives the real dashboard bundle in Chromium and asks the DOM,
 * in both arms, whether each one still works:
 *
 *   - an account with a password and 2FA on, whose seed is stored unencrypted,
 *     sees "Change password", the 2FA-on state with the at-rest warning, a
 *     Link button for each configured provider, and a delete form that asks
 *     for the password and the 2FA code; a delete the server refuses shows
 *     the SERVER'S text verbatim, and a delete without the typed DELETE never
 *     reaches the server;
 *   - an account with no password (signed in with a provider) sees "Set a
 *     password" with no current-password field, no Link section when no
 *     provider is configured, and a 2FA status it could not read is said,
 *     not painted as "off" with an enrol button;
 *   - an unread /me paints neither form.
 *
 * The homepage half (the card links here and carries none of the forms) is a
 * static check at the end. Needs a Chromium binary; where there is none the
 * browser tests SKIP and say so (a skip is not a pass).
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const express = require('express');

const PUBLIC = path.join(__dirname, '..', 'public');

function findChromium() {
  const cands = [process.env.RC_SMOKE_CHROMIUM, process.env.PLAYWRIGHT_CHROMIUM].filter(Boolean);
  const root = process.env.PLAYWRIGHT_BROWSERS_PATH || '/opt/pw-browsers';
  try {
    for (const d of fs.readdirSync(root)) {
      // chrome-linux on some Playwright builds, chrome-linux64 on others.
      if (/^chromium-\d+$/.test(d)) cands.push(path.join(root, d, 'chrome-linux', 'chrome'), path.join(root, d, 'chrome-linux64', 'chrome'));
    }
  } catch (e) { /* no browsers dir */ }
  return cands.find((p) => { try { return fs.statSync(p).isFile(); } catch (e) { return false; } }) || null;
}

let pw = null;
try { pw = require('playwright-core'); } catch (e) { pw = null; }
const CHROMIUM = findChromium();
const SKIP = !pw ? 'playwright-core is not installed' : !CHROMIUM ? 'no Chromium binary found (set PLAYWRIGHT_BROWSERS_PATH or RC_SMOKE_CHROMIUM)' : null;

const FIXTURES = require('./fixtures/dashboard_smoke_fixtures.js');
function fixtureFor(pathname) {
  for (const [prefix, body] of FIXTURES) if (pathname === prefix || pathname.startsWith(prefix + '/') || pathname.startsWith(prefix + '?')) return body;
  return { ok: true, data: {}, rows: [], items: [] };
}

async function serve() {
  const app = express();
  app.get('/dashboard', (req, res) => res.sendFile(path.join(PUBLIC, 'dashboard.html')));
  app.use(express.static(PUBLIC));
  const server = http.createServer(app);
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  return { server, base: `http://127.0.0.1:${server.address().port}` };
}

/**
 * Open /dashboard#account with these answers. `answers[pathname]` is
 * `{ status, body }` or a function of the request returning one; every
 * request to a stubbed path is recorded so a test can say what reached the
 * server and what did not.
 */
async function accountView(browser, base, answers) {
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  const seen = [];
  await ctx.addCookies([{ name: 'rc_auth', value: '1', url: base }]);
  await ctx.route('**/api/**', (route) => {
    const req = route.request();
    const u = new URL(req.url());
    let a = answers[u.pathname];
    if (a) {
      let body = null;
      try { body = req.postData() ? JSON.parse(req.postData()) : null; } catch (e) { body = req.postData(); }
      seen.push({ path: u.pathname, method: req.method(), body });
      if (typeof a === 'function') a = a(req.method(), body);
      return route.fulfill({ status: a.status || 200, contentType: 'application/json', body: JSON.stringify(a.body) });
    }
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(fixtureFor(u.pathname)) });
  });
  await ctx.route('**/api/stream*', (route) => route.fulfill({ status: 200, contentType: 'text/event-stream', body: ': ok\n\n' }));
  await ctx.route(/^https?:\/\/(?!127\.0\.0\.1)/, (route) => route.abort());
  const page = await ctx.newPage();
  await page.goto(`${base}/dashboard#account`, { waitUntil: 'load' });
  await page.waitForSelector('#c-asec > :not(.skel)', { timeout: 15000 });
  return { ctx, page, seen };
}

const visible = (page, sel) => page.$eval(sel, (el) => !el.closest('.hidden') && !el.hidden && el.offsetParent !== null).catch(() => false);
const text = (page, sel) => page.$eval(sel, (el) => el.textContent.trim()).catch(() => null);

test('an account with a password and 2FA keeps every setting in the dashboard', SKIP ? { skip: SKIP } : {}, async () => {
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  try {
    const refusal = 'The trading bot did not confirm the deletion. Nothing was deleted.';
    const { ctx, page, seen } = await accountView(browser, base, {
      '/api/auth/me': { body: { id: 7, email: 'member@example.com', plan: 'free', has_password: true, telegram_linked: true, email_verified: true } },
      '/api/auth/config': { body: { oauth_providers: ['discord'] } },
      '/api/auth/2fa/status': { body: { enabled: true, backup_codes_remaining: 3, encrypted_at_rest: false } },
      '/api/auth/change-password': { body: { ok: true } },
      '/api/auth/account': { status: 502, body: { error: refusal } },
    });
    try {
      await page.waitForSelector('#tfa-on:not(.hidden)', { timeout: 10000 });
      assert.strictEqual(await text(page, '#pw-title'), 'Change password');
      assert.ok(await visible(page, '#pw-current'), 'the current-password field is there');
      assert.match(await text(page, '#tfa-at-rest'), /stored unencrypted/, 'the at-rest warning shows for an unencrypted seed');
      assert.strictEqual(await text(page, '#tfa-backups'), '3 backup codes left.');
      assert.ok(await visible(page, '#link-social'), 'the Link section shows when a provider is configured');
      assert.strictEqual(await text(page, '#link-social-btns button'), 'Link Discord');

      // Password: a mismatch is caught here and never sent; a match is sent.
      await page.fill('#pw-current', 'old-password-1');
      await page.fill('#pw-new', 'new-password-12');
      await page.fill('#pw-new2', 'new-password-13');
      await page.click('[data-as-act="doChangePassword"]');
      assert.strictEqual(await text(page, '#pw-msg'), 'New passwords do not match.');
      assert.ok(!seen.some((r) => r.path === '/api/auth/change-password'), 'a mismatch is not sent');
      await page.fill('#pw-new2', 'new-password-12');
      await page.click('[data-as-act="doChangePassword"]');
      await page.waitForFunction(() => /Password updated/.test(document.getElementById('pw-msg').textContent));
      const pwReq = seen.find((r) => r.path === '/api/auth/change-password');
      assert.deepStrictEqual(pwReq.body, { current_password: 'old-password-1', new_password: 'new-password-12' });

      // Delete: the form asks for the password and the 2FA code.
      await page.click('#del-open');
      assert.ok(await visible(page, '#del-pw'), 'the delete form asks for the password');
      assert.ok(await visible(page, '#del-code'), 'the delete form asks for the 2FA code when 2FA is on');
      await page.fill('#del-pw', 'new-password-12');
      await page.fill('#del-code', '123456');
      await page.fill('#del-confirm', 'delete me');
      await page.click('[data-as-act="delGo"]');
      assert.strictEqual(await text(page, '#del-msg'), 'Type DELETE in the last box to confirm.');
      assert.ok(!seen.some((r) => r.path === '/api/auth/account'), 'no DELETE without the typed word');
      await page.fill('#del-confirm', 'DELETE');
      await page.click('[data-as-act="delGo"]');
      await page.waitForFunction((t) => document.getElementById('del-msg').textContent === t, refusal);
      const del = seen.find((r) => r.path === '/api/auth/account');
      assert.strictEqual(del.method, 'DELETE');
      assert.deepStrictEqual(del.body, { password: 'new-password-12', totp_code: '123456', confirm: 'DELETE' });
      assert.ok(await page.$('#p-asec'), 'a refused delete leaves the page standing');
    } finally {
      await ctx.close();
    }
  } finally {
    await browser.close();
    server.close();
  }
});

test('a provider-only account sets a password, and an unread 2FA status is said', SKIP ? { skip: SKIP } : {}, async () => {
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  try {
    const { ctx, page } = await accountView(browser, base, {
      '/api/auth/me': { body: { id: 8, email: 'x_8@x.runeclaw.local', plan: 'free', has_password: false, telegram_linked: false } },
      '/api/auth/config': { body: { oauth_providers: [] } },
      '/api/auth/2fa/status': { status: 503, body: { error: 'unavailable' } },
    });
    try {
      await page.waitForFunction(() => /unavailable/.test(document.getElementById('tfa-state').textContent));
      assert.strictEqual(await text(page, '#tfa-state'), '2FA status unavailable.');
      assert.ok(!(await visible(page, '#tfa-off')), 'an unread status shows no enrol button');
      assert.ok(!(await visible(page, '#tfa-on')), 'and no "enabled" state either');
      assert.strictEqual(await text(page, '#pw-title'), 'Set a password');
      assert.ok(!(await visible(page, '#pw-current')), 'no current password to ask for');
      assert.ok(!(await visible(page, '#link-social')), 'no Link section without a provider');
      await page.click('#del-open');
      assert.ok(!(await visible(page, '#del-pw')), 'a password-less account is not asked for one');
      assert.ok(!(await visible(page, '#del-code')), 'nor for a 2FA code it was not shown to have');
      assert.ok(await visible(page, '#del-confirm'), 'the typed DELETE is still asked');
    } finally {
      await ctx.close();
    }
  } finally {
    await browser.close();
    server.close();
  }
});

test('an unread account paints no settings form', SKIP ? { skip: SKIP } : {}, async () => {
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  try {
    const { ctx, page } = await accountView(browser, base, {
      '/api/auth/me': { status: 500, body: { error: 'down' } },
      '/api/auth/config': { body: { oauth_providers: ['discord'] } },
    });
    try {
      assert.match(await text(page, '#c-asec'), /could not be read/);
      assert.strictEqual(await page.$('#pw-box'), null, 'no password form over an unread account');
      assert.strictEqual(await page.$('#del-box'), null, 'no delete form over an unread account');
    } finally {
      await ctx.close();
    }
  } finally {
    await browser.close();
    server.close();
  }
});

test('the Signals panel draws the stored switches, sends a tap, and redraws from the store', SKIP ? { skip: SKIP } : {}, async () => {
  // js/signal-prefs.js, mounted as #p-asig. The stub keeps the switches in
  // `stored` and answers GET from it, so a redraw after the tap can only show
  // the new state if the panel read it back.
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  try {
    const stored = { v21: { telegram: true, email: false }, engine: { telegram: false, email: false } };
    const prefs = (method, body) => {
      if (method === 'PUT') {
        Object.assign(stored[body.source], body.telegram === undefined ? {} : { telegram: body.telegram });
        return { body: { source: { id: body.source, ...stored[body.source] } } };
      }
      return { body: {
        sources: [
          { id: 'v21', label: 'v2.1 flips', paper: false, ...stored.v21 },
          { id: 'engine', label: 'Engine signals', paper: false, ...stored.engine },
        ],
        email: { state: 'none', available: false, reason: 'off' },
        telegram_linked: true,
        preview: false,
      } };
    };
    const { ctx, page, seen } = await accountView(browser, base, {
      '/api/auth/me': { body: { id: 7, email: 'member@example.com', plan: 'free', has_password: true, telegram_linked: true, email_verified: true } },
      '/api/auth/config': { body: { oauth_providers: [] } },
      '/api/auth/2fa/status': { body: { enabled: false } },
      '/api/signal-prefs': prefs,
    });
    try {
      const tg = '#c-asig [data-sp-source="v21"][data-sp-channel="telegram"]';
      await page.waitForSelector(tg, { timeout: 10000 });
      assert.strictEqual(await page.$eval(tg, (el) => el.getAttribute('aria-pressed')), 'true');
      // A count, not a handle: a failed comparison of a handle has the
      // reporter serialise Playwright's client graph until memory runs out.
      assert.strictEqual(await page.$$eval('#c-asig [data-sp-channel="email"][data-sp-on="1"]', (els) => els.length), 0,
        'email that is not on yet offers no On switch');
      assert.match(await text(page, '#c-asig'), /Signal email is not on yet\./);
      await page.click(tg);
      await page.waitForFunction((sel) => {
        const el = document.querySelector(sel);
        return el && el.getAttribute('aria-pressed') === 'false';
      }, tg);
      const put = seen.find((r) => r.path === '/api/signal-prefs' && r.method === 'PUT');
      assert.deepStrictEqual(put.body, { source: 'v21', telegram: false });
      assert.strictEqual(await text(page, '#c-asig [data-sp-msg]'), 'Saved.');
    } finally {
      await ctx.close();
    }
  } finally {
    await browser.close();
    server.close();
  }
});

test('an unread Signals store is an error with Retry, never a row of switches', SKIP ? { skip: SKIP } : {}, async () => {
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  try {
    const { ctx, page } = await accountView(browser, base, {
      '/api/auth/me': { body: { id: 7, email: 'member@example.com', plan: 'free', has_password: true, telegram_linked: true } },
      '/api/auth/config': { body: { oauth_providers: [] } },
      '/api/auth/2fa/status': { body: { enabled: false } },
      '/api/signal-prefs': { status: 503, body: { error: 'signal_prefs_unreadable' } },
    });
    try {
      await page.waitForSelector('#c-asig .state-block', { timeout: 10000 });
      assert.strictEqual(await page.$$eval('#c-asig [data-sp-act]', (els) => els.length), 0, 'no switch drawn from a failed read');
      assert.ok(await page.$('#c-asig .state-block button'), 'a Retry is offered');
    } finally {
      await ctx.close();
    }
  } finally {
    await browser.close();
    server.close();
  }
});

test('the homepage card links to the dashboard settings and carries none of the forms', () => {
  const home = fs.readFileSync(path.join(PUBLIC, 'index.html'), 'utf8').replace(/<!--[\s\S]*?-->/g, '');
  assert.match(home, /<a [^>]*href="\/dashboard#account"[^>]*data-i18n="home\.acct_link"/, 'the card links to Account');
  for (const id of ['pw-box', 'tfa-box', 'del-box', 'link-social']) {
    assert.ok(!home.includes(`id="${id}"`), `the homepage no longer carries #${id}`);
  }
  const dash = fs.readFileSync(path.join(PUBLIC, 'dashboard.html'), 'utf8');
  const sec = dash.indexOf('/js/account-security.js');
  const bundle = dash.indexOf('/js/dashboard.js');
  assert.ok(sec > 0 && bundle > sec, 'the dashboard loads the settings module before its bundle');
});

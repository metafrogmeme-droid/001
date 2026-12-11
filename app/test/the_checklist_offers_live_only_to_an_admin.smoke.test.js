'use strict';
/**
 * Live trading is admin-only (since 8 December 2026). The Home "Getting
 * started" checklist used to walk every member to "Connect an exchange" and
 * "Go live", toward a live account the bot would not give them. This drives
 * the real dashboard bundle in Chromium and asks the DOM, in both arms:
 *
 *   - a member (`plan: 'free'` on /api/auth/me) sees no exchange or live
 *     step, and sees the line "Paper trading for everyone. Live trading is
 *     admin-only." That holds even when the operator approved the member
 *     before 8 December (`allowlisted: true` on /api/controls/status): an old
 *     approval does not make a member's confirms live;
 *   - an admin (`plan: 'admin'`) still sees both steps, and not that line,
 *     even with no allowlist entry;
 *   - the Telegram step's hint offers a member alerts and chat, and tells an
 *     admin that the exchange step needs Telegram first.
 *
 * A source scan cannot tell these apart: both arms' text is in the bundle.
 * Needs a Chromium binary; where there is none it SKIPS and says so (a skip
 * is not a pass).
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
      if (/^chromium-\d+$/.test(d)) cands.push(path.join(root, d, 'chrome-linux', 'chrome'));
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

const ADMIN_ONLY = 'Paper trading for everyone. Live trading is admin-only.';

async function serve() {
  const app = express();
  app.get('/dashboard', (req, res) => res.sendFile(path.join(PUBLIC, 'dashboard.html')));
  app.use(express.static(PUBLIC));
  const server = http.createServer(app);
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  return { server, base: `http://127.0.0.1:${server.address().port}` };
}

// One account, read by the checklist from its four real sources. The plan
// and the allowlist differ between the arms, crossed, so the checklist cannot
// pass by reading the allowlist. The email is NOT verified and the
// keys are NOT connected in either, so neither ladder is "all set" (which
// collapses to one line) and both render their steps.
async function checklistFor(browser, base, { plan, allowlisted }) {
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  try {
    await ctx.addCookies([{ name: 'rc_auth', value: '1', url: base }]);
    const me = { id: 7, email: 'member@example.com', plan, is_admin: plan === 'admin', tier: 'basic',
      telegram_linked: true, email_verified: false, wallet: null };
    const bodies = {
      '/api/auth/me': me,
      '/api/credentials/status': { connected: false, pending: null },
      '/api/controls/status': { live_enabled: false, allowlisted, paused: false },
    };
    await ctx.route('**/api/**', (route) => {
      const u = new URL(route.request().url());
      const body = Object.prototype.hasOwnProperty.call(bodies, u.pathname) ? bodies[u.pathname] : fixtureFor(u.pathname);
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
    });
    await ctx.route('**/api/stream*', (route) => route.fulfill({ status: 200, contentType: 'text/event-stream', body: ': ok\n\n' }));
    await ctx.route(/^https?:\/\/(?!127\.0\.0\.1)/, (route) => route.abort());
    const page = await ctx.newPage();
    await page.goto(`${base}/dashboard#home`, { waitUntil: 'load' });
    await page.waitForSelector('#c-next .checklist, #c-next .chk-done', { timeout: 15000 });
    return await page.$eval('#c-next', (el) => ({
      labels: [...el.querySelectorAll('.chk-label')].map((s) => s.textContent.trim()),
      hints: Object.fromEntries([...el.querySelectorAll('.chk-item')].map((li) => [
        (li.querySelector('.chk-label') || { textContent: '' }).textContent.trim(),
        (li.querySelector('.chk-hint') || { textContent: '' }).textContent.trim()])),
      adminOnly: (el.querySelector('[data-chk-admin-only]') || { textContent: '' }).textContent.trim(),
    }));
  } finally {
    await ctx.close();
  }
}

test('the checklist offers the exchange and live steps only to an admin', SKIP ? { skip: SKIP } : {}, async () => {
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  try {
    const member = await checklistFor(browser, base, { plan: 'free', allowlisted: true });
    assert.ok(member.labels.includes('Place a paper trade'), `a member still sees the paper step: ${JSON.stringify(member.labels)}`);
    assert.ok(!member.labels.includes('Connect an exchange'), `a member is not walked to an exchange: ${JSON.stringify(member.labels)}`);
    assert.ok(!member.labels.includes('Go live'), `a member is not walked to live: ${JSON.stringify(member.labels)}`);
    assert.strictEqual(member.adminOnly, ADMIN_ONLY, 'a member is told who trades live');
    assert.strictEqual(member.hints['Link Telegram'], 'Get trade alerts and chat with the agent on Telegram.',
      'a member\'s Telegram step offers alerts and chat, not an exchange connection');

    const admin = await checklistFor(browser, base, { plan: 'admin', allowlisted: false });
    assert.ok(admin.labels.includes('Connect an exchange'), `an admin keeps the exchange step: ${JSON.stringify(admin.labels)}`);
    assert.ok(admin.labels.includes('Go live'), `an admin keeps the live step: ${JSON.stringify(admin.labels)}`);
    assert.strictEqual(admin.adminOnly, '', 'an admin is not told it cannot trade live');
    assert.match(admin.hints['Link Telegram'], /unlock exchange connections/,
      'an admin is told Telegram comes before the exchange step');
  } finally {
    await browser.close();
    server.close();
  }
});

// The Account view, same two accounts: the profile's LIVE-CAPABLE chip, and
// which controls the live-controls panel offers. Telegram is linked in both,
// which is what used to earn every member the chip. A member is offered the
// controls that de-risk (pause, emergency stop) and none that steer live
// trading (the live toggle, the margin cap, the venue picker): the route
// refuses a member each of those, so offering one is inviting a refusal.
// `posted` records each body the panel's Apply sends to /api/controls.
async function accountFor(browser, base, { plan, allowlisted }, act = null) {
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  try {
    await ctx.addCookies([{ name: 'rc_auth', value: '1', url: base }]);
    const me = { id: 7, email: 'member@example.com', plan, is_admin: plan === 'admin', tier: 'basic',
      telegram_linked: true, email_verified: true, wallet: null };
    const bodies = {
      '/api/auth/me': me,
      '/api/credentials/status': { connected: false, pending: null },
      '/api/controls/status': { linked: true, live_enabled: false, allowlisted, paused: false, max_margin: null,
        venues: [], venues_pending: null, venues_mode: null, pending: false },
    };
    const posted = [];
    await ctx.route('**/api/**', (route) => {
      const u = new URL(route.request().url());
      if (route.request().method() === 'POST' && u.pathname === '/api/controls') {
        posted.push(route.request().postDataJSON());
        return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ ok: true }) });
      }
      const body = Object.prototype.hasOwnProperty.call(bodies, u.pathname) ? bodies[u.pathname] : fixtureFor(u.pathname);
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
    });
    await ctx.route('**/api/stream*', (route) => route.fulfill({ status: 200, contentType: 'text/event-stream', body: ': ok\n\n' }));
    await ctx.route(/^https?:\/\/(?!127\.0\.0\.1)/, (route) => route.abort());
    const page = await ctx.newPage();
    await page.goto(`${base}/dashboard#account`, { waitUntil: 'load' });
    await page.waitForSelector('#c-aprof .kv-row', { timeout: 15000 });
    await page.waitForSelector('#ctlPause', { timeout: 15000 });
    const seen = await page.evaluate(() => {
      const live = document.getElementById('ctlLive');
      const note = document.querySelector('#c-actl [data-ctl-admin-only]');
      return {
        profile: document.getElementById('c-aprof').textContent,
        // The admin's toggle caption, or the sentence a member reads in its place.
        toggle: (live ? live.closest('label') : note || { textContent: '' }).textContent.replace(/\s+/g, ' ').trim(),
        subtitle: (document.querySelector('.view-head .sub') || { textContent: '' }).textContent,
        offers: {
          live: !!live,
          margin: !!document.getElementById('ctlMargin'),
          venues: !!document.getElementById('venSave'),
          pause: !!document.getElementById('ctlPause'),
          stop: !!document.getElementById('ctlStop'),
        },
      };
    });
    if (act) {
      await act(page);
      await page.waitForFunction(() => /Queued|Failed|Blocked/.test(
        (document.getElementById('ctlMsg') || { textContent: '' }).textContent), null, { timeout: 15000 });
    }
    return { ...seen, posted };
  } finally {
    await ctx.close();
  }
}

test('the Account view claims live trading only for an admin', SKIP ? { skip: SKIP } : {}, async () => {
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  try {
    const member = await accountFor(browser, base, { plan: 'free', allowlisted: true });
    assert.ok(!member.profile.includes('LIVE-CAPABLE'), `a linked member is not called live-capable: ${member.profile}`);
    assert.ok(member.profile.includes('PAPER'), 'a member reads PAPER');
    assert.ok(member.toggle.includes(ADMIN_ONLY), `a member is told who trades live: ${member.toggle}`);
    assert.ok(!member.toggle.includes('operator approval'), `a member is not told an approval would make it live: ${member.toggle}`);
    assert.deepStrictEqual(member.offers, { live: false, margin: false, venues: false, pause: true, stop: true },
      'a member is offered the controls that de-risk and none that steer live trading');
    assert.strictEqual(member.subtitle, 'Profile, connections and trading controls', 'the Account view does not promise live-trading controls');

    const admin = await accountFor(browser, base, { plan: 'admin', allowlisted: false });
    assert.ok(admin.profile.includes('LIVE-CAPABLE'), `a linked admin is live-capable: ${admin.profile}`);
    assert.ok(admin.toggle.includes('operator approval'), `an admin's live toggle names its approval: ${admin.toggle}`);
    assert.ok(!admin.toggle.includes(ADMIN_ONLY), 'an admin is not told it cannot trade live');
    assert.deepStrictEqual(admin.offers, { live: true, margin: true, venues: true, pause: true, stop: true },
      'an admin is offered every live control');
  } finally {
    await browser.close();
    server.close();
  }
});

// What Apply SENDS, not only what the panel shows: a member's body carries
// no live field, so pausing never rides beside a live change the route would
// refuse for the whole request; an admin's carries the live switch.
test('a member\'s Apply sends only the pause; an admin\'s sends the live switch too', SKIP ? { skip: SKIP } : {}, async () => {
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  const pauseAndApply = async (page) => {
    await page.$eval('#ctlPause', (el) => { el.checked = true; });
    await page.click('#ctlSave');
  };
  try {
    const member = await accountFor(browser, base, { plan: 'free', allowlisted: true }, pauseAndApply);
    assert.deepStrictEqual(member.posted, [{ paused: true }], `a member's Apply: ${JSON.stringify(member.posted)}`);
    const admin = await accountFor(browser, base, { plan: 'admin', allowlisted: false }, pauseAndApply);
    assert.deepStrictEqual(admin.posted, [{ live_enabled: false, paused: true }], `an admin's Apply: ${JSON.stringify(admin.posted)}`);
  } finally {
    await browser.close();
    server.close();
  }
});

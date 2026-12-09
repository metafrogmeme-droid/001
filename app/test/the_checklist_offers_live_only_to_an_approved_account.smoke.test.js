'use strict';
/**
 * Live trading is admin-only (since 8 December 2026). The Home "Getting
 * started" checklist used to walk every member to "Connect an exchange" and
 * "Go live", toward a live account the bot would not give them. This drives
 * the real dashboard bundle in Chromium and asks the DOM, in both arms:
 *
 *   - a member the operator has not approved (`allowlisted: false` on
 *     /api/controls/status) sees no exchange or live step, and sees the line
 *     "Paper trading for everyone. Live trading is admin-only.";
 *   - an approved account (`allowlisted: true`) still sees both steps, and
 *     not that line;
 *   - the Telegram step's hint offers a member alerts and chat, and tells an
 *     approved account that its exchange step needs Telegram first.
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

// One account, read by the checklist from its four real sources. Only
// `allowlisted` differs between the arms. The email is NOT verified and the
// keys are NOT connected in either, so neither ladder is "all set" (which
// collapses to one line) and both render their steps.
async function checklistFor(browser, base, allowlisted) {
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  try {
    await ctx.addCookies([{ name: 'rc_auth', value: '1', url: base }]);
    const me = { id: 7, email: 'member@example.com', plan: 'free', is_admin: allowlisted, tier: 'basic',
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

test('the checklist offers the exchange and live steps only to an approved account', SKIP ? { skip: SKIP } : {}, async () => {
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  try {
    const member = await checklistFor(browser, base, false);
    assert.ok(member.labels.includes('Place a paper trade'), `a member still sees the paper step: ${JSON.stringify(member.labels)}`);
    assert.ok(!member.labels.includes('Connect an exchange'), `a member is not walked to an exchange: ${JSON.stringify(member.labels)}`);
    assert.ok(!member.labels.includes('Go live'), `a member is not walked to live: ${JSON.stringify(member.labels)}`);
    assert.strictEqual(member.adminOnly, ADMIN_ONLY, 'a member is told who trades live');
    assert.strictEqual(member.hints['Link Telegram'], 'Get trade alerts and chat with the agent on Telegram.',
      'a member\'s Telegram step offers alerts and chat, not an exchange connection');

    const approved = await checklistFor(browser, base, true);
    assert.ok(approved.labels.includes('Connect an exchange'), `an approved account keeps the exchange step: ${JSON.stringify(approved.labels)}`);
    assert.ok(approved.labels.includes('Go live'), `an approved account keeps the live step: ${JSON.stringify(approved.labels)}`);
    assert.strictEqual(approved.adminOnly, '', 'an approved account is not told it cannot trade live');
    assert.match(approved.hints['Link Telegram'], /unlock exchange connections/,
      'an approved account is told Telegram comes before its exchange step');
  } finally {
    await browser.close();
    server.close();
  }
});

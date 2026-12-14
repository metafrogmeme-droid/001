'use strict';
/**
 * The dashboard, in Chromium, under the site's own script-src, with no inline
 * event handler to refuse.
 *
 * The site's `script-src` is the hashes of its inline blocks (lib/csp.js) and
 * nothing that can authorise an `onclick=` or `onerror=` attribute. Three of
 * those were written by js/dashboard.js at runtime, which no page scan reads
 * (no_public_script_builds_an_inline_handler.test.js now does). Under the real
 * header the browser refused each one and logged a violation:
 *
 *   SIGNALS   the "verify" link's onclick="event.stopPropagation()". It was
 *             not needed: the delegated handler already leaves a click inside
 *             a link to the link. Here: no on* attribute, no violation, the
 *             link does not open the chart, and the symbol still does.
 *   WORLDS    an NFT image and the identity avatar fell back with onerror=.
 *             Refused, a broken image stayed broken. Here: both images 404,
 *             the NFT hides and its card is marked `nft-noimg`, the avatar
 *             becomes the astronaut, and no violation is logged.
 *
 * Only `script-src` is sent, computed by the function server.js calls, so a
 * violation here is the one the live site logs.
 *
 * Needs a Chromium binary. Where there is none (CI's web-app runner) it SKIPS
 * and says so -- a skip is not a pass, and preflight on a box with the
 * browser runs it for real.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const express = require('express');

const csp = require('../lib/csp');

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
const SKIP = !pw ? 'playwright-core is not installed'
  : !CHROMIUM ? 'no Chromium binary found (set PLAYWRIGHT_BROWSERS_PATH or RC_SMOKE_CHROMIUM)' : null;

const HOUR = 3600e3;
function candles(n, base, step) {
  const out = []; let p = base;
  const t0 = Date.now() - n * HOUR;
  for (let i = 0; i < n; i++) {
    const o = p; p = p * (1 + Math.sin(i / 6) * step);
    out.push([String(t0 + i * HOUR), String(o), String(Math.max(o, p) * 1.003),
      String(Math.min(o, p) * 0.997), String(p), '1200']);
  }
  return out;
}

const SIGNALS = { signals: [{
  symbol: 'LINK/USDT', direction: 'LONG', confidence: 0.62,
  entry_price: 15.0885, stop_loss: 14.271, take_profit: 16.3148, rr: 1.5,
  status: 'NEW', outcome: null, signal_key: 'sig-link-1', pattern: 'Double Bottom',
  seal: { root: 'a'.repeat(64) },
  created_at: new Date(Date.now() - 18 * 60e3).toISOString(),
}] };

// A linked wallet whose avatar and only collectible are images that 404.
const API = {
  '/api/signals': SIGNALS,
  '/api/web3/identity': { linked: true, avatar: '/nope/avatar.png', ens: 'ann.eth', short: '0x12…34', resolved: true },
  '/api/web3/profile': { linked: true, earned: 0, total: 0, badges: [] },
  '/api/web3/collectibles': {
    linked: true, available: true, world_count: 0, worlds: [], summary: [],
    other: [{ image_url: '/nope/nft.png', name: 'Broken picture' }], count: 1,
  },
};

async function serve() {
  const app = express();
  const policy = `script-src ${csp.scriptSrc()}`;
  app.use((req, res, next) => { res.setHeader('Content-Security-Policy', policy); next(); });
  app.get('/favicon.ico', (q, r) => r.status(204).end());
  app.get('/dashboard', (req, res) => res.sendFile(path.join(PUBLIC, 'dashboard.html')));
  app.use(express.static(PUBLIC));
  const server = http.createServer(app);
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  return { server, base: `http://127.0.0.1:${server.address().port}` };
}

async function dashboard(browser, base) {
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 }, deviceScaleFactor: 1 });
  await ctx.addCookies([{ name: 'rc_auth', value: '1', url: base }]);
  await ctx.route('**/api/**', (route) => {
    const u = new URL(route.request().url());
    const hit = Object.keys(API).find((p) => u.pathname === p);
    const body = hit ? API[hit]
      : u.pathname.startsWith('/api/market/candles') ? { data: candles(120, 13.6, 0.006) }
      : { ok: true, data: {}, rows: [], items: [] };
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
  });
  await ctx.route('**/api/stream*', (r) => r.fulfill({ status: 200, contentType: 'text/event-stream', body: ': ok\n\n' }));
  await ctx.route(/^https?:\/\/(?!127\.0\.0\.1)/, (r) => r.abort());
  const page = await ctx.newPage();
  const violations = [];
  const errors = [];
  page.on('console', (msg) => {
    if (/Content Security Policy|inline event handler/i.test(msg.text())) violations.push(msg.text());
  });
  page.on('pageerror', (e) => errors.push(String(e)));
  return { page, violations, errors };
}

const onAttrs = (page, sel) => page.$$eval(sel, (els) => els.flatMap((el) =>
  [...el.querySelectorAll('*'), el].flatMap((n) => [...n.attributes].map((a) => a.name)
    .filter((name) => /^on/i.test(name)))));

test('the Signals row\'s verify link carries no inline handler and does not open the chart',
  SKIP ? { skip: SKIP } : {}, async () => {
    const { server, base } = await serve();
    const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
    try {
      const { page, violations, errors } = await dashboard(browser, base);
      await page.goto(`${base}/dashboard#signals`, { waitUntil: 'load' });
      const link = '#c-stream td[data-label="Signal"] a[href="/call/sig-link-1"]';
      await page.waitForSelector(link, { timeout: 15000 });
      assert.deepEqual(await onAttrs(page, '#c-stream td[data-label="Signal"]'), [],
        'the Signals cell carries an inline handler the CSP refuses');

      // Follow nothing: stop the navigation the link would start, and only
      // that. The page's own handlers still see the click.
      await page.evaluate(() => document.addEventListener('click', (e) => {
        if (e.target.closest('a[href^="/call/"]')) e.preventDefault();
      }, true));
      await page.click(link);
      await page.waitForTimeout(500);
      assert.equal(await page.$eval('#symModal', (m) => m.hidden), true,
        'a click on the verify link opened the symbol chart');

      // The other arm: the cell itself is still the chart control.
      await page.click('#c-stream td[data-label="Signal"] b');
      await page.waitForFunction(() => document.getElementById('symModal').hidden === false, null, { timeout: 5000 });

      assert.deepEqual(violations, [], `the browser refused script: ${violations.join(' | ')}`);
      assert.deepEqual(errors, []);
    } finally {
      await browser.close();
      server.close();
    }
  });

test('a broken NFT image and a broken avatar fall back without an inline handler',
  SKIP ? { skip: SKIP } : {}, async () => {
    const { server, base } = await serve();
    const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
    try {
      const { page, violations, errors } = await dashboard(browser, base);
      await page.goto(`${base}/dashboard#worlds`, { waitUntil: 'load' });
      await page.waitForSelector('#c-w3gallery .nft-card', { timeout: 15000 });
      await page.waitForFunction(() => {
        const card = document.querySelector('#c-w3gallery .nft-card');
        const id = document.getElementById('c-w3id');
        return card && card.classList.contains('nft-noimg') && id && !id.querySelector('img');
      }, null, { timeout: 8000 }).catch(() => { /* asserted below, with the state found */ });

      const nft = await page.$eval('#c-w3gallery .nft-card', (card) => ({
        marked: card.classList.contains('nft-noimg'),
        hidden: card.querySelector('img') ? getComputedStyle(card.querySelector('img')).display === 'none' : null,
      }));
      assert.equal(nft.marked, true, 'the NFT card was not marked nft-noimg when its image failed');
      assert.equal(nft.hidden, true, 'the failed NFT image is still shown');
      const avatar = await page.$eval('#c-w3id', (el) => ({ img: !!el.querySelector('img'), text: el.textContent }));
      assert.equal(avatar.img, false, 'the failed avatar image is still on the page');
      assert.ok(avatar.text.includes('\u{1F9D1}‍\u{1F680}'), 'the avatar did not fall back to the astronaut');
      assert.match(avatar.text, /ann\.eth/, 'the identity card did not render');

      assert.deepEqual(await onAttrs(page, '#c-w3id, #c-w3worlds, #c-w3gallery'), [],
        'the Worlds view carries an inline handler the CSP refuses');
      assert.deepEqual(violations, [], `the browser refused script: ${violations.join(' | ')}`);
      assert.deepEqual(errors, []);
    } finally {
      await browser.close();
      server.close();
    }
  });

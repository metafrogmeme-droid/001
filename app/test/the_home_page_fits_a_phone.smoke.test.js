'use strict';
/**
 * The rebuilt homepage fits a phone. Driven in Chromium, because the claim is
 * rendered geometry and no source scan can see it.
 *
 * The new hero puts a 64-character seal hash, two buttons and a product
 * screenshot above the fold, and "How we test a strategy" is a two-column list
 * of gates with a sentence each. Any of those can push a 360px screen
 * sideways. Stated against the viewport, not a pixel count to maintain:
 *   1. the page does not scroll sideways;
 *   2. the sealed-call card, its hash and its Verify button are on screen,
 *      each with its content inside its own box;
 *   3. both hero buttons are on screen, and so is every gate row, likewise.
 * And the other arm: on a desktop the gate lists sit side by side.
 *
 * Needs a Chromium binary. Where there is none it SKIPS and says so: a skip is
 * not a pass, and preflight on a box with the browser runs it for real.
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
const SKIP = !pw ? 'playwright-core is not installed'
  : !CHROMIUM ? 'no Chromium binary found (set PLAYWRIGHT_BROWSERS_PATH or RC_SMOKE_CHROMIUM)' : null;

// The longest shape the card draws: a resolved call with every level, so the
// hash and the levels line are both at full length.
const LATEST = {
  seal: 'ab'.repeat(32),
  locked: false,
  current: { signal_key: 'sig:20261209:BTCUSDT:long', symbol: 'BTCUSDT', direction: 'LONG',
    entry_price: 101234.5, stop_loss: 99876.25, take_profit: 104567.75, confidence: 0.71 },
};

async function serve() {
  const app = express();
  app.use(express.static(PUBLIC));
  const server = http.createServer(app);
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  return { server, base: `http://127.0.0.1:${server.address().port}` };
}

async function measure(viewport) {
  const { server, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
  try {
    const ctx = await browser.newContext({ viewport, deviceScaleFactor: 1 });
    await ctx.route('**/api/**', (route) => {
      const u = new URL(route.request().url());
      const body = u.pathname === '/api/call/latest' ? LATEST : {};
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
    });
    await ctx.route(/^https?:\/\/(?!127\.0\.0\.1)/, (r) => r.abort());
    const page = await ctx.newPage();
    await page.goto(`${base}/`, { waitUntil: 'load' });
    await page.waitForSelector('#latestCall[data-state="call"]', { timeout: 10000 });
    return await page.evaluate(() => {
      const vw = document.documentElement.clientWidth;
      const box = (sel) => {
        const el = document.querySelector(sel);
        if (!el) return null;
        const r = el.getBoundingClientRect();
        // `fits`: the content is inside the element's own box. A long hash
        // that cannot wrap spills past a box that itself stays on screen, and
        // an ancestor clipping overflow would hide it from the page's width.
        return { left: r.left, right: r.right, width: r.width, top: r.top,
          fits: el.scrollWidth <= el.clientWidth + 1 };
      };
      const hero = document.querySelector('.hero, #hero, header + main section') || document.body;
      const buttons = [...hero.querySelectorAll('a.btn, button.btn')]
        .filter((b) => b.getBoundingClientRect().width > 0)
        .map((b) => ({ text: b.textContent.trim().slice(0, 30), right: b.getBoundingClientRect().right,
          left: b.getBoundingClientRect().left, fits: b.scrollWidth <= b.clientWidth + 1 }));
      const gates = [...document.querySelectorAll('#howWeTest li')].map((li) => {
        const r = li.getBoundingClientRect();
        return { text: li.textContent.trim().slice(0, 30), left: r.left, right: r.right, top: r.top,
          fits: li.scrollWidth <= li.clientWidth + 1 };
      });
      return {
        vw,
        scrollW: document.documentElement.scrollWidth,
        card: box('#latestCall'),
        seal: box('#lcSeal'),
        verify: box('#lcVerify'),
        buttons,
        gates,
      };
    });
  } finally {
    await browser.close();
    server.close();
  }
}

const within = (b, vw) => b && b.left >= -1 && b.right <= vw + 1 && b.fits;

for (const vp of [{ width: 360, height: 800 }, { width: 390, height: 844 }]) {
  test(`on a ${vp.width}px phone the homepage fits the screen`, SKIP ? { skip: SKIP } : {}, async (t) => {
    const m = await measure(vp);
    t.diagnostic(`viewport ${m.vw} · scroll ${m.scrollW} · card ${m.card && Math.round(m.card.right)} `
      + `· seal ${m.seal && Math.round(m.seal.right)} · ${m.buttons.length} hero buttons · ${m.gates.length} gates`);
    assert.ok(m.scrollW <= m.vw + 1, `the page scrolls sideways: ${m.scrollW}px of content in a ${m.vw}px screen`);
    assert.ok(within(m.card, m.vw), `the sealed-call card runs off the screen: ${JSON.stringify(m.card)}`);
    assert.ok(within(m.seal, m.vw), `the seal hash runs off the screen: ${JSON.stringify(m.seal)}`);
    assert.ok(within(m.verify, m.vw), `the Verify button is off the screen: ${JSON.stringify(m.verify)}`);
    assert.ok(m.buttons.length >= 2, 'the hero has fewer than its two buttons');
    for (const b of m.buttons) assert.ok(within(b, m.vw), `hero button "${b.text}" is off the screen`);
    assert.ok(m.gates.length >= 11, `How we test lists ${m.gates.length} gates`);
    for (const g of m.gates) assert.ok(within(g, m.vw), `gate "${g.text}" runs off the screen`);
  });
}

test('on a desktop the blocking and information-only gate lists sit side by side',
  SKIP ? { skip: SKIP } : {}, async () => {
    const m = await measure({ width: 1280, height: 900 });
    assert.ok(m.scrollW <= m.vw + 1, 'the desktop page scrolls sideways');
    const lefts = [...new Set(m.gates.map((g) => Math.round(g.left)))];
    assert.ok(lefts.length >= 2, `every gate sits in one column on a desktop: ${lefts.join(', ')}`);
  });

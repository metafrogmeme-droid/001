'use strict';
/**
 * The bot's own dashboard pages take their token in a form when prompt() cannot.
 *
 * bot/web/dashboard.html and bot/web/performance_chart.html took DASHBOARD_TOKEN from the URL
 * fragment, then localStorage, then window.prompt(). An app window that embeds the page (Pi
 * Desktop's SoloHost tab, where scripts/solohost/ runs the bot) can block or stub prompt(), and
 * the page then polled on with no token and nothing on screen saying why. A refused token was
 * worse: the dashboard showed "Disconnected" forever, the stale token still saved.
 *
 * Driven in Chromium against the real files, both arms: prompt answered (no form, the token is
 * sent), prompt dismissed and prompt throwing (the form appears; what is typed is sent after the
 * reload), and a refused token (dropped, and the form says it was refused).
 */
const test = require('node:test');
const assert = require('node:assert');
const path = require('node:path');
const http = require('node:http');
const express = require('express');

const WEB = path.join(__dirname, '..', '..', 'bot', 'web');
const PAGES = [
  { file: 'dashboard.html', api: '/api/state' },
  { file: 'performance_chart.html', api: '/api/performance' },
];

const { findChromium } = require('./helpers/find_chromium');
let pw = null; try { pw = require('playwright-core'); } catch (e) { pw = null; }
const CHROMIUM = findChromium();
const SKIP = !pw ? 'playwright-core is not installed' : !CHROMIUM ? 'no Chromium binary found' : null;

const GOOD = 'the-right-token';

/** A stand-in for the bot's aiohttp API. The page posts the token to
 *  /api/session once; the cookie, not a header, is what later /api calls carry.
 *  The chart library is the same prefix and only answers once that cookie exists. */
async function serve() {
  const app = express();
  const seen = [];
  app.use(express.json());
  app.post('/api/session', (req, res) => {
    const token = String((req.body && req.body.token) || '');
    seen.push({ path: '/api/session', token });
    if (token !== GOOD) return res.status(401).json({ error: 'unauthorized' });
    res.setHeader('Set-Cookie', `dashboard_auth=${encodeURIComponent(token)}; Path=/; HttpOnly; SameSite=Lax`);
    return res.json({ ok: true });
  });
  app.get('/api/vendor/chart.umd.min.js', (req, res) => {
    const cookie = req.get('cookie') || '';
    if (!cookie.includes(`dashboard_auth=${encodeURIComponent(GOOD)}`)) {
      return res.status(401).json({ error: 'unauthorized' });
    }
    return res.sendFile(path.join(WEB, 'vendor', 'chart.umd.min.js'));
  });
  app.use('/api', (req, res) => {
    const cookie = req.get('cookie') || '';
    seen.push({ path: req.path, cookie, auth: req.get('authorization') || '' });
    const ok = cookie.includes(`dashboard_auth=${encodeURIComponent(GOOD)}`);
    if (!ok) return res.status(401).json({ error: 'unauthorized' });
    return res.json({ portfolio: {}, risk: {}, engine: {}, positions: [], trades: [], symbols: [], points: [] });
  });
  app.use(express.static(WEB));
  const server = http.createServer(app);
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  return { server, seen, base: `http://127.0.0.1:${server.address().port}` };
}

/** `st` is the subtest: its context is closed when the subtest ends, failed
 *  or not. A failed arm whose page lived on kept polling into the next arm's
 *  requests (dashboard.html polls every 3s). */
async function open(st, browser, base, file, { dialog, init, stored } = {}) {
  const ctx = await browser.newContext();
  st.after(() => ctx.close());
  await ctx.route(/^https?:\/\/(?!127\.0\.0\.1)/, (route) => route.abort());
  const page = await ctx.newPage();
  if (stored) await page.addInitScript((t) => { if (!sessionStorage.getItem('seeded')) { localStorage.setItem('dashboard_token', t); sessionStorage.setItem('seeded', '1'); } }, stored);
  if (init) await page.addInitScript(init);
  page.on('dialog', (d) => (dialog === undefined ? d.dismiss() : d.accept(dialog)));
  await page.goto(`${base}/${file}`, { waitUntil: 'load' });
  await page.waitForTimeout(400);
  return { ctx, page };
}

const formShown = (page) => page.evaluate(() => !!document.getElementById('tokenForm'));
// Every read below takes ONE subtest's requests: `seen` is the whole run's
// log, and its last /state call can belong to an earlier subtest in another
// browser context. The refused arm read exactly that: it makes no API call
// of its own (one POST to /api/session, refused, then the form), so "the
// last call" was the blocked-prompt arm's, which rightly carried the good
// cookie, and it reported "a refused token became a session" every run.
const lastApi = (log, api) => [...log].reverse().find((s) => s.path === api.replace('/api', ''));
const sessionPosts = (log) => log.filter((s) => s.path === '/api/session');
/** The API call this subtest's page made last, which must exist. */
function ownLastApi(log, api) {
  const call = lastApi(log, api);
  assert.ok(call, `the page made no ${api} call of its own`);
  return call;
}

test('the dashboard pages take their token where prompt() cannot', SKIP ? { skip: SKIP } : {}, async (t) => {
  const { server, seen, base } = await serve();
  const browser = await pw.chromium.launch({ executablePath: CHROMIUM, args: ['--no-sandbox'] });
  try {
    for (const { file, api } of PAGES) {
      await t.test(`${file}: a token typed at the prompt is sent, and no form appears`, async (st) => {
        const mark = seen.length;
        const { page } = await open(st, browser, base, file, { dialog: GOOD });
        assert.strictEqual(await formShown(page), false);
        const call = ownLastApi(seen.slice(mark), api);
        assert.ok(call.cookie.includes(`dashboard_auth=${GOOD}`),
          'the API call did not carry the session cookie');
        assert.strictEqual(call.auth, '',
          'the token must not travel in a header a script assembled');
        assert.strictEqual(await page.evaluate(() => localStorage.getItem('dashboard_token')), null);
      });

      for (const [how, opts] of [
        ['dismissed', {}],
        ['blocked', { init: () => { window.prompt = () => { throw new Error('blocked by the host'); }; } }],
      ]) {
        await t.test(`${file}: prompt ${how}, the form appears and what is typed is sent`, async (st) => {
          const mark = seen.length;
          const { page } = await open(st, browser, base, file, opts);
          assert.strictEqual(await formShown(page), true, 'no way in was offered');
          await page.fill('#tokenInput', GOOD);
          await Promise.all([page.waitForNavigation({ waitUntil: 'load' }), page.click('#tokenForm button[type=submit]')]);
          await page.waitForTimeout(400);
          assert.strictEqual(await page.evaluate(() => localStorage.getItem('dashboard_token')), null,
            'the token was written where a script can read it');
          assert.strictEqual(await formShown(page), false);
          assert.ok(ownLastApi(seen.slice(mark), api).cookie.includes(`dashboard_auth=${GOOD}`),
            'the API call after the form did not carry the session cookie');
        });
      }

      await t.test(`${file}: a refused token is dropped and the form says so`, async (st) => {
        const mark = seen.length;
        const { page } = await open(st, browser, base, file, { stored: 'a-stale-token' });
        const mine = seen.slice(mark);
        assert.ok(sessionPosts(mine).some((s) => s.token === 'a-stale-token'),
          'the stale token was not offered to /session');
        // No session of any kind: not the good cookie, and not one the page
        // made for itself out of the token the bot just refused.
        assert.deepStrictEqual(mine.filter((s) => (s.cookie || '').includes('dashboard_auth=')), [],
          'a refused token became a session');
        assert.strictEqual(await formShown(page), true, 'a refused token left no way back in');
        assert.match(await page.textContent('#tokenNote'), /refused/);
        assert.strictEqual(await page.evaluate(() => localStorage.getItem('dashboard_token')), null);
      });
    }
  } finally {
    await browser.close();
    server.close();
  }
});

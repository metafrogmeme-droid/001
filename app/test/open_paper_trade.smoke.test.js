'use strict';
/**
 * The "Open paper trade" door, in a real browser.
 *
 * Reported from the live site: a member could read a v2.1 board row, a 90m
 * row, a Deep Scan card or a signal whose five-minute window had closed, and
 * had no way from any of them to a paper trade. The ticket existed; nothing
 * on those surfaces led to it. And a member whose flat paper book sat under
 * an old high had every paper trade refused with nothing on the page that
 * said why or offered the way out.
 *
 * `open_paper_trade_buttons.test.js` drives the model and each surface's
 * renderer. What it cannot see is the page: that the script is LOADED, that
 * the delegated click reaches a button drawn inside a card that is itself a
 * click target, that the Trade view applies the prefill it was handed, and
 * that the form's submit carries the flag. Those are asked here.
 *
 * BOTH ARMS, EVERYWHERE. A paper door's proposal carries `paper_only: true`
 * and an ordinary ticket's carries no such key; a card's button opens the
 * ticket and the card's own body still opens the symbol detail; the paper
 * book offers its button when it is locked and flat, and not when it is
 * clear.
 *
 * Needs a Chromium binary; SKIPS where there is none, and a skip is not a pass.
 */
const test = require('node:test');
const assert = require('node:assert');
const path = require('node:path');
const http = require('node:http');
const express = require('express');

const PUBLIC = process.env.RC_SMOKE_PUBLIC || path.join(__dirname, '..', 'public');
const FIXTURES = require('./fixtures/dashboard_smoke_fixtures.js');

function fixtureFor(pathname) {
  for (const [prefix, body] of FIXTURES) {
    if (pathname === prefix || pathname.startsWith(prefix + '/') || pathname.startsWith(prefix + '?')) return body;
  }
  return { ok: true, data: {}, rows: [], items: [] };
}

const { findChromium } = require('./helpers/find_chromium');

let pw = null;
try { pw = require('playwright-core'); } catch (e) { pw = null; }
const CHROMIUM = findChromium();
const SKIP = !pw ? 'playwright-core is not installed'
  : !CHROMIUM ? 'no Chromium binary found (set PLAYWRIGHT_BROWSERS_PATH or RC_SMOKE_CHROMIUM)'
    : null;

async function serve() {
  const app = express();
  app.get('/dashboard', (req, res) => res.sendFile(path.join(PUBLIC, 'dashboard.html')));
  app.use(express.static(PUBLIC));
  const server = http.createServer(app);
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  return { server, base: `http://127.0.0.1:${server.address().port}` };
}

// The engine's deep scan as the sync route serves it: one hit that leans up,
// one that leans down, one with no chart pattern at all.
const SCAN = (() => {
  const base = fixtureFor('/api/bot/sync/scan');
  return {
    scan: Object.assign({}, base.scan, {
      deepscan: {
        generated_at: new Date(Date.now() - 600e3).toISOString(), tf: '4h', count: 3,
        hits: [
          { symbol: 'ETH/USDT', price: 2400, chg: 1.4, rsi: 58, vol_spike: false,
            chart_patterns: [{ name: 'Ascending triangle', signal: 'bullish', score: 71 }], candle_patterns: { hammer: 'bullish' } },
          { symbol: 'SOL/USDT', price: 150, chg: -2.1, rsi: 39, vol_spike: false,
            chart_patterns: [{ name: 'Head and shoulders', signal: 'bearish', score: 64 }], candle_patterns: {} },
          { symbol: 'XRP/USDT', price: 0.5, chg: 0.2, rsi: 50, vol_spike: false,
            chart_patterns: [], candle_patterns: { doji: 'neutral' } },
        ],
      },
    }),
  };
})();

const LOCKED_BOOK = fixtureFor('/api/trade/paper-book');
const CLEAR_BOOK = { paper_book: Object.assign({}, LOCKED_BOOK.paper_book, {
  peak_equity_usd: LOCKED_BOOK.paper_book.balance_usd, drawdown_pct: 0,
  breaker_active: false, breaker_cause: '', drawdown_locked: false,
}) };

/**
 * A signed-in page on `hash`. `over` maps a pathname to a body, or to a
 * function `(request) => ({ status, body })`; anything else is the shared
 * fixture. Every request to a trade door is recorded with its parsed body.
 */
async function open(browser, base, hash, over = {}) {
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 1000 } });
  await ctx.addCookies([{ name: 'rc_auth', value: '1', url: base }]);
  const calls = [];
  await ctx.route('**/api/**', (route) => {
    const req = route.request();
    const u = new URL(req.url());
    if (u.pathname.startsWith('/api/trade/')) {
      let body = null;
      try { body = JSON.parse(req.postData() || 'null'); } catch (e) { body = req.postData(); }
      calls.push({ method: req.method(), path: u.pathname, body });
    }
    const mine = Object.prototype.hasOwnProperty.call(over, u.pathname) ? over[u.pathname] : undefined;
    const made = typeof mine === 'function' ? mine(req) : { status: 200, body: mine === undefined ? fixtureFor(u.pathname) : mine };
    return route.fulfill({ status: made.status, contentType: 'application/json', body: JSON.stringify(made.body) });
  });
  await ctx.route('**/api/stream*', (route) => route.fulfill({ status: 200, contentType: 'text/event-stream', body: ': ok\n\n' }));
  await ctx.route(/^https?:\/\/(?!127\.0\.0\.1)/, (route) => route.abort());
  const page = await ctx.newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push(String(e && e.message)));
  await page.goto(`${base}/dashboard#${hash}`, { waitUntil: 'load' });
  return { page, calls, errors };
}

/** What the ticket holds right now. */
function ticket() {
  const v = (id) => { const el = document.getElementById(id); return el ? el.value : null; };
  const note = document.getElementById('tPaperNote');
  return {
    hash: location.hash,
    sym: v('tSym'), dir: v('tDir'), entry: v('tEntry'), sl: v('tSl'), tp: v('tTp'),
    note: note ? !note.hidden : null,
    noteText: note ? note.textContent.replace(/\s+/g, ' ').trim() : null,
    msg: (document.getElementById('tMsg') || {}).textContent || '',
  };
}

async function until(page, read, ok, what, arg, ms = 15000) {
  const end = Date.now() + ms;
  let state = null;
  for (;;) {
    state = await page.evaluate(read, arg).catch(() => null);
    if (state && ok(state)) return state;
    if (Date.now() > end) assert.fail(`${what}: the page shows ${JSON.stringify(state)}`);
    await new Promise((r) => setTimeout(r, 50));
  }
}

const proposals = (calls) => calls.filter((c) => c.path === '/api/trade/propose');

test('a Deep Scan card opens a paper-only ticket for its market, and the bot is told it is paper only',
  SKIP ? { skip: SKIP } : {}, async () => {
    const { server, base } = await serve();
    const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
    try {
      let refuse = false;
      const { page, calls, errors } = await open(browser, base, 'deepscan', {
        '/api/bot/sync/scan': SCAN,
        '/api/trade/propose': () => (refuse
          ? { status: 409, body: { error: 'paper_only_not_paper', detail: 'This account places live. Nothing was staged or placed.' } }
          : { status: 400, body: { error: 'rejected', detail: 'Rejected by the fixture.' } }),
      });
      await page.waitForSelector('#c-dscards .ds-card [data-ppaper]', { timeout: 15000 });
      const doors = await page.evaluate(() => [...document.querySelectorAll('#c-dscards .ds-card')].map((c) => {
        const b = c.querySelector('[data-ppaper]');
        return { sym: c.getAttribute('data-sym'), label: b && b.textContent.trim(), tag: b && b.tagName, spec: b && JSON.parse(b.getAttribute('data-ppaper')) };
      }));
      // every card has the door, and it leans the way the card's top pattern leans
      assert.deepEqual(doors.map((d) => [d.sym, d.label, d.tag, d.spec.d || null, d.spec.p]), [
        ['ETH/USDT', 'Open paper trade', 'BUTTON', 'LONG', 1],
        ['SOL/USDT', 'Open paper trade', 'BUTTON', 'SHORT', 1],
        ['XRP/USDT', 'Open paper trade', 'BUTTON', null, 1],
      ]);

      await page.click('#c-dscards .ds-card[data-sym="SOL/USDT"] [data-ppaper]');
      const t = await until(page, ticket, (s) => s.hash === '#trade' && s.sym === 'SOL' && !!s.entry && !!s.sl && !!s.tp, 'the ticket is prefilled');
      assert.equal(t.dir, 'SHORT');
      assert.equal(t.note, true, 'the ticket says it is paper only');
      assert.match(t.noteText, /paper/i);
      // a short's stop is above its entry and its target below
      assert.ok(Number(t.sl) > Number(t.entry) && Number(t.tp) < Number(t.entry), JSON.stringify(t));
      assert.equal(await page.evaluate(() => {
        const m = document.getElementById('symModal');
        return !!m && getComputedStyle(m).display !== 'none';
      }), false, 'the door did not also open the symbol detail');

      await page.click('#ticketForm button[type="submit"]');
      await until(page, ticket, (s) => /Rejected by the fixture/.test(s.msg), 'the proposal was sent');
      assert.equal(proposals(calls).length, 1);
      assert.equal(proposals(calls)[0].body.paper_only, true, 'the proposal is marked paper only');
      assert.equal(proposals(calls)[0].body.symbol, 'SOL');
      assert.equal(proposals(calls)[0].body.direction, 'SHORT');
      assert.equal((await page.evaluate(ticket)).note, true, 'an ordinary rejection leaves it paper only');

      // The bot says this account's confirm would be live: the ticket stops
      // claiming paper, and the next proposal is the ordinary one.
      refuse = true;
      await page.click('#ticketForm button[type="submit"]');
      const fell = await until(page, ticket, (s) => s.note === false, 'the paper-only note is taken back');
      assert.match(fell.msg, /Nothing was staged or placed/);
      assert.match(fell.msg, /ordinary ticket/);
      refuse = false;
      await page.click('#ticketForm button[type="submit"]');
      await until(page, ticket, (s) => /Rejected by the fixture/.test(s.msg), 'the ordinary proposal was sent');
      assert.equal(proposals(calls).length, 3);
      assert.equal(Object.prototype.hasOwnProperty.call(proposals(calls)[2].body, 'paper_only'), false,
        'an ordinary ticket carries no paper-only key');
      assert.deepEqual(errors, []);
    } finally { await browser.close(); server.close(); }
  });

test('the card is still the card: its body opens the symbol detail and no ticket',
  SKIP ? { skip: SKIP } : {}, async () => {
    const { server, base } = await serve();
    const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
    try {
      const { page, calls } = await open(browser, base, 'deepscan', { '/api/bot/sync/scan': SCAN });
      await page.waitForSelector('#c-dscards .ds-card[data-sym="ETH/USDT"] b', { timeout: 15000 });
      await page.click('#c-dscards .ds-card[data-sym="ETH/USDT"] b');
      const seen = await until(page, () => {
        const m = document.getElementById('symModal');
        return { hash: location.hash, shown: !!m && getComputedStyle(m).display !== 'none', text: m ? m.textContent.slice(0, 200) : '' };
      }, (s) => s.shown, 'the symbol detail opens');
      assert.equal(seen.hash, '#deepscan', 'and the view did not change');
      assert.match(seen.text, /ETH/);
      assert.deepEqual(proposals(calls), []);
    } finally { await browser.close(); server.close(); }
  });

test('the Signals boards carry the door, and a v2.1 row opens the ticket on its market and side',
  SKIP ? { skip: SKIP } : {}, async () => {
    const { server, base } = await serve();
    const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
    try {
      const { page } = await open(browser, base, 'signals');
      await page.waitForSelector('#c-v21 tr[data-v21] [data-ppaper]', { timeout: 15000 });
      const rows = await page.evaluate(() => [...document.querySelectorAll('#c-v21 tr[data-v21]')].map((tr) => {
        const b = tr.querySelector('[data-ppaper]');
        return { sym: tr.getAttribute('data-v21'), spec: b ? JSON.parse(b.getAttribute('data-ppaper')) : null, label: b ? b.textContent.trim() : null };
      }));
      const withDoor = rows.filter((r) => r.spec);
      assert.ok(withDoor.length >= 1, JSON.stringify(rows));
      for (const r of withDoor) {
        assert.equal(r.label, 'Open paper trade');
        assert.equal(r.spec.sy + 'USDT', r.sym, 'the door names the row\'s own market');
        assert.ok(r.spec.d === 'LONG' || r.spec.d === 'SHORT');
        assert.equal(r.spec.src, 'v21');
        assert.equal(r.spec.p, 1);
      }
      // the 90m board, beside its Card button
      const ninety = await page.evaluate(() => [...document.querySelectorAll('#p-live90m [data-ppaper]')].map((b) => JSON.parse(b.getAttribute('data-ppaper')).src));
      assert.ok(ninety.length >= 1, 'the 90m board has the door');
      assert.deepEqual([...new Set(ninety)], ['v21-90m']);

      const pick = withDoor[0];
      await page.click(`#c-v21 tr[data-v21="${pick.sym}"] [data-ppaper]`);
      const t = await until(page, ticket, (s) => s.hash === '#trade' && s.sym === pick.spec.sy, 'the ticket opens on that market');
      assert.equal(t.dir, pick.spec.d);
      assert.equal(t.note, true);
    } finally { await browser.close(); server.close(); }
  });

test('an account read as LIVE gets the ordinary ticket: the button does not say paper and the proposal is not marked',
  SKIP ? { skip: SKIP } : {}, async () => {
    const { server, base } = await serve();
    const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
    try {
      const live = Object.assign({}, fixtureFor('/api/portfolio'), { mode: 'LIVE' });
      // The Trade view reads the portfolio, so the mode is known before the
      // Deep Scan cards are drawn.
      const { page, calls } = await open(browser, base, 'trade', {
        '/api/portfolio': live, '/api/bot/sync/scan': SCAN,
        '/api/trade/propose': () => ({ status: 400, body: { error: 'rejected', detail: 'Rejected by the fixture.' } }),
      });
      await page.waitForSelector('#p-tpos', { timeout: 15000 });
      await page.waitForTimeout(600);
      await page.evaluate(() => { location.hash = '#deepscan'; });
      await page.waitForSelector('#c-dscards .ds-card [data-ppaper]', { timeout: 15000 });
      const door = await page.evaluate(() => {
        const b = document.querySelector('#c-dscards .ds-card[data-sym="ETH/USDT"] [data-ppaper]');
        return { label: b.textContent.trim(), title: b.getAttribute('title'), spec: JSON.parse(b.getAttribute('data-ppaper')) };
      });
      assert.equal(door.label, 'Open trade ticket');
      assert.doesNotMatch(door.label + ' ' + door.title, /paper/i);
      assert.equal(door.spec.p, 0);
      await page.click('#c-dscards .ds-card[data-sym="ETH/USDT"] [data-ppaper]');
      const t = await until(page, ticket, (s) => s.hash === '#trade' && s.sym === 'ETH' && !!s.entry, 'the ticket is prefilled');
      assert.equal(t.note, false, 'no paper-only claim on a ticket that may place live');
      await page.click('#ticketForm button[type="submit"]');
      await until(page, ticket, (s) => /Rejected by the fixture/.test(s.msg), 'the proposal was sent');
      assert.equal(Object.prototype.hasOwnProperty.call(proposals(calls)[0].body, 'paper_only'), false);
    } finally { await browser.close(); server.close(); }
  });

/** The paper book card on the Trade view. */
function bookCard() {
  const el = document.getElementById('c-paperbook');
  if (!el) return null;
  const btn = el.querySelector('[data-paper-reset]');
  const msg = document.getElementById('paperResetMsg');
  return {
    chip: (el.querySelector('.chip') || {}).textContent || null,
    text: el.textContent.replace(/\s+/g, ' ').trim(),
    button: btn ? btn.textContent.trim() : null,
    notice: msg ? msg.textContent : null,
    failed: el.querySelectorAll('.state-block').length,
  };
}

test('a flat paper book locked under an old high says so, and one click re-baselines it',
  SKIP ? { skip: SKIP } : {}, async () => {
    const { server, base } = await serve();
    const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
    try {
      let reset = false;
      const { page, calls, errors } = await open(browser, base, 'trade', {
        '/api/trade/paper-book': () => ({ status: 200, body: reset ? CLEAR_BOOK : LOCKED_BOOK }),
        '/api/trade/paper-reset': () => {
          reset = true;
          return { status: 200, body: { paper_reset: { status: 'rebaselined', ok: true, open_positions: 0,
            balance_usd: 9342.59, peak_before_usd: 10777.4, peak_after_usd: 9342.59, breaker: 'cleared', person_peak: 'reseeded', error: '' } } };
        },
      });
      const locked = await until(page, bookCard, (s) => s.chip !== null, 'the paper book is drawn');
      assert.equal(locked.chip, 'LOCKED');
      assert.match(locked.text, /13\.3% of a 10\.0% limit/);
      assert.match(locked.text, /every paper trade is refused/);
      assert.equal(locked.button, 'Re-baseline paper book');
      assert.match(locked.text, /nothing live is touched/i);

      await page.click('#c-paperbook [data-paper-reset]');
      const clear = await until(page, bookCard, (s) => s.chip === 'CLEAR', 'the book is drawn again, clear');
      assert.equal(clear.button, null, 'a clear book at its own mark offers nothing to move');
      assert.match(clear.notice, /re-baselined/i);
      assert.match(clear.notice, /lock is cleared/i);
      const posts = calls.filter((c) => c.path === '/api/trade/paper-reset');
      assert.equal(posts.length, 1);
      assert.equal(posts[0].method, 'POST');
      assert.deepEqual(posts[0].body, {}, 'the page names nobody: whose book it is comes from the session');
      assert.deepEqual(errors, []);
    } finally { await browser.close(); server.close(); }
  });

test('a refused re-baseline and an unreadable book are said as that, never as a clear book',
  SKIP ? { skip: SKIP } : {}, async () => {
    const { server, base } = await serve();
    const browser = await pw.chromium.launch({ executablePath: CHROMIUM, headless: true });
    try {
      // not flat: the bot refuses, the card stays locked and says why
      const a = await open(browser, base, 'trade', {
        '/api/trade/paper-reset': () => ({ status: 409, body: { paper_reset: { status: 'not_flat', ok: false, open_positions: 2 } } }),
      });
      await until(a.page, bookCard, (s) => s.button !== null, 'the locked book is drawn');
      await a.page.click('#c-paperbook [data-paper-reset]');
      const refused = await until(a.page, bookCard, (s) => !!s.notice, 'the refusal is said');
      assert.match(refused.notice, /2 open positions/);
      assert.match(refused.notice, /Nothing was changed/);
      assert.equal(refused.chip, 'LOCKED');

      // unreadable: the panel's error state, with no chip and no button
      const b = await open(browser, base, 'trade', {
        '/api/trade/paper-book': () => ({ status: 503, body: { error: 'paper_book_unreadable', detail: 'RuntimeError' } }),
      });
      const dead = await until(b.page, bookCard, (s) => s.failed > 0, 'the unreadable book is an error state');
      assert.equal(dead.chip, null);
      assert.equal(dead.button, null);
      assert.doesNotMatch(dead.text, /CLEAR|LOCKED/);
    } finally { await browser.close(); server.close(); }
  });

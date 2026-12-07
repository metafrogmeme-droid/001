'use strict';
/**
 * The public record says how old its newest close is, and a close the bot
 * has just delivered is on the next read.
 *
 * THE HERO SHOWED A 54-DAY-OLD RECORD AS IF IT WERE CURRENT. The landing
 * page's proof strip printed the record's counts and rates with nothing about
 * when its newest close happened, and `/track` printed "updated <now>" over
 * the same figures, which reads as "these are current". The payload now
 * carries `stats.last_close_age_days`, read once on the server, and both pages
 * print it with the one sentence `public/js/record-age.js` makes of it.
 *
 * A CLOSE THE BOT HAD JUST DELIVERED WAITED UP TO FIVE MINUTES. The
 * `/track-record` and `/replay-trade` routes kept a five-minute copy whatever
 * the bot wrote in between. A write of the operator's record now drops both
 * copies (`lib/record_epoch.js`); with no write in between the copy still
 * serves, which is what it is for.
 *
 * Driven through the real sync route, the real track route, and the hero and
 * `/track` scripts as the pages ship them.
 */
process.env.JWT_SECRET = process.env.JWT_SECRET || 'j'.repeat(64);
process.env.BOT_SYNC_SECRET = process.env.BOT_SYNC_SECRET || 's'.repeat(48);
delete process.env.DATABASE_URL;

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const vm = require('node:vm');
const express = require('express');
const { pool } = require('../db');
const RecordAge = require('../public/js/record-age');

const PUB = path.join(__dirname, '..', 'public');
const SECRET = process.env.BOT_SYNC_SECRET;
const DAY = 86400e3;
let server, base;

// Every read of the record's closes, counted, so "served from the copy" is a
// measurement and not an inference from two equal timestamps. One statement
// can be armed to run something just before or just after it, which is how
// a write is made to land inside a read and a read inside a write. MemoryDB's
// connections call back into `pool.execute`, so a transaction's statements
// pass through here too.
const realExecute = pool.execute;
const RECORD_READ = /^\s*SELECT symbol, direction, pnl, fees, opened_at, closed_at\s+FROM trades/;
let recordReads = 0;
let hook = null;   // { sql: RegExp, before: boolean, fn }
pool.execute = async function (sql, ...rest) {
  const h = hook && hook.sql.test(sql) ? hook : null;
  if (h) hook = null;
  if (h && h.before) await h.fn();
  const out = await realExecute.call(this, sql, ...rest);
  if (RECORD_READ.test(sql)) recordReads += 1;
  if (h && !h.before) await h.fn();
  return out;
};

test.before(async () => {
  const app = express();
  app.use(express.json());
  app.use('/api/bot/sync', require('../routes/sync'));
  app.use('/api/public', require('../routes/track'));
  server = http.createServer(app);
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  base = `http://127.0.0.1:${server.address().port}`;
});
test.after(() => { pool.execute = realExecute; return server && server.close(); });
// A hook a failed test left armed would fire inside the next test's statements.
test.afterEach(() => { hook = null; });

function call(method, p, body) {
  return new Promise((resolve, reject) => {
    const data = body ? JSON.stringify(body) : '';
    const r = http.request(`${base}${p}`, {
      method,
      headers: { 'Content-Type': 'application/json',
                 'Content-Length': Buffer.byteLength(data),
                 'X-Bot-Secret': SECRET },
    }, (res) => {
      let s = '';
      res.on('data', (c) => { s += c; });
      res.on('end', () => resolve({ status: res.statusCode, body: s ? JSON.parse(s) : null }));
    });
    r.on('error', reject);
    r.end(data);
  });
}

const closeAt = (ms, pnl, symbol = 'SOL/USDT') => ({
  symbol, direction: 'LONG', entry_price: 100, exit_price: 101,
  size_usd: 100, pnl, fees: 0.1, pattern: 'm',
  opened_at: new Date(ms - 3600e3).toISOString(), closed_at: new Date(ms).toISOString(),
});

async function sync(closes) {
  const r = await call('POST', '/api/bot/sync', { equity: 1000, positions: [], closed_trades: closes });
  assert.equal(r.status, 200, JSON.stringify(r.body));
}
async function record() {
  const r = await call('GET', '/api/public/track-record');
  assert.equal(r.status, 200, JSON.stringify(r.body));
  return r.body;
}

// ── the reading ─────────────────────────────────────────────────────────────

test('the age is counted in UTC calendar days, the calendar the window beside it is printed in', () => {
  const now = Date.parse('2026-12-07T09:00:00Z');
  const cases = [
    ['2026-12-07T00:00:00Z', 0],
    ['2026-12-07T08:59:59Z', 0],
    // Under 24 hours ago, and on yesterday's date: the window beside the age
    // prints yesterday's date, so the age says yesterday too.
    ['2026-12-06T09:00:01Z', 1],
    ['2026-12-06T23:59:00Z', 1],
    ['2026-12-05T23:59:59Z', 2],
    // The record this was found on: 53 days 21 hours, on a date 54 days back.
    ['2026-10-14T12:00:00Z', 54],
  ];
  for (const [iso, days] of cases) {
    assert.equal(RecordAge.closeAgeDays(iso, now), days, iso);
    assert.equal(RecordAge.closeAgeDays(new Date(iso), now), days, `a Date for ${iso}`);
    assert.equal(RecordAge.closeAgeDays(Date.parse(iso), now), days, `epoch ms for ${iso}`);
  }
});

test('an absent or unreadable close time is no age, never "today"', () => {
  const now = Date.parse('2026-12-07T09:00:00Z');
  for (const v of [null, undefined, '', 'None', 'not a date', NaN, Infinity,
    new Date('x'), {}, [], true]) {
    assert.equal(RecordAge.closeAgeDays(v, now), null, `close time ${String(v)}`);
  }
  for (const clock of [NaN, undefined, null, 'later']) {
    assert.equal(RecordAge.closeAgeDays('2026-12-01T00:00:00Z', clock), null,
      `clock ${String(clock)}`);
    // A close time that is read, against a clock that is not: still no age.
    assert.equal(RecordAge.closeAgeDays(0, clock), null, `epoch close, clock ${String(clock)}`);
  }
});

test('a close minutes ahead of this clock is today; one hours ahead is not a reading', () => {
  const now = Date.parse('2026-12-07T23:59:00Z');
  // Two minutes ahead and already on the next UTC date: two hosts' clocks.
  assert.equal(RecordAge.closeAgeDays('2026-12-08T00:01:00Z', now), 0);
  assert.equal(RecordAge.closeAgeDays(now + RecordAge.SKEW_MS, now), 0);
  // Past the tolerance it is a clock or zone fault, not a close in the past.
  assert.equal(RecordAge.closeAgeDays(now + RecordAge.SKEW_MS + 1, now), null);
  assert.equal(RecordAge.closeAgeDays('2026-12-08T03:00:00Z', now), null);
  assert.ok(RecordAge.SKEW_MS > 0 && RecordAge.SKEW_MS <= 3600e3,
    `the tolerance is a clock difference, not hours: ${RecordAge.SKEW_MS}`);
});

test('one sentence per age, and none for no age', () => {
  assert.equal(RecordAge.lastCloseText(0), 'last close today');
  assert.equal(RecordAge.lastCloseText(1), 'last close 1 day ago');
  assert.equal(RecordAge.lastCloseText(2), 'last close 2 days ago');
  assert.equal(RecordAge.lastCloseText(54), 'last close 54 days ago');
  for (const v of [null, undefined, NaN, -1, 1.5, '54', Infinity, {}]) {
    assert.equal(RecordAge.lastCloseText(v), '', `age ${String(v)}`);
  }
});

// ── the payload ─────────────────────────────────────────────────────────────

test('the payload says how many days ago its newest close was', async () => {
  const t0 = Date.now();
  const newest = t0 - 54 * DAY;
  await sync([closeAt(newest - 3 * DAY, 2), closeAt(newest, -1)]);
  const d = await record();
  assert.equal(Date.parse(d.stats.last_trade_at), newest);
  // 54, unless a UTC midnight fell between this test's clock and the route's.
  const crossed = new Date(d.generated_at).getUTCDate() !== new Date(t0).getUTCDate();
  assert.equal(d.stats.last_close_age_days, crossed ? 55 : 54);
});

test('a record with no closes has no age, said as null rather than left out', async () => {
  await sync([]);
  const d = await record();
  assert.equal(d.stats.trades, 0);
  assert.equal(d.stats.last_trade_at, null);
  assert.ok(Object.prototype.hasOwnProperty.call(d.stats, 'last_close_age_days'),
    'the field is absent: a reader cannot tell "no closes" from an older server');
  assert.equal(d.stats.last_close_age_days, null);
});

// ── the copy ────────────────────────────────────────────────────────────────

test('with no write in between, a second read is the same copy', async () => {
  await sync([closeAt(Date.now() - 54 * DAY, 2)]);
  const first = await record();
  const reads = recordReads;
  const second = await record();
  assert.equal(recordReads, reads, 'the second read went to the database: the copy no longer serves');
  assert.deepEqual(second, first);
});

test('a copy past its five minutes is read again, with or without a write', async () => {
  // The mode badge and the equity curve can move with no close at all.
  await sync([closeAt(Date.now() - 54 * DAY, 2)]);
  await record();
  const reads = recordReads;
  const realNow = Date.now;
  const later = realNow() + 5 * 60e3 + 1;
  try {
    Date.now = () => later;
    await record();
  } finally {
    Date.now = realNow;
  }
  assert.equal(recordReads, reads + 1, 'a copy older than five minutes was served');
});

test('a close the bot just synced is on the next read', async () => {
  const old = Date.now() - 54 * DAY;
  await sync([closeAt(old, 2)]);
  const before = await record();
  assert.equal(before.stats.trades, 1);
  assert.equal(before.stats.last_close_age_days >= 54, true);

  const fresh = Date.now();
  await sync([closeAt(old, 2), closeAt(fresh, 3, 'ETH/USDT')]);
  const after = await record();
  assert.equal(after.stats.trades, 2, 'the read still served the copy from before the sync');
  assert.equal(Date.parse(after.stats.last_trade_at), fresh);
  assert.equal(after.stats.last_close_age_days, 0);
});

test('a close the bot sent as a single event is on the next read', async () => {
  const old = Date.now() - 54 * DAY;
  await sync([closeAt(old, 2)]);
  assert.equal((await record()).stats.trades, 1);

  const fresh = Date.now();
  // No equity reading, so the close alone has to drop the copy.
  const r = await call('POST', '/api/bot/sync/trade-event', {
    event: 'close', event_id: `ev-${fresh}`, trade: closeAt(fresh, 1, 'BTC/USDT'), equity: null,
  });
  assert.equal(r.status, 200, JSON.stringify(r.body));
  const after = await record();
  assert.equal(after.stats.trades, 2, 'the read still served the copy from before the close event');
  assert.equal(Date.parse(after.stats.last_trade_at), fresh);
});

test('a write that lands while the record is being read is not taken as seen', async () => {
  const old = Date.now() - 54 * DAY;
  await sync([closeAt(old, 2)]);
  const fresh = Date.now();
  // The bot's sync commits after this read has loaded its rows and before
  // it stores its copy. That read answers with what it loaded; the copy must
  // not then stand in for the newer record.
  hook = { sql: RECORD_READ, before: false, fn: () => sync([closeAt(old, 2), closeAt(fresh, 3, 'ETH/USDT')]) };
  const during = await record();
  assert.equal(hook, null, 'the interleaving never happened, so this measured nothing');
  assert.equal(during.stats.trades, 1);
  const after = await record();
  assert.equal(after.stats.trades, 2, 'a copy made before the write was served after it');
});

test('a read made while a sync is still writing is not served after it commits', async () => {
  const old = Date.now() - 54 * DAY;
  await sync([closeAt(old, 2), closeAt(old + DAY, 1)]);
  await record();
  // A visitor arrives after the sync has deleted the old rows and before it
  // has written the new ones. Whatever that visitor is shown, the count must
  // not move until the commit, or the half-written record is the copy.
  let mid = null;
  hook = { sql: /^DELETE FROM trades WHERE user_id = \?$/, before: false, fn: async () => { mid = await record(); } };
  await sync([closeAt(old, 2), closeAt(old + DAY, 1), closeAt(Date.now(), 3, 'ETH/USDT')]);
  assert.ok(mid, 'the interleaving never happened, so this measured nothing');
  const after = await record();
  assert.equal(after.stats.trades, 3, 'the record as it stood mid-sync was served after the sync committed');
});

test('an equity reading sent with an event is on the next read', async () => {
  await sync([closeAt(Date.now() - 54 * DAY, 2)]);
  assert.equal((await record()).equity_curve_idx.length, 1);
  // A visitor arrives after the event's trade row and before its equity
  // reading. The reading must still drop what that visitor's read copied.
  hook = { sql: /^INSERT INTO equity_snapshots/, before: true, fn: () => record() };
  const r = await call('POST', '/api/bot/sync/trade-event', {
    event: 'open', event_id: `ev-open-${Date.now()}`, equity: 1001,
    trade: { symbol: 'XRP/USDT', direction: 'LONG', entry_price: 2, size_usd: 50, fees: 0.01 },
  });
  assert.equal(r.status, 200, JSON.stringify(r.body));
  assert.equal(hook, null, 'the interleaving never happened, so this measured nothing');
  assert.equal((await record()).equity_curve_idx.length, 2,
    'the curve served after the event is missing the reading the event carried');
});

test('the replay theater picks from the newest closes too', async () => {
  const old = Date.now() - 54 * DAY;
  await sync([closeAt(old, 2)]);
  let r = await call('GET', '/api/public/replay-trade');
  assert.equal(r.status, 200);
  assert.equal(Date.parse(r.body.trade.closed_at), old);

  const fresh = Date.now();
  await sync([closeAt(old, 2), closeAt(fresh, 0.5, 'ETH/USDT')]);
  r = await call('GET', '/api/public/replay-trade');
  assert.equal(r.body.trade.symbol, 'ETH/USDT', 'the theater still served its copy from before the sync');
  assert.equal(Date.parse(r.body.trade.closed_at), fresh);
});

// ── the pages ───────────────────────────────────────────────────────────────

/**
 * The brace that closes the one at `open`. Strings, template literals,
 * comments and regex literals are skipped, so a brace inside one does not
 * count: the slice is bounded by the code's own structure.
 */
function closingBrace(src, open) {
  assert.equal(src[open], '{');
  const stack = ['{'];
  let prev = '{';
  let i = open + 1;
  while (i < src.length) {
    const c = src[i];
    if (stack[stack.length - 1] === '`') {
      if (c === '\\') { i += 2; continue; }
      if (c === '`') { stack.pop(); prev = '`'; i += 1; continue; }
      if (c === '$' && src[i + 1] === '{') { stack.push('${'); prev = '{'; i += 2; continue; }
      i += 1; continue;
    }
    if (c === '/' && src[i + 1] === '/') { i = src.indexOf('\n', i); assert.ok(i > 0); continue; }
    if (c === '/' && src[i + 1] === '*') { i = src.indexOf('*/', i + 2) + 2; assert.ok(i > 1); continue; }
    if (c === '"' || c === "'") {
      let j = i + 1;
      while (j < src.length && src[j] !== c) j += src[j] === '\\' ? 2 : 1;
      prev = c; i = j + 1; continue;
    }
    if (c === '`') { stack.push('`'); i += 1; continue; }
    if (c === '/' && /[(,=:[!&|?{};]/.test(prev)) {
      let j = i + 1;
      let inClass = false;
      while (j < src.length) {
        const ch = src[j];
        if (ch === '\\') { j += 2; continue; }
        if (ch === '[') inClass = true;
        else if (ch === ']') inClass = false;
        else if (ch === '/' && !inClass) break;
        j += 1;
      }
      prev = '/'; i = j + 1; continue;
    }
    if (c === '{') stack.push('{');
    else if (c === '}') { stack.pop(); if (!stack.length) return i; }
    if (!/\s/.test(c)) prev = c;
    i += 1;
  }
  return assert.fail('no closing brace');
}

/** The function expression starting at `head`, through its closing `)();`. */
function iife(src, head, after = 0) {
  const start = src.indexOf(head, after);
  assert.ok(start >= 0, `${head} is gone`);
  const close = closingBrace(src, start + head.length - 1);
  assert.equal(src.slice(close + 1, close + 5), ')();', `${head} is not invoked where it ends`);
  return src.slice(start, close + 5);
}

const esc = (s) => String(s).replace(/[&<>"']/g, (c) => (
  { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

const PAYLOAD = Object.freeze({
  mode: 'LIVE', venue: 'Bitget USDT-M perpetuals', venues_connectable: 8,
  generated_at: '2026-12-07T09:00:00.000Z',
  stats: { trades: 21, win_rate_pct: 52.4, profit_factor: 1.31, max_drawdown_pct: 7.2,
    first_trade_at: '2026-09-01T10:00:00.000Z', last_trade_at: '2026-10-14T12:00:00.000Z',
    last_close_age_days: 54 },
  monthly: {}, equity_curve_idx: [], recent_trades: [], capital_events: 0,
});
const withAge = (age) => ({ ...PAYLOAD, stats: { ...PAYLOAD.stats, last_close_age_days: age } });

/** The hero's strip as `index.html` paints it, from `payload`. */
async function hero(payload, { recordAge = RecordAge } = {}) {
  const html = fs.readFileSync(path.join(PUB, 'index.html'), 'utf8');
  const marker = html.indexOf('// Honest hero:');
  assert.ok(marker > 0, 'the hero script is gone from index.html');
  const src = iife(html, '(function () {', marker);
  const host = { innerHTML: '', hidden: true, style: {} };
  const eb = { textContent: '', title: '', removeAttribute() {} };
  const window = { RC: { esc, fetchJSON: async () => ({ ok: true, data: payload }) } };
  if (recordAge) window.RecordAge = recordAge;
  const ctx = {
    window,
    document: {
      getElementById: (id) => (id === 'heroStats' ? host : null),
      querySelector: (sel) => (sel === '.hero .eyebrow span' ? eb : null),
    },
    T: (k, en) => en,
  };
  vm.createContext(ctx);
  vm.runInContext(src, ctx);
  for (let i = 0; i < 5; i += 1) await new Promise((r) => setImmediate(r));
  return host;
}

/** What `/track` writes beside its title, from `payload`. */
async function trackHeader(payload, { recordAge = RecordAge } = {}) {
  const html = fs.readFileSync(path.join(PUB, 'track.html'), 'utf8');
  const src = iife(html, '(async () => {');
  const els = new Map();
  const el = (id) => {
    if (!els.has(id)) {
      els.set(id, { id, textContent: '', innerHTML: '', hidden: false, style: {},
        classList: { add() {}, remove() {} }, setAttribute() {} });
    }
    return els.get(id);
  };
  const ctx = {
    window: recordAge ? { RecordAge: recordAge } : {},
    document: { getElementById: el },
    fetch: async () => ({ ok: true, status: 200, json: async () => payload }),
  };
  vm.createContext(ctx);
  vm.runInContext(src, ctx);
  for (let i = 0; i < 5; i += 1) await new Promise((r) => setImmediate(r));
  return el('genAt').textContent;
}

test('the hero prints the age in its muted line, beside the window', async () => {
  const host = await hero(PAYLOAD);
  assert.match(host.innerHTML, /<span class="muted small"[^>]*>[^<]*last close 54 days ago[^<]*<\/span>/,
    `the strip does not say how old its record is:\n${host.innerHTML}`);
  assert.match(host.innerHTML, /14 Oct 2026 UTC · last close 54 days ago/);
  assert.match((await hero(withAge(0))).innerHTML, /last close today/);
  assert.match((await hero(withAge(1))).innerHTML, /last close 1 day ago/);
  // The page prints the shared module's sentence, not a copy of its own.
  const marked = await hero(PAYLOAD, { recordAge: { lastCloseText: (d) => `AGE(${d})` } });
  assert.match(marked.innerHTML, /· AGE\(54\)/, 'the hero printed a sentence of its own');
});

test('the hero prints no age it does not have, and still paints the strip', async () => {
  const noAge = [withAge(null), { ...PAYLOAD, stats: { ...PAYLOAD.stats, last_close_age_days: undefined } }];
  for (const payload of noAge) {
    const host = await hero(payload);
    assert.match(host.innerHTML, /recorded trades/, 'the strip itself went missing');
    assert.doesNotMatch(host.innerHTML, /last close/);
  }
  // The age's script did not load: the strip paints without the age.
  const host = await hero(PAYLOAD, { recordAge: null });
  assert.match(host.innerHTML, /recorded trades/);
  assert.doesNotMatch(host.innerHTML, /last close/);
});

test('/track prints the same age beside "updated"', async () => {
  const line = await trackHeader(PAYLOAD);
  assert.match(line, /^updated .+ · last close 54 days ago$/, line);
  assert.match(await trackHeader(withAge(0)), / · last close today$/);
  const marked = await trackHeader(PAYLOAD, { recordAge: { lastCloseText: (d) => `AGE(${d})` } });
  assert.match(marked, / · AGE\(54\)$/, '/track printed a sentence of its own');
  // No age, or no module: "updated" alone, as before.
  for (const bare of [await trackHeader(withAge(null)), await trackHeader(PAYLOAD, { recordAge: null })]) {
    assert.match(bare, /^updated [^·]+$/, bare);
  }
});

test('both pages load the age sentence, undeferred, before the script that prints it', () => {
  for (const [page, marker] of [['index.html', '// Honest hero:'], ['track.html', '(async () => {']]) {
    const html = fs.readFileSync(path.join(PUB, page), 'utf8')
      .replace(/<!--[\s\S]*?-->/g, (m) => ' '.repeat(m.length));   // a commented-out tag loads nothing
    const at = html.indexOf(marker);
    assert.ok(at > 0, `${marker} is gone from ${page}`);
    const tags = [...html.matchAll(/<script[^>]*\bsrc="\/js\/record-age\.js(\?v=\d+)?"[^>]*>/g)];
    assert.equal(tags.length, 1, `${page} loads /js/record-age.js ${tags.length} times`);
    assert.match(tags[0][0], /^<script src="\/js\/record-age\.js\?v=\d+">$/,
      `${page}: ${tags[0][0]} (a deferred or async tag can run after the record has painted)`);
    assert.ok(tags[0].index < at, `${page} loads /js/record-age.js after the script that prints the age`);
  }
});

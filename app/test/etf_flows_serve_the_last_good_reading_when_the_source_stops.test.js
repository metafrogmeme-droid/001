'use strict';
/**
 * US SPOT CRYPTO ETF FLOWS: WHEN THE SOURCE STOPS ANSWERING, THE LAST GOOD
 * READING IS SERVED AND SAID TO BE STALE. NEVER A BLANK, NEVER A ZERO.
 *
 * On 7 December 2026 the Markets panel said "Couldn't load this panel".
 * `GET /api/market/etf-flows` answered 502 in under a second: SoSoValue had
 * moved its open API. Its current spec has one server,
 * `https://openapi.sosovalue.com`, needs an `x-soso-api-key` header on every
 * request and lists no v2 path. A request without a key gets 401
 * "API Key is invalid or does not exist". The reading still asked the old
 * keyless endpoint, and threw every cause away, so the log said nothing.
 *
 * These drive:
 *   - the request: the documented summary-history endpoint, with the key from
 *     SOSOVALUE_API_KEY, and no request at all without one;
 *   - each failure, named from a closed set of causes and logged as counts,
 *     never the key, the URL or the body;
 *   - the fallback: after a good read, a failed one serves the same figures
 *     marked stale, with when the source stopped answering. A refusing source
 *     is not asked again on every view, and a good read clears the mark. With
 *     no good read yet, the route still answers 502;
 *   - the panel and the chat card say "stale" and both times.
 *
 * The fallback lives in the process's memory, so a restart starts without it.
 */
process.env.JWT_SECRET = 'j'.repeat(64);
process.env.BOT_SYNC_SECRET = 's'.repeat(48);
delete process.env.DATABASE_URL;

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const vm = require('node:vm');
const express = require('express');

const etf = require('../lib/etf_flows');

const KEY = 'placeholder-key-7f3a';        // a stand-in, never a real key
const BODY_MARK = 'BODY-MARK-91c2';         // text a failed answer carries

/** A daily history in the source's v1 shape, newest first. */
function hist(rows) {
  return rows.map(([date, flow]) => ({ date, total_net_inflow: flow, total_value_traded: 1e9 }));
}

const BTC_WEEK = [['2026-12-04', 30e6], ['2026-12-03', 100e6], ['2026-12-02', 200e6],
  ['2026-12-01', -50e6], ['2026-11-30', 20e6]];
const ETH_WEEK = [['2026-12-04', -5e6], ['2026-12-03', 2e6]];

/** A clock the test moves by hand. */
function clock(ms) {
  const c = { t: ms };
  c.now = () => c.t;
  return c;
}

/** A source the test switches between answering and failing; it records each ask. */
function source() {
  const s = { mode: 'ok', calls: [] };
  s.fn = async (p, q) => {
    s.calls.push([p, { ...q }]);
    if (s.mode === 'ok') return q.symbol === 'BTC' ? hist(BTC_WEEK) : q.symbol === 'ETH' ? hist(ETH_WEEK) : null;
    if (s.mode === 'btc_only') {
      if (q.symbol === 'BTC') return hist(BTC_WEEK);
      throw etf.sourceError('timeout');
    }
    throw etf.sourceError(s.mode);
  };
  return s;
}

/** Collect what the module warns while `fn` runs. */
async function warned(fn) {
  const lines = [];
  const real = console.warn;
  console.warn = (...a) => { lines.push(a.map(String).join(' ')); };
  try { await fn(); } finally { console.warn = real; }
  return lines;
}

function reset() {
  etf.setClock(null);
  etf.setSosoFetcher(null);
}

// ── the request ──────────────────────────────────────────────────────────────

/** A response as `fetch` resolves it. */
function answer(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => (typeof body === 'string' ? JSON.parse(body) : body),
  };
}

/** Run `fn` with `global.fetch` and the key replaced, both restored after. */
async function withFetch(fake, key, fn) {
  const realFetch = global.fetch;
  const had = Object.prototype.hasOwnProperty.call(process.env, 'SOSOVALUE_API_KEY');
  const realKey = process.env.SOSOVALUE_API_KEY;
  global.fetch = fake;
  if (key == null) delete process.env.SOSOVALUE_API_KEY;
  else process.env.SOSOVALUE_API_KEY = key;
  try {
    await fn();
  } finally {
    global.fetch = realFetch;
    if (had) process.env.SOSOVALUE_API_KEY = realKey;
    else delete process.env.SOSOVALUE_API_KEY;
    reset();
  }
}

test('the read asks the documented v1 endpoint, by symbol, with the key from SOSOVALUE_API_KEY', async () => {
  const seen = [];
  await withFetch(async (url, init) => {
    seen.push({ url: String(url), init });
    const sym = new URL(String(url)).searchParams.get('symbol');
    return answer(200, { code: 0, message: 'success', data: sym === 'BTC' ? hist(BTC_WEEK) : hist(ETH_WEEK) });
  }, KEY, async () => {
    etf.setSosoFetcher(null);
    const r = await etf.getEtfFlows();
    assert.equal(r.total.assets_read, 3);
    assert.equal(r.assets.find((a) => a.key === 'btc').week.net_flow_usd, 300e6);
  });
  assert.equal(seen.length, 3, 'one ask per asset');
  assert.deepEqual(seen.map((s) => new URL(s.url).searchParams.get('symbol')), ['BTC', 'ETH', 'SOL']);
  for (const s of seen) {
    const u = new URL(s.url);
    assert.equal(`${u.origin}${u.pathname}`, 'https://openapi.sosovalue.com/openapi/v1/etfs/summary-history');
    assert.equal(u.searchParams.get('country_code'), 'US');
    assert.ok(Number(u.searchParams.get('limit')) >= 7, 'enough trading days to cover the week');
    assert.equal(s.init.method, 'GET');
    assert.equal(s.init.headers['x-soso-api-key'], KEY);
    assert.ok(s.init.signal, 'every ask has a deadline');
  }
});

test('with no key set, the source is not asked at all, and nothing read is no reading', async () => {
  for (const key of [null, '', '   ']) {
    const seen = [];
    await withFetch(async (url) => { seen.push(url); return answer(200, { code: 0, data: hist(BTC_WEEK) }); }, key, async () => {
      etf.setSosoFetcher(null);
      const lines = await warned(async () => {
        await assert.rejects(etf.getEtfFlows(), /ETF flows unavailable/);
      });
      assert.match(lines.join('\n'), /no_key ×3/, 'the log names the missing key as the cause');
    });
    assert.equal(seen.length, 0, `key ${JSON.stringify(key)}: a request without a key is one the source refuses`);
  }
});

test('each failure is named from a closed set: what the source did, not a guess', async () => {
  const abort = () => { throw Object.assign(new Error('This operation was aborted'), { name: 'AbortError' }); };
  const cases = [
    [() => answer(401, { code: 400101, message: 'API Key is invalid or does not exist' }), 'unauthorized'],
    [() => ({ ok: false, status: 403, json: async () => { throw new SyntaxError('Unexpected token <'); } }), 'forbidden'],
    [() => answer(429, { code: 402901, message: 'Too many requests' }), 'rate_limited'],
    [() => answer(502, null), 'source_error'],
    [() => answer(404, { code: 404, message: 'Not found' }), 'http_error'],
    [abort, 'timeout'],
    [() => { throw new TypeError('fetch failed'); }, 'network'],
    [() => ({ ok: true, status: 200, json: async () => { throw new SyntaxError('Unexpected token <'); } }), 'unreadable'],
    [() => answer(200, 'null'), 'unreadable'],
    [() => answer(200, { code: 400003, message: 'Invalid parameter: symbol' }), 'source_refusal'],
    [() => answer(200, { code: 0, message: 'success', data: null }), 'empty'],
  ];
  for (const [respond, kind] of cases) {
    await withFetch(async () => respond(), KEY, async () => {
      await assert.rejects(etf.sosoGetHttp('etfs/summary-history', { symbol: 'BTC', country_code: 'US' }),
        (e) => { assert.equal(e.kind, kind); return true; });
    });
  }
  assert.ok(cases.every(([, kind]) => etf.FAILURE_KINDS.includes(kind)));
  assert.equal(etf.sourceError('nonsense').kind, 'error', 'a cause outside the set is not invented');
});

test('a failed read is logged as its causes, once per change, never the key, the URL or the body', async () => {
  const c = clock(Date.UTC(2026, 11, 7, 10, 0));
  let status = 401;
  const lines = await warned(async () => {
    await withFetch(async () => answer(status, { code: 400101, message: `API Key is invalid ${BODY_MARK}` }), KEY, async () => {
      etf.setSosoFetcher(null);
      etf.setClock(c.now);
      await assert.rejects(etf.getEtfFlows());
      c.t += etf.FAIL_BACKOFF_MS + 1;
      await assert.rejects(etf.getEtfFlows());              // the same causes: no second line
      c.t += etf.FAIL_BACKOFF_MS + 1;
      status = 429;
      await assert.rejects(etf.getEtfFlows());              // a new cause: a new line
    });
  });
  assert.equal(lines.length, 2, lines.join('\n'));
  assert.match(lines[0], /^etf_flows: /);
  assert.match(lines[0], /unauthorized ×3/);
  assert.match(lines[1], /rate_limited ×3/);
  for (const line of lines) {
    for (const bad of [KEY, BODY_MARK, 'openapi.sosovalue.com', 'x-soso-api-key', 'http']) {
      assert.ok(!line.includes(bad), `the log line carries "${bad}": ${line}`);
    }
  }
});

// ── the fallback ─────────────────────────────────────────────────────────────

test('after a good read, a read that reached nothing serves the same figures, marked stale since it began', async () => {
  const s = source();
  const c = clock(Date.UTC(2026, 11, 7, 9, 55));
  try {
    etf.setSosoFetcher(s.fn);
    etf.setClock(c.now);
    const good = await etf.getEtfFlows();
    assert.equal(good.stale, undefined, 'a fresh reading carries no mark');
    assert.equal(good.fetched_at, '2026-12-07T09:55:00.000Z');

    c.t = Date.UTC(2026, 11, 7, 10, 6);                     // past the ten-minute cache
    s.mode = 'unauthorized';
    const lines = await warned(async () => {
      const st = await etf.getEtfFlows();
      assert.deepEqual(st.stale, { since: '2026-12-07T10:06:00.000Z' });
      const { stale, ...figures } = st;
      assert.deepEqual(figures, good, 'the figures are the last good reading, unchanged');
      assert.equal(st.fetched_at, '2026-12-07T09:55:00.000Z', 'it still says when its figures were read');
    });
    assert.match(lines.join('\n'), /serving the last good reading/);
    assert.equal(good.stale, undefined, 'the good reading itself is never marked');

    const asked = s.calls.length;
    c.t += 60_000;
    const again = await etf.getEtfFlows();
    assert.equal(s.calls.length, asked, 'a refusing source is not asked again on every view');
    assert.equal(again.stale.since, '2026-12-07T10:06:00.000Z');

    c.t += etf.FAIL_BACKOFF_MS;
    const later = await etf.getEtfFlows();
    assert.ok(s.calls.length > asked, 'asked again once the backoff is over');
    assert.equal(later.stale.since, '2026-12-07T10:06:00.000Z', 'the outage keeps the time it began');

    c.t += etf.FAIL_BACKOFF_MS + 1;
    s.mode = 'ok';
    const back = await warned(async () => {
      const fresh = await etf.getEtfFlows();
      assert.equal(fresh.stale, undefined, 'a good read clears the mark');
      assert.equal(fresh.fetched_at, new Date(c.t).toISOString());
    });
    assert.match(back.join('\n'), /answers again/);
  } finally {
    reset();
  }
});

test('a read that reached some assets is the current reading, never swapped for an older one', async () => {
  const s = source();
  const c = clock(Date.UTC(2026, 11, 7, 9, 55));
  try {
    etf.setSosoFetcher(s.fn);
    etf.setClock(c.now);
    await etf.getEtfFlows();
    c.t += 11 * 60_000;
    s.mode = 'btc_only';
    const r = await etf.getEtfFlows();
    assert.equal(r.stale, undefined);
    assert.deepEqual(r.assets.map((a) => a.read), [true, false, false], 'ETH is named unread, not filled from before');
    assert.equal(r.fetched_at, new Date(c.t).toISOString());
  } finally {
    reset();
  }
});

test('with no good read yet, a failure is no reading, and the source is not asked on every view', async () => {
  const s = source();
  const c = clock(Date.UTC(2026, 11, 7, 10, 0));
  try {
    etf.setSosoFetcher(s.fn);
    etf.setClock(c.now);
    s.mode = 'forbidden';
    await warned(async () => {
      await assert.rejects(etf.getEtfFlows(), /ETF flows unavailable/);
      const asked = s.calls.length;
      c.t += 30_000;
      await assert.rejects(etf.getEtfFlows(), /ETF flows unavailable/);
      assert.equal(s.calls.length, asked);
    });
  } finally {
    reset();
  }
});

test('setSosoFetcher forgets the last good reading and the outage', async () => {
  const s = source();
  const c = clock(Date.UTC(2026, 11, 7, 9, 55));
  try {
    etf.setSosoFetcher(s.fn);
    etf.setClock(c.now);
    await etf.getEtfFlows();
    etf.setSosoFetcher(async () => { throw etf.sourceError('network'); });
    await warned(async () => {
      await assert.rejects(etf.getEtfFlows(), /ETF flows unavailable/, 'no reading survives a new fetcher');
    });
  } finally {
    reset();
  }
});

// ── the route ────────────────────────────────────────────────────────────────

let server, base;

function get(p) {
  return new Promise((resolve, reject) => {
    const r = http.request(`${base}${p}`, { method: 'GET' }, (res) => {
      let d = '';
      res.on('data', (ch) => { d += ch; });
      res.on('end', () => resolve({ status: res.statusCode, headers: res.headers, data: d ? JSON.parse(d) : {} }));
    });
    r.on('error', reject);
    r.end();
  });
}

test.before(async () => {
  const app = express();
  app.use('/api/market', require('../routes/market'));
  await new Promise((res) => { server = app.listen(0, '127.0.0.1', res); });
  base = `http://127.0.0.1:${server.address().port}`;
});

test.after(() => {
  if (server) server.close();
  reset();
});

test('GET /api/market/etf-flows: a stale reading is a 200 that says so, cached a minute rather than five', async () => {
  const s = source();
  const c = clock(Date.UTC(2026, 11, 7, 9, 55));
  try {
    etf.setSosoFetcher(s.fn);
    etf.setClock(c.now);
    const ok = await get('/api/market/etf-flows');
    assert.equal(ok.status, 200);
    assert.equal(ok.data.stale, undefined);
    assert.equal(ok.headers['cache-control'], 'public, max-age=300');
    c.t += 11 * 60_000;
    s.mode = 'unauthorized';
    await warned(async () => {
      const st = await get('/api/market/etf-flows');
      assert.equal(st.status, 200);
      assert.equal(st.data.stale.since, '2026-12-07T10:06:00.000Z');
      assert.equal(st.data.total.net_flow_usd, 297e6, 'the last good figures (BTC 300M, ETH -3M)');
      assert.deepEqual({ ...st.data, stale: undefined }, { ...ok.data, stale: undefined });
      assert.equal(st.headers['cache-control'], 'public, max-age=60');
    });
  } finally {
    reset();
  }
});

// ── the panel and the card ───────────────────────────────────────────────────

const RAW = fs.readFileSync(path.join(__dirname, '..', 'public', 'js', 'dashboard.js'), 'utf8');

function panel() {
  const a = RAW.indexOf('// ── the ETF flows panel: renderer start ─');
  const b = RAW.indexOf('// ── the ETF flows panel: renderer end ─');
  assert.ok(a > 0 && b > a, 'the ETF panel renderer lost its markers; this harness slices between them');
  const ctx = {
    esc: (v) => String(v == null ? '' : v)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'),
    out: null,
  };
  vm.runInNewContext(RAW.slice(a, b) + '\nout = { etfPanelHtml, etfWhen };', ctx, { timeout: 5000 });
  return ctx.out;
}

test('the panel says stale, since when, and when its figures were read; a fresh reading says neither', () => {
  const { etfPanelHtml } = panel();
  const d = etf.buildEtfFlows({ btc: { hist: hist(BTC_WEEK) } }, Date.UTC(2026, 11, 7, 9, 55));
  const fresh = etfPanelHtml(d);
  assert.ok(!fresh.includes('chip--warn'), 'a fresh reading carries no stale chip');
  assert.ok(!/has not answered/.test(fresh));
  const html = etfPanelHtml({ ...d, stale: { since: '2026-12-07T10:06:00.000Z' } });
  assert.match(html, /<span class="chip chip--warn">stale<\/span>/);
  assert.match(html, /has not answered since 7 Dec 10:06 UTC/);
  assert.match(html, /read 7 Dec 09:55 UTC/);
  assert.match(html, /class="num up">\+\$300\.0M/, 'the figures are still drawn');
  const junk = etfPanelHtml({ ...d, fetched_at: null, stale: { since: '<b>x</b>' } });
  assert.match(junk, /has not answered since —/);
  assert.ok(!/Invalid Date|NaN|<b>x<\/b>/.test(junk), 'an unreadable time is a dash, never "Invalid Date"');
});

test('the panel and the card write a time the same way', () => {
  const { etfWhen } = panel();
  const table = ['2026-12-07T10:06:00.000Z', '2026-01-01T00:00:00Z', '2026-12-31T23:59:59.999Z',
    '2026-03-09T07:05:00+02:00', '', '  ', null, undefined, 'garbage', 0, 1765101960000, true, {}];
  const diff = table.filter((v) => etfWhen(v) !== etf.whenUtc(v)).map((v) => [v, etfWhen(v), etf.whenUtc(v)]);
  assert.deepEqual(diff, []);
  assert.equal(etf.whenUtc('2026-03-09T07:05:00+02:00'), '9 Mar 05:05 UTC');
  assert.equal(etf.whenUtc(1765101960000), '—', 'a number is not a time this payload carries');
});

test('the chat card says stale on its first line, the line the Telegram caption keeps', async () => {
  const s = source();
  const c = clock(Date.UTC(2026, 11, 7, 9, 55));
  try {
    etf.setSosoFetcher(s.fn);
    etf.setClock(c.now);
    const fresh = await etf.etfChatCard();
    assert.ok(!/stale/.test(fresh.reply_html), 'a fresh card says nothing about staleness');
    c.t += 11 * 60_000;
    s.mode = 'network';
    await warned(async () => {
      const card = await etf.etfChatCard();
      const first = card.reply_html.split('<br>')[0];
      assert.match(first, /stale/);
      assert.match(first, /since 7 Dec 10:06 UTC/);
      assert.match(first, /read 7 Dec 09:55 UTC/);
      assert.equal(card.data.stale.since, '2026-12-07T10:06:00.000Z');
    });
  } finally {
    reset();
  }
});

'use strict';
// The route module carries `optionalAuth`, and app/auth.js refuses to load
// without a signing secret. No database: the route reads one committed file.
process.env.JWT_SECRET = process.env.JWT_SECRET || 'j'.repeat(64);
delete process.env.DATABASE_URL;

const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const express = require('express');

const {
  CANONICAL_URL,
  loadRegister,
  renderStrategiesPage,
} = require('../lib/strategies_register');
const strategiesRoute = require('../routes/strategies_register');

const CANONICAL_SHA256 = '0a6eb9456405de6cd44b3a73a4db662533e9c9eecf4c0ed3eedaebd465bef683';

test('register.json SHA-256 matches canonical Phase 1 digest', () => {
  const { sha256 } = loadRegister();
  assert.equal(sha256, CANONICAL_SHA256);
});

test('GET /strategies renders HTTP 200 with all 11 cards, canonical/OG tags, disclaimers, and exact metrics', async () => {
  // Mounted as app/server.js mounts it: the JSON is the module's router.
  const app = express();
  app.get('/strategies', strategiesRoute.pageHandler);
  app.use('/api/strategies-register', strategiesRoute);

  const server = http.createServer(app);
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();

  try {
    const res = await fetch('http://127.0.0.1:' + port + '/strategies');
    assert.equal(res.status, 200);
    const html = await res.text();

    assert.ok(html.includes('<link rel="canonical" href="' + CANONICAL_URL + '">'));
    assert.ok(html.includes('<meta property="og:url" content="' + CANONICAL_URL + '">'));
    assert.match(html, /<meta property="og:title" content="RUNECLAW Top-10 Strategy Register/);
    assert.match(html, /<meta property="og:description" content="[^"]*Not financial advice."/);
    assert.equal(html.toLowerCase().includes('mule.page'), false);
    assert.equal(html.toLowerCase().includes('ai edge'), false);
    assert.equal(/safe/i.test(html), false);
    assert.equal(/scam/i.test(html), false);

    assert.ok(html.includes('backtest ≠ live'));
    assert.ok(html.includes('Not financial advice'));
    assert.ok(html.includes('N = 1,218'));
    assert.ok(html.includes(CANONICAL_SHA256));

    const { data: reg } = loadRegister();
    const allCards = [reg.live_reference, ...reg.top_10];
    assert.equal(allCards.length, 11);

    for (const card of allCards) {
      assert.ok(html.includes('data-strategy-id="' + card.id + '"'), 'missing card ' + card.id);
      const rm = card.ranking_metrics;
      assert.ok(html.includes(rm.n_days + ' days'), 'missing n_days for ' + card.id);
      assert.ok(html.includes(rm.date_start_utc), 'missing start date for ' + card.id);
      assert.ok(html.includes(rm.date_end_utc), 'missing end date for ' + card.id);
      assert.ok(html.includes(Number(rm.net_sharpe).toFixed(2)), 'missing net_sharpe for ' + card.id);
      assert.ok(html.includes(Number(rm.max_dd_pct).toFixed(2)), 'missing max_dd_pct for ' + card.id);
    }

    const apiRes = await fetch('http://127.0.0.1:' + port + '/api/strategies-register');
    assert.equal(apiRes.status, 200);
    assert.equal(apiRes.headers.get('x-register-sha256'), CANONICAL_SHA256);
    const body = await apiRes.json();
    assert.equal(body.sha256, CANONICAL_SHA256);
    assert.equal(body.register.top_10.length, 10);
  } finally {
    server.close();
  }
});

test('the JSON route is a router that answers a signed-out caller and one with an unreadable session alike', async () => {
  // A router, not a bare handler: server.js registers nothing under /api/
  // itself (scripts/guard_lint.py, server-js-serves-pages-not-data).
  assert.equal(typeof strategiesRoute.use, 'function');
  assert.equal(typeof strategiesRoute.handle, 'function');

  const app = express();
  app.use('/api/strategies-register', strategiesRoute);
  const server = http.createServer(app);
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const url = 'http://127.0.0.1:' + server.address().port + '/api/strategies-register';

  try {
    const anon = await fetch(url);
    assert.equal(anon.status, 200);
    const anonBody = await anon.json();
    assert.equal(anonBody.sha256, CANONICAL_SHA256);

    // `optionalAuth` identifies and never refuses: a token that does not
    // verify is an anonymous caller, and the public answer is the same one.
    const stale = await fetch(url, { headers: { Authorization: 'Bearer not-a-session' } });
    assert.equal(stale.status, 200);
    assert.deepEqual(await stale.json(), anonBody);

    // Read-only: the router declares GET and nothing else.
    const post = await fetch(url, { method: 'POST' });
    assert.equal(post.status, 404);
  } finally {
    server.close();
  }
});

test('app/server.js mounts the JSON route as a router and registers no /api/strategies-register route itself', () => {
  const fs = require('node:fs');
  const path = require('node:path');
  const { codeOnly } = require('./helpers/code_only');
  const src = codeOnly(fs.readFileSync(path.join(__dirname, '..', 'server.js'), 'utf8'));
  assert.match(src, /app\.use\(\s*'\/api\/strategies-register'\s*,/);
  assert.doesNotMatch(src, /app\.(?:get|post|put|delete|patch)\(\s*'\/api\/strategies-register'/);
});

test('renderStrategiesPage output is deterministic', () => {
  assert.equal(renderStrategiesPage(), renderStrategiesPage());
});

test('GET /strategies and /api/strategies-register strip private host/account/path details and show per-card DSR N = 1,218', () => {
  const { renderStrategiesPage, buildPublicRegisterPayload } = require('../lib/strategies_register');
  const html = renderStrategiesPage();
  const payload = buildPublicRegisterPayload();
  const apiText = JSON.stringify(payload);

  const forbidden = ['6409', 'uid6409', 'VPS 1', 'VPS 2', 'PID ', '/workspace/', '-77.712633', '574 closed', 'mule.page'];
  for (const token of forbidden) {
    assert.ok(!html.includes(token), `HTML must not leak private/forbidden token: ${token}`);
    assert.ok(!apiText.includes(token), `API JSON must not leak private/forbidden token: ${token}`);
  }

  const allCards = [payload.live_reference, ...payload.top_10];
  assert.equal(allCards.length, 11);
  for (const card of allCards) {
    assert.ok(card.dsr_display.includes('N = 1,218'), `${card.id} must include N = 1,218 in dsr_display`);
    assert.ok(html.includes(`data-strategy-id="${card.id}"`), `HTML must render ${card.id}`);
  }
  const dsrCellMatches = html.match(/DSR \(N = 1,218\)/g) || [];
  assert.equal(dsrCellMatches.length, 11, 'Every one of the 11 strategy cards must render a DSR (N = 1,218) metric cell');
});

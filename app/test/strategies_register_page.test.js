'use strict';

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
  const app = express();
  app.get('/strategies', strategiesRoute.pageHandler);
  app.get('/api/strategies-register', strategiesRoute.apiHandler);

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

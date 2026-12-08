'use strict';
/**
 * The live v2.1 bot is a card on the Agents tab (Patrick, 7 Dec 2026: "We
 * need the v2.1 on it also and order this").
 *
 * The card is made from the answer the v2.1 board already reads, GET
 * /api/signals/v21, and from nothing else: no new door and no key. That
 * answer holds the board's reading and the recipe. It holds no trade record,
 * and no fill, closed trade or return on this website is tied to v2.1. So
 * the card's six readings say "not measured" and the card says why: not a
 * dash, which reads as a zero, and not a figure borrowed from another book.
 * It is not offered for follow, because the follow door refuses an id
 * outside the catalogue (and this one is not even a slug it accepts).
 *
 * Driven, not scanned: the fixture's reading goes through the website's own
 * board code (lib/v21_signals.js, lib/signal_access.js) to the answer the
 * door gives a visitor and a member. The dashboard's own card renderer and
 * the Agents panel's own loader draw it, lifted out of dashboard.js (the
 * renderer between its markers, the loader by the shared walk of
 * renderPanel calls) with the real strict read from app.js.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const APP = path.join(__dirname, '..');
const PUB = path.join(APP, 'public');
const DASH_RAW = fs.readFileSync(path.join(PUB, 'js', 'dashboard.js'), 'utf8');
const APP_JS = fs.readFileSync(path.join(PUB, 'js', 'app.js'), 'utf8');
const DASH_HTML = fs.readFileSync(path.join(PUB, 'dashboard.html'), 'utf8');
const V21 = require('../lib/v21_signals');
const Access = require('../lib/signal_access');
const Board = require('../public/js/v21-board-model.js');
const Lineup = require('../public/js/agent-lineup.js');
const Score = require('../public/js/agent-scorecard.js');
const Theatre = require('../public/js/equity-theatre-model.js');
const PanelErrorModel = require('../public/js/panel-error-model.js');
const { codeOnly } = require('./helpers/code_only');
const { loaderBodies } = require('./helpers/loaders');
const { blockBetween } = require('./helpers/block');

const SNAP = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures', 'v21_snapshot.json'), 'utf8')).snapshot;
const wire = (v) => JSON.parse(JSON.stringify(v));

/** What GET /api/signals/v21 answers (routes/signals.js), from the fixture's reading. */
function boardAnswer(who, nowMs = SNAP.now_ms) {
  const reading = V21.readBoard({ v21: SNAP }, true, nowMs);
  assert.notEqual(reading.state, 'unreadable', 'the fixture is a reading this build can read');
  return wire({ state: reading.state, v21: Access.v21BoardFor(who === 'member', reading.board) });
}
const ABSENT = { state: 'absent', v21: null };
const STALE_AT = SNAP.fresh_until_ms + 60000;

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"]/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;',
  }[c]));
}

// The rules every public line on this page keeps: no dollar figure, never
// "safe" or "scam", and no token of ours.
function assertPublicWording(html, label) {
  assert.doesNotMatch(html, /\$/, `${label}: a dollar sign`);
  assert.doesNotMatch(html, /\b(?:un|fail-?)?safe/i, `${label}: "safe"`);
  assert.doesNotMatch(html, /scam/i, `${label}: "scam"`);
  assert.doesNotMatch(html, /RCLAW|\$CLAW|\btoken\b/i, `${label}: a token`);
}

// ── the dashboard's own code, lifted out ─────────────────────────────────────

const MUST_READ = (() => {
  const from = APP_JS.indexOf('  function mustRead(r) {');
  assert.ok(from > 0, 'app.js keeps the strict read');
  return APP_JS.slice(from, APP_JS.indexOf('\n  }\n', from) + 4);
})();
const PNL_CLASS = blockBetween(APP_JS, '  function pnlClass(n) {', '  function fmtAgo(iso) {', { min: 40 });
const SCORE_BLOCK = blockBetween(DASH_RAW, '// ── agent scorecard: six readings, one grid',
  '// ── agent scorecard: renderer end', { min: 400 });
const CARD_BLOCK = blockBetween(DASH_RAW, '// ── agent card: start', '// ── agent card: end', { min: 400 });
const AGENTS_LOADER = (() => {
  const blanked = codeOnly(DASH_RAW);
  const found = loaderBodies(blanked).filter((p) => p.target === "C('agents')");
  assert.equal(found.length, 1, 'one Agents panel');
  return found[0].body;
})();

/**
 * A page with the dashboard's card renderer and the Agents panel's loader.
 * `answers` maps a path to what fetchJSON resolves (or an Error it throws).
 */
function page({ loggedIn = false, follows = [], answers = {} } = {}) {
  const ctx = {
    window: { AgentScorecard: Score, AgentLineup: Lineup, PanelErrorModel },
    PanelErrorModel,
    esc,
    T: (key, text) => text,
    TF: (key, text, vars) => text.replace(/\{(\w+)\}/g, (m, k) => String(vars[k])),
    LOGGED_IN: loggedIn,
    _agentFollows: new Set(follows),
    _botStrat: { slug: null },
    agentCards: [],
    asked: [],
    panels: [],
    String, Number, Error, Array, Object, Set, Math, JSON, Promise, isFinite,
  };
  ctx.C = (id) => ({ id: `c-${id}` });
  ctx.renderPanel = (el, loader, opts) => { ctx.panels.push({ el, loader, opts }); };
  ctx.fetchJSON = async (url, opts) => {
    ctx.asked.push({ url, opts: wire(opts === undefined ? null : opts) });
    const answer = answers[url];
    assert.ok(answer !== undefined, `the test gave ${url} no answer`);
    if (answer instanceof Error) throw answer;
    return answer;
  };
  vm.runInNewContext(`${PNL_CLASS}\n${MUST_READ}\nglobalThis.pnlClass = pnlClass;\nglobalThis.mustRead = mustRead;`, ctx);
  ctx.ddLabel = (kind) => `<span class="muted small">${esc(Theatre.kind(kind).short.en)}</span>`;
  vm.runInNewContext(`${SCORE_BLOCK}\n${CARD_BLOCK}\nglobalThis.agentCardHtml = agentCardHtml;`, ctx);
  return ctx;
}
const answered = (status, data) => ({ ok: status >= 200 && status < 300, status, data, unreadable: false });

/** The Agents panel's loader, run once on `answers`. */
async function agentsPanel(opts) {
  const p = page(opts);
  vm.runInNewContext(AGENTS_LOADER, p);
  assert.equal(p.panels.length, 1, 'the Agents panel is drawn once');
  return { p, html: await p.panels[0].loader(), opts: p.panels[0].opts };
}

/** One card's markup, by its data-agent id. */
function cardOf(html, id) {
  const open = html.indexOf(`<article class="panel" data-agent="${esc(id)}"`);
  assert.ok(open >= 0, `no card for ${id}`);
  const close = html.indexOf('</article>', open);
  return html.slice(open, close + '</article>'.length);
}
const order = (html) => [...html.matchAll(/<article class="panel" data-agent="([^"]+)"/g)].map((m) => m[1]);

/** The six reading cells: label and printed value, in grid order. */
function readingsOf(html) {
  const re = /<div class="agent-metric" data-metric="([^"]+)"[^>]*>([\s\S]*?)<\/div>/g;
  return [...html.matchAll(re)].map((m) => ({
    label: m[1],
    value: (/data-metric-value[^>]*>([^<]*)</.exec(m[2]) || [])[1],
  }));
}

// ── the live card ────────────────────────────────────────────────────────────

test('the live card is made from the answer the v2.1 board reads, for a visitor and a member', () => {
  const crypto = SNAP.recipe.crypto.symbols.length;
  const other = SNAP.recipe.non_crypto.symbols.length;
  for (const who of ['visitor', 'member']) {
    const a = Lineup.liveV21Agent(boardAnswer(who));
    assert.equal(a.id, Lineup.V21_ID);
    assert.equal(a.live, true);
    assert.equal(a.name, 'v2.1');
    assert.equal(a.how, SNAP.recipe.lines[0], 'the recipe\'s own first line');
    assert.equal(a.markets, crypto + other);
    assert.deepEqual(a.board, { state: 'read', as_of_ms: SNAP.as_of_ms });
    // The follow rule's own word for "not offered", no bot, no frozen run.
    assert.equal(a.copy_follow, false);
    assert.equal(Score.followOffer(a), 'withheld');
    assert.equal(a.live_runs, false);
    assert.equal(a.scorecard, null);
    assert.equal(Lineup.isLive(a), true);
  }
});

test('a reading that is not current, no reading, and a failed read are each said', () => {
  const stale = Lineup.liveV21Agent(boardAnswer('visitor', STALE_AT));
  assert.deepEqual(stale.board, { state: 'stale', as_of_ms: SNAP.as_of_ms });
  assert.equal(stale.how, SNAP.recipe.lines[0]);

  const absent = Lineup.liveV21Agent(ABSENT);
  assert.deepEqual(absent.board, { state: 'absent', as_of_ms: null });
  assert.equal(absent.markets, null);

  // A failed read, the door's refusal, and bodies the door never gives.
  const failed = [null, undefined, { error: 'v21_unavailable' }, { state: 'read', v21: {} },
    { state: 'read' }, 'read', { state: 'live', v21: boardAnswer('visitor').v21 }];
  for (const body of failed) {
    const a = Lineup.liveV21Agent(body);
    assert.equal(a.board.state, 'unreadable', JSON.stringify(body));
    assert.equal(a.markets, null);
    assert.equal(a.id, Lineup.V21_ID, 'the card is still drawn');
  }

  const p = page();
  const lines = new Map();
  for (const [state, a] of [['read', Lineup.liveV21Agent(boardAnswer('visitor'))], ['stale', stale],
    ['absent', absent], ['unreadable', Lineup.liveV21Agent(null)]]) {
    const html = p.agentCardHtml(a);
    const line = (new RegExp(`data-v21-board="${state}"[^>]*>([^<]+)<`).exec(html) || [])[1];
    assert.ok(line, `${state}: the board line is drawn`);
    lines.set(state, line);
    // Whatever the board said, the record is the same sentence and the same six cells.
    assert.deepEqual(readingsOf(html).map((r) => r.value), Array(6).fill('not measured'), state);
  }
  const when = Board.dayClockText(SNAP.as_of_ms);
  assert.match(lines.get('read'), new RegExp(`15m close on ${when}`));
  assert.match(lines.get('stale'), /not current/);
  assert.match(lines.get('stale'), new RegExp(when));
  assert.equal(lines.get('absent'), esc(Board.ABSENT_TEXT));
  assert.match(lines.get('unreadable'), /could not be read/);
  assert.equal(new Set(lines.values()).size, 4, 'four states, four sentences');
});

test('the live card is drawn in the lineup\'s format, with v2.1\'s data and no invented figure', () => {
  for (const loggedIn of [false, true]) {
    const p = page({ loggedIn });
    const html = p.agentCardHtml(Lineup.liveV21Agent(boardAnswer(loggedIn ? 'member' : 'visitor')));
    const label = loggedIn ? 'member' : 'visitor';
    // No risk level is claimed, so no risk colour: the border is neutral.
    assert.match(html, /^<article class="panel" data-agent="v2\.1-live" style="border-top:3px solid var\(--text-3\);/);
    assert.match(html, /<b style="font-size:var\(--fs-lg\)">v2\.1<\/b>/);
    // Labelled live, with its venue and the markets its recipe reads.
    assert.match(html, /<span class="chip" data-live="v2\.1"[^>]*>● Live<\/span>/);
    assert.match(html, />Bitget<\/span>/);
    assert.match(html, />26 markets<\/span>/);
    assert.ok(html.includes(`<b>How it trades:</b> ${esc(SNAP.recipe.lines[0])}`), `${label}: the recipe line`);
    // The six readings of every card, each one not measured, and why.
    assert.deepEqual(readingsOf(html), ['Return', 'Profit factor', 'Win rate', 'Max DD', 'Sharpe', 'Trades']
      .map((k) => ({ label: k, value: 'not measured' })));
    assert.match(html, /data-record="not-measured"[^>]*>No trade record on this website is tied to v2\.1/);
    assert.doesNotMatch(html, /Frozen backtest|No track record published|—/, `${label}: no backtest line, no dash`);
    // Its links: the board (also its public page, the card's ↗) and the leaderboard.
    assert.match(html, /<a href="#signals\/v21" title="Public shareable page"[^>]*aria-label="Public page for v2\.1">↗<\/a>/);
    assert.match(html, /href="#signals\/v21"[^>]*data-live-link="board"/);
    assert.match(html, /href="#leaderboard"[^>]*data-live-link="leaderboard"/);
    // The follow rule's chip, and none of the doors a catalogue card opens.
    assert.match(html, /<span class="chip" data-follow="withheld">Not offered for follow\.<\/span>/);
    for (const door of ['data-agentfollow', 'data-agentunfollow', 'data-agentlab', 'data-botstrat', 'data-agentask', 'href="/agents/']) {
      assert.ok(!html.includes(door), `${label}: ${door}`);
    }
    assertPublicWording(html, label);
  }
});

test('a catalogue card is drawn as it was', () => {
  const agent = {
    id: 'dip-sniper', name: 'Dip Sniper', icon: '🎯', tagline: 'Buys the dip.', how: 'RSI below 30 on 1h.',
    risk: 'tight', risk_label: '🟢 Tight', regime: 'Range', horizon: 'Hours', live_runs: true,
    copy_follow: true, copy_follow_reason: 'offered', followers: 3,
    scorecard: { metrics: { total_return_pct: 4.2, profit_factor: 1.6, win_rate: 0.55, max_drawdown_pct: 6.1,
      sharpe_ratio: 1.1, total_trades: 40 }, dataset: 'frozen-1', bars: 1500 },
  };
  const visitor = page().agentCardHtml(agent);
  const member = page({ loggedIn: true }).agentCardHtml(agent);
  for (const html of [visitor, member]) {
    assert.match(html, /^<article class="panel" data-agent="dip-sniper" style="border-top:3px solid var\(--up\)/);
    assert.match(html, /<a href="\/agents\/dip-sniper" title="Public shareable page"/);
    assert.match(html, /data-agentlab="dip-sniper"[^>]*>Reproduce in Lab</);
    assert.match(html, /data-agentask="Dip Sniper"[^>]*>Ask the agent</);
    assert.match(html, /<b>How it trades:<\/b> RSI below 30 on 1h\./);
    assert.match(html, /Frozen backtest · frozen-1 · 1500 bars/);
    assert.equal(readingsOf(html).find((r) => r.label === 'Profit factor').value, '1.60');
    assert.ok(!html.includes('data-live'), 'no live label on a catalogue card');
  }
  assert.ok(!visitor.includes('data-agentfollow') && !visitor.includes('data-botstrat'), 'a visitor has no follow or bot');
  assert.match(member, /data-agentfollow="dip-sniper"[^>]*>\+ Follow</);
  assert.match(member, /data-botstrat="dip-sniper"/);
});

// ── the Agents panel ─────────────────────────────────────────────────────────

const CATALOGUE = [
  { id: 'full-scan', name: 'Full Scan', how: 'Every detector.', copy_follow: false, copy_follow_reason: 'below_one',
    scorecard: { metrics: { profit_factor: 0.19, total_trades: 14 } } },
  { id: 'alt-sweep', name: 'ALT Sweep', how: 'Alts.', copy_follow: false, copy_follow_reason: 'no_verdict' },
  { id: 'momentum-hunter', name: 'Momentum Hunter', how: 'Breakouts.', copy_follow: true,
    scorecard: { metrics: { profit_factor: 1.3, total_trades: 22 } } },
  { id: 'dip-sniper', name: 'Dip Sniper', how: 'Dips.', copy_follow: true,
    scorecard: { metrics: { profit_factor: 1.9, total_trades: 31 } } },
];
const CATALOGUE_ANSWER = answered(200, { agents: CATALOGUE, note: 'Verified results are on the leaderboard.' });

test('the Agents panel draws v2.1 first, then the offered agents, then the rest', async () => {
  const { p, html, opts } = await agentsPanel({
    answers: { '/api/public/strategies': CATALOGUE_ANSWER, '/api/signals/v21': answered(200, boardAnswer('visitor')) },
  });
  assert.deepEqual(order(html), [Lineup.V21_ID, 'dip-sniper', 'momentum-hunter', 'full-scan', 'alt-sweep']);
  // The board is asked as the board panel asks it, and the catalogue as before.
  assert.deepEqual(p.asked.find((q) => q.url === '/api/signals/v21').opts, { timeoutMs: 7000 });
  assert.deepEqual(p.asked.find((q) => q.url === '/api/public/strategies').opts, { timeoutMs: 16000, auth: false });
  assert.match(cardOf(html, Lineup.V21_ID), /data-v21-board="read"/);
  assert.match(html, /<a href="#leaderboard">leaderboard<\/a>/, 'the catalogue note keeps its link');
  assert.deepEqual(p.agentCards.map((a) => a.id), CATALOGUE.map((a) => a.id), 'the Lab lookup holds the catalogue');
  assert.equal(opts.timeoutMs, 18000);
  assertPublicWording(cardOf(html, Lineup.V21_ID), 'panel');
});

test('a board with no reading, or one that cannot be read, leaves the catalogue standing and the live card says which', async () => {
  for (const [board, said] of [
    [new Error('network down'), 'unreadable'],
    [answered(503, { error: 'v21_unavailable' }), 'unreadable'],
    [answered(200, { state: 'read', v21: { rows: 'x' } }), 'unreadable'],
    [{ ok: true, status: 200, data: null, unreadable: true }, 'unreadable'],
    [answered(200, ABSENT), 'absent'],
  ]) {
    const { html } = await agentsPanel({
      answers: { '/api/public/strategies': CATALOGUE_ANSWER, '/api/signals/v21': board },
    });
    assert.deepEqual(order(html), [Lineup.V21_ID, 'dip-sniper', 'momentum-hunter', 'full-scan', 'alt-sweep'], said);
    const live = cardOf(html, Lineup.V21_ID);
    assert.match(live, new RegExp(`data-v21-board="${said}"`));
    assert.deepEqual(readingsOf(live).map((r) => r.value), Array(6).fill('not measured'));
  }
});

test('a catalogue that cannot be read is the panel\'s error, as it was', async () => {
  await assert.rejects(agentsPanel({
    answers: { '/api/public/strategies': answered(500, { error: 'x' }), '/api/signals/v21': answered(200, ABSENT) },
  }), /panel read failed/);
  const bridge = await agentsPanel({
    answers: { '/api/public/strategies': answered(503, {}), '/api/signals/v21': answered(200, ABSENT) },
  });
  assert.match(bridge.html, /needs the bot's analysis bridge/);
});

test('a member\'s follows are read, and the live card still offers no follow', async () => {
  const { html } = await agentsPanel({
    loggedIn: true,
    answers: {
      '/api/public/strategies': CATALOGUE_ANSWER,
      '/api/signals/v21': answered(200, boardAnswer('member')),
      '/api/copy': answered(200, { following: ['dip-sniper'] }),
    },
  });
  assert.match(cardOf(html, 'dip-sniper'), /data-agentfollow="dip-sniper"[^>]*>✓ Following</);
  assert.match(cardOf(html, 'momentum-hunter'), /data-agentfollow="momentum-hunter"[^>]*>\+ Follow</);
  assert.match(cardOf(html, 'full-scan'), /data-follow="withheld">Not offered for follow\. Profit factor is below 1/);
  const live = cardOf(html, Lineup.V21_ID);
  assert.match(live, /data-follow="withheld">Not offered for follow\.</);
  assert.ok(!live.includes('data-agentfollow') && !live.includes('data-botstrat'));
});

test('the page loads the lineup after the models it reads and before the dashboard', () => {
  const at = (file) => {
    const i = DASH_HTML.indexOf(`<script src="/js/${file}?v=`);
    assert.ok(i > 0, `${file} is loaded`);
    return i;
  };
  assert.ok(at('agent-scorecard.js') < at('agent-lineup.js'));
  assert.ok(at('v21-board-model.js') < at('agent-lineup.js'));
  assert.ok(at('agent-lineup.js') < at('dashboard.js'));
});

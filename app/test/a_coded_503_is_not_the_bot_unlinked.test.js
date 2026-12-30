'use strict';
/**
 * A 503 with a code is not "this site is not connected to the trading bot".
 *
 * `js/panel-error-model.js` read every 503 whose code it did not know as the
 * website's own `isConfigured()` refusal: "This site is not connected to the
 * trading bot — the operator needs to finish that setup", and no Retry. Most
 * routes that answer 503 with a code are saying something else: their own
 * read failed. On the Signals view, `GET /api/signals/stats` and
 * `GET /api/signals/analytics` answer a database failure with
 * `signal_stats_unavailable` and `signal_analytics_unavailable`, the two
 * panels read them strictly, and both said the bot was not connected. So did
 * the 90m board (`v21_90m_unavailable`), the mind-stream
 * (`feed_unavailable`), the report panels (`reports_unavailable`), and every
 * signed-in panel whenever authMiddleware could not read the session check
 * (`auth_unavailable`). The 503s were honest, the panels' reading of them was
 * not, and the sentence named a cause nobody had measured.
 *
 * Three codes had been given rows one at a time (`starting`,
 * `signal_stream_unavailable`, `v21_unavailable`), and the next route
 * repeated the defect each time. The model now sends a 503 with a code it
 * does not know to the generic sentence and Retry, as it does every other
 * unrecognised code. A 503 with no code keeps the unlinked sentence: that is
 * how most `isConfigured()` refusals are sent (`{error: 'Not configured'}`,
 * prose, which `codeOf` reads as no code).
 *
 * THIS FILE IS THE LIST. Every literal code the website sends with a 503 is
 * either a row in BY_CODE or named below with the files that send it and the
 * reason the generic sentence is the right one. Both directions fail: a new
 * code is unlisted, and a listed code no file sends any more is stale. A code
 * that means "the bot is not linked" goes in NOT_LINKED and needs its row.
 *
 * What the census reads: `status(503).json({ error: '<code>' ...` and
 * `{ status: 503, error: '<code>' }` (also with the error inside `data:` or
 * `body:`), in app/server.js, app/auth.js, app/db.js, app/proxy.js,
 * app/routes and app/lib, with comments stripped. What it cannot read: a code
 * held in a variable or a table (routes/pi_testnet_a2u.js's STATUSES), built
 * from a template (routes/memeclaw.js's `${what}_unavailable`, billing's
 * `'bot_status_' + n`), or passed to a helper (lib/duel_chips.js's
 * `no(503, ...)`). Those land on the generic sentence too, which names no
 * cause, and no dashboard panel reads any of them. Nor does it read a class
 * name: the two relays to the analysis bridge (routes/lab.js,
 * routes/chart_patterns.js) send `BridgeOffline` with their 503, which
 * `codeOf` does not read as a code. The Lab panel answers its 503 itself
 * before mustRead, and the Patterns tab draws its own unavailable state.
 */

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const M = require('../public/js/panel-error-model');
const { codeOnly } = require('./helpers/code_only');

const APP = path.join(__dirname, '..');
const ROOT = path.join(APP, '..');
const UNLINKED_KEY = 'dd.err_bot_unlinked';

function serverFiles() {
  const out = ['server.js', 'auth.js', 'db.js', 'proxy.js'].map((f) => path.join(APP, f));
  for (const dir of ['routes', 'lib']) {
    (function walk(d) {
      for (const e of fs.readdirSync(d, { withFileTypes: true })) {
        const p = path.join(d, e.name);
        if (e.isDirectory()) walk(p);
        else if (e.name.endsWith('.js')) out.push(p);
      }
    }(path.join(APP, dir)));
  }
  return out;
}

// The value must be the whole literal: `'bot_status_' + n` is not a code.
const FORMS = [
  /\bstatus\(\s*503\s*\)\s*\.json\(\s*\{\s*error\s*:\s*(['"])([a-z][a-z0-9_]*)\1\s*[,}]/g,
  /\bstatus\s*:\s*503\s*,\s*(?:(?:data|body)\s*:\s*\{\s*)?error\s*:\s*(['"])([a-z][a-z0-9_]*)\1\s*[,}]/g,
];

/** code -> sorted list of repo-relative files that send it with a 503. */
function census() {
  const seen = new Map();
  for (const f of serverFiles()) {
    const src = codeOnly(fs.readFileSync(f, 'utf8'));
    const rel = path.relative(ROOT, f).split(path.sep).join('/');
    for (const re of FORMS) {
      for (const m of src.matchAll(re)) {
        if (!seen.has(m[2])) seen.set(m[2], new Set());
        seen.get(m[2]).add(rel);
      }
    }
  }
  return new Map([...seen].map(([c, s]) => [c, [...s].sort()]));
}

const SENT = census();

// ── the codes that mean the bot is not linked ───────────────────────────────
// Each is the website's `isConfigured()` refusal sent with a code. Each has a
// BY_CODE row with the unlinked sentence and no button.
const NOT_LINKED = {
  gateway_unconfigured: [['app/routes/admin.js', 'app/routes/controls.js'],
    'isConfigured() is false before an admin change or a policy edit is sent to the bot'],
  bot_not_configured: [['app/routes/billing.js'],
    'gateway.isConfigured() is false before a checkout or a Stripe event is put to the bot'],
  gateway_not_configured: [['app/routes/chartreader.js', 'app/routes/v21trade.js'],
    'gateway.isConfigured() is false before a v2.1 trade read or ticket, or a ChartReader picture, is relayed'],
};

// The bot's own unlinked answer, which the website does not send itself: a
// 403, passed on by lib/gateway.js's relay, and read by its code.
const BOT_SIDE_UNLINKED = {
  gateway_disabled: ['bot/web/user_gateway.py', 403,
    'the bot\'s gateway has no WEB_GATEWAY_SECRET, so it refuses every call (secret_middleware)'],
};

// ── every other code: the generic sentence, with Retry ──────────────────────
// [files that send it, why it is not the bot being unlinked]
const OWN_FAILURE = {
  auth_unavailable: [['app/auth.js'],
    'authMiddleware could not read the session\'s revocation epoch from the website\'s database; every signed-in panel\'s read passes it'],
  bot_answer_unreadable: [['app/routes/billing.js'],
    'the bot answered the checkout question with a body that did not parse: it answered, so it is linked'],
  bot_unreachable: [['app/routes/billing.js'],
    'the call to a configured bot gateway failed in transit (checkout, Stripe webhook)'],
  build_unavailable: [['app/routes/meme.js'], 'the meme swap build could not be asked (POST)'],
  catalogue_unreadable: [['app/routes/copy.js'], 'the agent catalogue could not be read on a follow (POST)'],
  chain_unreadable: [['app/routes/memeclaw.js'], 'Memeclaw\'s own chain read failed'],
  check_unavailable: [['app/routes/memeclaw.js'], 'Memeclaw\'s deployment check failed (operator POST)'],
  coach_not_configured: [['app/routes/pi_coach.js'], 'the Pi coach\'s AI channel is not set on this site; not the trading bot'],
  coach_unavailable: [['app/routes/pi_coach.js'], 'the Pi coach\'s allowance or answer could not be read'],
  coin_unreadable: [['app/routes/memeclaw.js'], 'Memeclaw could not read its coin record'],
  coins_unreadable: [['app/routes/memeclaw.js'], 'Memeclaw could not read its coin list'],
  config_unreadable: [['app/routes/memeclaw.js'], 'Memeclaw could not read its own config'],
  connect_unavailable: [['app/routes/credentials.js'],
    'keys are refused because this site\'s at-rest protection is off (POST); a setting of the site, not the bot link'],
  context_unavailable: [['app/routes/sync.js'], 'the smart-money context read failed'],
  copy_list_unavailable: [['app/routes/copy.js'],
    'the website could not read the follow list; the dashboard keeps its last list rather than mustRead it'],
  could_not_read: [['app/routes/risk.js', 'app/routes/sar_oracle.js'],
    'the bridge risk check, or the SAR oracle\'s held reading, could not be read'],
  delete_failed: [['app/routes/arena.js'], 'the website could not delete an arena season (operator DELETE)'],
  docs_unreadable: [['app/routes/docs.js'], 'the docs folder could not be read'],
  email_preferences_unavailable: [['app/routes/email_preferences.js'], 'the email-preferences link key is not set on this site'],
  feed_unavailable: [['app/routes/feed.js'],
    'the website could not read its activity feed; the mind-stream panels mustRead it'],
  flight_record_unavailable: [['app/routes/guardian.js'],
    'the website could not read its flight-record cache; the Guardian and decision-log panels mustRead it'],
  hide_unavailable: [['app/routes/memeclaw.js'], 'Memeclaw could not record a hidden coin (operator POST)'],
  identity_unreadable: [['app/routes/billing.js'], 'the caller\'s bot identity could not be read from the website\'s database'],
  incident_record_unavailable: [['app/routes/guardian.js'],
    'the website could not read the incident record; the incidents panel mustReads it'],
  lessons_unreadable: [['app/routes/learn.js'], 'the lessons shelf could not be read'],
  link_not_configured: [['app/auth.js'],
    'the bot-to-site link secret is unset; answered to the bot\'s own /validate-token call, which no page makes'],
  manifest_not_ready: [['app/routes/discovery.js'], 'the Farcaster manifest is not built yet'],
  memeclaw_off: [['app/routes/memeclaw.js'], 'Memeclaw is switched off on this site'],
  no_public_origin: [['app/routes/call.js', 'app/routes/discovery.js'], 'no public origin is set for a QR code or a discovery document'],
  no_testnet: [['app/routes/memeclaw.js'], 'Memeclaw has no testnet chain configured (operator GET)'],
  nonce_unavailable: [['app/routes/farcaster_auth.js'], 'a Farcaster sign-in nonce could not be recorded'],
  not_configured: [['app/routes/billing.js'], 'Stripe is not configured on this site (checkout, webhook); not the trading bot'],
  origin_unknown: [['app/routes/billing.js'], 'no public origin for the Stripe return address'],
  payments_not_configured: [['app/routes/pi_payments.js'], 'Pi payments are not configured on this site'],
  payments_unavailable: [['app/routes/pi_payments.js'], 'Pi\'s payment API could not be asked'],
  pi_signin_not_configured: [['app/auth.js'], 'Pi sign-in is not configured on this site'],
  pi_unavailable: [['app/auth.js'], 'Pi could not be asked during sign-in'],
  plan_unavailable: [['app/routes/memeclaw.js'], 'a Memeclaw launch or trade plan could not be built'],
  plan_unreadable: [['app/routes/pi_prizes.js'], 'the Pi prize plan could not be read'],
  pool_unreadable: [['app/routes/token.js'], 'the token pool could not be read'],
  portfolio_summary_unavailable: [['app/routes/sync.js'], 'the website could not read its stored portfolio summary'],
  price_unreadable: [['app/routes/billing.js'], 'the Pro plan price could not be read'],
  push_not_configured: [['app/routes/push.js'], 'web-push keys are not set on this site (POST subscribe)'],
  record_unavailable: [['app/routes/memeclaw.js'], 'Memeclaw could not write a launch or trade record'],
  record_unreadable: [['app/routes/public_record.js'], 'the committed weekly record could not be read'],
  registration_status_unavailable: [['app/routes/tool8257.js'], 'the tool registration status could not be asked'],
  rename_failed: [['app/routes/arena.js'], 'the website could not rename the arena season (operator PATCH)'],
  reports_unavailable: [['app/routes/reports.js'],
    'the website could not read the bot\'s stored reports; the report panels mustRead it'],
  saved_scan_unreadable: [['app/routes/sync.js'],
    'the website could not read its saved scan; the home and engine panels mustRead it'],
  season_unreadable: [['app/routes/pi_prizes.js'], 'the Pi prize season could not be read'],
  seasons_unavailable: [['app/routes/arena.js'], 'the website could not read the arena seasons'],
  signal_analytics_unavailable: [['app/routes/signals.js'],
    'the website could not read its signals table; #c-sinsights mustReads it'],
  signal_stats_unavailable: [['app/routes/signals.js'],
    'the website could not read its signals table; #c-sstats mustReads it'],
  signal_unavailable: [['app/routes/signal_page.js'], 'one signal\'s page could not be read'],
  siwf_unconfigured: [['app/routes/farcaster_auth.js'], 'no allowed Farcaster sign-in domain is set on this site'],
  stripe_unreachable: [['app/routes/billing.js'], 'Stripe could not be asked about a webhook event'],
  studies_unreadable: [['app/routes/public_studies.js'], 'the studies registry could not be read'],
  tgapp_unavailable: [['app/routes/tg_auth.js'], 'a Telegram Mini App sign-in could not be completed'],
  tgapp_unconfigured: [['app/routes/tg_auth.js'], 'the Telegram Mini App bot id is not set on this site'],
  token_record_unreadable: [['app/routes/token.js'], 'the token record could not be read'],
  tx_unreadable: [['app/routes/memeclaw.js'], 'Memeclaw could not read a transaction\'s state'],
  unavailable: [['app/routes/nav_tools.js'], 'the tools catalogue could not be read; the nav reads it with .catch, not mustRead'],
  unreadable: [['app/routes/billing.js', 'app/routes/pi_testnet_a2u.js', 'app/routes/sync.js', 'app/routes/v21_receipts.js'],
    'a Stripe event, a Pi testnet list, or a v2.1 receipt could not be read'],
  v21_90m_unavailable: [['app/routes/v21_90m.js'],
    'the website could not read its held 90m reading; the 90m board and card mustRead it'],
  verifier_unavailable: [['app/routes/farcaster_auth.js', 'app/routes/pi_auth.js'],
    'the Farcaster or Pi sign-in verifier could not be asked'],
};

// The codes a dashboard panel reads strictly (mustRead in a renderPanel
// loader in js/dashboard.js), with the door. Every one said "not connected to
// the trading bot" before this change, apart from the three that had rows.
const READ_BY_A_PANEL = {
  signal_stats_unavailable: '/api/signals/stats',
  signal_analytics_unavailable: '/api/signals/analytics',
  signal_stream_unavailable: '/api/signals',
  v21_unavailable: '/api/signals/v21',
  v21_90m_unavailable: '/api/v21-90m/board',
  feed_unavailable: '/api/feed/recent',
  reports_unavailable: '/api/reports',
  saved_scan_unreadable: '/api/bot/sync/scan',
  flight_record_unavailable: '/api/guardian/flight',
  incident_record_unavailable: '/api/guardian/incidents',
};

// ── the census can see what it claims to see ────────────────────────────────

test('the census finds the sites it must, in both forms, and not the ones it must not', () => {
  // A regex that silently matches nothing passes every check below. These are
  // sites read by hand in the source.
  const expect = {
    signal_stats_unavailable: 'app/routes/signals.js',        // status(503).json({ error
    starting: 'app/lib/not_ready_gate.js',
    auth_unavailable: 'app/auth.js',                          // outside routes/ and lib/
    email_preferences_unavailable: 'app/routes/email_preferences.js', // { status: 503, error
    gateway_unconfigured: 'app/routes/controls.js',
  };
  for (const [code, file] of Object.entries(expect)) {
    assert.ok(SENT.has(code), `the census did not find ${code}`);
    assert.ok(SENT.get(code).includes(file), `the census did not find ${code} in ${file}`);
  }
  // The `data:` and `body:` forms have no site in the tree since routes/lab.js
  // took the bridge's class names (BridgeOffline, which is not a code: see
  // the_lab_relay_names_a_class.test.js). The census still reads them, and
  // still reads only a lower-case code.
  const read = (text) => FORMS.flatMap((re) => [...text.matchAll(re)].map((m) => m[2]));
  assert.deepEqual(read("resolve({ status: 503, data: { error: 'some_code', detail: 'x' } })"), ['some_code']);
  assert.deepEqual(read("return { status: 503, body: { error: 'other_code' } }"), ['other_code']);
  assert.deepEqual(read("resolve({ status: 503, data: { error: 'BridgeOffline' } })"), []);
  // `'bot_status_' + n` is not a whole literal, and prose is not a code.
  assert.ok(!SENT.has('bot_status_'), 'a string prefix was read as a whole code');
  for (const code of SENT.keys()) assert.equal(M.codeOf({ error: code }), code, code);
  assert.ok(SENT.size >= 60, `the census shrank to ${SENT.size} codes`);
});

// ── both directions ─────────────────────────────────────────────────────────

test('every code the website sends with a 503 has a row or a named reason, and not both', () => {
  const unlisted = [];
  for (const code of SENT.keys()) {
    const row = Object.prototype.hasOwnProperty.call(M.BY_CODE, code);
    const listed = Object.prototype.hasOwnProperty.call(OWN_FAILURE, code);
    if (row && listed) assert.fail(`${code} has a BY_CODE row and is listed as falling to the generic sentence`);
    if (!row && !listed) unlisted.push(`${code} (${SENT.get(code).join(', ')})`);
  }
  assert.deepEqual(unlisted, [],
    'a route answers 503 with a code nobody decided about. Add it to OWN_FAILURE with a reason, '
    + 'or, if it means the bot is not linked, give it a BY_CODE row and list it in NOT_LINKED');
});

test('a listed code is sent, and sent from exactly the files listed', () => {
  // A code that moves to another route may mean something else there:
  // `not_configured` is Stripe in billing.js, and would not be in a route
  // about the bot.
  for (const [code, [files]] of Object.entries({ ...OWN_FAILURE, ...NOT_LINKED })) {
    assert.ok(SENT.has(code), `${code} is listed, and no file sends it with a 503 any more`);
    assert.deepEqual(SENT.get(code), [...files].sort(), `${code} is sent from other files than listed`);
  }
});

test('every code listed as the site\'s own failure is said with Retry, never as the bot unlinked', () => {
  for (const code of Object.keys(OWN_FAILURE)) {
    const v = M.panelFailure({ status: 503, code });
    assert.notEqual(v.key, UNLINKED_KEY, `${code} reads as "not connected to the trading bot"`);
    assert.equal(v.action, 'retry', code);
    assert.equal(v, M.GENERIC, `${code} is not the generic sentence`);
  }
});

test('every code that means the bot is not linked keeps that sentence, with no button', () => {
  for (const code of Object.keys(NOT_LINKED)) {
    const v = M.panelFailure({ status: 503, code });
    assert.equal(v.key, UNLINKED_KEY, code);
    assert.equal(v.action, 'none', `${code}: a Retry cannot configure the site`);
  }
  // And the other way: a BY_CODE row with the unlinked sentence is one of these.
  const rows = Object.keys(M.BY_CODE).filter((c) => M.BY_CODE[c].key === UNLINKED_KEY).sort();
  assert.deepEqual(rows, Object.keys({ ...NOT_LINKED, ...BOT_SIDE_UNLINKED }).sort(),
    'a code was given the unlinked sentence without a reason in NOT_LINKED');
});

test('the bot-side unlinked code is still the bot\'s answer, with the status listed', () => {
  for (const [code, [file, status]] of Object.entries(BOT_SIDE_UNLINKED)) {
    const src = fs.readFileSync(path.join(ROOT, file), 'utf8');
    const at = src.indexOf(`{"error": "${code}"`);
    assert.ok(at > 0, `${file} no longer answers ${code}`);
    // The first `status=N)` after the code closes its json_response call.
    const sent = /status=(\d+)\)/.exec(src.slice(at));
    assert.ok(sent, `no status found after ${code} in ${file}`);
    assert.equal(Number(sent[1]), status, `${file} answers ${code} with another status`);
    assert.equal(M.panelFailure({ status, code }).key, UNLINKED_KEY, code);
  }
});

// ── the model's rule, both arms ─────────────────────────────────────────────

test('a 503 with no code is still the bot unlinked; a 503 with a code nobody mapped is not', () => {
  const codeless = M.panelFailure({ status: 503 });
  assert.equal(codeless.key, UNLINKED_KEY);
  assert.equal(codeless.action, 'none');
  // The prose isConfigured() refusal is a codeless 503 by the time it reaches the model.
  assert.equal(M.codeOf({ error: 'Not configured' }), '');
  assert.equal(M.panelFailure({ status: 503, code: M.codeOf({ error: 'Not configured' }) }).key, UNLINKED_KEY);

  const unmapped = M.panelFailure({ status: 503, code: 'a_code_no_route_sends' });
  assert.equal(unmapped, M.GENERIC);
  assert.equal(unmapped.action, 'retry');
  // A 401 stays a session to renew whatever code it carries.
  assert.equal(M.panelFailure({ status: 401, code: 'a_code_no_route_sends' }).action, 'signin');
});

test('the codes the dashboard\'s panels read strictly are sent, by the doors they read', () => {
  const DASH = codeOnly(fs.readFileSync(path.join(APP, 'public', 'js', 'dashboard.js'), 'utf8'));
  for (const [code, door] of Object.entries(READ_BY_A_PANEL)) {
    assert.ok(SENT.has(code), `${code} is no longer sent`);
    assert.ok(DASH.includes(`fetchJSON('${door}`), `the dashboard no longer reads ${door}`);
    const v = M.panelFailure({ status: 503, code });
    assert.notEqual(v.key, UNLINKED_KEY, `${door}'s ${code} reads as "not connected to the trading bot"`);
    assert.equal(v.action, 'retry', code);
  }
});

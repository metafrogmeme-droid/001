/**
 * UX-2: landing engagement + the §4 public-surface rule.
 *
 * The lead item is COMPLIANCE: the replay theater headlined the trade in
 * DOLLARS on the public landing page. The platform's own rule is that no
 * public community surface shows dollar amounts — the size-agnostic return
 * percent is reconstructible from the same recorded fill (pnl / size_usd),
 * so that is what the theater now shows. The rest makes the landing's live
 * proof real: honest LIVE/PAPER eyebrow, a stats strip from the recorded
 * track record (percent/count only), on-scroll theater reveal, and a
 * mind-stream whose timestamps don't freeze.
 *
 * Since the 9 Dec 2026 homepage (owner-approved) the theater and the record
 * strip live on /track; the homepage hero carries the latest sealed call
 * instead. The §4 checks follow them there, and the homepage is checked for
 * not reading a dollar field at all.
 */

const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');

const read = (p) => fs.readFileSync(path.join(__dirname, '..', 'public', p), 'utf8');
const theater = read('js/theater.js');
const landing = read('index.html');
const track = read('track.html');

test('theater shows PERCENT return, never dollars (§4)', () => {
  assert.ok(!theater.includes("'-$'") && !theater.includes("'+$'"),
    'no dollar formatting may remain in the public theater');
  assert.match(theater, /pnl \/ size\) \* 100/);
  assert.match(theater, /toFixed\(2\) \+ '%'/);
  // No derivable percent -> an outcome word, still never a dollar figure.
  assert.match(theater, /'WIN' : 'LOSS'/);
  // The label is now translatable, so the §4 guarantee has to hold in TWELVE
  // languages rather than one: it must still be the Return label sitting on
  // theaterPnl, and no translation of it may introduce a currency term.
  assert.match(track, /data-i18n="lp\.replay_return">Return<\/span> <b class="num" id="theaterPnl">/,
    'the summary row label must say Return, not PnL');
  assert.match(track, /<script src="\/js\/theater\.js\?v=\d+" defer><\/script>/,
    '/track no longer loads the theater');
  const i18n = require('../public/js/i18n');
  for (const c of i18n.LANGS.map((l) => l.code)) {
    const v = i18n.STRINGS['lp.replay_return'][c];
    assert.ok(v, `lp.replay_return is missing ${c}`);
    assert.ok(!/[$€£¥₺₽﷼]|USD|USDT|dollar/i.test(v), `lp.replay_return:${c} smuggles a currency in`);
  }
});

test('theater reveal waits until the section is actually seen', () => {
  const io = theater.indexOf("'IntersectionObserver' in window");
  assert.ok(io > 0);
  // The pre-reveal state is held hidden until the observer fires.
  assert.ok(theater.slice(io - 600, io + 600).includes('strokeDashoffset'));
});

test('the record page is honest about LIVE vs PAPER', () => {
  // The hero eyebrow that said this left with the hero record strip; /track
  // says it from the payload, and an absent mode is said as unknown.
  assert.match(track, /badge\.textContent = d\.mode \|\| 'MODE UNKNOWN';/);
  assert.match(track, /if \(d\.mode === 'LIVE'\) badge\.classList\.add\('live'\);/);
});

test('the homepage reads no dollar field of the record', () => {
  // The hero strip that printed win rate, profit factor and drawdown from the
  // track-record payload is gone; the record is on /track. The same payload
  // carries dollar fields, and none of them may reach the public homepage.
  for (const f of ['net_pnl_usd', 'current_equity_usd', 'avg_win_usd', 'avg_loss_usd']) {
    assert.ok(!landing.includes(f), `the homepage reads ${f}`);
  }
  assert.match(landing, /href="\/track"/, 'the homepage no longer links the full record');
});

test('mind-stream ages refresh and live events rise in', () => {
  assert.match(landing, /data-rc-ago/);
  assert.match(landing, /setInterval\(function \(\) \{\s*host\.querySelectorAll\('\[data-rc-ago\]'\)/);
  assert.ok(landing.includes("firstElementChild.classList.add('rc-rise')"));
});

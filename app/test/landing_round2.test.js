/**
 * UX-3: landing round 2 — the last three verified landing findings.
 *
 * 1. "800+ symbols scanned" now has living proof: a market strip fed by the
 *    server-cached tickers endpoint, refreshing in place.
 * 2. The verifiable leaderboard — the platform's differentiator — is teased
 *    on the landing itself: top rows, percent/ratio fields only.
 * 3. Invited (?ref=) visitors are recognized in the HERO, not only in a
 *    muted paragraph buried in the register card below the fold.
 */

const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');

const landing = fs.readFileSync(
  path.join(__dirname, '..', 'public', 'index.html'), 'utf8');

test('market strip exists, feeds from the cached tickers API, refreshes', () => {
  assert.ok(landing.includes('id="tickerStrip"'));
  assert.match(landing, /fetch\('\/api\/market\/tickers'\)/);
  assert.match(landing, /setInterval\(draw, 15000\)/);
  // Symbols are sanitized before touching the DOM (venue-supplied strings).
  assert.match(landing, /replace\(\/\[\^A-Z0-9\]\/gi, ''\)/);
});

test('the leaderboard is linked, not teased, and the board renders no dollar field', () => {
  // The homepage's five-row board tease left with the 9 Dec 2026 trim; the
  // homepage reads no board rows now and links the board instead. The §4
  // check follows the rows to the page that renders them.
  assert.ok(!landing.includes('id="boardTease"'), 'the board tease is back: re-add its §4 check here');
  assert.doesNotMatch(landing, /\/api\/public\/leaderboard/);
  assert.ok(landing.includes('href="/leaderboard"'), 'the homepage no longer links the board');
  const board = fs.readFileSync(path.join(__dirname, '..', 'public', 'leaderboard.html'), 'utf8');
  assert.match(board, /pf\(r\.profit_factor\)/);
  assert.ok(!/pnl_usd|equity_usd|net_pnl/.test(board), 'no dollar field may reach the public board');
  // Handles are escaped — they are user-chosen strings.
  assert.match(board, /esc\(/);
});

test('invited visitors are recognized in the hero, register note kept', () => {
  assert.ok(landing.includes("_b.id='inviteHero'"));
  // Inserted before the hero h1 — first thing an invited visitor sees.
  // DRIVEN against the hero's real nesting: this was a source match on
  // `_hero.insertBefore(_b,_h1)`, which kept passing when the 9 Dec 2026 hero
  // moved the h1 into .hero-copy, where that call throws NotFoundError and
  // takes the rest of the invite script with it.
  const at = landing.indexOf("const _hero=document.querySelector('.hero');");
  assert.ok(at > 0, 'the hero invite banner is gone');
  const end = landing.indexOf('\n', landing.indexOf('if(_hero){', at));
  const src = landing.slice(at, end);
  function node(tag) {
    return {
      tag, children: [], parentNode: null, style: {}, lastChild: { textContent: '' },
      appendChild(n) { n.parentNode = this; this.children.push(n); return n; },
      insertBefore(n, ref) {
        const i = this.children.indexOf(ref);
        if (i < 0) throw new Error('NotFoundError: the reference node is not a child of this node');
        n.parentNode = this; this.children.splice(i, 0, n); return n;
      },
      querySelector(sel) {
        for (const c of this.children) {
          if (c.tag === sel) return c;
          const d = c.querySelector(sel);
          if (d) return d;
        }
        return null;
      },
    };
  }
  const hero = node('header');
  const copy = hero.appendChild(node('div'));
  copy.appendChild(node('img'));
  const h1 = copy.appendChild(node('h1'));
  const vm = require('node:vm');
  const ctx = {
    document: { querySelector: (q) => (q === '.hero' ? hero : null), createElement: node },
    GIFT_ICON: '', T: (k, en) => en,
  };
  vm.createContext(ctx);
  vm.runInContext(src, ctx);
  const banner = copy.children[copy.children.indexOf(h1) - 1];
  assert.ok(banner && banner.id === 'inviteHero', 'the banner is not directly above the h1');
  // The original register-card note still exists.
  assert.ok(landing.includes("_n.id='inviteNote'"));
  // The handle upgrade reaches BOTH notes.
  assert.match(landing, /getElementById\('inviteHero'\)/);
});
